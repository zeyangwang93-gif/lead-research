import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

with patch("dotenv.load_dotenv"):
    from investigation import check_answers
    from llm import LLMResult
    from profiles import load_context
    from research import research_company
    from research_fetch import collect
    from research_windows import ResearchBudget, ResearchQuestion, select_windows
    from sources import SourceSnapshot


class InvestigationTests(unittest.TestCase):
    def setUp(self):
        self.url = "https://shop.example/catalog"
        self.dom = "shop.example"
        self.context = load_context("demo-tents", "compact", "oem")
        self.q = ResearchQuestion(text="Who operates the shop?", topic="operator")
        self.source = SourceSnapshot.from_page(self.dom, self.url, self.url, "Title",
                                               "Navigation " * 550 + "Registered operator: Example GmbH.")
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def run_case(self, **overrides):
        options = dict(questions=[self.q], sources=[self.source], budget=ResearchBudget(web_requests=0),
                       batch_dir=Path(self.tmp.name))
        return research_company(self.url, self.context, **(options | overrides))

    def test_cached_page_only_archive_and_late_offsets(self):
        def reply(system, user, *args, **kwargs):
            data = json.loads(user)
            window = next(w for w in data["windows"] if "Example GmbH" in w["text"])
            return LLMResult({"answers": [{"question_id": 1, "status": "supported", "gap": "",
                             "citations": [{"window_id": window["id"], "quote": "Registered operator: Example GmbH."}]}]},
                             200, 24, "offline")
        with patch("investigation.call_structured", side_effect=reply) as model:
            r = self.run_case()
        a = r["answers"][0]
        ev, = a["evidence"]
        self.assertEqual((r["web_requests"], model.call_count, a["status"]), (0, 1, "supported"))
        self.assertGreater(ev["start"], 4000)
        folder = Path(r["directory"])
        page, = json.loads((folder / "sources.json").read_text("utf8"))
        self.assertEqual(ev["quote"], page["text"][ev["start"]:ev["end"]])
        self.assertEqual(r, json.loads((folder / "result.json").read_text("utf8")))

    def test_direction_missing_answer_and_failed_citation(self):
        s = self.source.model_copy(update={"text": "We offer OEM services for your brand."})
        qs = [ResearchQuestion(text="Are they commissioning manufacture?", topic="outsourcing"), self.q, self.q]
        windows = select_windows([s], qs, 1800)
        w = next(w for w in windows if w.field == "text")
        answers = check_answers([
            dict(question_id=1, status="supported", gap="", citations=[dict(window_id=w.fragment_id, quote=s.text)]),
            dict(question_id=3, status="supported", gap="", citations=[dict(window_id=w.fragment_id, quote="fiction")])
        ], qs, windows, [s])
        self.assertEqual([a["status"] for a in answers], ["unknown", "technical_failure", "unknown"])

    def test_search_only_at_most_partial_and_budget_failure(self):
        s = self.source.model_copy(update={"kind": "search", "accessed_url": None})
        w = select_windows([s], [self.q], 1800)
        b = next(b for b in w if "Example GmbH" in b.text)
        row, = check_answers([dict(question_id=1, status="supported", gap="", citations=[
            dict(window_id=b.fragment_id, quote="Example GmbH")])], [self.q], w, [s])
        self.assertEqual(row["status"], "partial")
        with patch("investigation.call_structured") as model:
            r = self.run_case(budget=ResearchBudget(web_requests=0, model_requests=0))
            model.assert_not_called()
        self.assertEqual(r["answers"][0]["status"], "technical_failure")
        with self.assertRaises(ValueError):
            self.run_case(sources=[s.model_copy(update={"accessed_url": "https://other.example/"})])

    def test_actual_sdk_one_http_error_is_archived_without_retry(self):
        def unavailable(transport, request):
            return httpx.Response(503, json={"error": {"message": "offline fixture"}})

        with patch("httpx.HTTPTransport.handle_request", unavailable), patch.dict(
            "os.environ", {"OPENAI_API_KEY": "test-fixture"}
        ), patch("config.PROVIDER", "openai_compat"), patch("config.OPENAI_BASE_URL", "https://llm.example"):
            result = self.run_case(model="deepseek-flash")
        self.assertEqual([r["http_status"] for r in result["model_http"]], [503])
        self.assertEqual(result["answers"][0]["status"], "technical_failure")
        self.assertEqual(result["unknown_usage_requests"], 1)
        self.assertIsNone(result["estimate_usd"])
        self.assertTrue((Path(result["directory"]) / "model_request.json").is_file())

    def test_redirect_alias_never_refetches_final_page_and_charges_robots(self):
        base = "https://shop.example"
        def serve(req):
            if req.url.path == "/robots.txt":
                return httpx.Response(404)
            if req.url.path == "/alias":
                return httpx.Response(302, headers={"location": "/catalog"})
            return httpx.Response(200, headers={"content-type": "text/html"},
                                  text='<a href="/alias">Company imprint</a>' + "x" * 5200)
        ledger, errors = [], []
        client = httpx.Client(transport=httpx.MockTransport(serve))
        with patch("research_fetch.httpx.Client", return_value=client):
            pages, aliases = collect(self.url, self.dom, [], ResearchBudget(web_requests=3), {"company"}, ledger, errors)
        self.assertEqual(len(pages), 1)
        self.assertGreater(len(pages[0].text), 4000)
        self.assertEqual(aliases[base + "/alias"], self.url)
        self.assertEqual([e["status"] for e in ledger], [404, 200, 302])
        self.assertEqual(errors, [])
