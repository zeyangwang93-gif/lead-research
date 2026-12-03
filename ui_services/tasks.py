import json
import msvcrt
import os
import sqlite3
import threading
from contextlib import closing
from uuid import UUID

from sources import utc_now
from .workspace import readonly


def safe_error(exc):
    text=str(exc)
    for key in ("DEEPSEEK_API_KEY","TAVILY_API_KEY","OPENAI_API_KEY"):
        secret=os.environ.get(key)
        if secret:
            text=text.replace(secret,"[已隐藏]")
    if not isinstance(exc,(ValueError,RuntimeError,sqlite3.Error)):
        return type(exc).__name__
    return type(exc).__name__+" · "+text[:400]


def _lock(ws,task):
    if str(UUID(task))!=task:
        raise ValueError("任务编号无效")
    p=ws.path("locks",task+".lock")
    p.parent.mkdir(exist_ok=True)
    stream=p.open("a+b")
    stream.seek(0)
    try:
        msvcrt.locking(stream.fileno(),msvcrt.LK_NBLCK,1)
    except OSError:
        stream.close()
        return None
    return stream


def history(ws,supplier):
    with ws.connect() as db:
        return [dict(r) for r in db.execute("SELECT * FROM ui_tasks WHERE supplier=? ORDER BY started DESC",(supplier,))]


def accounting(ws,task):
    with ws.connect() as db:
        searches=[dict(r) for r in db.execute("SELECT query,state,http_status,hits,error FROM ui_search_calls WHERE task=?",(task,))]
        mail=[dict(r) for r in db.execute("""SELECT a.id,c.stage,c.http_status,a.state,a.error,a.input_tokens,a.output_tokens,
            c.estimated_usd,(c.response IS NOT NULL) AS response_saved FROM mail_attempts a JOIN mail_quality_calls c ON c.attempt_id=a.id WHERE a.batch=?""",(task,))]
    screen=[]
    responses=ws.path("runs",task,"search_responses_"+task+".jsonl")
    if responses.is_file():
        saved=set()
        with responses.open(encoding="utf8") as stream:
            for line in stream:
                try:
                    entry=json.loads(line)
                    if not entry.get("error"):
                        saved.add(entry["plan"]["query"])
                except (ValueError,KeyError):
                    continue  # A process may have exited midway through its last append.
        for row in searches:
            row["response_saved"]=row["query"] in saved
    path=ws.path("runs",task,"prescreen.sqlite3")
    if path.exists():
        with closing(readonly(path)) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='calls'").fetchone():
                screen=[dict(r) for r in db.execute("SELECT id,state,input_tokens,output_tokens,estimated_usd,error_type FROM calls")]
    with ws.connect() as db:
        calls=[dict(r) for r in db.execute("""SELECT service,operation,state,tokens,cost,credits,
            (response IS NOT NULL) AS response_saved FROM outreach_calls WHERE batch IN
            (SELECT batch FROM outreach_tasks WHERE task=?) ORDER BY id""",(task,))]
    return dict(searches=searches+[c for c in calls if c["service"]=="tavily"],
                screen=screen+[c for c in calls if c["service"]=="screen"],mail=mail,
                http=[c for c in calls if c["service"]=="http"])


def recover(ws):
    with ws.connect() as db:
        pending=[r[0] for r in db.execute("SELECT id FROM ui_tasks WHERE state='running'")]
    for task in pending:
        lock=_lock(ws,task)
        if lock:
            with lock,ws.connect(True) as db:
                ledger=accounting(ws,task)
                db.execute("""UPDATE outreach_calls SET state='unknown_cost' WHERE state='reserved'
                           AND owner_task=?""",(task,))
                db.execute("UPDATE lookup_attempts SET state='unknown',finished=? WHERE task=? AND state='running'",(utc_now(),task))
                db.execute("""UPDATE ui_tasks SET state=CASE WHEN kind='search' THEN 'interrupted' ELSE 'unknown' END,finished=?,error=?,result=?
                   WHERE id=? AND state='running'""",(utc_now(),"原执行进程已退出；请核对请求记录。",json.dumps(ledger,ensure_ascii=False),task))


def submit(ws,task,supplier,kind,params,work,*,background=True,resume_finished=None):
    recover(ws)
    with ws.connect(True) as db:
        db.execute("BEGIN IMMEDIATE")
        existing=db.execute("SELECT id,supplier,kind,params,state,finished FROM ui_tasks WHERE id=?",(task,)).fetchone()
        packed=json.dumps(params,sort_keys=True,ensure_ascii=False)
        if existing:
            if tuple(existing)[1:4]!=(supplier,kind,packed):
                raise ValueError("已有任务参数不同，请创建新任务")
            if (kind!="search" or resume_finished is None or existing["finished"]!=resume_finished
                    or existing["state"] not in ("paused","interrupted","incomplete","unknown","needs_review")):
                return existing["id"]
        active=db.execute("SELECT id FROM ui_tasks WHERE supplier=? AND kind=? AND state='running'",(supplier,kind)).fetchone()
        if active:
            return active[0]
        lock=_lock(ws,task)
        if not lock:
            raise ValueError("任务正在执行")
        try:
            if existing:
                db.execute("UPDATE ui_tasks SET state='running',finished=NULL,error=NULL WHERE id=?",(task,))
            else:
                db.execute("INSERT INTO ui_tasks(id,supplier,kind,params,state,started) VALUES(?,?,?,?,'running',?)",
                       (task,supplier,kind,packed,utc_now()))
            db.commit()
        except BaseException:
            lock.close()
            raise

    def update(message):
        with ws.connect(True) as conn:
            conn.execute("UPDATE ui_tasks SET progress=? WHERE id=?",(message,task))

    def execute():
        state="failed"
        result=None
        error=None
        try:
            result=work(update)
            state=result.get("task_status","completed")
            if kind=="search" and state=="completed":
                target=params.get("target_email_prospects") or result.get("target_email_prospects")
                if not target or result.get("qualified_count",0)<target:
                    state="incomplete"
                    result=dict(result,task_status=state)
        except BaseException as exc:
            error=safe_error(exc)
            ledger=accounting(ws,task)
            if any(r.get("state") in ("unknown","unknown_cost","reserved","running") for rows in ledger.values() for r in rows):
                state="paused" if kind=="search" else "unknown"
            elif kind=="search" and not isinstance(exc,ValueError):
                state="interrupted"
            if not isinstance(exc,Exception):
                raise
        finally:
            try:
                with ws.connect(True) as conn:
                    if kind=="search" and state in ("paused","interrupted"):
                        conn.execute("UPDATE outreach_calls SET state='unknown_cost' WHERE owner_task=? AND state='reserved'",(task,))
                    conn.execute("UPDATE ui_tasks SET state=?,result=?,error=?,finished=? WHERE id=?",
                       (state,json.dumps(result,ensure_ascii=False),error,utc_now(),task))
            finally:
                lock.close()
    if background:
        try:
            threading.Thread(target=execute,name="outreach-"+task,daemon=True).start()
        except BaseException:
            lock.close()
            raise
    else:
        execute()
    return task
