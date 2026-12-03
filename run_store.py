"""Run-local durable prescreen checkpoints and shared-call ledger (one charge per batch)."""
import json
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

import config
from sources import utc_now


class UnreconciledCall(RuntimeError):
    """A previous prescreen call needs reconciliation."""


class ScreenStore:
    def __init__(self, directory: Path, call_limit: int | None):
        self.path = directory / "prescreen.sqlite3"
        self.call_limit = call_limit
        with self.transaction() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS metadata (name TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS stages (
                    stage TEXT NOT NULL, subject TEXT NOT NULL, details TEXT NOT NULL,
                    PRIMARY KEY(stage,subject));
                CREATE TABLE IF NOT EXISTS batches (
                    input_hash TEXT PRIMARY KEY, state TEXT NOT NULL, candidate_ids TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS candidates (
                    input_hash TEXT NOT NULL, candidate_id TEXT NOT NULL, artifact TEXT NOT NULL,
                    PRIMARY KEY(input_hash, candidate_id));
                CREATE TABLE IF NOT EXISTS calls (
                    id INTEGER PRIMARY KEY, input_hash TEXT NOT NULL, started_at TEXT NOT NULL,
                    model TEXT NOT NULL, state TEXT NOT NULL, input_tokens INTEGER, output_tokens INTEGER,
                    estimated_usd REAL, error_type TEXT);
            """)

    @contextmanager
    def transaction(self):
        with closing(sqlite3.connect(self.path, timeout=30)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    def bind(self, signature: str, resume: bool):
        with self.transaction() as db:
            row = db.execute("SELECT value FROM metadata WHERE name='signature'").fetchone()
            if resume:
                if row != (signature,):
                    raise ValueError("归档输入或抽取配置已变更，停止恢复")
            else:
                db.execute("INSERT INTO metadata VALUES ('signature', ?)", (signature,))

    def record_stage(self, stage, subject, details):
        with self.transaction() as db:
            db.execute("INSERT INTO stages VALUES (?,?,?)", (stage, subject, json.dumps(details, ensure_ascii=False)))

    def start(self, key: str, domains: list[str]):
        with self.transaction() as db:
            row = db.execute("SELECT state FROM batches WHERE input_hash=?", (key,)).fetchone()
            if row is None:
                db.execute("INSERT INTO batches VALUES (?, 'running', ?)", (key, json.dumps(domains)))
                return None
            if row[0] != "complete":
                raise RuntimeError("批次未确认完成；已阻止重复发送，请核对调用账本")
            return {domain: json.loads(artifact) for domain, artifact in
                    db.execute("SELECT candidate_id,artifact FROM candidates WHERE input_hash=?", (key,))}

    def reserve_call(self, key: str) -> int | None:
        with self.transaction() as db:
            if db.execute("SELECT 1 FROM calls WHERE state IN ('unknown_cost','auth_failed') LIMIT 1").fetchone():
                raise UnreconciledCall("初筛费用或认证需要核对")
            count, = db.execute("SELECT COUNT(*) FROM calls").fetchone()
            if self.call_limit is not None and count >= self.call_limit:
                return None
            return db.execute("INSERT INTO calls(input_hash,started_at,model,state) VALUES (?,?,?,'reserved')",
                              (key, utc_now(), config.MODEL)).lastrowid

    def settle_call(self, call_id, response, error_type=None):
        inp = getattr(response, "input_tokens", None)
        out = getattr(response, "output_tokens", None)
        cost = None
        if inp is not None and out is not None and config.PRICE_INPUT > 0 and config.PRICE_OUTPUT > 0:
            cost = config.estimate_cost(inp, out)
        with self.transaction() as db:
            db.execute("UPDATE calls SET state=?,input_tokens=?,output_tokens=?,estimated_usd=?,error_type=? WHERE id=?",
                       ("auth_failed" if error_type in ("AuthenticationError","PermissionDeniedError") else
                        "unknown_cost" if inp is None or out is None else "failed" if error_type else "returned",
                        inp, out, cost, error_type, call_id))

    def finish(self, key: str, artifacts: dict):
        with self.transaction() as db:
            db.executemany("INSERT INTO candidates VALUES (?,?,?)",
                           [(key, d, json.dumps(a, ensure_ascii=False)) for d, a in artifacts.items()])
            db.execute("UPDATE batches SET state='complete' WHERE input_hash=?", (key,))
