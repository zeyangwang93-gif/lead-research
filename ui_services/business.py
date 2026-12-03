from datetime import datetime
from types import SimpleNamespace
from uuid import uuid4
import json
from .runtime import missing_keys

import contacts
from outreach_store import BudgetStop
import mail_drafts
import mail_quality
import mail_sections
import profiles
from export_outreach import export, FOLLOWUP
from sources import utc_now


def suppliers(ws):
    with ws.connect() as db:
        return [r[0] for r in db.execute("SELECT supplier_id FROM supplier_mail_profiles ORDER BY supplier_id")]


def profile(ws,supplier):
    with ws.connect() as db:
        return profiles.read_mail_profile(db,supplier)


def sender(ws,supplier,version,name,basis):
    with ws.connect(True) as db:
        db.execute("BEGIN IMMEDIATE")
        _,old=profiles.read_mail_profile(db,supplier)
        fact=profiles.MailFact(field="sender",value=name,status="confirmed",basis=basis)
        kept=[f for f in old.facts if f.field!="sender" or f.product_id is not None]
        return profiles.save_mail_profile(db,old.model_copy(update={"facts":[*kept,fact]}),version)


def entry_for(db,supplier,pair):
    e=contacts.scenario_row(db,*pair)
    if e["supplier"]!=supplier:
        raise ValueError("潜客不属于当前供应商")
    return e


def mail_view(db,id):
    row=dict(db.execute("SELECT * FROM mail_attempts WHERE id=?",(id,)).fetchone())
    hist=mail_drafts.quality_history(db,id)
    v=next((x for x in hist if x["version_id"]==id),None)
    generated=json.loads(row["generated"]) if row["generated"] else {}
    human=[dict(r) for r in db.execute("SELECT * FROM mail_revisions WHERE draft_id=? ORDER BY id",(id,))]
    original=v or generated
    source=v["brief_snapshot"] if v else {}
    sem=v["semantic_qa"] if v else "not_run"
    if v and any(r["stage"] in ("qa","qa_retry","final_qa","version_qa") and r["state"] in ("unknown","reserved")
                 for r in v["requests"]):
        sem="unknown"
    hard=v["latest_fact_check_result"]["passed"] if v else None
    editorial=None
    issues=list(v["editorial_issues"]) if v else []
    if source.get("generation_brief") and len(original["body"].split("\n\n"))==5:
        _,cust,prod,q,_=original["body"].split("\n\n")
        findings=mail_sections.editorial_findings(source["generation_brief"],SimpleNamespace(customer_paragraph=cust,
                                                                             supplier_paragraph=prod,closing_question=q))
        editorial=not (issues or findings)
    editorial_ok=editorial is True if source.get("generation_brief") else not issues
    eligible=hard is True and sem=="pending_review" and editorial_ok and v["status"]!="revision_no_progress"
    passed=eligible and editorial is True
    effective=human[-1] if human else original
    changed=any(original.get(k)!=effective.get(k) for k in ("subject","body"))
    return dict(id=id,ordinal=v["ordinal"] if v else 1,root=v["draft_id"] if v else id,original=original,
                human=human,effective=effective,review=row["review"],state=row["state"],created=row["created"],model=row["model"],
                recipient=json.loads(row["brief"]).get("recipient_email"),recipient_purpose=json.loads(row["brief"]).get("recipient_purpose"),language=json.loads(row["brief"])["language"],hard=hard,semantic=sem,editorial=editorial,
                passed=passed,can_approve=eligible,changed=changed,issues=(v["qa_issues"]+issues+v["latest_fact_check_result"]["issues"]) if v else [],
                sources=mail_quality.located_sources(source,mail_quality.Email.model_validate(generated))
                    if v and generated.get("claims") else [],snapshot=source)


def versions(ws,supplier,pair):
    with ws.connect() as db:
        entry_for(db,supplier,pair)
        ids=db.execute("""SELECT a.id FROM mail_attempts a WHERE prospect_id=? AND scenario_id=?
            AND (generated IS NOT NULL OR EXISTS (SELECT 1 FROM mail_quality_versions v WHERE v.version_id=a.id))
            ORDER BY a.id DESC""",pair)
        return [mail_view(db,r[0]) for r in ids]


def prospects(ws,supplier,*,include_technical=False):
    with ws.connect() as db:
        _,p=profiles.read_mail_profile(db,supplier)
        rows=[]
        for pair in db.execute("SELECT prospect_id,id FROM scenarios WHERE prospect_id IN (SELECT id FROM prospects WHERE supplier=?)",(supplier,)):
            e=entry_for(db,supplier,pair)
            obs=e["observations"]
            facts=[f for o in obs for f in o["evidence"] if not any(f["claim_id"] in x.get("revoked_claim_ids",[]) for x in obs)]
            products=[f["object"] for f in facts if f["predicate"] in ("lists_product","offers_product","manufactures")]
            clues=[c for o in obs for c in o.get("search_clues",[])]
            brief=mail_drafts.brief_for(e,"de",db)
            matched=brief.get("catalogue",{}).get("model")
            match=p.catalogue.models.get(matched.lower()) if matched and p.catalogue else None
            passages=[c["quote"] for c in brief["evidence"].values()]
            terms=[term for term in match.keywords if any(term.casefold() in q.casefold() for q in passages)] if match else []
            match_reason=("；".join(terms) or "该产品型号已关联到此潜客场景") if match else "现有客户证据尚不能确定唯一匹配型号"
            if match and match.brand_review:
                match_reason=match.brand_review
                match=None
            channels=contacts.scenario_channels(db,*pair)
            current=mail_drafts.current_draft(db,*pair)
            latest=db.execute("""SELECT a.id FROM mail_attempts a WHERE prospect_id=? AND scenario_id=? AND
                              (generated IS NOT NULL OR EXISTS(SELECT 1 FROM mail_quality_versions v WHERE v.version_id=a.id))
                              ORDER BY a.id DESC LIMIT 1""",pair).fetchone()
            # Prefer the human-selected effective draft, otherwise expose the newest attempt (including blocked versions).
            selected=current["id"] if current and current["version_source"]=="human" else latest[0] if latest else None
            mail=mail_view(db,selected) if selected else None
            journal=db.execute("SELECT value FROM state_events WHERE prospect_id=? AND scenario_id=? AND field='followup' ORDER BY id DESC LIMIT 1",pair).fetchone()
            added=db.execute("SELECT created FROM ui_added WHERE prospect_id=?",(e["id"],)).fetchone()
            seen=min((f["observed_at"] for f in facts if f.get("observed_at")),default="")
            last=db.execute("SELECT status FROM channel_runs WHERE prospect_id=? AND scenario_id=? ORDER BY id DESC LIMIT 1",pair).fetchone()
            if not include_technical and (e["preparation"]=="technical_failure" or e.get("lookup_state")=="technical_failure"):
                continue
            can_prepare=(e["email_contactable_prospect"] and any(v["kind"]=="source_statement" for v in brief["evidence"].values())
                         and any(v["field"] in ("product","series","specification","advantage") for v in brief["capabilities"].values()))
            rows.append(dict(pair=tuple(pair),entry=e,can_prepare=can_prepare,name=e.get("entity_name") or next((o["company_name"] for o in obs if o.get("company_name")),e["domain"]),
                country=next((o["country"] for o in obs if o.get("country")),"待核实"),markets=e["scope"]["target_markets"],
                role="、".join(dict.fromkeys(f["object"] for f in facts if f["predicate"]=="operates_as")) or "待核实",
                products=products or [c["product_excerpt"] for c in clues],tier=e["tier"],match=match.model if match else "待核实",
                match_reason=match_reason,why="；".join(dict.fromkeys(o.get("match_reason") or o["reason"] for o in obs)),
                gaps=list(dict.fromkeys(g for o in obs for g in o.get("review_questions",[]))),facts=facts,clues=clues,
                channels=channels,channel="已发现" if channels else "查找未完成" if last and last[0]=="incomplete" else "未发现" if last else "尚未查找",
                mail=mail,review=mail["review"] if mail else "none",followup=journal[0] if journal else "not_started",
                added=added[0] if added else None,first_evidence=seen))
        return sorted(rows,key=lambda r:r["name"].casefold())


def email_evidence(ws,supplier,pair):
    with ws.connect() as db:
        entry_for(db,supplier,pair)
        return [dict(r) for r in db.execute("""SELECT e.* FROM assessed_emails e JOIN channel_runs c ON e.run=c.id
                WHERE e.prospect_id=? AND c.scenario_id=? ORDER BY e.observed_at DESC,e.email""",pair)]


def review(ws,supplier,pair,id,subject,body,status,revision):
    with ws.connect(True) as db:
        db.execute("BEGIN IMMEDIATE")
        entry_for(db,supplier,pair)
        owner=db.execute("SELECT prospect_id,scenario_id FROM mail_attempts WHERE id=?",(id,)).fetchone()
        if not owner or tuple(owner)!=tuple(pair):
            raise ValueError("版本不属于该潜客场景")
        m=mail_view(db,id)
        if status=="approved" and not m["can_approve"]:
            raise ValueError("此版本的事实检查、语义审核或编辑检查尚未满足批准条件")
        if status=="approved" and any(m["effective"][k]!=v for k,v in (("subject",subject),("body",body))):
            raise ValueError("请先保存改稿，再审阅并批准已保存的版本")
        mail_drafts.revise(db,id,subject,body,status,expected_revision=revision)


def followup(ws,supplier,pair,state,reason,expected_state_version):
    if expected_state_version is None or state not in FOLLOWUP or not reason.strip():
        raise ValueError("请选择有效的跟进状态并填写原因")
    with ws.connect(True) as db:
        db.execute("BEGIN IMMEDIATE")
        entry_for(db,supplier,pair)
        contacts.set_state(db,*pair,reason=reason,expected_state_version=expected_state_version)
        db.execute("INSERT INTO state_events VALUES(NULL,?,?,?,?,?,?)",(*pair,"followup",state,reason,utc_now()))


def change_restrictions(ws,supplier,pair,reason,expected_state_version,*,block=None,unsubscribe=None):
    if expected_state_version is None:
        raise ValueError("请确认当前版本")
    with ws.connect(True) as db:
        db.execute("BEGIN IMMEDIATE")
        entry_for(db,supplier,pair)
        contacts.set_state(db,*pair,reason=reason,expected_state_version=expected_state_version,
                           block=block,unsubscribe=unsubscribe)


def collect(ws,supplier,pair,task=None):
    with ws.connect(True) as db:
        entry_for(db,supplier,pair)
        report=contacts.collect_for_scenario(db,*pair,pages=4,requests=10,refresh=False,task=task)
        return {"渠道数":len(report["channels"]),"状态":report["status"],"实际请求":len(report["requests"]),
                "错误":report.get("errors",[]),"lookup_state":report.get("lookup_state"),"task_status":"unknown" if report.get("lookup_state")=="unknown" else
                    "completed" if report.get("lookup_state")=="completed" else "needs_review"}


def generate(ws,supplier,pair,task,language):
    if missing_keys("mail"):
        raise ValueError("缺少 Windows 环境变量：DEEPSEEK_API_KEY")
    with ws.connect(True) as db:
        entry_for(db,supplier,pair)
        try:
            version,status=mail_drafts.generate(db,*pair,task,language,True,call_limit=4)
        except BudgetStop as stop:
            if str(stop)!="unknown_cost":
                raise
            saved=db.execute("""SELECT v.version_id FROM mail_quality_versions v JOIN mail_attempts a ON a.id=v.version_id
                WHERE a.batch=? AND a.prospect_id=? AND a.scenario_id=? ORDER BY v.version_id DESC LIMIT 1""",(task,*pair)).fetchone()
            result={"状态":"请求费用待对账","task_status":"unknown"}
            if saved:
                result["邮件版本"]=saved[0]
            return result
        unknown=db.execute("SELECT 1 FROM mail_attempts WHERE batch=? AND state IN ('unknown','reserved')",(task,)).fetchone()
        return {"邮件版本":version,"状态":status,"task_status":"unknown" if unknown else "completed" if status=="draft" else "needs_review"}


def workbook(ws,supplier,pairs):
    if not pairs:
        raise ValueError("请选择至少一个潜客场景")
    with ws.connect() as db:
        for pair in pairs:
            entry_for(db,supplier,pair)
    path=ws.path("exports",uuid4().hex+".xlsx")
    export(ws.db,path,pairs,supplier)
    return path

def prior_searches(ws,supplier):
    from contextlib import closing
    from .workspace import SEARCH_LEDGER,readonly
    if supplier!="tidenvo":
        return []
    with closing(readonly(ws.path("archives",SEARCH_LEDGER))) as db:
        return [dict(r) for r in db.execute("SELECT created AS 时间,query AS 搜索词,status AS HTTP,error AS 错误 FROM searches ORDER BY id DESC LIMIT 8")]
