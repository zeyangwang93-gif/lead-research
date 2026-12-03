"""Replay frozen wire responses against their exact visible fragments. No provider or database writes."""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from facts import ProposedFact
from schemas import ResearchContext
from screening import assess
from sources import SourceSnapshot, Fragment


def replay(directory):
    measured = json.loads((directory / "measured.json").read_text("utf8"))
    results = []
    for scene, run in measured.items():
        response = directory / "wire" / f"model_historical_{scene}_01.finish.json"
        args = json.loads(response.read_text("utf8"))["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"]
        proposals = {item["domain"]: item["claims"] for item in json.loads(args)["items"]}
        for case in run["cases"]:
            domain, artifact = case["domain"], case["artifact"]
            raw = proposals.pop(domain)
            assert raw == [entry["raw"] for entry in case["raw"]]
            assessed = assess(ResearchContext.model_validate(artifact["context"]), domain,
                              [SourceSnapshot.model_validate(s) for s in artifact["sources"]],
                              [Fragment.model_validate(f) for f in artifact["fragments"]], raw)
            facts = []
            for i, entry in enumerate(case["raw"]):
                rejection = next((e for e in assessed["rejected"] if e["index"] == i), None)
                draft = ProposedFact.model_validate(raw[i]).model_dump()
                claim = next((c for c in assessed["claims"] if
                              (c.get("original_proposal") or {k: c[k] for k in draft}) in (draft, raw[i])), None)
                assert bool(rejection) != bool(claim)
                facts.append(dict(before=entry["computed"], after=claim["semantic_status"] if claim else "rejected",
                                  verification=claim or rejection, proposal=raw[i]))
            results.append(dict(domain=domain, facts=facts, before=artifact["outcome"]["assessment"]["decision"],
                                after=assessed["decision"]))
        assert not proposals
    return results


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("archive", type=Path)
    ap.add_argument("output", type=Path, help="new JSON file, outside the frozen archive")
    args = ap.parse_args()
    if args.output.resolve().is_relative_to(args.archive.resolve()):
        ap.error("choose a destination outside the archive")
    result = replay(args.archive)
    with args.output.open("x", encoding="utf8") as stream:
        json.dump(result, stream, ensure_ascii=False, indent=2)
    from collections import Counter
    print(Counter((f["before"], f["after"]) for row in result for f in row["facts"]))
    print(Counter((row["after"] or {}).get("next_action", "invalid_output") for row in result))
