import csv
import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from unittest.mock import patch

with patch("dotenv.load_dotenv"):
    import discover
    from extractor import verify
    from facts import review_claim, verify_claims
    from fetcher import Page
    from followup import incorporate_page, plan_page
    from policy import decide
    from profiles import load_context
    from run_store import ScreenStore
    from schemas import CompanyProfile
    from sources import SearchHit, SourceSnapshot, fragments, search_sources
    from tests.test_discovery_profiles import FIXTURE_FACTS, mock_excerpts

ROOT = Path(__file__).resolve().parents[1]
DOMAIN = "catalogue.example"


def proposed(span, predicate, obj, subject=None, **scope):
    return {"subject": subject or {"kind": "site_operator"}, "predicate": predicate, "object": obj,
            "fragment_id": span.fragment_id, **scope}


class FactWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.ctx = load_context("demo-led", "compact", "brand_distribution", directory=ROOT / "profiles")
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.out = Path(self.directory.name)
        for name in ("socket.socket.connect", "socket.getaddrinfo"):
            deny = patch(name, side_effect=AssertionError("unexpected network"))
            deny.start()
            self.addCleanup(deny.stop)

    def test_multi_hit_csv_and_evidence_selected_url(self):
        urls = [f"https://{DOMAIN}/{p}" for p in ("brands", "catalog/downlight", "shipping", "other")]
        results = [{"url": u, "title": t, "snippet": s} for u, t, s in zip(
            urls, ["Brand directory", "LED downlights", "Service area", "Not sent"],
            ["Trade wholesaler of independent brands.", "", "We ship to France.", "Fourth search excerpt."])]
        queries = [discover.Query(query=q, target_market="France", angle="trade", language="en") for q in ("q1 France", "q2 France")]
        scope = {"supplier_id": "demo-led", "product_id": "compact", "mode": "brand_distribution", "run_id": "fixture"}
        with patch("discover.generate_queries", return_value=(queries, discover.llm.LLMUsage())), \
                patch("discover.search_mod.search", side_effect=[results, [results[1]]]), \
                patch("discover.time.sleep"), redirect_stdout(io.StringIO()):
            discover.run_search(self.ctx, "test", self.out, scope)
        row, = discover.load_candidates(self.out / "candidates_test.csv", scope)
        hits = row["search_hits"]
        self.assertEqual([(h.url, h.rank, h.query_index) for h in hits],
                         [(u, i, 1) for i, u in enumerate(urls, 1)] + [(urls[1], 1, 2)])
        self.assertEqual((row["hit_count"], hits[-1].query, hits[-1].target_market), (2, "q2 France", "France"))
        store = ScreenStore(self.out, 1)
        with patch("discover.llm.call_structured", side_effect=mock_excerpts(FIXTURE_FACTS)) as model:
            usage = discover._prescreen_batch(self.ctx, [row], self.out, store)
            self.assertNotIn("Fourth search excerpt", model.call_args.args[1])
            self.assertEqual((usage.attempts, row["assessment"]["decision"]["next_action"]), (1, "research"))
            self.assertEqual(discover.research_entry_url(row), urls[1])
            copy, = discover.load_candidates(self.out / "candidates_test.csv", scope)
            self.assertEqual(discover._prescreen_batch(self.ctx, [copy], self.out, store).attempts, 0)
            self.assertEqual(row["assessment"], copy["assessment"])
            model.assert_called_once()
        with closing(sqlite3.connect(store.path)) as db:
            artifact = json.loads(db.execute("SELECT artifact FROM candidates").fetchone()[0])
            self.assertEqual((len(artifact["hits"]), len(artifact["sources"])), (5, 4))
            self.assertTrue(all(f["source_id"] in {s["source_id"] for s in artifact["sources"]}
                                for f in artifact["fragments"]))
            self.assertEqual(db.execute("SELECT state,input_tokens,output_tokens FROM calls").fetchall(), [("returned", 11, 7)])

    def test_missing_url_is_explicit_and_mismatched_original_url_is_rejected(self):
        path = self.out / "old.csv"
        row = [DOMAIN, f"https://{DOMAIN}/", "old title", "old text"]
        with path.open("w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["domain", "homepage", "title", "snippet"])
            w.writerow(row)
        old, = discover.load_candidates(path, {})
        source, = search_sources(old)
        self.assertEqual((source.original_url, source.accessed_url, source.observed_at), (None, None, None))
        with path.open("w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["domain", "homepage", "title", "snippet", "search_hits"])
            w.writerow(row + [json.dumps([{"url": "https://other.example/", "title": "", "snippet": ""}])])
        with self.assertRaises(ValueError):
            discover.load_candidates(path, {})

    def test_located_claims_are_individually_applicable_and_directional(self):
        text = ("Distributor Portal. Pour les professionnels. We manufacture LED downlights. We are a wholesaler. "
                "We are a manufacturer. We stock independent brands. Our partners ship to France. We import switches.")
        source = SourceSnapshot.from_page(DOMAIN, None, f"https://{DOMAIN}/", "", text)
        spans = fragments([source])
        specs = [(0, "resells_brands", "Distributor Portal"), (1, "purchases_goods", "professionnels"),
                 (2, "manufactures", "LED downlights"), (3, "operates_as", "wholesaler"),
                 (4, "operates_as", "manufacturer"), (5, "resells_brands", "independent brands"),
                 (6, "ships_to", "France")]
        proposals = [proposed(spans[i], p, o) for i, p, o in specs]
        proposals.extend([proposed(spans[-1], "purchases_goods", "switches", {"kind": "named_company", "name": ""}),
                          proposed(spans[1], "ships_to", "Japan"), {"bad": "item"}])
        claims, errors = verify_claims(DOMAIN, [source], spans, proposals)
        self.assertEqual([c.semantic_status for c in claims], ["needs_review", "needs_review", "supported", "supported",
                                                               "supported", "supported", "needs_review", "needs_review"])
        self.assertCountEqual([e["reason"] for e in errors], ["unlocated_argument", "invalid_relation_schema"])
        self.assertFalse(claims[-1].applicable)
        self.assertEqual({c.object for c in claims if c.predicate == "operates_as"}, {"manufacturer", "wholesaler"})
        self.assertIn("market", decide(self.ctx, DOMAIN, claims).gaps)

    def test_archived_passages_do_not_establish_claimed_buying_direction(self):
        cases = [
            ("Pour les professionnels", "resells_brands", "professionnels"),
            ("Distributor Portal", "purchases_goods", "Distributor Portal"),
            ("Namioty Marabut - polski producent namiotów", "commissions_manufacture", "namiotów"),
            ("Benross has a huge range of wholesale camping equipment, including Milestone brand tents",
             "owns_brand", "Milestone"),
            ("We commission a study of manufacturers", "commissions_manufacture", "manufacturers"),
            ("We stock accessories for independent brands", "resells_brands", "independent brands"),
        ]
        for text, predicate, obj in cases:
            with self.subTest(text=text):
                source = SourceSnapshot.from_page(DOMAIN, None, f"https://{DOMAIN}/", "", text)
                span, = fragments([source])
                claims, errors = verify_claims(DOMAIN, [source], [span], [proposed(span, predicate, obj)])
                self.assertFalse(errors)
                self.assertTrue(claims[0].located)
                self.assertEqual(claims[0].semantic_status, "needs_review")
                decision = decide(self.ctx, DOMAIN, claims)
                self.assertFalse(decision.support_ids or decision.counter_ids)
                self.assertEqual(decision.next_action, "hold")

    def test_shipping_alone_and_manufacturing_alone_do_not_decide_oem(self):
        tents = load_context("demo-tents", "compact", "oem", directory=ROOT / "profiles")
        source = SourceSnapshot.from_page(DOMAIN, None, f"https://{DOMAIN}/", "",
                                          "Free shipping within Germany — EU shipping from €19. We manufacture backpacking tents.")
        spans = fragments([source])
        claims, errors = verify_claims(DOMAIN, [source], spans, [proposed(spans[0], "ships_to", "Germany"),
                                                                 proposed(spans[1], "manufactures", "backpacking tents")])
        decision = decide(tents, DOMAIN, claims)
        self.assertFalse(errors)
        self.assertNotIn("market", decision.gaps)
        self.assertIn("channel", decision.gaps)
        self.assertEqual((decision.label, decision.next_action), ("unsure", "check_channel"))

    def test_semantic_review_replay_supplement_and_revocation(self):
        row = {"domain": DOMAIN, "title": "LED downlights", "snippet": "Trade wholesaler of independent brands."}
        sources = search_sources(row)
        spans = fragments(sources)
        prior, _ = verify_claims(DOMAIN, sources, spans, [proposed(spans[0], "lists_product", "LED downlights"),
                                                          proposed(spans[1], "resells_brands", "independent brands")])
        initial = decide(self.ctx, DOMAIN, prior)
        url = f"https://{DOMAIN}/shipping"
        hits = [SearchHit(url=url, title="", snippet="")]
        self.assertIsNone(plan_page(DOMAIN, initial, hits))
        self.assertIsNone(plan_page(DOMAIN, initial, hits, page_budget=2, already_attempted=True))
        self.assertEqual(plan_page(DOMAIN, initial, hits, page_budget=1).url, url)
        page = SourceSnapshot.from_page(DOMAIN, url, url, "", "We ship to France.")
        span, = fragments([page])
        proposals = [proposed(span, "ships_to", "France")]
        claims, new, _ = incorporate_page(self.ctx, DOMAIN, prior, page, proposals)
        self.assertEqual(new.next_action, "research")
        claims[-1] = review_claim(claims[-1], "reviewer", supported=False)
        updated, revised, _ = incorporate_page(self.ctx, DOMAIN, claims, page, proposals)
        self.assertEqual((revised.next_action, len(updated)), ("check_market", 3))
        self.assertNotIn(claims[-1].claim_id, revised.support_ids)
        unrelated = page.model_copy(update={"accessed_url": "https://unrelated.example/shipping"})
        span, = fragments([unrelated])
        _, unchanged, _ = incorporate_page(self.ctx, DOMAIN, prior, unrelated, [proposed(span, "ships_to", "France")])
        self.assertEqual(unchanged, initial)

    def test_hard_profile_exclusion_requires_review_and_matching_context(self):
        source = SourceSnapshot.from_page(DOMAIN, None, f"https://{DOMAIN}/", "", "Electrical installation services only.")
        span, = fragments([source])
        claims, _ = verify_claims(DOMAIN, [source], [span], [proposed(span, "only_offers", "Electrical installation services")])
        self.assertEqual(decide(self.ctx, DOMAIN, claims).label, "unsure")
        trusted = review_claim(claims[0], "reviewer", supported=True, exclusion_rule=self.ctx.exclusions[0])
        self.assertEqual(decide(self.ctx, DOMAIN, [trusted]).counter_ids, [trusted.claim_id])
        self.assertEqual(decide(self.ctx, DOMAIN, [trusted]).label, "excluded")
        other = self.ctx.model_copy(update={"exclusions": ["different criterion"]})
        self.assertEqual(decide(other, DOMAIN, [trusted]).label, "unsure")

    def test_hard_call_limit_crash_and_unknown_usage(self):
        store = ScreenStore(self.out, 1)
        store.start("interrupted", [DOMAIN])
        call = store.reserve_call("interrupted")
        with self.assertRaises(RuntimeError):
            store.start("interrupted", [DOMAIN])
        store.settle_call(call, None, "TimeoutError")
        with self.assertRaisesRegex(RuntimeError,"核对"):
            store.reserve_call("interrupted")
        row = {"domain": DOMAIN, "title": "title", "snippet": "snippet"}
        with patch("discover.llm.call_structured") as model:
            usage = discover._prescreen_batch(self.ctx, [row], self.out, store)
            self.assertEqual((usage.attempts, row["prescreen_status"], row["prescreen_label"]), (0, "api_failed", ""))
            model.assert_not_called()
        with closing(sqlite3.connect(store.path)) as db:
            self.assertEqual(db.execute("SELECT state,input_tokens,estimated_usd FROM calls").fetchall(), [("unknown_cost", None, None)])

    def test_partial_response_retries_only_missing_and_ambiguous_ids(self):
        rows = [{"domain": f"{name}.example", "title": name, "snippet": ""} for name in ("first", "second", "third")]
        a, b, c = (r["domain"] for r in rows)
        def item(domain):
            return {"domain": domain, "claims": []}
        first = discover.llm.LLMResult({"items": [item(b), item(a), item("extra"), item(b), {}]}, 5, 2, "mock")
        second = discover.llm.LLMResult({"items": [item(c), item(b)]}, 3, 1, "mock")
        store = ScreenStore(self.out, 2)
        with patch("discover.llm.call_structured", side_effect=[first, second]) as model:
            usage = discover._prescreen_batch(self.ctx, rows, self.out, store)
            requests = [json.loads(call.args[1].rsplit("\n", 1)[1]) for call in model.call_args_list]
            self.assertEqual(requests[1], requests[0][1:])
            self.assertEqual((usage.attempts, usage.input_tokens, usage.output_tokens), (2, 8, 3))
            self.assertTrue(all(r["prescreen_status"] == "ok" for r in rows))
            self.assertEqual(discover._prescreen_batch(self.ctx, rows, self.out, store).attempts, 0)
        log, = (self.out / "diagnostics").glob("prescreen_items_*.json")
        self.assertEqual(json.loads(log.read_text("utf-8"))["coverage"], {
            "missing": [c], "duplicate": [b], "unknown": ["extra"], "unidentified_item_indexes": [4]})
        with closing(sqlite3.connect(store.path)) as db:
            self.assertEqual(db.execute("select count(*) from calls").fetchone(), (2,))
            self.assertCountEqual([v for v, in db.execute("select candidate_id from candidates")], [a, b, c])

    def test_missing_id_remains_technical_when_retry_fails_or_budget_is_spent(self):
        for limit, retry_error in [(1, False), (4, False), (4, True)]:
            with self.subTest(limit=limit, retry_error=retry_error), tempfile.TemporaryDirectory() as directory:
                out = Path(directory)
                rows = [{"domain": d, "title": d, "snippet": ""} for d in ("a.example", "b.example")]
                first = {"items": [{"domain": "a.example", "claims": []}]}
                # A previously accepted ID is an unknown ID in a repair response.
                result = discover.llm.LLMResult(first, 1, 1, "mock")
                with patch("discover.llm.call_structured", side_effect=[
                    result, TimeoutError("offline") if retry_error else result
                ]) as model:
                    usage = discover._prescreen_batch(self.ctx, rows, out, ScreenStore(out, limit))
                self.assertEqual((model.call_count, usage.attempts), (min(limit, 2), min(limit, 2)))
                self.assertEqual(usage.unknown_usage_attempts, int(retry_error))
                self.assertEqual(rows[0]["prescreen_status"], "ok")
                self.assertEqual(rows[1]["prescreen_status"], "api_failed" if retry_error else "invalid_output")
                self.assertFalse(rows[1]["prescreen_label"])
                self.assertNotIn("assessment", rows[1])
                if not retry_error:
                    self.assertIn("缺少候选 ID", rows[1]["prescreen_reason"])

    def test_unknown_only_is_logged_without_resending_accepted_rows(self):
        row = {"domain": DOMAIN, "title": "title", "snippet": ""}
        items = [{"domain": d, "claims": []} for d in (DOMAIN, "unknown.example")]
        with patch("discover.llm.call_structured", return_value=discover.llm.LLMResult({"items": items}, 1, 1, "mock")) as model:
            discover._prescreen_batch(self.ctx, [row], self.out)
            model.assert_called_once()
        self.assertEqual(row["prescreen_status"], "ok")
        log, = (self.out / "diagnostics").glob("prescreen_items_*.json")
        self.assertEqual(json.loads(log.read_text("utf-8"))["coverage"]["unknown"], ["unknown.example"])

    def test_batch_size_guard_and_truncation_do_not_trigger_paid_retries(self):
        row = {"domain": DOMAIN, "title": "LED downlights", "snippet": ""}
        with patch("screening.MAX_BATCH_INPUT_BYTES", 8), patch("discover.llm.call_structured") as model:
            discover._prescreen_batch(self.ctx, [row], None)
            self.assertEqual(row["prescreen_status"], "input_too_large")
            model.assert_not_called()
        error = discover.llm.LLMOutputError("truncated", "partial", "length", 4, 5)
        with patch("discover.llm.call_structured", side_effect=error) as model:
            usage = discover._prescreen_batch(self.ctx, [row], self.out)
            self.assertEqual((usage.attempts, usage.input_tokens, row["prescreen_status"]), (1, 5, "invalid_output"))
            model.assert_called_once()

    def test_mixed_valid_and_unlocated_facts_survive_in_run_artifact(self):
        from screening import prepare
        row = {"domain": DOMAIN, "title": "LED downlights", "snippet": ""}
        inputs, _ = prepare([row], self.ctx)
        span, = inputs[DOMAIN][1]
        valid = proposed(span, "lists_product", "LED downlights")
        invalid = valid | {"fragment_id": "absent"}
        response = discover.llm.LLMResult({"items": [{"domain": DOMAIN, "claims": [invalid, valid]}]}, None, None, "mock")
        store = ScreenStore(self.out, 1)
        with patch("discover.llm.call_structured", return_value=response) as model:
            usage = discover._prescreen_batch(self.ctx, [row], self.out, store)
            self.assertEqual((usage.unknown_usage_attempts, row["prescreen_status"]), (1, "ok"))
            model.assert_called_once()
        decision = row["assessment"]["decision"]
        self.assertEqual(decision["support_ids"], [row["assessment"]["claims"][0]["claim_id"]])
        self.assertEqual(row["assessment"]["rejected"][0]["reason"], "unlocated_fragment")
        self.assertEqual(decision["next_action"], "hold")

    def test_concurrent_batches_share_one_call_budget(self):
        rows = [{"domain": f"b{i}.example", "title": "LED downlights", "snippet": ""} for i in range(4)]
        store = ScreenStore(self.out, 1)
        with patch("discover.llm.call_structured", side_effect=mock_excerpts(FIXTURE_FACTS)) as model:
            usage = discover.prescreen(self.ctx, rows, 1, 4, self.out, store)
        self.assertEqual((model.call_count, usage.attempts), (1, 1))
        self.assertCountEqual([c["prescreen_status"] for c in rows], ["ok"] + ["budget_exhausted"] * 3)

    def test_invalid_deep_evidence_cannot_publish_old_score(self):
        url = f"https://{DOMAIN}/"
        profile = CompanyProfile(company_name=None, country=None, business_type="brand", main_products=[],
                                 imports_from_abroad=None, match_score=99, confidence="high", match_reasons=["buy"],
                                 risks=[], evidence=[{"claim": "x", "source_url": u, "quote": q} for u, q in
                                                     [(url, "we sell"), (url, "we ... buy"), (url + "fake", "quote")]])
        result, checks = verify(profile, [Page(url, "", "We sell bulbs.")])
        self.assertEqual([e.quote for e in result.evidence], ["we sell"])
        self.assertEqual((checks.bad_url, checks.quote_not_found), (1, 1))
        self.assertEqual((result.match_score, result.confidence, result.match_reasons), (None, None, []))
