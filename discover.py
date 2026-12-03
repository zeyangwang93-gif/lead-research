"""批量发现潜客。使用 --icp，或用 --supplier、--product、--mode 选择场景。"""
import argparse
import sys
import csv
import hashlib
import json
import os
import re
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse
from uuid import uuid4

from pydantic import BaseModel, Field, ValidationError

import config
import screening
from market_rules import market_language, role_terms
from facts import FactBatch
from policy import POLICY_VERSION
from product_match import product_match
from source_roles import directory_listing
from run_store import ScreenStore, UnreconciledCall
from sources import SearchHit, digest, utc_now
import llm
import search as search_mod
from profiles import add_profile_arguments, resolve_cli_context
from research import research_company
from prospects import observation
from schemas import ICP, ProfileText, ResearchContext

OUT_DIR = Path("data/discovered")
EVAL_SET = Path("data/eval_set.csv")
CANDIDATE_FIELDS = ["domain", "homepage", "title", "snippet", "hit_count", "source_queries", "search_hits"]

# 明显不是候选公司的域名（匹配该域名本身及其子域名）。要增减直接改这里。
BLOCKED_DOMAINS = [
    "amazon.com", "amazon.de", "amazon.co.uk", "amazon.nl", "amazon.pl", "ebay.com", "ebay.de",
    "ebay.co.uk", "ebay.nl", "aliexpress.com", "alibaba.com", "1688.com", "made-in-china.com",
    "globalsources.com", "dhgate.com", "temu.com", "wish.com", "etsy.com",
    "wikipedia.org", "youtube.com", "facebook.com", "instagram.com", "linkedin.com",
    "pinterest.com", "reddit.com", "trustpilot.com", "twitter.com", "x.com", "tiktok.com",
    "quora.com", "medium.com", "google.com", "bing.com", "yelp.com", "tripadvisor.com",
    "allegro.pl", "ceneo.pl", "bol.com", "idealo.de", "kelkoo.com", "geizhals.de",
    "europages.com", "kompass.com", "indiamart.com", "tradekey.com", "ec21.com",
    "rocketreach.co", "tracxn.com", "leadiq.com", "zoominfo.com", "cbinsights.com", "mapquest.com",
    "bbb.org", "pricespy.co.uk", "pricerunner.com", "finance.yahoo.com", "cnbc.com",
    "businessinsider.com", "which.co.uk",
]


class Query(BaseModel):
    query: ProfileText
    language: ProfileText
    angle: ProfileText
    target_market: str = ""
    basis: dict = Field(default_factory=dict)


class QueryList(BaseModel):
    queries: list[Query] = Field(min_length=1)


MODE_GUIDANCE = {
    "oem": "寻找委托制造的买方。关注候选主体委托外厂按其品牌或规格生产的线索；经销某品牌不能证明品牌归属，品牌商未披露工厂不能证明其外包生产。",
    "odm": "寻找可能采购设计加制造服务的买方，关注联合开发及定制设计线索。",
    "wholesale": "寻找批量采购成品的买方，关注选品、库存和转售渠道。",
    "brand_distribution": (
        "寻找在目标市场引进或代理外部品牌的渠道伙伴，关注候选主体经营的第三方品牌组合。"
        "Distributor Portal 只说明有经销商入口，交易方向待证；招募经销商销售自有品牌只涉及下游，不能证明引进第三方品牌。"
        "列出外部品牌的零部件不能证明代理其成品；展示自有品牌也不能证明只经营自有品牌。"
    ),
}


def scenario_prompt(context: ICP | ResearchContext) -> str:
    guidance = (MODE_GUIDANCE[context.mode] if isinstance(context, ResearchContext)
                else "根据我方产品描述中的合作条件判断，未说明的采购模式保留未知。")
    return f"当前场景（JSON）：\n{context.model_dump_json(indent=2)}\n合作依据：{guidance}"


def record_diagnostic(directory: Path | None, stage: str, **details) -> Path | None:
    if directory is None:
        return None
    if "error" in details and os.environ.get("LEAD_RESEARCH_WEB_UI")=="1":
        details["error"]=details.get("error_type","请求失败")
    diagnostics = directory / "diagnostics"
    diagnostics.mkdir(parents=True, exist_ok=True)
    path = diagnostics / f"{stage}_{uuid4().hex}.json"
    with path.open("x", encoding="utf-8") as f:
        json.dump({"stage": stage, **details}, f, ensure_ascii=False, indent=2)
    return path.relative_to(directory)


def _bind_query_markets(queries: list[Query], markets: list[str], quota: Counter[str]) -> list[Query]:
    """把模型的本地化词干绑定到档案市场；不把某市场的词挪给另一个市场凑数。"""
    market_names = sorted(markets, key=len, reverse=True)
    market_pattern = re.compile(r"(?<!\w)(?:" + "|".join(map(re.escape, market_names)) + r")(?!\w)", re.I)
    remaining = quota.copy()
    bound = []
    for q in queries:
        market = q.target_market.strip() or (markets[0] if len(quota) == 1 else "")
        if market not in quota:
            raise ValueError("搜索词缺少有效的 target_market，请使用分配的市场名称")
        expected_language = market_language(market)
        if expected_language and q.language.casefold() != expected_language:
            raise ValueError(f"{market} 搜索词的 language 应为 {expected_language}")
        if remaining[market] == 0:
            continue
        matches = list(market_pattern.finditer(q.query))
        for match in matches:
            if match.group().casefold() != market.casefold() or re.search(r'(?:^|\s)-"?$', q.query[:match.start()]):
                raise ValueError("搜索词包含冲突的市场限定")
        # 域名或复合词中的市场名不能替代独立的地理搜索词。
        explicit = re.search(r'(?<!\S)"?' + re.escape(market) + r'"?(?!\S)', q.query, re.I)
        term = q.query if explicit else f"{q.query} {market}"
        bound.append(q.model_copy(update={"query": term, "target_market": market}))
        remaining[market] -= 1
    if any(remaining[m] == quota[m] for m in quota):
        raise ValueError("搜索词未覆盖分配的目标市场")
    return bound


def generate_queries(context: ICP | ResearchContext, n: int,
                     batch_dir: Path | None = None, *, strategy="planned") -> tuple[list[Query], llm.LLMUsage]:
    usage = llm.LLMUsage()
    if n <= 0:
        return [], usage
    markets = list(dict.fromkeys(m.strip() for m in context.target_markets if m.strip()))
    quota = Counter(markets[i % len(markets)] for i in range(n)) if markets else Counter()
    system = "你是外贸获客研究员，擅长为海外买家设计搜索引擎关键词。"
    user = (
        f"{scenario_prompt(context)}\n\n请生成 {n} 个搜索词寻找符合场景的海外企业官网。"
        "使用当前产品关键词、名称与规格在目标市场的本地叫法，结合目标客户角色及合作依据。"
        "使用相应市场的语言。避免明确命中排除条件的对象。"
        "language 填查询语言，angle 说明客户角色与搜索角度。"
    )
    if quota:
        vocabulary = {market: dict(language=market_language(market), roles=role_terms([market], context.target_customer_types))
                      for market in quota if market_language(market)}
        user += "\n" + "已配置市场的语言代码和当地角色用词：" + json.dumps(vocabulary, ensure_ascii=False)
        user += (f"\n每个市场的搜索词数量：{json.dumps(quota, ensure_ascii=False)}。"
                 "每条 target_market 原样填写一个分配的市场；query 只写该市场的本地化产品和客户词，"
                 "不要添加其他地理限定，实际发送时程序会补上市场名称。")
    routes = []
    if strategy in {"planned", "operator"} and isinstance(context, ResearchContext):
        routes = list(dict.fromkeys(context.target_customer_types))
        user += (f"\n只为用户所选角色设计路径：{', '.join(routes)}。每条围绕一个角色的官网页面，"
                 "angle 首词写该角色。结合当前产品大类、型号、特征和行业常用语轮换搜索词。")
        if strategy == "operator":
            user += "使用候选企业自己的经营描述，优先产品、公司介绍和业务联系页面。"
    r = None
    try:
        r = llm.call_structured(system, user, "submit_queries", "提交搜索词列表",
                                QueryList.model_json_schema(), max_tokens=3000)
        qs = QueryList.model_validate(r.data).queries
        if quota:
            qs = _bind_query_markets(qs, markets, quota)
        if routes:
            counts = Counter()
            distinct = {}
            for q in qs:
                route = routes[counts[q.target_market] % len(routes)]
                counts[q.target_market] += 1
                identified = re.match(r"^([a-z_]+)\b", q.angle)
                description = q.angle
                if identified and identified[1] in routes:
                    route = identified[1]
                    description = q.angle[identified.end():].lstrip(" |:：—-")
                distinct.setdefault(q.query.casefold(), q.model_copy(update={"angle": route + " | " + description}))
            qs = list(distinct.values())
    except Exception as error:
        usage.record(error if isinstance(error, llm.LLMOutputError) else r)
        record_diagnostic(batch_dir, "generate_queries", error_type=type(error).__name__,
                          error=str(error), response=r.data if r else None, usage=vars(usage))
        raise
    usage.record(r)
    return qs[:n], usage


def domain_of(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def is_blocked(domain: str) -> bool:
    return any(domain == b or domain.endswith("." + b) for b in BLOCKED_DOMAINS)


def load_eval_labels() -> dict[str, str]:
    if not EVAL_SET.exists():
        return {}
    with EVAL_SET.open(encoding="utf-8-sig", newline="") as f:
        return {domain_of(row["url"]): row["label"] for row in csv.DictReader(f) if row.get("url")}


def write_csv(path: Path, fields: list[str], rows: list[dict], scope: dict | None = None):
    scope = scope or {}
    with path.open("w", encoding="utf-8-sig", newline="") as f:  # utf-8-sig 方便 Excel 打开
        w = csv.DictWriter(f, fieldnames=[*scope, *fields])
        w.writeheader()
        for row in rows:
            data = row | scope
            if "search_hits" in fields:
                data["search_hits"] = json.dumps([h.model_dump() for h in row["search_hits"]], ensure_ascii=False)
            w.writerow(data)


def run_search(context: ICP | ResearchContext, ts: str, out_dir: Path, scope: dict, *, strategy="planned",
               query_plan=None, search_fn=None, report=None) -> dict:
    """第一步：生成搜索词、搜索、去重、过滤，写 queries/candidates 文件。"""
    legacy = isinstance(context, ICP)
    batch_dir = None if legacy else out_dir
    report = report or print
    queries, usage = ((list(query_plan), llm.LLMUsage()) if query_plan is not None else
                      generate_queries(context, config.DISCOVER_NUM_QUERIES, batch_dir, strategy=strategy))
    report(f"生成搜索词 {len(queries)} 个（已知 tokens: in={usage.input_tokens}, out={usage.output_tokens}）")

    domains: dict[str, dict] = {}   # 每个域名保留全部原始命中及排名
    seen_domains: set[str] = set()
    query_rows = []
    raw_total = search_calls = 0
    out_dir.mkdir(parents=True, exist_ok=True)
    yields = {}
    pending = queries.copy()
    if batch_dir:
        (batch_dir / "search_plan.json").write_text(json.dumps(
            {"strategy": strategy, "context": context.model_dump(), "queries": [q.model_dump() for q in queries]},
            ensure_ascii=False, indent=2), encoding="utf8")

    def route_key(query):
        return query.target_market, query.angle.split(" | ")[0]

    while pending:
        # Explore each path first, then spend remaining calls on paths with new product leads.
        if strategy in {"planned", "operator"} and not legacy:
            pending.sort(key=lambda q: (route_key(q) in yields, -yields.get(route_key(q), 0)))
        q = pending.pop(0)
        if strategy in {"planned", "operator"} and not legacy and yields.get(route_key(q)) == 0:
            continue
        i = search_calls + 1
        search_error = ""
        options = {}
        if strategy == "operator" and not legacy:
            # Spend result slots on new hosts. Reserve space for the plan's existing hard exclusions.
            repeated = [domain for domain, data in domains.items()
                        if len({h.query for h in data["hits"] if h.target_market == q.target_market}) >= 2]
            options["exclude_domains"] = list(dict.fromkeys([*BLOCKED_DOMAINS, *repeated]))[:150]
        try:
            results = (search_fn or search_mod.search)(q.query, config.SEARCH_MAX_RESULTS, **options)
        except Exception as e:
            search_error = type(e).__name__
            record_diagnostic(batch_dir, "search", query=q.query, error_type=search_error, error=str(e))
            report(f"[{i}/{len(queries)}] 搜索失败：{q.query} -> {e if legacy else search_error}")
            results = []
        search_calls += 1
        if batch_dir:
            with (batch_dir / f"search_responses_{ts}.jsonl").open("a", encoding="utf8") as stream:
                stream.write(json.dumps(dict(index=i, plan=q.model_dump(), results=results,
                                             request_options=options, error=search_error, observed_at=utc_now()), ensure_ascii=False) + "\n")
        raw_total += len(results)
        new_domains = 0
        q_domains = set()
        for rank, r in enumerate(results, 1):
            d = domain_of(r["url"])
            if not d:
                continue
            if is_blocked(d):
                seen_domains.add(d)
                continue
            if d not in domains:
                domains[d] = {"title": r["title"], "snippet": r["snippet"], "queries": [], "hits": []}
                if d not in seen_domains:
                    new_domains += 1
            hit = SearchHit(url=r["url"], title=r["title"], snippet=r["snippet"], query=q.query,
                            target_market=q.target_market or None, query_index=i, rank=rank, observed_at=utc_now())
            domains[d]["hits"].append(hit)
            if d not in q_domains:
                domains[d]["queries"].append(q.query)
                q_domains.add(d)
            seen_domains.add(d)
        query_rows.append({"query": q.query, "language": q.language, "angle": q.angle,
                           "results": len(results), "new_domains_after_filter": new_domains})
        if scope:
            query_rows[-1]["target_market"] = q.target_market
            query_rows[-1]["error_type"] = search_error
            blocked_hits = sum(is_blocked(domain_of(r["url"])) for r in results)
            query_rows[-1].update(blocked_hits=blocked_hits, duplicate_hits=sum(
                bool(domain_of(r["url"])) and not is_blocked(domain_of(r["url"])) for r in results) - new_domains,
                estimated_basic_credits=None if search_error else 1)
        if not search_error and not legacy and strategy in {"planned", "operator"}:
            new_product_sites = {
                domain for domain in q_domains if domains[domain]["hits"][0].query_index == i
                and any(product_match(context, hit.title + "\n" + hit.snippet).term
                        for hit in domains[domain]["hits"] if hit.query_index == i
                        and (strategy != "operator" or not directory_listing(hit.title, hit.snippet)))
            }
            yields[route_key(q)] = len(new_product_sites)
        report(f"[{i}/{len(queries)}] {q.language:8} {q.query} -> {len(results)} 条，新增候选 {new_domains}")
        time.sleep(0.2)

    labels = load_eval_labels() if legacy else {}
    rows = []
    for d, info in sorted(domains.items(), key=lambda kv: -len(kv[1]["queries"])):
        rows.append({
            "domain": d, "homepage": f"https://{d}/", "title": info["title"],
            "snippet": info["snippet"].replace("\n", " "), "hit_count": len(info["queries"]),
            "source_queries": " | ".join(info["queries"]), "search_hits": info["hits"],
        })
        if legacy:
            rows[-1]["in_eval_set"] = labels.get(d, "")

    out_dir.mkdir(parents=True, exist_ok=True)
    query_fields = ["query", "language", "angle", "results", "new_domains_after_filter"]
    write_csv(out_dir / f"queries_{ts}.csv", query_fields + (["target_market", "error_type", "blocked_hits",
              "duplicate_hits", "estimated_basic_credits"] if scope else []), query_rows, scope)
    write_csv(out_dir / f"candidates_{ts}.csv", CANDIDATE_FIELDS + (["in_eval_set"] if legacy else []), rows, scope)

    blocked = len([d for d in seen_domains if is_blocked(d)])
    report(f"\n搜索调用 {search_calls} 次；原始结果 {raw_total} 条；去重后域名 {len(seen_domains)} 个；"
          f"过滤 {blocked} 个；候选 {len(rows)} 个")
    if legacy:
        hit = [r["domain"] for r in rows if r["in_eval_set"] != ""]
        report(f"命中标注集 {len(hit)} 个：{', '.join(hit)}")
    report(f"输出：{out_dir}/queries_{ts}.csv, candidates_{ts}.csv")
    return {"rows": rows, "search_calls": search_calls, "query_usage": usage}



# ---------------- 第二步：初筛 + 深度调研 ----------------
PRESCREEN_LABELS = ("likely_customer", "excluded", "irrelevant", "unsure")
PASS_LABELS = ("likely_customer", "unsure")  # 保留为待研究企业；是否入队由 policy 的 next_action 决定


def _candidate_site(row: dict, line: int) -> tuple[str, str]:
    domain = (row.get("domain") or "").strip()
    homepage = (row.get("homepage") or "").strip()
    if not domain or not homepage or any(c in domain for c in "/?#@\\") or "\\" in homepage:
        raise ValueError(f"候选 CSV 第 {line} 行：domain 需为主机名，homepage 需指向同一主机")
    if "://" not in homepage:
        homepage = "https://" + homepage
    try:
        page = urlparse(homepage)
        declared = urlparse("//" + domain)
        host = domain_of("//" + domain)
        default_port = {"https": 443, "http": 80}[page.scheme]
        page_port = page.port if page.port is not None else default_port
        port_matches = declared.port is None or declared.port == page_port
        matches = host and host == domain_of(homepage) and port_matches and page.username is None
    except (KeyError, ValueError):
        matches = False
    if not matches:
        raise ValueError(f"候选 CSV 第 {line} 行：检查 domain 与 homepage 的主机、端口和 HTTP(S) 地址")
    return host, page.geturl()


def load_candidates(path: str, scope: dict) -> list[dict]:
    # One company may have many search hits in a single JSON column.
    csv.field_size_limit(max(csv.field_size_limit(), 32 * 1024 * 1024))
    with open(path, encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        fields = set(reader.fieldnames or [])
        required = {"domain", "homepage", "title", "snippet"}
        if not required <= fields:
            raise ValueError("候选 CSV 需要 domain、homepage、title 和 snippet 列")
        identity = ("supplier_id", "product_id", "mode")
        scoped = bool(fields.intersection((*identity, "run_id")))
        if scoped and (not scope or not fields.issuperset(identity)):
            raise ValueError("候选 CSV 的场景信息不完整或缺少对应供应商档案")
        rows = []
        seen = set()
        for r in reader:
            if scoped and any(r[key] != scope[key] for key in identity):
                raise ValueError("候选 CSV 与当前供应商、产品或合作模式不一致")
            # 仅导入候选事实，历史标签、结论及旧运行 ID 均不参与本次初筛。
            candidate = {key: r.get(key) or "" for key in CANDIDATE_FIELDS}
            candidate["domain"], candidate["homepage"] = _candidate_site(r, reader.line_num)
            try:
                candidate["hit_count"] = int(r.get("hit_count") or 0)
            except ValueError:
                raise ValueError(f"候选 CSV 第 {reader.line_num} 行的 hit_count 应为整数") from None
            if candidate["domain"] in seen:
                raise ValueError(f"候选 CSV 第 {reader.line_num} 行重复列出企业域名")
            seen.add(candidate["domain"])
            try:
                hits = json.loads(r["search_hits"]) if r.get("search_hits") else []
                if not isinstance(hits, list):
                    raise ValueError
                candidate["search_hits"] = [SearchHit.model_validate(h) for h in hits] or [
                    SearchHit(url=None, title=candidate["title"], snippet=candidate["snippet"])]
                for hit in candidate["search_hits"]:
                    if hit.url:
                        _candidate_site({"domain": r["domain"], "homepage": hit.url}, reader.line_num)
            except (ValueError, TypeError):
                raise ValueError(f"候选 CSV 第 {reader.line_num} 行的搜索来源无效或主体不同") from None
            rows.append(candidate)
    return rows


def _prescreen_batch(context: ICP | ResearchContext, batch: list[dict], batch_dir: Path | None,
                     store: ScreenStore | None = None) -> llm.LLMUsage:
    for c in batch:
        for name in ("assessment", "prescreen_status", "prescreen_label", "prescreen_reason"):
            c.pop(name, None)
    inputs, listing = screening.prepare(batch, context)
    prompt_prefix = scenario_prompt(context) + "\n\n候选来源（JSON）：\n"
    user = prompt_prefix + listing
    domains = [c["domain"] for c in batch]
    schema = FactBatch.model_json_schema()
    key = digest([screening.INPUT_VERSION, screening.MAX_OUTPUT_TOKENS, screening.MAX_BATCH_INPUT_BYTES, POLICY_VERSION, config.MODEL, config.PROVIDER, config.LLM_TEMPERATURE,
                  screening.SYSTEM, user, schema, [[h.model_dump() for h in c.get("search_hits", [])] for c in batch]])
    usage = llm.LLMUsage()
    cached = store.start(key, domains) if store else None
    if cached is not None:
        for c in batch:
            c.update(cached[c["domain"]]["outcome"], prescreen_input_hash=key)
            if isinstance(context, ResearchContext):
                c["tier"] = observation(context, c["domain"], cached[c["domain"]])["development"]["tier"]
        return usage

    # Bound the actual extraction material including the expanded provider tool schema.
    request_bytes = len((screening.SYSTEM + user + json.dumps(llm._inline_refs(schema), ensure_ascii=False)).encode())
    attempts = range(1, 3) if request_bytes <= screening.MAX_BATCH_INPUT_BYTES else ()
    if not attempts:
        for c in batch:
            c.update(prescreen_status="input_too_large", prescreen_label="", prescreen_reason="输入超过字节预算，请缩小批次")
    pending = batch
    for attempt in attempts:
        try:
            call_id = store.reserve_call(key) if store else None
        except UnreconciledCall as exc:
            for c in pending:
                c.update(prescreen_status="api_failed", prescreen_label="", prescreen_reason=str(exc))
            break
        if store and call_id is None:
            for c in pending:
                if "prescreen_status" not in c:
                    c.update(prescreen_status="budget_exhausted", prescreen_label="", prescreen_reason="初筛调用预算用尽")
            break
        response = None
        try:
            response = llm.call_structured(screening.SYSTEM, user, "submit_prescreen", "提交有来源的企业事实",
                                           schema, max_tokens=screening.MAX_OUTPUT_TOKENS)
            if not isinstance(response.data, dict) or not isinstance(response.data.get("items"), list):
                raise ValueError("初筛输出需要 items 数组")
        except Exception as error:
            reported = error if isinstance(error, llm.LLMOutputError) else response
            usage.record(reported)
            if store:
                store.settle_call(call_id, reported, type(error).__name__)
            status = "invalid_output" if response or isinstance(error, llm.LLMOutputError) else "api_failed"
            path = record_diagnostic(batch_dir, "prescreen", domains=[c["domain"] for c in pending],
                                     attempt=attempt, prescreen_status=status,
                                     error_type=type(error).__name__, error=str(error), usage=vars(usage),
                                     response=response.data if response else getattr(error, "raw_text", None))
            for c in pending:
                c.update(prescreen_status=status, prescreen_label="", prescreen_reason=f"{type(error).__name__}；{path}")
            if (reported is None or reported.input_tokens is None or reported.output_tokens is None or
                    getattr(reported, "finish_reason", None) in ("length", "max_tokens")):
                break
        else:
            usage.record(response)
            if store:
                store.settle_call(call_id, response)
            coverage = screening.interpret(context, pending, inputs, response.data["items"])
            invalid = [c for c in pending if c["prescreen_status"] != "ok" or c["assessment"]["rejected"]]
            if invalid or any(coverage.values()):
                path = record_diagnostic(batch_dir, "prescreen_items", attempt=attempt,
                                         domains=[c["domain"] for c in pending], coverage=coverage,
                                         invalid_domains=[c["domain"] for c in invalid],
                                         response=response.data)
                for c in invalid:
                    if path:
                        c["prescreen_reason"] += f"；{path}"
            retry_ids = set(coverage["missing"] + coverage["duplicate"])
            pending = [c for c in pending if c["domain"] in retry_ids]
            if not pending or attempt == attempts.stop - 1 or response.finish_reason in ("length", "max_tokens"):
                break
            # Reuse the original fragments in their original order. Accepted rows never re-enter a request.
            subset = [r for r in json.loads(listing) if r["domain"] in retry_ids]
            user = prompt_prefix + json.dumps(subset, ensure_ascii=False, separators=(",", ":"))
    artifacts = {}
    for c in batch:
        domain = c["domain"]
        sources, spans = inputs[domain]
        c["prescreen_input_hash"] = key
        artifacts[domain] = {
            "stage": "prescreen", "rule_version": POLICY_VERSION, "input_hash": key,
            "context": context.model_dump(), "candidate_id": domain, "batch_input_bytes": request_bytes,
            "hits": [h.model_dump() for h in c.get("search_hits", [])],
            "sources": [s.model_dump() for s in sources], "fragments": [f.model_dump() for f in spans],
            "outcome": {k: c[k] for k in ("assessment", "prescreen_status", "prescreen_label", "prescreen_reason") if k in c},
        }
        if isinstance(context, ResearchContext):
            development = observation(context, domain, artifacts[domain])["development"]
            artifacts[domain]["development"] = development
            c["tier"] = development["tier"]
    if store:
        store.finish(key, artifacts)
    return usage


def prescreen(context: ICP | ResearchContext, cands: list[dict], batch_size: int, workers: int,
              batch_dir: Path | None = None, store: ScreenStore | None = None) -> llm.LLMUsage:
    """每个工作线程仅更新自己批次内的候选，主线程汇总用量。"""
    batches = [cands[i:i + batch_size] for i in range(0, len(cands), batch_size)]
    with ThreadPoolExecutor(workers) as ex:
        usage = llm.LLMUsage()
        for part in ex.map(lambda b: _prescreen_batch(context, b, batch_dir, store), batches):
            usage.input_tokens += part.input_tokens
            usage.output_tokens += part.output_tokens
            usage.attempts += part.attempts
            usage.unknown_usage_attempts += part.unknown_usage_attempts
    return usage


def classify_result(res) -> tuple[str, str]:
    """返回 (status, fail_reason)。没有 profile 就算失败：没抓到页面是 fetch_failed，其余是 llm_failed。"""
    if res.profile:
        return "researched", ""
    reason = res.error or "未知错误"
    if res.fetch_errors:
        reason += "；抓取错误：" + " / ".join(res.fetch_errors[:3])
    if not res.pages_fetched:
        return "fetch_failed", reason + "（建议人工查看官网）"
    return "llm_failed", reason


def research_entry_url(candidate: dict) -> str:
    if not candidate.get("search_hits"):
        return candidate["homepage"]
    assessment = candidate.get("assessment", {})
    supported = set(assessment.get("decision", {}).get("support_ids", []))
    urls = {s.source_id: s.original_url for s in screening.search_sources(candidate) if s.original_url}
    claims = [c for c in assessment.get("claims", []) if c["claim_id"] in supported and c["source_id"] in urls]
    for claim in claims:
        if claim["predicate"] in ("offers_product", "lists_product", "manufactures"):
            return urls[claim["source_id"]]
    return urls[claims[0]["source_id"]] if claims else next(iter(urls.values()), candidate["homepage"])


def research_with_backfill(icp: ICP | ResearchContext, queue: list[dict], target: int, max_attempts: int,
                           workers: int, batch_dir: Path | None = None) -> int:
    """按顺序调研，直到成功数达到 target 或尝试数达到 max_attempts。每批只试"还差几家"那么多，失败的自动由下一批补位。
    结果写进每个候选的 result/status/fail_reason，返回尝试总数。"""
    ok = attempted = 0
    while ok < target and attempted < max_attempts and attempted < len(queue):
        n = min(target - ok, max_attempts - attempted)
        batch = queue[attempted:attempted + n]
        with ThreadPoolExecutor(workers) as ex:
            results = list(ex.map(lambda c: research_company(research_entry_url(c), icp, batch_dir=batch_dir), batch))
        for c, res in zip(batch, results):
            c["result"] = res
            c["status"], c["fail_reason"] = classify_result(res)
            ok += c["status"] == "researched"
        attempted += len(batch)
    return attempted


def lead_row(c: dict) -> dict:
    res, p = c.get("result"), None
    p = res.profile if res else None
    return {
        "domain": c["domain"], "homepage": c["homepage"],
        "prescreen_label": c["prescreen_label"], "prescreen_reason": c["prescreen_reason"],
        "status": c["status"], "fail_reason": c.get("fail_reason", ""),
        "score": "",
        "business_type": p.business_type if p else "",
        "confidence": "",
        "country": (p.country or "") if p else "",
        "reasons": "",
        "emails": " ".join(res.contact_emails) if res else "",
        "error": (res.error or "") if res else "",
    }


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    add_profile_arguments(ap)
    ap.add_argument("--candidates", help="已有的 candidates_*.csv；给了就跳过搜索")
    ap.add_argument("--search-strategy", choices=("planned", "baseline", "operator"), default="baseline",
                    help="baseline 原查询；planned 多买家路径；operator 优先查找经营者官网并减少重复站点")
    ap.add_argument("--max-research", type=int, default=0, help="最多深研多少家；默认只初筛")
    ap.add_argument("--max-attempts", type=int, default=None,
                    help="最多尝试调研多少家（含失败的），默认是 --max-research 的 2 倍")
    ap.add_argument("--threshold", type=int, default=60, help="旧参数；正式评分暂停期间不参与筛选")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--batch-size", type=int, default=20, help="初筛每批处理的候选数")
    ap.add_argument("--max-screen-calls", type=int, help="每次运行的初筛请求上限（含重试）")
    ap.add_argument("--resume-screen", type=Path, help="从已有档案运行目录恢复初筛；仅使用已归档的候选")
    args = ap.parse_args()
    if args.max_screen_calls is not None and args.max_screen_calls < 0:
        ap.error("--max-screen-calls 需要非负整数")
    if args.max_attempts is not None and args.max_attempts < 0:
        ap.error("--max-attempts 需要非负整数，0 表示不启动深研")
    if args.max_research < 0 or args.workers < 1 or args.batch_size < 1:
        ap.error("--max-research 需要非负整数；--workers 与 --batch-size 需要正整数")
    context = resolve_cli_context(ap, args)
    max_attempts = args.max_research * 2 if args.max_attempts is None else args.max_attempts
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    scope = {}
    batch_dir = None
    if isinstance(context, ResearchContext):
        scope = {"supplier_id": context.supplier_id, "product_id": context.product.product_id,
                 "mode": context.mode, "run_id": uuid4().hex}
        batch_dir = Path("results/runs") / scope["supplier_id"] / scope["product_id"] / scope["run_id"]
    out_dir = batch_dir or OUT_DIR

    if args.resume_screen:
        if args.max_screen_calls is not None:
            ap.error("恢复使用原运行的初筛预算")
        if not batch_dir or args.candidates or args.max_research:
            ap.error("恢复仅适用于档案初筛，不可同时指定候选文件或深研")
        if args.resume_screen.resolve().parent != batch_dir.parent.resolve():
            ap.error("恢复目录必须属于选中的供应商和产品")
        batch_dir = out_dir = args.resume_screen
        manifest = json.loads((batch_dir / "run.json").read_text(encoding="utf-8"))
        if (manifest["context"] != context.model_dump() or manifest.get("batch_size") != args.batch_size
                or manifest.get("run_id") != batch_dir.name or manifest.get("policy_version") != POLICY_VERSION):
            ap.error("恢复需要相同的场景、规则版本和批次大小")
        scope["run_id"] = manifest["run_id"]
        args.max_screen_calls = manifest["max_screen_calls"]
        seed = batch_dir / manifest["candidates_file"]
        if seed.resolve().parent != batch_dir.resolve() or not seed.is_file() or not (batch_dir / "prescreen.sqlite3").is_file():
            ap.error("恢复所需的候选文件或账本缺失")
        args.candidates = str(seed)
        ts += "_resume_" + uuid4().hex[:8]
    search_calls = 0
    query_usage = llm.LLMUsage()
    if args.candidates:
        try:
            cands = load_candidates(args.candidates, scope)
        except ValueError as error:
            ap.error(str(error))
        before = len(cands)
        cands = [c for c in cands if not is_blocked(c["domain"])]  # 套用最新的过滤名单
        print(f"读取候选 {before} 个，按当前过滤名单去掉 {before - len(cands)} 个，剩 {len(cands)} 个")
    if batch_dir is not None and not args.resume_screen:
        batch_dir.mkdir(parents=True, exist_ok=False)
        manifest = {**scope, "context": context.model_dump(), "candidates_source": args.candidates,
                    "policy_version": POLICY_VERSION, "model": config.MODEL, "batch_size": args.batch_size,
                    "search_strategy": None if args.candidates else args.search_strategy,
                    "max_screen_calls": args.max_screen_calls, "candidates_file": f"candidates_{ts}.csv"}
        (batch_dir / "run.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"本次批量研究目录：{batch_dir}")
        if args.candidates:
            write_csv(out_dir / f"candidates_{ts}.csv", CANDIDATE_FIELDS, cands, scope)
    if not args.candidates:
        out = run_search(context, ts, out_dir, scope, strategy=args.search_strategy)
        cands, search_calls, query_usage = out["rows"], out["search_calls"], out["query_usage"]

    # 初筛
    store_dir = batch_dir or (out_dir / "runs" / uuid4().hex)
    store_dir.mkdir(parents=True, exist_ok=True)
    store = ScreenStore(store_dir, args.max_screen_calls)
    archived = out_dir / f"candidates_{ts}.csv" if not args.resume_screen else Path(args.candidates)
    # Legacy CSV import does not have a scoped candidate export.
    source_file = archived if batch_dir or not args.candidates else Path(args.candidates)
    with source_file.open("rb") as stream:
        source_hash = hashlib.file_digest(stream, "sha256").hexdigest()
    signature = digest([source_hash, scenario_prompt(context), config.MODEL, config.PROVIDER,
                        config.OPENAI_BASE_URL, config.LLM_TEMPERATURE, screening.SYSTEM,
                        FactBatch.model_json_schema(), screening.MAX_OUTPUT_TOKENS, screening.MAX_BATCH_INPUT_BYTES,
                        POLICY_VERSION, screening.INPUT_VERSION, args.batch_size, args.max_screen_calls])
    try:
        store.bind(signature, bool(args.resume_screen))
    except ValueError as error:
        ap.error(str(error))
    if not args.resume_screen:
        store.record_stage("search", "batch", {"search_calls": search_calls, "query_generation": vars(query_usage),
                                              "source_sha256": source_hash, "deep_candidate_limit": max_attempts,
                                              "screen_call_limit": args.max_screen_calls,
                                              "price_per_million_usd": [config.PRICE_INPUT, config.PRICE_OUTPUT]})
    print(f"初筛来源、事实与账本：{store.path}")
    prescreen_usage = prescreen(context, cands, args.batch_size, args.workers, out_dir, store)
    counts = {l: sum(c["prescreen_label"] == l for c in cands) for l in PRESCREEN_LABELS}
    print("\n=== 初筛 ===")
    for l in PRESCREEN_LABELS:
        print(f"{l}: {counts[l]}")
    print(f"初筛技术失败：{sum(c['prescreen_status'] != 'ok' for c in cands)}")

    # 深研只处理证据充分的候选；同优先级按命中查询数排列。
    passed = sorted([c for c in cands if c["prescreen_status"] == "ok" and c["assessment"]["decision"]["next_action"] == "research"],
                    key=lambda c: -c["hit_count"])
    print(f"\n通过初筛 {len(passed)} 个，目标成功调研 {args.max_research} 家（最多尝试 {max_attempts} 家）...")
    attempted = research_with_backfill(context, passed, args.max_research, max_attempts, args.workers, batch_dir)
    for c in cands:
        if c["prescreen_status"] != "ok":
            c["status"] = "prescreen_" + c["prescreen_status"]
            c["fail_reason"] = c["prescreen_reason"]
        elif "status" not in c:
            c["status"] = "not_researched" if c["prescreen_label"] in PASS_LABELS else "screened_out"

    tried = [c for c in cands if "result" in c]
    for c in tried:
        result = c["result"]
        store.record_stage("research", c["domain"], {
            "status": c["status"], "error": result.error, "prescreen_input_hash": c["prescreen_input_hash"],
            "research_run_id": result.run_id, "pages": result.pages_fetched, "model": result.model,
            "requests": result.llm_attempts, "input_tokens": result.input_tokens, "output_tokens": result.output_tokens,
            "unknown_usage_attempts": result.unknown_usage_attempts, "estimated_usd": result.cost,
            "recommendation_status": result.recommendation_status})
    ok = [c for c in tried if c["status"] == "researched"]
    n_fetch = sum(c["status"] == "fetch_failed" for c in tried)
    n_llm = sum(c["status"] == "llm_failed" for c in tried)
    r_in = sum(c["result"].input_tokens for c in tried)
    r_out = sum(c["result"].output_tokens for c in tried)
    if len(ok) < args.max_research:
        reason = "已达尝试上限" if attempted >= max_attempts else "候选已用完"
        print(f"注意：成功调研只有 {len(ok)} 家，未达目标 {args.max_research}（{reason}）")

    # 按调研状态稳定排序；销售评分暂停发布
    order = {"researched": 0, "fetch_failed": 1, "llm_failed": 1, "prescreen_api_failed": 1,
             "prescreen_invalid_output": 1, "not_researched": 2, "screened_out": 3}
    if batch_dir:
        cands.sort(key=lambda c: (c["tier"], -c["hit_count"], c["domain"]))
    else:
        cands.sort(key=lambda c: order.get(c["status"], 1))
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"leads_{ts}.csv"
    lead_fields = ["domain", "homepage", "prescreen_label", "prescreen_reason", "status", "fail_reason",
                   "score", "business_type", "confidence", "country", "reasons", "emails", "error"]
    lead_rows = [lead_row(c) for c in cands]
    if batch_dir is not None:
        lead_fields.extend(["tier", "prescreen_status", "research_run_id", "next_action", "prescreen_input_hash", "recommendation_status"])
        for row, c in zip(lead_rows, cands):
            row["tier"] = c["tier"]
            row["next_action"] = (c.get("assessment", {}).get("decision") or {}).get("next_action", "")
            row["prescreen_input_hash"] = c["prescreen_input_hash"]
            row["recommendation_status"] = "requires_review" if "result" in c else ""
            row["prescreen_status"] = c["prescreen_status"]
            row["research_run_id"] = c["result"].run_id if "result" in c else ""
    write_csv(path, lead_fields, lead_rows, scope)
    if batch_dir and search_calls:
        # First-discovery attribution avoids giving every matching query credit for the same site.
        query_file = batch_dir / f"queries_{ts}.csv"
        with query_file.open(encoding="utf-8-sig", newline="") as stream:
            contributions = list(csv.DictReader(stream))
        for index, item in enumerate(contributions, 1):
            item["first_seen_tiers"] = dict(Counter(
                c["tier"] for c in cands if c["search_hits"] and c["search_hits"][0].query_index == index
            ))
        (batch_dir / "search_contributions.json").write_text(
            json.dumps(contributions, ensure_ascii=False, indent=2), encoding="utf8")

    q_in, q_out = query_usage.input_tokens, query_usage.output_tokens
    p_in, p_out = prescreen_usage.input_tokens, prescreen_usage.output_tokens
    total_tok = q_in + q_out + p_in + p_out + r_in + r_out
    unknown = (query_usage.unknown_usage_attempts + prescreen_usage.unknown_usage_attempts
               + sum(c["result"].unknown_usage_attempts for c in tried))
    attempts = query_usage.attempts + prescreen_usage.attempts + sum(c["result"].llm_attempts for c in tried)
    print("\n=== 结果 ===")
    print(f"成功调研 {len(ok)} 家；尝试 {attempted} 家；补位 {max(0, attempted - args.max_research)} 家；"
          f"失败：抓取失败 {n_fetch}，模型调研失败 {n_llm}")
    print("正式销售推荐需复核；未发布评分。")
    print(f"成本：搜索调用 {search_calls} 次；搜索词 tokens in={q_in}/out={q_out}；"
          f"初筛 tokens in={p_in}/out={p_out}；调研 tokens in={r_in}/out={r_out}；"
          f"已知合计 {total_tok}；模型调用 {attempts} 次，其中用量未完整报告 {unknown} 次")
    print(f"输出：{path}")


if __name__ == "__main__":
    main()
