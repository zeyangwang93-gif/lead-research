import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from bs4 import BeautifulSoup
import httpx
from openpyxl import load_workbook

import candidate_priority
import contacts
from domain_identity import registrable_domain,parent_mail_host
import llm
import mail_drafts
from outreach_identity import operator_evidence,assess_mailboxes
from schemas import ResearchContext
from sources import SourceSnapshot,SearchHit
from tools.reconcile_german_batch import BATCH,QUESTIONS,ROOT,reconcile,fingerprints
from ui_services.email_search import METRIC_LABELS,batch_report
from ui_services.workspace import readonly
import test_email_search as fixtures


def legal(body,title="Impressum"):
    url="https://shop.example.de/impressum"
    source=SourceSnapshot(candidate_id="shop.example.de",kind="page",original_url=url,accessed_url=url,
                          observed_at="2026-12-01T10:00:00Z",title=title,text="")
    return operator_evidence(source,BeautifulSoup(body,"lxml"))


class LegalEvidenceTests(unittest.TestCase):
    def test_forms_and_stable_ids(self):
        for form in ("GmbH","UG (haftungsbeschränkt)","GbR","KG","GmbH & Co. KG","OHG","AG","e.K."):
            with self.subTest(form=form):
                owner,=legal(f"<p>Firma Müller {form}</p><p>USt-ID: DE123456789</p>")
                self.assertEqual(owner["legal_form"],form)
                self.assertEqual(owner["entity_id"],contacts.digest(["official_registration","DE123456789"]))

    def test_split_markup_and_declaration(self):
        owner,=legal("<p>Betrieben durch:</p><p><span>Achterberg &amp;</span> <b>Brüggen</b> GbR</p><p>USt-ID: DE123456789</p>")
        self.assertEqual(owner["name"],"Achterberg & Brüggen GbR")
        self.assertIn("Betrieben durch",owner["declaration"])

    def test_separate_registration_and_tax(self):
        owner,=legal("<p>ABC GmbH</p><p>Amtsgericht Berlin HRB 5678</p><p>VAT ID: DE123456789</p><p>Steuernummer: 48/200/40765</p>")
        self.assertEqual((owner["vat_id"],owner["tax_number"],owner["commercial_register"]),("DE123456789","48/200/40765","HRB5678"))

    def test_owner_without_commercial_registration(self):
        owner,=legal("<p>Inhaberin: Petra Müller</p><p>Steuernummer: 48/200/40765</p>")
        self.assertEqual((owner["name"],owner["commercial_register"]),("Petra Müller",""))
        self.assertFalse(legal("<p>Geschäftsführer: Peter Fischer</p><p>VAT ID: DE123456789</p>"))
        self.assertFalse(legal("<p>Verantwortlich: Peter Fischer</p><p>VAT ID: DE123456789</p>"))

    def test_directory_ambiguity(self):
        self.assertFalse(legal("<footer>Lieferfirma GmbH<p>VAT ID: DE123456789</p></footer>","Supplier Directory"))
        self.assertEqual(legal("<p>Achterberg GbR</p><p>Andere GmbH</p><p>VAT ID: DE123456789</p>"),[dict(ambiguous=True)])

    def test_public_suffix_private_and_exception(self):
        self.assertEqual(registrable_domain("x.store.co.uk"),"store.co.uk")
        self.assertEqual(registrable_domain("a.b.github.io"),"b.github.io")
        self.assertEqual(registrable_domain("a.city.kawasaki.jp"),"city.kawasaki.jp")
        self.assertFalse(parent_mail_host("shop.brand.de","otherbrand.de"))
        self.assertFalse(parent_mail_host("tenant.github.io","github.io"))

    def test_shared_suffix_alone_does_not_verify(self):
        owner,=legal("<p>Betreiber: Müller GmbH</p><p>USt-ID: DE123456789</p>")
        item=dict(email="onlineshop@example.de",final_url=owner["url"],source_type="mailto")
        _,status=next(assess_mailboxes("shop.example.de",owner["entity_id"],[owner],[item]))
        self.assertFalse(status["official_email_found"])
        self.assertEqual(status["verification_status"],"needs_review")

    def test_group_contact_is_not_operator_contact(self):
        owner,=legal("<p>Betreiber: Müller GmbH</p><p>USt-ID: DE123456789</p><p>Kontakt der Muttergesellschaft</p><p>E-Mail: onlineshop@example.de</p>")
        item=dict(email="onlineshop@example.de",final_url=owner["url"],source_type="page_text")
        _,status=next(assess_mailboxes("shop.example.de",owner["entity_id"],[owner],[item]))
        self.assertFalse(status["official_email_found"])


class BatchReplayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Later operator evidence and spend in the live workspace change historical eligibility.
        cls.source = ROOT / "results/german-dealer-67f8a192-offline-final/reconciled.sqlite3"
        if not cls.source.is_file():
            raise unittest.SkipTest("Offline audited database not installed")
        cls.temp=tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.temp.cleanup)
        cls.directory=Path(cls.temp.name)/"reconciled"
        with closing(readonly(cls.source)) as db:
            cls.protected=fingerprints(db)
        with patch("search._tavily",side_effect=AssertionError),patch("llm.call_structured",side_effect=AssertionError),patch("httpx.Client.send",side_effect=AssertionError):
            cls.result=reconcile(cls.source,cls.directory)
        cls.metrics=cls.result["after"]
        cls.path=cls.directory/"reconciled.sqlite3"

    def test_raw_inputs_and_batch_denominators(self):
        self.assertEqual((self.result["replayed_screen_count"],len(self.result["http_events"]),self.result["replayed_page_count"]),(15,13,8))
        self.assertEqual([self.metrics[k] for k in ("checked_domains","related_entities","channel_lookup_started","business_pages_read",
                          "identified_entities","identity_not_checked_entities","technical_failure_entities")],[15,4,4,2,2,11,2])

    def test_original_seven_records(self):
        self.assertEqual((self.metrics["official_email_entities"],self.metrics["distinct_official_email_addresses"],
                          self.metrics["email_evidence_records"]),(2,2,7))
        e=self.result["emails"]
        self.assertTrue(all(x["raw_evidence_snippet"] and x["observed_at"] and x["snapshot_hash"] for x in e))

    def test_purpose_and_attribution(self):
        matches=[e for e in self.result["emails"] if e["email_type"]=="online_shop"]
        self.assertEqual(len(matches),4)
        for e in matches:
            self.assertEqual((e["email_purpose"],e["outreach_suitability"],e["deliverability"],e["marketing_basis"]),
                             ("needs_review","needs_review","not_tested","unknown"))
            self.assertEqual((e["page_host"],e["email_host"]),("shop.schwimmbad-technik.de","schwimmbad-technik.de"))
            self.assertTrue(e["identity_url"].endswith("/impressum/") and e["entity_id"] and e["official_email_found"])

    def test_form_and_email_sets(self):
        self.assertEqual([self.metrics[k] for k in ("email_and_form_entities","form_only_entities","no_email_found_entities",
                                                   "lookup_incomplete_entities","email_contactable_prospects")],[2,0,0,2,2])
        case=next(c for c in self.metrics["candidates"] if c["domain"]=="dolphinpoolroboterde.com")
        self.assertEqual((case["recorded_lookup_state"],case["lookup_state"],case["failed_request"]["stage"]),
                         ("technical_failure","incomplete","robots"))

    def test_target_and_actual_replacements(self):
        self.assertEqual([self.metrics[k] for k in ("additional_candidates_examined","successful_replacements","target_remaining")],[10,0,3])
        self.assertEqual(self.result["original_snapshot"]["qualified_count"],0)

    def test_excel_and_ui_projection(self):
        with closing(readonly(self.path)) as db:
            self.assertEqual(batch_report(db,"tidenvo",BATCH),self.metrics)
        book=load_workbook(self.directory/"reconciled.xlsx",read_only=True)
        try:
            self.assertEqual({r[17] for r in list(book["邮件开发客户"].values)[1:]},set(self.metrics["qualified_entity_ids"]))
            self.assertEqual(dict(list(book["批次统计"].values)[1:]),{label:self.metrics[key] for key,label in METRIC_LABELS.items()})
        finally:
            book.close()

    def test_review_queue_and_preserved_tiers(self):
        queue=self.result["verification_queue"]
        self.assertEqual({r["domain"] for r in queue},set(QUESTIONS))
        self.assertTrue(all(r["state"]=="pending" and all(r[k] for k in ("title","snippet","url","product_clue","role_clue","screening_reason","question")) for r in queue))
        self.assertEqual([c["tier"] for c in self.metrics["candidates"]].count("C"),11)
        self.assertNotIn("schwimmbadtechnik-fkb.de",[c["domain"] for c in self.metrics["candidates"]])

    def test_migration_and_protected_history(self):
        with closing(readonly(self.path)) as db:
            self.assertEqual(db.execute("select max(version) from outreach_schema").fetchone()[0],3)
            self.assertEqual(fingerprints(db),self.protected)
        with closing(readonly(self.source)) as db:
            self.assertEqual(fingerprints(db),self.protected)

    def test_historical_task_recovers_in_place_from_saved_pages(self):
        from ui_services.email_search import run_saved
        path=Path(self.temp.name)/"in-place.db"
        with closing(readonly(self.path)) as src,closing(sqlite3.connect(path)) as copy:
            src.backup(copy)
        ws=fixtures.IsolatedWorkspace(path)
        with ws.connect() as db:
            original=db.execute("SELECT result FROM outreach_batches WHERE id=?",(BATCH,)).fetchone()[0]
            initial_calls=db.execute("SELECT count(*) FROM outreach_calls").fetchone()[0]
        def stop_before_query(message):
            raise InterruptedError("offline checkpoint")
        with self.assertRaises(InterruptedError):
            run_saved(ws,BATCH,BATCH,stop_before_query,resume=True)
        with ws.connect() as db:
            r=batch_report(db,"tidenvo",BATCH)
            self.assertEqual((r["batch_id"],r["qualified_existing"],r["qualified_new"],r["remaining"],
                              r["per_wave_candidate_cap"],r["total_candidate_cap"]),(BATCH,2,0,3,9,27))
            self.assertEqual(db.execute("SELECT count(*) FROM outreach_calls").fetchone()[0],initial_calls)
            self.assertEqual(db.execute("SELECT result FROM outreach_batches WHERE id=?",(BATCH,)).fetchone()[0],original)

    def test_both_can_prepare_with_recorded_recipient(self):
        path=Path(self.temp.name)/"mock-mail.db"
        with closing(readonly(self.path)) as src,closing(sqlite3.connect(path)) as dst:
            src.backup(dst)
        with contacts.database(path) as db,patch.object(mail_drafts.config,"PROVIDER","openai_compat"),patch.object(mail_drafts.config,"OPENAI_BASE_URL","https://api.deepseek.com"):
            for d in self.metrics["deliveries"]:
                with self.subTest(domain=d["domain"]),patch("llm.call_structured",side_effect=[
                    llm.LLMResult({"subject":"Frage zum Sortiment","paragraphs":[{"text":"Guten Tag, führen Sie Poolroboter?","owner":"customer","keys":["e1"]},{"text":"Unser Katalog führt den TD-PC101 als kabellosen Poolreiniger.","owner":"supplier","keys":["tidenvo/TD-PC101/product_type"]}]},20,10,"fixture"),
                    llm.LLMResult({"passed":True,"issues":[]},10,5,"fixture")]):
                    version,status=mail_drafts.generate(db,d["prospect_id"],d["scenario_id"],"isolated-"+d["domain"])
                    self.assertEqual(status,"draft")
                    brief=json.loads(db.execute("SELECT brief FROM mail_attempts WHERE id=?",(version,)).fetchone()[0])
                    self.assertIn(brief["recipient_email"],d["emails"])
                    self.assertEqual(brief["recipient_purpose"],"needs_review" if d["domain"].startswith("shop.") else "info")
                    self.assertEqual(brief["marketing_basis"],"unknown")

    def test_v2_ddl_failure_rolls_back(self):
        import outreach_store
        with closing(sqlite3.connect(":memory:")) as old,closing(sqlite3.connect(":memory:")) as db:
            old.executescript(outreach_store.DDL)
            old.execute("CREATE TABLE outreach_schema(version INTEGER PRIMARY KEY)")
            old.execute("INSERT INTO outreach_schema VALUES(1)")
            old.execute("INSERT INTO outreach_batches VALUES('historic','demo','intent','{}',5,'archived','before')")
            old.commit()
            old.backup(db)
            db.execute("CREATE TABLE operator_attributes(dummy)")
            with self.assertRaises(sqlite3.OperationalError):
                outreach_store.migrate(db)
            self.assertEqual(db.execute("SELECT max(version) FROM outreach_schema").fetchone()[0],1)
            self.assertIsNone(db.execute("SELECT name FROM sqlite_master WHERE name='mailbox_assessments'").fetchone())
            self.assertEqual(db.execute("SELECT result FROM outreach_batches").fetchone()[0],"archived")


class FutureRunTests(unittest.TestCase):
    def setUp(self):
        self.fixture=fixtures.EmailSearchTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        original=self.fixture.ws.db
        copy=original.with_name("runtime-copy.db")
        with closing(readonly(original)) as src,closing(sqlite3.connect(copy)) as dst:
            src.backup(dst)
        self.fixture.ws.db=copy

    def test_www_first_request(self):
        f=self.fixture
        h=f.company("www.dealer.de",9)
        f.rounds=[[h]]
        f.run_batch(1)
        self.assertEqual(f.visits[0],("www.dealer.de","/robots.txt"))
        with f.ws.connect() as db:
            self.assertEqual(db.execute("SELECT domain FROM outreach_candidates").fetchone()[0],"dealer.de")

    def test_robots_eof_no_homepage_or_negative_email(self):
        f=self.fixture
        f.rounds=[[f.company("blocked.de",7)]]
        def refuse(req):
            f.visits.append((req.url.host,req.url.path))
            raise httpx.ConnectError("TLS: unexpected EOF while reading")
        f.serve=refuse
        result=f.run_batch(1)
        self.assertEqual(f.visits,[("blocked.de","/robots.txt")]*2)
        case=result["candidates"][0]
        self.assertEqual((case["lookup_state"],case["errors"][0]["stage"]),("incomplete","robots"))
        self.assertEqual(result["no_email_found_entities"],0)

    def test_form_only_and_coverage(self):
        f=self.fixture
        f.rounds=[[f.company("form.de",3,'<h1>Kontakt</h1><form><textarea name="message"></textarea></form>'),
                   f.company("unknown.de",5)]]
        f.pages["unknown.de","/"]="<p>Willkommen</p>"
        r=f.run_batch(1)
        self.assertEqual((r["form_only_entities"],r["no_email_found_entities"],r["email_and_form_entities"]),(1,1,0))
        with f.ws.connect() as db:
            for k,v in batch_report(db,"demo",r["batch_id"]).items():
                self.assertEqual(v,r[k],k)

    def test_persisted_order_and_reasons(self):
        f=self.fixture
        h=f.company("good.de",2)
        f.rounds=[[dict(h,url="https://tracker.de/trck/x",title="Supplier directory"),h]]
        r=f.run_batch(1)
        self.assertEqual(r["candidates"][0]["domain"],"good.de")
        with f.ws.connect() as db:
            rows=db.execute("SELECT domain,reasons,hits FROM search_priorities ORDER BY score DESC").fetchall()
            self.assertEqual([x["domain"] for x in rows],["good.de","tracker.de"])
            self.assertIn("跟踪链接",json.loads(rows[1]["reasons"]))

    def test_404_home_uses_alternate_with_own_robots(self):
        f=self.fixture
        h=f.company("dealer.de",3)
        f.pages["www.dealer.de","/"]=404
        f.rounds=[[dict(h,url="https://www.dealer.de/products")]]
        r=f.run_batch(1)
        self.assertEqual(f.visits[:4],[("www.dealer.de","/robots.txt"),("www.dealer.de","/"),
                                       ("dealer.de","/robots.txt"),("dealer.de","/")])
        self.assertEqual(r["qualified_count"],1)

    def test_pending_c_is_examined_but_remains_c(self):
        from outreach_store import bind_batch
        f=self.fixture
        f.company("dealer.de",2)
        with f.ws.connect(True) as db:
            key=bind_batch(db,"past","demo",["past"],2)
            hit=SearchHit(url="https://dealer.de/products",title="Trekking tent kaufen",snippet="Fachhändler",observed_at=None)
            candidate_priority.record_review(db,key,f.ctx,"dealer.de",hit,"product_category_unconfirmed")
        f.model.side_effect=lambda *a,**k:llm.LLMResult({"items":[{"domain":"dealer.de","claims":[]}]},10,3,"fixture")
        r=f.run_batch(1)
        self.assertEqual((r["channel_lookup_started"],r["candidates"][0]["tier"],r["qualified_count"]),(1,"C",0))
        with f.ws.connect() as db:
            self.assertEqual(tuple(db.execute("SELECT source_batch,domain,state FROM verification_events").fetchone()),
                             ("past","dealer.de","verified_not_upgraded"))

    def test_guide_market_and_product_ranking(self):
        ctx=self.fixture.ctx
        def score(title,snippet,path):
            return candidate_priority.signals(SearchHit(url="https://dealer.de/"+path,title=title,snippet=snippet,observed_at=None),ctx)
        detail=score("Trekking tent AB123","kaufen","produkte/AB123")
        category=score("Trekking tent","Fachhändler","collections/tents")
        guide=score("Kaufratgeber trekking tent","Kein Versand nach Deutschland","ratgeber")
        self.assertGreater(detail["score"],category["score"])
        self.assertGreater(category["score"],guide["score"])
        self.assertIn("明确排除目标市场",guide["reasons"])
