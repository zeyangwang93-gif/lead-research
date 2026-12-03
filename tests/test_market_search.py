import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from bs4 import BeautifulSoup
import contacts
import mail_drafts
from outreach_identity import operator_evidence
from profiles import MailProfile, save_mail_profile
from sources import SourceSnapshot
from test_email_search import IsolatedWorkspace
from ui_services.discovery import context_for
from ui_services.email_search import discover_leads
from ui_services.workspace import UI_SCHEMA


class MarketSearchTests(unittest.TestCase):
    def setUp(self):
        self.ws = IsolatedWorkspace(Path(self.enterContext(tempfile.TemporaryDirectory())) / "search.db")
        with contacts.database(self.ws.db) as db:
            db.executescript(UI_SCHEMA + mail_drafts.SCHEMA)
            for supplier, category, terms, features in [
                ("robot-maker", "pool robots", {"de": ["Poolroboter"]}, {"de": ["kabellos"]}),
                ("pool-maker", "pool equipment", {"fr": ["équipement de piscine"]}, {"fr": ["filtration"]}),
                ("tent-maker", "outdoor tents", {"en": ["outdoor tent"], "fr": ["tente de camping"]},
                 {"en": ["waterproof"], "fr": ["imperméable"]}),
            ]:
                model = supplier.split("-")[0].upper() + "100"
                profile = MailProfile(supplier_id=supplier, catalogue=dict(filename="supplier.json", edition="1",
                    sha256="f"*64, pages=1, extracted_at="2026-01-01T00:00:00Z", category_id="range",
                    category=category, search_terms=terms, search_features=features, unknowns=[],
                    models={model.lower(): dict(model=model, series=model, evidence=[dict(page=1,original=model)],
                                                keywords=["compact"], parameters={})}))
                save_mail_profile(db, profile, 0)
        self.enterContext(patch.dict(os.environ, TAVILY_API_KEY="fixture", DEEPSEEK_API_KEY="fixture"))
        self.transport = self.enterContext(patch("search._tavily", return_value=[]))

    def search(self, supplier, countries, role, n, usd, **kwargs):
        task = str(uuid4())
        result = discover_leads(self.ws,supplier,task,countries,role,n,lambda _:None,
                                limits={"usd":usd},new_goal=True,**kwargs)
        with self.ws.connect() as db:
            waves = [(json.loads(r[0]),json.loads(r[1])) for r in db.execute(
                "SELECT plan,basis FROM campaign_waves WHERE batch=? ORDER BY wave",(result["batch_id"],))]
        return result,waves

    def test_market_product_role_and_budget_reach_each_dispatched_wave(self):
        cases = [
            ("robot-maker","德国","专业经销商","de","Poolroboter","Fachhändler","kabellos",["distributor","retailer"]),
            ("pool-maker","法国","进口商","fr","équipement de piscine","importateur","filtration",["importer"]),
            ("tent-maker","英国","批发商","en","outdoor tent","wholesaler","waterproof",["wholesaler"]),
        ]
        for n,(supplier,country,role,lang,term,buyer,feature,roles) in enumerate(cases,1):
            with self.subTest(country=country):
                self.transport.reset_mock()
                result,waves = self.search(supplier,country,role,n,0.47)
                self.assertEqual(result["remaining"],n)
                self.assertEqual(len(waves),3)
                self.assertEqual([c.args[0] for c in self.transport.call_args_list],[p[0]["query"] for p,b in waves])
                for plan,basis in waves:
                    q, = plan
                    self.assertEqual(q["language"],lang)
                    self.assertIn(term,q["query"])
                    self.assertIn(buyer,q["query"])
                    self.assertEqual((basis["roles"],basis["supplier"],basis["target"],basis["limits"]["usd"]),
                                     (roles,supplier,n,0.47))
                self.assertIn(feature,waves[2][0][0]["query"])

    def test_multiple_countries_and_model(self):
        _,waves = self.search("tent-maker",["France","GB"],"批发商",7,0.45,product_id="tent100")
        for plan,basis in waves:
            self.assertEqual([q["language"] for q in plan],["fr","en"])
            self.assertTrue(all("TENT100" in q["query"] for q in plan))
            self.assertEqual([q["market_id"] for q in basis["queries"]],["FR","GB"])
        self.assertIn("fiche produit",waves[1][0][0]["query"])
        self.assertNotIn("fiche produit",waves[1][0][1]["query"])
        self.assertIn("imperméable",waves[2][0][0]["query"])
        self.assertIn("waterproof",waves[2][0][1]["query"])
        self.assertEqual(self.transport.call_count,6)

    def test_new_ui_task_uses_selected_supplier_markets_product_and_budget(self):
        import streamlit as st
        from streamlit.testing.v1 import AppTest
        from ui_services import tasks
        from ui_services.workspace import Workspace
        st.cache_resource.clear()
        self.addCleanup(st.cache_resource.clear)
        self.enterContext(patch.object(Workspace, "initialize", return_value=self.ws))
        submit = tasks.submit
        self.enterContext(patch.object(tasks, "submit", side_effect=lambda *args, **kw:
                                       submit(*args, **kw, background=False)))
        app = AppTest.from_file(str(Path(__file__).resolve().parents[1] / "web_ui.py"), default_timeout=30)
        app.session_state["navigation"] = "潜客搜索"
        app.run()
        app.selectbox(key="current_supplier").select("tent-maker").run()
        market = app.selectbox(key="market/tent-maker")
        self.assertIsNone(market.value)
        self.assertIsNone(app.selectbox(key="role/tent-maker").value)
        self.assertIsNone(app.number_input(key="count/tent-maker").value)
        market.select("法国").run()
        app.multiselect(key="additional/tent-maker").select("英国")
        app.selectbox(key="role/tent-maker").select("批发商")
        app.selectbox(key="product/tent-maker").select("tent100")
        app.number_input(key="count/tent-maker").set_value(3).run()
        app.number_input(key="budget/tent-maker").set_value(0.025).run()
        next(b for b in app.button if b.label == "开始寻找邮件开发客户").click().run()
        self.assertFalse(app.exception or app.error)
        self.assertEqual([call.args[0] for call in self.transport.call_args_list],
                         ["tente de camping TENT100 grossiste France", "outdoor tent TENT100 wholesaler United Kingdom"])
        with self.ws.connect() as db:
            target,limits = db.execute("SELECT target, limits FROM outreach_batches").fetchone()
            self.assertEqual((target,json.loads(limits)["usd"]),(3,0.025))

    def test_budget_and_missing_localization(self):
        result,_ = self.search("tent-maker","英国","批发商",8,0.005)
        self.assertEqual(result["stop_reason"],"usd_limit")
        self.transport.assert_not_called()
        with self.assertRaisesRegex(ValueError,"search_terms.de"):
            context_for(self.ws,"tent-maker","德国","批发商")

    def test_first_party_lookup_uses_hit_market_on_neutral_domains(self):
        import httpx
        import llm
        cases = [
            ("pool-maker", "法国", "进口商", "équipement de piscine", "acheter en ligne", "mentions-legales",
             "Mentions légales", "Piscines Exemple SAS", "SIREN : 123 456 789"),
            ("tent-maker", "英国", "批发商", "outdoor tent", "add to cart", "company-information",
             "Company information", "Example Outdoor Ltd", "Company number: 01234567"),
        ]
        for supplier,country,role,term,sale,path,heading,name,registration in cases:
            with self.subTest(country=country):
                domain = supplier + ".example"
                buyer = "importateur" if country == "法国" else "wholesaler"
                self.transport.return_value = [dict(url=f"https://{domain}/catalog", title=f"{term} | {sale}",
                                                    snippet=f"{buyer} {term}")]
                def serve(request):
                    if request.url.path == "/robots.txt":
                        return httpx.Response(404)
                    if request.url.path == "/" + path:
                        body = f"<main><h1>{heading}</h1><p>{name}</p><p>{registration}</p><p>sales@{domain}</p></main>"
                    else:
                        body = f'<a href="/{path}">{heading}</a>'
                    return httpx.Response(200, headers={"content-type":"text/html"}, text=body)
                factory = httpx.Client
                def model(system,user,*args,**kwargs):
                    item, = json.loads(user.splitlines()[-1])
                    claim = dict(fragment_id=item["fragments"][0]["id"], subject={"kind":"site_operator"},
                                 predicate="lists_product", object=term)
                    return llm.LLMResult({"items":[dict(domain=domain,claims=[claim])]},10,5,"fixture")
                with patch("llm.call_structured",side_effect=model), patch("research_fetch.httpx.Client",
                        side_effect=lambda **kw:factory(transport=httpx.MockTransport(serve),**kw)):
                    report,_ = self.search(supplier,country,role,1,0.5)
                self.assertEqual(report["stop_reason"],"target_reached")
                delivery, = report["deliveries"]
                self.assertEqual((delivery["entity_name"],delivery["emails"]),(name,["sales@"+domain]))

    def test_operator_rules_only_apply_in_selected_market(self):
        cases = [
            ("德国","Impressum","Beispiel GbR","USt-ID: DE123456789","DE123456789"),
            ("德国","Impressum","Firma Muster GmbH","Amtsgericht Berlin HRB 123","DE:berlin:HRB123"),
            ("法国","Mentions légales","Piscines Exemple SAS","SIREN : 123 456 789","FR:123456789"),
            ("法国","Mentions légales","SARL Piscines Exemple","SIRET : 123 456 789 12345","FR:123456789"),
            ("英国","Company information","Outdoor Tents Ltd","Company number: 01234567","GB:01234567"),
        ]
        for market,title,name,registration,expected in cases:
            source=SourceSnapshot.from_page("supplier.example","https://supplier.example/legal",
                                            "https://supplier.example/legal",title,"")
            soup=BeautifulSoup(f"<main><h1>{title}</h1><p>{name}</p><p>{registration}</p></main>","lxml")
            for country in ("德国","法国","英国"):
                with self.subTest(source=name,task=country):
                    result=operator_evidence(source,soup,[country])
                    self.assertEqual([r["registration"] for r in result],[expected] if country==market else [])
