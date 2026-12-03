"""Additive outreach schema and transaction-scoped batch accounting."""
import json
import math
import sqlite3

from sources import digest, utc_now

DDL = """
CREATE TABLE outreach_candidates(batch TEXT NOT NULL REFERENCES outreach_batches(id),domain TEXT NOT NULL,lead TEXT,scene TEXT,result TEXT NOT NULL,
 PRIMARY KEY(batch,domain));
CREATE TABLE outreach_entities(id TEXT PRIMARY KEY, registration TEXT NOT NULL UNIQUE);
CREATE TABLE operator_sources(lead TEXT REFERENCES prospects(id), entity TEXT REFERENCES outreach_entities(id),
 name TEXT NOT NULL, url TEXT NOT NULL, snippet TEXT NOT NULL, observed TEXT NOT NULL, fingerprint TEXT NOT NULL,
 PRIMARY KEY(lead,entity,url,fingerprint));
CREATE INDEX operators_by_entity ON operator_sources(entity);
CREATE INDEX candidate_scenarios ON outreach_candidates(lead,scene);
CREATE TABLE lookup_attempts(id INTEGER PRIMARY KEY,lead TEXT NOT NULL,scene TEXT NOT NULL,task TEXT,
 state TEXT NOT NULL,detail TEXT NOT NULL,started TEXT NOT NULL,finished TEXT);
CREATE TABLE operator_conflicts(lead TEXT PRIMARY KEY REFERENCES prospects(id));
CREATE VIEW operator_evidence_current AS SELECT * FROM operator_sources WHERE lead NOT IN (SELECT lead FROM operator_conflicts);
CREATE TABLE email_evidence(run INTEGER REFERENCES channel_runs(id), prospect_id TEXT REFERENCES prospects(id),
 entity_id TEXT REFERENCES outreach_entities(id), email TEXT NOT NULL, email_type TEXT NOT NULL, source_url TEXT NOT NULL,
 final_url TEXT NOT NULL,page_title TEXT NOT NULL,source_type TEXT NOT NULL,raw_evidence_snippet TEXT NOT NULL,
 observed_at TEXT NOT NULL,snapshot_hash TEXT NOT NULL,verification_status TEXT NOT NULL,
 deliverability TEXT NOT NULL DEFAULT 'not_tested',marketing_basis TEXT NOT NULL DEFAULT 'unknown',
 PRIMARY KEY(run,email,final_url,source_type,raw_evidence_snippet));
CREATE TABLE outreach_batches(id TEXT PRIMARY KEY,supplier TEXT NOT NULL,intent TEXT NOT NULL,limits TEXT NOT NULL,
 target INTEGER NOT NULL,result TEXT,created TEXT NOT NULL);
CREATE TABLE outreach_tasks(task TEXT PRIMARY KEY,batch TEXT NOT NULL REFERENCES outreach_batches(id));
CREATE TABLE outreach_criteria(batch TEXT PRIMARY KEY REFERENCES outreach_batches(id), context TEXT NOT NULL,plan TEXT NOT NULL);
CREATE TABLE cost_reconciliations(id INTEGER PRIMARY KEY,request INTEGER REFERENCES outreach_calls(id),prior_state TEXT NOT NULL,
 prior_cost REAL NOT NULL,actual_cost REAL NOT NULL,reason TEXT NOT NULL,recorded TEXT NOT NULL);
CREATE TABLE outreach_calls(id INTEGER PRIMARY KEY,batch TEXT NOT NULL REFERENCES outreach_batches(id), service TEXT NOT NULL,
 operation TEXT NOT NULL,state TEXT NOT NULL,tokens INTEGER NOT NULL,cost REAL NOT NULL,credits INTEGER NOT NULL,
 response TEXT, owner_task TEXT, UNIQUE(batch,service,operation));
"""


MIGRATION_2 = """
CREATE TABLE mailbox_assessments(run INTEGER NOT NULL,email TEXT NOT NULL,final_url TEXT NOT NULL,source_type TEXT NOT NULL,
 raw_evidence_snippet TEXT NOT NULL,entity_id TEXT,verification_status TEXT NOT NULL,email_type TEXT NOT NULL,
 email_purpose TEXT NOT NULL,outreach_suitability TEXT NOT NULL,page_host TEXT NOT NULL,email_host TEXT NOT NULL,
 identity_url TEXT,official_email_found INTEGER NOT NULL, PRIMARY KEY(run,email,final_url,source_type,raw_evidence_snippet));
CREATE VIEW assessed_emails AS SELECT e.run,e.prospect_id,CASE WHEN a.run IS NULL THEN e.entity_id ELSE a.entity_id END AS entity_id,
 e.email,coalesce(a.email_type,e.email_type) AS email_type,e.source_url,e.final_url,e.page_title,e.source_type,e.raw_evidence_snippet,
 e.observed_at,e.snapshot_hash,coalesce(a.verification_status,e.verification_status) AS verification_status,e.deliverability,e.marketing_basis,
 coalesce(a.email_purpose,CASE WHEN e.verification_status='official_business' THEN e.email_type ELSE 'needs_review' END) AS email_purpose,
 coalesce(a.outreach_suitability,CASE WHEN e.verification_status='official_business' THEN 'business_contact' ELSE 'needs_review' END) AS outreach_suitability,
 coalesce(a.official_email_found,e.verification_status='official_business') AS official_email_found,a.page_host,a.email_host,a.identity_url
 FROM email_evidence e LEFT JOIN mailbox_assessments a USING(run,email,final_url,source_type,raw_evidence_snippet);
CREATE TABLE operator_attributes(lead TEXT NOT NULL,entity TEXT NOT NULL,url TEXT NOT NULL,fingerprint TEXT NOT NULL,
 legal_form TEXT,vat_id TEXT,tax_number TEXT,commercial_register TEXT,register_court TEXT,declaration TEXT,
 PRIMARY KEY(lead,entity,url,fingerprint));
CREATE TABLE search_priorities(batch TEXT NOT NULL,domain TEXT NOT NULL,round INTEGER NOT NULL,score INTEGER NOT NULL,
 reasons TEXT NOT NULL,hits TEXT NOT NULL,PRIMARY KEY(batch,domain,round));
CREATE TABLE targeted_verification(batch TEXT NOT NULL,domain TEXT NOT NULL,supplier TEXT NOT NULL,scope TEXT NOT NULL,
 title TEXT NOT NULL,snippet TEXT NOT NULL,url TEXT NOT NULL,product_clue TEXT NOT NULL,role_clue TEXT NOT NULL,
 screening_reason TEXT NOT NULL,question TEXT NOT NULL,priority INTEGER NOT NULL,state TEXT NOT NULL DEFAULT 'pending',
 PRIMARY KEY(batch,domain));
CREATE TABLE verification_events(source_batch TEXT NOT NULL,domain TEXT NOT NULL,checked_batch TEXT NOT NULL,
 run INTEGER REFERENCES channel_runs(id),state TEXT NOT NULL,recorded TEXT NOT NULL,PRIMARY KEY(source_batch,domain,checked_batch));
CREATE TABLE ranked_batches(batch TEXT PRIMARY KEY REFERENCES outreach_batches(id));
"""


CURRENT_VERSION = 3


def schema_version(db):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='outreach_schema'").fetchone():
        return 0
    versions=[r[0] for r in db.execute("SELECT version FROM outreach_schema ORDER BY version")]
    if versions and (versions[-1]>CURRENT_VERSION or versions!=list(range(1,versions[-1]+1))):
        raise ValueError("数据库版本记录不完整或需要更新的应用")
    return versions[-1] if versions else 0


def require_current(db):
    if schema_version(db)!=CURRENT_VERSION:
        raise ValueError("工作区需要显式升级。请运行 start_web_ui.bat --upgrade-workspace。")


def migrate(db, *, upgrade_live=False, bootstrap=""):
    from contextlib import closing
    from pathlib import Path
    from uuid import uuid4
    import os
    import sys
    from database_safety import live_path, readonly, testing, validate_write
    if db.in_transaction:
        raise ValueError("Migration requires its own transaction")
    if schema_version(db)==CURRENT_VERSION:
        return False
    file=next(r[2] for r in db.execute("PRAGMA database_list") if r[1]=="main")
    path=validate_write(file) if file else None
    if path and live_path(path) and (testing() or not upgrade_live):
        raise ValueError("正式工作区需要显式升级。请运行 start_web_ui.bat --upgrade-workspace。")
    db.execute("BEGIN IMMEDIATE")
    journal=None
    try:
        version=schema_version(db)
        if version==CURRENT_VERSION:
            db.rollback()
            return False
        caller=sys._getframe(1)
        event=dict(id=uuid4().hex,started=utc_now(),pid=os.getpid(),parent_pid=os.getppid(),
                   executable=sys.executable,entrypoint=sys.argv[0],caller=caller.f_globals.get("__name__","")+"."+caller.f_code.co_name,
                   database=str(path) if path else ":memory:",from_version=version,to_version=CURRENT_VERSION,backup=None)
        if path:
            folder=path.parent/"schema-backups"/event["id"]
            validate_write(folder)
            folder.mkdir(parents=True,exist_ok=False)
            journal=folder/"migration.jsonl"
            if db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone():
                dest=folder/(path.name+".bak")
                event["backup"]=str(dest)
                event["backup_relative"]=str(dest.relative_to(path.parent))
            with journal.open("x",encoding="utf8") as out:
                out.write(json.dumps(dict(event,status="started"),ensure_ascii=False)+"\n")
            if event["backup"]:
                # The writer lock excludes changes between the backup and the DDL.
                with closing(readonly(path)) as source,closing(sqlite3.connect(dest,timeout=30)) as snapshot:
                    source.backup(snapshot)
                    if snapshot.execute("PRAGMA quick_check").fetchone()[0]!="ok":
                        raise ValueError("迁移备份完整性检查失败")
        from campaigns import SCHEMA
        db.execute("CREATE TABLE IF NOT EXISTS outreach_schema(version INTEGER PRIMARY KEY)")
        for statement in bootstrap.split(";"):
            if statement.strip():
                db.execute(statement)
        for number,sql in enumerate((DDL,MIGRATION_2,SCHEMA),1):
            if number<=version:
                continue
            for statement in sql.split(";"):
                if statement.strip():
                    db.execute(statement)
            db.execute("INSERT INTO outreach_schema VALUES(?)",(number,))
        db.execute("CREATE TABLE IF NOT EXISTS workspace_migration_log(id TEXT PRIMARY KEY,event TEXT NOT NULL)")
        event.update(status="applied",finished=utc_now())
        db.execute("INSERT INTO workspace_migration_log VALUES(?,?)",(event["id"],json.dumps(event,ensure_ascii=False)))
        db.commit()
    except BaseException as exc:
        db.rollback()
        if journal and journal.exists():
            with journal.open("a",encoding="utf8") as out:
                out.write(json.dumps(dict(status="rolled_back",finished=utc_now(),error=str(exc)),ensure_ascii=False)+"\n")
        raise
    if journal:
        with journal.open("a",encoding="utf8") as out:
            out.write(json.dumps(event,ensure_ascii=False)+"\n")
    return True


class BudgetStop(RuntimeError):
    pass


def limits_for(n):
    return dict(candidates=9*n, per_wave_candidate_cap=3*n, total_candidate_cap=9*n, expansions=2, pages=4, http_per_site=10, http=30*n,
                tavily=6, credits=6, models=6*n+4, tokens=60000*n, usd=0.20*n,
                tavily_usd=0.01,input_per_million=0.30,output_per_million=1.20)


def bind_batch(db,task,supplier,intent,n,limits=None,*,commit=True):
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    if not isinstance(n,int) or n<1:
        raise ValueError("目标数量必须为正整数")
    config=limits_for(n)
    if limits is not None:
        if limits.keys()-config.keys():
            raise ValueError("Unknown budget limit")
        config.update(limits)
    if any(not isinstance(v,(int,float)) or not math.isfinite(v) or v<0 for v in config.values()):
        raise ValueError("Invalid budget limit")
    for k in ("per_wave_candidate_cap","total_candidate_cap","candidates","expansions","pages","http_per_site","http","tavily","credits","models","tokens"):
        if not isinstance(config[k],int):
            raise ValueError("Integer resource limits required")
    if config["pages"]>4 or config["expansions"]>2 or config["http_per_site"]>40:
        raise ValueError("Page, HTTP or expansion limit exceeds supported range")
    if min(config[k] for k in ("tavily_usd","input_per_million","output_per_million"))<=0:
        raise ValueError("Missing conservative provider prices")
    signature=digest(intent)
    existing=db.execute("SELECT b.* FROM outreach_batches b JOIN outreach_tasks t ON t.batch=b.id WHERE t.task=?",(task,)).fetchone()
    if existing and (existing["supplier"],existing["intent"],existing["target"])!=(supplier,signature,n):
        raise ValueError("Batch intent changed")
    if not existing:
        existing=db.execute("""SELECT * FROM outreach_batches WHERE supplier=? AND intent=? AND target=?
                            ORDER BY created DESC LIMIT 1""",(supplier,signature,n)).fetchone()
    # Unresolved spend blocks even a changed search intent by this supplier.
    batch=existing["id"] if existing else task
    if not existing:
        db.execute("INSERT INTO outreach_batches VALUES(?,?,?,?,?,NULL,?)",
                   (batch,supplier,signature,json.dumps(config),n,utc_now()))
    db.execute("INSERT OR IGNORE INTO outreach_tasks VALUES(?,?)",(task,batch))
    if commit:
        db.commit()
    return batch


def reserve(db,batch,service,operation,tokens=0,cost=0,credits=0,owner_task=None):
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    if db.execute("""SELECT 1 FROM outreach_calls c JOIN outreach_batches b ON b.id=c.batch
        WHERE b.supplier=(SELECT supplier FROM outreach_batches WHERE id=?) AND c.state IN ('reserved','unknown_cost')""",
        (batch,)).fetchone():
        raise BudgetStop("unknown_cost")
    limit=json.loads(db.execute("SELECT limits FROM outreach_batches WHERE id=?",(batch,)).fetchone()[0])
    link=db.execute("SELECT batch,parent FROM search_campaigns WHERE parent=? OR (batch=? AND parent IS NOT NULL)",
                    (batch,batch)).fetchone()
    linked=None
    if link:
        linked=link[0] if link[1]==batch else link[1]
        other=json.loads(db.execute("SELECT limits FROM outreach_batches WHERE id=?",(linked,)).fetchone()[0])
        for field in ("usd","http","models","tokens","credits","tavily"):
            limit[field]=min(limit[field],other[field])
    if service=="http":
        domain=operation.split("/",1)[0]
        previous=db.execute("SELECT response FROM outreach_calls WHERE batch=? AND service='http' AND instr(operation,?)=1",
                            (batch,domain+"/")).fetchall()
        if len(previous)>=limit["http_per_site"]:
            raise BudgetStop("site_http_limit")
        urls=set()
        for record, in previous:
            stored=json.loads(record or "null") or {}
            if stored.get("status")==200 and "html" in stored.get("headers",{}).get("content-type","").lower():
                urls.add(stored["event"]["url"])
        if len(urls)>=limit["pages"]:
            raise BudgetStop("site_page_limit")
    rows=db.execute("SELECT service,state,tokens,cost,credits FROM outreach_calls WHERE batch IN (?,?)",(batch,linked)).fetchall()
    counts={"http":0,"tavily":0,"models":0,"tokens":0,"usd":0,"credits":0}
    for kind,_,tok,usd,credit in [*rows,(service,None,tokens,cost,credits)]:
        counts[kind if kind in ("http","tavily") else "models"]+=1
        counts["tokens"]+=tok
        counts["usd"]+=usd
        counts["credits"]+=credit
    for key,total in counts.items():
        if total>limit[key]+1e-12:
            raise BudgetStop(key+"_limit")
    try:
        return db.execute("INSERT INTO outreach_calls(batch,service,operation,state,tokens,cost,credits,owner_task) VALUES(?,?,?,'reserved',?,?,?,?)",
                          (batch,service,operation,tokens,cost,credits,owner_task)).lastrowid
    except sqlite3.IntegrityError as exc:
        raise BudgetStop("operation_already_reserved") from exc


def settle(db,request,state,*,tokens=None,cost=None,response=None):
    db.execute("""UPDATE outreach_calls SET state=?,tokens=coalesce(?,tokens),cost=coalesce(?,cost),response=?
                WHERE id=? AND state='reserved'""",(state,tokens,cost,json.dumps(response,ensure_ascii=False),request))

def budget_view(db,batch):
    limits=json.loads(db.execute("SELECT limits FROM outreach_batches WHERE id=?",(batch,)).fetchone()[0])
    parent=None
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='search_campaigns'").fetchone():
        row=db.execute("SELECT parent FROM search_campaigns WHERE batch=?",(batch,)).fetchone()
        parent=row[0] if row else None
    totals={r[0]:r[1] for r in db.execute("SELECT state,sum(cost) FROM outreach_calls WHERE batch IN (?,?) GROUP BY state",(batch,parent))}
    used=sum(totals.values())
    return dict(limits=limits,settled_cost=totals.get("settled",0)+totals.get("failed",0),
                reserved_cost=totals.get("reserved",0),unknown_cost_reserve=totals.get("unknown_cost",0),
                available_budget=limits["usd"]-used)


def campaign_for(db,lead,scene):
    row=db.execute("SELECT batch FROM outreach_candidates WHERE lead=? AND scene=? ORDER BY rowid DESC LIMIT 1",
                   (lead,scene)).fetchone()
    return row[0] if row else None


def mailbox_campaign(db,lead,scene,supplier):
    key=campaign_for(db,lead,scene)
    if key is None:
        key=digest(["manual_outreach",lead,scene])
        db.execute("INSERT OR IGNORE INTO outreach_batches VALUES(?,?,?,?,?,NULL,?)",
                   (key,supplier,key,json.dumps(limits_for(1)),1,utc_now()))
    return key

def reconcile_cost(db,request,*,actual_cost,tokens,reason,response=None):
    """Record an operator-confirmed settlement, retaining the original reservation and response."""
    if not reason.strip() or not math.isfinite(actual_cost) or actual_cost<0 or not isinstance(tokens,int) or tokens<0:
        raise ValueError("Confirmed cost, usage and reconciliation evidence are required")
    db.execute("BEGIN IMMEDIATE")
    row=db.execute("SELECT * FROM outreach_calls WHERE id=?",(request,)).fetchone()
    if not row or row["state"]!="unknown_cost":
        raise ValueError("Only an unknown-cost request may be reconciled")
    db.execute("INSERT INTO cost_reconciliations VALUES(NULL,?,?,?,?,?,?)",
               (request,row["state"],row["cost"],actual_cost,reason,utc_now()))
    saved=json.loads(row["response"] or "null")
    recovered=response if response is not None else saved
    if not recovered or isinstance(recovered,dict) and recovered.get("stop")=="unknown_cost":
        recovered={"stop":"reconciled_without_response"}
    db.execute("UPDATE outreach_calls SET state='settled',tokens=?,cost=?,response=? WHERE id=?",
               (tokens,actual_cost,json.dumps(recovered),request))

class ManualHttpMeter:
    """Charge a separate contact lookup to its existing campaign."""
    def __init__(self,db,batch,domain,task):
        self.db,self.batch,self.domain,self.task=db,batch,domain,task
        self.index=0

    def replay(self,url):
        self.index+=1
        return None

    def start(self,url):
        operation=f"{self.domain}/manual/{self.task}/{self.index}/{url}"
        request=reserve(self.db,self.batch,"http",operation,owner_task=self.task)
        self.db.commit()
        return request

    def finish(self,request,record):
        settle(self.db,request,"settled",response=record)
        self.db.commit()
