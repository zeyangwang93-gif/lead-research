"""Compare frozen wire inputs to proposed inputs. Replay routing only on previously verified claims."""
import argparse
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from facts import Claim
from policy import decide
from profiles import load_context
from screening import prepare, selection_signals
from sources import SearchHit


def read(path):
    return json.loads(path.read_text("utf8"))


def measure(ctx, record):
    passages = [f["text"] for f in record["fragments"]]
    return {
        "bytes": len(json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode()),
        "signals": sorted(set().union(*(selection_signals(ctx, p) for p in passages))),
        "fragments": record["fragments"],
    }


def compare(archive):
    for stage in ("historical", "natural"):
        for scene, mode in (("tents", "oem"), ("led", "brand_distribution")):
            ctx = load_context("demo-" + scene, "compact", mode, ROOT / "profiles")
            meta = read(archive / f"{stage}_{scene}.json")
            path = archive / meta["folder"] / "prescreen.sqlite3"
            with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
                artifacts = {k: json.loads(v) for k, v in db.execute("select candidate_id,artifact from candidates")}
            for wire in sorted((archive / "wire").glob(f"model_{stage}_{scene}_*.start.json")):
                user = read(wire)["request"]["messages"][1]["content"]
                for old in json.loads(user.split("候选来源（JSON）：\n")[1]):
                    domain = old["domain"]
                    a = artifacts.pop(domain)
                    row = {"domain": domain, "search_hits": [SearchHit.model_validate(h) for h in a["hits"]]}
                    _, payload = prepare([row], ctx)
                    new, = json.loads(payload)
                    assessment = a["outcome"].get("assessment") or {}
                    before = assessment.get("decision")
                    claims = [Claim.model_validate(c) for c in assessment.get("claims", [])]
                    after = decide(ctx, domain, claims).model_dump() if before else None
                    visible = {f["id"]: f["text"] for f in new["fragments"]}
                    yield dict(stage=stage, scene=scene, domain=domain, status=a["outcome"]["prescreen_status"],
                               old=measure(ctx, old), new=measure(ctx, new), before=before, after=after,
                               supported=[dict(predicate=c.predicate, object=c.object, id=c.claim_id,
                                               same_fragment=visible.get(c.fragment_id) == c.passage)
                                          for c in claims if c.semantic_status == "supported"])
            if artifacts:
                raise ValueError("archive contains candidates without matching wire inputs")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    if args.output.resolve().is_relative_to(args.archive.resolve()):
        parser.error("choose a new path outside the frozen archive")
    rows = list(compare(args.archive))
    with args.output.open("x", encoding="utf8") as f:
        json.dump(rows, f, ensure_ascii=False, indent=2)
