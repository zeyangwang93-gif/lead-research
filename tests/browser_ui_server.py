"""Offline browser fixture. Run with a new child directory of results/ui_acceptance."""
import json
import os
import sys
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
os.environ.update(LEAD_UI_ACCEPTANCE="1", LEAD_RESEARCH_WEB_UI="1", TAVILY_API_KEY="offline", DEEPSEEK_API_KEY="offline")
from ui_services.runtime import configure
configure()
from ui_services import workspace, tasks
import httpx
import contacts
import llm
import profiles
import search
from streamlit.web import cli

def main():
    from database_safety import configured_root, install_offline_guard, isolated_root
    root=isolated_root(sys.argv[1])
    os.environ.setdefault("LEAD_UI_TEST_WORKSPACE",str(root))
    if configured_root()!=root:
        raise ValueError("验收工作区与启动参数不一致")
    install_offline_guard(root)
    if root.parent != workspace.ACCEPT or (root.exists() and not (root/"browser-fixture").is_file()):
        raise ValueError("Use a dedicated browser acceptance workspace")
    snapshot = workspace.Workspace(root).initialize(workspace.Workspace())
    with snapshot.connect(True) as db:
        if not profiles.read_mail_profile(db,"empty-ui")[0]:
            profiles.save_mail_profile(db,profiles.MailProfile(supplier_id="empty-ui",test_profile=True),0)
    # Historical mail versions remain intact. Give the isolated scenario fresh, first-party evidence.
    from unittest.mock import patch
    from ui_services import business
    pair=next(r["pair"] for r in business.prospects(snapshot,"tidenvo") if r["name"].startswith("Primepool"))
    def legal_notice(req):
        if req.url.path=="/robots.txt":
            return httpx.Response(404)
        domain=req.url.host.removeprefix("www.")
        return httpx.Response(200,headers={"content-type":"text/html"},text=f"<footer><p>Primepool GmbH</p><p>VAT ID: DE111111123</p><p>sales@{domain}</p></footer>")
    with snapshot.connect(True) as db,patch("research_fetch.httpx.Client",return_value=httpx.Client(transport=httpx.MockTransport(legal_notice))):
        contacts.collect_for_scenario(db,*pair,pages=4,requests=10)
    root.joinpath("browser-fixture").touch()
    def call(stage):
        with (root/"transports.log").open("a",encoding="utf8") as log:
            log.write(stage+"\n")
        time.sleep(.7)
    def tavily(query, count, *, on_response, **options):
        call("tavily "+query)
        if "Importeur" in query and "Großhandel" in query:
            companies=(["firm2","firm3","firm4","firm5"] if options.get("exclude_domains") else
                       ["form","tel","none","firm1","alias","broken"])
            on_response(200)
            return [dict(url=f"https://ui-{v}.example/catalog",title="CF400CL Poolroboter im Onlineshop für kabellose Reinigung mit wall and waterline, optional app, ultrasonic detection",snippet="Poolroboter Shop Großhandel") for v in companies]
        if "Importeur" in query:
            raise TimeoutError("offline timeout")
        on_response(200)
        return [{"url":"https://browser-pool.example/catalog","title":"Poolroboter","snippet":"Offline UI fixture"}]
    def model(system,user,name,*args,**kwargs):
        call(name)
        if name=="submit_prescreen":
            items=json.loads(user.splitlines()[-1])
            result={"items":[dict(domain=r["domain"],claims=[dict(fragment_id=r["fragments"][0]["id"],subject={"kind":"site_operator"},
                    predicate="lists_product",object="Poolroboter")] if r["domain"].startswith("ui-") else []) for r in items]}
        elif name=="submit_initial":
            with snapshot.connect() as db:
                result=json.loads(db.execute("SELECT response FROM mail_quality_calls WHERE attempt_id=31").fetchone()[0])
            wire=json.loads(user)["brief"]
            if any("ui-" in e["url"] for e in wire["customer"].values()):
                result["customer_evidence_ids"]=[e["evidence_id"] for e in wire["customer"].values()]
                result["customer_paragraph"]="Sie führen den CF400CL als kabellosen Poolroboter in Ihrem Onlineshop. Für dieses Segment interessiert uns, wie Sie Ihr Sortiment ergänzen."
        elif name=="submit_qa":
            if (root/"simulate-qa-timeout").exists():
                raise TimeoutError("offline QA timeout")
            result={"passed":True,"findings":[]}
        else:
            raise AssertionError("Unexpected model request: "+name)
        return llm.LLMResult(result,100,20,"offline")
    def website(req):
        host=req.url.host
        if req.url.path=="/robots.txt":
            return httpx.Response(404)
        slug=host.split(".")[0].removeprefix("ui-")
        if slug=="broken":
            raise httpx.ReadTimeout("UI fixture timeout")
        uid=int(slug[-1]) if slug.startswith("firm") else {"form":11,"tel":12,"none":13,"alias":1}.get(slug,20)
        legal=f"<footer><p>UI Test {uid} GmbH</p><p>USt-ID: DE{uid:09}</p></footer>"
        channel={"form":'<h1>Kontakt</h1><form><textarea name="message"></textarea></form>',
                 "tel":'<a href="tel:+491234">Telefon</a>',"none":""}.get(slug,f'<a href="mailto:sales@{host}">Vertrieb</a>')
        return httpx.Response(200,headers={"content-type":"text/html"},text=legal+channel)
    import research_fetch
    factory=httpx.Client
    research_fetch.httpx.Client=lambda **kw:factory(transport=httpx.MockTransport(website),**kw)
    search._tavily=tavily
    llm.call_structured=model
    original=tasks.safe_error
    def diagnostic(exc):
        with (root/"tracebacks.log").open("a",encoding="utf8") as out:
            traceback.print_exception(exc,file=out)
        return original(exc)
    tasks.safe_error=diagnostic
    sys.argv=["streamlit","run",str(ROOT/"web_ui.py"),"--server.address","127.0.0.1",
              "--server.port","8517","--server.headless","true","--browser.gatherUsageStats","false"]
    cli.main()

if __name__=="__main__":
    main()
