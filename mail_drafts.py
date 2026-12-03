"""Evidence-linked mail drafts. Run 'generate' with a JSON list of [prospect_id, scenario_id]."""
import outreach_store
import argparse
import json
import re
import sqlite3
import unicodedata
from datetime import date, datetime, timezone
from typing import Literal
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit

from openai import DefaultHttpxClient
from pydantic import BaseModel, Field

import config
import llm
import mail_quality as quality
import mail_sections as sections
from contacts import database, dump, scenario_row
from profiles import read_mail_profile
from sources import digest, utc_now

MODEL = "deepseek-flash"
MAX_OUTPUT = 800
PRICE_IN, PRICE_OUT = .30, 1.20
SCHEMA = """
CREATE TABLE IF NOT EXISTS mail_attempts (
 id INTEGER PRIMARY KEY, batch TEXT NOT NULL, prospect_id TEXT NOT NULL, scenario_id TEXT NOT NULL,
 created TEXT NOT NULL, state TEXT NOT NULL, fingerprint TEXT NOT NULL, brief TEXT NOT NULL,
 model TEXT NOT NULL, reserved INTEGER NOT NULL, input_tokens INTEGER, output_tokens INTEGER,
 elapsed REAL, error TEXT, generated TEXT, review TEXT NOT NULL DEFAULT 'pending_review',
 FOREIGN KEY(prospect_id,scenario_id) REFERENCES scenarios(prospect_id,id)
);
CREATE TABLE IF NOT EXISTS mail_revisions (
 id INTEGER PRIMARY KEY, draft_id INTEGER NOT NULL REFERENCES mail_attempts(id),
 created TEXT NOT NULL, subject TEXT NOT NULL, body TEXT NOT NULL, review TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS mail_quality_calls (
 attempt_id INTEGER PRIMARY KEY REFERENCES mail_attempts(id), draft_id INTEGER NOT NULL REFERENCES mail_attempts(id),
 stage TEXT NOT NULL, request TEXT NOT NULL, response TEXT, http_status INTEGER, estimated_usd REAL,
 UNIQUE(draft_id,stage)
);
CREATE TABLE IF NOT EXISTS mail_quality_budgets (
 batch TEXT PRIMARY KEY, max_calls INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS mail_cohort_reservations (
 batch TEXT NOT NULL, prospect_id TEXT NOT NULL, scenario_id TEXT NOT NULL,
 initial_tokens INTEGER NOT NULL, tokens_left INTEGER NOT NULL, calls_left INTEGER NOT NULL,
 status TEXT NOT NULL, PRIMARY KEY(batch,prospect_id,scenario_id)
);
CREATE TABLE IF NOT EXISTS mail_quality_versions (
 version_id INTEGER PRIMARY KEY REFERENCES mail_attempts(id), draft_id INTEGER NOT NULL REFERENCES mail_attempts(id),
 ordinal INTEGER NOT NULL, brief_snapshot TEXT NOT NULL, subject TEXT NOT NULL, body TEXT NOT NULL,
 fact_check_result TEXT NOT NULL, created TEXT NOT NULL, UNIQUE(draft_id,ordinal)
);
CREATE TABLE IF NOT EXISTS mail_quality_events (
 id INTEGER PRIMARY KEY, version_id INTEGER NOT NULL REFERENCES mail_quality_versions(version_id),
 status TEXT NOT NULL, issues TEXT NOT NULL, request_id INTEGER REFERENCES mail_attempts(id), created TEXT NOT NULL
);
"""
class Selection(BaseModel):
    evidence_id: str
    phrase: str = Field(max_length=120)
    supplier_ids: list[str] = Field(max_length=3)
    approach: Literal["design", "range", "contact"]
    match_reason: str = Field(max_length=350)
    checks: list[str] = Field(max_length=6)


COPY = {
    "de": ("Guten Tag,", "Frage zu", "Unterlagen zu „{}“ haben uns auf Ihr Unternehmen aufmerksam gemacht.",
           "Wäre ein Austausch über die Entwicklung eines neuen Modells für Sie interessant?",
           "Wäre eine mögliche Ergänzung Ihres Sortiments für Sie interessant?",
           "An wen dürfen wir uns mit einer Frage zu einer möglichen Zusammenarbeit wenden?", "Freundliche Grüße"),
    "en": ("Hello,", "Question about", "A listing mentioning “{}” brought your company to our attention.",
           "Would you be interested in discussing development of a new design?",
           "Would it be worth discussing a possible addition to your range?",
           "Who would be the right person to ask about a possible collaboration?", "Kind regards,"),
    "fr": ("Bonjour,", "Question concernant", "Une publication mentionnant « {} » a attiré notre attention sur votre entreprise.",
           "Souhaiteriez-vous discuter du développement d’un nouveau modèle ?",
           "Seriez-vous intéressés par un éventuel complément à votre gamme ?",
           "À qui pourrions-nous nous adresser pour évoquer une éventuelle collaboration ?", "Cordialement,"),
}
ANGLES = {"design": "探讨新品开发", "range": "探讨系列补充", "contact": "询问合适的合作联系人"}
CATALOGUE_QUESTIONS_DE = {
    "dealer_range": "Wäre ein Datenblatt für die Beurteilung interessant, ob das Modell in Ihr Fachhandelssortiment passt?",
    "waterline": "Ist ein separat wählbarer Wasserlinienmodus für Ihre Sortimentsplanung von Interesse?",
    "control_options": "Welche Rolle spielt eine optionale App-Steuerung bei der Auswahl weiterer Modelle für Ihren Shop?",
    "surface_buoy": "Wäre ein Vergleich der Bojenlösung mit den Oberflächenreinigern in Ihrem Sortiment für Sie interessant?",
}

def role_approach(evidence, preferred):
    for key, fact in evidence.items():
        cue = fact.get("trading_cue") or (fact.get("role") if fact.get("relation") == "operates_as" else "")
        if not cue:
            continue
        for pattern, approach in [(r"retail|einzelhandel|零售", "contact"),
                                  (r"import|wholesale|distribut|großhand|grosshand|批发|进口", "range"),
                                  (r"brand|marke|品牌", "design")]:
            if re.search(pattern, cue, re.I):
                return approach, key
    # A catalogue alone establishes neither purchasing authority nor brand ownership.
    return ("contact" if preferred == "design" else preferred), None


def approved_wording(brief):
    return {key: fact["wording"][brief["language"]] for key, fact in brief["capabilities"].items()
            if brief["language"] in fact["wording"] and fact["field"] not in ("signature","sender")}


def german_catalogue_sentence(model, field, value):
    """Translate only reviewed catalogue fields and preserve configuration qualifiers."""
    labels = {"nominal_pool_area": "eine nominelle Reinigungsfläche von {}",
              "rated_battery_runtime": "eine nominelle Akkulaufzeit von {}",
              "filter_capacity": "ein Filtervolumen von {}", "pool_area": "eine Beckenfläche von {}"}
    if field in labels and re.fullmatch(r"[\d.,]+ (?:m²|h|L)", value):
        return f"Für den {model} nennt unser Katalog {labels[field].format(value.replace('.', ','))}."
    properties = {
        ("cleaning_modes","4"): "bietet vier Reinigungsmodi",
        ("cleaning_modes","All-cover / Wall / Floor / Waterline"): "bietet neben der Komplettreinigung separate Programme für Wand, Boden und Wasserlinie",
        ("self_righting","Yes"): "kann sich selbst wieder aufrichten",
        ("app_control","Optional"): "ist optional mit App-Steuerung erhältlich",
        ("cleaning_coverage","Floor, walls and waterline; surface via cleaning buoy"):
            "reinigt Boden, Wände und Wasserlinie und sammelt mit einer Reinigungsboje auch Schmutz an der Oberfläche",
        ("battery_runtime","2–3.5 h nominal"): "hat laut Katalog eine nominelle Akkulaufzeit von 2 bis 3,5 Stunden"}
    phrase = properties.get((field,value))
    return f"Der {model} {phrase}." if phrase else None


def compose(brief, choice):
    language = brief["language"]
    greeting, prefix, reference, design, assortment, contact, closing = COPY[language]
    cited = brief["evidence"].get(choice.evidence_id)
    if brief["evidence"] or choice.evidence_id or choice.phrase:
        if not cited or not choice.phrase.strip() or choice.phrase not in cited["quote"] or "\n" in choice.phrase:
            raise ValueError("客户短语无法定位到所引原文")
    if cited and len(quality.words(choice.phrase)) > 4:
        raise ValueError("长标题仅作品类参考")
    wording = approved_wording(brief)
    selected = list(dict.fromkeys(choice.supplier_ids))
    if set(selected) - wording.keys() or (wording and not selected):
        raise ValueError("供应商陈述需要已确认的对应语言表述")
    signature = next((f["wording"].get(language, f["value"]) for f in brief["capabilities"].values()
                      if f["field"] == "signature"), None)
    if not signature:
        signature = next((f["value"] for f in brief["capabilities"].values() if f["field"] == "sender"), "[Name]")
    approach, role_key = role_approach(brief["evidence"], choice.approach)
    question = {"design": design, "range": assortment, "contact": contact}[approach]
    if brief.get("catalogue") and language == "de" and selected:
        reference = "Bei der Durchsicht Ihres Sortiments ist uns „{}“ aufgefallen."
        signature = next((f["value"] for f in brief["capabilities"].values() if f["field"] == "company"), signature)
        if brief["catalogue"].get("enquiry"):
            question = brief["catalogue"]["enquiry"]
    parts = [greeting, reference.format(choice.phrase) if cited else "",
             " ".join(wording[key] for key in selected), question, closing + "\n" + signature]
    checks = list(choice.checks)
    if not cited or cited["kind"] == "search_clue" or not selected:
        checks.append("个性化依据有限，请核对客户原文及供应商资料")
    return dict(subject=prefix + " " + (choice.phrase or brief["domain"]), body="\n\n".join(filter(None, parts)),
                citations=list(dict.fromkeys(k for k in (choice.evidence_id, role_key) if k)), selection=choice.model_dump(),
                angle=ANGLES[approach], match_reason=choice.match_reason, checks=checks)


def brief_for(entry, language, db, *, full_model=False):
    observations = entry["observations"]
    version, profile = read_mail_profile(db, entry["supplier"])
    scope = entry["scope"]
    approved = {}
    for index, fact in enumerate(profile.facts):
        if fact.status != "confirmed" or fact.product_id not in (None, scope["product_id"]):
            continue
        if fact.field == "certification" and (not fact.expires or fact.expires < date.today()):
            continue
        if fact.field in ("published_email", "published_whatsapp"):
            continue
        snapshot = fact.model_dump(mode="json")
        if not fact.evidence:
            snapshot.pop("evidence")  # Preserve pre-catalogue snapshots for approval comparison.
        approved[f"s{index+1}"] = snapshot
    revoked = {cid for r in observations for cid in r["revoked_claim_ids"]}
    directory = {d["url"] for r in observations for d in r.get("directory_sources", [])}
    evidence = {}
    for row in observations:
        if row["prescreen_status"] not in ("ok","hold"):
            continue
        for f in row["evidence"]:
            url = f.get("evidence_url")
            if f["claim_id"] not in revoked and url and url not in directory:
                evidence[url, f["passage"]] = dict(kind="source_statement", relation=f["predicate"],
                    **({"role": f["object"]} if f["predicate"] == "operates_as" else {}),
                    fact_id=f["claim_id"], source_id=f["source_id"], observed_at=f.get("observed_at"),
                    quote=f["passage"][:480], url=url)
        for c in row.get("search_clues", []):
            if c["url"] not in directory:
                evidence.setdefault((c["url"],c["product_excerpt"]), dict(kind="search_clue",
                    fact_id=digest([c["url"],c["product_excerpt"]]), observed_at=c.get("observed_at"),
                    quote=c["product_excerpt"][:400], trading_cue=c["trade_excerpt"], url=c["url"]))
    ordered = sorted(evidence.values(), key=lambda e: e["kind"] != "source_statement")
    catalogue_context = {}
    catalogue = profile.catalogue
    mode = scope.get("mode")
    if catalogue:
        if mode in ("oem","odm") and not any(f["field"]=="oem_odm" and f["value"].casefold()==mode
                                             for f in approved.values()):
            mode = None
        model = catalogue.select(scope["product_id"], [e["quote"] for e in ordered[:6]])
        catalogue_context = dict(source=catalogue.model_dump(mode="json", exclude={"models","unknowns"}),
                                 unknowns=list(catalogue.unknowns),
                                 model=model.model if model else None,
                                 brand_review=model.brand_review if model else None)
        if scope.get("catalogue_question") in CATALOGUE_QUESTIONS_DE:
            catalogue_context["enquiry"] = CATALOGUE_QUESTIONS_DE[scope["catalogue_question"]]
        if model is None and scope["product_id"]==catalogue.category_id and not scope.get("product_fact_ids"):
            # Cite one actual catalogue entry for the category; no model match or specification is inferred.
            example=next((m for m in catalogue.models.values()
                       if not m.brand_review and "product_type" in m.parameters),None)
            if example:
                fact=example.parameters["product_type"]
                catalogue_context["example_model"]=example.model
                approved[fact.fact_id]=dict(field="product",value=example.model+" — "+fact.value,product_id=catalogue.category_id,
                    basis="产品目录所列品类；客户型号匹配待核",evidence=[r.model_dump() for r in fact.evidence],
                    wording={"en":"Our catalogue includes "+fact.value+"."})
        if model and model.brand_review:
            catalogue_context["review_only_parameters"] = {
                key: fact.model_dump(mode="json") for key, fact in model.parameters.items()
            }
        if model and not model.brand_review:
            for parameter, fact in model.parameters.items():
                if not full_model and scope.get("product_fact_ids") and fact.fact_id not in scope["product_fact_ids"]:
                    continue
                value = f"{model.model} — {parameter.replace('_', ' ')}: {fact.value}"
                wording = {"en": f"The catalogue lists {value}."}
                if language == "de":
                    sentence = german_catalogue_sentence(model.model,parameter,fact.value)
                    if sentence:
                        wording["de"] = sentence
                approved[fact.fact_id] = dict(field="specification", value=value, product_id=model.model.lower(),
                                         evidence=[r.model_dump() for r in fact.evidence],
                                         wording=wording)
    return dict(language=language, domain=entry["domain"], supplier=entry["supplier"], mode=mode,
        **({"catalogue":catalogue_context} if catalogue else {}),
        profile_version=version, test_profile=profile.test_profile, product=scope["product_id"],
        capabilities=approved, target_markets=scope["target_markets"],
        evidence={f"e{i}":v for i,v in enumerate(ordered[:6],1)},
        unknowns=sorted({gap for r in observations for gap in r.get("review_questions",[]) } |
                        {"current_purchase_demand","outreach_permission","sender_identity"}))


def current_draft(db, lead, scene):
    row = db.execute("""SELECT * FROM mail_attempts a WHERE prospect_id=? AND scenario_id=? AND state='draft'
      ORDER BY (SELECT max(id) FROM mail_revisions WHERE draft_id=a.id) DESC, a.id DESC LIMIT 1""",
                     (lead,scene)).fetchone()
    if not row:
        return None
    result = dict(row)
    result["brief"] = json.loads(row["brief"])
    result["generated"] = json.loads(row["generated"])
    edit = db.execute("SELECT * FROM mail_revisions WHERE draft_id=? ORDER BY id DESC LIMIT 1",(row["id"],)).fetchone()
    result["effective"] = dict(edit) if edit else result["generated"].get("suggestion",result["generated"])
    result["version_source"] = "human" if edit else ("editorial" if "suggestion" in result["generated"] else "model")
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='mail_quality_versions'").fetchone():
        version=db.execute("SELECT ordinal,brief_snapshot FROM mail_quality_versions WHERE version_id=?",(row["id"],)).fetchone()
        if version:
            event=db.execute("""SELECT status,issues FROM mail_quality_events WHERE version_id=?
                                AND status!='approval_blocked' ORDER BY id DESC LIMIT 1""",(row["id"],)).fetchone()
            result["quality_status"]=event["status"]
            result["quality_issues"]=json.loads(event["issues"])
            result["brief_snapshot"]=json.loads(version["brief_snapshot"])
    return result


def unsupported_details(brief, text):
    """High-risk supplier details require explicit profile support or removal before approval."""
    if "profile_version" in brief:
        # Strip exact approved sentences first. A quantity in one confirmed fact
        # must not authorize a different MOQ, deadline or certificate in human edits.
        for sentence in sorted(approved_wording(brief).values(), key=len, reverse=True):
            text = text.replace(sentence, "")
        risk = (r"\b(?:ISO\s*\d+|MOQ|Mindestbestellmenge|minimum order quantity|"
                r"eigene[rns]?\s+(?:Näherei|Fabrik)|our own (?:sewing workshop|factory)|"
                r"mechanical seam sealing|maschinell\w*|\d+\s*(?:days|Tage[n]?|jours))\b")
        return list(dict.fromkeys(m[0] for m in re.finditer(risk,text,re.I)))
    supplied = dump({k:brief[k] for k in ("supplier","product","capabilities")}).casefold()
    rules = [(r"\bISO\s*\d+", None),
             (r"\b(?:MOQ|Mindestbestellmenge|minimum order quantity)\b", r"MOQ|起订|Mindestbestellmenge"),
             (r"\b(?:eigene[rn]? Näherei|our own sewing workshop)\b", r"自有.{0,5}(车间|缝制)|own sewing workshop"),
             (r"\b(?:maschinell\w*|machine.applied)\b", r"机械|机器|maschinell|machine.applied"),
             (r"\b\d+\s*(?:Tage[n]?|days|jours)\b", None)]
    flags = []
    for expression, support in rules:
        for m in re.finditer(expression,text,re.I):
            if m[0].casefold() not in supplied and not (support and re.search(support,supplied,re.I)):
                flags.append(m[0])
    return list(dict.fromkeys(flags))


def needs_evidence_review(saved, current, citations):
    if any(saved.get(k) != current.get(k) for k in ("profile_version","supplier","mode","product","capabilities","target_markets")):
        return True
    return any(saved["evidence"][key] not in current["evidence"].values() for key in citations)


def approval_current(entry, draft, db):
    if draft["review"] != "approved" or entry["contact_restricted"] or entry["tier"] not in ("A","B"):
        return False
    saved = draft["brief"]
    return not needs_evidence_review(saved, brief_for(entry,saved["language"],db),
                                     draft["generated"]["citations"])


def _reservation_size(system, payload, schema_type):
    schema=json.dumps(llm._inline_refs(schema_type.model_json_schema()))
    return len((system+sections.encoded(payload)+schema).encode())+1024+MAX_OUTPUT


def _reserve_company(db, batch, lead, scene, wire, limit, *, completed=0):
    # Reserve the maximum serialized downstream data before starting v1. The same byte
    # bounds are enforced on the email and findings before either can be used as input.
    mail={"subject":"","body":""}
    qa={"brief":wire,"email":mail}
    revision={"brief":wire,"v1":mail,"qa_issues":[]}
    total=(_reservation_size(sections.WRITE,{"brief":wire},sections.Sections)
           +2*(_reservation_size(sections.QA,qa,sections.Verdict)+sections.EMAIL_BYTES)
           +_reservation_size(sections.REWRITE,revision,sections.Sections)+sections.EMAIL_BYTES+sections.ISSUE_BYTES)
    calls,used=db.execute("""SELECT count(*),coalesce(sum(coalesce(input_tokens+output_tokens,reserved)),0)
                             FROM mail_attempts WHERE batch=? AND (model!='deterministic_edit' OR reserved>0)""",(batch,)).fetchone()
    held_calls,held_tokens=db.execute("""SELECT coalesce(sum(calls_left),0),coalesce(sum(tokens_left),0)
                                        FROM mail_cohort_reservations WHERE batch=?""",(batch,)).fetchone()
    db.execute("""INSERT INTO mail_quality_budgets VALUES(?,?) ON CONFLICT(batch) DO UPDATE
                  SET max_calls=min(max_calls,excluded.max_calls)""",(batch,min(16,limit)))
    cap=db.execute("SELECT max_calls FROM mail_quality_budgets WHERE batch=?",(batch,)).fetchone()[0]
    slots=4-completed
    if completed:
        total-=_reservation_size(sections.WRITE,{"brief":wire},sections.Sections)
    if completed==2:
        total-=_reservation_size(sections.QA,qa,sections.Verdict)+sections.EMAIL_BYTES
    if calls+held_calls+slots>cap or used+held_tokens+total>40000 or (used+held_tokens+total)*max(PRICE_IN,PRICE_OUT)/1e6>.10:
        db.rollback()
        raise ValueError(f"整家四阶段预算不足：已计 {used}，在途预留 {held_tokens}，本家需预留 {total} Token")
    if completed:
        changed=db.execute("""UPDATE mail_cohort_reservations SET tokens_left=?,calls_left=?,status='active'
                       WHERE batch=? AND prospect_id=? AND scenario_id=? AND status=?""",
                           (total,slots,batch,lead,scene,"fact_check_failed" if completed==1 else "pending_review")).rowcount
        if changed!=1:
            db.rollback()
            raise ValueError("该企业已有后续阶段或非规则拦截")
    else:
        db.execute("INSERT INTO mail_cohort_reservations VALUES(?,?,?,?,?,4,'active')",(batch,lead,scene,total,total))


def _request(db, lead, scene, batch, stage, brief, payload, system, schema_type,
             root, limit, on_response):
    """Reserve every paid stage under the same SQLite write lock, then settle actual usage."""
    if "qa_issues" in payload:
        payload={"qa_issues":payload["qa_issues"],**payload}
    user = json.dumps(payload,ensure_ascii=False,sort_keys="qa_issues" not in payload,separators=(",",":"))
    schema = schema_type.model_json_schema()
    reserve = _reservation_size(system,payload,schema_type)
    calls,used = db.execute("""SELECT count(*),coalesce(sum(coalesce(input_tokens+output_tokens,reserved)),0)
                               FROM mail_attempts WHERE batch=? AND (model!='deterministic_edit' OR reserved>0)""",(batch,)).fetchone()
    held=db.execute("SELECT tokens_left,calls_left,status FROM mail_cohort_reservations WHERE batch=? AND prospect_id=? AND scenario_id=?",
                    (batch,lead,scene)).fetchone()
    db.execute("""INSERT INTO mail_quality_budgets VALUES(?,?) ON CONFLICT(batch) DO UPDATE
                  SET max_calls=min(max_calls,excluded.max_calls)""",(batch,min(limit,16 if held else 10)))
    ceiling=db.execute("SELECT max_calls FROM mail_quality_budgets WHERE batch=?",(batch,)).fetchone()[0]
    if held:
        if held["status"]!="active" or held["tokens_left"]<reserve or held["calls_left"]<1:
            db.rollback()
            raise ValueError("当前企业预留不足或已终止")
        db.execute("""UPDATE mail_cohort_reservations SET tokens_left=tokens_left-?,calls_left=calls_left-1
                   WHERE batch=? AND prospect_id=? AND scenario_id=?""",(reserve,batch,lead,scene))
    elif db.execute("SELECT 1 FROM mail_cohort_reservations WHERE batch=?",(batch,)).fetchone():
        db.rollback()
        raise ValueError("该批次要求整家预留")
    if calls >= ceiling or used+reserve>(40000 if held else 30000) or (used+reserve)*max(PRICE_IN,PRICE_OUT)/1e6>.10:
        db.rollback()
        raise ValueError("调用或 Token / 费用预算不足")
    created=utc_now()
    attempt=db.execute("""INSERT INTO mail_attempts
        (batch,prospect_id,scenario_id,created,state,fingerprint,brief,model,reserved)
        VALUES(?,?,?,?,'reserved',?,?,?,?)""",
        (batch,lead,scene,created,digest([system,user,schema]),dump(brief),MODEL,reserve)).lastrowid
    unified=None
    if not brief.get("internal_preview"):
        current=scenario_row(db,lead,scene)
        if (not current.get("email_contactable_prospect") or brief.get("recipient_email") not in current["official_business_emails"]
                or brief.get("entity_id")!=current["entity_id"]):
            db.rollback()
            raise ValueError("主体、联系限制或官网邮箱已变化")
        campaign=outreach_store.mailbox_campaign(db,lead,scene,current["supplier"])
        db.execute("INSERT OR IGNORE INTO outreach_tasks VALUES(?,?)",(batch,campaign))
        try:
            unified=outreach_store.reserve(db,campaign,"mail",str(attempt),tokens=reserve,
                                           cost=reserve*max(PRICE_IN,PRICE_OUT)/1e6,owner_task=batch)
        except outreach_store.BudgetStop:
            db.rollback()
            raise
    root=root or attempt
    db.execute("INSERT INTO mail_quality_calls(attempt_id,draft_id,stage,request) VALUES(?,?,?,?)",
               (attempt,root,stage,dump(dict(system=system,user=payload,schema=schema))))
    db.commit()
    response=error=None
    code=None
    def observe(r):
        nonlocal code
        code=r.status_code
        if on_response:on_response(r)
    start=monotonic()
    result=None
    try:
        with DefaultHttpxClient(timeout=45 if held or stage in ("qa_retry","targeted_revision","version_qa") else 10,
                               follow_redirects=False,event_hooks={"response":[observe]}) as client:
            response=llm.call_structured(system,user,"submit_"+stage,"Return structured result",schema,
                                         model=MODEL,max_tokens=MAX_OUTPUT,http_client=client)
        result=schema_type.model_validate(response.data)
        if isinstance(result,quality.AuthoredEmail):
            result=result.assemble()
        if isinstance(result,sections.Verdict) and not result.consistent():
            raise ValueError("语义结论与问题列表不一致")
    except Exception as exc:
        result=None
        if isinstance(exc,llm.LLMOutputError):response=exc
        error=type(exc).__name__
        if stage=="qa" and isinstance(exc,llm.LLMOutputError):
            result=quality.recover_complete_assessment(exc.raw_text)
            if result:error="recovered_trailing_brace"
    inp=getattr(response,"input_tokens",None)
    out=getattr(response,"output_tokens",None)
    cost=(inp*PRICE_IN+out*PRICE_OUT)/1e6 if inp is not None and out is not None else None
    state="recorded" if result else ("unknown" if response is None and code is None else "failed")
    db.execute("BEGIN IMMEDIATE")
    db.execute("""UPDATE mail_attempts SET state=?,error=?,input_tokens=?,output_tokens=?,elapsed=? WHERE id=?""",
               (state,error,inp,out,monotonic()-start,attempt))
    raw=getattr(response,"raw_text",None) or (dump(response.data) if hasattr(response,"data") else None)
    db.execute("UPDATE mail_quality_calls SET http_status=?,response=?,estimated_usd=? WHERE attempt_id=?",
               (code,raw,cost,attempt))
    if unified is not None:
        outreach_store.settle(db,unified,"unknown_cost" if cost is None else "settled",
                              cost=cost,tokens=inp+out if cost is not None else None,response=raw)
        if cost is None:
            db.commit()
            raise outreach_store.BudgetStop("unknown_cost")
    # Caller records validation, text and the resulting decision in this same transaction.
    return attempt,result,state


def _event(db,version,status,issues=(),request_id=None):
    db.execute("INSERT INTO mail_quality_events(version_id,status,issues,request_id,created) VALUES(?,?,?,?,?)",
               (version,status,dump(list(issues)),request_id,utc_now()))

def _invalid_version(db,root,attempt,number,snapshot,state):
    raw=db.execute("SELECT response FROM mail_quality_calls WHERE attempt_id=?",(attempt,)).fetchone()[0]
    try:
        data=json.loads(raw or "null")
    except ValueError:
        data=None
    if isinstance(data,dict) and isinstance(data.get("paragraphs"),list):
        parts=data["paragraphs"]
        if all(isinstance(p,dict) and isinstance(p.get("text"),str) for p in parts):
            data["body"]="\n\n".join(p["text"] for p in parts)
    if isinstance(data,dict) and all(isinstance(data.get(k),str) for k in ("customer_paragraph","supplier_paragraph","closing_question")):
        data["body"]="\n\n".join(data[k] for k in ("customer_paragraph","supplier_paragraph","closing_question"))
    if isinstance(data,dict) and all(isinstance(data.get(k),str) for k in ("subject","body")):
        issue=dict(rule_id="OUTPUT-SCHEMA",category="invalid_output",text=data["body"],
                   missing_evidence="valid structured claims and email schema")
        checked=dict(passed=False,word_count=len(quality.words(data["body"])),issues=[issue])
        db.execute("""INSERT INTO mail_quality_versions VALUES(?,?,?,?,?,?,?,?)""",
                   (attempt,root,number,dump(snapshot),data["subject"],data["body"],dump(checked),utc_now()))
        _event(db,attempt,"generated" if number==1 else "revised",request_id=attempt)
        _event(db,attempt,"fact_check_failed",[issue],attempt)
        state="fact_check_failed"
        db.execute("UPDATE mail_attempts SET state=? WHERE id=?",(state,attempt))
    db.commit()
    return attempt,state

def normalized_body(text):
    return re.findall(r"\w+",unicodedata.normalize("NFKC",text).casefold())


def _store_version(db,root,attempt,number,b,mail,checked,*,local=False):
    selection={owner:list(dict.fromkeys(k for c in mail.claims if c.owner==owner for k in c.keys))
               for owner in ("customer","supplier")}
    generated=dict(**mail.model_dump(),citations=selection["customer"],selection={"supplier_ids":selection["supplier"]},
                   angle=b["angle"],match_reason=b["match_reason"],checks=b["unknowns"])
    db.execute("UPDATE mail_attempts SET generated=? WHERE id=?",(dump(generated),attempt))
    db.execute("""INSERT INTO mail_quality_versions(version_id,draft_id,ordinal,brief_snapshot,subject,body,
                  fact_check_result,created) VALUES(?,?,?,?,?,?,?,?)""",
               (attempt,root,number,dump(b),mail.subject,mail.body,dump(checked),utc_now()))
    _event(db,attempt,"generated" if number==1 else "revised",request_id=None if local else attempt)
    previous=db.execute("SELECT body FROM mail_quality_versions WHERE draft_id=? AND ordinal=?",(root,number-1)).fetchone()
    stalled=previous is not None and normalized_body(previous["body"])==normalized_body(mail.body)
    if not checked["passed"]:
        _event(db,attempt,"fact_check_failed",checked["issues"],attempt)
        db.execute("UPDATE mail_attempts SET state='fact_check_failed' WHERE id=?",(attempt,))
    if stalled:
        _event(db,attempt,"revision_no_progress",[{"problem":"修订前后的规范化正文一致"}])
        db.execute("UPDATE mail_attempts SET state='revision_no_progress' WHERE id=?",(attempt,))
    elif number==2 and checked["passed"] and "generation_brief" not in b:
        _event(db,attempt,"needs_manual_review",request_id=attempt)
        db.execute("UPDATE mail_attempts SET state='draft',review='pending_review' WHERE id=?",(attempt,))
    db.commit()
    return stalled


def _generate_sections(db, lead, scene, batch, brief, audit, limit, on_response, replay=None, revision=None):
    wire=audit["generation_brief"]
    completed=2 if revision else int(replay is not None)
    _reserve_company(db,batch,lead,scene,wire,limit,completed=completed)
    root,payload=revision if revision else (None,{"brief":wire})
    for number in ((2,) if revision else (1,2)):
        stage="initial" if number==1 else "revision"
        if replay and number==1:
            attempt,parts=replay
        else:
            attempt,parts,state=_request(db,lead,scene,batch,stage,brief,payload,
                        sections.WRITE if number==1 else sections.REWRITE,sections.Sections,root,limit,on_response)
        root=root or attempt
        if parts is None:
            _,state=_invalid_version(db,root,attempt,number,audit,state)
            break
        parts=parts.resolve_ids(wire)
        mail=parts.assemble(audit)
        checked=sections.verify(audit,parts,mail)
        content={"subject":mail.subject,"body":mail.body}
        if len(sections.encoded(content).encode())>sections.EMAIL_BYTES:
            checked["passed"]=False
            checked["issues"].append(dict(rule_id="MAIL-SIZE",category="length",text=mail.body,missing_evidence="reviewable mail size"))
        if replay and number==1:
            stored=db.execute("SELECT subject,body FROM mail_quality_versions WHERE version_id=?",(attempt,)).fetchone()
            if not checked["passed"] or tuple(stored)!=(mail.subject,mail.body):
                db.rollback()
                raise ValueError("原稿仍未通过硬规则或正文不一致")
            generated=json.loads(db.execute("SELECT generated FROM mail_attempts WHERE id=?",(attempt,)).fetchone()[0])
            generated.update(claims=mail.model_dump()["claims"],citations=parts.customer_evidence_ids)
            db.execute("UPDATE mail_attempts SET generated=?,state='recorded' WHERE id=?",(dump(generated),attempt))
            _event(db,attempt,"fact_check_passed",request_id=attempt)
            db.commit()
        else:
            if _store_version(db,root,attempt,number,audit,mail,checked):
                state="revision_no_progress"
                break
        if not checked["passed"]:
            state="fact_check_failed"
            break
        db.execute("BEGIN IMMEDIATE")
        request,qa,transport=_request(db,lead,scene,batch,"qa" if number==1 else "final_qa",brief,
                {"brief":wire,"email":content},sections.QA,sections.Verdict,root,limit,on_response)
        problems=[]
        if qa is None:
            state="needs_manual_review"
            problems=[{"problem":"QA "+transport}]
        else:
            state="pending_review" if qa.passed else "qa_failed"
            problems=[{"problem":finding} for finding in qa.findings]
        _event(db,attempt,state,problems,request)
        extra=sections.editorial_findings(wire,parts) if qa else []
        if extra:
            state="qa_failed"
            _event(db,attempt,"editorial_qa_failed",[{"problem":p} for p in extra])
        db.execute("UPDATE mail_attempts SET state=? WHERE id=?",("draft" if state=="pending_review" else state,attempt))
        db.commit()
        if state!="qa_failed" or number==2:
            break
        findings=qa.findings+extra
        if len(sections.encoded(findings).encode())>sections.ISSUE_BYTES:
            break
        payload={"brief":wire,"v1":content,"qa_issues":findings}
        db.execute("BEGIN IMMEDIATE")
        entry=scenario_row(db,lead,scene)
        if entry["contact_restricted"] or entry["tier"] not in ("A","B") or needs_evidence_review(
                brief,brief_for(entry,brief["language"],db),[k for k in parts.customer_evidence_ids]):
            break
    db.execute("""UPDATE mail_cohort_reservations SET status=?,tokens_left=0,calls_left=0
                  WHERE batch=? AND prospect_id=? AND scenario_id=?""",(state,batch,lead,scene))
    db.commit()
    return attempt,"draft" if state=="pending_review" else state


def resume_checked_initial(db, version_id, *, call_limit=16, on_response=None):
    """Continue a known, unchanged v1 after correcting ID resolution. Never repeat a paid stage."""
    if config.PROVIDER!="openai_compat" or urlsplit(config.OPENAI_BASE_URL or "").hostname!="api.deepseek.com":
        raise ValueError("需要 DeepSeek 官方接口")
    db.execute("BEGIN IMMEDIATE")
    row=db.execute("""SELECT a.*,c.response,v.brief_snapshot FROM mail_attempts a
           JOIN mail_quality_calls c ON a.id=c.attempt_id JOIN mail_quality_versions v ON v.version_id=a.id
           WHERE a.id=? AND a.state='fact_check_failed' AND a.review='pending_review' AND v.ordinal=1
           AND c.stage='initial' AND c.http_status=200 AND NOT EXISTS
           (SELECT 1 FROM mail_quality_calls q WHERE q.draft_id=a.id AND q.stage!='initial')
           AND NOT EXISTS(SELECT 1 FROM mail_revisions WHERE draft_id=a.id)""",(version_id,)).fetchone()
    if not row:
        db.rollback()
        raise ValueError("只能继续已收到响应且未执行 QA 的原始初稿")
    lead,scene=row["prospect_id"],row["scenario_id"]
    entry=scenario_row(db,lead,scene)
    brief=json.loads(row["brief"])
    audit=json.loads(row["brief_snapshot"])
    if entry["contact_restricted"] or entry["tier"] not in ("A","B") or needs_evidence_review(
            brief,brief_for(entry,"de",db),audit["generation_brief"]["customer"]):
        db.rollback()
        raise ValueError("重新核对联系限制和来源")
    return _generate_sections(db,lead,scene,row["batch"],brief,audit,call_limit,on_response,
                              (version_id,sections.Sections.model_validate_json(row["response"])))


def review_recorded_wording(db, version_id, *, call_limit=16):
    """Apply the editing checks to a previously QA'd v1 before any human decision."""
    if config.PROVIDER!="openai_compat" or urlsplit(config.OPENAI_BASE_URL or "").hostname!="api.deepseek.com":
        raise ValueError("需要 DeepSeek 官方接口")
    db.execute("BEGIN IMMEDIATE")
    row=db.execute("""SELECT a.*,q.response,v.brief_snapshot,v.subject,v.body FROM mail_attempts a
        JOIN mail_quality_versions v ON v.version_id=a.id JOIN mail_quality_calls q ON q.attempt_id=a.id
        WHERE a.id=? AND v.ordinal=1 AND a.state='draft' AND a.review='pending_review' AND
        NOT EXISTS(SELECT 1 FROM mail_revisions WHERE draft_id=a.id) AND
        NOT EXISTS(SELECT 1 FROM mail_quality_calls WHERE draft_id=a.id AND stage='revision')""",(version_id,)).fetchone()
    if not row or quality_history(db,version_id)[0]["semantic_qa"]!="pending_review":
        db.rollback()
        raise ValueError("需要当前初稿的独立语义通过记录且没有人工编辑")
    audit=json.loads(row["brief_snapshot"])
    wire=audit["generation_brief"]
    parts=sections.Sections.model_validate_json(row["response"]).resolve_ids(wire)
    issues=sections.editorial_findings(wire,parts)
    if not issues:
        db.commit()
        return version_id,"draft"
    lead,scene=row["prospect_id"],row["scenario_id"]
    entry=scenario_row(db,lead,scene)
    brief=json.loads(row["brief"])
    if entry["contact_restricted"] or entry["tier"] not in ("A","B") or needs_evidence_review(
            brief,brief_for(entry,"de",db),parts.customer_evidence_ids):
        db.rollback()
        raise ValueError("联系限制或来源已变化")
    payload={"brief":wire,"v1":{"subject":row["subject"],"body":row["body"]},"qa_issues":issues}
    _event(db,version_id,"editorial_qa_failed",[{"problem":p} for p in issues])
    db.execute("UPDATE mail_attempts SET state='qa_failed' WHERE id=?",(version_id,))
    return _generate_sections(db,lead,scene,row["batch"],brief,audit,call_limit,None,revision=(version_id,payload))


def generate(db, lead, scene, batch, language="de", new_version=False, *, call_limit=5, on_response=None,
             defer_revision=False, editorial_notes=None, internal_preview=False):
    if config.PROVIDER!="openai_compat" or urlsplit(config.OPENAI_BASE_URL or "").hostname!="api.deepseek.com":
        raise ValueError("需要 DeepSeek 官方接口")
    db.execute("BEGIN IMMEDIATE")
    entry=scenario_row(db,lead,scene)
    if entry["contact_restricted"] or entry["tier"] not in ("A","B"):
        db.rollback()
        raise ValueError("该潜客受限或需要核实")
    brief=brief_for(entry,language,db)
    old=current_draft(db,lead,scene)
    if old and not new_version:
        db.commit()
        stale=needs_evidence_review(old["brief"],brief,old["generated"]["citations"])
        return old["id"],"existing_review_needed" if stale else "existing"
    if internal_preview:
        brief["internal_preview"]=True
    else:
        if not entry.get("email_contactable_prospect"):
            db.rollback()
            raise ValueError("正式开发邮件需要已确认主体及官网公开业务邮箱")
        if not any(e["kind"]=="source_statement" for e in brief["evidence"].values()) or not any(f["field"] in ("product","series","specification","advantage")
                for f in brief["capabilities"].values()):
            db.rollback()
            raise ValueError("生成邮件需要可追溯的客户证据和供应商产品事实")
        brief["recipient_email"]=entry["official_business_emails"][0]
        recipient=db.execute("""SELECT email_purpose,outreach_suitability FROM assessed_emails
            WHERE email=? AND prospect_id=? AND entity_id=? AND verification_status='official_business'
            ORDER BY observed_at DESC LIMIT 1""",(brief["recipient_email"],lead,entry["entity_id"])).fetchone()
        brief["recipient_purpose"],brief["outreach_suitability"]=tuple(recipient)
        brief["entity_id"]=entry["entity_id"]
        brief["marketing_basis"]="unknown"
    if db.execute("""SELECT 1 FROM mail_attempts WHERE prospect_id=? AND scenario_id=?
                     AND state IN ('reserved','unknown')""",(lead,scene)).fetchone():
        db.rollback()
        raise ValueError("已有状态未知的请求，需要人工核对账本")
    previous=db.execute("""SELECT a.id,a.state FROM mail_attempts a JOIN mail_quality_calls c ON c.attempt_id=a.id
                        WHERE batch=? AND prospect_id=? AND scenario_id=? AND c.stage='initial'""",
                        (batch,lead,scene)).fetchone()
    if previous:
        latest=db.execute("""SELECT a.id,a.state FROM mail_quality_versions v JOIN mail_attempts a ON a.id=v.version_id
                             WHERE v.draft_id=? AND v.ordinal=2""",(previous["id"],)).fetchone()
        db.commit()
        return tuple(latest or previous)
    b=quality.snapshot(brief,entry)
    angle=entry["scope"].get("catalogue_question")
    if not angle and brief.get("catalogue",{}).get("model") and language=="de" and b["supplier_id"]=="tidenvo" and any(
            f["kind"]=="source_statement" for f in b["customer"].values()):
        angle=next((a for a,m in sections.PLANS if m==b["model"]),None)
    if language=="de" and b["supplier_id"]=="tidenvo" and (angle,b["model"]) in sections.PLANS:
        audit=quality.snapshot(brief_for(entry,language,db,full_model=True),entry)
        return _generate_sections(db,lead,scene,batch,brief,sections.project(audit,angle),call_limit,on_response)
    if editorial_notes:
        b["editorial_notes"]=editorial_notes
    root,mail,state=_request(db,lead,scene,batch,"initial",brief,{"brief":b},quality.WRITE,quality.AuthoredEmail,
                             None,call_limit,on_response)
    if not mail:
        return _invalid_version(db,root,root,1,b,state)
    checked=quality.check(b,mail)
    _store_version(db,root,root,1,b,mail,checked)
    if not checked["passed"]:return root,"fact_check_failed"
    db.execute("BEGIN IMMEDIATE")
    try:
        request,qa,state=_request(db,lead,scene,batch,"qa",brief,dict(brief=b,email=mail.model_dump()),
                                  quality.QA,quality.Assessment,root,call_limit,on_response)
    except ValueError as exc:
        _event(db,root,"needs_manual_review",[{"problem":str(exc)}])
        db.execute("UPDATE mail_attempts SET state='needs_manual_review' WHERE id=?",(root,))
        db.commit()
        raise
    if not qa:
        _event(db,root,"needs_manual_review",[{"problem":"QA "+state}],request)
        db.execute("UPDATE mail_attempts SET state='needs_manual_review' WHERE id=?",(root,))
        db.commit()
        return root,"needs_manual_review"
    status="pending_review" if qa.passed else "qa_failed"
    _event(db,root,status,[i.model_dump() for i in qa.issues],request)
    db.execute("UPDATE mail_attempts SET state=? WHERE id=?",("draft" if qa.passed else status,root))
    db.commit()
    if not qa.passed and not defer_revision:
        return auto_revise(db,root,call_limit=call_limit,on_response=on_response)
    return root,"draft" if qa.passed else status


def auto_revise(db,root,*,call_limit=5,on_response=None):
    if config.PROVIDER!="openai_compat" or urlsplit(config.OPENAI_BASE_URL or "").hostname!="api.deepseek.com":
        raise ValueError("需要 DeepSeek 官方接口")
    db.execute("BEGIN IMMEDIATE")
    row=db.execute("""SELECT a.*,v.brief_snapshot FROM mail_attempts a JOIN mail_quality_versions v
                      ON v.version_id=a.id WHERE a.id=? AND v.ordinal=1""",(root,)).fetchone()
    previous=db.execute("""SELECT a.id,a.state FROM mail_attempts a JOIN mail_quality_calls c ON c.attempt_id=a.id
                           WHERE c.draft_id=? AND c.stage='revision'""",(root,)).fetchone()
    if previous:
        db.commit()
        return tuple(previous)
    if not row or row["state"]!="qa_failed":
        db.rollback()
        raise ValueError("仅硬规则通过且独立语义核查失败的 v1 可修订")
    entry=scenario_row(db,row["prospect_id"],row["scenario_id"])
    brief=json.loads(row["brief"])
    old=json.loads(row["generated"])
    if entry["contact_restricted"] or entry["tier"] not in ("A","B") or needs_evidence_review(
            brief,brief_for(entry,brief["language"],db),old["citations"]):
        db.rollback()
        raise ValueError("当前档案、证据或联系限制已变化")
    b=json.loads(row["brief_snapshot"])
    if "generation_brief" in b:
        db.rollback()
        raise ValueError("该版本使用整家预留流程，禁止另行重发修订")
    issues=json.loads(db.execute("SELECT issues FROM mail_quality_events WHERE version_id=? AND status='qa_failed'",
                                 (root,)).fetchone()[0])
    keys=sorted({k for c in old["claims"] for k in c["keys"]})
    # The independent review's diagnoses are inputs, its proposed new statements are not evidence.
    diagnoses=[{"category":i["category"],"problem":i["problem"],"passage":i.get("passage","")} for i in issues]
    payload=dict(brief=b,v1={k:old[k] for k in ("subject","body")},eligible_keys=keys,qa_issues=diagnoses,
                 constraint="禁止增加 Brief 之外的新事实")
    attempt,mail,state=_request(db,row["prospect_id"],row["scenario_id"],row["batch"],"revision",brief,payload,
                                "Change the specific sentences identified by qa_issues. "+quality.REWRITE,
                                quality.AuthoredEmail,root,call_limit,on_response)
    if not mail:
        return _invalid_version(db,root,attempt,2,b,state)
    checked=quality.check(b,mail,prior_keys=keys)
    if _store_version(db,root,attempt,2,b,mail,checked):
        return attempt,"revision_no_progress"
    if not checked["passed"]:return attempt,"fact_check_failed"
    # No second semantic call is permitted. A human resolves the independent reviewer's findings.
    return attempt,"needs_manual_review"


def retry_unknown_qa(db, version_id, original_request, batch, *, call_limit=1):
    """Explicit one-shot recovery for an identified initial QA timeout, never a generation retry."""
    db.execute("BEGIN IMMEDIATE")
    v=db.execute("""SELECT a.*,v.subject,v.body,v.brief_snapshot FROM mail_quality_versions v
             JOIN mail_attempts a ON a.id=v.version_id WHERE v.version_id=? AND v.ordinal=1""",(version_id,)).fetchone()
    call=db.execute("""SELECT a.state,a.created,a.elapsed,q.* FROM mail_attempts a JOIN mail_quality_calls q
             ON q.attempt_id=a.id WHERE a.id=? AND q.draft_id=? AND q.stage='qa'""",(original_request,version_id)).fetchone()
    existing=db.execute("SELECT attempt_id FROM mail_quality_calls WHERE draft_id=? AND stage='qa_retry'",(version_id,)).fetchone()
    if existing:
        db.commit()
        return existing[0],"already_requested"
    if not v or not call or call["state"]!="unknown":
        db.rollback()
        raise ValueError("仅可显式恢复指定版本的 unknown QA 请求")
    events=quality_history(db,version_id)[0]
    if v["review"]!="pending_review" or events["human_revisions"] or not events["latest_fact_check_result"]["passed"] or v["state"]!="needs_manual_review":
        db.rollback()
        raise ValueError("该初稿的审核状态已变化")
    saved=json.loads(call["request"])
    if saved["user"].get("email")!={"subject":v["subject"],"body":v["body"]} or saved["schema"]!=sections.Verdict.model_json_schema():
        db.rollback()
        raise ValueError("原 QA 请求与正文或返回结构不匹配")
    qa=None
    if call["response"]:
        try:
            restored=sections.Verdict.model_validate_json(call["response"])
            if restored.consistent():
                qa=restored
        except ValueError:
            pass
    request=original_request
    if qa is None:
        elapsed=(datetime.now(timezone.utc)-datetime.fromisoformat(call["created"])).total_seconds()
        if elapsed-(call["elapsed"] or 0)<5:
            db.rollback()
            raise ValueError("原请求结束后至少退避五秒")
        if config.PROVIDER!="openai_compat" or urlsplit(config.OPENAI_BASE_URL or "").hostname!="api.deepseek.com":
            db.rollback()
            raise ValueError("需要 DeepSeek 官方接口")
        request,qa,transport=_request(db,v["prospect_id"],v["scenario_id"],batch,"qa_retry",json.loads(v["brief"]),
                                saved["user"],saved["system"],sections.Verdict,version_id,call_limit,None)
    if qa is None:
        status="needs_manual_review"
        issues=[{"problem":"原 QA 状态 unknown；本次重试 "+transport}]
    else:
        status="pending_review" if qa.passed else "qa_failed"
        issues=[{"problem":p} for p in qa.findings]
    _event(db,version_id,status,issues,request)
    db.execute("UPDATE mail_attempts SET state=? WHERE id=?",("draft" if status=="pending_review" else status,version_id))
    db.commit()
    return request,status


def quality_history(db, version_id):
    root=db.execute("""SELECT draft_id FROM mail_quality_versions WHERE version_id=?
                    UNION SELECT coalesce(v.draft_id,c.draft_id) FROM mail_quality_calls c
                    LEFT JOIN mail_quality_versions v ON v.version_id=c.draft_id WHERE c.attempt_id=?""",(version_id,version_id)).fetchone()
    if not root:
        return []
    versions=[]
    for row in db.execute("SELECT * FROM mail_quality_versions WHERE draft_id=? ORDER BY ordinal",(root[0],)):
        v=dict(row)
        for key in ("brief_snapshot","fact_check_result"):
            v[key]=json.loads(v[key])
        events=[dict(e) for e in db.execute("SELECT * FROM mail_quality_events WHERE version_id=? ORDER BY id",
                                            (v["version_id"],))]
        for e in events:e["issues"]=json.loads(e["issues"])
        v["events"]=events
        v["latest_fact_check_result"]=dict(v["fact_check_result"])
        checks=[e for e in events if e["status"] in ("fact_check_failed","fact_check_passed")]
        if checks:
            v["latest_fact_check_result"].update(passed=checks[-1]["status"]=="fact_check_passed",issues=checks[-1]["issues"])
        v["human_revisions"]=[dict(r) for r in db.execute(
            "SELECT * FROM mail_revisions WHERE draft_id=? ORDER BY id",(v["version_id"],))]
        v["status"]=next(e["status"] for e in reversed(events) if e["status"]!="approval_blocked")
        stages=("initial","qa","qa_retry") if v["ordinal"]==1 else (("revision","final_qa","") if v["ordinal"]==2 else ("","",""))
        v["requests"]=[dict(c) for c in db.execute("""SELECT c.attempt_id,c.stage,c.http_status,c.estimated_usd,
                       a.model,a.reserved,a.input_tokens,a.output_tokens,a.error,a.created,a.state
                       FROM mail_quality_calls c JOIN mail_attempts a ON a.id=c.attempt_id
                       WHERE (c.draft_id=? AND (c.stage IN (?,?,?) OR c.attempt_id=?))
                          OR (c.draft_id=? AND c.stage='version_qa') ORDER BY c.attempt_id""",
                       (root[0],*stages,v["version_id"],v["version_id"]))]
        v["usage"]={k:sum(r[k] for r in v["requests"]) if all(r[k] is not None for r in v["requests"]) else None
                    for k in ("input_tokens","output_tokens","estimated_usd")}
        qa_ids={r["attempt_id"] for r in v["requests"] if r["stage"] in ("qa","final_qa","qa_retry","version_qa")}
        decision=next((e for e in reversed(events) if e["request_id"] in qa_ids
                       and e["status"] in ("qa_failed","pending_review","needs_manual_review")),None)
        v["semantic_qa"]=decision["status"] if decision else ("no_result" if qa_ids else "not_run")
        v["qa_issues"]=decision["issues"] if decision else []
        v["editorial_issues"]=[i for e in events if e["status"]=="editorial_qa_failed" for i in e["issues"]]
        versions.append(v)
    return versions


def revise(db, draft_id, subject, body, status, *, expected_revision=None):
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    row = db.execute("SELECT * FROM mail_attempts WHERE id=? AND state='draft'",(draft_id,)).fetchone()
    if not row or not subject.strip() or not body.strip() or status not in ("pending_review","edited","approved","rejected"):
        raise ValueError("草稿或人工审核输入无效")
    previous = db.execute("SELECT subject,body,id FROM mail_revisions WHERE draft_id=? ORDER BY id DESC LIMIT 1",
                          (draft_id,)).fetchone()
    if expected_revision is not None and expected_revision != (previous["id"] if previous else 0):
        raise ValueError("邮件版本已变化，请重新读取")
    if status == "pending_review" or (row["review"] == "approved" and previous and
                                      (previous["subject"],previous["body"]) != (subject,body) and status == "approved"):
        status = "edited"
    if status=="approved":
        entry = scenario_row(db,row["prospect_id"],row["scenario_id"])
        if entry["contact_restricted"]:
            raise ValueError("禁止联系")
        saved = json.loads(row["brief"])
        if entry["tier"] not in ("A","B") or needs_evidence_review(saved, brief_for(entry,saved["language"],db),
                                                                 json.loads(row["generated"])["citations"]):
            raise ValueError("当前档案或证据需要重新核对")
        version=db.execute("SELECT brief_snapshot FROM mail_quality_versions WHERE version_id=?",(draft_id,)).fetchone()
        if version:
            checked=quality.check(json.loads(version[0]),quality.Email(subject=subject,body=body,claims=[]),human=True)
            if not checked["passed"]:
                _event(db,draft_id,"approval_blocked",checked["issues"])
                db.commit()
                raise ValueError("草稿含未经确认的承诺或未通过硬规则")
        elif unsupported_details(saved,subject+" "+body):
            raise ValueError("草稿含供应商档案未确认的具体承诺")
    db.execute("INSERT INTO mail_revisions VALUES(NULL,?,?,?,?,?)",(draft_id,utc_now(),subject,body,status))
    db.execute("UPDATE mail_attempts SET review=? WHERE id=?",(status,draft_id))
    if db.execute("SELECT 1 FROM mail_quality_versions WHERE version_id=?",(draft_id,)).fetchone():
        _event(db,draft_id,status)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db",type=Path,required=True)
    sub=parser.add_subparsers(dest="command",required=True)
    gen=sub.add_parser("generate")
    gen.add_argument("--cohort",type=Path,required=True)
    gen.add_argument("--batch",required=True,help="重复运行使用同一预算账本 ID")
    gen.add_argument("--language",choices=("de","en","fr"),default="de")
    gen.add_argument("--new-version",action="store_true")
    gen.add_argument("--max-calls",type=int,choices=range(1,17),default=5)
    show=sub.add_parser("show")
    show.add_argument("draft_id", type=int)
    edit=sub.add_parser("review")
    edit.add_argument("draft_id",type=int)
    edit.add_argument("--file",type=Path,required=True,help="UTF-8 JSON with subject, body and review")
    args=parser.parse_args()
    if not args.db.is_file():
        parser.error("先导入潜客数据库")
    with database(args.db,read_only=args.command=="show") as db:
        if args.command!="show":
            db.executescript(SCHEMA)
        if args.command=="show":
            row = db.execute("SELECT * FROM mail_attempts WHERE id=?", (args.draft_id,)).fetchone()
            if not row:
                parser.error("未知草稿 ID")
            data = dict(row)
            data["quality_versions"] = quality_history(db,args.draft_id)
            for key in ("brief","generated"):
                data[key] = json.loads(data[key]) if data[key] else None
            data["revisions"] = [dict(r) for r in db.execute(
                "SELECT * FROM mail_revisions WHERE draft_id=? ORDER BY id", (args.draft_id,))]
            data["final"] = None
            if data["state"] == "draft":
                entry = scenario_row(db, row["prospect_id"], row["scenario_id"])
                if data["revisions"] and approval_current(entry,data,db):
                    latest = data["revisions"][-1]
                    snapshot=next((v["brief_snapshot"] for v in data["quality_versions"]
                                   if v["version_id"]==args.draft_id),None)
                    if snapshot:
                        safe=quality.check(snapshot,quality.Email.model_construct(subject=latest["subject"],
                                           body=latest["body"],claims=[]),human=True)["passed"]
                    else:
                        safe=not unsupported_details(data["brief"],latest["subject"]+" "+latest["body"])
                    if safe:
                        data["final"] = latest
            if row["input_tokens"] is not None and row["output_tokens"] is not None:
                data["estimated_usd"] = (row["input_tokens"]*PRICE_IN + row["output_tokens"]*PRICE_OUT)/1e6
            print(json.dumps(data, ensure_ascii=False, indent=2))
            return
        if args.command=="review":
            data=json.loads(args.file.read_text("utf-8-sig"))
            revise(db,args.draft_id,data["subject"],data["body"],data["review"],
                   expected_revision=data.get("expected_revision", 0))
            return
        cohort=json.loads(args.cohort.read_text("utf8"))
        if not 1<=len(cohort)<=5 or any(not isinstance(pair,list) or len(pair)!=2 for pair in cohort):
            parser.error("每批需要 1–5 个潜客与场景 ID 对")
        repairs=[]
        for lead,scene in cohort:
            try:
                root,status=generate(db,lead,scene,args.batch,args.language,args.new_version,
                                     call_limit=args.max_calls,defer_revision=True)
                print(lead[:10],root,status)
                if status=="qa_failed":
                    repairs.append(root)
            except (ValueError,sqlite3.IntegrityError) as exc:
                db.rollback()
                print(lead[:10],"skipped",str(exc))
        for root in repairs:
            try:
                print(root,*auto_revise(db,root,call_limit=args.max_calls))
            except (ValueError,sqlite3.IntegrityError) as exc:
                db.rollback()
                print(root,"skipped",str(exc))


if __name__=="__main__":
    main()
