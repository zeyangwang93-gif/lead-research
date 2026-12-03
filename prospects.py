"""Export supplier-scoped prospect records from completed discover.py profile runs."""
import argparse
import csv
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

from facts import Claim
from contact_preparation import readiness
from policy import Decision
from product_match import product_match
from schemas import ResearchContext
from sources import Fragment, SourceSnapshot, digest
from source_roles import directory_listing


def host(url):
    parsed = urlsplit(url)
    if parsed.scheme not in {"https", "http"} or not parsed.hostname or parsed.username is not None:
        raise ValueError("Invalid archived company URL")
    return parsed.hostname.lower().removeprefix("www.")


def observation(context, domain, artifact):
    outcome = artifact["outcome"]
    assessment = outcome.get("assessment") or {}
    sources = {}
    for record in artifact["sources"]:
        source = SourceSnapshot.model_validate(record)
        if (source.candidate_id != domain or record["source_id"] != source.source_id or
                any(host(u) != domain for u in (source.original_url, source.accessed_url) if u)):
            raise ValueError("Source identity mismatch")
        sources[source.source_id] = source
    fragments = {f.fragment_id: f for f in map(Fragment.model_validate, artifact["fragments"])}
    verified, other, matches = [], [], {}
    for record in assessment.get("claims", []):
        claim = Claim.model_validate(record)
        if claim.candidate_id != domain:
            raise ValueError("Claim belongs to another company")
        if not (claim.applicable and claim.located and claim.semantic_status == "supported"):
            other.append(record)
            continue
        source = sources.get(claim.source_id)
        span = fragments.get(claim.fragment_id)
        if (not source or not span or span.source_id != claim.source_id or span.start < 0 or
                not claim.passage.strip() or span.text != claim.passage or
                getattr(source, span.field)[span.start:span.end] != claim.passage):
            raise ValueError("Supported claim lacks its archived evidence")
        if source.kind == "search" and directory_listing(source.title, source.text):
            other.append(dict(record, applicable=False, semantic_status="needs_review",
                              issue="listed_company_identity", archived_semantic_status=claim.semantic_status))
            continue
        verified.append(dict(**record, evidence_url=source.accessed_url or source.original_url,
                             field=span.field, start=span.start, end=span.end))
        if claim.predicate in {"lists_product", "offers_product", "manufactures"}:
            matches[claim.claim_id] = product_match(context, claim.object).model_dump()

    decision = Decision.model_validate(assessment["decision"]) if assessment.get("decision") else None
    action = decision.next_action if decision else None
    unknowns = list(decision.gaps) if decision else ["product", "market", "customer_identity", "channel"]
    observation = {
        "prescreen_status": outcome["prescreen_status"], "prescreen_reason": outcome.get("prescreen_reason"),
        "verified_source_statements": verified, "unconfirmed_or_revoked_claims": other,
        "original_hits": artifact["hits"], "sources": list(s.model_dump() for s in sources.values()),
        "inferences": {"product_matches": matches, "archived_triage": assessment.get("decision")},
        "unknowns": list(dict.fromkeys([*unknowns, "current_purchase_demand"])),
        "research_action": action, "commercial_value": "unassessed",
    }
    observation["development"] = readiness(context, observation)
    observation["development_priority"] = observation["development"]["tier"]
    return observation


def read_run(directory):
    manifest = json.loads((directory / "run.json").read_text("utf8"))
    context = ResearchContext.model_validate(manifest["context"])
    scope = dict(supplier_id=context.supplier_id, product_id=context.product.product_id, mode=context.mode)
    if any(manifest[k] != v for k, v in scope.items()) or manifest["run_id"] != directory.name:
        raise ValueError("Run manifest identity mismatch")
    seed = (directory / manifest["candidates_file"]).resolve()
    if seed.parent != directory.resolve():
        raise ValueError("Candidate file outside run directory")
    sites = {}
    csv.field_size_limit(max(csv.field_size_limit(), 32 * 1024 * 1024))
    with seed.open(encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            domain = host(row["homepage"])
            if (domain != row["domain"] or domain in sites or row["run_id"] != manifest["run_id"] or
                    any(row[k] != v for k, v in scope.items())):
                raise ValueError("Candidate roster or scenario mismatch")
            sites[domain] = row["homepage"]
    uri = (directory / "prescreen.sqlite3").resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=30)) as db:
        db.execute("BEGIN")
        if db.execute("SELECT 1 FROM batches WHERE state != 'complete' LIMIT 1").fetchone():
            raise ValueError("Prescreen still incomplete")
        for key, domain, payload in db.execute("SELECT input_hash,candidate_id,artifact FROM candidates ORDER BY candidate_id"):
            artifact = json.loads(payload)
            if (domain not in sites or artifact["context"] != manifest["context"] or
                    artifact["candidate_id"] != domain or artifact["input_hash"] != key):
                raise ValueError("Candidate artifact or scenario mismatch")
            result = observation(context, domain, artifact)
            result.update(run_id=manifest["run_id"], prescreen_input_hash=key,
                          policy_version=artifact["rule_version"], context=context.model_dump())
            yield context, domain, sites.pop(domain), result
    if sites:
        raise ValueError("Candidate roster contains unarchived companies")


def export_runs(directories):
    prospects = {}
    for directory in sorted({Path(p).resolve() for p in directories}):
        for context, domain, homepage, result in read_run(directory):
            lead_id = digest([context.supplier_id, domain])
            lead = prospects.setdefault(lead_id, dict(prospect_id=lead_id, supplier_id=context.supplier_id,
                                        domain=domain, homepage=homepage, company_name=None, scenarios={}))
            scope = dict(product_id=context.product.product_id, mode=context.mode,
                         target_markets=sorted(set(m.strip().casefold() for m in context.target_markets)))
            scenario = lead["scenarios"].setdefault(digest(scope), dict(**scope, contact_channels=[],
                         outreach_status="not_started", observations={}))
            existing = scenario["observations"].setdefault(result["run_id"], result)
            if existing != result:
                raise ValueError("Conflicting copies of the same archived observation")
    return {"schema_version": 1, "prospects": sorted(prospects.values(), key=lambda l: (l["supplier_id"], l["domain"]))}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runs", type=Path, nargs="+", help="discover.py profile run directories")
    parser.add_argument("--output", type=Path, required=True, help="New JSON snapshot")
    args = parser.parse_args()
    try:
        data = export_runs(args.runs)
        encoded = json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with args.output.open("x", encoding="utf8") as stream:
            stream.write(encoded + "\n")
    except (KeyError, ValueError, OSError, sqlite3.Error) as exc:
        parser.exit(1, f"Export failed: {exc}\n")
    print(f"{len(data['prospects'])} prospects -> {args.output}")


if __name__ == "__main__":
    main()
