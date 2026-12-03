import json
import multiprocessing
import sqlite3
import tempfile
import unittest
from contextlib import closing, contextmanager
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import httpx

import contacts
import discover
import llm
import mail_drafts
import outreach_store
import screening
from profiles import MailProfile, save_mail_profile
from schemas import ResearchContext
from sources import SearchHit
from ui_services import business
from ui_services.email_search import run
from ui_services.workspace import UI_SCHEMA


class IsolatedWorkspace:
    def __init__(self,path):
        self.db=path

    def path(self,*parts):
        return self.db.parent.joinpath(*parts)

    @contextmanager
    def connect(self,write=False):
        with closing(sqlite3.connect(self.db,timeout=10)) as db, db:
            db.row_factory=sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            yield db


def contend(path,start,result):
    ws=IsolatedWorkspace(path)
    start.wait(10)
    try:
        with ws.connect(True) as db:
            call=outreach_store.reserve(db,"race","http",str(uuid4()))
            outreach_store.settle(db,call,"settled",cost=0)
        result.put("settled")
    except outreach_store.BudgetStop as exc:
        result.put(str(exc))


class EmailSearchTests(unittest.TestCase):
    def setUp(self):
        temp=self.enterContext(tempfile.TemporaryDirectory())
        self.ws=IsolatedWorkspace(Path(temp)/"isolated.sqlite")
        with contacts.database(self.ws.db) as db:
            db.executescript(UI_SCHEMA+mail_drafts.SCHEMA)
            save_mail_profile(db,MailProfile(supplier_id="demo",facts=[
                dict(field="product",value="Trekking tent",status="confirmed",basis="supplier catalogue")]),0)
        self.ctx=ResearchContext(supplier_id="demo",supplier_name="Demo",mode="brand_distribution",
            product=dict(product_id="tent",name="trekking tent"),target_markets=["Germany"],target_customer_types=["retailer"])
        self.plan=[discover.Query(query="trekking tent Händler",angle="retail",language="de",target_market="Germany")]
        self.pages={}
        self.visits=[]
        self.rounds=[]
        self.model=self.enterContext(patch("llm.call_structured",side_effect=self.answer))
        self.search=self.enterContext(patch("search._tavily",side_effect=lambda *a,**k:self.rounds.pop(0) if self.rounds else []))
        factory=httpx.Client
        self.enterContext(patch("research_fetch.httpx.Client",side_effect=lambda **kw:factory(transport=httpx.MockTransport(self.serve),**kw)))

    def serve(self,req):
        host,path=req.url.host,req.url.path
        self.visits.append((host,path))
        if path=="/robots.txt":
            return httpx.Response(404)
        body=self.pages.get((host,path),"")
        if isinstance(body,Exception):
            raise body
        if isinstance(body,int):
            return httpx.Response(body)
        return httpx.Response(200,headers={"content-type":"text/html"},text=body)

    @staticmethod
    def answer(system,user,*args,**kwargs):
        items=json.loads(user.splitlines()[-1])
        return llm.LLMResult({"items":[dict(domain=r["domain"],claims=[dict(fragment_id=r["fragments"][0]["id"],
            subject={"kind":"site_operator"},predicate="lists_product",object="trekking tent")]) for r in items]},80,20,"fixture")

    def hit(self,domain):
        return dict(url="https://"+domain+"/products",title="Buy a trekking tent",snippet="Shop online. info@"+domain)

    def company(self,domain,num,body=None):
        name=f"Example {num} GmbH"
        legal=f"<footer><p>{name}</p><p>USt-ID: DE{num:09}</p></footer>"
        self.pages[domain,"/"]=legal+(body if body is not None else f'<a href="mailto:sales@{domain}">Sales</a>')
        return self.hit(domain)

    def run_batch(self,n,**kw):
        return run(self.ws,str(uuid4()),self.ctx,self.plan,n,"retail",lambda _:None,**kw)

    def test_target_five_independent_entities_with_backfill(self):
        form='<h1>Kontakt</h1><form><textarea name="message"></textarea></form>'
        self.rounds=[[self.company("form.example",10,form),self.company("tel.example",11,'<a href="tel:+49123">Call</a>'),
                      self.company("none.example",12,""),self.company("a.example",1),self.company("alias.example",1),
                      self.company("down.example",13),self.hit("a.example")],
                     [self.company(f"firm{i}.example",i) for i in range(2,6)]]
        self.pages["down.example","/"]=httpx.ReadTimeout("timeout")
        r=self.run_batch(5)
        self.assertEqual((r["qualified_count"],r["remaining"],r["stop_reason"]),(5,0,"target_reached"))
        self.assertEqual((r["form_only_count"],r["technical_failure_count"],r["backfill_count"]),(1,1,5))
        self.assertEqual(self.search.call_count,2)
        with self.ws.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM prospects").fetchone()[0],10)
        self.assertEqual(self.run_batch(5)["batch_id"],r["batch_id"])
        self.assertEqual(self.search.call_count,2)

    def test_named_new_batch_and_readonly_export_membership(self):
        from export_outreach import export
        from openpyxl import load_workbook
        from ui_services.email_search import batch_report

        self.rounds=[[self.company("a.example",1),self.company("form.example",2,
            '<h1>Kontakt</h1><form><textarea name="message"></textarea></form>'),self.company("b.example",3)]]
        first=self.run_batch(2)
        with self.ws.connect() as db:
            report=batch_report(db,"demo",first["batch_id"])
        self.assertEqual(len(report["others"]),1)
        path=self.ws.path("test.xlsx")
        export(self.ws.db,path,supplier="demo",batch=first["batch_id"],expected_entities=report["qualified_entity_ids"])
        book=load_workbook(path,read_only=True)
        try:
            self.assertEqual({r[17] for r in list(book["邮件开发客户"].values)[1:]},set(first["qualified_entity_ids"]))
            self.assertEqual(book["其他相关候选"].max_row,2)
        finally:
            book.close()
        with self.assertRaisesRegex(ValueError,"资格已变化"):
            export(self.ws.db,self.ws.path("stale.xlsx"),supplier="demo",batch=first["batch_id"],expected_entities=[])
        second=self.run_batch(2,new_after=first["batch_id"])
        self.assertNotEqual(first["batch_id"],second["batch_id"])
        self.assertEqual(second["batch_id"],self.run_batch(2,new_after=first["batch_id"])["batch_id"])

    def test_official_sources_and_navigation(self):
        host="dealer.example"
        self.rounds=[[self.hit(host)]]
        self.pages[host,"/"]='<a href="/third">About</a><a href="/second">Kontakt</a><a href="/first">Impressum</a>'
        self.pages[host,"/first"]='<h1>Impressum</h1><p>Dealer GmbH</p><p>VAT ID: DE123456789</p>'
        self.pages[host,"/second"]='<p>sales@dealer.example</p><a href="mailto:info@dealer.example?subject=Hello">Mail</a><p>support@dealer.example group@parent.example</p>'
        r=self.run_batch(1)
        self.assertEqual(r["qualified_count"],1)
        self.assertEqual([p for _,p in self.visits],["/robots.txt","/","/first","/second"])
        with self.ws.connect() as db:
            ev=[dict(row) for row in db.execute("SELECT * FROM email_evidence")]
        self.assertEqual({e["email"] for e in ev if e["verification_status"]=="official_business"},{"sales@dealer.example","info@dealer.example"})
        self.assertEqual({e["source_type"] for e in ev},{"mailto","page_text"})
        self.assertTrue(all(e["raw_evidence_snippet"] and e["snapshot_hash"] and e["observed_at"] for e in ev))
        self.assertTrue(all((e["deliverability"],e["marketing_basis"])==("not_tested","unknown") for e in ev))

    def test_ambiguous_identity_directory_and_snippet(self):
        self.rounds=[[self.company("shared.example",7),self.company("directory.example",8),self.company("snippet.example",9,"")]]
        self.pages["shared.example","/"]=self.pages["shared.example","/"].replace("</footer>","<p>Another AG</p></footer>")
        self.pages["directory.example","/"]="<title>Supplier directory</title>"+self.pages["directory.example","/"]
        r=self.run_batch(1)
        self.assertEqual((r["qualified_count"],r["remaining"],r["stop_reason"]),(0,1,"candidates_exhausted"))
        with self.ws.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM email_evidence WHERE verification_status='official_business'").fetchone()[0],0)

    def test_hold_mail_gate_and_form_cache(self):
        self.rounds=[[self.company("form.example",3,'<h1>Kontakt</h1><form><textarea name="message"></textarea></form>')]]
        r=self.run_batch(1)
        pair=r["candidates"][0]["pair"]
        with self.ws.connect(True) as db,patch.object(mail_drafts.config,"PROVIDER","openai_compat"),patch.object(mail_drafts.config,"OPENAI_BASE_URL","https://api.deepseek.com"):
            with self.assertRaisesRegex(ValueError,"邮箱"):
                mail_drafts.generate(db,*pair,"mail")
            self.company("form.example",3)
            contacts.collect_for_scenario(db,*pair,pages=4,requests=10)
            db.commit()
            entry=contacts.scenario_row(db,*pair)
            self.assertTrue(entry["email_contactable_prospect"])
            self.assertEqual(entry["marketing_basis"],"unknown")
            self.model.side_effect=[llm.LLMResult({"subject":"Produktfrage","paragraphs":[{"text":"Guten Tag, führen Sie Trekkingzelte?","owner":"customer","keys":["e1"]}]},30,10,"fixture"),
                                   llm.LLMResult({"passed":True,"issues":[]},20,5,"fixture")]
            _,status=mail_drafts.generate(db,*pair,"mail")
            self.assertEqual(status,"draft")
            self.assertEqual(db.execute("SELECT count(*) FROM outreach_calls WHERE service='mail'").fetchone()[0],2)

    def test_missing_id_and_local_validation(self):
        batch=[dict(domain=d,search_hits=[SearchHit(**self.hit(d),observed_at=None)]) for d in ("a.example","b.example")]
        inputs,_=screening.prepare(batch,self.ctx)
        claims=[dict(fragment_id=inputs[d][1][0].fragment_id,object="trekking tent",subject={"kind":"site_operator"},
                     predicate="lists_product") for d in inputs]
        coverage=screening.interpret(self.ctx,batch,inputs,[dict(claims=[claims[0]]),dict(domain="b.example",claims=[])])
        self.assertFalse(any(coverage.values()))
        for invalid in ([],claims):
            coverage=screening.interpret(self.ctx,batch,inputs,[dict(claims=invalid)])
            self.assertEqual(len(coverage["missing"]),2)

    def test_unknown_is_not_free_or_retryable(self):
        self.search.side_effect=TimeoutError()
        for _ in range(2):
            result=self.run_batch(2)
            self.assertEqual(result["task_status"],"paused")
        self.assertEqual(self.search.call_count,1)
        with self.ws.connect() as db:
            row=db.execute("SELECT state,cost FROM outreach_calls").fetchone()
            self.assertEqual(row["state"],"unknown_cost")
            self.assertGreater(row["cost"],0)

    def test_invalid_json_and_incomplete_http(self):
        self.rounds=[[self.company("one.example",1)]]
        self.pages["one.example","/"]='<a href="/legal">Impressum</a>'
        self.pages["one.example","/legal"]=503
        self.model.side_effect=[llm.LLMOutputError("bad","{",None,5,10),llm.LLMResult({"items":[dict(domain="one.example",claims=[])]},10,10,"fixture")]
        r=self.run_batch(1)
        self.assertEqual(self.model.call_count,2)
        self.assertEqual(r["candidates"][0]["lookup"],"incomplete")
        self.assertEqual(r["remaining"],1)

    def test_migration_and_stale_followup(self):
        self.rounds=[[self.company("one.example",1)]]
        pair=self.run_batch(1)["candidates"][0]["pair"]
        with self.ws.connect(True) as db:
            version=contacts.scenario_row(db,*pair)["state_version"]
        business.change_restrictions(self.ws,"demo",pair,"manual hold",version,block=True)
        with self.assertRaisesRegex(ValueError,"刷新"):
            business.followup(self.ws,"demo",pair,"reviewing","stale",version)
        with self.ws.connect(True) as db:
            past=list(db.execute("SELECT * FROM state_events"))
            for _ in range(2):
                outreach_store.migrate(db)
            self.assertEqual(list(db.execute("SELECT * FROM state_events")),past)
            self.assertTrue(contacts.scenario_row(db,*pair)["contact_restricted"])

    def test_unrecoverable_screen_backfills_without_business_record(self):
        self.rounds=[[self.company("bad.example",1),self.company("good.example",2)]]
        def answer(*args,**kwargs):
            if "bad.example" in args[1]:
                return llm.LLMResult({"items":[{"claims":[]}]},40,5,"fixture")
            return self.answer(*args,**kwargs)
        self.model.side_effect=answer
        report=self.run_batch(1)
        self.assertEqual((report["qualified_count"],report["technical_failure_count"],report["backfill_count"]),(1,1,1))
        with self.ws.connect() as db:
            self.assertIsNone(db.execute("SELECT id FROM prospects WHERE domain='bad.example'").fetchone())
        self.assertEqual(self.model.call_count,3)

    def test_alias_restriction_and_multiple_mailboxes(self):
        self.rounds=[[self.company("a.example",1),self.company("alias.example",1),
                      self.company("b.example",2)]]
        self.pages["alias.example","/"]+="<p>info@alias.example</p>"
        report=self.run_batch(2)
        self.assertEqual(report["qualified_count"],2)
        with self.ws.connect(True) as db:
            first,alias=report["candidates"][:2]
            self.assertEqual(first["entity_id"],alias["entity_id"])
            contacts.set_state(db,*first["pair"],unsubscribe=True,expected_state_version=0,reason="manual unsubscribe")
            entry=contacts.scenario_row(db,*alias["pair"])
            self.assertTrue(entry["contact_restricted"])
            self.assertFalse(entry["email_contactable_prospect"])
            self.assertEqual(len(entry["official_business_emails"]),2)
        after=self.run_batch(2)
        self.assertEqual((after["remaining"],after["qualified_count"]),(1,1))

    def test_budget_stops_and_cost_reconciliation(self):
        for resource in ("credits","tavily","usd","models","tokens","http"):
            with self.subTest(resource=resource):
                self.rounds=[[self.company("budget.example",5)]]
                before=self.search.call_count
                r=run(self.ws,str(uuid4()),self.ctx,self.plan,1,resource,lambda _:None,limits={resource:0})
                self.assertEqual(r["remaining"],1)
                self.assertEqual(r["stop_reason"],resource+"_limit")
                self.assertEqual(self.search.call_count-before,int(resource in ("models","tokens","http")))
        def denied(q,n,*,on_response,**options):
            on_response(401)
            raise RuntimeError("unauthorized")
        self.search.side_effect=denied
        before=self.search.call_count
        r=self.run_batch(1)
        self.assertEqual(r["stop_reason"],"authorization_failed")
        self.assertEqual(self.search.call_count-before,1)

    def test_reconcile_saved_screen_without_model_replay(self):
        self.rounds=[[self.company("settle.example",6)]]
        def missing_usage(*args,**kwargs):
            result=self.answer(*args,**kwargs)
            result.input_tokens=None
            return result
        self.model.side_effect=missing_usage
        r=self.run_batch(1)
        self.assertEqual((r["task_status"],self.model.call_count),("paused",1))
        self.assertGreater(r["budget"]["unknown_cost_reserve"],0)
        with self.ws.connect(True) as db:
            row=db.execute("SELECT id FROM outreach_calls WHERE state='unknown_cost'").fetchone()
            outreach_store.reconcile_cost(db,row[0],actual_cost=0.001,tokens=100,reason="offline provider receipt")
        recovered=self.run_batch(1)
        self.assertEqual((recovered["qualified_count"],self.model.call_count,self.search.call_count),(1,1,1))

    def test_old_schema_migration_rollback_and_replay(self):
        old=IsolatedWorkspace(self.ws.db.with_name("old.sqlite"))
        with old.connect(True) as db:
            db.executescript(contacts.SCHEMA+mail_drafts.SCHEMA)
            db.execute("INSERT INTO prospects VALUES('old','demo','old.example','https://old.example',1)")
            db.execute("INSERT INTO scenarios VALUES('old','scene','{}','declined')")
            db.execute("INSERT INTO state_events VALUES(NULL,'old','scene','note','retain','human','yesterday')")
            db.execute("""INSERT INTO mail_attempts(batch,prospect_id,scenario_id,created,state,fingerprint,brief,
                        model,reserved,review) VALUES('old','old','scene','yesterday','draft','key','{}','fixture',0,'approved')""")
            db.execute("INSERT INTO mail_revisions VALUES(NULL,1,'yesterday','approved subject','manual body','approved')")
            db.commit()
            for _ in range(2):
                outreach_store.migrate(db)
            self.assertEqual(db.execute("SELECT version FROM outreach_schema").fetchall()[0][0],1)
            self.assertEqual(tuple(db.execute("SELECT body,review FROM mail_revisions").fetchone()),("manual body","approved"))
            self.assertEqual(db.execute("SELECT do_not_contact FROM prospects").fetchone()[0],1)
            self.assertEqual(db.execute("SELECT value FROM state_events").fetchone()[0],"retain")
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE TABLE operator_sources(unexpected TEXT)")
            with self.assertRaises(sqlite3.OperationalError):
                outreach_store.migrate(db)
            self.assertFalse(db.execute("SELECT 1 FROM sqlite_master WHERE name='outreach_entities'").fetchone())

    def test_historical_hold_is_an_evidence_gap(self):
        from contact_preparation import readiness
        result=readiness(self.ctx,dict(prescreen_status="hold",verified_source_statements=[],
                         inferences={"archived_triage":{"next_action":"hold"}},sources=[]))
        self.assertEqual(result["tier"],"C")

    def test_processes_compete_for_last_request(self):
        with self.ws.connect(True) as db:
            limits=outreach_store.limits_for(1)
            limits["http"]=1
            outreach_store.bind_batch(db,"race","demo",["x"],1,limits)
        ctx=multiprocessing.get_context("spawn")
        event,queue=ctx.Event(),ctx.Queue()
        workers=[ctx.Process(target=contend,args=(self.ws.db,event,queue)) for _ in range(2)]
        for worker in workers:
            worker.start()
        event.set()
        for worker in workers:
            worker.join(30)
            self.assertEqual(worker.exitcode,0)
        self.assertCountEqual([queue.get(timeout=3),queue.get(timeout=3)],["settled","http_limit"])
