import csv
import io
import json
import os
import re
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

with patch("dotenv.load_dotenv"):
    import discover
    import research
    from fetcher import FetchResult, Page
    from llm import LLMOutputError, LLMResult
    from profiles import load_context
    from schemas import ResearchResult


ROOT = Path(__file__).resolve().parents[1]
DOMAIN = "buyer.example"
URL = f"https://{DOMAIN}/"
LED = ("--supplier", "demo-led", "--product", "compact", "--mode", "brand_distribution")
TENTS = ("--supplier", "demo-tents", "--product", "compact", "--mode", "oem")


def read_csv(path):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.DictReader(stream))


def response(data):
    return LLMResult(data, 11, 7, "offline")


PRODUCTS = "LED downlights. projecteur LED. backpacking tents. legacy keyword."
ACTIVITY = ("Trade wholesaler of independent brands. We commission factories to manufacture. We are a brand. "
            "We are an importer. We ship to France. We ship to Germany. We ship to Spain.")
FIXTURE_FACTS = (
    *[("lists_product", p) for p in PRODUCTS.rstrip(".").split(". ")],
    ("resells_brands", "independent brands"), ("commissions_manufacture", "factories"),
    ("operates_as", "brand"), ("operates_as", "importer"),
    *[("ships_to", m) for m in ("France", "Germany", "Spain")],
)


def mock_excerpts(annotations):
    """Replay annotated literal arguments from the actual visible fragments. Policy assigns all labels."""
    def extract(system, user, tool_name, *args, **kwargs):
        assert tool_name == "submit_prescreen"
        records = json.loads(user.split("候选来源（JSON）：\n")[1])
        items = []
        for entry in records:
            claims = [{"subject": {"kind": "site_operator"}, "predicate": predicate, "object": literal,
                       "fragment_id": f["id"]}
                      for f in entry["fragments"] for predicate, literal in annotations if literal in f["text"]]
            items.append({"domain": entry["domain"], "claims": claims})
        return response({"items": items})
    return extract


class DiscoveryProfilesTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(temp.name)
        Path("profiles").mkdir()
        for name in ("demo-led", "demo-tents"):
            shutil.copyfile(ROOT / "profiles" / f"{name}.json", Path("profiles") / f"{name}.json")
        Path("icp.json").write_text(json.dumps({
            "our_products": "fixture legacy product", "product_keywords": ["legacy keyword"],
            "target_markets": ["Spain"], "target_customer_types": ["importer"],
        }), encoding="utf-8")
        self.mock("socket.socket.connect", side_effect=AssertionError("network"))
        self.mock("socket.getaddrinfo", side_effect=AssertionError("DNS"))
        self.mock("discover.time.sleep")
        self.labels = self.mock("discover.load_eval_labels", return_value={DOMAIN: "LEGACY_ONLY"})
        self.search = self.mock("discover.search_mod.search", return_value=[
            {"url": URL, "title": PRODUCTS, "snippet": ACTIVITY},
        ])
        self.fetch = self.mock("research.fetch_site", return_value=FetchResult(pages=[
            Page(URL, "Buyer", "We distribute products.")]))
        self.screen = None
        self.queries = response({"queries": [{"query": "fixture query", "angle": "role", "language": "local"}]})
        self.discovery_llm = self.mock("discover.llm.call_structured", side_effect=self.discovery_response)
        self.deep_llm = self.mock("extractor.call_structured", return_value=response({
            "company_name": "Fixture", "country": None, "business_type": "distributor",
            "main_products": [], "imports_from_abroad": None, "match_score": 55,
            "match_reasons": [], "risks": [], "evidence": [], "confidence": "low",
        }))

    def mock(self, name, **kwargs):
        patcher = patch(name, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def discovery_response(self, system, user, tool_name, *args, **kwargs):
        if tool_name == "submit_queries":
            if '"mode":' in user:
                scene = json.loads(user.split("：\n", 1)[1].split("\n合作依据：", 1)[0])
                term = f"{scene['product']['keywords'][0]} {scene['mode']}"
                return response({"queries": [{"query": term, "language": {"Germany":"de","France":"fr"}[scene["target_markets"][0]], "angle": "fixture",
                                              "target_market": scene["target_markets"][0]}]})
            return self.queries
        self.assertEqual(tool_name, "submit_prescreen")
        return self.screen or mock_excerpts(FIXTURE_FACTS)(system, user, tool_name)

    def cli(self, *args):
        stdout = io.StringIO()
        with patch.object(sys, "argv", ["discover.py", "--workers", "1", *args]), redirect_stdout(stdout):
            discover.main()
        path = Path(stdout.getvalue().splitlines()[-1].removeprefix("输出："))
        self.assertTrue(path.is_file())
        return path

    def test_planned_budget_moves_past_low_yield_routes_and_archives_duplicates(self):
        context = load_context("demo-led", "compact", "brand_distribution")
        def query(route, index):
            return discover.Query(query=f"{route} {index} France", language="fr",
                                  angle=f"{route} | direction", target_market="France")
        plan = [query("catalogue", 1), query("catalogue", 2), query("specialist", 1), query("specialist", 2)]
        def hits(term, limit):
            if term.startswith("catalogue"):
                return [dict(url=URL, title="Hospital supplies", snippet="beds")]
            return [dict(url="https://led.example/shop", title="LED downlights", snippet="product range")] * 2
        self.search.side_effect = hits
        out = Path("output")
        with patch("discover.generate_queries", return_value=(plan, discover.llm.LLMUsage())):
            result = discover.run_search(context, "fixture", out, {"supplier_id": "demo-led"}, strategy="planned")
        self.assertEqual(result["search_calls"], 3)
        rows = read_csv(out / "queries_fixture.csv")
        self.assertEqual([r["query"] for r in rows], [plan[i].query for i in (0, 2, 3)])
        self.assertEqual([r["duplicate_hits"] for r in rows], ["0", "1", "2"])
        self.assertEqual(len((out / "search_responses_fixture.jsonl").read_text("utf8").splitlines()), 3)

    def test_operator_uses_existing_budget_to_exclude_saturated_sites(self):
        ctx = load_context("demo-led", "compact", "brand_distribution")
        queries = [discover.Query(query=f"catalogue {n} France", language="fr",
                                  angle=f"role{n}", target_market="France") for n in range(3)]
        self.search.return_value = [dict(url=URL, title="LED downlight", snippet="")]
        with patch("discover.generate_queries", return_value=(queries, discover.llm.LLMUsage())):
            discover.run_search(ctx, "budget", Path("budget"), {"supplier_id":ctx.supplier_id}, strategy="operator")
        first, second, third = self.search.call_args_list
        self.assertNotIn(DOMAIN, second.kwargs["exclude_domains"])
        self.assertIn(DOMAIN, third.kwargs["exclude_domains"])
        self.assertIn(discover.BLOCKED_DOMAINS[0], first.kwargs["exclude_domains"])

    def seed_csv(self):
        path = Path("seeds.csv")
        with path.open("w", newline="", encoding="utf-8-sig") as stream:
            w = csv.writer(stream)
            w.writerow(["domain", "homepage", "title", "snippet", "hit_count", "in_eval_set", "status"])
            w.writerow([DOMAIN, URL, PRODUCTS, ACTIVITY, 1, "LEGACY_ONLY", "screened_out"])
        return str(path)

    def sites_csv(self, sites):
        path = Path("sites.csv")
        with path.open("w", newline="", encoding="utf-8-sig") as stream:
            writer = csv.writer(stream)
            writer.writerow(["domain", "homepage", "title", "snippet", "hit_count"])
            for domain, homepage, hits in sites:
                writer.writerow([domain, homepage, PRODUCTS, ACTIVITY, hits])
        return str(path)

    def test_context_across_search_screen_research_and_output(self):
        generate = self.mock("discover.generate_queries", wraps=discover.generate_queries)
        screen = self.mock("discover._prescreen_batch", wraps=discover._prescreen_batch)
        deep = self.mock("discover.research_company", wraps=research.research_company)
        saved = {}
        cases = [(TENTS, "委托制造"), (LED, "第三方品牌组合"), ((*LED[:-1], "wholesale"), "批量采购成品"),
                 (("--supplier", "demo-led", "--product", "flood", "--mode", "brand_distribution"), "第三方品牌组合"),
                 (LED, "第三方品牌组合")]
        for options, signal in cases:
            with self.subTest(options=options):
                self.discovery_llm.reset_mock()
                path = self.cli(*options, "--max-research", "1")
                context = generate.call_args.args[0]
                self.assertIs(context, screen.call_args.args[0])
                self.assertIs(context, deep.call_args.args[1])
                expected = load_context(options[1], options[3], options[5])
                self.assertEqual(context, expected)
                self.assertEqual(len(self.discovery_llm.call_args_list), 2)
                for call in self.discovery_llm.call_args_list:
                    prompt = call.args[1]
                    self.assertIn(expected.model_dump_json(indent=2), prompt)
                    self.assertIn(signal, prompt)
                    if options == LED:
                        for stale in ("帐篷", "露营", "Dutch", "Polish", "委托制造"):
                            self.assertNotIn(stale, prompt)
                term = f"{expected.product.keywords[0]} {expected.mode} {expected.target_markets[0]}"
                self.search.assert_called_with(term, discover.config.SEARCH_MAX_RESULTS)
                self.fetch.assert_called_with(URL, expected.product.keywords)
                self.assertIn(expected.model_dump_json(indent=2), self.deep_llm.call_args.kwargs["user"])

                row, = read_csv(path)
                directory = path.parent
                self.assertEqual(directory, Path("results/runs") / options[1] / options[3] / row["run_id"])
                self.assertEqual((row["mode"], row["status"]), (options[5], "researched"))
                manifest = json.loads((directory / "run.json").read_text("utf-8"))
                self.assertEqual(manifest["context"], expected.model_dump())
                company = directory / "companies" / row["research_run_id"] / "result.json"
                self.assertEqual(ResearchResult.model_validate_json(company.read_text("utf-8")).context, expected)
                for prefix in ("queries", "candidates"):
                    item, = read_csv(next(directory.glob(f"{prefix}_*.csv")))
                    self.assertEqual(item["run_id"], row["run_id"])
                    self.assertNotIn("in_eval_set", item)
                self.assertNotIn(path, saved)
                saved[path] = path.read_bytes()
        self.labels.assert_not_called()
        self.assertEqual(len({path.parent.name for path in saved}), len(cases))
        for path, original in saved.items():
            self.assertEqual(path.read_bytes(), original)

    def test_market_on_tavily_request_and_in_saved_queries(self):
        # Capture the actual HTTP payload with a fixed Tavily response, including duplicate hits.
        self.search.side_effect = discover.search_mod._tavily
        post = self.mock("search.httpx.post")
        hit = {"url": URL, "title": "Fixture product", "content": "Public product listing"}
        post.return_value.json.return_value = {"results": [hit, hit]}
        fr = {"query": "grossiste spots", "target_market": "France", "language": "fr", "angle": "grossiste"}
        de = {"query": "Leuchten Großhandel", "target_market": "Germany", "language": "de", "angle": "Handel"}
        jp = {"query": "照明器具 卸売", "target_market": "Japan", "language": "ja", "angle": "卸売"}
        cases = [
            (["France"], 1, [fr], ["grossiste spots France"]),
            (["Germany"], 1, [de], ["Leuchten Großhandel Germany"]),
            (["Japan"], 1, [jp], ["照明器具 卸売 Japan"]),
            (["France", "Germany", "Japan"], 4,
             [jp, fr, de, fr | {"query": "spots encastrés France"}, fr],
             ["照明器具 卸売 Japan", "grossiste spots France", "Leuchten Großhandel Germany", "spots encastrés France"]),
            (["France", "Germany", "Japan"], 2, [de, fr], ["Leuchten Großhandel Germany", "grossiste spots France"]),
        ]
        for markets, budget, drafts, expected in cases:
            with self.subTest(markets=markets, budget=budget):
                post.reset_mock()
                self.discovery_llm.reset_mock()
                self.discovery_llm.side_effect = None
                self.discovery_llm.return_value = response({"queries": drafts})
                ctx = load_context("demo-led", "compact", "brand_distribution").model_copy(update={"target_markets": markets})
                out = Path("captured")
                with patch.object(discover.config, "DISCOVER_NUM_QUERIES", budget), redirect_stdout(io.StringIO()), \
                        patch.dict(os.environ, {"TAVILY_API_KEY": "offline-fixture"}):
                    discover.run_search(ctx, "offline", out, {"supplier_id": ctx.supplier_id})
                sent = [call.kwargs["json"]["query"] for call in post.call_args_list]
                self.assertEqual(sent, expected)
                self.discovery_llm.assert_called_once()
                query_rows = read_csv(out / "queries_offline.csv")
                self.assertEqual([r["query"] for r in query_rows], sent)
                self.assertEqual([r["target_market"] for r in query_rows], [d["target_market"] for d in drafts[:budget]])
                candidate, = read_csv(out / "candidates_offline.csv")
                self.assertEqual((candidate["hit_count"], candidate["source_queries"]), (str(budget), " | ".join(sent)))

    def test_invalid_market_allocation_stops_before_search(self):
        ctx = load_context("demo-led", "compact", "brand_distribution").model_copy(
            update={"target_markets": ["France", "Germany"]})
        fr = {"query": "grossiste", "target_market": "France", "angle": "distribution", "language": "fr"}
        de = fr | {"query": "Großhandel", "target_market": "Germany", "language": "de"}
        for drafts in ([fr, fr], [fr | {"language": "de"}, de], [fr | {"target_market": ""}, de], [fr | {"target_market": "Japan"}, de],
                       [fr | {"query": "grossiste Germany"}, de], [fr | {"query": 'grossiste -"France"'}, de]):
            with self.subTest(drafts=drafts):
                self.discovery_llm.side_effect = None
                self.discovery_llm.return_value = response({"queries": drafts})
                with self.assertRaises(ValueError):
                    discover.run_search(ctx, "invalid", Path("failed"), {"supplier_id": ctx.supplier_id})
                self.search.assert_not_called()
        self.assertTrue(list(Path("failed/diagnostics").glob("generate_queries_*.json")))

    def test_archived_excerpts_reach_prescreen_with_evidence_direction_rules(self):
        # Only the titles and first 300 snippet characters visible in the November 23 runs.
        fixture = ROOT / "tests/fixtures/prescreen_search_excerpts.json"
        cases = json.loads(fixture.read_text("utf-8"))
        for options, domains, mode_rules in [
            (TENTS, {"benross.com", "newheights.co.uk", "attwoolls.co.uk", "livefortheoutdoors.com"},
             ("经销某品牌不能证明品牌归属", "品牌商未披露工厂不能证明其外包生产")),
            (LED, {"iuseelite.com", "kfms.fr", "fr.paulmann.com", "dialight.com", "lightstec.com"},
             ("Distributor Portal 只说明有经销商入口", "招募经销商销售自有品牌只涉及下游",
              "列出外部品牌的零部件不能证明代理其成品", "展示自有品牌也不能证明只经营自有品牌")),
        ]:
            with self.subTest(supplier=options[1]):
                batch = cases[options[1]]
                self.assertEqual({r["domain"] for r in batch}, domains)
                ctx = load_context(options[1], options[3], options[5])
                for row in batch:
                    row.update(source_queries="QUERY_IS_NOT_EVIDENCE", in_eval_set="OLD_LABEL")
                # These are observable facts in the archived text, not historical labels.
                self.discovery_llm.side_effect = mock_excerpts([
                    ("offers_product", "Milestone brand tents"), ("publishes_reviews", "our expert test team"),
                    ("recruits_dealers", "Distributor Portal"), ("offers_product", "LED Downlights")])
                discover._prescreen_batch(ctx, batch, None)
                prompt = self.discovery_llm.call_args.args[1]
                for rule in mode_rules:
                    self.assertIn(rule, prompt)
                self.assertNotIn("OLD_LABEL", prompt)
                self.assertNotIn("QUERY_IS_NOT_EVIDENCE", prompt)
                self.assertEqual({r["domain"] for r in json.loads(prompt.split("候选来源（JSON）：\n")[1])}, domains)
                for r in batch:
                    self.assertEqual(r["prescreen_status"], "ok")
                    decision = r["assessment"]["decision"]
                    self.assertNotEqual(decision["next_action"], "research")
                    self.assertFalse(decision["counter_ids"])
                    if r["domain"] == "iuseelite.com":
                        claim, = r["assessment"]["claims"]
                        self.assertEqual((claim["predicate"], claim["semantic_status"]), ("recruits_dealers", "needs_review"))
                    if r["domain"] == "livefortheoutdoors.com":
                        self.assertEqual(r["assessment"]["claims"][0]["predicate"], "publishes_reviews")
        self.fetch.assert_not_called()

    def test_clear_positive_and_negative_evidence_keep_distinct_routing(self):
        snippets = [
            ("Trade wholesaler of independent brands. We ship to France.", "likely_customer", "research"),
            ("Trade wholesaler of independent brands.", "likely_customer", "check_market"),
            ("Distributor Portal. We ship to France.", "unsure", "check_channel"),
            ("We exclusively publish independent editorial reviews.", "irrelevant", "screen_out"),
            ("France.", "unsure", "hold"),
        ]
        self.discovery_llm.side_effect = mock_excerpts([*FIXTURE_FACTS, ("recruits_dealers", "Distributor Portal"),
                                                       ("publishes_reviews", "independent editorial reviews")])
        ctx = load_context("demo-led", "compact", "brand_distribution")
        batch = [{"domain": f"c{i}.example", "title": "LED downlights", "snippet": snippet}
                 for i, (snippet, _, _) in enumerate(snippets)]
        discover._prescreen_batch(ctx, batch, None)
        for row, (_, label, action) in zip(batch, snippets):
            self.assertEqual((row["prescreen_label"], row["assessment"]["decision"]["next_action"]), (label, action))
        self.discovery_llm.assert_called_once()
        self.fetch.assert_not_called()

    def test_candidate_import_strips_labels_and_checks_scope(self):
        path = self.cli(*LED, "--candidates", self.seed_csv(), "--max-research", "1")
        scoped = next(path.parent.glob("candidates_*.csv"))
        repeat = self.cli(*LED, "--candidates", str(scoped))
        self.assertNotEqual(path.parent, repeat.parent)
        self.assertEqual(read_csv(repeat)[0]["status"], "not_researched")
        for file in (path, scoped, repeat):
            self.assertNotIn("LEGACY_ONLY", file.read_text("utf-8-sig"))
        for call in self.discovery_llm.call_args_list:
            self.assertEqual(call.args[2], "submit_prescreen")
            self.assertNotIn("LEGACY_ONLY", call.args[1])
        self.labels.assert_not_called()
        self.search.assert_not_called()
        self.discovery_llm.reset_mock()
        for options in [TENTS, (*LED[:-1], "wholesale"), ("--icp", "icp.json")]:
            with self.subTest(options=options), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                self.cli(*options, "--candidates", str(scoped))
        self.discovery_llm.assert_not_called()

    def test_unverifiable_or_conflicting_evidence_is_invalid_not_business_unsure(self):
        ctx = load_context("demo-led", "compact", "brand_distribution")
        candidate = {"domain": DOMAIN, "title": "Recessed downlights", "snippet": "x" * 300 + " France only"}
        for invalid in ({"predicate": "bogus"}, {"subject": {"kind": "site_operator"}, "predicate": "ships_to",
                                                "fragment_id": "another-source", "object": "France only"}):
            self.discovery_llm.side_effect = None
            self.discovery_llm.return_value = response({"items": [{"domain": DOMAIN, "claims": [invalid]}]})
            row = candidate.copy()
            discover._prescreen_batch(ctx, [row], Path("failed"))
            self.assertEqual((row["prescreen_status"], row["prescreen_label"]), ("invalid_output", ""))
        self.assertEqual(self.discovery_llm.call_count, 2)
        self.fetch.assert_not_called()

    def test_market_evidence_required_only_when_icp_specifies_a_market(self):
        product = "backpacking tents"
        buyer = "We seek manufacturing partners for our own brand"
        row = {"domain": DOMAIN, "title": product, "snippet": buyer}
        self.discovery_llm.side_effect = mock_excerpts([("lists_product", product),
                                                       ("commissions_manufacture", "manufacturing partners")])
        for markets, action in [([], "research"), (["Germany"], "check_market")]:
            ctx = discover.ICP(our_products=product, target_customer_types=["brand"], target_markets=markets)
            candidate = row.copy()
            discover._prescreen_batch(ctx, [candidate], None)
            self.assertEqual(candidate["assessment"]["decision"]["next_action"], action)

    def test_bare_country_and_host_in_title_cannot_establish_either_market_direction(self):
        ctx = load_context("demo-led", "compact", "brand_distribution")
        for predicate in ("ships_to", "refuses_market"):
            row = {"domain": "catalogue.fr", "title": "France | catalogue.fr", "snippet": "We offer LED downlights."}
            self.discovery_llm.side_effect = mock_excerpts([("offers_product", "LED downlights"), (predicate, "France")])
            discover._prescreen_batch(ctx, [row], None)
            self.assertIn("market", row["assessment"]["decision"]["gaps"])
            self.assertEqual(row["prescreen_label"], "unsure")
            self.assertFalse(row["assessment"]["decision"]["counter_ids"])

    def test_legacy_search_and_candidates_keep_file_contract(self):
        path = self.cli("--icp", "icp.json", "--max-research", "1")
        self.assertEqual(path.parent, Path("data/discovered"))
        row, = read_csv(path)
        self.assertEqual(list(row), ["domain", "homepage", "prescreen_label", "prescreen_reason", "status",
                                    "fail_reason", "score", "business_type", "confidence", "country",
                                    "reasons", "emails", "error"])
        self.assertEqual(row["status"], "researched")
        seeds = next(path.parent.glob("candidates_*.csv"))
        self.assertEqual(read_csv(seeds)[0]["in_eval_set"], "LEGACY_ONLY")
        self.search.reset_mock()
        second = self.cli("--candidates", str(seeds), "--max-research", "1")
        self.assertEqual(read_csv(second)[0]["status"], "researched")
        self.search.assert_not_called()
        self.labels.assert_called_once()
        self.assertIn("fixture legacy product", self.deep_llm.call_args.kwargs["user"])

    def test_prescreen_failures_have_no_business_label_or_deep_call(self):
        seeds = self.seed_csv()
        item = {"domain": DOMAIN, "claims": []}
        for bad in (ConnectionError("screen unavailable"), LLMOutputError("bad JSON", "fixture", "stop", 2, 5),
                    response({"wrong": []}), response({"items": []}),
                    response({"items": [item, item]}), response({"items": [{"domain": DOMAIN, "label": "unsure"}]}),
                    response({"items": [item | {"claims": [{"kind": "typo", "quote": "Multiple brands"}]}]}),
                    response({"items": [item | {"claims": [{"kind": "market", "quote": " "}]}]})):
            with self.subTest(bad=type(bad).__name__):
                if isinstance(bad, Exception):
                    self.discovery_llm.side_effect = bad
                else:
                    self.discovery_llm.side_effect = None
                    self.discovery_llm.return_value = bad
                path = self.cli(*LED, "--candidates", seeds)
                row, = read_csv(path)
                status = "api_failed" if isinstance(bad, ConnectionError) else "invalid_output"
                self.assertEqual((row["prescreen_label"], row["prescreen_status"]), ("", status))
                self.assertEqual(row["status"], "prescreen_" + status)
                self.assertEqual(row["research_run_id"], "")
                self.assertTrue(row["fail_reason"])
                self.assertTrue(list((path.parent / "diagnostics").glob("prescreen*.json")))
        self.search.assert_not_called()
        self.fetch.assert_not_called()
        self.deep_llm.assert_not_called()

    def test_legacy_failure_row_links_to_retry_diagnostic(self):
        self.discovery_llm.side_effect = ConnectionError("offline legacy fixture")
        path = self.cli("--candidates", self.seed_csv())
        row, = read_csv(path)
        self.assertEqual((row["status"], row["prescreen_label"]), ("prescreen_api_failed", ""))
        relative = row["fail_reason"].split("；")[-1]
        failure = json.loads((path.parent / relative).read_text("utf-8"))
        self.assertEqual((failure["attempt"], failure["domains"]), (1, [DOMAIN]))
        self.assertEqual(failure["usage"]["unknown_usage_attempts"], 1)
        self.deep_llm.assert_not_called()

    def test_prescreen_outage_for_80_candidates_starts_no_research(self):
        sites = [(f"c{i}.example", f"https://c{i}.example/", 80 - i) for i in range(80)]
        self.discovery_llm.side_effect = TimeoutError("synthetic timeout")
        path = self.cli(*LED, "--candidates", self.sites_csv(sites), "--workers", "4")
        rows = read_csv(path)
        self.assertEqual(len(rows), 80)
        self.assertTrue(all(r["status"] == "prescreen_api_failed" and r["fail_reason"] for r in rows))
        self.assertEqual(len(read_csv(next(path.parent.glob("candidates_*.csv")))), 80)
        self.assertLessEqual(self.discovery_llm.call_count,4)  # Only concurrently reserved calls may finish.
        diagnostics = list((path.parent / "diagnostics").glob("prescreen_*.json"))
        self.assertEqual(len(diagnostics),self.discovery_llm.call_count)
        self.assertTrue(all(json.loads(p.read_text("utf-8"))["attempt"]==1 for p in diagnostics))
        self.assertFalse((path.parent / "companies").exists())
        self.fetch.assert_not_called()
        self.deep_llm.assert_not_called()

    def test_partial_prescreen_only_valid_business_outcomes_compete_for_quota(self):
        sites = [(f"c{i}.example", f"https://c{i}.example/", 8 - i) for i in range(8)]

        def screen(system, user, *args, **kwargs):
            if "c0.example" in user:
                raise LLMOutputError("invalid confirmed output", "{", "stop", 2, 5)
            if "c4.example" not in user:
                return response({"items": []})  # The missing candidate is omitted again on the bounded retry.
            items = mock_excerpts(FIXTURE_FACTS)(system, user, "submit_prescreen").data["items"]
            return response({"items": [items[0], {"domain": "c5.example", "claims": []}, {"domain": "c6.example"}]})
        self.discovery_llm.side_effect = screen
        path = self.cli(*LED, "--candidates", self.sites_csv(sites), "--batch-size", "4", "--max-research", "2")
        rows = {r["domain"]: r for r in read_csv(path)}
        self.assertEqual([call.args[0] for call in self.fetch.call_args_list], [sites[4][1]])
        self.assertEqual(self.discovery_llm.call_count, 4)
        self.assertEqual(self.deep_llm.call_count, 1)
        for index, (domain, _, _) in enumerate(sites):
            row = rows[domain]
            if index == 5:
                self.assertEqual((row["next_action"], row["status"]), ("hold", "not_researched"))
            elif index == 4:
                self.assertEqual((row["prescreen_status"], row["status"]), ("ok", "researched"))
            else:
                self.assertEqual(row["prescreen_status"], "invalid_output")
                self.assertFalse(row["prescreen_label"])
        self.assertEqual(rows["c4.example"]["prescreen_label"], "likely_customer")
        self.assertEqual(rows["c5.example"]["prescreen_label"], "unsure")

    def test_explicit_zero_attempts_keeps_valid_candidate_without_deep_call(self):
        path = self.cli(*LED, "--candidates", self.seed_csv(), "--max-attempts", "0")
        row, = read_csv(path)
        self.assertEqual((row["prescreen_status"], row["status"]), ("ok", "not_researched"))
        self.discovery_llm.assert_called_once()
        self.fetch.assert_not_called()
        self.deep_llm.assert_not_called()

    def test_positive_attempt_cap_limits_failure_backfill(self):
        sites = [(f"c{i}.example", f"https://c{i}.example/", 4 - i) for i in range(4)]
        self.fetch.side_effect = [FetchResult(errors=["HTTP 403"]), FetchResult(errors=["timeout"]),
                                  self.fetch.return_value]
        path = self.cli(*TENTS, "--candidates", self.sites_csv(sites), "--max-research", "2", "--max-attempts", "3")
        self.assertEqual(self.fetch.call_count, 3)
        self.assertEqual(self.deep_llm.call_count, 1)
        self.assertCountEqual([r["status"] for r in read_csv(path)],
                              ["fetch_failed", "fetch_failed", "researched", "not_researched"])

    def test_mixed_errors_keep_known_usage_and_count_unknown_attempt(self):
        self.deep_llm.side_effect = [LLMOutputError("invalid", "known-usage-fixture", "stop", 2, 5),
                                     ConnectionError("synthetic disconnect")]
        with patch.object(discover.config, "LLM_RETRIES", 1):
            path = self.cli(*LED, "--candidates", self.seed_csv(), "--max-research", "1")
        row, = read_csv(path)
        self.assertEqual(row["status"], "llm_failed")
        company = path.parent / "companies" / row["research_run_id"]
        result = ResearchResult.model_validate_json((company / "result.json").read_text("utf-8"))
        self.assertEqual(self.deep_llm.call_count, 2)
        self.assertEqual((result.llm_attempts, result.input_tokens, result.output_tokens,
                          result.unknown_usage_attempts), (2, 5, 2, 1))
        self.assertIn("ConnectionError", result.error)
        self.assertIn("known-usage-fixture", (company / "raw/try1.txt").read_text("utf-8"))

    def test_missing_provider_usage_does_not_discard_a_valid_result(self):
        self.deep_llm.return_value.input_tokens = None
        self.deep_llm.return_value.output_tokens = None
        path = self.cli(*LED, "--candidates", self.seed_csv(), "--max-research", "1")
        row, = read_csv(path)
        self.assertEqual(row["status"], "researched")
        result_file = path.parent / "companies" / row["research_run_id"] / "result.json"
        result = ResearchResult.model_validate_json(result_file.read_text("utf-8"))
        self.assertEqual((result.llm_attempts, result.unknown_usage_attempts), (1, 1))

    def test_csv_host_normalization_and_fetch_redirect(self):
        site = ("WWW.BUYER.EXAMPLE:443", "HTTPS://Buyer.Example:443/catalog", 1)
        self.fetch.return_value = FetchResult(pages=[Page("https://regional.example/", "Buyer", "Fixture")])
        path = self.cli(*LED, "--candidates", self.sites_csv([site]), "--max-research", "1")
        row, = read_csv(path)
        self.assertEqual((row["domain"], row["status"]), (DOMAIN, "researched"))
        result_file = path.parent / "companies" / row["research_run_id"] / "result.json"
        result = ResearchResult.model_validate_json(result_file.read_text("utf-8"))
        self.assertEqual(result.pages_fetched, ["https://regional.example/"])
        self.assertEqual(self.fetch.call_args.args[0], "https://Buyer.Example:443/catalog")

    def test_csv_subject_mismatch_rejected_before_screen_or_research(self):
        for home in ["https://other.example/private-marker", "https://de.buyer.example/private-marker",
                     "https://buyer.example:444/private-marker", "https://private-marker@buyer.example/"]:
            with self.subTest(home=home):
                path = self.sites_csv([(DOMAIN, URL, 2), ("buyer.example:443", home, 1)])
                stderr = io.StringIO()
                with redirect_stderr(stderr), self.assertRaises(SystemExit):
                    self.cli(*LED, "--candidates", path)
                self.assertIn("第 3 行", stderr.getvalue())
                self.assertNotIn("private-marker", stderr.getvalue())
        self.discovery_llm.assert_not_called()
        self.fetch.assert_not_called()
        self.deep_llm.assert_not_called()

    def test_failed_research_keeps_full_result_and_each_raw_attempt(self):
        self.deep_llm.side_effect = [
            LLMOutputError("fixture parse error", s, "stop", 2, 5) for s in ("raw-one", "raw-two")]
        with patch.object(discover.config, "LLM_RETRIES", 1):
            path = self.cli(*TENTS, "--candidates", self.seed_csv(), "--max-research", "1")
        row, = read_csv(path)
        self.assertEqual(row["status"], "llm_failed")
        self.assertEqual(row["score"], "")
        company = path.parent / "companies" / row["research_run_id"]
        result = ResearchResult.model_validate_json((company / "result.json").read_text("utf-8"))
        self.assertEqual((result.llm_attempts, result.input_tokens), (2, 10))
        for i, raw in enumerate(("raw-one", "raw-two"), 1):
            self.assertIn(raw, (company / "raw" / f"try{i}.txt").read_text("utf-8"))

    def test_query_and_search_errors_are_distinguishable_from_no_hits(self):
        self.search.side_effect = TimeoutError("fixture timeout")
        path = self.cli(*LED)
        self.assertEqual(read_csv(path), [])
        q, = read_csv(next(path.parent.glob("queries_*.csv")))
        self.assertEqual(q["error_type"], "TimeoutError")
        error_path = next((path.parent / "diagnostics").glob("search_*.json"))
        self.assertIn("fixture timeout", error_path.read_text("utf-8"))
        self.discovery_llm.side_effect = ConnectionError("query unavailable")
        with self.assertRaises(ConnectionError):
            self.cli(*LED)
        failure, = Path("results").rglob("generate_queries_*.json")
        self.assertIn("query unavailable", failure.read_text("utf-8"))
        self.fetch.assert_not_called()

    def test_resume_reuses_completed_run_and_rejects_changed_inputs(self):
        first = self.cli(*LED, "--candidates", self.seed_csv(), "--max-screen-calls", "1")
        second = self.cli(*LED, "--resume-screen", str(first.parent))
        self.assertNotEqual(first, second)
        self.assertEqual(read_csv(first), read_csv(second))
        self.discovery_llm.assert_called_once()
        archive = next(first.parent.glob("candidates_*.csv"))
        archive.write_bytes(archive.read_bytes().replace(b"wholesaler", b"importer"))
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.cli(*LED, "--resume-screen", str(first.parent))
        self.discovery_llm.assert_called_once()
        self.fetch.assert_not_called()
        self.search.assert_not_called()

    def test_invalid_profile_cli_stops_before_search(self):
        for options in [("--supplier", "demo-led"), ("--product", "compact"),
                        ("--icp", "icp.json", *LED), (*LED[:-1], "oem")]:
            with self.subTest(options=options), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                self.cli(*options)
        self.discovery_llm.assert_not_called()
        self.search.assert_not_called()
        self.assertFalse(Path("results").exists())
