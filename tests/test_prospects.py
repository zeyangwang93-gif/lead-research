import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from prospects import export_runs
from sources import SourceSnapshot, fragments
from facts import verify_claims


class ProspectExportTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def run_fixture(self, run, *, supplier="demo-tents", product="compact", market="Germany",
                    mode="oem", technical=False):
        directory = self.root / run
        directory.mkdir()
        domain = "buyer.example"
        url = "https://buyer.example/products/hiking"
        context = dict(supplier_id=supplier, supplier_name="Example", product=dict(product_id=product,
                       name="hiking tent"), target_markets=[market], target_customer_types=["brand"], mode=mode)
        manifest = dict(supplier_id=supplier, product_id=product, mode=mode, run_id=run,
                        candidates_file="seed.csv", context=context)
        (directory / "run.json").write_text(json.dumps(manifest), encoding="utf8")
        (directory / "seed.csv").write_text("supplier_id,product_id,mode,run_id,domain,homepage\n"
                    f"{supplier},{product},{mode},{run},{domain},https://{domain}\n", encoding="utf8")
        source = SourceSnapshot(candidate_id=domain, kind="search", original_url=url, title="hiking tent",
                                text="", observed_at=None)
        span, = fragments([source])
        claims, _ = verify_claims(domain, [source], [span], [
            dict(subject=dict(kind="site_operator"), predicate="lists_product", object="hiking tent",
                 fragment_id=span.fragment_id)])
        outcome = {"prescreen_status": "invalid_output"} if technical else {
            "prescreen_status": "ok", "assessment": {"claims": [c.model_dump() for c in claims],
            "decision": dict(label="unsure", next_action="hold", support_ids=[claims[0].claim_id],
                             counter_ids=[], gaps=["channel"], reason="trade direction unknown")}}
        artifact = dict(candidate_id=domain, input_hash="key", rule_version="fixture", hits=[],
                        context=context, sources=[source.model_dump()], fragments=[span.model_dump()], outcome=outcome)
        db = sqlite3.connect(directory / "prescreen.sqlite3")
        with db:
            db.execute("create table batches(state text)")
            db.execute("insert into batches values ('complete')")
            db.execute("create table candidates(input_hash text,candidate_id text,artifact text)")
            db.execute("insert into candidates values ('key',?,?)", (domain, json.dumps(artifact)))
        db.close()
        return directory

    def test_dedup_and_scenario_isolation(self):
        runs = [self.run_fixture("a"), self.run_fixture("b"), self.run_fixture("c", market="Japan"),
                self.run_fixture("d", mode="wholesale"), self.run_fixture("e", product="large"),
                self.run_fixture("f", supplier="demo-led")]
        pool = export_runs(runs)
        self.assertEqual(pool, export_runs(list(reversed(runs)) + runs))
        led, tents = pool["prospects"]
        self.assertNotEqual(led["prospect_id"], tents["prospect_id"])
        self.assertEqual((len(led["scenarios"]), len(tents["scenarios"])), (1, 4))
        scenarios = list(tents["scenarios"].values())
        sc = next(s for s in scenarios if "a" in s["observations"])
        self.assertEqual(set(sc["observations"]), {"a", "b"})
        obs = sc["observations"]["a"]
        fact, = obs["verified_source_statements"]
        self.assertEqual(obs["inferences"]["product_matches"][fact["claim_id"]]["level"], "series")
        self.assertEqual(obs["research_action"], "hold")
        self.assertIn("channel", obs["unknowns"])
        self.assertTrue(fact["evidence_url"].endswith("/products/hiking"))
        self.assertEqual(sc["outreach_status"], "not_started")

    def test_technical_failure_is_retained(self):
        lead, = export_runs([self.run_fixture("bad", technical=True)])["prospects"]
        sc, = lead["scenarios"].values()
        obs = sc["observations"]["bad"]
        self.assertIsNone(obs["research_action"])
        self.assertEqual(obs["verified_source_statements"], [])
        self.assertEqual(obs["prescreen_status"], "invalid_output")

    def test_mismatched_evidence_and_incomplete_archive_refused(self):
        folder = self.run_fixture("broken")
        db = sqlite3.connect(folder / "prescreen.sqlite3")
        with db:
            artifact = json.loads(db.execute("select artifact from candidates").fetchone()[0])
            artifact["fragments"][0]["start"] += 1
            db.execute("update candidates set artifact=?", (json.dumps(artifact),))
        with self.assertRaisesRegex(ValueError, "lacks its archived evidence"):
            export_runs([folder])
        with db:
            db.execute("delete from candidates")
        db.close()
        with self.assertRaisesRegex(ValueError, "unarchived"):
            export_runs([folder])
