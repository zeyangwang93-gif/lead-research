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

# config normally loads the user's .env at import. The offline suite needs no credentials.
with patch("dotenv.load_dotenv"):
    import discover
    import eval as evaluation
    import extractor
    import research
    from fetcher import FetchResult, Page
    from llm import LLMOutputError, LLMResult
    from profiles import load_context
    from schemas import ResearchResult


ROOT = Path(__file__).resolve().parents[1]
URL = "https://buyer.example"


class SingleCompanyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.tmp.name)
        Path("profiles").mkdir()
        for name in ("demo-tents", "demo-led"):
            shutil.copyfile(ROOT / "profiles" / f"{name}.json", Path("profiles") / f"{name}.json")

        self.start_patch("socket.getaddrinfo", side_effect=AssertionError("offline test: DNS"))
        self.start_patch("socket.socket.connect", side_effect=AssertionError("offline test: network"))
        self.search = self.start_patch("search.search", side_effect=AssertionError("unexpected search"))
        self.addCleanup(self.search.assert_not_called)
        self.fetch = self.start_patch("research.fetch_site", return_value=FetchResult(
            pages=[Page(URL, "Buyer", "Independent retailer.")]))
        self.llm = self.start_patch("extractor.call_structured", side_effect=self.fake_llm)

    def start_patch(self, target, **kwargs):
        patcher = patch(target, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    @staticmethod
    def fake_llm(**kwargs):
        return LLMResult(data={
            "company_name": "Example Buyer", "country": None, "business_type": "retailer",
            "main_products": [], "imports_from_abroad": None, "match_score": 40,
            "match_reasons": [], "risks": [], "evidence": [], "confidence": "low",
        }, input_tokens=12, output_tokens=9, model=kwargs["model"] or "offline-model")

    def cli(self, *args):
        output = io.StringIO()
        with patch.object(sys, "argv", ["research.py", URL, *args]), redirect_stdout(output):
            research.main()
        path = Path(output.getvalue().splitlines()[-1].removeprefix("已保存到 "))
        result = ResearchResult.model_validate_json(path.read_text(encoding="utf-8"))
        self.assertEqual(path.parts, ("results", "runs", result.supplier_id, result.product_id,
                                     result.run_id, "result.json"))
        return path, result

    def test_cli_selects_only_current_supplier_product_and_mode(self):
        cases = [
            ("demo-tents", "compact", "oem"),
            ("demo-tents", "family", "odm"),
            ("demo-led", "compact", "wholesale"),
            ("demo-led", "compact", "brand_distribution"),
            ("demo-led", "flood", "wholesale"),
            ("demo-tents", "compact", "oem"),
        ]
        saved = {}
        for supplier_id, product_id, mode in cases:
            with self.subTest(supplier=supplier_id, product=product_id, mode=mode):
                path, result = self.cli("--supplier", supplier_id, "--product", product_id,
                                        "--mode", mode, "--model", "offline-model")
                source = json.loads((ROOT / "profiles" / f"{supplier_id}.json").read_text("utf-8"))
                selected = next(p for p in source["products"] if p["product_id"] == product_id)
                self.assertEqual((result.supplier_id, result.product_id), (supplier_id, product_id))
                self.assertEqual(result.context.mode, mode)
                self.assertIsNotNone(result.profile)
                self.fetch.assert_called_with(URL, selected["keywords"])
                request = self.llm.call_args.kwargs
                self.assertEqual(request["model"], "offline-model")
                self.assertEqual(request["system"], extractor.PROFILE_SYSTEM_PROMPT)
                prompt = request["user"]
                snapshot = json.loads(prompt.split("\n", 1)[1].split("\n## 待分析公司的网页内容", 1)[0])
                self.assertEqual(snapshot, result.context.model_dump())
                for key in ("supplier_id", "supplier_name", "target_markets", "target_customer_types",
                            "supply_capabilities", "exclusions"):
                    self.assertEqual(snapshot[key], source[key])
                for key, value in selected.items():
                    self.assertEqual(snapshot["product"][key], value)
                self.assertNotIn("products", snapshot)
                self.assertNotIn("business_models", snapshot)
                self.assertIn("Independent retailer.", prompt)
                self.assertNotIn(path, saved)
                saved[path] = path.read_bytes()
        self.assertEqual(len({path.parent.name for path in saved}), len(cases))
        for path, contents in saved.items():
            self.assertEqual(path.read_bytes(), contents)

    def test_legacy_cli_and_python_entrypoints(self):
        data = {"our_products": "示例商品", "target_markets": ["Spain"],
                "target_customer_types": ["brand"], "product_keywords": ["outdoor"]}
        Path("icp.json").write_text(json.dumps(data), encoding="utf-8")
        first_path, first = self.cli()
        second_path, second = self.cli("--icp", "icp.json")
        original = research.load_icp("icp.json")
        direct = research.research_company(URL, icp=original, model="fixture")
        original.target_markets.clear()
        original.product_keywords.clear()
        self.assertEqual(direct.context.target_markets, ["Spain"])
        self.assertEqual(direct.context.product_keywords, ["outdoor"])
        for result in (first, second, direct):
            self.assertIsNotNone(result.profile)
            self.assertEqual(result.supplier_id, "legacy")
            self.assertEqual(result.product_id, first.product_id)
            self.assertEqual(result.context.our_products, data["our_products"])
        self.assertNotEqual(first_path, second_path)
        self.assertEqual(self.llm.call_args.kwargs["system"], extractor.SYSTEM_PROMPT)
        self.assertIn("目标市场：Spain", self.llm.call_args.kwargs["user"])
        self.fetch.assert_called_with(URL, ["outdoor"])
        self.assertIsNone(ResearchResult.model_validate({"url": URL}).run_id)

    def test_one_deep_snapshot_from_fetch_to_result(self):
        original = load_context("demo-led", "compact", "wholesale")
        before = original.model_dump()

        def fetch_while_caller_reuses_context(url, keywords):
            original.product.keywords.clear()
            original.product.specifications["功率"] = "调用期间修改"
            original.target_markets.clear()
            self.assertEqual(keywords, before["product"]["keywords"])
            return self.fetch.return_value

        self.fetch.side_effect = fetch_while_caller_reuses_context
        result = research.research_company(URL, original)
        self.assertIsNone(result.error)
        sent = self.llm.call_args.kwargs["user"]
        self.assertIn(result.context.model_dump_json(indent=2), sent)
        original.product.specifications.clear()
        original.product.product_id = "changed-after-return"
        self.assertEqual(result.context.model_dump(), before)
        self.assertEqual(result.product_id, before["product"]["product_id"])
        self.assertEqual(research._run_dir(result).parent.name, result.product_id)

    def test_cli_validation_reports_safe_locations_and_hints(self):
        marker = "PRIVATE_FIXTURE_MARKER"
        path = Path("profiles/demo-led.json")
        data = json.loads(path.read_text("utf-8"))
        data["products"][0]["specifications"] = {marker: [marker]}
        data[marker] = marker
        path.write_text(json.dumps(data), encoding="utf-8")
        Path("icp.json").write_text(json.dumps({"our_products": marker}), encoding="utf-8")
        for args, diagnostic in [
            (["--supplier", "demo-led", "--product", "compact"], "products.0.specifications.* (string_type)"),
            (["--icp", "icp.json"], "target_markets (missing)"),
            (["--supplier", "demo-tents", "--product", marker], "--product (unknown_product)"),
            (["--icp", marker], "(FileNotFoundError)"),
        ]:
            with self.subTest(diagnostic=diagnostic):
                stderr = io.StringIO()
                with redirect_stderr(stderr), self.assertRaises(SystemExit) as err:
                    self.cli(*args)
                self.assertEqual(err.exception.code, 2)
                self.assertIn(diagnostic, stderr.getvalue())
                self.assertNotIn(marker, stderr.getvalue())
        self.fetch.assert_not_called()
        self.llm.assert_not_called()

    def test_invalid_cli_selection_stops_before_external_calls(self):
        cases = [
            ["--supplier", "../outside", "--product", "compact"],
            ["--supplier", "con", "--product", "compact"],
            ["--supplier", "missing", "--product", "compact"],
            ["--supplier", "demo-tents"],
            ["--supplier", "demo-led", "--product", "family", "--mode", "wholesale"],
            ["--supplier", "demo-tents", "--product", "family", "--mode", "wholesale"],
            ["--supplier", "demo-tents", "--product", "family"],
            ["--icp", "icp.json", "--supplier", "demo-led"],
            ["--product", "compact"],
            ["--mode", "oem"],
        ]
        for args in cases:
            with self.subTest(args=args), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as err:
                self.cli(*args)
            self.assertEqual(err.exception.code, 2)
        self.fetch.assert_not_called()
        self.llm.assert_not_called()

    def test_profile_validation_and_single_mode_defaults(self):
        path = Path("profiles/demo-led.json")
        data = json.loads(path.read_text("utf-8"))
        data["business_models"] = ["wholesale"]
        del data["products"][0]["keywords"]
        path.write_text(json.dumps(data), encoding="utf-8")
        _, result = self.cli("--supplier", "demo-led", "--product", "compact")
        self.assertEqual(result.context.mode, "wholesale")
        self.fetch.assert_called_with(URL, [data["products"][0]["name"]])

        for overrides in ({"supplier_id": "mismatch"}, {"products": data["products"] * 2},
                          {"target_markets": []}, {"products": [{"product_id": "../bad", "name": "X"}]}):
            with self.subTest(fields=list(overrides)):
                path.write_text(json.dumps(data | overrides), encoding="utf-8")
                with self.assertRaises(ValueError):
                    load_context("demo-led", "compact")

    def test_duplicate_modes_rejected_with_and_without_explicit_selection(self):
        path = Path("profiles/demo-led.json")
        data = json.loads(path.read_text("utf-8"))
        data["business_models"] = ["wholesale", "wholesale"]
        path.write_text(json.dumps(data), encoding="utf-8")
        for options in ([], ["--mode", "wholesale"]):
            with self.subTest(options=options):
                stderr = io.StringIO()
                with redirect_stderr(stderr), self.assertRaises(SystemExit):
                    self.cli("--supplier", "demo-led", "--product", "compact", *options)
                self.assertIn("business_models (duplicate_business_mode)", stderr.getvalue())
                self.assertIn("删除重复", stderr.getvalue())
        self.fetch.assert_not_called()
        self.llm.assert_not_called()

    def test_legacy_batch_diagnostics_keep_both_failures_in_same_second(self):
        Path("icp.json").write_text(json.dumps({
            "our_products": "fixture", "target_customer_types": ["retailer"], "target_markets": ["Spain"]
        }), encoding="utf-8")
        Path("fixture.csv").write_text(f"url,label,notes\n{URL},0,fixture\n", encoding="utf-8")
        queue = [{"homepage": URL}]
        self.llm.side_effect = [
            LLMOutputError("invalid", raw, "stop", 1, 2)
            for raw in ("DISCOVERY_FIXTURE", "EVAL_FIXTURE", "CLI_FIXTURE")
        ]
        with patch.object(extractor.config, "LLM_RETRIES", 0), patch("time.strftime", return_value="20261104_000000"):
            discover.research_with_backfill(research.load_icp("icp.json"), queue, 1, 1, 1)
            with patch.object(sys, "argv", ["eval.py", "--data", "fixture.csv", "--workers", "1"]), redirect_stdout(io.StringIO()):
                evaluation.main()
            cli_path, result = self.cli("--icp", "icp.json")
        self.assertEqual(queue[0]["status"], "llm_failed")
        with next(Path("results").glob("eval_*.csv")).open(encoding="utf-8-sig") as stream:
            self.assertIn("invalid", next(csv.DictReader(stream))["error"])
        raw = Path("results/raw")
        logs = list(raw.glob("buyer.example_20261104_000000*_try1.txt"))
        self.assertEqual(len(logs), 2)
        original = raw / "buyer.example_20261104_000000_try1.txt"
        self.assertIn("DISCOVERY_FIXTURE", original.read_text(encoding="utf-8"))
        other = next(p for p in logs if p != original)
        self.assertIn("EVAL_FIXTURE", other.read_text(encoding="utf-8"))
        self.assertIn("invalid", result.error)
        self.assertIn("CLI_FIXTURE", (cli_path.parent / "raw/try1.txt").read_text(encoding="utf-8"))

    def test_repeated_profile_failures_keep_each_attempt_in_its_run(self):
        bodies = ["run-one-first", "run-one-last", "run-two-first", "run-two-last"]
        self.llm.side_effect = [LLMOutputError("invalid", body, "stop", 2, 3) for body in bodies]
        with patch.object(extractor.config, "LLM_RETRIES", 1):
            first, second = [
                self.cli("--supplier", "demo-led", "--product", "compact", "--mode", "wholesale")
                for _ in range(2)
            ]
        self.assertNotEqual(first[1].run_id, second[1].run_id)
        for (path, result), expected in [(first, bodies[:2]), (second, bodies[2:])]:
            self.assertEqual(result.llm_attempts, 2)
            saved = [(p.read_text(encoding="utf-8").split("原始文本:\n")[1]).rstrip("\n")
                     for p in sorted((path.parent / "raw").glob("*.txt"))]
            self.assertEqual(saved, expected)
        self.assertFalse(Path("results/raw").exists())

    def test_failures_retain_run_identity_and_isolate_diagnostics(self):
        self.llm.side_effect = LLMOutputError("invalid result", "fixture text", "stop", 2, 3)
        with patch.object(extractor.config, "LLM_RETRIES", 1):
            for supplier, mode in [("demo-tents", "oem"), ("demo-led", "wholesale")]:
                path, result = self.cli("--supplier", supplier, "--product", "compact", "--mode", mode)
                self.assertEqual((result.llm_attempts, result.input_tokens, result.output_tokens), (2, 6, 4))
                self.assertIn("invalid result", result.error)
                self.assertEqual(sorted(p.name for p in (path.parent / "raw").iterdir()),
                                 ["try1.txt", "try2.txt"])
        self.fetch.return_value = FetchResult(errors=["HTTP 403"])
        self.llm.reset_mock()
        _, failed = self.cli("--supplier", "demo-tents", "--product", "compact", "--mode", "odm")
        self.assertIsNotNone(failed.run_id)
        self.assertEqual(failed.fetch_errors, ["HTTP 403"])
        self.llm.assert_not_called()
