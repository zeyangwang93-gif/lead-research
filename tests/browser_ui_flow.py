"""Opt-in Playwright UI acceptance against tests/browser_ui_server.py only."""
import argparse
import hashlib
import json
import re
import sys
import time
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from openpyxl import load_workbook
from playwright.sync_api import TimeoutError as BrowserTimeout, expect, sync_playwright
from ui_services import business
from ui_services.workspace import ACCEPT, Workspace


class Flow:
    def __init__(self,page,ws,output):
        self.p=page
        self.ws=ws
        self.output=output
        self.events=[]
        page.set_default_timeout(7000)
        page.on("pageerror",lambda exc:self.log("browser error: "+str(exc)))

    def log(self,message):
        print(message,flush=True)
        self.events.append(message)

    def navigate(self,page):
        if not self.p.get_by_role("heading",name=page,exact=True).is_visible():
            self.p.locator('[data-testid="stSidebar"]').get_by_text(page,exact=True).click()
        expect(self.p.get_by_role("heading",name=page,exact=True)).to_be_visible()
        self.settled()

    def settled(self):
        self.p.wait_for_timeout(180)
        expect(self.p.locator('[data-testid=stApp]')).to_have_attribute("data-test-script-state","notRunning")

    def select(self,label,match):
        field=self.p.get_by_role("combobox",name=label,exact=True)
        for attempt in range(3):
            exact=label=="客户搜索方向"
            if (field.input_value()==match if exact else match in field.input_value()):
                return
            field.click()
            try:
                option=self.p.get_by_role("option",name=match,exact=True) if exact else self.p.get_by_role("option").filter(has_text=match).first
                option.click(timeout=2000)
                break
            except BrowserTimeout:
                if attempt==2: raise
                field.press("Escape")
                self.settled()
        expect(field).to_have_value(re.compile(re.escape(match)))
        self.settled()

    def button(self,label):
        return self.p.get_by_role("button",name=label,exact=True)

    def tab(self,label):
        self.p.get_by_role("tab",name=label,exact=True).click()

    def launch(self,kind,label):
        fresh=self.button("创建新的"+kind+"任务")
        if fresh.is_visible():
            fresh.click()
        self.button(label).click(click_count=2,delay=20)

    def last_task(self,kind):
        with self.ws.connect() as db:
            return dict(db.execute("SELECT * FROM ui_tasks WHERE kind=? ORDER BY started DESC LIMIT 1",(kind,)).fetchone())

    def home_and_catalogue(self):
        rows=business.prospects(self.ws,"tidenvo")
        n=len({r["pair"][0] for r in rows})
        tile=self.p.locator('[data-testid=stMetric]').filter(has_text="潜客企业")
        expect(tile.locator('[data-testid=stMetricValue]')).to_have_text(str(n))
        self.select("当前供应商","tidenvo")
        self.navigate("供应商档案")
        _,profile=business.profile(self.ws,"tidenvo")
        for model in profile.catalogue.models.values():
            self.select("产品系列",model.series)
            self.select("产品型号",model.model)
            fact=next(iter(model.parameters.values()))
            row=self.p.get_by_role("row").filter(has_text=fact.fact_id)
            expect(row).to_contain_text(fact.value)
            expect(row.locator("td").nth(2)).to_have_text(", ".join(map(str,sorted({r.page for r in fact.evidence}))))
        self.tab("待核实")
        expect(self.p.get_by_role("tabpanel",name="待核实")).to_contain_text(profile.catalogue.unknowns[0])
        self.log("首页企业数、6 个系列及 14 个型号的目录值、页码、未知资料核对通过")

    def search(self,role):
        self.navigate("潜客搜索")
        self.select("目标国家","德国")
        self.select("客户搜索方向",role)
        count=self.p.get_by_role("spinbutton",name="目标邮件开发企业数")
        count.fill("3")
        count.press("Enter")
        self.launch("潜客搜索","开始寻找邮件开发客户")
        expect(self.p.get_by_text("最近任务 · 进行中",exact=True)).to_be_visible()
        token=self.last_task("search")["id"]
        for _ in range(100):
            rec=self.last_task("search")
            if rec["state"]!="running": break
            time.sleep(.12)
        wanted="unknown" if role=="进口商" else "needs_review"
        assert rec["id"]==token and rec["state"]==wanted,rec
        expect(self.p.get_by_text("最近任务 · "+("状态未知" if role=="进口商" else "需核对"),exact=True)).to_be_visible(timeout=6500)
        self.p.reload()
        self.navigate("潜客搜索")
        self.select("客户搜索方向",role)
        count=self.p.get_by_role("spinbutton",name="目标邮件开发企业数")
        count.fill("3")
        count.press("Enter")
        assert self.last_task("search")["id"]==token
        with self.ws.connect() as db:
            calls=db.execute("""SELECT response FROM outreach_calls WHERE service='tavily' AND batch IN
                 (SELECT batch FROM outreach_tasks WHERE task=?)""",(token,)).fetchall()
        assert len(calls)==(1 if role=="进口商" else 4)
        assert all(("Importeur" if role=="进口商" else "Großhandel") in json.loads(r[0])["query"] for r in calls)
        if role=="进口商":
            from outreach_store import reconcile_cost
            with self.ws.connect(True) as db:
                row=db.execute("SELECT id FROM outreach_calls WHERE batch=? AND state='unknown_cost'",(token,)).fetchone()
                reconcile_cost(db,row[0],actual_cost=0,tokens=0,reason="Offline fixture confirmed zero provider charge")
        self.log(role+"：双击、完成自动刷新、重连与账本计数通过")

    def batch(self):
        self.navigate("潜客搜索")
        self.select("目标国家","德国")
        self.select("客户搜索方向","进口商和批发商")
        count=self.p.get_by_role("spinbutton",name="目标邮件开发企业数")
        count.fill("5")
        count.press("Enter")
        with self.ws.connect() as db:
            previous=db.execute("SELECT count(*) FROM ui_tasks WHERE kind='search'").fetchone()[0]
        self.launch("潜客搜索","开始寻找邮件开发客户")
        expect(self.p.get_by_text("最近任务 · 进行中",exact=True)).to_be_visible()
        task=self.last_task("search")["id"]
        reconnect=self.p.context.browser.new_context()
        reconnect.route(re.compile(r"^https?://(?!127\.0\.0\.1:8517/)"),lambda route:route.abort())
        try:
            fresh=reconnect.new_page()
            fresh.goto(self.p.url)
            expect(fresh.get_by_role("heading",name="潜客搜索",exact=True)).to_be_visible()
            expect(fresh.get_by_text(re.compile("最近任务 · (进行中|已完成)"))).to_be_visible()
        finally:
            reconnect.close()
        self.navigate("工作台")
        self.p.reload()
        self.navigate("潜客搜索")
        expect(self.p.get_by_text("邮件开发客户目标已完成",exact=True)).to_be_visible(timeout=90000)
        self.p.reload()
        self.navigate("潜客搜索")
        expect(self.p.get_by_text("邮件开发客户目标已完成",exact=True)).to_be_visible()
        self.p.locator("summary").filter(has_text="技术诊断").click()
        expect(self.p.locator("main")).to_contain_text("ui-broken.example")
        expect(self.p.locator("main")).to_contain_text("只有联系表单")
        expect(self.p.locator("main")).to_contain_text("已查页面无公开业务邮箱")
        r=json.loads(self.last_task("search")["result"])
        assert r["qualified_count"]==5 and r["remaining"]==0 and r["technical_failure_count"]==1,r
        from ui_services import tasks
        def unexpected(update):
            raise AssertionError("duplicate execution")
        with self.ws.connect() as db:
            assert db.execute("SELECT count(*) FROM ui_tasks WHERE kind='search'").fetchone()[0]==previous+1
            assert db.execute("SELECT count(*) FROM outreach_tasks WHERE task=?",(task,)).fetchone()[0]==1
            calls=db.execute("SELECT count(*) FROM outreach_calls WHERE batch=?",(r["batch_id"],)).fetchone()[0]
        tasks.submit(self.ws,task,"tidenvo","search",json.loads(self.last_task("search")["params"]),unexpected,background=False)
        with self.ws.connect() as db:
            assert db.execute("SELECT count(*) FROM outreach_calls WHERE batch=?",(r["batch_id"],)).fetchone()[0]==calls
        self.p.locator("summary").filter(has_text="sales@ui-firm1.example").first.click()
        self.button("查看企业详情").first.click()
        expect(self.p.get_by_role("heading",name="潜客管理",exact=True)).to_be_visible()
        expect(self.p.locator("main")).to_contain_text("mailto:sales@ui-firm1.example")
        self.button("进入该企业的邮件审核").click()
        with self.ws.connect() as db:
            from contacts import scenario_row
            from mail_drafts import brief_for
            lead=r["deliveries"][0]
            brief=brief_for(scenario_row(db,lead["prospect_id"],lead["scenario_id"]),"de",db)
        assert brief["catalogue"].get("model")=="TD-PC302",brief["catalogue"].get("model")
        if brief["catalogue"].get("model"):
            self.launch("生成邮件","生成新的邮件草稿")
            expect(self.p.get_by_text("最近任务 · 已完成",exact=True)).to_be_visible(timeout=20000)
            expect(self.p.locator("main")).to_contain_text("sales@ui-firm1.example")
            expect(self.p.get_by_role("textbox",name="邮件主题")).to_have_value(re.compile("Poolroboter"))
            self.tab("供应商产品依据")
            expect(self.p.get_by_role("tabpanel",name="供应商产品依据")).to_contain_text("tidenvo/TD-PC302")
            self.tab("邮件正文")
            subject=self.p.get_by_role("textbox",name="邮件主题")
            subject.fill("Poolroboter für Ihr Sortiment")
            self.button("保存修改").click()
            expect(self.p.get_by_role("combobox",name="邮件版本")).to_have_value(re.compile("已修改"))
            self.button("批准此版本").click()
            expect(self.p.get_by_role("combobox",name="邮件版本")).to_have_value(re.compile("已批准"))
        else:
            expect(self.p.get_by_text(re.compile("准备邮件需要可追溯"))).to_be_visible()
        self.navigate("Excel 导出")
        self.button("生成批次 Excel").click()
        with self.p.expect_download() as download:
            self.button("下载批次名单.xlsx").click()
        target=self.output/"batch.xlsx"
        download.value.save_as(target)
        wb=load_workbook(target,read_only=True)
        try:
            assert {row[17] for row in list(wb["邮件开发客户"].values)[1:]}==set(r["qualified_entity_ids"])
            if brief["catalogue"].get("model"):
                approved=list(wb["邮件草稿"].values)[1:]
                assert len(approved)==1 and approved[0][15]=="Poolroboter für Ihr Sortiment" and approved[0][16]
            assert wb["其他相关候选"].max_row==4
            assert any("mailto:" in str(row[8]) for row in list(wb["渠道与证据"].values)[1:])
        finally:
            wb.close()
        self.log(f"独立主体 5；其他候选 3；双击/刷新重连/同 ID 重提后账本 {calls} 条；浏览器下载批次与 UI 主体集合一致")

    def leads(self):
        self.navigate("潜客管理")
        self.select("企业国家","德国")
        self.select("潜客分层","B")
        box=self.p.get_by_role("textbox",name="企业名称或域名")
        box.fill("no-such-business")
        box.press("Enter")
        expect(self.p.get_by_text("当前条件下没有潜客。")).to_be_visible()
        box.fill("Primepool")
        box.press("Enter")
        expect(self.p.get_by_role("combobox",name="企业详情")).to_have_value(re.compile("Primepool"))
        expect(self.p.locator("main")).to_contain_text("TD-PC302")
        expect(self.p.locator("main")).to_contain_text("证据 ID")
        self.button("进入该企业的邮件审核").click()
        expect(self.p.get_by_role("combobox",name="选择企业")).to_have_value(re.compile("Primepool"))
        self.log("名称/国家/等级筛选、空结果、证据、产品匹配与跳转通过")

    def draft(self):
        self.navigate("邮件审核")
        self.select("选择企业","Primepool")
        self.select("邮件版本","#31")
        self.tab("邮件正文")
        sub=self.p.get_by_role("textbox",name="邮件主题")
        body=self.p.get_by_role("textbox",name="邮件正文",exact=True)
        with self.ws.connect() as db:
            start=json.loads(db.execute("SELECT generated FROM mail_attempts WHERE id=31").fetchone()[0])["body"]
        assert len(start)>150
        self.tab("客户事实")
        expect(self.p.get_by_role("tabpanel",name="客户事实").locator("a").first).to_be_visible()
        self.tab("供应商产品依据")
        expect(self.p.get_by_role("tabpanel",name="供应商产品依据")).to_contain_text("tidenvo/TD-PC302")
        self.tab("版本记录")
        expect(self.p.get_by_role("tabpanel",name="版本记录")).to_contain_text("#31")
        self.tab("邮件正文")
        subject="Poolroboter für Ihr Sortiment"
        text=start.replace("Guten Tag,","Guten Tag zusammen,")
        assert text!=start
        sub.fill(subject)
        body.fill(text)
        body.press("Tab")
        self.navigate("工作台")
        self.navigate("邮件审核")
        self.select("选择企业","Primepool")
        self.select("邮件版本","#31")
        expect(sub).to_have_value(subject)
        expect(body).to_have_value(text)
        self.button("保存修改").click()
        self.wait_review("edited")
        self.button("批准此版本").click()
        self.wait_review("approved")
        self.export(subject,text,True)
        self.navigate("邮件审核")
        self.select("选择企业","Primepool")
        self.select("邮件版本","#31")
        sub.fill(subject+"?")
        self.button("保存修改").click()
        self.wait_review("edited")
        self.button("拒绝此版本").click()
        self.wait_review("rejected")
        self.export(subject+"?",text,False)
        self.log("人工改主题/正文、未保存输入跨页、批准、批准失效、拒绝、版本记录通过")

    def wait_review(self,status):
        for _ in range(50):
            with self.ws.connect() as db:
                row=db.execute("SELECT review FROM mail_attempts WHERE id=31").fetchone()
            if row[0]==status: break
            time.sleep(.1)
        assert row[0]==status,(status,row[0],self.p.locator("main").inner_text()[:700])
        expect(self.p.get_by_role("combobox",name="邮件版本")).to_have_value(re.compile(
            {"approved":"已批准","edited":"已修改","rejected":"已拒绝"}[status]))

    def export(self,subject,text,approved):
        self.navigate("Excel 导出")
        scope=self.p.get_by_role("combobox",name="导出范围",exact=True)
        if scope.is_visible():
            self.select("导出范围","手选企业场景")
        self.select("企业国家","德国")
        widget=self.p.locator('[data-testid="stMultiSelect"]')
        widget.locator('[aria-label="Clear all"]').click()
        widget.get_by_role("combobox").click()
        self.p.get_by_role("option").filter(has_text="Primepool").click()
        self.p.keyboard.press("Escape")
        if not approved:
            expect(self.button("下载开发名单.xlsx")).to_have_count(0)
        before=hashlib.sha256(self.ws.db.read_bytes()).digest()
        self.button("生成 Excel 名单").click()
        with self.p.expect_download() as download:
            self.button("下载开发名单.xlsx").click()
        path=self.output/("approved.xlsx" if approved else "rejected.xlsx")
        download.value.save_as(path)
        wb=load_workbook(path)
        try:
            assert wb.sheetnames==["开发名单","邮件草稿","渠道与证据"]
            sheet=wb.worksheets[1]
            r=list(list(sheet.values)[1])
            assert sheet.max_row==2 and "Primepool" in r[0]
            with self.ws.connect() as db:
                root=db.execute("SELECT subject,body FROM mail_quality_versions WHERE version_id=(SELECT draft_id FROM mail_quality_versions WHERE version_id=31)").fetchone()
            assert (r[11],r[12])==tuple(root)
            assert (r[13],r[14])==(subject,text) and r[12]!=text
            assert (r[15],r[16])==((subject,text) if approved else (None,None))
            assert any(c.hyperlink and c.hyperlink.target.startswith("https://") for c in wb.worksheets[2]["E"])
        finally:
            wb.close()
        assert hashlib.sha256(self.ws.db.read_bytes()).digest()==before
        self.log("浏览器下载 "+path.name+"；中文三表、德语正文、来源链接、原稿/人工/批准列和 DB 哈希通过")

    def mail_guard(self):
        self.navigate("邮件审核")
        self.select("选择企业","PoolSana")
        sub=self.p.get_by_role("textbox",name="邮件主题")
        sub.fill("Noch nicht gespeicherter Betreff")
        self.button("批准此版本").click()
        expect(self.p.get_by_text(re.compile("请先保存改稿"))).to_be_visible()
        expect(self.p.get_by_role("tab",name="版本记录")).to_be_visible()
        expect(sub).to_have_value("Noch nicht gespeicherter Betreff")
        self.tab("版本记录")
        expect(self.p.get_by_role("tabpanel",name="版本记录")).to_contain_text("#35")
        self.log("未保存的修改阻止批准，仍可查看历史并继续编辑")

    def mail_task(self):
        self.navigate("邮件审核")
        self.select("选择企业","Primepool")
        for unknown in (False,True):
            if unknown:
                (self.ws.root/"simulate-qa-timeout").touch()
            try:
                self.launch("生成邮件","生成新的邮件草稿")
                self.navigate("工作台")
                self.p.reload()
                self.navigate("邮件审核")
                self.select("选择企业","Primepool")
                state="状态未知" if unknown else "已完成"
                expect(self.p.get_by_text("最近任务 · "+state,exact=True)).to_be_visible(timeout=15000)
                task=self.last_task("mail")
                with self.ws.connect() as db:
                    stages=[r[0] for r in db.execute("SELECT c.stage FROM mail_attempts a JOIN mail_quality_calls c ON a.id=c.attempt_id WHERE a.batch=? ORDER BY a.id",(task["id"],))]
                assert stages==["initial","qa"],stages
                version=json.loads(task["result"])["邮件版本"]
                self.select("邮件版本","#"+str(version))
                quality=self.p.get_by_role("table").filter(has_text="独立语义 QA").first
                expect(quality.locator("tbody td").nth(1)).to_have_text("状态未知" if unknown else "通过")
                if unknown: assert not self.button("批准此版本").is_visible() or self.button("批准此版本").is_disabled()
            finally:
                (self.ws.root/"simulate-qa-timeout").unlink(missing_ok=True)
        self.log("生成按钮双击、切页、浏览器重连、独立 QA 成功/unknown 与版本绑定通过")

    def restrictions(self):
        self.navigate("潜客管理")
        self.select("企业详情","PoolSana")
        self.launch("查找公开渠道","查找官网公开渠道")
        expect(self.p.get_by_text("最近任务 · 已完成",exact=True)).to_be_visible(timeout=12000)
        self.p.locator("summary").filter(has_text="跟进与联系限制").click()
        self.select("跟进状态","跟进中")
        self.p.get_by_role("textbox",name="变更原因").fill("浏览器验收副本")
        self.button("保存跟进记录").click()
        expect(self.p.get_by_text("已保存跟进记录",exact=True)).to_be_visible()
        for label in ("禁止联系","已退订"):
            self.p.get_by_text(label,exact=True).click()
        self.p.get_by_role("textbox",name="变更原因").fill("浏览器验收副本")
        self.button("确认更改联系限制").click()
        expect(self.p.get_by_text("已保存联系限制",exact=True)).to_be_visible()
        self.p.reload()
        self.navigate("潜客管理")
        self.select("企业详情","PoolSana")
        expect(self.button("查找官网公开渠道")).to_have_count(0)
        self.p.locator("summary").filter(has_text="跟进与联系限制").click()
        for label in ("禁止联系","已退订"):
            expect(self.p.get_by_role("checkbox",name=label)).to_be_checked()
        self.button("进入该企业的邮件审核").click()
        expect(self.button("批准此版本")).to_be_disabled()
        expect(self.button("生成新的邮件草稿")).to_have_count(0)
        self.log("主动查渠道、跟进持久化、禁联与退订阻止生成和批准通过")

    def unknown_lock(self):
        self.navigate("潜客搜索")
        before=(self.ws.root/"transports.log").read_bytes()
        expect(self.p.get_by_text("有请求费用待对账，暂时无法开始新搜索。")).to_be_visible()
        count=self.p.get_by_role("spinbutton",name="目标邮件开发企业数")
        count.fill("7")
        count.press("Enter")
        expect(self.button("开始寻找邮件开发客户")).to_be_disabled()
        self.p.reload()
        expect(self.p.get_by_role("heading",name="潜客搜索",exact=True)).to_be_visible()
        expect(self.p.get_by_text("有请求费用待对账，暂时无法开始新搜索。")).to_be_visible()
        assert before==(self.ws.root/"transports.log").read_bytes()
        self.navigate("Excel 导出")
        self.button("生成批次 Excel").click()
        with self.p.expect_download() as response:
            self.button("下载批次名单.xlsx").click()
        output=self.output/"final-batch.xlsx"
        response.value.save_as(output)
        workbook=load_workbook(output,read_only=True)
        try:
            assert workbook["邮件开发客户"].max_row==6 and workbook["其他相关候选"].max_row==4
            assert list(workbook["邮件草稿"].values)[1][15]=="Poolroboter für Ihr Sortiment"
        finally:
            workbook.close()
        assert before==(self.ws.root/"transports.log").read_bytes()
        self.log("费用待对账时更换目标和重连均拦截，批次 Excel 仍可只读导出")

    def empty(self):
        self.select("当前供应商","empty-ui")
        self.navigate("工作台")
        expect(self.p.locator('[data-testid=stMetric]').filter(has_text="潜客企业").locator('[data-testid=stMetricValue]')).to_have_text("0")
        self.navigate("邮件审核")
        expect(self.p.get_by_text("当前条件下没有潜客。")).to_be_visible()
        self.navigate("Excel 导出")
        expect(self.button("生成 Excel 名单")).to_be_disabled()
        expect(self.p.get_by_role("combobox",name="当前供应商")).to_have_value("empty-ui")
        self.navigate("供应商档案")
        self.tab("基本资料")
        self.p.get_by_role("textbox",name="发件人姓名").fill("验收发件人")
        self.p.get_by_role("textbox",name="确认依据").fill("隔离测试")
        self.button("保存发件人资料").click()
        expect(self.p.get_by_text(re.compile("档案 v2"))).to_be_visible()
        self.select("当前供应商","tidenvo")
        self.log("空供应商、跨页保持供应商、空导出、发件资料保存通过")


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("workspace")
    parser.add_argument("output",type=Path)
    parser.add_argument("steps",nargs="+")
    opts=parser.parse_args()
    from database_safety import install_offline_guard, isolated_root
    root=isolated_root(ACCEPT/opts.workspace)
    install_offline_guard(root)
    ws=Workspace(root)
    assert (ws.root/"browser-fixture").is_file()
    with sync_playwright() as pw:
        port_file=ws.root/"chromium/DevToolsActivePort"
        port=port_file.read_text().splitlines()[0] if port_file.exists() else "9335"
        browser=pw.chromium.connect_over_cdp("http://127.0.0.1:"+port)
        assert any(p.url.startswith("http://127.0.0.1:8517") for ctx in browser.contexts for p in ctx.pages), "Launcher did not open the acceptance URL"
        ctx=browser.new_context(viewport={"width":1600,"height":1000},accept_downloads=True)
        ctx.route(re.compile(r"^https?://(?!127\.0\.0\.1:8517/)"),lambda route:route.abort())
        page=ctx.new_page()
        run=Flow(page,ws,opts.output)
        try:
            page.goto("http://127.0.0.1:8517")
            expect(page.get_by_text("本机单用户　·　验收副本")).to_be_visible()
            for step in opts.steps:
                run.log("开始 "+step)
                if step in ("进口商","批发商"): run.search(step)
                else: getattr(run,step)()
        except Exception:
            page.screenshot(path=opts.output/"last-failure.png")
            (opts.output/"last-dom.txt").write_text(page.locator("body").inner_text(),"utf8")
            raise
        finally:
            ctx.close()

if __name__=="__main__":
    main()
