"""Evidence-scoped German catalogue outreach: only the projection is sent to the model."""
import json
import re
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field
from mail_quality import Attribution, Email, TITLE_NOTE, check

EMAIL_BYTES=2100
ISSUE_BYTES=2200

# Each entry restricts one recorded cooperation angle to verified catalogue values.
PLANS = {
    ("dealer_range", "TD-PC201"): (
        {"nominal_pool_area": ("400 m²", "400 m² Reinigungsfläche laut Katalog"),
         "rated_battery_runtime": ("4 h", "4 Stunden Akkulaufzeit laut Katalog")},
        "Beide Katalogwerte in einem Satz. Zum Schluss nur fragen, ob die Katalogseite für den Einkauf interessant wäre."),
    ("waterline", "TD-PC403"): (
        {"cleaning_modes": ("All-cover / Wall / Floor / Waterline", "separat wählbares Programm für die Wasserlinie")},
        "Die besondere Programmwahl einmal im Produktabsatz. Fragen, ob diese Ausrichtung zur Sortimentsplanung passt."),
    ("control_options", "TD-PC302"): (
        {"cleaning_modes": ("4", "vier Reinigungsmodi"), "filter_capacity": ("4 L", "Filterkorb mit 4 L Fassungsvermögen"),
         "app_control": ("Optional", "App-Steuerung optional")},
        "Konfiguration für den Onlineshop. Nach der bevorzugten Bedienvariante fragen."),
    ("surface_buoy", "TD-PC103"): (
        {"surface_collection": ("Included with cleaning buoy", "Beim TD-PC103 gehört die Reinigungsboje zur Ausstattung."),
         "cleaning_coverage": ("Floor, walls and waterline; surface via cleaning buoy", "Die Boje sammelt Schmutz an der Wasseroberfläche.")},
        "Die Boje als konkreten Ansatz vorstellen. Fragen, ob eine Abbildung bei der Einordnung helfen würde."),
}

WRITE = """Deutsche B2B-Erstkontaktmail. Nur Briefdaten verwenden, keinerlei Fertigungs-, Beschaffungs- oder Leistungsversprechen.
customer_paragraph: nur belegtes Kundenangebot, mit customer_evidence_ids (e-Schlüssel). supplier_paragraph: nur das Katalogmodell und alle ausgewählten Merkmale, mit supplier_fact_ids (p-Schlüssel). closing_question: eine kurze Frage zum Ansatz, ohne Aufzählung. Keine Anrede oder Signatur ausgeben. Natürlich, knapp, konkret. Zahlen und Vorteil nur einmal nennen. Keine Werbeslogans, Disclaimer oder fünf aufeinanderfolgenden Titelwörter. Kurzer Betreff ohne Zahlenwerte. Richtwert 80–130 Wörter, kürzer zulässig."""
QA = """Unabhängige Prüfung der deutschen Erstkontaktmail gegen den Brief: korrekte Subjekte, vollständige Merkmale, Optionen, Kundenbezug, natürliche Sprache, eine konkrete Frage, keine Wiederholung oder erfundenen Versprechen. Eine kurze natürliche Mail ist zulässig. Die Aussage über das genannte Modell nicht auf andere Modelle übertragen. Nur sachlich begründete Mängel melden, knapp und konkret. Keine stilistischen Alternativen als Fehler. passed=true genau dann, wenn keine Mängel."""
REWRITE = "Ändere zuerst die konkret beanstandeten Sätze aus qa_issues. Eine unveränderte Fassung ist keine Revision. " + WRITE

class Sections(BaseModel):
    model_config = ConfigDict(extra="forbid")
    subject: str = Field(min_length=1,max_length=115)
    customer_paragraph: str = Field(min_length=1,max_length=650)
    customer_evidence_ids: list[str] = Field(min_length=1,max_length=6)
    supplier_paragraph: str = Field(min_length=1,max_length=650)
    supplier_fact_ids: list[str] = Field(min_length=1,max_length=6)
    closing_question: str = Field(min_length=1,max_length=185)

    def resolve_ids(self, wire):
        # The provider can return either the short request key or the exact stable ID.
        # Resolve inside each owner's namespace; an unknown ID will still fail verify.
        customers={f["evidence_id"]:k for k,f in wire["customer"].items()}
        products={f["fact_id"]:k for k,f in wire["supplier"].items()}
        return self.model_copy(update={
            "customer_evidence_ids":[customers.get(k,k) for k in self.customer_evidence_ids],
            "supplier_fact_ids":[products.get(k,k) for k in self.supplier_fact_ids]})

    def assemble(self, audit):
        wire=audit["generation_brief"]
        claims=[Attribution(span=self.customer_paragraph,owner="customer",keys=self.customer_evidence_ids),
                Attribution(span=self.supplier_paragraph,owner="supplier",keys=[
                    wire["supplier"][k]["fact_id"] if k in wire["supplier"] else k for k in self.supplier_fact_ids]),
                Attribution(span=wire["signature"],owner="supplier",keys=[audit["signature_key"]])]
        body="\n\n".join(("Guten Tag,",self.customer_paragraph,self.supplier_paragraph,self.closing_question,
                          "Mit freundlichen Grüßen\n"+wire["signature"]))
        return Email(subject=self.subject,body=body,claims=claims)

class Verdict(BaseModel):
    passed: bool
    findings: list[Annotated[str,Field(min_length=1,max_length=120)]] = Field(max_length=4)

    def consistent(self):
        return self.passed != bool(self.findings)

def encoded(obj):
    return json.dumps(obj,ensure_ascii=False,sort_keys=True,separators=(",",":"))

def project(audit, angle):
    fields, purpose=PLANS[angle,audit["model"]]
    sources=audit["supplier"]
    sign=next(k for k,f in sources.items() if f["field"]=="company" and f["references"])
    chosen={}
    for i,(field,(expected,german)) in enumerate(fields.items(),1):
        key=f'{audit["supplier_id"]}/{audit["model"]}/{field}'
        fact=sources[key]
        if fact["value"].split(": ",1)[-1]!=expected or not fact["references"]:
            raise ValueError("目录事实已变化或缺少定位："+key)
        pages=sorted({r["page"] for r in fact["references"]})
        if audit["model"]=="TD-PC103":
            if not any(r["page"]==3 and "TD-PC103" in r["original"] and "Included" in r["original"] for r in fact["references"]):
                raise ValueError("缺少 PC103 型号级 Included 证据")
            pages=[p for p in pages if p in (3,7)]
        chosen[f"p{i}"]=dict(fact_id=key,de=german,pages=pages)
    customers={}
    for key,f in audit["customer"].items():
        if f["kind"]!="source_statement":
            continue
        description=f["quote"]
        if f["relation"]=="operates_as" and f["role"] in ("wholesaler","retailer"):
            description={"wholesaler":"Fachgroßhandel für Pooltechnik","retailer":"Einzelhandel / Onlineshop"}[f["role"]]
        elif "Patrol PURE" in description and "Boden- / Wand- / Wasserlinienreinigung" in description:
            description="Patrol PURE im Sortiment zur Reinigung von Boden, Wänden und Wasserlinie"
        elif "Patrol PURE" in description and "Boden- / Wand-" in description:
            description="Patrol PURE im Sortiment zur Boden- und Wandreinigung"
        elif "CF400CL" in description and "kabellose Reinigung" in description:
            description="CF400CL im Shop: kabelloser Poolroboter"
        elif "Beatbot AquaSense 2 Pro" in description and "Wasseroberfläche" in description:
            description="Beatbot AquaSense 2 Pro im Sortiment; Reinigung auch an der Wasseroberfläche"
        elif "Beatbot AquaSense 2" in description:
            description="Poolroboter im Angebot, darunter der Beatbot AquaSense 2"
        customers[key]=dict(evidence_id=f["evidence_id"],de=description,url=f["url"])
    if not customers:
        raise ValueError("缺少官网客户证据")
    wire=dict(supplier_id=audit["supplier_id"],profile_version=audit["profile_version"],model=audit["model"],
              company=audit["customer_name"],signature=sources[sign]["value"],customer=customers,supplier=chosen,angle=purpose,
              title_rule=TITLE_NOTE)
    included={s["fact_id"] for s in chosen.values()} | {f["evidence_id"] for f in customers.values()} | {sources[sign]["evidence_id"]}
    all_ids={f["evidence_id"] for owner in ("supplier","customer") for f in audit[owner].values()}
    return dict(audit,generation_brief=wire,signature_key=sign,included_fact_ids=sorted(included),excluded_fact_ids=sorted(all_ids-included))

def verify(audit,sections,mail):
    wire=audit["generation_brief"]
    scoped=dict(audit,supplier={k:f for k,f in audit["supplier"].items() if f["evidence_id"] in audit["included_fact_ids"]},
                customer={k:audit["customer"][k] for k in wire["customer"]},
                product_fact_ids=[f["fact_id"] for f in wire["supplier"].values()])
    result=check(scoped,mail)
    issues=result["issues"]
    def flag(rule,part,need):
        issues.append(dict(rule_id=rule,category="paragraph_scope",text=part,missing_evidence=need))
    customer=sections.customer_paragraph
    product=sections.supplier_paragraph
    question=sections.closing_question
    if set(sections.customer_evidence_ids)-wire["customer"].keys() or re.search(r"\b(?:TIDENVO|TD-(?:PC|PS)\d+)\b",customer,re.I):
        flag("CUSTOMER-SCOPE",customer,"customer evidence only")
    cited_customer=" ".join(audit["customer"][k]["quote"] for k in sections.customer_evidence_ids if k in wire["customer"])
    # A similar product category alone cannot authorize an attributed configuration.
    feature_terms={"app_control":r"\bapp\b","surface_collection":r"\b(?:Reinigungsboje|Boje)\b",
                   "filter_capacity":r"Filterkorb","rated_battery_runtime":r"Akkulaufzeit",
                   "cleaning_modes":r"(?:separat|eigenständig|eigenes).{0,40}(?:Programm|Modus)|vier Reinigungsmodi"}
    for selected in wire["supplier"].values():
        pattern=feature_terms.get(selected["fact_id"].rsplit("/",1)[-1])
        if pattern and re.search(pattern,customer,re.I) and not re.search(pattern,cited_customer,re.I):
            flag("CUSTOMER-FEATURE",customer,"customer source confirming configuration")
    if set(sections.supplier_fact_ids)!=wire["supplier"].keys() or wire["model"] not in product:
        flag("SUPPLIER-SCOPE",product,"all and only selected supplier fact keys and model")
    names=set()
    for f in wire["customer"].values():
        names.update(re.findall(r"\b(?:[A-Z]+\d+[A-Z]+|Beatbot|AquaSense|Patrol PURE)\b",f["de"],re.I))
    if any(n.casefold() in product.casefold() for n in names):
        flag("CUSTOMER-IN-SUPPLIER",product,"customer-only product name")
    if not re.fullmatch(r"[^.!?\n]+\?",question.strip()) or re.search(r"\d|\b(?:wir bieten|Sie führen|Sie kaufen)\b",question.replace(wire["model"],""),re.I):
        flag("CLOSING",question,"one question without new facts or specifications")
    if any("\n" in p.strip() for p in (customer,product,question)):
        flag("PARAGRAPH",mail.body,"three individual paragraphs")
    if wire["model"]=="TD-PC103" and re.search(r"optional|je nach|wahlweise|auf Wunsch",product,re.I):
        flag("MODEL-CONFIG",product,"PC103 includes cleaning buoy")
    if wire["model"]=="TD-PC403" and re.search(r"selbstaufricht|selbst wieder auf|\d+\s*m²",product,re.I):
        flag("EXCLUDED",product,"selected waterline mode only")
    if wire["model"]=="TD-PC103" and re.search(r"laufzeit|akkudauer|\d+\s*(?:h|Stunden?)\b",product,re.I):
        flag("EXCLUDED",product,"selected buoy configuration only")
    if "robotic pool cleaning solutions" in (mail.subject+" "+mail.body).lower():
        flag("LANGUAGE",mail.body,"German product description")
    result["passed"]=not issues
    return result


def editorial_findings(wire, parts):
    """Check identifiable writing defects separately from claim attribution and the independent model vote."""
    issues=[]
    if "wasserlini" in parts.supplier_paragraph.casefold() and "wasserlini" in parts.closing_question.casefold():
        issues.append("Der Schluss wiederholt das Wasserlinienprogramm. Nur nach Interesse an diesem Ansatz fragen.")
    if re.search(r"Tastenbedienung|Fernbedienung",parts.closing_question,re.I) and not re.search(
            r"Tastenbedienung|Fernbedienung",str(wire["supplier"]),re.I):
        issues.append("Die Frage setzt eine unbelegte Bedienalternative voraus. Nur nach Interesse an der belegten Option fragen.")
    if re.search(r"Kunden, die (?:genau )?darauf (?:achten|Wert legen)",parts.customer_paragraph,re.I):
        issues.append("Vorlieben der Endkunden sind unbelegt. Nur das tatsächlich gelistete Angebot beschreiben.")
    return issues
