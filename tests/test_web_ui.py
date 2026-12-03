"""Windows workspace acceptance. External transports are replaced at their boundary."""
import hashlib
import io
import json
import os
import sqlite3
import subprocess
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from openpyxl import load_workbook

import config
import llm
from sources import utc_now
from ui_services import business, tasks
from ui_services.discovery import discover_leads
from ui_services.workspace import ACCEPT, ROOT, PRIMARY, Workspace, readonly


def digest_file(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def source_hashes(workspace):
    files=json.loads(workspace.path("inventory.json").read_text("utf8"))
    return {item["source"]:digest_file(ROOT/item["source"]) for item in files}


class WorkspaceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.live=Workspace()
        cls.before=source_hashes(cls.live)
        cls.live_hash=digest_file(cls.live.db)
        from database_safety import configured_root
        cls.temp=tempfile.TemporaryDirectory(dir=configured_root())
        cls.ws=Workspace(Path(cls.temp.name)/"case").initialize(cls.live)

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()
        assert cls.before==source_hashes(cls.live) and cls.live_hash==digest_file(cls.live.db)

    def test_workspace_persistence_timeout_and_mutex(self):
        with closing(readonly(ROOT/PRIMARY)) as db:
            self.assertEqual(db.execute("PRAGMA query_only").fetchone()[0],1)
        with self.ws.connect(True) as db:
            self.assertEqual(db.execute("PRAGMA busy_timeout").fetchone()[0],30000)
            db.execute("BEGIN IMMEDIATE")
            entered=threading.Event()
            def second_writer():
                with self.ws.connect(True) as other:
                    other.execute("BEGIN IMMEDIATE")
                    entered.set()
            thread=threading.Thread(target=second_writer)
            thread.start()
            self.assertFalse(entered.wait(.1))
        thread.join(5)
        self.assertTrue(entered.is_set())
        with self.assertRaises(ValueError):
            self.ws.path("../../../../profiles")
        h=digest_file(self.ws.db)
        self.ws.initialize(self.live)
        self.assertEqual(h,digest_file(self.ws.db))

    def test_published_snapshot_inherits_windows_project_permissions(self):
        parent=Path(self.temp.name)/"acl"
        parent.mkdir()
        account=subprocess.check_output(["whoami"],text=True).strip()
        subprocess.run(["icacls",str(parent),"/grant",account+":(OI)(CI)M"],capture_output=True,check=True)
        snapshot=Workspace(parent/"snapshot").initialize(self.live)
        for path in (snapshot.root,snapshot.db,snapshot.path("inventory.json")):
            acl=subprocess.check_output(["icacls",str(path)])
            self.assertIn(account.lower().encode()+b":(i)",acl.lower())

    def test_missing_snapshot_files_are_distinct_from_denied_access(self):
        partial=Workspace(Path(self.temp.name)/"partial")
        partial.root.mkdir()
        with self.assertRaisesRegex(ValueError,"缺少文件.*inventory.json"):
            partial.initialize(self.live)
        original_stat=Path.stat
        def restricted(path,*args,**kwargs):
            if path==partial.root/"inventory.json":
                raise PermissionError(13,"Access denied",str(path))
            return original_stat(path,*args,**kwargs)
        with patch.object(Path,"stat",restricted),self.assertRaisesRegex(ValueError,"Windows 账户无法访问"):
            partial.initialize(self.live)
        self.assertEqual(list(partial.root.iterdir()),[])

    def test_task_running_completed_and_orphan_are_idempotent(self):
        t=str(uuid4())
        event=threading.Event()
        calls=[]
        def handler(update):
            calls.append(t)
            update("执行中")
            event.wait(5)
            return {"结果":1}
        try:
            tasks.submit(self.ws,t,"tidenvo","mail",{},handler)
            for same in [t,str(uuid4())]:
                self.assertEqual(tasks.submit(self.ws,same,"tidenvo","mail",{},handler),t)
        finally:
            event.set()
        for _ in range(100):
            row=next(r for r in tasks.history(self.ws,"tidenvo") if r["id"]==t)
            if row["state"]!="running":
                break
            time.sleep(.03)
        self.assertEqual(json.loads(row["result"]),{"结果":1})
        tasks.submit(self.ws,t,"tidenvo","mail",{},handler)
        self.assertEqual(calls,[t])
        orphan=str(uuid4())
        with self.ws.connect(True) as db:
            db.execute("INSERT INTO ui_tasks(id,supplier,kind,params,state,started) VALUES(?,?,?,'{}','running',?)",
                       (orphan,"tidenvo","mail",utc_now()))
        tasks.recover(self.ws)
        tasks.submit(self.ws,orphan,"tidenvo","mail",{},handler,background=False)
        self.assertEqual(next(r["state"] for r in tasks.history(self.ws,"tidenvo") if r["id"]==orphan),"unknown")
        self.assertEqual(calls,[t])

    def test_baseline_search_saved_without_network_or_duplicate(self):
        task=str(uuid4())
        domain="offline-acceptance.example"
        queries=[]
        def tavily(query,count,*,on_response=None,**kwargs):
            queries.append(query)
            if on_response: on_response(200)
            return [dict(url="https://"+domain+"/test",title="Poolroboter",snippet="Offline UI acceptance fixture")]
        response=llm.LLMResult({"items":[{"domain":domain,"claims":[]}]},100,12,"offline")
        # The one-click launch used to abort after the first billable German query
        # when the child process inherited a GBK console.
        console=io.TextIOWrapper(io.BytesIO(),encoding="gbk",errors="strict")
        self.addCleanup(console.close)
        import httpx
        factory=httpx.Client
        transport=httpx.MockTransport(lambda request:httpx.Response(404) if request.url.path=="/robots.txt" else
                                      httpx.Response(200,headers={"content-type":"text/html"},text="<p>Willkommen</p>"))
        with patch("research_fetch.httpx.Client",side_effect=lambda **kw:factory(transport=transport,**kw)),patch.dict(os.environ,TAVILY_API_KEY="offline",DEEPSEEK_API_KEY="offline"),patch("search._tavily",side_effect=tavily),patch("llm.call_structured",return_value=response) as model,patch("sys.stdout",console):
            for _ in range(2):
                tasks.submit(self.ws,task,"tidenvo","search",{},lambda update:discover_leads(
                    self.ws,"tidenvo",task,"德国","批发商",1,update),background=False)
        row=next(r for r in tasks.history(self.ws,"tidenvo") if r["id"]==task)
        self.assertEqual(row["state"],"incomplete",row)
        result=json.loads(row["result"])
        self.assertEqual((result["target_email_prospects"],result["remaining"]),(1,1))
        self.assertEqual(model.call_count,1)
        self.assertEqual(len(queries),6)
        ledger=tasks.accounting(self.ws,task)
        copied=Workspace(Path(self.temp.name)/"copy").initialize(self.ws)
        self.assertEqual(tasks.accounting(copied,task),ledger)
        self.assertIn(domain,[r["entry"]["domain"] for r in business.prospects(self.ws,"tidenvo")])

    def test_real_catalogue_and_mail_generation_with_recorded_response(self):
        # Exercise the recorded draft against the corresponding pre-campaign budget state.
        import contacts
        import mail_drafts
        from ui_services.workspace import backup, UI_SCHEMA
        self.ws = Workspace(Path(self.temp.name) / "recorded-mail")
        backup(ROOT / PRIMARY, self.ws.db)
        with contacts.database(self.ws.db) as db:
            db.executescript(mail_drafts.SCHEMA + UI_SCHEMA)
        self.assertIn("tidenvo",business.suppliers(self.ws))
        v,p=business.profile(self.ws,"tidenvo")
        self.assertEqual((v,len(p.catalogue.models)),(1,14))
        pair=next(r["pair"] for r in business.prospects(self.ws,"tidenvo") if r["name"].startswith("Primepool"))
        with self.ws.connect() as db:
            raw=json.loads(db.execute("SELECT response FROM mail_quality_calls WHERE attempt_id=31").fetchone()[0])
        import httpx
        from contacts import collect_for_scenario
        def serve(request):
            if request.url.path=="/robots.txt":
                return httpx.Response(404)
            domain=request.url.host.removeprefix("www.")
            return httpx.Response(200,headers={"content-type":"text/html"},text=f"<footer><p>Primepool GmbH</p><p>VAT ID: DE111111123</p><p>sales@{domain}</p></footer>")
        with self.ws.connect(True) as db,patch("research_fetch.httpx.Client",return_value=httpx.Client(transport=httpx.MockTransport(serve))):
            collect_for_scenario(db,*pair,pages=4,requests=10)
        test_result=llm.LLMResult(raw,140,80,"offline")
        qa=llm.LLMResult({"passed":True,"findings":[]},100,10,"offline")
        task=str(uuid4())
        with patch.dict(os.environ,DEEPSEEK_API_KEY="offline"),patch.object(config,"PROVIDER","openai_compat"),patch.object(config,"OPENAI_BASE_URL","https://api.deepseek.com"),patch("llm.call_structured",side_effect=[test_result,qa]) as api:
            for _ in range(2):
                tasks.submit(self.ws,task,"tidenvo","mail",{},lambda update:business.generate(
                    self.ws,"tidenvo",pair,task,"de"),background=False)
        row=next(r for r in tasks.history(self.ws,"tidenvo") if r["id"]==task)
        self.assertEqual(row["state"],"completed",row)
        self.assertEqual(api.call_count,2)
        versions=business.versions(self.ws,"tidenvo",pair)
        self.assertGreater(versions[0]["id"],37)
        self.assertTrue(versions[0]["passed"])
        self.assertEqual(versions[0]["review"],"pending_review")
        self.assertEqual({s["owner"] for s in versions[0]["sources"]},{"supplier","customer"})

    def test_review_channel_followup_and_excel(self):
        verify_edits(self,self.ws)

    def test_streamlit_pages_and_rerun(self):
        from streamlit.testing.v1 import AppTest
        with patch.dict(os.environ,LEAD_UI_ACCEPTANCE="1",LEAD_UI_TEST_WORKSPACE=str(self.ws.root),TAVILY_API_KEY="offline",DEEPSEEK_API_KEY="offline"),patch("ui_services.email_search.discover_leads",return_value={"task_status":"completed","测试结果":1}) as search_api:
            app=AppTest.from_file(str(ROOT/"web_ui.py"),default_timeout=60).run()
            self.assertFalse(app.error or app.exception,[e.value for e in app.error])
            pages=["供应商档案","潜客管理","邮件审核","Excel 导出","潜客搜索"]
            for page in pages:
                app.radio(key="navigation").set_value(page).run()
                self.assertFalse(app.error or app.exception,(page,list(app.error),list(app.exception)))
            app.selectbox(key="market/tidenvo").select("英国")
            app.selectbox(key="role/tidenvo").select("批发商")
            app.number_input(key="count/tidenvo").set_value(3).run()
            if any(b.key=="new/search" for b in app.button):
                app.button(key="new/search").click().run()
            next(b for b in app.button if b.label=="开始寻找邮件开发客户").click().run()
            app.radio(key="navigation").set_value("工作台").run()
            app.radio(key="navigation").set_value("潜客搜索").run()
            app.run()
            self.assertEqual(search_api.call_count,1)
            self.assertFalse(app.error or app.exception,[e.value for e in app.error])

    def test_missing_key_prevents_search_until_configuration_is_available(self):
        from streamlit.testing.v1 import AppTest
        from ui_services.runtime import missing_keys
        with patch.dict(os.environ,LEAD_UI_ACCEPTANCE="1",LEAD_UI_TEST_WORKSPACE=str(self.ws.root),TAVILY_API_KEY=" ",DEEPSEEK_API_KEY="offline"),patch("ui_services.runtime._windows_environment",return_value="") as configured,patch(
                "ui_services.email_search.discover_leads") as search_api:
            app=AppTest.from_file(str(ROOT/"web_ui.py"),default_timeout=60).run()
            app.radio(key="navigation").set_value("潜客搜索").run()
            app.selectbox(key="market/tidenvo").select("英国")
            app.selectbox(key="role/tidenvo").select("批发商")
            app.number_input(key="count/tidenvo").set_value(3).run()
            launch=lambda: next(b for b in app.button if b.label in ("开始寻找邮件开发客户","创建新的潜客搜索任务","继续寻找剩余客户"))
            self.assertTrue(launch().disabled)
            self.assertIn("TAVILY_API_KEY",app.warning[0].value)
            self.assertNotIn("DEEPSEEK_API_KEY",app.warning[0].value)
            self.assertFalse(missing_keys("mail"))
            configured.return_value="offline-search"
            app.run()
            self.assertFalse(launch().disabled)
            self.assertFalse(app.warning)
            search_api.assert_not_called()

    def test_profile_edits_require_basis_and_protect_stale_updates(self):
        from profiles import read_mail_profile
        with self.ws.connect() as db:
            version,_=read_mail_profile(db,"tidenvo")
        with self.assertRaises(ValueError):
            business.sender(self.ws,"tidenvo",version,"Test","")
        # A separate snapshot keeps this profile version out of the other mail tests.
        local=Workspace(Path(self.temp.name)/"sender").initialize(self.live)
        business.sender(local,"tidenvo",version,"UI Test","仅供验收")
        with self.assertRaises(ValueError):
            business.sender(local,"tidenvo",version,"Other","旧页面写入")
        self.assertEqual(business.profile(local,"tidenvo")[0],version+1)

    def test_unknown_search_cannot_be_reissued(self):
        t=str(uuid4())
        with patch.dict(os.environ,TAVILY_API_KEY="offline",DEEPSEEK_API_KEY="offline"),patch(
                "search._tavily",side_effect=TimeoutError()) as api,patch("llm.call_structured") as model:
            for _ in range(2):
                tasks.submit(self.ws,t,"tidenvo","search",{},lambda update:discover_leads(
                    self.ws,"tidenvo",t,"德国","进口商",1,update),background=False)
        self.assertEqual((api.call_count,model.call_count),(1,0))
        self.assertEqual(next(r["state"] for r in tasks.history(self.ws,"tidenvo") if r["id"]==t),"paused")


def verify_edits(case,ws):
    rows=business.prospects(ws,"tidenvo")
    r=next(r for r in rows if r["name"].startswith("PoolSana"))
    pair=r["pair"]
    def view():
        return next(v for v in business.versions(ws,"tidenvo",pair) if v["id"]==35)
    m=view()
    subject,body=m["original"]["subject"],m["original"]["body"]
    def save(status,s,b):
        revisions=view()["human"]
        business.review(ws,"tidenvo",pair,35,s,b,status,revisions[-1]["id"] if revisions else 0)
    # Acceptance is repeatable on an existing private copy.
    if m["effective"]["subject"]!=subject or m["effective"]["body"]!=body:
        save("edited",subject,body)
    save("approved",subject,body)
    case.assertEqual(view()["review"],"approved")
    save("edited",subject+"?",body)
    case.assertEqual(view()["review"],"edited")
    save("rejected",subject+"?",body)
    case.assertEqual(view()["review"],"rejected")
    case.assertEqual(view()["original"]["subject"],subject)
    bad=next(r for r in rows if r["name"].startswith("Achterberg"))
    with case.assertRaises(ValueError):
        business.review(ws,"tidenvo",bad["pair"],37,"test","test","approved",0)
    recorded=r["channels"][0]
    with patch("contacts.find_channels",return_value={"requests":[],"pages":[],"errors":[],"channels":[recorded]}) as fetch:
        outcome=business.collect(ws,"tidenvo",pair)
        case.assertEqual((outcome["状态"],outcome["渠道数"]),("found",1))
        fetch.assert_called_once()
    def version():
        with ws.connect() as db:
            return business.entry_for(db,"tidenvo",pair)["state_version"]
    business.change_restrictions(ws,"tidenvo",pair,"验收禁联和退订",version(),block=True,unsubscribe=True)
    with patch("contacts.find_channels") as disabled, case.assertRaises(ValueError):
        business.collect(ws,"tidenvo",pair)
    disabled.assert_not_called()
    business.change_restrictions(ws,"tidenvo",pair,"独立测试副本验收",version(),block=False,unsubscribe=False)
    business.followup(ws,"tidenvo",pair,"in_progress","独立测试副本验收",version())
    with ws.connect() as db:
        case.assertEqual(db.execute("SELECT value FROM state_events WHERE field='followup' AND prospect_id=? ORDER BY id DESC",pair[:1]).fetchone()[0],"in_progress")
    before=digest_file(ws.db)
    path=business.workbook(ws,"tidenvo",[pair])
    case.assertEqual(before,digest_file(ws.db))
    wb=load_workbook(path,read_only=True)
    try:
        case.assertEqual(wb.sheetnames,["开发名单","邮件草稿","渠道与证据"])
        case.assertIn("PoolSana",wb.worksheets[0]["A2"].value)
        case.assertEqual(wb.worksheets[0].max_row,2)
        root=m["root"]
        with ws.connect() as db:
            initial=db.execute("SELECT subject,body FROM mail_quality_versions WHERE version_id=?",(root,)).fetchone()
        case.assertEqual((wb.worksheets[1]["L2"].value,wb.worksheets[1]["M2"].value),tuple(initial))
        case.assertEqual(wb.worksheets[1]["N2"].value,subject+"?")
        case.assertIsNone(wb.worksheets[1]["Q2"].value)
    finally:
        wb.close()
    return path
