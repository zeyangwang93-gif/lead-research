"""Prepare prospects and maintain first-party contact channels in a local SQLite database."""
from uuid import uuid4
from outreach_store import migrate, campaign_for, mailbox_campaign, ManualHttpMeter
from outreach_identity import qualification, assess_mailboxes
import argparse
import json
import sqlite3
from collections import Counter
from contextlib import closing, contextmanager
from pathlib import Path
from urllib.parse import urlsplit, unquote

from market_rules import legal_terms
from contact_preparation import CONTACT_TERMS, FINDABLE, LEGACY_STATUS, TIERS, find_channels, legacy_readiness, readiness
from profiles import load_context
from prospects import host
from schemas import ResearchContext
from sources import SourceSnapshot, digest, utc_now
from contact_preparation import EMAIL_RE, SALES, GENERAL, PURCHASING, mailbox_role


SCHEMA = """
CREATE TABLE IF NOT EXISTS prospects (
    id TEXT PRIMARY KEY, supplier TEXT NOT NULL, domain TEXT NOT NULL, homepage TEXT NOT NULL,
    do_not_contact INTEGER NOT NULL DEFAULT 0, UNIQUE(supplier, domain)
);
CREATE TABLE IF NOT EXISTS scenarios (
    prospect_id TEXT NOT NULL REFERENCES prospects(id), id TEXT NOT NULL, scope TEXT NOT NULL,
    review TEXT NOT NULL DEFAULT 'pending',
    PRIMARY KEY(prospect_id, id)
);
CREATE TABLE IF NOT EXISTS readiness (
    prospect_id TEXT NOT NULL, scenario_id TEXT NOT NULL, run_id TEXT NOT NULL,
    result TEXT NOT NULL,
    PRIMARY KEY(prospect_id, scenario_id, run_id),
    FOREIGN KEY(prospect_id, scenario_id) REFERENCES scenarios(prospect_id, id)
);
CREATE TABLE IF NOT EXISTS state_events (
    id INTEGER PRIMARY KEY, prospect_id TEXT NOT NULL REFERENCES prospects(id),
    scenario_id TEXT, field TEXT NOT NULL, value TEXT NOT NULL,
    reason TEXT NOT NULL, recorded_at TEXT NOT NULL,
    FOREIGN KEY(prospect_id, scenario_id) REFERENCES scenarios(prospect_id, id)
);
CREATE TABLE IF NOT EXISTS channel_runs (
    id INTEGER PRIMARY KEY, prospect_id TEXT NOT NULL, scenario_id TEXT NOT NULL,
    status TEXT NOT NULL, details TEXT NOT NULL,
    FOREIGN KEY(prospect_id, scenario_id) REFERENCES scenarios(prospect_id, id)
);
CREATE TABLE IF NOT EXISTS channels (
    prospect_id TEXT NOT NULL REFERENCES prospects(id), kind TEXT NOT NULL, value TEXT NOT NULL,
    department TEXT, first_seen TEXT NOT NULL, verification TEXT NOT NULL, deliverability TEXT NOT NULL,
    PRIMARY KEY(prospect_id, kind, value)
);
CREATE TABLE IF NOT EXISTS channel_sources (
    run_id INTEGER NOT NULL REFERENCES channel_runs(id),
    prospect_id TEXT NOT NULL, kind TEXT NOT NULL, value TEXT NOT NULL,
    source_url TEXT NOT NULL, requested_url TEXT NOT NULL, discovered_at TEXT NOT NULL,
    PRIMARY KEY(run_id, kind, value, source_url),
    FOREIGN KEY(prospect_id, kind, value) REFERENCES channels(prospect_id, kind, value)
);
"""


@contextmanager
def database(path, *, read_only=False):
    from database_safety import live_path, readonly, validate_write
    from outreach_store import require_current
    if read_only:
        with closing(readonly(path)) as db:
            yield db
        return
    memory = str(path) == ':memory:'
    if not memory:
        path = validate_write(path)
    formal = not memory and live_path(path)
    if formal:
        with closing(readonly(path)) as current:
            require_current(current)
    with closing(sqlite3.connect(path, timeout=30)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        if not formal:
            migrate(db,bootstrap=SCHEMA)
        with db:
            yield db


def dump(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def market_scope(markets):
    return sorted({market.strip().casefold() for market in markets})


def import_snapshot(db, snapshot, profiles_dir=None, *, rule="layered"):
    if snapshot["schema_version"] != 1:
        raise ValueError("Unsupported prospect snapshot")
    evaluate = {"layered": readiness, "legacy": legacy_readiness}[rule]
    for prospect in snapshot["prospects"]:
        supplier, domain, homepage = (prospect[k] for k in ("supplier_id", "domain", "homepage"))
        lead_id = digest([supplier, domain])
        if prospect["prospect_id"] != lead_id or host(homepage) != domain:
            raise ValueError("Invalid prospect identity")
        db.execute("INSERT INTO prospects(id,supplier,domain,homepage) VALUES(?,?,?,?) ON CONFLICT(id) DO NOTHING",
                   (lead_id, supplier, domain, homepage))
        for scene_id, scene in prospect["scenarios"].items():
            scope = {k: scene[k] for k in ("product_id", "mode", "target_markets")}
            if scene_id != digest(scope):
                raise ValueError("Invalid scenario identity")
            db.execute("INSERT INTO scenarios(prospect_id,id,scope) VALUES(?,?,?) ON CONFLICT DO NOTHING",
                       (lead_id, scene_id, dump(scope)))
            active = load_context(supplier, scope["product_id"], scope["mode"], profiles_dir) if profiles_dir else None
            for run_id, obs in scene["observations"].items():
                archived = ResearchContext.model_validate(obs["context"])
                if (run_id != obs["run_id"] or archived.supplier_id != supplier or
                        archived.product.product_id != scope["product_id"] or archived.mode != scope["mode"] or
                        market_scope(archived.target_markets) != scope["target_markets"]):
                    raise ValueError("Observation belongs to a different scenario")
                if active and (market_scope(active.target_markets) != scope["target_markets"]
                               or active.exclusions != archived.exclusions
                               or active.target_customer_types != archived.target_customer_types):
                    raise ValueError("Current profile changes market, customer types or exclusions; import archived criteria")
                context = active or archived
                verified = obs["verified_source_statements"]
                sources = {}
                for item in obs["sources"]:
                    source = SourceSnapshot.model_validate(item)
                    if (source.candidate_id != domain or item["source_id"] != source.source_id or
                            any(host(u) != domain for u in (source.original_url, source.accessed_url) if u)):
                        raise ValueError("Source belongs to another company or snapshot")
                    sources[source.source_id] = source
                for fact in verified:
                    source = sources.get(fact["source_id"])
                    field, start, end = fact["field"], fact["start"], fact["end"]
                    if (not source or source.candidate_id != domain or fact["candidate_id"] != domain or
                            fact["semantic_status"] != "supported" or not (fact["located"] and fact["applicable"]) or
                            field not in {"title", "text"} or not 0 <= start < end or
                            getattr(source, field)[start:end] != fact["passage"] or
                            (source.accessed_url or source.original_url) != fact["evidence_url"] or
                            (fact["evidence_url"] and host(fact["evidence_url"]) != domain)):
                        raise ValueError("Invalid source statement in prospect export")
                result = evaluate(context, obs)
                result.setdefault("rule_version", "contact-preparation-v1")
                result["email_preparation"] = {"status": "not_assessed"}
                result["profile_hash"] = digest(context.model_dump())
                result["profile"] = context.model_dump()
                result["company_name"] = prospect.get("company_name")
                result["email_leads"] = [
                    dict(value=email, source_url=s.original_url, observed_at=s.observed_at)
                    for s in sources.values() if s.original_url and s.observed_at
                    for email in sorted(set(EMAIL_RE.findall(s.text.lower())))
                    if email.endswith("@" + domain) and email.partition("@")[0] in SALES | GENERAL | PURCHASING
                ]
                result["archived_unknowns"] = obs["unknowns"]
                result["prescreen_status"] = obs["prescreen_status"]
                if obs.get("prescreen_reason"):
                    result["prescreen_reason"] = obs["prescreen_reason"]
                result["revoked_claim_ids"] = [f["claim_id"] for f in obs["unconfirmed_or_revoked_claims"]
                                                if f["semantic_status"] == "revoked"]
                ids = set(result["product_claim_ids"] + result["business_claim_ids"] +
                          result["counter_claim_ids"] + result.get("market_claim_ids", []))
                result["evidence"] = [dict(f, observed_at=sources[f["source_id"]].observed_at)
                                      for f in verified if f["claim_id"] in ids]
                first_seen = {s.accessed_url or s.original_url: s.observed_at for s in sources.values()}
                for clue in result.get("search_clues", []):
                    clue["observed_at"] = first_seen.get(clue["url"])
                result["contact_seeds"] = sorted({h["url"] for h in obs["original_hits"] if h.get("url")
                    and any(t in urlsplit(h["url"]).path.casefold() for t in (*CONTACT_TERMS, *legal_terms(context.target_markets)))
                    and host(h["url"]) == domain})
                db.execute("""INSERT INTO readiness VALUES(?,?,?,?) ON CONFLICT DO UPDATE SET result=excluded.result""",
                           (lead_id, scene_id, run_id, dump(result)))


def scenario_row(db, lead_id, scene_id):
    row = db.execute("""SELECT p.*, s.id AS scenario_id, s.review, s.scope FROM prospects p JOIN scenarios s
                       ON p.id=s.prospect_id WHERE p.id=? AND s.id=?""", (lead_id, scene_id)).fetchone()
    if row is None:
        raise ValueError("Unknown prospect and scenario")
    records = [dict(run_id=r["run_id"], **json.loads(r["result"])) for r in db.execute(
        "SELECT run_id,result FROM readiness WHERE prospect_id=? AND scenario_id=? ORDER BY run_id", (lead_id, scene_id))]
    revoked = {claim for r in records for claim in r["revoked_claim_ids"]}
    directory_urls = {s["url"] for r in records for s in r.get("directory_sources", []) if s["url"]}
    usable = []
    for item in records:
        state = LEGACY_STATUS.get(item["status"], item["status"])
        if directory_urls and state in FINDABLE:
            cited = {s["url"] for s in item.get("search_clues", [])}
            cited.update(f["evidence_url"] for f in item.get("evidence", []) if f.get("evidence_url"))
            if cited and cited <= directory_urls:
                continue
        supporting_ids = (item["product_claim_ids"] + item["business_claim_ids"] + item.get("market_claim_ids", [])
                          if state in FINDABLE else item["counter_claim_ids"])
        if not revoked.intersection(supporting_ids):
            usable.append(state)
    positives = FINDABLE.intersection(usable)
    conflict = any(r["reason"] == "conflicting_evidence" for r in records)
    if positives and "unrelated" not in usable and not conflict:
        status = "ready_to_find_contact" if "ready_to_find_contact" in positives else "find_contact_with_review"
    elif "unrelated" in usable and not positives and not conflict:
        status = "unrelated"
    elif usable and set(usable) == {"technical_failure"}:
        status = "technical_failure"
    else:
        status = "needs_evidence"
    unsubscribe = db.execute("""SELECT value FROM state_events WHERE prospect_id=? AND field='unsubscribe'
                                 ORDER BY id DESC LIMIT 1""", (lead_id,)).fetchone()
    unsubscribed = bool(unsubscribe and unsubscribe["value"] == "true")
    restricted = bool(row["do_not_contact"] or unsubscribed or row["review"] == "declined")
    counts = Counter((c["verification"],c["deliverability"]) for c in scenario_channels(db,lead_id,scene_id))
    verification = [dict(verification=v,deliverability=d,channels=n) for (v,d),n in sorted(counts.items())]
    entry = dict(row) | {
        "preparation": status, "tier": TIERS[status], "scope": json.loads(row["scope"]), "observations": records,
        "state_version": db.execute("SELECT coalesce(max(id),0) FROM state_events WHERE prospect_id=?", (lead_id,)).fetchone()[0],
        "contact_restricted": restricted, "unsubscribed": unsubscribed, "channel_verification": verification,
        "email_preparation": {"status": "blocked" if restricted or status == "unrelated" else "not_assessed"},
    }

    if db.execute("SELECT 1 FROM sqlite_master WHERE name='outreach_schema'").fetchone():
        entry.update(qualification(db,entry))
        lookup=db.execute("SELECT state FROM lookup_attempts WHERE lead=? AND scene=? ORDER BY id DESC LIMIT 1",
                          (lead_id,scene_id)).fetchone()
        last=db.execute("SELECT status FROM channel_runs WHERE prospect_id=? AND scenario_id=? ORDER BY id DESC LIMIT 1",
                        (lead_id,scene_id)).fetchone()
        entry["lookup_state"]=lookup[0] if lookup else ("not_started" if not last else
            "completed" if last[0] in ("found","not_found","reused") else last[0])
    return entry


def list_scenarios(db):
    return [scenario_row(db, lead_id, scene_id) for lead_id, scene_id in db.execute(
        "SELECT prospect_id,id FROM scenarios ORDER BY prospect_id,id")]


def set_state(db, lead_id, scene_id, *, review=None, block=None, unsubscribe=None, reason, expected_state_version=None):
    if not reason.strip():
        raise ValueError("A reason is required")
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    entry = scenario_row(db, lead_id, scene_id)
    if expected_state_version is not None and expected_state_version != entry["state_version"]:
        raise ValueError("记录已变化或缺少当前版本，请刷新并重新确认")
    if (block is not None or unsubscribe is not None) and expected_state_version is None:
        raise ValueError("记录已变化或缺少当前版本，请刷新并重新确认")
    if review is not None and entry["review"] != review:
        db.execute("UPDATE scenarios SET review=? WHERE prospect_id=? AND id=?", (review, lead_id, scene_id))
        db.execute("INSERT INTO state_events VALUES(NULL,?,?,?,?,?,?)",
                   (lead_id, scene_id, "review", review, reason, utc_now()))
    if block is not None and bool(entry["do_not_contact"]) != block:
        db.execute("UPDATE prospects SET do_not_contact=? WHERE id=?", (int(block), lead_id))
        db.execute("INSERT INTO state_events VALUES(NULL,?,?,?,?,?,?)",
                   (lead_id, None, "do_not_contact", str(block).lower(), reason, utc_now()))
    if unsubscribe is not None and entry["unsubscribed"] != unsubscribe:
        db.execute("INSERT INTO state_events VALUES(NULL,?,?,?,?,?,?)",
                   (lead_id, None, "unsubscribe", str(unsubscribe).lower(), reason, utc_now()))


def scenario_channels(db, lead_id, scene_id):
    rows = db.execute("""SELECT c.*, s.source_url,s.requested_url,s.discovered_at FROM channel_sources s
        JOIN channels c USING(prospect_id,kind,value) JOIN channel_runs r ON r.id=s.run_id
        WHERE r.prospect_id=? AND s.prospect_id=? AND r.scenario_id=? AND s.discovered_at!=''
        AND c.verification='official_site_listed'
        AND NOT EXISTS (SELECT 1 FROM state_events e WHERE e.prospect_id=c.prospect_id
        AND e.field='invalid_channel' AND e.value=c.value)
        ORDER BY s.discovered_at DESC,s.run_id DESC,c.kind,c.value""", (lead_id, lead_id, scene_id))
    domain = db.execute("SELECT domain FROM prospects WHERE id=?", (lead_id,)).fetchone()[0]
    records = {}
    for row in rows:
        if host(row["source_url"]) == domain:
            records.setdefault((row["kind"], row["value"]), dict(row))
    return list(records.values())


def collect_for_scenario(db, lead_id, scene_id, *, pages, requests, probe=False, refresh=False,request_meter=None,task=None,homepage=None,targeted=False,markets=None):
    entry = scenario_row(db, lead_id, scene_id)
    if entry["contact_restricted"]:
        raise ValueError("Company suppressed or scenario declined")
    review=None
    if targeted and task and request_meter and entry["tier"]=="C":
        from candidate_priority import pending_for_task
        review=pending_for_task(db,task,entry["domain"])
    if entry["preparation"] not in FINDABLE and not review:
        raise ValueError("Scenario is not eligible for channel discovery; resolve eligibility evidence first")
    seeds = sorted({url for r in entry["observations"] for url in r["contact_seeds"]})
    if review and host(review["url"])==entry["domain"]:
        seeds=list(dict.fromkeys([review["url"],*seeds]))
    cached = scenario_channels(db, lead_id, scene_id)
    if not refresh and entry.get("email_contactable_prospect"):
        return dict(status="reused",lookup_state="completed", requests=[], errors=[], pages=[], channels=cached, paid_api_cost_usd=0)
    own_transaction=not db.in_transaction
    if request_meter is None:
        campaign=campaign_for(db,lead_id,scene_id)
        if campaign and not own_transaction:
            raise ValueError("Commit caller changes before starting a metered website lookup")
        if own_transaction:
            campaign=campaign or mailbox_campaign(db,lead_id,scene_id,entry["supplier"])
            task=task or str(uuid4())
            db.execute("INSERT OR IGNORE INTO outreach_tasks VALUES(?,?)",(task,campaign))
            request_meter=ManualHttpMeter(db,campaign,entry["domain"],task)
    previous=None
    if targeted:
        previous=db.execute("""SELECT a.id FROM lookup_attempts a JOIN outreach_tasks old ON old.task=a.task
            JOIN outreach_tasks current ON current.batch=old.batch
            WHERE current.task=? AND a.lead=? AND a.scene=? AND a.state IN ('running','unknown')
            ORDER BY a.id DESC LIMIT 1""",(task,lead_id,scene_id)).fetchone()
    if previous:
        attempt=previous[0]
        db.execute("UPDATE lookup_attempts SET state='running',finished=NULL WHERE id=?",(attempt,))
    else:
        attempt=db.execute("INSERT INTO lookup_attempts(lead,scene,task,state,detail,started) VALUES(?,?,?,'running','{}',?)",
                           (lead_id,scene_id,task,utc_now())).lastrowid
    if own_transaction:
        db.commit()
    try:
        report=find_channels(homepage or entry["homepage"],entry["domain"],seeds,pages=min(pages,4),requests=requests,
                             markets=markets or entry["scope"]["target_markets"],
                             **({"request_meter":request_meter} if request_meter else {}),**({"targeted":True} if targeted else {}))
        if not db.in_transaction:
            db.execute("BEGIN IMMEDIATE")
        db.execute("SAVEPOINT save_channels")
        try:
            result=save_channel_report(db,lead_id,scene_id,report,pages=min(pages,4),requests=requests)
        except BaseException:
            db.execute("ROLLBACK TO save_channels")
            db.execute("RELEASE save_channels")
            raise
        db.execute("RELEASE save_channels")
    except Exception as exc:
        db.execute("UPDATE lookup_attempts SET state='unknown',detail=?,finished=? WHERE id=?",
                   (dump({"error":type(exc).__name__}),utc_now(),attempt))
        if own_transaction:
            db.commit()
        raise
    db.execute("UPDATE lookup_attempts SET state=?,detail=?,finished=? WHERE id=?",
               (result["lookup_state"],dump({"run_id":result["run_id"]}),utc_now(),attempt))
    return result


def save_channel_report(db, lead_id, scene_id, report, *, pages, requests):
    if any(e.get("stop_reason") for e in report["errors"]):
        status = "unknown" if any(e.get("stop_reason")=="unknown_cost" for e in report["errors"]) else "incomplete"
    elif any(e.get("stage")=="robots" for e in report["errors"]):
        status="incomplete"
    elif report["errors"]:
        status = "incomplete" if report.get("pages") else "technical_failure"
    elif report["channels"]:
        status = "found"
    else:
        status = "not_found"
    details = {k: v for k, v in report.items() if k != "channels"} | {"page_limit": pages, "request_limit": requests}
    run_id = db.execute("INSERT INTO channel_runs VALUES(NULL,?,?,?,?)",
                       (lead_id, scene_id, status, dump(details))).lastrowid
    for channel in report["channels"]:
        key = (lead_id, channel["kind"], channel["value"])
        db.execute("INSERT INTO channels VALUES(?,?,?,?,?,?,?) ON CONFLICT DO NOTHING",
                   (*key, channel["department"], channel["discovered_at"],
                    channel["verification"], channel["deliverability"]))
        db.execute("INSERT INTO channel_sources VALUES(?,?,?,?,?,?,?) ON CONFLICT DO NOTHING",
                   (run_id, *key, channel["source_url"], channel["requested_url"], channel["discovered_at"]))
    persist_identity_and_mail(db,lead_id,scene_id,run_id,report)
    return dict(run_id=run_id, status=status,lookup_state=status if status in ("incomplete","technical_failure","unknown") else "completed", **report)


def persist_identity_and_mail(db,lead_id,scene_id,run_id,report,*,reassess=False):
    for operator in report.get("operators",[]):
        if operator.get("ambiguous"):
            db.execute("INSERT OR IGNORE INTO operator_conflicts VALUES(?)",(lead_id,))
            continue
        db.execute("INSERT OR IGNORE INTO outreach_entities VALUES(?,?)",(operator["entity_id"],operator["registration"]))
        db.execute("INSERT OR IGNORE INTO operator_sources VALUES(?,?,?,?,?,?,?)",(lead_id,operator["entity_id"],
                   operator["name"],operator["url"],operator["snippet"],operator["observed"],operator["fingerprint"]))
        db.execute("INSERT OR IGNORE INTO operator_attributes VALUES(?,?,?,?,?,?,?,?,?,?)",
                   (lead_id,operator["entity_id"],operator["url"],operator["fingerprint"],
                    *(operator.get(k) for k in ("legal_form","vat_id","tax_number","commercial_register","register_court","declaration"))))
    scene=scenario_row(db,lead_id,scene_id)
    entity=scene.get("entity_id")
    observed={s.get("entity_id") for s in report.get("operators",[])}
    if observed!={entity}:
        entity=None
    for item,assessment in assess_mailboxes(scene["domain"],entity,report.get("operators",[]),report.get("mailboxes",[])):
        email=item["email"]
        raw=item["raw_evidence_snippet"]
        if (not EMAIL_RE.fullmatch(email) or not item["observed_at"] or not item["snapshot_hash"] or
                any(host(item[k])!=scene["domain"] for k in ("source_url","final_url"))):
            raise ValueError("Invalid official mailbox provenance")
        if item["source_type"]=="mailto":
            valid=raw[:7].lower()=="mailto:" and unquote(raw[7:].split("?",1)[0]).casefold()==email
        else:
            valid=item["source_type"]=="page_text" and email in {m.casefold() for m in EMAIL_RE.findall(raw)}
        if not valid:
            raise ValueError("Mailbox missing from original evidence")
        keys=(run_id,email,item["final_url"],item["source_type"],raw)
        if not reassess:
            db.execute("""INSERT INTO email_evidence(run,prospect_id,entity_id,email,email_type,source_url,final_url,page_title,
                       source_type,raw_evidence_snippet,observed_at,snapshot_hash,verification_status)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",(run_id,lead_id,assessment["entity_id"],email,assessment["email_type"],
                       *[item[k] for k in ("source_url","final_url","page_title","source_type","raw_evidence_snippet","observed_at","snapshot_hash")],
                       assessment["verification_status"]))
        elif not db.execute("""SELECT 1 FROM email_evidence WHERE run=? AND email=? AND final_url=? AND source_type=?
                            AND raw_evidence_snippet=? AND snapshot_hash=?""",(*keys,item["snapshot_hash"])).fetchone():
            raise ValueError("复核证据无法与历史来源指纹匹配")
        db.execute("""INSERT OR REPLACE INTO mailbox_assessments VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                   (*keys,*(assessment[k] for k in ("entity_id","verification_status","email_type","email_purpose",
                     "outreach_suitability","page_host","email_host","identity_url","official_email_found"))))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, type=Path)
    sub = parser.add_subparsers(dest="command", required=True)
    ingest = sub.add_parser("import")
    ingest.add_argument("snapshot", type=Path)
    ingest.add_argument("--profiles-dir", type=Path, help="Re-evaluate lexical product evidence using current catalogue")
    ingest.add_argument("--rule", choices=("layered", "legacy"), default="layered",
                        help="Use legacy only for replay in a separate database")
    sub.add_parser("list")
    shortlist = sub.add_parser("cohort", help="保存最多五个可查渠道的潜客与场景 ID，供草稿和 Excel 使用")
    for key in ("supplier","product","mode"):
        shortlist.add_argument("--"+key, required=True)
    shortlist.add_argument("--output", type=Path, required=True)
    shortlist.add_argument("--domain", action="append", help="只选择指定域名，可重复")
    state = sub.add_parser("state")
    state.add_argument("prospect_id")
    state.add_argument("scenario_id")
    state.add_argument("--review", choices=("pending", "approved", "declined"))
    state.add_argument("--restriction", choices=("block", "unblock"))
    state.add_argument("--subscription", choices=("unsubscribe", "resubscribe"))
    state.add_argument("--reason", required=True)
    state.add_argument("--expected-state-version", type=int)
    state.add_argument("--note")
    state.add_argument("--followup", choices=("not_started", "reviewing", "in_progress", "closed"))
    state.add_argument("--invalidate-channel", help="明确无效的历史渠道值")
    fetch = sub.add_parser("find")
    fetch.add_argument("prospect_id")
    fetch.add_argument("scenario_id")
    fetch.add_argument("--pages", type=int, choices=range(1, 6), default=3)
    fetch.add_argument("--requests", type=int, choices=range(1, 13), default=8)
    fetch.add_argument("--probe", action="store_true", help="Deprecated; channel discovery always checks eligibility")
    fetch.add_argument("--refresh", action="store_true", help="显式重新访问官网")
    show = sub.add_parser("channels")
    show.add_argument("prospect_id")
    history = sub.add_parser("history", help="Show state changes and contact crawl records")
    history.add_argument("prospect_id")
    args = parser.parse_args()
    if args.command == "state" and not (args.review or args.restriction or args.subscription or args.note is not None
                                        or args.followup or args.invalidate_channel):
        parser.error("Choose a review state, contact restriction or subscription change")
    if args.command != "import" and not args.db.is_file():
        parser.error("Import a prospect snapshot first")
    try:
        args.db.parent.mkdir(parents=True, exist_ok=True)
        with database(args.db,read_only=args.command in ("list","cohort","channels","history")) as db:
            if args.command == "import":
                import_snapshot(db, json.loads(args.snapshot.read_text("utf8")), args.profiles_dir, rule=args.rule)
                result = Counter(r["preparation"] for r in list_scenarios(db))
                if args.rule == "legacy":
                    legacy_names = {current: old for old, current in LEGACY_STATUS.items()}
                    result = {legacy_names.get(status, status): count for status, count in result.items()}
            elif args.command == "list":
                result = list_scenarios(db)
            elif args.command == "cohort":
                selected = [r for r in list_scenarios(db) if r["supplier"]==args.supplier
                            and r["scope"]["product_id"]==args.product and r["scope"]["mode"]==args.mode
                            and r["tier"] in {"A","B"} and not r["contact_restricted"]
                            and (not args.domain or r["domain"] in args.domain)]
                selected.sort(key=lambda r:(r["tier"],r["domain"],r["scenario_id"]))
                result = [[r["id"],r["scenario_id"]] for r in selected[:5]]
                if not result:
                    raise ValueError("所选场景没有符合条件的企业")
                with args.output.open("x",encoding="utf8") as stream:
                    json.dump(result,stream)
            elif args.command == "state":
                set_state(db, args.prospect_id, args.scenario_id, review=args.review, reason=args.reason, expected_state_version=args.expected_state_version,
                          block=(args.restriction == "block") if args.restriction else None,
                          unsubscribe=(args.subscription == "unsubscribe") if args.subscription else None)
                for field,value in (("note",args.note), ("followup",args.followup),
                                    ("invalid_channel",args.invalidate_channel)):
                    if value is not None:
                        db.execute("INSERT INTO state_events VALUES(NULL,?,?,?,?,?,?)",
                                   (args.prospect_id,args.scenario_id,field,value,args.reason,utc_now()))
                result = scenario_row(db, args.prospect_id, args.scenario_id)
            elif args.command == "find":
                result = collect_for_scenario(db, args.prospect_id, args.scenario_id, pages=args.pages,
                                              requests=args.requests, probe=args.probe, refresh=args.refresh)
            elif args.command == "history":
                result = {
                    "state_events": [dict(r) for r in db.execute(
                        "SELECT * FROM state_events WHERE prospect_id=? ORDER BY id", (args.prospect_id,))],
                    "channel_runs": [dict(r) | {"details": json.loads(r["details"])} for r in db.execute(
                        "SELECT * FROM channel_runs WHERE prospect_id=? ORDER BY id", (args.prospect_id,))],
                }
            else:
                result = [dict(r) for r in db.execute("""SELECT c.*, s.source_url, s.requested_url, s.discovered_at,
                    r.scenario_id, s.run_id FROM channels c JOIN channel_sources s USING(prospect_id,kind,value)
                    JOIN channel_runs r ON r.id=s.run_id WHERE c.prospect_id=? ORDER BY c.kind,c.value,s.run_id""",
                    (args.prospect_id,))]
    except (OSError, KeyError, ValueError, sqlite3.Error) as exc:
        parser.exit(1, f"{exc}\n")
    print(json.dumps(result, ensure_ascii=True, indent=2))


if __name__ == "__main__":
    main()
