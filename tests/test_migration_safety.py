"""Exercise v2 upgrades and Streamlit routing only on a named acceptance copy."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

import campaigns
import contacts
import launch_web_ui
import outreach_store
from database_safety import LIVE, ROOT, configured_root, isolated_root, readonly, validate_write
from ui_services.workspace import Workspace, backup


class MigrationIsolationTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory(dir=configured_root()))
        self.ws = Workspace(Path(temp) / "old")
        self.ws.root.mkdir()
        self.ws.path("inventory.json").write_text("[]", encoding="utf8")
        with closing(sqlite3.connect(":memory:")) as source, closing(sqlite3.connect(self.ws.db)) as copy:
            source.executescript(contacts.SCHEMA + outreach_store.DDL + outreach_store.MIGRATION_2)
            source.executescript("""
                CREATE TABLE outreach_schema(version INTEGER PRIMARY KEY);
                INSERT INTO outreach_schema VALUES (1),(2);
                INSERT INTO prospects(id,supplier,domain,homepage,do_not_contact)
                    VALUES ('p','fixture','example.test','https://example.test',1);
                INSERT INTO scenarios VALUES ('p','s','fixture','approved');
                INSERT INTO state_events VALUES (1,'p','s','unsubscribe','true','human decision','2026-01-01');
            """)
            source.backup(copy)

    def test_read_only_open_of_v2_never_migrates(self):
        before = self.ws.db.read_bytes()
        with self.assertRaisesRegex(ValueError, "--upgrade-workspace"):
            self.ws.initialize()
        with contacts.database(self.ws.db, read_only=True) as db:
            self.assertEqual(outreach_store.schema_version(db), 2)
            self.assertEqual(db.execute("PRAGMA query_only").fetchone()[0], 1)
        self.assertEqual(self.ws.db.read_bytes(), before)
        self.assertFalse(self.ws.path("schema-backups").exists())

    def test_explicit_upgrade_is_backed_up_atomic_and_idempotent(self):
        with patch.dict(os.environ, LEAD_UI_TEST_WORKSPACE=str(self.ws.root)), patch.object(
                sys, "argv", ["launch_web_ui.py", "--upgrade-workspace"]):
            self.assertEqual(launch_web_ui.main(), 0)
        with self.ws.connect() as db, closing(sqlite3.connect(":memory:")) as expected:
            expected.executescript(campaigns.SCHEMA)
            for kind, name, ddl in expected.execute("SELECT type,name,sql FROM sqlite_master WHERE sql IS NOT NULL"):
                self.assertEqual(tuple(db.execute("SELECT type,sql FROM sqlite_master WHERE name=?", (name,)).fetchone()), (kind, ddl))
            self.assertEqual(outreach_store.schema_version(db), 3)
            event, = db.execute("SELECT event FROM workspace_migration_log").fetchall()
            event = json.loads(event[0])
            self.assertEqual((event["pid"],event["from_version"],event["to_version"],event["status"]),
                             (os.getpid(), 2, 3, "applied"))
            self.assertEqual(event["caller"], "ui_services.workspace.upgrade")
            self.assertEqual(event["database"], str(self.ws.db))
            historical = [list(map(tuple,db.execute("SELECT * FROM "+t))) for t in ("prospects","scenarios","state_events")]
        with closing(readonly(event["backup"])) as old:
            self.assertEqual(outreach_store.schema_version(old), 2)
            self.assertEqual(historical, [list(map(tuple,old.execute("SELECT * FROM "+t))) for t in ("prospects","scenarios","state_events")])
        before = hashlib.sha256(self.ws.db.read_bytes()).digest()
        self.ws.upgrade().initialize()
        self.assertEqual(hashlib.sha256(self.ws.db.read_bytes()).digest(), before)
        log, = self.ws.root.rglob("migration.jsonl")
        self.assertEqual([json.loads(line)["status"] for line in log.read_text("utf8").splitlines()], ["started","applied"])

    def test_backup_includes_committed_wal(self):
        with closing(sqlite3.connect(self.ws.db)) as writer:
            self.assertEqual(writer.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
            writer.execute("PRAGMA wal_autocheckpoint=0")
            writer.execute("UPDATE state_events SET reason='committed in WAL'")
            writer.commit()
            self.ws.upgrade()
            snapshot, = self.ws.root.rglob("*.bak")
            with closing(readonly(snapshot)) as old:
                self.assertEqual(outreach_store.schema_version(old), 2)
                self.assertEqual(old.execute("SELECT reason FROM state_events").fetchone()[0], "committed in WAL")

    def test_failure_rolls_back_all_v3_objects_and_version(self):
        with self.ws.connect(True) as db:
            db.execute("CREATE TABLE campaign_slots(dummy)")
        with self.assertRaisesRegex(sqlite3.OperationalError, "campaign_slots"):
            self.ws.upgrade()
        with self.ws.connect() as db:
            self.assertEqual(outreach_store.schema_version(db), 2)
            names = {r[0] for r in db.execute("SELECT name FROM sqlite_master")}
            self.assertFalse(names & {"search_campaigns","campaign_waves","workspace_migration_log"})
            self.assertIn("campaign_slots", names)
            self.assertEqual(db.execute("SELECT reason FROM state_events").fetchone()[0], "human decision")
        log, = self.ws.root.rglob("migration.jsonl")
        self.assertEqual([json.loads(x)["status"] for x in log.read_text("utf8").splitlines()], ["started","rolled_back"])
        snapshot, = self.ws.root.rglob("*.bak")
        with closing(readonly(snapshot)) as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(outreach_store.schema_version(db), 2)

    def test_paths_rejected_before_sqlite_open(self):
        with patch("sqlite3.connect") as connect:
            for operation in (Workspace().upgrade, lambda: Workspace().connect(True).__enter__(),
                              lambda: contacts.database(LIVE).__enter__(), lambda: backup(self.ws.db,LIVE)):
                with self.assertRaises(ValueError):
                    operation()
            connect.assert_not_called()
        for root in (None, "", ".", LIVE.parent):
            with self.assertRaises(ValueError):
                isolated_root(root)
        alias = self.ws.path("alias.db")
        os.link(self.ws.db, alias)
        with self.assertRaises(ValueError):
            validate_write(alias)

    def test_streamlit_missing_or_formal_test_root_fails_closed(self):
        from streamlit.testing.v1 import AppTest
        for root in (None, str(LIVE.parent)):
            with self.subTest(root=root), patch.dict(os.environ), patch.object(Workspace, "initialize") as initialize:
                for key in ("LEAD_OFFLINE_ROOT","LEAD_UI_BROWSER_FIXTURE","LEAD_UI_TEST_WORKSPACE","LEAD_UI_ACCEPTANCE","PYTEST_CURRENT_TEST"):
                    os.environ.pop(key, None)
                if root:
                    os.environ["LEAD_UI_TEST_WORKSPACE"] = root
                app = AppTest.from_file(str(ROOT/"web_ui.py"), default_timeout=40).run()
                self.assertFalse(app.exception)
                self.assertIn("验收", app.error[0].value)
                initialize.assert_not_called()
