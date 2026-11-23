import csv
import io
import json
import os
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
            {"url": URL, "title": "Independent buyer", "snippet": "Multiple brands"},
        ])
        self.fetch = self.mock("research.fetch_site", return_value=FetchResult(pages=[
            Page(URL, "Buyer", "We distribute products.")]))
        self.screen = response({"items": [{"domain": DOMAIN, "label": "unsure", "reason": "需补证"}]})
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
                term = f"{scene['product']['keywords'][0]} {scene['target_markets'][0]} {scene['mode']}"
                return response({"queries": [{"query": term, "language": "fixture", "angle": "fixture"}]})
            return self.queries
        self.assertEqual(tool_name, "submit_prescreen")
        return self.screen

    def cli(self, *args):
        stdout = io.StringIO()
        with patch.object(sys, "argv", ["discover.py", "--workers", "1", *args]), redirect_stdout(stdout):
            discover.main()
        path = Path(stdout.getvalue().splitlines()[-1].removeprefix("输出："))
        self.assertTrue(path.is_file())
        return path

    def seed_csv(self):
        path = Path("seeds.csv")
        with path.open("w", newline="", encoding="utf-8-sig") as stream:
            w = csv.writer(stream)
            w.writerow(["domain", "homepage", "title", "snippet", "hit_count", "in_eval_set", "status"])
            w.writerow([DOMAIN, URL, "Independent buyer", "Multiple brands", 1, "LEGACY_ONLY", "screened_out"])
        return str(path)

    def sites_csv(self, sites):
        path = Path("sites.csv")
        with path.open("w", newline="", encoding="utf-8-sig") as stream:
            writer = csv.writer(stream)
            writer.writerow(["domain", "homepage", "title", "snippet", "hit_count"])
            for domain, homepage, hits in sites:
                writer.writerow([domain, homepage, "Independent buyer", "Multiple brands", hits])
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
                path = self.cli(*options)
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
                term = f"{expected.product.keywords[0]} {expected.target_markets[0]} {expected.mode}"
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

    def test_candidate_import_strips_labels_and_checks_scope(self):
        path = self.cli(*LED, "--candidates", self.seed_csv())
        scoped = next(path.parent.glob("candidates_*.csv"))
        repeat = self.cli(*LED, "--candidates", str(scoped))
        self.assertNotEqual(path.parent, repeat.parent)
        self.assertEqual(read_csv(repeat)[0]["status"], "researched")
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

    def test_legacy_search_and_candidates_keep_file_contract(self):
        path = self.cli("--icp", "icp.json")
        self.assertEqual(path.parent, Path("data/discovered"))
        row, = read_csv(path)
        self.assertEqual(list(row), ["domain", "homepage", "prescreen_label", "prescreen_reason", "status",
                                    "fail_reason", "score", "business_type", "confidence", "country",
                                    "reasons", "emails", "error"])
        self.assertEqual(row["status"], "researched")
        seeds = next(path.parent.glob("candidates_*.csv"))
        self.assertEqual(read_csv(seeds)[0]["in_eval_set"], "LEGACY_ONLY")
        self.search.reset_mock()
        second = self.cli("--candidates", str(seeds))
        self.assertEqual(read_csv(second)[0]["status"], "researched")
        self.search.assert_not_called()
        self.labels.assert_called_once()
        self.assertIn("fixture legacy product", self.deep_llm.call_args.kwargs["user"])

    def test_prescreen_failures_have_no_business_label_or_deep_call(self):
        seeds = self.seed_csv()
        excluded = {"domain": DOMAIN, "label": "excluded", "reason": "fixture"}
        for bad in (ConnectionError("screen unavailable"), LLMOutputError("bad JSON", "fixture", "stop", 2, 5),
                    response({"wrong": []}), response({"items": []}),
                    response({"items": [excluded, excluded]}), response({"items": [excluded | {"label": "bad"}]}),
                    response({"items": [excluded | {"reason": " "}]})):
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
        self.assertEqual((failure["attempt"], failure["domains"]), (2, [DOMAIN]))
        self.assertEqual(failure["usage"]["unknown_usage_attempts"], 2)
        self.deep_llm.assert_not_called()

    def test_prescreen_outage_for_80_candidates_starts_no_research(self):
        sites = [(f"c{i}.example", f"https://c{i}.example/", 80 - i) for i in range(80)]
        self.discovery_llm.side_effect = TimeoutError("synthetic timeout")
        path = self.cli(*LED, "--candidates", self.sites_csv(sites), "--workers", "4")
        rows = read_csv(path)
        self.assertEqual(len(rows), 80)
        self.assertTrue(all(r["status"] == "prescreen_api_failed" and r["fail_reason"] for r in rows))
        self.assertEqual(len(read_csv(next(path.parent.glob("candidates_*.csv")))), 80)
        self.assertEqual(self.discovery_llm.call_count, 8)
        diagnostics = list((path.parent / "diagnostics").glob("prescreen_*.json"))
        self.assertEqual(len(diagnostics), 8)
        last = [json.loads(p.read_text("utf-8")) for p in diagnostics]
        failed_domains = [d for log in last if log["attempt"] == 2 for d in log["domains"]]
        self.assertCountEqual(failed_domains, [s[0] for s in sites])
        self.assertFalse((path.parent / "companies").exists())
        self.fetch.assert_not_called()
        self.deep_llm.assert_not_called()

    def test_partial_prescreen_only_valid_business_outcomes_compete_for_quota(self):
        sites = [(f"c{i}.example", f"https://c{i}.example/", 8 - i) for i in range(8)]

        def screen(system, user, *args, **kwargs):
            if "c0.example" in user:
                raise TimeoutError("first batch offline")
            return response({"items": [
                {"domain": "c4.example", "label": "likely_customer", "reason": "fixture"},
                {"domain": "c5.example", "label": "unsure", "reason": "business evidence incomplete"},
                {"domain": "c6.example", "label": "excluded"},  # malformed item; c7 omitted
            ]})
        self.discovery_llm.side_effect = screen
        path = self.cli(*LED, "--candidates", self.sites_csv(sites), "--batch-size", "4", "--max-research", "2")
        rows = {r["domain"]: r for r in read_csv(path)}
        self.assertEqual([call.args[0] for call in self.fetch.call_args_list], [s[1] for s in sites[4:6]])
        self.assertEqual(self.discovery_llm.call_count, 3)
        self.assertEqual(self.deep_llm.call_count, 2)
        for index, (domain, _, _) in enumerate(sites):
            row = rows[domain]
            if index in (4, 5):
                self.assertEqual((row["prescreen_status"], row["status"]), ("ok", "researched"))
            else:
                self.assertEqual(row["prescreen_status"], "api_failed" if index < 4 else "invalid_output")
                self.assertFalse(row["prescreen_label"])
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
        self.screen = response({"items": [{"domain": d, "label": "likely_customer", "reason": "fixture"}
                                          for d, _, _ in sites]})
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
            path = self.cli(*LED, "--candidates", self.seed_csv())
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
        path = self.cli(*LED, "--candidates", self.seed_csv())
        row, = read_csv(path)
        self.assertEqual(row["status"], "researched")
        result_file = path.parent / "companies" / row["research_run_id"] / "result.json"
        result = ResearchResult.model_validate_json(result_file.read_text("utf-8"))
        self.assertEqual((result.llm_attempts, result.unknown_usage_attempts), (1, 1))

    def test_csv_host_normalization_and_fetch_redirect(self):
        site = ("WWW.BUYER.EXAMPLE:443", "HTTPS://Buyer.Example:443/catalog", 1)
        self.fetch.return_value = FetchResult(pages=[Page("https://regional.example/", "Buyer", "Fixture")])
        path = self.cli(*LED, "--candidates", self.sites_csv([site]))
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
            path = self.cli(*TENTS, "--candidates", self.seed_csv())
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

    def test_invalid_profile_cli_stops_before_search(self):
        for options in [("--supplier", "demo-led"), ("--product", "compact"),
                        ("--icp", "icp.json", *LED), (*LED[:-1], "oem")]:
            with self.subTest(options=options), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                self.cli(*options)
        self.discovery_llm.assert_not_called()
        self.search.assert_not_called()
        self.assertFalse(Path("results").exists())
