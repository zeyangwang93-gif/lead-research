"""Prioritize evidence collection without changing development readiness."""
import json
import re
from functools import lru_cache
from urllib.parse import urlsplit

from source_roles import directory_listing
from sources import SearchHit, digest

from market_rules import LANGUAGES, MARKETS, RESOURCES, market_ids, role_terms

MODEL = re.compile(r"\b[A-Z]{1,4}[- ]?\d{2,4}[A-Z]?\b")


# Reviewed handoff for the historical batch. These entries never confer eligibility.
review_file = RESOURCES / "historical_review.json"
reviewed_batch = json.loads(review_file.read_text("utf8")) if review_file.is_file() else {}
AUDITED_BATCH = reviewed_batch.get("AUDITED_BATCH")
AUDITED_QUESTIONS = reviewed_batch.get("AUDITED_QUESTIONS", {})


def scope_key(ctx):
    return digest([ctx.product.product_id,ctx.mode,sorted(ctx.target_markets),sorted(ctx.target_customer_types)])


@lru_cache(maxsize=128)
def signal_patterns(languages):
    return {name: re.compile("|".join(LANGUAGES[lang]["signals"][name] for lang in languages), re.I)
            for name in ("sale", "service", "directory", "guide", "no_shipping", "detail", "category")}


def signals(hit,ctx):
    text=hit.title+" "+hit.snippet
    path=urlsplit(hit.url).path
    score=0
    reasons=[]
    product=next((word for word in [*ctx.product.aliases,*ctx.product.keywords,ctx.product.name]
                  if word.casefold() in text.casefold()),"")
    markets = [hit.target_market] if hit.target_market else ctx.target_markets
    words = role_terms(markets, ctx.target_customer_types)
    role = re.search(r"\b(?:" + "|".join(map(re.escape, words)) + r")\b", text, re.I) if words else None
    languages = tuple(dict.fromkeys(MARKETS[code]["language"] for code in market_ids(markets)))
    patterns = signal_patterns(languages) if languages else {}
    sale = patterns["sale"].search(text) if patterns else None
    service = patterns["service"].search(hit.title) if patterns else None
    segments = path.strip("/").split("/")[:-1]
    if product:
        score+=2
        reasons.append("命中产品词 "+product)
    if role:
        score+=3
        reasons.append("经营角色线索 "+role[0])
    if sale:
        score+=2
        reasons.append("销售线索 "+sale[0])
    model=MODEL.search(hit.title)
    if product and model:
        score+=3
        reasons.append("具体产品型号 "+model[0])
    if product and (patterns and any(patterns["detail"].fullmatch(s) for s in segments)
                    or model and sale):
        score+=5
        reasons.append("具体商品详情")
    elif product and patterns and any(patterns["category"].fullmatch(s) for s in segments):
        score+=3
        reasons.append("产品分类页")
    exclusions=[]
    if patterns and patterns["guide"].search(hit.title):
        exclusions.append("选购指南或资讯")
    if directory_listing(hit.title,hit.snippet) or patterns and patterns["directory"].search(hit.title):
        exclusions.append("多企业目录")
    if re.search(r"/(?:trck|eclick|redirect|tracking)/",path,re.I):
        exclusions.append("跟踪链接")
    if service and not (sale or role):
        exclusions.append("仅维修线索")
    market_names = set(markets)
    for code in market_ids(markets):
        market_names.update([MARKETS[code]["name"], *MARKETS[code]["aliases"]])
    if patterns and any(re.search(f"(?:{patterns['no_shipping'].pattern})\\s+{re.escape(m)}\\b", text, re.I)
                        for m in market_names):
        exclusions.append("明确排除目标市场")
    return dict(score=score-10*len(exclusions),reasons=reasons+exclusions,product=product,
                role=role[0] if role else "", service=bool(service), excluded=bool(exclusions))


def record_review(db,batch,ctx,domain,hit,reason,question=None):
    signal=signals(hit,ctx)
    if not signal["product"] and MODEL.search(hit.title):
        from profiles import read_mail_profile
        _,profile=read_mail_profile(db,ctx.supplier_id)
        if profile.catalogue and profile.catalogue.category_id==ctx.product.product_id:
            signal["product"]=next((m.model for m in profile.catalogue.models.values()
                                    if re.search(r"(?<!\w)"+re.escape(m.model)+r"(?!\w)",hit.title,re.I)),"")
    if signal["excluded"] or not (signal["product"] or signal["role"]):
        return
    if question is None:
        question=("核查实际成品经销业务、经营主体及其公开业务邮箱" if signal["service"]
                  else "核查该产品是否由本站经营者销售及官网公开邮箱归属")
    db.execute("""INSERT OR IGNORE INTO targeted_verification(batch,domain,supplier,scope,title,snippet,url,
        product_clue,role_clue,screening_reason,question,priority) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
        (batch,domain,ctx.supplier_id,scope_key(ctx),hit.title,hit.snippet,hit.url,signal["product"],
         signal["role"] or "经营角色待核",reason,question,signal["score"]))


def prepare_previous_queue(db,batch,ctx):
    """Carry the five audited historical leads into the next matching search."""
    from schemas import ResearchContext
    from discover import domain_of,is_blocked
    for previous in db.execute("""SELECT b.id,c.context FROM outreach_batches b JOIN outreach_criteria c ON c.batch=b.id
            WHERE b.id=? AND b.id<>? AND b.supplier=? AND b.result IS NOT NULL""",(AUDITED_BATCH,batch,ctx.supplier_id)):
        if scope_key(ResearchContext.model_validate_json(previous["context"]))!=scope_key(ctx):
            continue
        key=previous["id"]
        if db.execute("SELECT 1 FROM ranked_batches WHERE batch=?",(key,)).fetchone():
            return
        statuses={r["domain"]:json.loads(r["result"] or "{}") for r in db.execute("""SELECT c.domain,r.result
            FROM outreach_candidates c LEFT JOIN readiness r ON r.prospect_id=c.lead AND r.scenario_id=c.scene
            AND r.run_id=c.batch WHERE c.batch=?""",(key,))}
        for row in db.execute("SELECT response FROM outreach_calls WHERE batch=? AND service='tavily' AND state='settled' ORDER BY id",(key,)):
            saved=json.loads(row[0] or "{}")
            for h in saved.get("hits",[]):
                domain=domain_of(h["url"])
                if domain not in AUDITED_QUESTIONS or is_blocked(domain) or domain in statuses and statuses[domain].get("tier")!="C":
                    continue
                hit=SearchHit(**h,observed_at=saved.get("observed_at"),query=saved.get("query"))
                signal=signals(hit,ctx)
                if signal["score"]>=4:
                    question=AUDITED_QUESTIONS[domain]
                    record_review(db,key,ctx,domain,hit,statuses.get(domain,{}).get("reason","上批未进入检查"),question)
        return


def pending_for_task(db,task,domain):
    from schemas import ResearchContext
    batch=db.execute("""SELECT b.id,b.supplier,c.context FROM outreach_tasks t JOIN outreach_batches b ON b.id=t.batch
        JOIN outreach_criteria c ON c.batch=b.id JOIN ranked_batches v ON v.batch=b.id WHERE t.task=?""",(task,)).fetchone()
    if not batch:
        return None
    scope=scope_key(ResearchContext.model_validate_json(batch["context"]))
    return db.execute("""SELECT * FROM targeted_verification WHERE supplier=? AND scope=? AND domain=?
        AND (state='pending' OR (batch=? AND state='incomplete')) ORDER BY (batch=?),priority DESC,batch LIMIT 1""",
        (batch["supplier"],scope,domain,batch["id"],batch["id"])).fetchone()


def directory_referral(db,batch,wave,ctx,hit):
    """Only an explicitly linked member website is a seed. The listing cannot qualify its publisher or member."""
    from discover import domain_of,is_blocked
    if not directory_listing(hit.title,hit.snippet):
        return None
    links=set(re.findall(r"(?:member website|company website|firmenwebsite|website des mitglieds|site de l.adhérent)\s*:\s*(https?://[^\s<>()]+)",hit.snippet,re.I))
    if len(links)!=1:
        return None
    url=links.pop().rstrip(".,;")
    try:
        seed=SearchHit(url=url,title="",snippet="",observed_at=hit.observed_at,query=hit.query,target_market=hit.target_market)
        domain=domain_of(url)
    except ValueError:
        return None
    if not domain or domain==domain_of(hit.url) or is_blocked(domain):
        return None
    db.execute("""INSERT OR IGNORE INTO targeted_verification(batch,domain,supplier,scope,title,snippet,url,
        product_clue,role_clue,screening_reason,question,priority) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
        (batch,domain,ctx.supplier_id,scope_key(ctx),hit.title,hit.snippet,url,ctx.product.name,
         "名录明确链接，经营角色待核："+hit.url,"third_party_referral","核实该会员官网的产品销售、经营主体与联系方式",3))
    return domain,seed


def ranked_pool(db,batch,ctx,pool,round_no,seen):
    if not round_no:
        prepare_previous_queue(db,batch,ctx)
    prior={}
    for r in db.execute("""SELECT v.*,b.created FROM targeted_verification v JOIN outreach_batches b ON b.id=v.batch
            WHERE v.supplier=? AND v.scope=? AND v.batch<>? AND v.state='pending' ORDER BY priority DESC,b.created DESC""",
            (ctx.supplier_id,scope_key(ctx),batch)):
        domain=r["domain"]
        prior[domain]=True
        if not round_no and domain not in seen and domain not in pool:
            referral=r["screening_reason"]=="third_party_referral"
            pool[domain]=[SearchHit(url=r["url"],title="" if referral else r["title"],snippet="" if referral else r["snippet"],observed_at=None)]
    scores={}
    for domain,hits in pool.items():
        best=max((signals(hit,ctx) for hit in hits),key=lambda v:v["score"])
        score=best["score"]
        reasons=list(best["reasons"])
        if domain in prior and not best["excluded"]:
            score+=6
            reasons.append("同一供应商和搜索场景已有待核线索")
        db.execute("INSERT OR IGNORE INTO search_priorities VALUES(?,?,?,?,?,?)",(batch,domain,round_no,score,
                   json.dumps(reasons,ensure_ascii=False),json.dumps([h.model_dump() for h in hits],ensure_ascii=False)))
        scores[domain]=db.execute("SELECT score FROM search_priorities WHERE batch=? AND domain=? AND round=?",
                                  (batch,domain,round_no)).fetchone()[0]
    return sorted(pool,key=lambda d:-scores[d])
