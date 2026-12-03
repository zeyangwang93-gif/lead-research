from ui_services.runtime import configure
configure()

import json
import os
from html import escape
from datetime import datetime
from uuid import uuid4

import streamlit as st
from ui_services.runtime import missing_keys
from ui_services import business as biz, tasks
from ui_services.discovery import MARKETS, ROLES
from ui_services import email_search
from outreach_store import limits_for
from ui_services.workspace import Workspace, ACCEPT
from sources import digest

st.set_page_config(page_title="外贸工作台 · Lead Research",page_icon=":material/language:",layout="wide")
PAGES=["工作台","供应商档案","潜客搜索","潜客管理","邮件审核","Excel 导出"]
REV={"none":"尚无邮件","pending_review":"待人工审核","approved":"已批准","edited":"已修改","rejected":"已拒绝"}
QA={"pending_review":"通过","not_run":"未执行","unknown":"状态未知","no_result":"无有效结论","needs_manual_review":"待复核","qa_failed":"未通过"}
STATE={"paused":"已暂停","interrupted":"已中断","incomplete":"尚未达标","running":"进行中","completed":"已完成","failed":"失败","unknown":"状态未知","needs_review":"需核对"}
KIND={"search":"潜客搜索","mail":"生成邮件","contact":"查找公开渠道"}
FIELDS={"company":"企业名称","brand":"品牌","business":"业务","published_email":"目录公开邮箱","published_whatsapp":"目录公开 WhatsApp","sender":"发件人","signature":"签名","country":"国家","website":"官网"}
PARAM={"product_type":"产品类型","pool_area":"适用池面积","nominal_pool_area":"标称清洁面积","battery_runtime":"电池续航","cleaning_modes":"清洁模式","surface_collection":"水面清洁","battery_capacity":"电池容量","power_source":"供电方式","filter_capacity":"滤篮容量","app_control":"App 控制","self_righting":"自扶正"}
ROLE={"retailer":"零售商","wholesaler":"批发商","importer":"进口商","dealer":"经销商"}
def show_table(records):
    if not records:
        st.caption("暂无记录。")
        return
    columns=list(dict.fromkeys(k for row in records for k in row))
    def cell(value):
        value="" if value is None else str(value)
        label=escape(value)
        if value.startswith(("https://","http://")) and not any(c.isspace() for c in value):
            return f'<a href="{label}" target="_blank" rel="noopener noreferrer">{label}</a>'
        return label
    header="".join(f"<th>{escape(k)}</th>" for k in columns)
    body="".join("<tr>"+"".join(f"<td>{cell(row.get(k))}</td>" for k in columns)+"</tr>" for row in records)
    st.html("""<style>.lr-grid{overflow:auto;max-height:30rem;margin-bottom:1rem}
      .lr-grid table{width:100%;border-collapse:collapse;font-size:.92rem}
      .lr-grid th,.lr-grid td{padding:.55rem .7rem;text-align:left;vertical-align:top;border-bottom:1px solid #d7e4df}
      .lr-grid th{position:sticky;top:0;background:#eaf4f0;white-space:nowrap}
      .lr-grid td{min-width:5em;white-space:pre-line;overflow-wrap:anywhere}</style>"""
      +f'<div class="lr-grid"><table><thead><tr>{header}</tr></thead><tbody>{body}</tbody></table></div>')

@st.cache_resource
def workspace(test_root):
    return Workspace(test_root).initialize(Workspace()) if test_root else Workspace().initialize()

def status_row(m):
    return {"Python 硬规则":"通过" if m["hard"] else "未通过" if m["hard"] is False else "未执行",
            "独立语义 QA":QA.get(m["semantic"],m["semantic"]),
            "编辑质量":"通过" if m["editorial"] else "未通过" if m["editorial"] is False else "未执行",
            "模型稿自动质量":"通过" if m["passed"] else "未通过全部检查","人工审核":REV.get(m["review"],m["review"])}

def search_params(params):
    """Normalize prior single-market task records for lookup and resume."""
    normalized = dict(params)
    count = normalized.get("target_email_prospects")
    if count:
        normalized.setdefault("budget_usd", limits_for(count)["usd"])
    return normalized


def task_control(ws,supplier,kind,params,work,label):
    missing = missing_keys(kind)
    if missing:
        st.warning("开始前请在 Windows「编辑帐户的环境变量」设置 "+"、".join(missing)+"，保存后刷新本页。")
    history=[r for r in tasks.history(ws,supplier) if r["kind"]==kind]
    key="intent/"+supplier+"/"+kind+"/"+json.dumps(params,sort_keys=True,ensure_ascii=False)
    token=st.session_state.get(key)
    latest=next((r for r in history if r["id"]==token),None)
    active=next((r for r in history if r["state"]=="running"),None)
    def matches(record):
        previous = json.loads(record["params"])
        return (search_params(previous) if kind == "search" else previous) == params
    if latest and not active and not matches(latest):
        token=None
    if active or token is None:
        latest=active or next((r for r in history if matches(r)),None)
        token=latest["id"] if latest else str(uuid4())
        st.session_state[key]=token
    if latest:
        result=json.loads(latest["result"] or "null")
        st.session_state.update(task_id=token,task_type=kind,task_status=latest["state"],running_lock=bool(active),
                                task_result=result,task_error=latest["error"])
        report=email_search.task_report(ws,supplier,token) if kind=="search" and not active else None
        label_state=STATE[latest["state"]]
        if report and report["remaining"] and latest["state"]=="completed":
            label_state="尚未达标"
        st.write("最近任务 · "+label_state)
        saved_params=json.loads(latest["params"])
        if kind=="search":
            st.caption(f"{supplier.upper()}　·　{saved_params.get('country','')}　·　{saved_params.get('role','')}")
        else:
            st.caption("　".join(str(v) for k,v in saved_params.items() if k!="pair"))
        if latest["progress"] and not active and kind!="search":
            st.caption(latest["progress"])
        if latest["error"]:
            config_error = latest["error"].startswith(("ValueError · 需在 Windows 用户环境变量",
                "ValueError · 请在 Windows 用户环境变量中设置", "ValueError · 缺少 Windows 环境变量"))
            if config_error and not missing:
                st.info("上次任务因缺少密钥而停止。当前配置已就绪，可创建新任务。")
                with st.expander("上次任务的错误记录"):
                    st.text(latest["error"])
            else:
                st.error(latest["error"])
        if kind=="search":
            if report:
                search_results(ws,supplier,report,latest["state"])
        elif isinstance(result,dict):
            show_table([{k:v for k,v in result.items() if k!="task_status" and not isinstance(v,(list,dict))}])
            for k,v in result.items():
                if isinstance(v,list) and v:
                    st.write(k)
                    show_table([item if isinstance(item,dict) else {"说明":item} for item in v])
        with st.expander("请求与预算记录"):
            st.caption(latest["id"])
            for title,records in zip(("搜索","初筛","邮件","官网 HTTP"),tasks.accounting(ws,token).values()):
                if records:
                    st.write(title)
                    show_table(records)
        if active:
            if kind=="search":
                st.button(label,disabled=True,key="busy/"+kind)
            st.button("刷新任务进度",key="refresh/"+kind)
        elif kind=="search" and latest["state"] in ("paused","interrupted","incomplete","unknown","needs_review"):
            if st.button("继续当前搜索",key="resume/"+token,disabled=bool(missing) or email_search.search_blocked(ws,supplier)):
                tasks.submit(ws,token,supplier,kind,saved_params,lambda update:work(token,update),
                             resume_finished=latest["finished"])
                st.rerun()
            if st.button("开始新的开发目标",key="new/"+kind,disabled=bool(missing) or email_search.search_blocked(ws,supplier)):
                st.session_state[key]=str(uuid4())
                st.rerun()
        elif st.button("创建新的"+KIND[kind]+"任务",
                       key="new/"+kind,disabled=bool(missing) or
                       (kind in ("search","mail") and email_search.search_blocked(ws,supplier))):
            st.session_state[key]=str(uuid4())
            st.rerun()
    else:
        def launch():
            st.session_state.update(task_id=token,task_type=kind,task_status="running",running_lock=True,task_result=None,task_error=None)
            actual=tasks.submit(ws,token,supplier,kind,params,lambda update:work(token,update))
            st.session_state[key]=actual
        st.button(label,key="launch/"+token,type="primary",disabled=bool(missing) or (kind in ("search","mail") and email_search.search_blocked(ws,supplier)),on_click=launch)

def pick(rows,label,key,preferred=None):
    by={r["pair"]:r for r in rows}
    options=list(by)
    if not options:
        st.info("当前条件下没有潜客。")
        return None
    value=st.selectbox(label,options,index=options.index(preferred) if preferred in options else 0,
                       format_func=lambda p:by[p]["name"]+" · "+by[p]["entry"]["domain"],key=key)
    return by[value]

@st.fragment(run_every=1)
def running_status(ws,supplier,expected):
    running=[r for r in tasks.history(ws,supplier) if r["state"]=="running"]
    if {r["id"] for r in running}!=expected:
        st.rerun()
    for r in running:
        if r["kind"]=="search":
            report=email_search.task_report(ws,supplier,r["id"])
            if report:
                search_totals(report)
        else:
            st.info("正在执行　"+KIND[r["kind"]]+"　"+(r["progress"] or "已锁定任务"))

def home(ws,supplier,rows,companies):
    ids={r["pair"][0] for r in rows}
    added={r["pair"][0] for r in rows if (r["added"] or "")[:7]==datetime.now().strftime("%Y-%m")}
    mails=[r["mail"] for r in rows if r["mail"]]
    for group in [
        [("潜客企业",len(ids)),("本月新增",len(added)),("已发现渠道",len({r["pair"][0] for r in rows if r["channels"]})),("供应商",len(companies))],
        [("当前邮件草稿",len(mails)),("自动质量通过",sum(m["passed"] and not m["changed"] for m in mails)),
         ("待人工审核",sum(m["review"]=="pending_review" for m in mails))]]:
        for col,(label,num) in zip(st.columns(len(group)),group):
            col.metric(label,num,border=True)
    st.caption("本月新增按工作区首次搜索入池统计；历史快照不计作本月新增。邮件按当前场景有效稿统计。")
    left,right=st.columns([1,1])
    with left:
        st.subheader("最近邮件")
        show_table([{"企业":r["name"],"型号":r["match"],"审核":REV[r["review"]],"生成时间":r["mail"]["created"][:16]} for r in sorted((r for r in rows if r["mail"]),key=lambda r:r["mail"]["created"],reverse=True)[:8]])
    with right:
        st.subheader("最近搜索")
        searches=[{"时间":r["started"][:16],"国家":json.loads(r["params"]).get("country"),"状态":STATE[r["state"]]} for r in tasks.history(ws,supplier) if r["kind"]=="search"]
        show_table(searches or biz.prior_searches(ws,supplier))
    history=tasks.history(ws,supplier)
    if history:
        with st.expander("查看工作区任务记录"):
            row=st.selectbox("选择已保存的任务",history,format_func=lambda h:
                f'{h["started"][:19]}　{KIND[h["kind"]]}　{STATE[h["state"]]}　{h["id"][:8]}')
            st.caption(row["id"])
            st.json(json.loads(row["params"]))
            if row["result"]:
                st.json(json.loads(row["result"]))
            if row["error"]:
                st.error(row["error"])

def supplier_page(ws,supplier):
    version,p=biz.profile(ws,supplier)
    cat=p.catalogue
    st.subheader(next((f.value for f in p.facts if f.field=="company"),supplier))
    st.caption(f"档案 v{version}　·　"+("测试档案" if p.test_profile else "供应商资料"))
    tabs=st.tabs(["产品目录","基本资料","待核实"])
    with tabs[0]:
        if cat:
            series=sorted({m.series for m in cat.models.values()})
            st.write(f"{cat.category}　·　{len(series)} 个系列　·　{len(cat.models)} 款型号")
            a,b=st.columns(2)
            s=a.selectbox("产品系列",series)
            m=cat.models[b.selectbox("产品型号",[k for k,m in cat.models.items() if m.series==s],format_func=lambda k:cat.models[k].model)]
            if m.brand_review:
                st.warning(m.brand_review)
            st.caption(f"{cat.filename}　·　{cat.edition}")
            show_table([{"参数":PARAM.get(k,k),"目录值":f.value,"PDF 页":", ".join(map(str,sorted({r.page for r in f.evidence}))),
                         "原文":"\n".join(r.original for r in f.evidence),"事实 ID":f.fact_id} for k,f in m.parameters.items()])
        else: st.info("尚无结构化产品目录。")
    with tabs[1]:
        show_table([{"资料":FIELDS.get(f.field,f.field),"内容":f.value,"状态":"已确认" if f.status=="confirmed" else "待确认","确认依据":f.basis} for f in p.facts])
        with st.form("sender-"+supplier):
            name=st.text_input("发件人姓名",value=next((f.value for f in p.facts if f.field=="sender"),""))
            basis=st.text_input("确认依据")
            if st.form_submit_button("保存发件人资料"):
                biz.sender(ws,supplier,version,name,basis)
                st.rerun()
    with tabs[2]:
        show_table([{"尚未确认":s} for s in cat.unknowns] if cat else [])

def search_page(ws,supplier):
    catalogue = biz.profile(ws,supplier)[1].catalogue
    if not catalogue:
        st.info("当前供应商缺少用于搜索的结构化产品目录。")
        return
    history=[r for r in tasks.history(ws,supplier) if r["kind"]=="search"]
    saved=json.loads(history[0]["params"]) if history else {}
    a,b,c=st.columns([2,2,1])
    prior = saved.get("country") or []
    prior = [prior] if isinstance(prior, str) else prior
    primary = a.selectbox("目标国家", MARKETS, index=MARKETS.index(prior[0]) if prior and prior[0] in MARKETS else None,
                          key="market/"+supplier)
    role = b.selectbox("客户搜索方向", list(ROLES), index=list(ROLES).index(saved["role"]) if saved.get("role") in ROLES else None,
                       key="role/"+supplier)
    count = c.number_input("目标邮件开发企业数", min_value=1, value=saved.get("target_email_prospects"), step=1, key="count/"+supplier)
    extra = st.multiselect("其他目标国家", [m for m in MARKETS if m != primary],
                           default=[m for m in prior[1:] if m in MARKETS and m != primary], key="additional/"+supplier)
    countries = [primary, *extra] if extra else primary
    models = getattr(catalogue, "models", {})
    products = [None, *models]
    prior_product = saved.get("product_id")
    product = st.selectbox("搜索产品", products, index=products.index(prior_product) if prior_product in products else 0,
                           format_func=lambda key: models[key].model if key else "整个产品目录", key="product/"+supplier)
    if not count or not primary or not role:
        st.info("请选择目标国家、客户类型并填写目标企业数。")
        return
    limits = limits_for(count)
    limits["usd"] = st.number_input("批次费用上限（美元）", min_value=0.0,
                                    value=float(saved.get("budget_usd", limits["usd"])), step=0.01, key="budget/"+supplier)
    if email_search.search_blocked(ws,supplier) and not any(r["state"]=="running" for r in tasks.history(ws,supplier)):
        st.warning("有请求费用待对账，暂时无法开始新搜索。")
    params = dict(country=countries, role=role, target_email_prospects=count, budget_usd=limits["usd"])
    if product:
        params["product_id"] = product
    task_control(ws,supplier,"search",params,lambda task,update:email_search.discover_leads(
        ws,supplier,task,countries,role,count,update,limits={"usd": limits["usd"]},new_goal=True,product_id=product),"开始寻找邮件开发客户")


def search_totals(r):
    st.progress(min(1.0,r["qualified_count"]/r["target_email_prospects"]),
                text=f"已找到 {r['qualified_count']} 家可邮件开发企业，目标 {r['target_email_prospects']} 家，还差 {r['remaining']} 家。")
    show_table([{"任务目标":r["target_email_prospects"],"已有合格企业":r.get("qualified_existing",0),
                 "本次新增":r.get("qualified_new",r["qualified_count"]),"累计达标":r["qualified_count"],
                 "还差":r["remaining"],"相关企业":r["related_count"],"找到公开业务邮箱":r["public_email_count"]}])
    b=r["budget"]
    st.caption(f"已使用 ${b['settled_cost']:.4f}，剩余可用 ${b['available_budget']:.4f}")


def evidence_table(ws,supplier,row,run_ids=None):
    ev=biz.email_evidence(ws,supplier,row["pair"])
    show_table([{"邮箱":e["email"],"类型":e["email_type"],"用途":e["email_purpose"],"开发适用性":e["outreach_suitability"],"官方来源":e["source_url"],"原始证据":e["raw_evidence_snippet"],
                 "发现时间":e["observed_at"],"来源核验":"已核实官网来源" if e["official_email_found"] else "待核实",
                 "可投递性":"未测试" if e["deliverability"]=="not_tested" else e["deliverability"],
                 "营销发送依据":"未知" if e["marketing_basis"]=="unknown" else e["marketing_basis"]} for e in ev if run_ids is None or e["run"] in run_ids])


def search_results(ws,supplier,r,state):
    search_totals(r)
    stops={"candidate_limit":"已达到整个任务的候选检查上限","expansion_limit":"已达到扩搜上限","candidates_exhausted":"可用候选已耗尽",
           "unknown_cost":"请求费用待对账","authorization_failed":"服务认证失败","target_reached":"已达到目标"}
    stops.update(usd_limit="费用预算不足以支付下一次请求",http_limit="已用完官网访问额度",
                 tavily_limit="已用完搜索次数",credits_limit="已用完搜索服务额度",models_limit="已用完核实服务次数",
                 tokens_limit="已用完核实服务用量")
    reason=r["stop_reason"] or ("unknown_cost" if state=="unknown" else "")
    if r["remaining"]:
        message=stops.get(reason,"预算或调用次数已达上限" if reason.endswith("_limit") else "请核对批次记录")
        st.warning(("当前资格已变化" if reason=="target_reached" else message)+f"，还差 {r['remaining']} 家。")
    else:
        st.success("邮件开发客户目标已完成")
    rows={x["pair"]:x for x in biz.prospects(ws,supplier,include_technical=True)}
    st.subheader("邮件开发客户")
    for delivery in r["deliveries"]:
        pair=(delivery["prospect_id"],delivery["scenario_id"])
        row=rows.get(pair)
        if not row:
            continue
        with st.expander(row["name"]+" · "+"、".join(delivery["emails"])):
            show_table([{"独立经营主体":delivery["entity_name"],"国家":row["country"],"官网":delivery["homepage"],
                         "经营类型":row["role"],"产品相关性":"、".join(row["products"]),"分层":row["tier"],"推荐型号":row["match"],"邮件状态":REV[row["review"]]}])
            evidence_table(ws,supplier,row,delivery["evidence_run_ids"])
            if st.button("查看企业详情",key="open/"+r["batch_id"]+"/"+pair[0]):
                st.session_state.lead_jump=pair
                st.rerun()
    st.subheader("其他相关候选")
    show_table([{"企业":x["name"],"官网域名":x["domain"],"未计入原因":x["reason"]} for x in r["others"]])
    with st.expander("管理员技术诊断"):
        if "waves" in r:
            show_table(r["waves"])
            show_table(r["verification_records"])
        st.caption(r["batch_id"])
        show_table([{label:r[key] for key,label in email_search.METRIC_LABELS.items()}])
        show_table([{k:v for k,v in r["budget"].items() if k!="limits"}])
        st.write(f"技术失败 {r['technical_failure_count']} 家，自动跳过 {r['skipped_count']} 家，额外检查 {r['additional_candidates_examined']} 家，成功补位 {r['successful_replacements']} 家。")
        st.caption("停止原因 "+reason)
        show_table([{"域名":c["domain"],"说明":c.get("detail") or c.get("error") or c.get("lookup") or "已跳过",
                     "抓取记录":c.get("errors","")} for c in r["diagnostics"]])
        show_table(r["calls"])


def leads_page(ws,supplier,rows):
    a,b,c,d,e=st.columns([2,1,1,1,1])
    query=a.text_input("企业名称或域名")
    country=b.selectbox("企业国家",["全部",*sorted({r["country"] for r in rows})])
    tier=c.selectbox("潜客分层",["全部","A","B","C","D"])
    chan=d.selectbox("联系渠道",["全部",*sorted({r["channel"] for r in rows})])
    mail=e.selectbox("邮件审核",["全部",*sorted({r["review"] for r in rows})],format_func=lambda v:REV.get(v,v))
    filtered=[r for r in rows if query.lower() in (r["name"]+" "+r["entry"]["domain"]).lower() and all(x=="全部" or r[k]==x for k,x in
              (("country",country),("tier",tier),("channel",chan),("review",mail)))]
    show_table([{"企业":r["name"],"国家":r["country"],"经营类型":ROLE.get(r["role"],r["role"]),"等级":r["tier"],"型号":r["match"],
                 "公开渠道":r["channel"],"邮件":REV[r["review"]],"跟进":biz.FOLLOWUP.get(r["followup"],r["followup"])} for r in filtered])
    r=pick(filtered,"企业详情","lead/"+supplier)
    if not r:return
    pair=r["pair"]
    st.write("潜客分层",r["tier"],"　经营类型",r["role"],"　国家",r["country"])
    st.write("独立经营主体",r["entry"]["entity_name"] or "待核实")
    st.write("官网",r["entry"]["homepage"])
    st.write("目标市场","、".join(r["markets"]))
    st.write("相关产品","；".join(r["products"]) or "待核实")
    st.write("开发理由",r["why"])
    st.write("型号匹配依据",r["match_reason"])
    catalogue=biz.profile(ws,supplier)[1].catalogue
    model=next((m for m in catalogue.models.values() if m.model==r["match"]),None) if catalogue else None
    if model:
        show_table([{"推荐型号":model.model,"参数":PARAM.get(k,k),"目录值":f.value,"PDF 页":"、".join(str(v.page) for v in f.evidence),
                     "supplier_fact_id":f.fact_id} for k,f in model.parameters.items()])
    st.write("待核实","；".join(r["gaps"]) or "暂无记录")
    show_table([{"客户事实":f["passage"],"来源":f["evidence_url"],"证据 ID":f["claim_id"]} for f in r["facts"]])
    if r["clues"]:show_table([{"待核对的搜索线索":c["product_excerpt"],"来源":c["url"]} for c in r["clues"]])
    for o in r["entry"]["observations"]:
        if o["prescreen_status"] not in ("ok","hold"):
            st.warning("初筛记录 · "+o["prescreen_status"]+"　"+o.get("prescreen_reason","请核对该搜索任务的错误记录。"))
    with st.expander("公开联系渠道",expanded=True):
        evidence_table(ws,supplier,r)
        show_table([{"渠道":c["kind"],"内容":c["value"],"来源":c["source_url"],"核实":c["verification"],"投递状态":c["deliverability"]} for c in r["channels"]])
        if not r["entry"]["contact_restricted"] and r["entry"]["preparation"] in biz.contacts.FINDABLE:
            task_control(ws,supplier,"contact",{"企业":r["name"],"pair":list(pair)},lambda task,update:biz.collect(ws,supplier,pair,task),"查找官网公开渠道")
    with st.expander("跟进与联系限制"):
        form_key="follow/"+str(pair)+"/"+str(r["entry"]["state_version"])
        def save_followup():
            try:
                biz.followup(ws,supplier,pair,st.session_state[form_key+"/state"],st.session_state[form_key+"/reason"],r["entry"]["state_version"])
            except ValueError as error:
                st.session_state["follow_receipt"]=(False,tasks.safe_error(error))
            else:
                st.session_state["follow_receipt"]=(True,"已保存跟进记录")
        def save_restrictions():
            block=st.session_state[form_key+"/block"]
            unsub=st.session_state[form_key+"/unsub"]
            try:
                biz.change_restrictions(ws,supplier,pair,st.session_state[form_key+"/reason"],r["entry"]["state_version"],
                    block=block if block!=bool(r["entry"]["do_not_contact"]) else None,
                    unsubscribe=unsub if unsub!=r["entry"]["unsubscribed"] else None)
            except ValueError as error:
                st.session_state["follow_receipt"]=(False,str(error))
            else:
                st.session_state["follow_receipt"]=(True,"已保存联系限制")
        with st.form(form_key):
            states=list(biz.FOLLOWUP)
            st.selectbox("跟进状态",states,index=states.index(r["followup"]) if r["followup"] in states else 0,format_func=biz.FOLLOWUP.get,key=form_key+"/state")
            st.checkbox("禁止联系",value=bool(r["entry"]["do_not_contact"]),key=form_key+"/block")
            st.checkbox("已退订",value=r["entry"]["unsubscribed"],key=form_key+"/unsub")
            st.text_input("变更原因",key=form_key+"/reason")
            st.form_submit_button("保存跟进记录",on_click=save_followup)
            st.form_submit_button("确认更改联系限制",on_click=save_restrictions)
        receipt=st.session_state.pop("follow_receipt",None)
        if receipt:
            (st.success if receipt[0] else st.error)(receipt[1])
    if st.button("进入该企业的邮件审核"):
        st.session_state.jump=pair
        st.rerun()

def mails_page(ws,supplier,rows):
    r=pick(rows,"选择企业","mail_pick/"+supplier)
    if not r:return
    pair=r["pair"]
    if r["can_prepare"] and any(e["email"] in r["entry"]["official_business_emails"] and e["email_purpose"]=="needs_review"
                                for e in biz.email_evidence(ws,supplier,pair)):
        st.info("官网收件邮箱用途待核。准备草稿时请人工确认合适的称呼和联系目的。")
    if r["can_prepare"]:
        lang=st.selectbox("生成语言",["de","en","fr"],format_func={"de":"德语","en":"英语","fr":"法语"}.get)
        st.caption("每次最多 4 次 DeepSeek 请求，包含生成、独立审核及必要的修订和复核。")
        task_control(ws,supplier,"mail",{"企业":r["name"],"pair":list(pair),"language":lang},
                     lambda task,update:biz.generate(ws,supplier,pair,task,lang),"生成新的邮件草稿")
    else:st.info("准备邮件需要可追溯的客户和供应商产品事实、已识别的主体和官网公开业务邮箱，并符合当前联系限制。")
    versions=biz.versions(ws,supplier,pair)
    if not versions:
        st.info("该企业尚无邮件草稿。")
        return
    preferred=r["mail"]["id"] if r["mail"] else versions[0]["id"]
    m=st.selectbox("邮件版本",versions,index=next(i for i,v in enumerate(versions) if v["id"]==preferred),
                   format_func=lambda v:f"#{v['id']}　·　{v['created'][:16]}　·　"+REV[v["review"]])
    st.caption(f"推荐型号 {r['match']}　·　语言 {m['language']}　·　草稿 #{m['id']}")
    st.write("草稿收件邮箱",m["recipient"] or "历史版本未记录")
    if m.get("recipient_purpose")=="needs_review" or m["recipient"] and any(e["email"]==m["recipient"] and e["email_purpose"]=="needs_review"
                              for e in biz.email_evidence(ws,supplier,pair)):
        st.warning("收件邮箱由官网公开，用途待人工确认。")
    show_table([status_row(m)])
    if m["issues"]:
        show_table([issue if isinstance(issue,dict) else {"问题":issue} for issue in m["issues"]])
    if m["changed"]:st.info("自动质量结论对应原模型正文。当前显示人工稿，批准前会重新检查硬规则。")
    tabs=st.tabs(["邮件正文","客户事实","供应商产品依据","版本记录"])
    with tabs[0]:
        latest=m["effective"]
        if m["state"]=="draft":
            rev=m["human"][-1]["id"] if m["human"] else 0
            edit_key=f"edit/{supplier}/{m['id']}/{rev}"
            subject_key=edit_key+"/subject"
            body_key=edit_key+"/body"
            def remember():
                st.session_state[edit_key]=(st.session_state[subject_key],st.session_state[body_key])
            pending=st.session_state.get(edit_key,(latest["subject"],latest["body"]))
            for key,value in zip((subject_key,body_key),pending):
                if key not in st.session_state:
                    st.session_state[key]=value
            with st.container(border=True):
                subject=st.text_input("邮件主题",key=subject_key,on_change=remember)
                body=st.text_area("邮件正文",key=body_key,on_change=remember,height=270)
                if (subject,body)!=(latest["subject"],latest["body"]):
                    st.caption("有未保存的修改。刷新浏览器前请先保存。")
                a,b,c=st.columns(3)
                def record_review(status):
                    try:
                        biz.review(ws,supplier,pair,m["id"],st.session_state[subject_key],
                                   st.session_state[body_key],status,rev)
                    except ValueError as error:
                        st.session_state["review_error"]=tasks.safe_error(error)
                    else:
                        st.session_state.pop(edit_key,None)
                a.button("保存修改",type="primary",key=edit_key+"/save",on_click=record_review,args=("edited",))
                b.button("批准此版本",key=edit_key+"/approve",disabled=not m["can_approve"] or r["entry"]["contact_restricted"],
                         on_click=record_review,args=("approved",))
                c.button("拒绝此版本",key=edit_key+"/reject",on_click=record_review,args=("rejected",))
                error=st.session_state.pop("review_error",None)
                if error:
                    st.error(error)
        else:
            st.write(latest.get("subject",""))
            st.text(latest.get("body",""))
            st.caption("该版本已被生成或审核流程拦截，仅供查看。")
    with tabs[1]:
        show_table([{"客户原文":s["source"]["quote"],"官网来源":s["source"]["url"],"证据 ID":s["source"]["evidence_id"]} for s in m["sources"] if s["owner"]=="customer"])
    with tabs[2]:
        show_table([{"目录依据":s["source"]["value"],"事实 ID":s["source"]["evidence_id"],"PDF 页":ref["page"],"原文":ref["original"]}
                    for s in m["sources"] if s["owner"]=="supplier" for ref in s["source"].get("references",[])])
    with tabs[3]:
        for v in versions:
            origin="本地定向改稿" if v["model"]=="deterministic_edit" else "原始稿" if v["ordinal"]==1 else "修订稿"
            with st.expander(f"#{v['id']}　{origin}　·　"+REV[v["review"]]):
                st.write(v["original"].get("subject",""))
                st.text(v["original"].get("body",""))
                show_table([status_row(v)])
                show_table([{"人工版本":h["id"],"状态":REV[h["review"]],"主题":h["subject"],"正文":h["body"]} for h in v["human"]])

def exports_page(ws,supplier,rows):
    with ws.connect() as db:
        batches=[dict(r) for r in db.execute("""SELECT b.id,b.created,b.target,t.params FROM outreach_batches b
            JOIN ui_tasks t ON t.id=(SELECT t2.id FROM outreach_tasks ot JOIN ui_tasks t2 ON t2.id=ot.task
                WHERE ot.batch=b.id AND t2.kind='search' AND t2.state!='running' ORDER BY t2.started DESC LIMIT 1)
            WHERE b.supplier=? ORDER BY b.created DESC""",(supplier,))]
    if batches and st.selectbox("导出范围",["搜索批次","手选企业场景"])=="搜索批次":
        batch=st.selectbox("搜索批次",batches,format_func=lambda b:b["created"][:19]+" · "+" · ".join(str(x) for x in json.loads(b["params"]).values()))
        with ws.connect() as db:
            db.execute("BEGIN")
            report=email_search.batch_report(db,supplier,batch["id"])
        st.write(f"邮件开发客户 {report['qualified_count']} 家，其他相关候选 {len(report['others'])} 家。")
        file_key="batch_export/"+supplier
        if st.button("生成批次 Excel",type="primary"):
            from export_outreach import export
            path=ws.path("exports",uuid4().hex+".xlsx")
            export(ws.db,path,supplier=supplier,batch=batch["id"],expected_entities=report["qualified_entity_ids"])
            st.session_state[file_key]=(batch["id"],digest([report,rows]),path)
        cached=st.session_state.get(file_key)
        if cached and cached[:2]==(batch["id"],digest([report,rows])):
            st.download_button("下载批次名单.xlsx",cached[2].read_bytes(),file_name="邮件开发客户与其他候选.xlsx",on_click="ignore")
        return
    country=st.selectbox("企业国家",["全部",*sorted({r["country"] for r in rows})],key="export_country")
    selected=[r for r in rows if country=="全部" or r["country"]==country]
    names={r["pair"]:r["name"] for r in selected}
    choices=st.multiselect("导出企业",list(names),default=list(names),format_func=names.get,key=f"export/{supplier}/{country}")
    cohort=set(choices)
    snapshot=digest([supplier,country,choices,biz.profile(ws,supplier)[0],[r for r in selected if r["pair"] in cohort]])
    if st.button("生成 Excel 名单",type="primary",disabled=not choices):
        path=biz.workbook(ws,supplier,choices)
        st.session_state.export_file=(snapshot,path)
    f=st.session_state.get("export_file")
    if f and f[0]==snapshot:
        st.download_button("下载开发名单.xlsx",f[1].read_bytes(),file_name="客户开发名单.xlsx",key=f[1].stem,on_click="ignore",
                           mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")

def main():
    from database_safety import configured_root, testing
    from streamlit.runtime.scriptrunner import get_script_run_ctx
    ctx=get_script_run_ctx()
    test=testing() or (ctx is not None and ctx.session_id=="test session id")
    ws=workspace(configured_root() if test else None)
    tasks.recover(ws)
    companies=biz.suppliers(ws)
    st.sidebar.title("外贸工作台")
    initial=st.query_params.get("supplier")
    supplier=st.sidebar.selectbox("当前供应商",companies,index=companies.index(initial) if initial in companies else 0,key="current_supplier")
    if not supplier:
        st.info("尚无供应商档案。")
        return
    if "lead_jump" in st.session_state:
        st.session_state["navigation"]="潜客管理"
        st.session_state["lead/"+supplier]=st.session_state.pop("lead_jump")
    if "jump" in st.session_state:
        st.session_state["navigation"]="邮件审核"
        st.session_state["mail_pick/"+supplier]=st.session_state.pop("jump")
    if "navigation" not in st.session_state and st.query_params.get("page") in PAGES:
        st.session_state.navigation=st.query_params["page"]
    page=st.sidebar.radio("业务导航",PAGES,key="navigation")
    if st.query_params.get("page")!=page or st.query_params.get("supplier")!=supplier:
        st.query_params.from_dict(dict(page=page,supplier=supplier))
    st.sidebar.caption("本机单用户　·　"+("验收副本" if test else "独立工作区"))
    running=[r for r in tasks.history(ws,supplier) if r["state"]=="running"]
    st.caption(supplier.upper()+"　 /　"+("任务执行中" if running else "工作区就绪"))
    st.title(page)
    if running:
        running_status(ws,supplier,{r["id"] for r in running})
    if page=="供应商档案":supplier_page(ws,supplier)
    elif page=="潜客搜索":search_page(ws,supplier)
    else:
        rows=biz.prospects(ws,supplier)
        if page=="工作台":home(ws,supplier,rows,companies)
        elif page=="潜客管理":leads_page(ws,supplier,rows)
        elif page=="邮件审核":mails_page(ws,supplier,rows)
        else:exports_page(ws,supplier,rows)

try:
    main()
except Exception as exc:
    st.error(tasks.safe_error(exc))
