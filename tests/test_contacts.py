import sqlite3
import tempfile
import unittest
from contextlib import closing
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

import httpx

with patch("dotenv.load_dotenv"):
    from contact_preparation import legacy_readiness, readiness
    from contacts import (collect_for_scenario, database, import_snapshot, scenario_row, set_state)
    from schemas import ResearchContext
    from sources import SourceSnapshot, digest


class ContactTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "contacts.sqlite3"
        self.domain = "buyer.example"
        self.lead_id = digest(["demo", self.domain])
        source = SourceSnapshot(candidate_id=self.domain, kind="search",
                                original_url="https://buyer.example/products/tent",
                                observed_at=None, title="Buy a trekking tent", text="")
        self.lead = dict(supplier_id="demo", domain=self.domain, homepage="https://buyer.example/",
                         prospect_id=self.lead_id, scenarios={})
        self.snapshot = dict(schema_version=1, prospects=[self.lead])
        self.scenes = []
        for mode in ("oem", "wholesale"):
            scope = dict(product_id="tent", mode=mode, target_markets=["germany"])
            scene = digest(scope)
            self.scenes.append(scene)
            context = dict(supplier_id="demo", supplier_name="Demo", target_markets=["Germany"],
                           target_customer_types=["brand"], product=dict(product_id="tent", name="trekking tent"),
                           mode=mode)
            fact = dict(claim_id="1", source_id=source.source_id, candidate_id=self.domain,
                        predicate="lists_product", object="trekking tent", passage=source.title,
                        evidence_url=source.original_url, field="title", start=0, end=len(source.title),
                        applicable=True, located=True, semantic_status="supported")
            obs = dict(run_id="run", context=context, prescreen_status="ok", original_hits=[],
                       verified_source_statements=[fact], unconfirmed_or_revoked_claims=[],
                       inferences={"archived_triage": {"next_action": "hold", "label": "unsure"}},
                       unknowns=["current_purchase_demand", "channel"], sources=[source.model_dump()])
            self.lead["scenarios"][scene] = dict(**scope, observations={"run": obs})

    def test_search_clue_enters_channel_finder_without_confirmed_claims(self):
        scene = self.scenes[0]
        obs = self.lead["scenarios"][scene]["observations"]["run"]
        obs["verified_source_statements"].clear()
        src = SourceSnapshot(candidate_id=self.domain, kind="search",
                             original_url=self.lead["homepage"], observed_at=None,
                             title="Our range of trekking tents", text="Shop online")
        obs["sources"] = [src.model_dump()]
        with database(self.path) as db, patch("contacts.find_channels", return_value={
            "channels": [], "errors": [], "requests": []}) as finder:
            import_snapshot(db, self.snapshot)
            row = scenario_row(db, self.lead_id, scene)
            self.assertEqual(row["tier"], "B")
            self.assertEqual(row["email_preparation"]["status"], "not_assessed")
            result = row["observations"][0]
            self.assertFalse(result["evidence"])
            clue, = result["search_clues"]
            self.assertEqual(src.title[clue["start"]:clue["end"]], clue["product_excerpt"])
            collect_for_scenario(db, self.lead_id, scene, pages=1, requests=2)
            finder.assert_called_once()

    def test_search_clues_require_attribution_and_respect_execution_and_direction(self):
        obs = self.lead["scenarios"][self.scenes[0]]["observations"]["run"]
        context = ResearchContext.model_validate(obs["context"])
        obs["verified_source_statements"].clear()
        for url, title, body, status, expected in [
            ("https://other.example/", "Our range of trekking tents", "", "ok", "C"),
            (self.lead["homepage"], "Trekking tent reviews", "Shop online", "ok", "C"),
            (self.lead["homepage"], "Shop online", "We no longer sell trekking tents", "ok", "C"),
            (self.lead["homepage"], "Our range of trekking tents", "We offer OEM services", "ok", "C"),
            (self.lead["homepage"], "Our range of trekking tents", "", "invalid_output", "technical_failure"),
        ]:
            with self.subTest(title=title, body=body, status=status):
                obs.update(prescreen_status=status, sources=[SourceSnapshot(
                    candidate_id=self.domain, kind="search", original_url=url, observed_at=None,
                    title=title, text=body).model_dump()])
                self.assertEqual(readiness(context, obs)["tier"], expected)

    def test_inventory_and_directory_subjects_in_same_campaign(self):
        obs = self.lead["scenarios"][self.scenes[0]]["observations"]["run"]
        ctx = ResearchContext.model_validate(obs["context"])
        directory = SourceSnapshot(candidate_id=self.domain, kind="search", observed_at=None,
            original_url=self.lead["homepage"], title="Our range of trekking tents",
            text="- First GmbH\nHersteller aus Bonn\n- Second GmbH\nHersteller aus Berlin")
        shop = directory.model_copy(update={"title":"Catalogue", "original_url":self.lead["homepage"]+"shop",
            "text":"Retrouvez sur notre boutique des trekking tents en stock, de différentes marques."})
        fact = obs["verified_source_statements"][0]
        fact.update(source_id=directory.source_id)
        obs["sources"] = [directory.model_dump()]
        result = readiness(ctx, obs)
        self.assertEqual(result["tier"], "C")
        self.assertEqual(result["directory_sources"][0]["mentioned_companies"], ["First GmbH", "Second GmbH"])
        obs["sources"].append(shop.model_dump())
        result = readiness(ctx, obs)
        self.assertEqual(result["tier"], "B")
        clue, = result["search_clues"]
        self.assertEqual(clue["source_id"], shop.source_id)
        self.assertFalse(result["buyer_relation_claim_ids"])

    def test_readiness_preserves_hold_with_trading_signal_and_exclusions(self):
        obs = next(iter(self.lead["scenarios"].values()))["observations"]["run"]
        context = ResearchContext.model_validate(obs["context"])
        self.assertEqual(legacy_readiness(context, obs)["status"], "ready")
        self.assertEqual(readiness(context, obs)["status"], "find_contact_with_review")
        fact = obs["verified_source_statements"][0]
        fact["evidence_url"] = None
        self.assertEqual(readiness(context, obs)["status"], "needs_evidence")
        obs["inferences"]["archived_triage"] = {
            "label": "excluded", "next_action": "screen_out", "counter_ids": ["1"]}
        self.assertEqual(readiness(context, obs)["status"], "unrelated")
        obs["prescreen_status"] = "api_failed"
        self.assertEqual(readiness(context, obs)["status"], "technical_failure")

    def test_category_is_enough_to_find_and_market_or_oem_unknown_is_explicit(self):
        obs = next(iter(self.lead["scenarios"].values()))["observations"]["run"]
        obs["context"]["product"]["category_aliases"] = ["tents"]
        context = ResearchContext.model_validate(obs["context"])
        product = obs["verified_source_statements"][0]
        product.update(object="camping tents", passage="Buy camping tents")
        market = product | dict(claim_id="market", predicate="ships_to", object="Germany",
                                passage="We ship to Germany.")
        obs["verified_source_statements"].append(market)
        result = readiness(context, obs)
        self.assertEqual(result["status"], "find_contact_with_review")
        self.assertEqual(result["product_matches"]["1"]["level"], "category_only")
        self.assertEqual(result["market_claim_ids"], ["market"])
        self.assertNotIn("confirm_target_market", result["review_questions"])
        self.assertIn("confirm_cooperation_direction", result["review_questions"])
        self.assertIn("confirm_target_series", result["review_questions"])
        product["object"] = "trekking tent"
        obs["verified_source_statements"].append(product | dict(
            claim_id="role", predicate="operates_as", object="brand", passage="We are a brand."))
        result = readiness(context, obs)
        self.assertEqual(result["status"], "ready_to_find_contact")
        self.assertEqual(result["buyer_relation_claim_ids"], [])

    def test_oem_direction_and_other_modes_are_independent_of_commercial_listing(self):
        obs = next(iter(self.lead["scenarios"].values()))["observations"]["run"]
        context = ResearchContext.model_validate(obs["context"])
        fact = obs["verified_source_statements"][0]
        obs["verified_source_statements"].append(fact | dict(
            claim_id="provider", predicate="operates_as", object="manufacturer",
            passage="We offer OEM services for brands."))
        result = readiness(context, obs)
        self.assertEqual(result["reason"], "oem_supplier_direction_only")
        self.assertEqual(result["buyer_relation_claim_ids"], [])
        obs["verified_source_statements"].append(fact | dict(
            claim_id="buyer", predicate="commissions_manufacture", object="trekking tent",
            product="trekking tent", passage="We outsource manufacturing of our trekking tent."))
        result = readiness(context, obs)
        self.assertEqual(result["status"], "ready_to_find_contact")
        self.assertEqual(result["buyer_relation_claim_ids"], ["buyer"])
        self.assertEqual(readiness(context.model_copy(update={"mode": "wholesale"}), obs)["buyer_relation_claim_ids"], [])
        obs["verified_source_statements"][-1]["product"] = ""
        self.assertEqual(readiness(context, obs)["buyer_relation_claim_ids"], [])
        self.assertEqual(readiness(context, obs)["reason"], "oem_supplier_direction_only")

    def test_media_pure_service_and_wrong_product_cannot_be_promoted(self):
        obs = next(iter(self.lead["scenarios"].values()))["observations"]["run"]
        context = ResearchContext.model_validate(obs["context"])
        product = obs["verified_source_statements"][0]
        for predicate, obj, passage in [
            ("publishes_reviews", "editorial reviews", "We exclusively publish independent editorial reviews."),
            ("only_offers", "logistics services", "We only provide logistics services."),
        ]:
            with self.subTest(predicate=predicate):
                obs["verified_source_statements"] = [product, product | dict(
                    claim_id="nonbuyer", predicate=predicate, object=obj, passage=passage)]
                self.assertEqual(readiness(context, obs)["status"], "unrelated")
        obs["verified_source_statements"] = [product | {"object": "hospital bed"}]
        self.assertEqual(readiness(context, obs)["status"], "needs_evidence")
        obs["search_status"] = "api_failed"
        self.assertEqual(readiness(context, obs)["status"], "technical_failure")

    def test_review_block_and_events_survive_reimport_and_reopen(self):
        first, second = self.scenes
        with database(self.path) as db:
            import_snapshot(db, self.snapshot)
            set_state(db, self.lead_id, first, review="approved", block=True, unsubscribe=True, expected_state_version=0, reason="Test hold")
        with database(self.path) as db, patch("contacts.find_channels") as finder:
            import_snapshot(db, self.snapshot)
            self.assertEqual(scenario_row(db, self.lead_id, first)["review"], "approved")
            other = scenario_row(db, self.lead_id, second)
            self.assertEqual(other["review"], "pending")
            self.assertTrue(other["contact_restricted"])
            self.assertTrue(other["unsubscribed"])
            self.assertEqual(other["email_preparation"]["status"], "blocked")
            self.assertEqual(db.execute("SELECT count(*) FROM state_events").fetchone()[0], 3)
            with self.assertRaisesRegex(ValueError, "suppressed"):
                collect_for_scenario(db, self.lead_id, second, pages=2, requests=3)
            finder.assert_not_called()
            set_state(db, self.lead_id, first, block=False, expected_state_version=other["state_version"], reason="Lift manual block")
            self.assertTrue(scenario_row(db, self.lead_id, second)["contact_restricted"])

    def test_supplier_and_product_ids_isolate_eligibility_and_legacy_rows(self):
        example = deepcopy(self.lead)
        example["supplier_id"] = "other"
        example["prospect_id"] = digest(["other", self.domain])
        scene = deepcopy(example["scenarios"][self.scenes[0]])
        scene["product_id"] = "beds"
        scene["observations"]["run"]["context"].update(
            supplier_id="other", product=dict(product_id="beds", name="hospital bed"))
        scope = {k: scene[k] for k in ("product_id", "mode", "target_markets")}
        scene_id = digest(scope)
        example["scenarios"] = {scene_id: scene}
        self.snapshot["prospects"].append(example)
        with database(self.path) as db, patch("contacts.find_channels") as finder:
            import_snapshot(db, self.snapshot, rule="legacy")
            old = scenario_row(db, self.lead_id, self.scenes[0])
            self.assertEqual(old["observations"][0]["status"], "ready")
            self.assertEqual(old["preparation"], "find_contact_with_review")
            set_state(db, self.lead_id, self.scenes[0], review="declined", block=True, expected_state_version=0, reason="Test")
            import_snapshot(db, self.snapshot)
            other = scenario_row(db, example["prospect_id"], scene_id)
            self.assertFalse(other["contact_restricted"])
            self.assertEqual(other["preparation"], "needs_evidence")
            with self.assertRaisesRegex(ValueError, "not eligible"):
                collect_for_scenario(db, example["prospect_id"], scene_id, pages=2, requests=3, probe=True)
            finder.assert_not_called()
            self.assertEqual(scenario_row(db, self.lead_id, self.scenes[0])["review"], "declined")

    def test_first_party_channels_deduplicate_but_keep_each_scenario_source(self):
        def serve(request):
            path = request.url.path
            if path == "/robots.txt":
                return httpx.Response(200, text="User-agent: *\nDisallow: /restricted")
            html = """<a href="/contact">Contact</a><a href="/restricted">Contact us</a>"""
            if path == "/contact":
                html = """<h1>Contact</h1><footer><p>Buyer GmbH</p><p>USt-ID: DE111222333</p></footer><a href="mailto:sales@buyer.example">Sales</a>
                    <a href="mailto:procurement@buyer.example">Purchasing</a>
                    <p>firstname.surname@buyer.example info@third.example</p>
                    <form action="https://third.example/api"><textarea name="message"></textarea></form>
                    <form action="/contact"><textarea name="message"></textarea></form>"""
            return httpx.Response(200, text=html, headers={"content-type": "text/html"})

        with database(self.path) as db:
            import_snapshot(db, self.snapshot)
            for scene in self.scenes:
                client = httpx.Client(transport=httpx.MockTransport(serve))
                with patch("research_fetch.httpx.Client", return_value=client):
                    result = collect_for_scenario(db, self.lead_id, scene, pages=3, requests=4)
                self.assertEqual(len(result["requests"]), 3)
                self.assertFalse(result["errors"])  # Stop once the operator and mailbox are both confirmed.
                self.assertEqual({r["kind"] for r in result["channels"]},
                                 {"contact_page", "contact_form", "business_email"})
                emails = [r for r in result["channels"] if r["kind"] == "business_email"]
                self.assertEqual({r["department"] for r in emails}, {"sales", "purchasing"})
                self.assertTrue(all(r["deliverability"] == "not_tested" for r in emails))
            import_snapshot(db, self.snapshot)
            self.assertEqual(db.execute("SELECT count(*) FROM channels").fetchone()[0], 4)
            self.assertEqual(db.execute("SELECT count(*) FROM channel_sources").fetchone()[0], 8)
            with patch("contacts.find_channels") as finder:
                reused = collect_for_scenario(db, self.lead_id, self.scenes[0], pages=3, requests=4)
                self.assertEqual((reused["status"], reused["requests"]), ("reused", []))
                finder.assert_not_called()
            row = scenario_row(db, self.lead_id, self.scenes[0])
            self.assertEqual(row["email_preparation"]["status"], "not_assessed")
            self.assertEqual(sum(v["channels"] for v in row["channel_verification"]), 4)

    def test_tampered_source_rolls_back_import(self):
        obs = next(iter(self.lead["scenarios"].values()))["observations"]["run"]
        obs["verified_source_statements"][0]["start"] += 1
        with self.assertRaisesRegex(ValueError, "Invalid source statement"):
            with database(self.path) as db:
                import_snapshot(db, self.snapshot)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM prospects").fetchone()[0], 0)
