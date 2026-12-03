"""Export an existing contact database in a read-only transaction."""
import argparse
import json
import re
import sqlite3
import mail_quality as quality
from contextlib import closing
from io import BytesIO
from pathlib import Path
from urllib.parse import urlsplit

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from contacts import scenario_channels, scenario_row
from mail_drafts import brief_for, current_draft, needs_evidence_review, unsupported_details

GAPS = {"confirm_target_series":"核实具体系列", "confirm_product_category":"核实产品类别",
        "confirm_target_market":"核实经营市场", "confirm_compatible_business_role":"核实经营角色",
        "confirm_cooperation_direction":"核实采购或合作决策权", "current_purchase_demand":"采购需求未知",
        "verify_search_snippet_before_personalization":"核对搜索原文", "outreach_permission":"核实外联合规依据",
        "sender_identity":"核实发件人及供应商资料", "confirm_original_product_source":"核实产品来源页"}
FOLLOWUP = {"not_started":"未开始","reviewing":"核实中","in_progress":"跟进中","closed":"已结束"}
REVIEW = {"pending_review":"待人工审核","edited":"人工已修改","approved":"人工已批准","rejected":"人工已拒绝"}
KINDS = {"business_email":"公开企业邮箱","contact_form":"官网联系表单","contact_page":"官网联系页"}


def put(sheet, values, links=()):
    sheet.append(["" if v is None else re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "",str(v)) for v in values])
    for index, cell in enumerate(sheet[sheet.max_row]):
        if len(str(cell.value or "")) > 32767:
            raise ValueError("文本超过 Excel 单元格上限")
        cell.data_type = "s"  # literal text, including scraped formulas and human notes
        cell.alignment = Alignment(vertical="top",wrap_text=True)
        if index in links and cell.value and urlsplit(cell.value).scheme in ("http","https") and urlsplit(cell.value).hostname:
            cell.hyperlink = cell.value
            cell.style = "Hyperlink"


def configure(sheet, widths, height):
    sheet.freeze_panes="C2"
    sheet.auto_filter.ref=sheet.dimensions
    sheet.sheet_view.showGridLines=False
    sheet.row_dimensions[1].height=32
    for col,width in enumerate(widths,1):
        sheet.column_dimensions[get_column_letter(col)].width=width
    for cell in sheet[1]:
        cell.font=Font(color="FFFFFF",bold=True)
        cell.fill=PatternFill("solid",fgColor="174C59")
    for n in range(2,sheet.max_row+1):
        sheet.row_dimensions[n].height=height


def export(path, output, cohort=None, supplier=None, *, batch=None, expected_entities=None):
    wb=Workbook()
    leads=wb.active
    leads.title="开发名单"
    mail=wb.create_sheet("邮件草稿")
    sources=wb.create_sheet("渠道与证据")
    put(leads,["企业名称（未知时用域名）","供应商 / 产品 / 模式","目标市场（注册地待核）","官网","经营角色及线索",
        "相关产品或目录","潜客分层","值得开发的理由","尚待核实的问题","公开邮箱","邮箱状态","官方联系表单",
        "邮件审核状态","客户跟进状态","禁联或退订状态","人工备注","企业国家"])
    put(mail,["企业","供应商场景","语言","当前主题","当前正文","合作切入点","产品匹配理由","审核状态",
              "当前版本","待核实事项","个性化依据","模型初稿主题","模型初稿正文","人工稿主题","人工稿正文",
              "最终批准主题","最终批准正文","供应商档案版本","档案用途","草稿 ID","人工修订 ID"])
    put(sources,["企业","供应商场景","类型","渠道值或事实原文","来源 URL","发现时间 / UTC","核实状态"])
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=30)) as db:
        db.row_factory=sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        has_mail = bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='mail_attempts'").fetchone())
        roster=cohort if cohort is not None else db.execute("SELECT prospect_id,id FROM scenarios ORDER BY 1,2")
        if batch:
            from ui_services.email_search import METRIC_LABELS,batch_report
            report=batch_report(db,supplier,batch)
            if set(report["qualified_entity_ids"])!=set(expected_entities):
                raise ValueError("企业资格已变化，请刷新名单并重新导出")
            leads.title="邮件开发客户"
            leads.cell(1,18,"独立经营主体 ID")
            other=wb.create_sheet("其他相关候选")
            put(other,["企业","官网域名","未计入原因"])
            for item in report["others"]:
                put(other,[item["name"],item["domain"],item["reason"]])
            configure(other,[35,40,40],40)
            totals=wb.create_sheet("批次统计")
            put(totals,["指标","数量"])
            for key,label in METRIC_LABELS.items():
                totals.append([label,report[key]])
            configure(totals,[34,16],26)
            delivered={(e["prospect_id"],e["scenario_id"]):e for e in report["deliveries"]}
            qualified_pairs=set(delivered)
            evidence_runs={tuple(c["pair"]):c["evidence_run_ids"] for c in report["candidates"] if c.get("pair")}
            evidence_runs.update({pair:item["evidence_run_ids"] for pair,item in delivered.items()})
            roster=qualified_pairs | {tuple(item["pair"]) for item in report["others"]}
            for col,label in enumerate(["经营主体 ID","原始邮箱证据","邮箱类型","可投递性","营销依据","邮箱用途","开发适用性","主体证据 URL"],8):
                sources.cell(1,col,label)
        for lead,scene in sorted(set(map(tuple,roster))):
            row=scenario_row(db,lead,scene)
            if supplier and row["supplier"] != supplier:
                continue
            if not supplier:
                if leads.max_row > 1 and row["supplier"] != first_supplier:
                    raise ValueError("名单包含多个供应商，请指定 --supplier")
                first_supplier = row["supplier"]
            scope=row["scope"]
            name=next((x.get("company_name") for x in row["observations"] if x.get("company_name")),row["domain"])
            markets=", ".join(scope["target_markets"])
            key=f"{row['supplier']} / {scope['product_id']} / {scope['mode']} / {markets}"
            channels=scenario_channels(db,lead,scene)
            emails=[c["value"] for c in channels if c["kind"]=="business_email"]
            if batch:
                name=row["entity_name"] or name
                emails=delivered.get((lead,scene),{}).get("emails",[])
                for e in db.execute("""SELECT e.* FROM assessed_emails e JOIN channel_runs c ON c.id=e.run
                       WHERE e.prospect_id=? AND c.scenario_id=?""",(lead,scene)):
                    if e["run"] not in evidence_runs[lead,scene]:
                        continue
                    put(sources,[name,key,"邮箱来源",e["email"],e["source_url"],e["observed_at"],e["verification_status"],
                                 e["entity_id"],e["raw_evidence_snippet"],e["email_type"],e["deliverability"],e["marketing_basis"],e["email_purpose"],e["outreach_suitability"],e["identity_url"]],[4,14])
            forms=[c["value"] for c in channels if c["kind"]=="contact_form"]
            for c in channels:
                put(sources,[name,key,KINDS[c["kind"]],c["value"],c["source_url"],c["discovered_at"],
                             "官网公开；投递性未测" if c["kind"]=="business_email" else "官网列示"],[4])
            journal={r["field"]:r["value"] for r in db.execute("""SELECT field,value FROM state_events
                WHERE prospect_id=? AND scenario_id=? ORDER BY id""",(lead,scene))}
            last=db.execute("""SELECT status,details FROM channel_runs WHERE prospect_id=? AND scenario_id=?
                               ORDER BY id DESC LIMIT 1""",(lead,scene)).fetchone()
            invalid={r[0] for r in db.execute("SELECT value FROM state_events WHERE prospect_id=? AND field='invalid_channel'",
                                             (lead,))}
            hints={(e["value"],e["source_url"],e["observed_at"]) for r in row["observations"]
                   for e in r.get("email_leads",[]) if e["value"] not in emails and e["value"] not in invalid}
            for addr,url,when in sorted(hints):
                put(sources,[name,key,"邮箱线索",addr,url,when,"来自搜索片段；归属待核"],[4])
            if emails:
                email_state="官网已公开；未验证可投递"
            elif hints:
                email_state="有搜索线索；未核实"
            elif not last:
                email_state="尚未查找"
            elif last["status"]=="incomplete":
                email_state="查找未完成："+"；".join(e["reason"] for e in json.loads(last["details"])["errors"])
            else:
                email_state="已查页面未发现公开邮箱"
            reason=[];products=[];roles=[];gaps=[]
            revoked={cid for r in row["observations"] for cid in r["revoked_claim_ids"]}
            for r in row["observations"]:
                gaps.extend(r.get("review_questions",[]))
                for f in r["evidence"]:
                    if f["claim_id"] in revoked: continue
                    put(sources,[name,key,"经营事实",f["passage"],f["evidence_url"],
                                 f.get("observed_at") or "未记录","原文已定位"],[4])
                    if f["predicate"]=="operates_as": roles.append(f["object"])
                    if f["predicate"] in ("lists_product","offers_product","manufactures"):
                        products.append(f["object"]); reason.append("产品来源可查")
                for c in r.get("search_clues",[]):
                    put(sources,[name,key,"搜索线索",c["product_excerpt"],c["url"],
                                 c.get("observed_at") or "未记录","待官网复核"],[4])
                    products.append(c["product_excerpt"].strip());roles.append("经营线索："+c["trade_excerpt"])
                    reason.append("同域目录中有产品及经营线索")
            draft=current_draft(db,lead,scene) if has_mail else None
            mail_status="尚未生成"
            if not draft and has_mail:
                failure=db.execute("""SELECT error FROM mail_attempts WHERE prospect_id=? AND scenario_id=?
                                   AND state='failed' ORDER BY id DESC LIMIT 1""",(lead,scene)).fetchone()
                if failure:mail_status="生成失败："+str(failure[0])
            if draft:
                model=draft["generated"];effective=draft["effective"];brief=draft["brief"]
                cited=[brief["evidence"][i] for i in model["citations"]]
                for fact in cited:
                    put(sources,[name,key,"邮件依据",fact["quote"],fact["url"],fact.get("observed_at") or "未记录",
                        "来源陈述" if fact["kind"]=="source_statement" else "搜索线索；待官网复核"],[4])
                mail_status=REVIEW[draft["review"]]
                try:
                    stale=needs_evidence_review(brief,brief_for(row,brief["language"],db),model["citations"])
                except ValueError:
                    stale=True
                if stale or row["tier"] not in ("A","B"):
                    mail_status="需重新核对档案或证据 / "+mail_status
                if row["contact_restricted"]: mail_status="限制外联 / "+mail_status
                review_note=model.get("suggestion",{}).get("review_note","")
                if "brief_snapshot" in draft:
                    text=quality.Email.model_construct(subject=effective["subject"],body=effective["body"],claims=[])
                    flags=[issue["text"] for issue in quality.check(draft["brief_snapshot"],text,human=True)["issues"]]
                    if draft["quality_status"]=="needs_manual_review":
                        mail_status+=" / 修订稿待人工核对语义质量"
                        review_note+=" "+"；".join(i.get("problem","") for i in draft["quality_issues"])
                else:
                    flags=unsupported_details(brief,effective["subject"]+" "+effective["body"])
                if flags: review_note += " 需删除或核实供应商表述："+"、".join(flags)
                if len(cited)<2 or all(f["kind"]=="search_clue" for f in cited):
                    review_note += " 个性化依据有限。"
                human = effective if draft["version_source"] == "human" else {}
                final = human if mail_status == REVIEW["approved"] and not flags else {}
                if final:
                    from ui_services.business import mail_view
                    if not mail_view(db,draft["id"])["can_approve"]:
                        final={}
                original=model
                version_label={"human":"人工编辑","editorial":"AI 编辑建议","model":"模型初稿"}[draft["version_source"]]
                if "brief_snapshot" in draft:
                    original=db.execute("""SELECT first.subject,first.body,v.ordinal FROM mail_quality_versions v
                        JOIN mail_quality_versions first ON first.version_id=v.draft_id
                        WHERE v.version_id=?""",(draft["id"],)).fetchone()
                    if not human and original["ordinal"]>1:
                        version_label="本地定向改稿" if draft["model"]=="deterministic_edit" else "自动修订稿"
                put(mail,[name,key,brief["language"],effective["subject"],effective["body"],model["angle"],
                    model["match_reason"],mail_status,version_label,
                    "\n".join([review_note,*model.get("checks",[]),*[GAPS.get(g,g) for g in brief["unknowns"]]]).strip(),
                    "\n".join(f["quote"] for f in cited) or "资料有限",original["subject"],original["body"],
                    human.get("subject"),human.get("body"),final.get("subject"),final.get("body"),
                    brief.get("profile_version","历史档案"),"测试" if brief.get("test_profile") else
                    ("供应商录入" if brief.get("profile_version") else "待核实"),draft["id"],human.get("id")])
            if batch and (lead,scene) not in qualified_pairs:
                continue
            deny=[msg for flag,msg in ((row["do_not_contact"],"禁联"),(row["unsubscribed"],"已退订"),
                                        (row["review"]=="declined","人工拒绝")) if flag]
            put(leads,[name,key,markets,row["homepage"],"；".join(dict.fromkeys(roles)) or "角色待核实",
                "\n".join(dict.fromkeys(products)) or "待核实",row["tier"],"；".join(dict.fromkeys(reason)) or "待评估",
                "；".join(GAPS.get(g,g) for g in dict.fromkeys([*gaps,"current_purchase_demand","outreach_permission"])),
                "\n".join(emails),email_state,"\n".join(forms),mail_status,FOLLOWUP.get(journal.get("followup","not_started")),
                "；".join(deny) or "未记录禁联；发送许可待核",journal.get("note",""),
                next((r["country"] for r in row["observations"] if r.get("country")), "待核实")],[3])
            if batch:
                leads.cell(leads.max_row,18,row["entity_id"])
    configure(leads,[28,44,20,34,32,46,12,32,44,32,30,42,18,16,32,38,18],82)
    configure(mail,[28,44,10,48,95,50,48,18,18,42,45,46,95,46,95,46,95,18,15,15,15],205)
    configure(sources,[28,44,20,55,75,32,35],52)
    buffer=BytesIO()
    wb.save(buffer)
    output.parent.mkdir(parents=True,exist_ok=True)
    with output.open("xb") as stream:
        stream.write(buffer.getvalue())


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db",required=True,type=Path)
    parser.add_argument("--output",required=True,type=Path)
    parser.add_argument("--cohort",type=Path)
    parser.add_argument("--supplier")
    args=parser.parse_args()
    export(args.db,args.output,json.loads(args.cohort.read_text("utf-8-sig")) if args.cohort else None,args.supplier)
