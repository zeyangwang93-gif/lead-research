"""Reassess the audited German dealer batch from saved responses in a fresh backup."""
import argparse
from collections import defaultdict
from contextlib import closing
from html import escape
import hashlib
import json
from pathlib import Path
import sqlite3
import sys

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))

from campaigns import reassess_saved_pages
import candidate_priority
import contacts
import discover
import prospects
import screening
from export_outreach import export
from schemas import ResearchContext
from sources import SearchHit
from ui_services.email_search import METRIC_LABELS,batch_report
from ui_services.workspace import readonly

from candidate_priority import AUDITED_BATCH as BATCH, AUDITED_QUESTIONS as QUESTIONS

PROTECTED=("readiness","prospects","scenarios","state_events","mail_attempts","mail_revisions","mail_quality_versions",
           "mail_quality_events","channel_runs","channel_sources","email_evidence","lookup_attempts","outreach_batches",
           "outreach_criteria","outreach_candidates","outreach_calls","ui_tasks","mail_quality_calls","outreach_tasks","ui_added","ui_search_calls")


def fingerprints(db):
    result={}
    for table in PROTECTED:
        h=hashlib.sha256()
        for row in db.execute(f"SELECT * FROM {table} ORDER BY rowid"):
            h.update(json.dumps(list(row),ensure_ascii=False).encode())
            h.update(b"\n")
        result[table]=h.hexdigest()
    return result


def replay(db,batch=BATCH):
    original=json.loads(db.execute("SELECT result FROM outreach_batches WHERE id=?",(batch,)).fetchone()[0])
    ctx=ResearchContext.model_validate_json(db.execute("SELECT context FROM outreach_criteria WHERE batch=?",(batch,)).fetchone()[0])
    hits=defaultdict(list)
    screens={}
    pages={}
    http=[]
    for c in db.execute("SELECT * FROM outreach_calls WHERE batch=? ORDER BY id",(batch,)):
        saved=json.loads(c["response"])
        if c["service"]=="tavily":
            for rank,h in enumerate(saved["hits"],1):
                hits[discover.domain_of(h["url"])].append(SearchHit(**h,query=saved["query"],rank=rank,
                    observed_at=saved["observed_at"],target_market=ctx.target_markets[0]))
        elif c["service"]=="screen":
            screens[c["operation"].split("/")[0]]=saved["data"]["items"]
        elif c["service"]=="http":
            event=saved["event"]
            http.append(event)
            if saved.get("status")==200 and "text/html" in saved["headers"].get("content-type",""):
                pages[event["url"]]=saved["body"]
    tiers={}
    screen_reasons={}
    for domain,items in screens.items():
        group=hits[domain]
        row=dict(domain=domain,search_hits=group,title=group[0].title,snippet=group[0].snippet)
        inputs,_=screening.prepare([row],ctx)
        screening.interpret(ctx,[row],inputs,items)
        sources,spans=inputs[domain]
        obs=prospects.observation(ctx,domain,dict(outcome=row,hits=[h.model_dump() for h in group],
            sources=[s.model_dump() for s in sources],fragments=[f.model_dump() for f in spans]))
        tiers[domain]=obs["development"]["tier"]
        issues=[c["issue"] for c in row["assessment"]["claims"] if c.get("issue")]
        screen_reasons[domain]="；".join(dict.fromkeys([obs["development"]["reason"],*issues]))
    reassess_saved_pages(db,batch,pages)
    for domain,question in QUESTIONS.items():
        if tiers.get(domain) not in (None,"C"):
            raise ValueError("复核对象的原始分层与预期不同："+domain)
        best=max(hits[domain],key=lambda h:candidate_priority.signals(h,ctx)["score"])
        candidate_priority.record_review(db,batch,ctx,domain,best,screen_reasons.get(domain,"达到候选上限，未初筛"),question)
    after=batch_report(db,ctx.supplier_id,batch)
    queue=[dict(r) for r in db.execute("SELECT * FROM targeted_verification WHERE batch=? ORDER BY priority DESC,domain",(batch,))]
    if {q["domain"] for q in queue}!=set(QUESTIONS):
        raise ValueError("五家指定候选的复核证据未能完整保存")
    identities=[dict(r) for r in db.execute("""SELECT a.*,s.name,s.snippet FROM operator_attributes a JOIN operator_sources s
        USING(lead,entity,url,fingerprint) WHERE a.lead IN (SELECT lead FROM outreach_candidates WHERE batch=?)""",(batch,))]
    emails=[dict(r) for r in db.execute("""SELECT e.* FROM assessed_emails e JOIN lookup_attempts a
        ON json_extract(a.detail,'$.run_id')=e.run WHERE a.task=? ORDER BY e.run,e.final_url,e.source_type""",(batch,))]
    return dict(batch=batch,original_snapshot=original,after=after,operators=identities,emails=emails,verification_queue=queue,
                http_events=http,replayed_screen_count=len(screens),replayed_page_count=len(pages),screening_tiers=tiers)


def reconcile(source,output):
    from database_safety import validate_write
    copy=validate_write(output/"reconciled.sqlite3")
    output.mkdir(parents=True,exist_ok=False)
    with closing(readonly(source)) as src,closing(sqlite3.connect(copy,timeout=30)) as db:
        src.execute("BEGIN")
        before=fingerprints(src)
        src.backup(db)
        db.row_factory=sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        contacts.migrate(db)
        contacts.migrate(db)
        with db:
            result=replay(db)
        if fingerprints(db)!=before:
            raise ValueError("历史记录发生变化")
        result["protected_table_hashes"]=before
    current=result["after"]
    # Values shown in the audited UI, kept separately from the original serialized snapshot.
    original_ui={"checked_domains":15,"distinct_candidate_entities":15,"identified_entities":1,"related_entities":4,
                 "official_email_entities":0,"email_contactable_prospects":0,"form_only_entities":2,"no_email_found_entities":1,
                 "technical_failure_entities":2,"additional_candidates_examined":10,"target_remaining":5}
    result["comparison"]={k:dict(label=label,original_ui=original_ui.get(k),reconciled=current[k]) for k,label in METRIC_LABELS.items()}
    export(copy,output/"reconciled.xlsx",supplier="tidenvo",batch=BATCH,expected_entities=current["qualified_entity_ids"])
    (output/"reconciled_report.json").write_text(json.dumps(result,indent=2,ensure_ascii=False),"utf8")
    def table(headings,rows):
        return "<table><tr>"+"".join("<th>"+escape(h)+"</th>" for h in headings)+"</tr>"+"".join(
            "<tr>"+"".join("<td>"+escape(str(v))+"</td>" for v in row)+"</tr>" for row in rows)+"</table>"
    body=table(["指标","原页面","离线复核"],[(v["label"],"未单列" if v["original_ui"] is None else v["original_ui"],v["reconciled"]) for v in result["comparison"].values()])
    body+="<h2>官网原始证据</h2>"+table(["企业邮箱","网页","原始片段","用途"],[(e["email"],e["final_url"],e["raw_evidence_snippet"],e["email_purpose"]) for e in result["emails"]])
    body+="<h2>候选名册</h2>"+table(["域名","原分层","历史查找状态","复核达标"],[(c["domain"],c["tier"],c["lookup_state"],"是" if c["qualified"] else "否") for c in current["candidates"]])
    body+="<h2>待核线索</h2>"+table(["域名","需核实的问题"],[(q["domain"],q["question"]) for q in result["verification_queue"]])
    (output/"reconciled_report.html").write_text("<!DOCTYPE html><html lang='zh'><meta charset='utf-8'><title>德国经销商批次复核</title><style>body{font:16px system-ui;max-width:1100px;margin:auto}td,th{padding:6px;text-align:left;border-bottom:1px solid #ccc;overflow-wrap:anywhere}table{border-collapse:collapse;width:100%}</style><h1>德国专业经销商批次离线复核</h1><p>"+BATCH+" · 原始交付 0 家，隔离复核 "+str(current["qualified_count"])+" 家。历史结果和调用账本保留。</p>"+body+"</html>","utf8")
    return result


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source",type=Path,required=True)
    parser.add_argument("--output",type=Path,required=True)
    args=parser.parse_args()
    reconcile(args.source,args.output)
