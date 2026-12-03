"""在标注集上评估。用法：python eval.py --data data/eval_set.csv --tag v1"""
import argparse
import csv
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from extractor import PROMPT_VERSION
from research import load_icp, research_company


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default="data/eval_set.csv")
    ap.add_argument("--icp", default="icp.json")
    ap.add_argument("--threshold", type=int, default=60, help="评分 >= 阈值视为潜在客户")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--model", default=None)
    ap.add_argument("--tag", default=PROMPT_VERSION, help="本次运行的标签，便于对比不同版本")
    args = ap.parse_args()

    icp = load_icp(args.icp)
    with open(args.data, encoding="utf-8") as f:
        rows = [r for r in csv.DictReader(f) if r.get("url")]

    with ThreadPoolExecutor(args.workers) as ex:
        results = list(ex.map(lambda r: research_company(r["url"], icp, args.model), rows))

    failed = 0
    ev_total = ev_bad = 0
    out_rows = []
    for row, res in zip(rows, results):
        label = int(row["label"])
        p = res.profile
        if p is None:
            failed += 1
        if res.evidence_check:
            ev_total += res.evidence_check.total
            ev_bad += res.evidence_check.bad_url + res.evidence_check.quote_not_found
        out_rows.append({
            "url": res.url, "label": label,
            "score": "", "pred": "", "correct": "", "recommendation_status": res.recommendation_status,
            "business_type": p.business_type if p else "",
            "confidence": p.confidence if p else "",
            "reasons": " | ".join(p.match_reasons) if p else "",
            "risks": " | ".join(p.risks) if p else "",
            "pages": len(res.pages_fetched), "emails": " ".join(res.contact_emails),
            "error": res.error or "", "notes": row.get("notes", ""),
            "tokens_in": res.input_tokens, "tokens_out": res.output_tokens,
            "llm_attempts": res.llm_attempts,
            "cost": res.cost, "latency_s": res.latency_s,
        })

    done = len(rows) - failed
    ok = [r for r in results if r.profile]
    avg = lambda xs: sum(xs) / len(xs) if xs else 0.0

    print(f"\n=== 评估结果 [{args.tag}] 阈值={args.threshold} ===")
    print(f"样本 {len(rows)}，成功 {done}，失败 {failed}")
    print("正式销售判断待复核，准确率、精确率、召回率 N/A")
    print(f"引用可核验率 {1 - ev_bad / ev_total:.1%}" if ev_total else "引用可核验率 N/A")
    print(f"平均 tokens 输入 {avg([r.input_tokens for r in ok]):.0f} / 输出 {avg([r.output_tokens for r in ok]):.0f}")
    called = [r.llm_attempts for r in results if r.llm_attempts]
    print(f"用到重试的公司数 {sum(a > 1 for a in called)}  平均调用次数 {avg(called):.2f}")
    costs = [r.cost for r in ok if r.cost is not None]
    mean_cost = f"{avg(costs):.4f}" if costs else "N/A"
    print(f"已知平均成本 {mean_cost}；平均耗时 {avg([r.latency_s for r in results]):.1f}s")

    out = Path("results") / f"eval_{args.tag}_{time.strftime('%Y%m%d_%H%M%S')}.csv"
    out.parent.mkdir(exist_ok=True)
    with open(out, "w", newline="", encoding="utf-8-sig") as f:  # utf-8-sig 让 Excel 正常显示中文
        w = csv.DictWriter(f, fieldnames=list(out_rows[0].keys()))
        w.writeheader()
        w.writerows(out_rows)
    print(f"明细已保存到 {out}")


if __name__ == "__main__":
    main()
