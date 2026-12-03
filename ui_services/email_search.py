"""Bounded discovery with one durable budget per supplier search intent."""
from urllib.parse import urlsplit
import candidate_priority
import campaigns
import json
from collections import defaultdict

import contacts
import discover
import llm
import prospects
import screening
import search
from market_rules import legal_terms
from facts import FactBatch
from outreach_store import BudgetStop, bind_batch, budget_view, reserve, settle
from schemas import ResearchContext
from uuid import NAMESPACE_URL, uuid5
from .tasks import _lock
from sources import SearchHit, digest, utc_now


METRIC_LABELS={"checked_domains":"已检查域名","distinct_candidate_entities":"已知主体去重后的候选","related_entities":"初筛相关",
        "channel_lookup_started":"启动官网查找","business_pages_read":"读到业务页的企业","identified_entities":"核实主体",
        "official_email_entities":"官网邮箱企业","distinct_official_email_addresses":"不同官网邮箱","email_evidence_records":"原始邮箱证据",
        "email_contactable_prospects":"邮件开发达标","email_purpose_needs_review":"邮箱用途待核","form_only_entities":"仅表单",
        "email_and_form_entities":"邮箱与表单并存","no_email_found_entities":"完整查找后无邮箱","identity_not_checked_entities":"身份尚未检查",
        "identity_needs_review_entities":"已查主体待核","technical_failure_entities":"技术失败","lookup_incomplete_entities":"查找未完成",
        "additional_candidates_examined":"额外检查","successful_replacements":"历史成功补位","target_remaining":"目标缺口"}


class Batch:
    def __init__(self,ws,key,task=None):
        self.ws,self.key,self.task=ws,key,task
        with ws.connect() as db:
            self.limits=json.loads(db.execute("SELECT limits FROM outreach_batches WHERE id=?",(key,)).fetchone()[0])

    def start(self,service,operation,**estimate):
        with self.ws.connect(True) as db:
            return reserve(db,self.key,service,operation,owner_task=self.task,**estimate)

    def finish(self,rid,state,**usage):
        with self.ws.connect(True) as db:
            settle(db,rid,state,**usage)

    def saved(self,service,operation):
        with self.ws.connect() as db:
            row=db.execute("SELECT state,response FROM outreach_calls WHERE batch=? AND service=? AND operation=?",
                           (self.key,service,operation)).fetchone()
        if row:
            if row["state"] in ("reserved","unknown_cost"):
                raise BudgetStop("unknown_cost")
            return json.loads(row["response"])

    def hits(self,query,round_no,index,excluded):
        operation=f"{round_no}/{index}"
        saved=self.saved("tavily",operation)
        if saved is not None:
            if saved.get("stop")=="reconciled_without_response":
                return []
            if "stop" in saved:
                raise BudgetStop(saved["stop"])
            return saved["hits"]
        price=self.limits["tavily_usd"]
        rid=self.start("tavily",operation,cost=price,credits=1)
        status=[]
        try:
            hits=search._tavily(query,10,exclude_domains=excluded[:150],timeout=10,on_response=status.append)
        except Exception as exc:
            auth=status and status[-1] in (401,403)
            reason="authorization_failed" if auth else "unknown_cost"
            self.finish(rid,"failed" if auth else "unknown_cost",cost=0 if auth else price,response={"stop":reason,"query":query,"http_status":status[-1] if status else None,"error":type(exc).__name__})
            raise BudgetStop(reason) from None
        self.finish(rid,"settled",response={"hits":hits,"query":query,"excluded_domains":excluded[:150],"observed_at":utc_now()})
        return hits

    def screen(self,ctx,candidate):
        domain=candidate["domain"]
        inputs,listing=screening.prepare([candidate],ctx)
        prompt=discover.scenario_prompt(ctx)+"\n"+listing
        schema=FactBatch.model_json_schema()
        input_bound=len((screening.SYSTEM+prompt+json.dumps(llm._inline_refs(schema))).encode())+1024
        output=screening.MAX_OUTPUT_TOKENS
        if input_bound>screening.MAX_BATCH_INPUT_BYTES:
            return None,"input_too_large"
        for attempt in range(2):
            op=f"{domain}/{attempt}"
            saved=self.saved("screen",op)
            if saved is None and not inputs[domain][1] and all(not (h.title or h.snippet) for h in candidate["search_hits"]):
                saved={"data":{"items":[{"domain":domain,"claims":[]}]}}
            if saved is None:
                price=(input_bound*self.limits["input_per_million"]+output*self.limits["output_per_million"])/1e6
                rid=self.start("screen",op,tokens=input_bound+output,cost=price)
                try:
                    answer=llm.call_structured(screening.SYSTEM,prompt,"submit_prescreen","提交企业事实",schema,max_tokens=output)
                    saved={"data":answer.data}
                except llm.LLMOutputError as exc:
                    answer=exc
                    try:
                        saved={"data":json.loads(exc.raw_text)}
                    except ValueError:
                        saved={"error":"invalid_json","raw":exc.raw_text}
                except Exception as exc:
                    auth=getattr(exc,"status_code",None) in (401,403)
                    reason="authorization_failed" if auth else "unknown_cost"
                    self.finish(rid,"failed" if auth else "unknown_cost",tokens=0 if auth else None,
                                cost=0 if auth else None,response={"stop":reason,"error":type(exc).__name__})
                    raise BudgetStop(reason) from None
                if answer.input_tokens is None or answer.output_tokens is None:
                    self.finish(rid,"unknown_cost",response=saved)
                    raise BudgetStop("unknown_cost")
                self.finish(rid,"settled",response=saved,tokens=answer.input_tokens+answer.output_tokens,
                            cost=(answer.input_tokens*self.limits["input_per_million"]+
                                  answer.output_tokens*self.limits["output_per_million"])/1e6)
            if saved.get("stop")=="reconciled_without_response":
                return None,"reconciled_without_response"
            if "stop" in saved:
                raise BudgetStop(saved["stop"])
            data=saved.get("data")
            if isinstance(data,dict) and isinstance(data.get("items"),list):
                coverage=screening.interpret(ctx,[candidate],inputs,data["items"])
                if candidate["prescreen_status"]=="ok" and not any(coverage.values()):
                    sources,spans=inputs[domain]
                    artifact=dict(hits=[h.model_dump() for h in candidate["search_hits"]],
                        sources=[s.model_dump() for s in sources],fragments=[s.model_dump() for s in spans],outcome=candidate)
                    return prospects.observation(ctx,domain,artifact),None
        return None,candidate.get("prescreen_reason","invalid_output")


class HttpMeter:
    def __init__(self,batch,domain):
        self.batch,self.domain=batch,domain
        self.index=0
        self.history=defaultdict(list)
        with batch.ws.connect() as db:
            for row in db.execute("SELECT operation FROM outreach_calls WHERE batch=? AND service='http' AND instr(operation,?)=1 ORDER BY id",
                                  (batch.key,domain+"/")):
                _,index,url=row[0].split("/",2)
                if index.isdigit():
                    self.index=max(self.index,int(index))
                    self.history[url].append(row[0])

    def previously_verified(self,entity):
        with self.batch.ws.connect() as db:
            campaign=campaigns.campaign(db,self.batch.key)
            if campaign and entity in {d["entity_id"] for d in json.loads(campaign["baseline"])}:
                return True
            return db.execute("SELECT domain FROM campaign_verifications WHERE batch=? AND entity=? AND domain<>?",
                              (self.batch.key,entity,self.domain)).fetchone() is not None

    def replay(self,url):
        if not self.history[url]:
            return None
        saved=self.batch.saved("http",self.history[url].pop(0))
        if saved and saved.get("stop")=="reconciled_without_response":
            return dict(event=dict(url=url,error="reconciled_without_response"),error="reconciled_without_response")
        return saved

    def start(self,url):
        self.index+=1
        return self.batch.start("http",f"{self.domain}/{self.index}/{url}")

    def finish(self,rid,event):
        self.batch.finish(rid,"settled",response=event)


def examine(batch,ctx,domain,hits,scene,scope):
    ws=batch.ws
    lead=digest([ctx.supplier_id,domain])
    pair=(lead,scene)
    with ws.connect() as db:
        if db.execute("SELECT 1 FROM scenarios WHERE prospect_id=? AND id=?",pair).fetchone():
            entry=contacts.scenario_row(db,*pair)
            same_role=any(o["tier"] in ("A","B") and o.get("profile",{}).get("target_customer_types")==ctx.target_customer_types
                          for o in entry["observations"])
            if entry["contact_restricted"] or same_role and entry["email_contactable_prospect"]:
                return lead,dict(skipped=True,reused_emails=entry["official_business_emails"] if entry["email_contactable_prospect"] else [])
    obs,error=batch.screen(ctx,dict(domain=domain,search_hits=hits,title=hits[0].title,snippet=hits[0].snippet))
    if error:
        return lead,dict(technical=True,error=error)
    homepage="https://"+urlsplit(hits[0].url).hostname+"/"
    obs.update(context=ctx.model_dump(),run_id=batch.key)
    snapshot=dict(schema_version=1,prospects=[dict(supplier_id=ctx.supplier_id,domain=domain,homepage=homepage,
        prospect_id=lead,scenarios={scene:dict(**scope,observations={batch.key:obs})})])
    with ws.connect(True) as db:
        db.execute("BEGIN IMMEDIATE")
        new=not db.execute("SELECT 1 FROM prospects WHERE id=?",(lead,)).fetchone()
        contacts.import_snapshot(db,snapshot)
        if new:
            db.execute("INSERT INTO ui_added VALUES(?,?)",(lead,utc_now()))
        entry=contacts.scenario_row(db,*pair)
        reason=obs["development"]["reason"]
        review=candidate_priority.pending_for_task(db,batch.task,domain)
        if not review:
            review=db.execute("""SELECT q.* FROM campaign_verifications v JOIN targeted_verification q
                ON q.batch=v.source_batch AND q.domain=v.domain WHERE v.batch=? AND v.domain=?
                AND v.state IN ('running','incomplete')""",(batch.key,domain)).fetchone()
        if not review and entry["tier"]=="C" and not entry["contact_restricted"]:
            best=max(hits,key=lambda h:candidate_priority.signals(h,ctx)["score"])
            candidate_priority.record_review(db,batch.key,ctx,domain,best,reason)
            review=candidate_priority.pending_for_task(db,batch.task,domain)
        targeted=bool(review and not all(candidate_priority.signals(h,ctx)["excluded"] for h in hits) and entry["tier"]=="C")
        if targeted:
            entity=campaigns.known_entity(db,ctx,domain)
            prior=db.execute("""SELECT * FROM campaign_verifications WHERE batch=? AND (domain=? OR entity=?)
                ORDER BY domain=? DESC LIMIT 1""",(batch.key,domain,entity,domain)).fetchone()
            if prior and (prior["domain"]!=domain or prior["state"] not in ("running","incomplete")):
                return lead,dict(skipped=True,verification_state=prior["state"])
            db.execute("INSERT OR IGNORE INTO campaign_verifications VALUES(?,?,?,'running',?,NULL,?)",
                       (batch.key,domain,entity,reason,review["batch"]))
    if entry["contact_restricted"] or entry["preparation"] not in contacts.FINDABLE and not targeted:
        return lead,dict(skipped=True)
    with ws.connect(True) as db:
        report=contacts.collect_for_scenario(db,*pair,pages=batch.limits["pages"],requests=batch.limits["http_per_site"],
                                             request_meter=HttpMeter(batch,domain), task=batch.task,homepage=homepage,targeted=targeted,
                                             markets=[h.target_market for h in hits if h.target_market] or ctx.target_markets)
        if review:
            state="incomplete"
            verification_reason=reason
            alias=report.get("previously_verified_entity")
            if alias:
                state="already_verified"
                verification_reason=alias
            elif targeted and report["lookup_state"]=="completed":
                verified=dict(obs,run_id=batch.key+"/official",sources=[*obs["sources"],*report["verification_sources"]])
                snapshot["prospects"][0]["scenarios"][scene]["observations"]={verified["run_id"]:verified}
                contacts.import_snapshot(db,snapshot)
                assessed=contacts.scenario_row(db,*pair)
                decision=next(x for x in assessed["observations"] if x["run_id"]==verified["run_id"])
                verification_reason=decision["reason"]
                if decision["directory_sources"]:
                    state="excluded"
                    verification_reason="listed_companies_not_site_buyer"
                elif assessed["tier"] in ("A","B"):
                    state="upgraded"
                else:
                    state="excluded" if assessed["tier"]=="D" else "verified_not_upgraded"
            elif not targeted and report["lookup_state"]=="completed":
                state="verified"
            db.execute("""UPDATE campaign_verifications SET entity=?,state=?,reason=?,run=?
                WHERE batch=? AND domain=?""",(None if alias else campaigns.known_entity(db,ctx,domain),state,verification_reason,
                                                report.get("run_id"),batch.key,domain))
            db.execute("INSERT OR IGNORE INTO verification_events VALUES(?,?,?,?,?,?)",
                       (review["batch"],domain,batch.key,report.get("run_id"),state,utc_now()))
            db.execute("UPDATE targeted_verification SET state=? WHERE batch=? AND domain=? AND state IN ('pending','incomplete')",
                       (state,review["batch"],domain))
    stop=next((e["stop_reason"] for e in report["errors"] if e.get("stop_reason")),None)
    return lead,dict(lookup=report["lookup_state"],verification_source=review["batch"] if review else None,verification_state=state if review else None,technical=report["lookup_state"] in ("technical_failure","unknown"),
                     stop_reason=stop,errors=report["errors"])



def summary(db,batch,n):
    metrics=defaultdict(set)
    cases=[]
    deliveries=[]
    others={}
    diagnostics=[]
    evidence_keys=set()
    addresses=set()
    pending_purpose=set()
    stored=db.execute("SELECT result FROM outreach_batches WHERE id=?",(batch,)).fetchone()
    original=json.loads(stored[0] or "{}")
    original_deliveries=set(original.get("qualified_entity_ids",[]))
    campaign=campaigns.campaign(db,batch)
    baseline=campaigns.carried(db,campaign) if campaign else []
    initial_gap=campaign["initial_remaining"] if campaign else n
    first_entities=set()
    replacements=set()
    skipped=0
    for row in db.execute("SELECT * FROM outreach_candidates WHERE batch=? ORDER BY rowid",(batch,)):
        case=dict(domain=row["domain"],**json.loads(row["result"]))
        cases.append(case)
        pair=(row["lead"],row["scene"])
        exists=db.execute("SELECT 1 FROM scenarios WHERE prospect_id=? AND id=?",pair).fetchone()
        entry=contacts.scenario_row(db,*pair) if exists else {}
        entity=entry.get("entity_id")
        subject=entity or row["domain"]
        attempt=db.execute("""SELECT a.state,a.detail,a.started,a.finished FROM lookup_attempts a JOIN outreach_tasks t ON t.task=a.task
            WHERE t.batch=? AND a.lead=? AND a.scene=? ORDER BY a.id DESC LIMIT 1""",(batch,*pair)).fetchone()
        lookup=attempt["state"] if attempt else case.get("lookup","not_checked")
        technical=bool(case.get("technical") or lookup in ("technical_failure","unknown"))
        if attempt:
            metrics["channel_lookup_started"].add(subject)
        if technical:
            metrics["technical_failure_entities"].add(subject)
        if case.get("skipped"):
            skipped+=1
        if technical or case.get("skipped") or lookup=="incomplete":
            diagnostics.append(case)
        if not exists:
            metrics["distinct_candidate_entities"].add(subject)
            continue
        run_id=json.loads(attempt["detail"]).get("run_id") if attempt else None
        # A previously qualified lead can be reused without a new HTTP call.
        cached=not attempt and case.get("skipped") and (case.get("reused_emails") or
               any(d["domain"]==row["domain"] for d in original.get("deliveries",[])))
        run_ids=([run_id] if run_id else [r[0] for r in db.execute(
            "SELECT id FROM channel_runs WHERE prospect_id=? AND scenario_id=?",pair)] if cached else [])
        raw=[]
        kinds=set()
        visits=[]
        for rid in run_ids:
            raw.extend(db.execute("SELECT * FROM assessed_emails WHERE run=?",(rid,)))
            kinds.update(r[0] for r in db.execute("SELECT kind FROM channel_sources WHERE run_id=?",(rid,)))
            details=json.loads(db.execute("SELECT details FROM channel_runs WHERE id=?",(rid,)).fetchone()[0])
            visits.extend(details.get("visits",[]))
            requests=details.get("requests",[])
            if attempt and not visits and requests:
                last=requests[-1]
                failed_robots=(last.get("stage")=="robots" or urlsplit(last["url"]).path=="/robots.txt") and (
                    last.get("error") or last.get("status") not in (200,404,410))
                if failed_robots:
                    case["recorded_lookup_state"]=attempt["state"]
                    case["failed_request"]=dict(stage="robots",url=last["url"],error=last.get("reason") or last.get("error"),status=last.get("status"))
                    lookup="incomplete"
                    if not technical:
                        technical=True
                        case["technical"]=True
                        metrics["technical_failure_entities"].add(subject)
        urls={v["final_url"] for v in visits}
        identity_sources=[source for source in entry["identity_sources"] if source["entity_id"]==entity and
                          (cached or attempt and source["url"] in urls and attempt["started"]<=source["observed"]<=(attempt["finished"] or ""))]
        if not identity_sources:
            entity=None
        subject=entity or row["domain"]
        metrics["distinct_candidate_entities"].add(subject)
        if visits and attempt:
            metrics["business_pages_read"].add(subject)
        if lookup=="incomplete":
            metrics["lookup_incomplete_entities"].add(subject)
        if entity:
            metrics["identified_entities"].add(subject)
        elif not technical and not attempt:
            metrics["identity_not_checked_entities"].add(subject)
        elif visits:
            metrics["identity_needs_review_entities"].add(subject)
        tier=next((o["tier"] for o in entry["observations"] if o["run_id"]==batch),entry["tier"])
        checked=db.execute("SELECT result FROM readiness WHERE prospect_id=? AND scenario_id=? AND run_id=?",(*pair,batch+"/official")).fetchone()
        if checked:
            tier=json.loads(checked[0])["tier"]
        if tier in ("A","B"):
            metrics["related_entities"].add(subject)
        for e in raw:
            evidence_keys.add((e["run"],e["email"],e["final_url"],e["source_type"],e["raw_evidence_snippet"]))
            if entity and e["entity_id"]==entity and e["official_email_found"]:
                metrics["official_email_entities"].add(subject)
                addresses.add(e["email"])
                if e["email_purpose"]=="needs_review":
                    pending_purpose.add((subject,e["email"]))
        if raw:
            metrics["raw"].add(subject)
        if "contact_form" in kinds:
            metrics["forms"].add(subject)
        # A completed read of a legal/contact page, an identified footer or a form
        # supplies coverage. A 200 homepage with no identifiable contact section does not.
        covered=bool("contact_form" in kinds or "contact_page" in kinds or any(
            v.get("operator_sources") or any(k in v["final_url"].lower() for k in (*legal_terms(entry["scope"]["target_markets"]), "kontakt", "contact"))
            for v in visits))
        if lookup=="completed" and visits and covered:
            metrics["covered"].add(subject)
        eligible_emails=sorted(set(entry["official_business_emails"]) & {e["email"] for e in raw
                               if e["verification_status"]=="official_business" and e["entity_id"]==entity})
        if cached:
            historical=case.get("reused_emails",next((d["emails"] for d in original.get("deliveries",[]) if d["domain"]==row["domain"]),[]))
            eligible_emails=sorted(set(eligible_emails)&set(historical))
        eligible=bool(entity and tier in ("A","B") and entry["email_contactable_prospect"] and eligible_emails and not technical and case.get("verification_state")!="excluded")
        case.update(entity_id=entity,pair=list(pair),qualified=eligible,tier=tier,
                    lookup_state=lookup,evidence_run_ids=run_ids,raw_email_count=len({e["email"] for e in raw}))
        if eligible:
            if entity in metrics["email_contactable_prospects"]:
                skipped+=1
                diagnostics.append(dict(case,detail="同一经营主体已计入"))
            else:
                deliveries.append(dict(entity_id=entity,entity_name=entry["entity_name"],domain=entry["domain"],
                    homepage=entry["homepage"],identity_source_url=identity_sources[0]["url"],
                    prospect_id=pair[0],scenario_id=pair[1],emails=eligible_emails,evidence_run_ids=run_ids))
            metrics["email_contactable_prospects"].add(entity)
            if len(cases)<=initial_gap:
                first_entities.add(entity)
            elif not original or entity in original_deliveries:
                replacements.add(entity)
        elif (tier in ("A","B") or case.get("verification_state")=="verified_not_upgraded") and not technical:
            reason=("存在联系限制" if entry["contact_restricted"] else "发现邮箱，归属或用途待核" if raw
                    else "官网检查未完成" if lookup=="incomplete" else "经营主体待核实" if not entity
                    else "只有联系表单" if "contact_form" in kinds else "已查页面无公开业务邮箱" if covered
                    else "官网渠道待核")
            if case.get("verification_state")=="verified_not_upgraded":
                reason="已检查官网，产品或经营角色证据仍不足"
            others.setdefault(subject,dict(pair=list(pair),domain=case["domain"],name=entry["entity_name"] or case["domain"],reason=reason))
    for d in baseline:
        subject=d["entity_id"]
        for key in ("identified_entities","related_entities","official_email_entities","raw"):
            metrics[key].add(subject)
        for rid in d["evidence_run_ids"]:
            for e in db.execute("SELECT * FROM assessed_emails WHERE run=? AND entity_id=?",(rid,subject)):
                evidence_keys.add((rid,e["email"],e["final_url"],e["source_type"],e["raw_evidence_snippet"]))
                if e["official_email_found"]:
                    addresses.add(e["email"])
                    if e["email_purpose"]=="needs_review":
                        pending_purpose.add((subject,e["email"]))
            if db.execute("SELECT 1 FROM channel_sources WHERE run_id=? AND kind='contact_form'",(rid,)).fetchone():
                metrics["forms"].add(subject)
    qualified=metrics["email_contactable_prospects"]
    counts={key:len(metrics[key]) for key in ("distinct_candidate_entities","identified_entities","related_entities",
        "channel_lookup_started","business_pages_read","official_email_entities","email_contactable_prospects",
        "lookup_incomplete_entities","identity_not_checked_entities","identity_needs_review_entities","technical_failure_entities")}
    counts.update(checked_domains=len(cases),distinct_official_email_addresses=len(addresses),email_evidence_records=len(evidence_keys),
        email_purpose_needs_review=len(pending_purpose),form_only_entities=len((metrics["forms"] & metrics["covered"])
        -metrics["raw"]-metrics["lookup_incomplete_entities"]-metrics["technical_failure_entities"]),
        email_and_form_entities=len(metrics["forms"] & metrics["official_email_entities"]),no_email_found_entities=len(metrics["covered"]-metrics["raw"]
        -metrics["lookup_incomplete_entities"]-metrics["technical_failure_entities"]),additional_candidates_examined=max(0,len(cases)-initial_gap),
        successful_replacements=len(replacements-first_entities),target_remaining=max(0,n-len(qualified)))
    report=dict(**counts,budget=budget_view(db,batch),batch_id=batch,target_email_prospects=n,deliveries=deliveries,
                qualified_entity_ids=sorted(qualified),others=[v for k,v in others.items() if k not in qualified],
                candidates=cases,diagnostics=diagnostics,skipped_count=skipped,stop_reason=original.get("stop_reason"))
    aliases=dict(qualified_count="email_contactable_prospects",remaining="target_remaining",related_count="related_entities",
                 checked_count="distinct_candidate_entities",identified_count="identified_entities",public_email_count="official_email_entities",
                 form_only_count="form_only_entities",no_email_count="no_email_found_entities",identity_unresolved_count="identity_needs_review_entities",
                 technical_failure_count="technical_failure_entities",backfill_count="additional_candidates_examined")
    report.update({alias:counts[key] for alias,key in aliases.items()})
    cases_by_domain={case["domain"]:case for case in report["candidates"]}
    latest_screen={}
    for record in db.execute("""SELECT operation,response FROM outreach_calls WHERE batch=? AND service='screen'
            AND state='settled' ORDER BY id""",(batch,)):
        domain,attempt=record["operation"].rsplit("/",1)
        latest_screen[domain]=(attempt,record["response"])
    for domain,(attempt,response) in latest_screen.items():
        case=cases_by_domain.get(domain)
        if not case or not case.get("pair") or case.get("technical") or case.get("skipped"):
            continue
        payload=json.loads(response or "{}").get("data")
        items=payload.get("items",[]) if isinstance(payload,dict) else []
        if len(items)==1 and isinstance(items[0],dict) and items[0].get("claims") and items[0].get("domain")!=domain:
            diagnostics.append(dict(domain=domain,detail="证据唯一匹配，已恢复候选身份"))
        if attempt=="1":
            diagnostics.append(dict(domain=domain,detail="初筛重试成功"))
    report["calls"]=[dict(r) for r in db.execute("SELECT service,state,count(*) AS calls,sum(cost) AS cost FROM outreach_calls WHERE batch=? GROUP BY service,state",(batch,))]
    if campaign:
        report["waves"]=[dict(wave=row["wave"],queries=[q["query"] for q in json.loads(row["plan"])],
                              basis=json.loads(row["basis"])) for row in db.execute(
            "SELECT wave,plan,basis FROM campaign_waves WHERE batch=? ORDER BY wave",(batch,))]
        report["verification_records"]=[dict(r) for r in db.execute(
            "SELECT domain,entity,state,reason,run FROM campaign_verifications WHERE batch=? ORDER BY rowid",(batch,))]
    if campaign and batch==candidate_priority.AUDITED_BATCH:
        task=db.execute("SELECT state,result FROM ui_tasks WHERE id=?",(batch,)).fetchone()
        saved=json.loads(task["result"] or "{}") if task else {}
        report["stop_reason"]=saved.get("stop_reason") if task and task["state"]!="running" and saved else None
    return campaigns.merge(campaign,baseline,report)


def prepare_campaign(ws,task,ctx,plan,n,role,*,limits=None,new_after=None,new_goal=False):
    scope=dict(product_id=ctx.product.product_id,mode=ctx.mode,target_markets=contacts.market_scope(ctx.target_markets))
    intent=[scope,role]
    if new_goal:
        intent.append(task)
    baseline=[]
    parent=None
    with ws.connect(True) as db:
        db.execute("BEGIN IMMEDIATE")
        if new_after:
            previous=db.execute("SELECT * FROM outreach_batches WHERE supplier=? AND id=?",(ctx.supplier_id,new_after)).fetchone()
            if not previous:
                raise ValueError("找不到同一供应商的原批次")
            source=campaigns.campaign(db,new_after)
            if source and source["parent"]:
                new_after=source["parent"]
                previous=db.execute("SELECT * FROM outreach_batches WHERE id=?",(new_after,)).fetchone()
            if not previous["result"] and not source:
                raise ValueError("上一批次尚未结束，请先核对任务。")
            prior_ctx=ResearchContext.model_validate_json(db.execute("SELECT context FROM outreach_criteria WHERE batch=?",(new_after,)).fetchone()[0])
            if n!=previous["target"] or candidate_priority.scope_key(ctx)!=candidate_priority.scope_key(prior_ctx):
                raise ValueError("续搜必须保留原目标、产品、市场和客户类型")
            unfinished=not previous["result"] or json.loads(previous["result"]).get("remaining",0)>0
            linked=db.execute("SELECT batch FROM search_campaigns WHERE parent=?",(new_after,)).fetchone()
            reuse=linked[0] if linked else new_after if source and unfinished else None
            if reuse:
                owner=db.execute("SELECT batch FROM outreach_tasks WHERE task=?",(task,)).fetchone()
                if owner and owner[0]!=reuse:
                    raise ValueError("任务已关联其他搜索批次")
                db.execute("INSERT OR IGNORE INTO outreach_tasks VALUES(?,?)",(task,reuse))
                return reuse
            intent.append(new_after)
            if unfinished:
                parent=new_after
                if parent==candidate_priority.AUDITED_BATCH and not db.execute("""SELECT 1 FROM mailbox_assessments a JOIN
                        lookup_attempts l ON json_extract(l.detail,'$.run_id')=a.run WHERE l.task=?""",(parent,)).fetchone():
                    campaigns.reassess_saved_pages(db,parent)
                baseline=summary(db,parent,n)["deliveries"]
        from outreach_store import limits_for
        config=limits_for(n)
        config.update(limits or {})
        if parent:
            prior_limits=json.loads(previous["limits"])
            for name in ("usd","http","models","tokens","tavily","credits","pages","http_per_site"):
                config[name]=min(config[name],prior_limits[name])
        gap=max(0,n-len(baseline))
        config["per_wave_candidate_cap"]=min(config["per_wave_candidate_cap"],3*gap)
        config["total_candidate_cap"]=min(config["total_candidate_cap"],config["candidates"],
                                          config["per_wave_candidate_cap"]*(1+config["expansions"]))
        config["candidates"]=config["total_candidate_cap"]
        intent.extend([digest(ctx.model_dump()), digest([q.model_dump() for q in plan]), config])
        key=bind_batch(db,task,ctx.supplier_id,intent,n,config,commit=False)
        if not db.execute("SELECT 1 FROM outreach_criteria WHERE batch=?",(key,)).fetchone():
            db.execute("INSERT INTO ranked_batches VALUES(?)",(key,))
            db.execute("INSERT INTO outreach_criteria VALUES(?,?,?)",(key,ctx.model_dump_json(),json.dumps([q.model_dump() for q in plan])))
            campaigns.start(db,key,parent,n,baseline,config)
            if parent:
                candidate_priority.ranked_pool(db,key,ctx,{},0,set())
        return key


def run(ws,task,ctx,plan,n,role,update,*,limits=None,new_after=None,new_goal=False):
    key=prepare_campaign(ws,task,ctx,plan,n,role,limits=limits,new_after=new_after,new_goal=new_goal)
    return run_saved(ws,task,key,update)


def run_saved(ws,task,key,update,*,resume=False):
    with ws.connect() as db:
        saved=db.execute("SELECT context,plan FROM outreach_criteria WHERE batch=?",(key,)).fetchone()
        ctx=ResearchContext.model_validate_json(saved[0])
        plan=[discover.Query.model_validate(q) for q in json.loads(saved[1])]
        scope=dict(product_id=ctx.product.product_id,mode=ctx.mode,target_markets=contacts.market_scope(ctx.target_markets))
        scene=digest(scope)
        n,previous=db.execute("SELECT target,result FROM outreach_batches WHERE id=?",(key,)).fetchone()
        historical=key==candidate_priority.AUDITED_BATCH
        if historical:
            current=db.execute("SELECT result FROM ui_tasks WHERE id=?",(task,)).fetchone()
            previous=current[0] if current and campaigns.campaign(db,key) else None
        pending=db.execute("""SELECT 1 FROM outreach_calls c JOIN outreach_batches b ON b.id=c.batch
            WHERE b.supplier=? AND c.state IN ('unknown_cost','reserved')""",(ctx.supplier_id,)).fetchone()
        if pending:
            return dict(summary(db,key,n),stop_reason="unknown_cost",task_status="paused")
        snapshot=json.loads(previous or "null") or {}
        if historical and snapshot.get("campaign_id")!=key:
            snapshot={}
        resumable=snapshot.get("task_status") in ("paused","interrupted") or (
            resume and snapshot.get("task_status") in ("incomplete","needs_review"))
        if snapshot.get("stop_reason") and not resumable:
            result=dict(summary(db,key,n),stop_reason=snapshot["stop_reason"],task_status=snapshot.get("task_status","incomplete"))
            if result["remaining"] and result["stop_reason"]=="target_reached":
                result.update(stop_reason="qualification_changed",task_status="incomplete")
            return result
    lock=_lock(ws,str(uuid5(NAMESPACE_URL,"outreach-batch/"+key)))
    if lock is None:
        with ws.connect() as db:
            return dict(summary(db,key,n),stop_reason="batch_in_progress",task_status="paused")
    with lock:
        if historical:
            with ws.connect(True) as db:
                db.execute("BEGIN IMMEDIATE")
                if not campaigns.campaign(db,key):
                    campaigns.reassess_saved_pages(db,key)
                    baseline=summary(db,key,n)["deliveries"]
                    from outreach_store import limits_for
                    campaigns.start(db,key,None,n,baseline,limits_for(n))
                    db.execute("INSERT OR IGNORE INTO ranked_batches VALUES(?)",(key,))
        return execute(ws,task,key,ctx,plan,n,scene,scope,update)


def execute(ws,task,key,ctx,plan,n,scene,scope,update):
    batch=Batch(ws,key,task)
    reason="expansion_limit"
    try:
        with ws.connect() as db:
            existing=summary(db,key,n)
            if not existing["remaining"]:
                raise BudgetStop("target_reached")
        from .wave_plan import for_wave
        with ws.connect(True) as db:
            record=campaigns.campaign(db,key)
            if not record:
                # Resume a pre-campaign interrupted job with its original ceiling.
                legacy=dict(batch.limits,per_wave_candidate_cap=batch.limits["candidates"],total_candidate_cap=batch.limits["candidates"])
                campaigns.start(db,key,None,n,[],legacy)
                for row in db.execute("SELECT domain,result FROM outreach_candidates WHERE batch=?",(key,)):
                    db.execute("INSERT OR IGNORE INTO campaign_slots VALUES(?,?,?,'[]')",(key,row["domain"],json.loads(row["result"]).get("round",0)))
                record=campaigns.campaign(db,key)
        for wave in range(record["expansion_rounds_used"],1+batch.limits["expansions"]):
            with ws.connect(True) as db:
                queries=for_wave(db,key,wave,ctx,plan,existing)
            index=0
            while True:
                with ws.connect(True) as db:
                    db.execute("BEGIN IMMEDIATE")
                    seen={r[0] for r in db.execute("""SELECT domain FROM outreach_candidates WHERE batch=?
                        AND coalesce(json_extract(result,'$.error'),'')!='unknown_cost'
                        AND coalesce(json_extract(result,'$.stop_reason'),'') IN ('','site_http_limit','site_page_limit')""",(key,))}
                    claimed=db.execute("""SELECT domain,hits FROM campaign_slots s WHERE batch=? AND wave=?
                        AND NOT EXISTS(SELECT 1 FROM campaign_aliases a WHERE a.batch=s.batch AND a.domain=s.domain)
                        ORDER BY rowid""",(key,wave)).fetchall()
                    active=next((s for s in claimed if s["domain"] not in seen),None)
                    if active:
                        domain=active["domain"]
                        hits=[SearchHit.model_validate(h) for h in json.loads(active["hits"])]
                    else:
                        total=db.execute("SELECT count(*) FROM campaign_slots s WHERE batch=? AND NOT EXISTS(SELECT 1 FROM campaign_aliases a WHERE a.batch=s.batch AND a.domain=s.domain)",(key,)).fetchone()[0]
                        if total>=record["total_candidate_cap"]:
                            raise BudgetStop("candidate_limit")
                        if len(claimed)>=record["per_wave_candidate_cap"]:
                            break
                        pool=campaigns.backlog(db,key,wave,seen)
                        order=candidate_priority.ranked_pool(db,key,ctx,pool,wave,seen)
                        domain=next((d for d in order if campaigns.admit(db,record,d,wave,pool[d],ctx)),None)
                        hits=pool.get(domain,[])
                if domain is None:
                    if index>=len(queries):
                        break
                    q=queries[index]
                    update(q.query)
                    found=batch.hits(q.query,wave,index,sorted(seen))
                    index+=1
                    pool={}
                    with ws.connect(True) as db:
                        for rank,raw in enumerate(found,1):
                            try:
                                hit=SearchHit(**raw,query=q.query,target_market=q.target_market,query_index=index,
                                              rank=rank,observed_at=utc_now())
                                d=discover.domain_of(hit.url or "")
                            except (TypeError,ValueError):
                                continue  # Original response remains in the query ledger.
                            if d and not discover.is_blocked(d):
                                if d not in seen:
                                    pool.setdefault(d,[]).append(hit)
                                referral=candidate_priority.directory_referral(db,key,wave,ctx,hit)
                                if referral and referral[0] not in seen:
                                    pool.setdefault(referral[0],[]).append(referral[1])
                        candidate_priority.ranked_pool(db,key,ctx,pool,wave,seen)
                    continue
                try:
                    lead,result=examine(batch,ctx,domain,hits,scene,scope)
                except BudgetStop as stop:
                    if str(stop) in ("unknown_cost","authorization_failed"):
                        with ws.connect(True) as db:
                            db.execute("INSERT OR IGNORE INTO outreach_candidates VALUES(?,?,?,?,?)",
                                (key,domain,digest([ctx.supplier_id,domain]),scene,json.dumps(dict(technical=True,error=str(stop),round=wave))))
                    raise
                result.update(round=wave,original_search_url=hits[0].url,search_host=urlsplit(hits[0].url).hostname)
                with ws.connect(True) as db:
                    db.execute("""INSERT INTO outreach_candidates VALUES(?,?,?,?,?) ON CONFLICT(batch,domain) DO UPDATE SET
                               lead=excluded.lead,scene=excluded.scene,result=excluded.result""",(key,domain,lead,scene,json.dumps(result)))
                    entity=campaigns.known_entity(db,ctx,domain)
                    if entity and entity in {d["entity_id"] for d in json.loads(record["baseline"])}:
                        db.execute("INSERT OR IGNORE INTO campaign_aliases VALUES(?,?,?)",(key,domain,entity))
                    existing=summary(db,key,n)
                    db.execute("UPDATE search_campaigns SET remaining_target=? WHERE batch=?",(existing["remaining"],key))
                if result.get("stop_reason") not in (None,"site_http_limit","site_page_limit"):
                    raise BudgetStop(result["stop_reason"])
                if not existing["remaining"]:
                    raise BudgetStop("target_reached")
        reason="candidates_exhausted"
    except BudgetStop as stop:
        reason=str(stop)
    with ws.connect(True) as db:
        for queued in db.execute("""SELECT p.domain,p.hits FROM search_priorities p WHERE p.batch=? AND NOT EXISTS
                (SELECT 1 FROM campaign_slots c WHERE c.batch=p.batch AND c.domain=p.domain)""",(key,)):
            hits=[SearchHit.model_validate(h) for h in json.loads(queued["hits"])]
            best=max(hits,key=lambda h:candidate_priority.signals(h,ctx)["score"])
            candidate_priority.record_review(db,key,ctx,queued["domain"],best,"未进入本批检查："+reason)
        result=summary(db,key,n)
        state="completed" if not result["remaining"] else "incomplete"
        if reason=="unknown_cost":
            state="paused"
        elif reason=="authorization_failed":
            state="failed"
        result.update(campaign_id=key,stop_reason=reason,task_status=state)
        db.execute("UPDATE search_campaigns SET remaining_target=? WHERE batch=?",(result["remaining"],key))
        if key==candidate_priority.AUDITED_BATCH:
            db.execute("UPDATE ui_tasks SET result=? WHERE id=?",(json.dumps(result),task))
        elif reason!="unknown_cost":
            db.execute("UPDATE outreach_batches SET result=? WHERE id=?",(json.dumps(result),key))
    return result


def discover_leads(ws,supplier,task,country,role,target_email_prospects,update,*,limits=None,new_after=None,new_goal=False,product_id=None):
    count=target_email_prospects
    if count<=0:
        raise ValueError("目标数量必须大于零")
    from .runtime import missing_keys
    missing=missing_keys("search")
    if missing:
        raise ValueError("缺少 Windows 环境变量："+"、".join(missing))
    with ws.connect() as db:
        bound=db.execute("""SELECT batch FROM outreach_tasks JOIN outreach_batches ON id=batch
            WHERE task=? AND supplier=? AND target=?""",(task,supplier,count)).fetchone()
    if bound:
        return run_saved(ws,task,bound[0],update,resume=True)
    from .discovery import context_for
    ctx,plan=context_for(ws,supplier,country,role,product_id)
    query_budget = len(plan) * (1 + (limits or {}).get("expansions", 2))
    limits = {"tavily": query_budget, "credits": query_budget, **(limits or {})}
    return run(ws,task,ctx,plan,count,role,update,limits=limits,new_after=new_after,new_goal=new_goal)


def batch_report(db,supplier,batch):
    """Read the current eligibility and persisted execution record in one snapshot."""
    record=db.execute("SELECT target,result FROM outreach_batches WHERE supplier=? AND id=?",(supplier,batch)).fetchone()
    if not record:
        raise ValueError("找不到该供应商的搜索批次")
    return summary(db,batch,record["target"])


def task_report(ws,supplier,task):
    with ws.connect() as db:
        db.execute("BEGIN")
        row=db.execute("SELECT batch FROM outreach_tasks JOIN outreach_batches ON batch=id WHERE task=? AND supplier=?",(task,supplier)).fetchone()
        if row:
            return batch_report(db,supplier,row[0])


def search_blocked(ws,supplier):
    with ws.connect() as db:
        return bool(db.execute("""SELECT 1 FROM outreach_calls c JOIN outreach_batches b ON b.id=c.batch
            WHERE b.supplier=? AND c.state IN ('reserved','unknown_cost') LIMIT 1""",(supplier,)).fetchone())
