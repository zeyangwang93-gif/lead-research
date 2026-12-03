"""单站调研。使用 --icp，或用 --supplier、--product、--mode 选择档案。"""
import argparse
import hashlib
import json
import time
from pathlib import Path
from uuid import uuid4
from urllib.parse import urlsplit

from sources import SourceSnapshot
from facts import Claim
from investigation import investigate
from research_windows import ResearchBudget, ResearchQuestion

import config
from extractor import analyze
from fetcher import fetch_site, normalize_url
from llm import LLMOutputError, LLMUsage
from profiles import add_profile_arguments, load_icp, resolve_cli_context
from schemas import ICP, ResearchContext, ResearchResult


def _run_dir(result: ResearchResult) -> Path:
    if not (result.supplier_id and result.product_id and result.run_id):
        raise ValueError("旧版结果缺少归档所需的供应商、产品或运行 ID")
    return Path("results/runs") / result.supplier_id / result.product_id / result.run_id


def save_result(result: ResearchResult, directory: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "result.json"
    with path.open("x", encoding="utf-8") as f:
        f.write(result.model_dump_json(indent=2))
    return path


def research_company(url: str, icp: ICP | ResearchContext, model: str | None = None,
                     *, archive_diagnostics: bool = False, batch_dir: Path | None = None,
                     questions: list[ResearchQuestion] | None = None,
                     sources: list[SourceSnapshot] | None = None, facts: list[Claim] | None = None,
                     budget: ResearchBudget | None = None) -> ResearchResult | dict:
    t0 = time.time()
    snapshot = icp.model_copy(deep=True)
    if questions is not None:
        return investigate(url, snapshot, questions, model=model, sources=sources or [], facts=facts or [],
                           budget=budget or ResearchBudget(), root=batch_dir or Path("results/investigations"))
    if sources is not None or facts is not None or budget is not None:
        raise ValueError("调查来源、事实和预算需要配合明确的调查问题")
    url = normalize_url(url)
    if isinstance(snapshot, ResearchContext):
        supplier_id, product_id = snapshot.supplier_id, snapshot.product.product_id
        keywords = snapshot.product.keywords or [snapshot.product.name]
    else:
        # 旧 ICP 无真实供应商和产品 ID；按档案内容归档，保留诊断路径。
        supplier_id = "legacy"
        product_id = hashlib.sha256(snapshot.model_dump_json().encode("utf-8")).hexdigest()[:16]
        keywords = snapshot.product_keywords
    run_id = uuid4().hex
    result = ResearchResult(url=url, supplier_id=supplier_id, product_id=product_id,
                            run_id=run_id, context=snapshot)
    directory = batch_dir / "companies" / run_id if batch_dir is not None else _run_dir(result)
    scoped_diagnostics = archive_diagnostics or isinstance(snapshot, ResearchContext) or batch_dir is not None
    usage = LLMUsage()
    try:
        fetched = fetch_site(url, keywords)
        domain = (urlsplit(url).hostname or "").lower().removeprefix("www.")
        result.page_sources = [SourceSnapshot.from_page(domain, p.requested_url, p.url, p.title, p.text)
                               for p in fetched.pages]
        result.pages_fetched = [p.url for p in fetched.pages]
        result.contact_emails = sorted(fetched.emails)
        result.fetch_errors = fetched.errors
        if not fetched.pages:
            result.error = "没有抓到任何页面"
        else:
            # 旧批量调用通过 results/raw/<host>_* 查找诊断；单站归档与新档案按运行隔离。
            raw_dir = directory / "raw" if scoped_diagnostics else None
            profile, check, llm = analyze(snapshot, fetched.pages, model, raw_dir=raw_dir, usage=usage)
            result.profile = profile
            result.evidence_check = check
            result.model = llm.model
    except LLMOutputError as e:  # 重试耗尽仍失败；每次失败的原始输出已在 analyze 里保存
        result.error = f"{e.summary.splitlines()[0]} (finish_reason={e.finish_reason}，共调用 {e.attempts} 次)"
    except Exception as e:  # 批量运行时单条失败不应中断整体
        result.error = f"{type(e).__name__}: {e}"
    result.llm_attempts = usage.attempts
    result.input_tokens = usage.input_tokens
    result.output_tokens = usage.output_tokens
    result.unknown_usage_attempts = usage.unknown_usage_attempts
    if not usage.attempts:
        result.cost = 0.0
    elif config.PRICE_INPUT > 0 and config.PRICE_OUTPUT > 0 and not usage.unknown_usage_attempts:
        result.cost = config.estimate_cost(usage.input_tokens, usage.output_tokens)
    result.latency_s = round(time.time() - t0, 2)
    if batch_dir is not None:
        save_result(result, directory)
    return result


def main():
    ap = argparse.ArgumentParser(
        description="使用供应商档案或旧版 ICP 研究单个企业网站。",
        epilog="示例：python research.py https://example.com --supplier demo-led --product compact --mode wholesale",
    )
    ap.add_argument("url")
    add_profile_arguments(ap)
    ap.add_argument("--model", default=None)
    ap.add_argument("--question", action="append", metavar="TOPIC=QUESTION",
                    help="可重复。topic 为 operator/channel/product/outsourcing/market/general")
    ap.add_argument("--sources", type=Path, help="已有 SourceSnapshot JSON 数组")
    ap.add_argument("--facts", type=Path, help="已有 Claim JSON 数组")
    ap.add_argument("--budget", type=Path, help="ResearchBudget JSON 对象")
    args = ap.parse_args()

    context = resolve_cli_context(ap, args)
    if args.question or args.sources or args.facts or args.budget:
        if not args.question:
            ap.error("请指定 --question")
        try:
            questions = []
            for value in args.question:
                topic, sep, question = value.partition("=")
                questions.append(ResearchQuestion(topic=topic if sep else "general", text=question if sep else value))
            sources = [SourceSnapshot.model_validate(s) for s in json.loads(args.sources.read_text("utf-8"))] if args.sources else []
            facts = [Claim.model_validate(c) for c in json.loads(args.facts.read_text("utf-8"))] if args.facts else []
            budget = ResearchBudget.model_validate_json(args.budget.read_bytes()) if args.budget else ResearchBudget()
            result = research_company(args.url, context, args.model, questions=questions, sources=sources,
                                      facts=facts, budget=budget)
        except (OSError, ValueError, TypeError) as exc:
            ap.error(f"调查参数无效 ({type(exc).__name__})")
        print(f"已保存到 {Path(result['directory']) / 'result.json'}")
        return
    result = research_company(args.url, context, args.model, archive_diagnostics=True)
    out = save_result(result, _run_dir(result))
    print(result.model_dump_json(indent=2))
    print(f"\n已保存到 {out}")


if __name__ == "__main__":
    main()
