"""Durable candidate admission, wave plans and carried qualifications."""
import json

import contacts
from sources import SearchHit, digest

SCHEMA = """
CREATE TABLE search_campaigns(
 batch TEXT PRIMARY KEY REFERENCES outreach_batches(id),
 parent TEXT UNIQUE REFERENCES outreach_batches(id),
 campaign_target INTEGER NOT NULL, qualified_existing INTEGER NOT NULL,
 initial_remaining INTEGER NOT NULL, remaining_target INTEGER NOT NULL,
 per_wave_candidate_cap INTEGER NOT NULL, total_candidate_cap INTEGER NOT NULL,
 expansion_rounds_used INTEGER NOT NULL DEFAULT 0, baseline TEXT NOT NULL);
CREATE TABLE campaign_waves(batch TEXT NOT NULL REFERENCES search_campaigns(batch),
 wave INTEGER NOT NULL, plan TEXT NOT NULL, basis TEXT NOT NULL,
 PRIMARY KEY(batch,wave));
CREATE TABLE campaign_slots(batch TEXT NOT NULL REFERENCES search_campaigns(batch),
 domain TEXT NOT NULL, wave INTEGER NOT NULL, hits TEXT NOT NULL,
 PRIMARY KEY(batch,domain));
CREATE TABLE campaign_verifications(batch TEXT NOT NULL REFERENCES search_campaigns(batch),
 domain TEXT NOT NULL, entity TEXT, state TEXT NOT NULL, reason TEXT, run INTEGER,source_batch TEXT NOT NULL,
 PRIMARY KEY(batch,domain));
CREATE UNIQUE INDEX campaign_entity_checks ON campaign_verifications(batch,entity) WHERE entity IS NOT NULL;
CREATE TABLE campaign_aliases(batch TEXT NOT NULL, domain TEXT NOT NULL, entity TEXT NOT NULL,
 PRIMARY KEY(batch,domain), FOREIGN KEY(batch,domain) REFERENCES campaign_slots(batch,domain));
"""


def campaign(db,batch):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='search_campaigns'").fetchone():
        return None
    return db.execute("SELECT * FROM search_campaigns WHERE batch=?", (batch,)).fetchone()


def start(db,batch,parent,target,baseline,limits):
    existing=len({d["entity_id"] for d in baseline})
    gap=max(0,target-existing)
    wave=min(limits["per_wave_candidate_cap"],3*gap)
    total=min(limits["total_candidate_cap"],wave*(1+limits["expansions"]),limits["candidates"])
    db.execute("""INSERT INTO search_campaigns VALUES(?,?,?,?,?,?,?,?,0,?)""",
               (batch,parent,target,existing,gap,gap,wave,total,json.dumps(baseline)))


def carried(db,record):
    """Human restrictions and invalidated addresses always supersede the intake snapshot."""
    rows=[]
    for d in json.loads(record["baseline"]):
        entry=contacts.scenario_row(db,d["prospect_id"],d["scenario_id"])
        emails=sorted(set(d["emails"]) & set(entry["official_business_emails"]))
        if entry["entity_id"]==d["entity_id"] and entry["email_contactable_prospect"] and emails:
            rows.append(dict(d,emails=emails))
    return rows


def merge(record,existing,report):
    if not record:
        return report
    ids={d["entity_id"] for d in existing}
    added=[d for d in report["deliveries"] if d["entity_id"] not in ids]
    total=len(existing)+len(added)
    remaining=max(0,record["campaign_target"]-total)
    report.update(campaign_target=record["campaign_target"],qualified_existing=len(existing),qualified_new=len(added),
                  remaining_target=remaining,remaining=remaining,target_remaining=remaining,
                  per_wave_candidate_cap=record["per_wave_candidate_cap"],total_candidate_cap=record["total_candidate_cap"],
                  expansion_rounds_used=record["expansion_rounds_used"],parent_batch=record["parent"],
                  deliveries=existing+added,qualified_entity_ids=sorted(ids|{d["entity_id"] for d in added}),
                  qualified_count=total,email_contactable_prospects=total)
    report["others"]=[x for x in report["others"] if tuple(x["pair"]) not in
                      {(d["prospect_id"],d["scenario_id"]) for d in existing}]
    return report


def known_entity(db,ctx,domain):
    rows=db.execute("SELECT DISTINCT entity FROM operator_evidence_current WHERE lead=?",
                    (digest([ctx.supplier_id,domain]),)).fetchall()
    return rows[0][0] if len(rows)==1 else None


def admit(db,record,domain,wave,hits,ctx):
    """Reserve a unique slot before screening. Interrupted admissions keep their wave."""
    batch=record["batch"]
    old=db.execute("SELECT wave FROM campaign_slots WHERE batch=? AND domain=?",(batch,domain)).fetchone()
    if old:
        return old[0]==wave
    baseline=json.loads(record["baseline"])
    entity=known_entity(db,ctx,domain)
    if domain in {x["domain"] for x in baseline} or entity in {x["entity_id"] for x in baseline}:
        return False
    if entity and db.execute("""SELECT 1 FROM outreach_candidates c JOIN operator_evidence_current o ON o.lead=c.lead
            WHERE c.batch=? AND o.entity=? AND NOT EXISTS (SELECT 1 FROM operator_evidence_current x
            WHERE x.lead=c.lead AND x.entity<>o.entity)""",(batch,entity)).fetchone():
        return False
    parent=record["parent"]
    if parent and db.execute("SELECT 1 FROM outreach_candidates WHERE batch=? AND domain=?",(parent,domain)).fetchone():
        if not db.execute("SELECT 1 FROM targeted_verification WHERE batch=? AND domain=? AND state='pending'",(parent,domain)).fetchone():
            return False
    total,in_wave=db.execute("SELECT count(*),coalesce(sum(wave=?),0) FROM campaign_slots s WHERE batch=? AND NOT EXISTS(SELECT 1 FROM campaign_aliases a WHERE a.batch=s.batch AND a.domain=s.domain)",
                             (wave,batch)).fetchone()
    if total>=record["total_candidate_cap"] or in_wave>=record["per_wave_candidate_cap"]:
        return False
    db.execute("INSERT INTO campaign_slots VALUES(?,?,?,?)",(batch,domain,wave,json.dumps([h.model_dump() for h in hits])))
    return True


def backlog(db,batch,wave,seen):
    pool={}
    for row in db.execute("SELECT domain,hits FROM search_priorities WHERE batch=? AND round<=? ORDER BY round,score DESC,rowid",(batch,wave)):
        if row["domain"] not in seen:
            pool.setdefault(row["domain"],[SearchHit.model_validate(h) for h in json.loads(row["hits"])])
    return pool


def reassess_saved_pages(db,batch,pages=None):
    from bs4 import BeautifulSoup
    from contact_preparation import mailbox_evidence
    from outreach_identity import operator_evidence
    from source_roles import directory_listing
    from sources import SourceSnapshot
    if pages is None:
        pages={}
        for row in db.execute("SELECT response FROM outreach_calls WHERE batch=? AND service='http' AND state='settled'",(batch,)):
            saved=json.loads(row[0])
            if saved.get("status")==200 and "text/html" in saved["headers"].get("content-type",""):
                pages[saved["event"]["url"]]=saved["body"]
    saved = db.execute("SELECT context FROM outreach_criteria WHERE batch=?", (batch,)).fetchone()
    markets = json.loads(saved[0])["target_markets"] if saved else None
    for row in db.execute("""SELECT p.domain,a.*,r.details FROM lookup_attempts a JOIN prospects p ON p.id=a.lead
            JOIN channel_runs r ON r.id=json_extract(a.detail,'$.run_id') WHERE a.task=? ORDER BY a.id""",(batch,)):
        report={"mailboxes":[],"operators":[]}
        detail=json.loads(row["details"])
        for visit in detail["visits"]:
            url=visit["final_url"]
            soup=BeautifulSoup(pages[url],"lxml")
            title=soup.title.get_text(" ",strip=True) if soup.title else ""
            # Preserve original observation times, including on pages without an email.
            evidence=db.execute("SELECT observed_at FROM email_evidence WHERE run=? AND final_url=? LIMIT 1",
                (json.loads(row["detail"])["run_id"],url)).fetchone()
            source=SourceSnapshot(kind="page",candidate_id=row["domain"],original_url=visit["url"],accessed_url=url,
                title=title,text=soup.get_text(" ",strip=True),observed_at=evidence[0] if evidence else detail["started_at"])
            directory=bool(directory_listing(title,source.text))
            report["operators"].extend([dict(ambiguous=True)] if directory else operator_evidence(source,soup,markets))
            report["mailboxes"].extend(dict(m,directory=directory) for m in mailbox_evidence(row["domain"],source,soup))
        contacts.persist_identity_and_mail(db,row["lead"],row["scene"],json.loads(row["detail"])["run_id"],report,reassess=True)
