"""Export one isolated German review run. All text and QA events are read by version ID."""
import json
import sqlite3
from collections import Counter
from contextlib import closing
from html import escape
from pathlib import Path

from openpyxl import Workbook, load_workbook
from openpyxl.comments import Comment
from openpyxl.styles import PatternFill

from export_outreach import configure, put
from mail_drafts import quality_history
from mail_quality import Email, located_sources

TITLE="德国潜客开发邮件_外贸审阅"
RATINGS=["产品匹配是否合理","邮件德语是否自然","合作切入点是否有吸引力","是否愿意实际使用这封邮件","修改建议"]
LABELS={"pending_review":"独立语义 QA 通过","qa_failed":"独立语义 QA 未通过","not_run":"独立语义 QA 未执行",
        "needs_manual_review":"独立语义 QA 无有效结论","no_result":"独立语义 QA 无有效结论"}

def read_db(path):
    db=sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True)
    db.row_factory=sqlite3.Row
    return db

def summary(version):
    passed=version["latest_fact_check_result"]["passed"]
    return " · ".join(["Python 通过" if passed else "Python 拦截",LABELS[version["semantic_qa"]],
        *(["编辑质量检查未通过"] if version["editorial_issues"] else []),
        *(["修订无进展"] if version["status"]=="revision_no_progress" else [])])

def integrity(db,old_path):
    with closing(read_db(old_path)) as old:
        for (table,) in old.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"):
            query='SELECT * FROM "'+table+'"'
            original=Counter(tuple(r) for r in old.execute(query))
            current=Counter(tuple(r) for r in db.execute(query))
            assert not (original-current),table
            if not table.startswith("mail_") or table=="mail_revisions":
                assert original==current,table

def jsonfile(path,data):
    path.write_text(json.dumps(data,indent=2,ensure_ascii=False,allow_nan=False),"utf8")

def h(text):
    return escape(str(text),quote=True)

def letter(v):
    return '<h4 lang="de">'+h(v["subject"])+'</h4><div class="mail" lang="de">'+h(v["body"])+'</div>'

def issue_text(v):
    issues=v["latest_fact_check_result"]["issues"]+v["qa_issues"]+v["editorial_issues"]
    return [i.get("problem") or i["rule_id"]+" · "+i["text"] for i in issues]

def assemble(directory,previous,companies,batch):
    with closing(read_db(directory/"review.sqlite3")) as db:
        integrity(db,previous)
        histories={}
        for c in companies:
            items=[]
            for r in db.execute("""SELECT a.id,a.batch FROM mail_attempts a JOIN mail_quality_calls q ON a.id=q.attempt_id
                  WHERE a.prospect_id=? AND a.scenario_id=? AND q.stage='initial' ORDER BY a.id""",c["pair"]):
                for v in quality_history(db,r["id"]):
                    v["batch"]=r["batch"]
                    raw=db.execute("SELECT generated,review FROM mail_attempts WHERE id=?",(v["version_id"],)).fetchone()
                    v["human_status"]=raw["review"]
                    v["sources"]=located_sources(v["brief_snapshot"],Email.model_validate_json(raw["generated"])) if raw["generated"] else []
                    v["automatic_pass"]=v["latest_fact_check_result"]["passed"] and v["semantic_qa"]=="pending_review" and not v["editorial_issues"] and v["status"]!="revision_no_progress"
                    items.append(v)
            histories[c["name"]]=items
        calls=[dict(r) for r in db.execute("""SELECT a.id,a.prospect_id,a.scenario_id,a.created,c.draft_id,c.stage,a.model,a.reserved,
              a.input_tokens,a.output_tokens,c.estimated_usd,c.http_status,a.error,a.state FROM mail_attempts a
              JOIN mail_quality_calls c ON a.id=c.attempt_id WHERE a.batch=? ORDER BY a.id""",(batch,))]
        holds=[dict(r) for r in db.execute("SELECT * FROM mail_cohort_reservations WHERE batch=?",(batch,))]
    inp=sum(r["input_tokens"] or 0 for r in calls)
    out=sum(r["output_tokens"] or 0 for r in calls)
    unknown=sum(r["reserved"] for r in calls if r["estimated_usd"] is None)
    cost=round(sum(r["estimated_usd"] or 0 for r in calls),8)
    usage=dict(batch=batch,limits=dict(requests=16,per_company=4,tokens=40000,usd=0.10),tavily=0,website_http=0,
        emails_sent=0,requests=len(calls),known_input=inp,known_output=out,known_tokens=inp+out,known_estimated_usd=cost,
        unknown_requests=sum(r["estimated_usd"] is None for r in calls),unknown_reserved_tokens=unknown,
        accounted_tokens=inp+out+unknown,conservative_usd=round(cost+unknown*1.2/1e6,8),
        requests_by_stage=dict(Counter(r["stage"] for r in calls)),companies=holds,calls=calls)
    assert len(calls)<=16 and usage["accounted_tokens"]<=40000 and usage["conservative_usd"]<=.1
    assert max(Counter(r["prospect_id"] for r in calls).values(),default=0)<=4
    jsonfile(directory/"usage.json",usage)
    jsonfile(directory/"qa-audit.json",dict(batch=batch,usage=usage,historical_rows_verified=True,
        companies={k:[v for v in vs if v["batch"]==batch] for k,vs in histories.items()}))

    book=Workbook()
    review=book.active
    review.title="外贸评价"
    history=book.create_sheet("版本与审核")
    facts=book.create_sheet("证据定位")
    put(review,["企业","匹配型号","德语主题","完整德语正文",*RATINGS,"自动质量结果","人工审核","经营类型","合作切入点","待核实事项"])
    put(history,["企业","批次","稿次 / ID","主题","正文","本版本 QA","仅本版本的问题","输入 Token","输出 Token","估算 USD"])
    put(facts,["企业","版本 ID","主体","证据 ID","规范化表述或客户原文","原始证据","官网 URL","PDF 页","证据作用"])
    review["E1"].comment=Comment("浅蓝色为人工填写区，可填写文字评价。","lead-research")
    blocks=[]
    for c in companies:
        name=c["name"]
        current=[v for v in histories[name] if v["batch"]==batch]
        if not current:
            blocks.append('<section><h2>'+h(name)+'</h2><p>本批未取得完整稿。</p></section>')
            continue
        last=current[-1]
        put(review,[name,c["model"],last["subject"],last["body"],*[None]*5,summary(last),
                    last["human_status"],c["role"],c["why"],c["gap"]])
        details=[]
        for v in histories[name]:
            issues=issue_text(v)
            u=v["usage"]
            label='v'+str(v["ordinal"])+' / #'+str(v["version_id"])
            put(history,[name,v["batch"],label,v["subject"],v["body"],summary(v),"\n".join(issues),
                         u["input_tokens"],u["output_tokens"],u["estimated_usd"] if u["estimated_usd"] is not None else "用量不完整"])
            known=sum(r["estimated_usd"] or 0 for r in v["requests"])
            charge=f'本版已知估算费用 USD {known:.7f}'
            if u["estimated_usd"] is None:
                charge+="，另有请求尚未返回用量"
            replay_note=""
            if not v["fact_check_result"]["passed"] and v["latest_fact_check_result"]["passed"]:
                replay_note="<p>首次拦截源于完整事实 ID 与短键的映射。保留原始响应和拦截事件，以同一正文复检通过。</p>"
            details.append('<details data-version="'+str(v["version_id"])+'"><summary>'+h(v["batch"]+' · '+label+' · '+summary(v))+'</summary>'+
                letter(v)+'<p>'+h(charge)+'</p>'+replay_note+''.join('<p>'+h(i)+'</p>' for i in issues)+'</details>')
        evidence=[]
        for v in current:
            wire=v["brief_snapshot"]["generation_brief"]
            mapping={f["fact_id"]:f for f in wire["supplier"].values()}
            seen=set()
            for cited in v["sources"]:
                owner,key,f=cited["owner"],cited["key"],cited["source"]
                if (owner,key) in seen:
                    continue
                seen.add((owner,key))
                if owner=="customer":
                    put(facts,[name,v["version_id"],"客户",f["evidence_id"],wire["customer"][key]["de"],f["quote"],f["url"],"","客户经营事实"],links=(6,))
                    if v==last:
                        evidence.append('<li>'+h(f["quote"])+' · <a href="'+h(f["url"])+'">官网原文</a><br><code>'+h(f["evidence_id"])+'</code></li>')
                else:
                    term=mapping.get(key)
                    pages=term["pages"] if term else sorted({r["page"] for r in f["references"]})
                    for ref in f["references"]:
                        if ref["page"] in pages:
                            put(facts,[name,v["version_id"],"供应商",f["evidence_id"],term["de"] if term else f["value"],
                                       ref["original"],"",ref["page"],"型号证据" if term else "署名"])
                    if v==last:
                        evidence.append('<li>'+h(term["de"] if term else f["value"])+' · TIDENVO Pool Cleaning.pdf 第 '+
                            h("、".join(map(str,pages)))+' 页<br><code>'+h(f["evidence_id"])+'</code></li>')
        own=[r for r in calls if r["prospect_id"]==c["pair"][0]]
        money=sum(r["estimated_usd"] or 0 for r in own)
        usage_line=f'{len(own)} 次真实请求，已知 {sum((r["input_tokens"] or 0)+(r["output_tokens"] or 0) for r in own)} Token，已知估算费用 USD {money:.7f}'
        if any(r["estimated_usd"] is None for r in own):
            usage_line+="。另有请求状态未知，账本保留最坏情况额度。"
        blocks.append('<section><h2>'+h(name)+'</h2><p>'+h(c["city"]+' · '+c["role"]+' · '+c["model"])+'</p><p><a href="'+h(c["product_url"])+'">'+h(c["product"])+'</a></p><p>'+h(c["why"])+'</p><p>待核实　'+h(c["gap"])+'</p><strong>'+h(summary(last))+' · 待人工审核</strong>'+letter(last)+'<p>'+h(usage_line)+'</p><h3>正文证据</h3><ul>'+''.join(evidence)+'</ul><h3>逐版对照</h3>'+''.join(details)+'</section>')
    configure(review,[25,14,36,84,18,18,19,20,30,35,18,30,50,48],232)
    configure(history,[24,22,13,38,83,34,55,14,14,18],230)
    configure(facts,[24,12,12,54,46,65,52,12,15],58)
    for cells in review.iter_rows(min_row=2,min_col=5,max_col=9):
        for cell in cells:
            cell.value=None
            cell.fill=PatternFill("solid",fgColor="E5F3FC")
    book.save(directory/(TITLE+".xlsx"))
    with closing(load_workbook(directory/(TITLE+".xlsx"))) as saved:
        for row in list(saved["外贸评价"].values)[1:]:
            assert row[4:9]==(None,)*5 and row[3]==[v for v in histories[row[0]] if v["batch"]==batch][-1]["body"]
        assert not any(cell.data_type=="f" for tab in saved for row in tab for cell in row)
    passed=sum(vs[-1]["automatic_pass"] for vs in histories.values() if vs and vs[-1]["batch"]==batch)
    intro=f'<h1>德国泳池设备渠道 · 外贸邮件审阅</h1><p>Tidenvo Robotics Co., Ltd.　档案 v1</p><p>本批最终自动质量检查通过 {passed} 封。全部待人工审核，发送 0 封。请在 Excel 浅蓝色栏填写独立评价。</p>'
    style='body{font:16px/1.65 "Microsoft YaHei",system-ui,sans-serif;max-width:920px;margin:40px auto;padding:0 24px;color:#273d3a}h1,h2,a,summary{color:#155952}section{border-top:2px solid #9dbbb6;margin-top:32px}h4{font-size:18px}.mail{white-space:pre-wrap;background:#f2f7f5;padding:18px;font:18px/1.55 Calibri,Arial,sans-serif}summary{cursor:pointer;padding:6px}code{overflow-wrap:anywhere}'
    (directory/(TITLE+".html")).write_text('<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>德国潜客开发邮件 · v3</title><style>'+style+'</style></head><body>'+intro+''.join(blocks)+'</body></html>',"utf8")
    return usage
