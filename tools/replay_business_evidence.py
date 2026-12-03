"""Offline paired replay of an acceptance run's actual tool calls and SQLite snapshots."""
import argparse
import json
import sqlite3
import sys
from collections import Counter
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from schemas import ResearchContext
from screening import assess
from sources import SourceSnapshot, Fragment


def read(path):
    return json.loads(path.read_text(encoding="utf8"))


def replay(archive):
    result = []
    for folder in sorted(archive.glob("batch_*")):
        meta = read(folder/"batch.json")
        wire = {}
        for path in sorted((archive/"wire").glob(folder.name + "_*.finish.json")):
            response = read(path)
            raw = response["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"]
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                assert meta["abort"] and response.get("structure_error")
                continue
            for item in parsed["items"]:
                assert item["domain"] not in wire
                wire[item["domain"]] = item["claims"]
        with closing(sqlite3.connect((folder/"prescreen.sqlite3").resolve().as_uri()+"?mode=ro", uri=True)) as db:
            for domain, data in db.execute("select candidate_id, artifact from candidates order by rowid"):
                a = json.loads(data)
                old = a["outcome"].get("assessment") or {}
                after = {}
                if domain in wire:
                    proposals = wire.pop(domain)
                    assert proposals == old["proposals"]
                    after = assess(ResearchContext.model_validate(a["context"]), domain,
                                   [SourceSnapshot.model_validate(s) for s in a["sources"]],
                                   [Fragment.model_validate(f) for f in a["fragments"]], proposals)
                else:
                    assert a["outcome"]["prescreen_status"] != "ok" and not old
                result.append(dict(domain=domain, old=old, new=after))
        assert not wire
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    if args.output.resolve().is_relative_to(args.archive.resolve()):
        parser.error("write outside frozen archive")
    rows = replay(args.archive)
    with args.output.open("x", encoding="utf8") as f:
        json.dump(rows, f, ensure_ascii=False, indent=2)
    for side in ("old", "new"):
        print(side, Counter(c["semantic_status"] for row in rows for c in row[side].get("claims", [])),
              sum(len(row[side].get("rejected", [])) for row in rows),
              Counter((row[side].get("decision") or {}).get("next_action", "technical") for row in rows))
    for row in rows:
        old = {c["claim_id"]: c for c in row["old"].get("claims", [])}
        for c in row["new"].get("claims", []):
            if c["semantic_status"] != old[c["claim_id"]]["semantic_status"]:
                print(row["domain"], c["predicate"], c["object"], c["semantic_status"])
