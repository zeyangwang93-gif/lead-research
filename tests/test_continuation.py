import json
import os
import unittest
from unittest.mock import patch

from openpyxl import load_workbook
import llm
from export_outreach import export
from ui_services.email_search import batch_report
import test_email_search as fixtures


class ContinuationTests(unittest.TestCase):
    def setUp(self):
        self.f=fixtures.EmailSearchTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)

    def baseline(self):
        f=self.f
        f.rounds=[[f.company("first.de",101),f.company("second.de",102)]]
        first=f.run_batch(5,limits={"candidates":2})
        self.assertEqual((first["qualified_count"],first["remaining"]),(2,3))
        # Represent a pre-wave historical delivery. Keep its original business rows,
        # calls, fees, qualifications and snapshot intact in this isolated fixture.
        with f.ws.connect(True) as db:
            for table in ("campaign_waves","campaign_slots","search_campaigns"):
                db.execute("DELETE FROM "+table+" WHERE batch=?",(first["batch_id"],))
        return first

    def test_two_existing_then_three_waves(self):
        f=self.f
        first=self.baseline()
        parent=first["batch_id"]
        with f.ws.connect() as db:
            original=db.execute("SELECT result FROM outreach_batches WHERE id=?",(parent,)).fetchone()[0]
        groups=[]
        for wave in range(2):
            empty=[f.company(f"empty{wave}{i}.de",300+10*wave+i,"") for i in range(8)]
            groups.append([f.hit("first.de"),f.company(f"added{wave}.de",200+wave),*empty])
        f.rounds=[*groups,[f.company("finish.de",205),f.company("unused.de",206)]]
        report=f.run_batch(5,new_after=parent)
        self.assertEqual((report["campaign_target"],report["qualified_existing"],report["qualified_new"],
                          report["remaining_target"],report["stop_reason"]),(5,2,3,0,"target_reached"))
        self.assertEqual((report["per_wave_candidate_cap"],report["total_candidate_cap"],report["expansion_rounds_used"]),(9,27,2))
        self.assertEqual(len(report["others"]),16)
        self.assertNotIn(("unused.de","/"),f.visits)
        key=report["batch_id"]
        with f.ws.connect() as db:
            self.assertEqual([r[0] for r in db.execute("SELECT count(*) FROM campaign_slots WHERE batch=? GROUP BY wave ORDER BY wave",(key,))],[9,9,1])
            self.assertEqual([d["round"] for d in report["candidates"] if d["qualified"]],[0,1,2])
            self.assertEqual([json.loads(row[0])["remaining"] for row in db.execute(
                "SELECT basis FROM campaign_waves WHERE batch=? ORDER BY wave",(key,))],[3,2,1])
            self.assertEqual(len(set(db.execute("SELECT operation FROM outreach_calls WHERE batch=? AND service='tavily'",(key,)).fetchall())),3)
            self.assertEqual(db.execute("SELECT result FROM outreach_batches WHERE id=?",(parent,)).fetchone()[0],original)
            self.assertEqual(db.execute("SELECT remaining_target FROM search_campaigns WHERE batch=?",(key,)).fetchone()[0],0)
            self.assertEqual(json.loads(db.execute("SELECT plan FROM campaign_waves WHERE batch=? AND wave=2",(key,)).fetchone()[0])[0]["language"],"de")
            ids=batch_report(db,"demo",key)["qualified_entity_ids"]
        before=(f.search.call_count,f.model.call_count,len(f.visits))
        self.assertEqual(f.run_batch(5,new_after=key)["batch_id"],key)
        self.assertEqual((f.search.call_count,f.model.call_count,len(f.visits)),before)
        path=f.ws.path("campaign.xlsx")
        export(f.ws.db,path,supplier="demo",batch=key,expected_entities=ids)
        wb=load_workbook(path,read_only=True)
        try:
            self.assertEqual({r[17] for r in list(wb["邮件开发客户"].values)[1:]},set(ids))
            from pathlib import Path
            from types import SimpleNamespace
            import streamlit as st
            from streamlit.testing.v1 import AppTest
            from bs4 import BeautifulSoup
            from ui_services.workspace import Workspace
            params={"country":"德国","role":"专业经销商","target_email_prospects":5}
            with f.ws.connect(True) as db:
                db.execute("INSERT INTO ui_tasks VALUES(?, 'demo','search',?,'completed','test',NULL,?,NULL,NULL)",
                           (key,json.dumps(params),json.dumps(report)))
            st.cache_resource.clear()
            self.addCleanup(st.cache_resource.clear)
            with patch.dict(os.environ,LEAD_UI_ACCEPTANCE="1",LEAD_UI_TEST_WORKSPACE=str(f.ws.db.parent),TAVILY_API_KEY="offline",DEEPSEEK_API_KEY="offline"),patch.object(Workspace,"initialize",return_value=f.ws),patch("ui_services.business.profile",
                    return_value=(1,SimpleNamespace(catalogue=True))):
                app=AppTest.from_file(str(Path(__file__).resolve().parents[1]/"web_ui.py"),default_timeout=30)
                app.session_state["navigation"]="潜客搜索"
                app.run()
            self.assertFalse(app.exception or app.error,[e.value for e in app.error])
            shown=set()
            for node in app.get("html"):
                table=BeautifulSoup(node.proto.body,"html.parser")
                if table.th.get_text()=="独立经营主体":
                    shown.add(table.td.get_text())
            self.assertEqual(shown,{r[0] for r in list(wb["邮件开发客户"].values)[1:]})
            self.assertEqual(len(ids),5)
            self.assertEqual(len({r[3] for r in list(wb["渠道与证据"].values)[1:] if r[2]=="邮箱来源"}),5)
        finally:
            wb.close()

    def test_empty_middle_wave_can_reach_a_new_source(self):
        f=self.f
        parent=self.baseline()["batch_id"]
        f.rounds=[[],[],[f.company("late.de",211)]]
        r=f.run_batch(5,new_after=parent)
        self.assertEqual((r["qualified_count"],r["remaining"],r["stop_reason"]),(3,2,"candidates_exhausted"))
        terms=[call.args[0] for call in f.search.call_args_list[-3:]]
        self.assertEqual(len(set(terms)),3)
        self.assertTrue(all("trekking tent" in q and "Händler" in q for q in terms))

    def test_parent_spend_and_unknown_cannot_restart(self):
        f=self.f
        parent=self.baseline()["batch_id"]
        f.search.side_effect=TimeoutError("fixture")
        r=f.run_batch(5,new_after=parent)
        self.assertEqual((r["stop_reason"],r["qualified_existing"],r["qualified_count"]),("unknown_cost",2,2))
        calls=f.search.call_count
        self.assertEqual(f.run_batch(5,new_after=parent)["task_status"],"paused")
        self.assertEqual(f.search.call_count,calls)
        self.assertGreater(r["budget"]["settled_cost"],0)
        self.assertGreater(r["budget"]["unknown_cost_reserve"],0)

    def test_parent_fees_consume_the_continuation_budget(self):
        f=self.f
        parent=self.baseline()["batch_id"]
        calls=f.search.call_count
        r=f.run_batch(5,new_after=parent,limits={"usd":0.019})
        self.assertEqual((r["stop_reason"],r["qualified_count"],r["remaining"]),("usd_limit",2,3))
        self.assertEqual(f.search.call_count,calls)

    def test_c_upgrade_requires_new_official_product_evidence(self):
        f=self.f
        h=f.company("shop.de",520)
        f.pages["shop.de","/products"]="<title>Trekking tent</title><p>Trekking tent. Add to cart</p>"
        f.rounds=[[dict(h,title="trekking tent",snippet="Details")]]
        f.model.side_effect=lambda *a,**k:llm.LLMResult({"items":[{"domain":"shop.de","claims":[]}]},10,3,"fixture")
        r=f.run_batch(1)
        self.assertEqual(r["qualified_count"],1)
        with f.ws.connect() as db:
            self.assertEqual(db.execute("SELECT state FROM campaign_verifications").fetchone()[0],"upgraded")
            tiers=[json.loads(row[0])["tier"] for row in db.execute("SELECT result FROM readiness ORDER BY rowid")]
            self.assertEqual(tiers,["C","B"])

    def test_one_click_three_waves_and_immediate_stop(self):
        f=self.f
        hits=[f.company(f"firm{i}.de",310+i) for i in range(6)]
        f.rounds=[hits[:1],hits[1:3],hits[3:]]
        r=f.run_batch(5)
        self.assertEqual((r["task_status"],r["qualified_count"],r["remaining"]),("completed",5,0))
        self.assertEqual([x["round"] for x in r["candidates"]],[0,1,1,2,2])
        self.assertEqual((f.search.call_count,f.model.call_count),(3,5))
        self.assertFalse(any(domain=="firm5.de" for domain,path in f.visits))

    def test_three_delivered_then_budget_stops_same_job(self):
        f=self.f
        f.rounds=[[f.company(f"firm{i}.de",390+i) for i in range(3)]]
        r=f.run_batch(5,limits={"usd":0.019})
        self.assertEqual((r["qualified_count"],r["remaining"],r["stop_reason"],r["task_status"]),
                         (3,2,"usd_limit","incomplete"))
        self.assertEqual(f.search.call_count,1)

    def test_reopen_interrupted_task_resumes_only_missing_steps(self):
        from uuid import uuid4
        from ui_services import tasks
        from ui_services.email_search import run
        f=self.f
        task=str(uuid4())
        hits=[f.company(f"firm{i}.de",330+i) for i in range(5)]
        f.rounds=[hits[:3],hits[3:]]
        def interrupt_on_next_wave(query):
            if f.model.call_count==3:
                raise ConnectionError("fixture interrupted between waves")
        def first(update):
            return run(f.ws,task,f.ctx,f.plan,5,"retail",interrupt_on_next_wave,new_goal=True)
        params=dict(country="德国",role="专业经销商",target_email_prospects=5)
        tasks.submit(f.ws,task,"demo","search",params,first,background=False)
        reopened=fixtures.IsolatedWorkspace(f.ws.db)
        prior=tasks.history(reopened,"demo")[0]
        self.assertEqual(prior["state"],"interrupted")
        with reopened.connect() as db:
            self.assertEqual(batch_report(db,"demo",task)["qualified_count"],3)
            calls=[tuple(x) for x in db.execute("SELECT * FROM outreach_calls ORDER BY id")]
        from pathlib import Path
        from types import SimpleNamespace
        import streamlit as st
        from streamlit.testing.v1 import AppTest
        from ui_services.workspace import Workspace
        submit=tasks.submit
        with reopened.connect(True) as db:
            db.execute("UPDATE ui_tasks SET state='running',finished=NULL WHERE id=?",(task,))
        with patch.dict(os.environ,LEAD_UI_ACCEPTANCE="1",LEAD_UI_TEST_WORKSPACE=str(f.ws.db.parent),
                        TAVILY_API_KEY="offline",DEEPSEEK_API_KEY="offline"),patch.object(
                Workspace,"initialize",return_value=reopened),patch("ui_services.business.profile",
                return_value=(1,SimpleNamespace(catalogue=True))),patch.object(tasks,"submit",
                side_effect=lambda *args,**kwargs:submit(*args,**kwargs,background=False)):
            for session in range(2):
                st.cache_resource.clear()
                app=AppTest.from_file(str(Path(__file__).resolve().parents[1]/"web_ui.py"),default_timeout=30)
                app.session_state["navigation"]="潜客搜索"
                app.run().run()
                self.assertFalse(app.exception)
                self.assertEqual(f.search.call_count,1)
                button=app.button(key="resume/"+task)
            button.click().run()
            self.assertFalse(app.exception or app.error)
        st.cache_resource.clear()
        submit(reopened,task,"demo","search",params,lambda _:self.fail("stale resume"),background=False,
               resume_finished=prior["finished"])
        with reopened.connect() as db:
            self.assertEqual(len(db.execute("SELECT * FROM search_campaigns").fetchall()),1)
            self.assertEqual(len(db.execute("SELECT * FROM ui_tasks").fetchall()),1)
            self.assertEqual(db.execute("SELECT state FROM ui_tasks").fetchone()[0],"completed")
            self.assertEqual(batch_report(db,"demo",task)["qualified_count"],5)
            self.assertEqual([tuple(x) for x in db.execute("SELECT * FROM outreach_calls ORDER BY id LIMIT ?",(len(calls),))],calls)
        self.assertEqual((f.search.call_count,f.model.call_count),(2,5))

    def test_fresh_campaign_two_two_one(self):
        f=self.f
        f.rounds=[[f.company("a.de",10),f.company("b.de",11)], [f.company("c.de",12),f.company("d.de",13)],
                  [f.company("e.de",14),f.company("spare.de",15)]]
        r=f.run_batch(5)
        self.assertEqual((r["qualified_existing"],r["qualified_new"],r["remaining_target"],r["per_wave_candidate_cap"],r["total_candidate_cap"]),(0,5,0,15,45))
        self.assertEqual([c["round"] for c in r["candidates"]],[0,0,1,1,2])
        self.assertNotIn(("spare.de","/"),f.visits)

    def test_three_wave_exhaustion_respects_a_tighter_cap(self):
        f=self.f
        f.rounds=[[f.company(f"lead{i}.de",200+i,"") for i in range(8)]]
        r=f.run_batch(2,limits={"per_wave_candidate_cap":2,"total_candidate_cap":5})
        self.assertEqual((r["stop_reason"],r["remaining"],r["checked_domains"]),("candidate_limit",2,5))
        self.assertEqual([c["round"] for c in r["candidates"]],[0,0,1,1,2])
        calls=f.search.call_count
        self.assertEqual(calls,1)
        repeated=f.run_batch(2,new_after=r["batch_id"])
        self.assertEqual((repeated["batch_id"],repeated["checked_domains"],f.search.call_count),(r["batch_id"],5,calls))

    def test_c_alias_and_repeat_do_not_restart_verification(self):
        f=self.f
        f.rounds=[[dict(f.company(d,523),title="Trekking tent",snippet="Details") for d in ("source.de","alias.de")],
                  [dict(f.hit("source.de"),title="Trekking tent",snippet="Details")]]
        def empty_claims(system,user,*args,**kw):
            domain=json.loads(user.splitlines()[-1])[0]["domain"]
            return llm.LLMResult({"items":[{"domain":domain,"claims":[]}]},10,3,"fixture")
        f.model.side_effect=empty_claims
        r=f.run_batch(1)
        self.assertEqual(r["qualified_count"],0)
        with f.ws.connect() as db:
            states=[tuple(x) for x in db.execute("SELECT domain,state FROM campaign_verifications ORDER BY rowid")]
            self.assertEqual(states,[("source.de","verified_not_upgraded"),("alias.de","already_verified")])
            self.assertEqual(db.execute("SELECT count(DISTINCT entity) FROM campaign_verifications").fetchone()[0],1)
        self.assertNotIn(("alias.de","/products"),f.visits)
        calls=(len(f.visits),f.model.call_count,f.search.call_count)
        self.assertEqual(f.run_batch(1)["batch_id"],r["batch_id"])
        self.assertEqual(calls,(len(f.visits),f.model.call_count,f.search.call_count))

    def test_interrupted_targeted_read_resumes_without_charging_read_pages(self):
        f=self.f
        f.rounds=[[dict(f.company("resume.de",524),title="trekking tent",snippet="Details")]]
        f.pages["resume.de","/products"]="<title>Trekking tent</title><p>Shop online</p>"
        f.model.side_effect=lambda *a,**k:llm.LLMResult({"items":[{"domain":"resume.de","claims":[]}]},10,3,"fixture")
        from ui_services.email_search import HttpMeter
        start=HttpMeter.start
        def interrupt(meter,url):
            if url.endswith("/products"):
                raise KeyboardInterrupt()
            return start(meter,url)
        with patch.object(HttpMeter,"start",interrupt),self.assertRaises(KeyboardInterrupt):
            f.run_batch(1)
        r=f.run_batch(1)
        self.assertEqual(r["qualified_count"],1)
        self.assertEqual(f.visits,[("resume.de","/robots.txt"),("resume.de","/"),("resume.de","/products")])
        with f.ws.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM lookup_attempts").fetchone()[0],1)
            self.assertEqual(db.execute("SELECT count(*) FROM outreach_calls WHERE service='http'").fetchone()[0],3)
        self.assertEqual(f.model.call_count,1)

    def test_member_directory_is_only_a_referral(self):
        f=self.f
        f.company("member.de",641)
        f.pages["member.de","/listing"]="<title>Trekking tent</title><p>Add to cart</p>"
        f.rounds=[[dict(url="https://association.de/members",title="Trekking tent member directory",
                       snippet="Member website: https://member.de/listing")]]
        def facts(system,user,*args,**kw):
            domain=json.loads(user.splitlines()[-1])[0]["domain"]
            return llm.LLMResult({"items":[{"domain":domain,"claims":[]}]},10,3,"fixture")
        f.model.side_effect=facts
        r=f.run_batch(1)
        self.assertEqual([d["domain"] for d in r["deliveries"]],["member.de"])
        with f.ws.connect() as db:
            source=db.execute("SELECT domain,role_clue FROM targeted_verification WHERE screening_reason='third_party_referral'").fetchone()
            self.assertEqual(source[0],"member.de")
            self.assertIn("https://association.de/members",source[1])
        self.assertNotIn(("association.de","/"),f.visits)
