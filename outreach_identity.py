"""First-party legal identity and scenario-specific email qualification."""
from bs4 import Comment, NavigableString
from urllib.parse import urlsplit
import re

from domain_identity import parent_mail_host
from sources import digest
from source_roles import directory_listing

from market_rules import MARKETS, market_ids

def operator_evidence(source, soup, markets=None):
    if markets is None:
        # Archived standalone page inspections may have only a country-code hostname.
        markets = [(urlsplit(source.accessed_url).hostname or "").rsplit(".", 1)[-1]]
    results = []
    for code in market_ids(markets):
        results.extend(_operator_for_market(source, soup, code))
    if len(results) > 1:
        return [dict(ambiguous=True)]
    return results


def _operator_for_market(source, soup, code):
    rules = MARKETS[code]
    # Restrict ownership assertions to legal notices or publisher footers.
    text=soup.get_text("\n",strip=True)
    if directory_listing(source.title,text):
        return []
    heading = " ".join([source.title, *(h.get_text(" ", strip=True) for h in soup.select("h1,h2"))]).casefold()
    legal = any(term in heading for term in rules["legal_pages"])
    form = rules["forms"]
    name_pattern = re.compile(r"^([\w][\w &.,’'-]{0,85}?\s+(" + form + r"))$", re.I)
    leading_form = re.compile(r"^(" + form + r")\s+(?!au capital\b)[\w][\w &.,’\x27-]{1,85}$", re.I) if rules.get("leading_form") else None
    section=soup if legal else soup.find("footer")
    if section is None:
        return []
    if legal:
        section=soup.find("main") or soup.body or soup
    # Inline markup is typographic. Block boundaries and line breaks separate declarations.
    def pieces(node):
        if isinstance(node,Comment):
            return
        if isinstance(node,NavigableString):
            yield str(node)
            return
        if node.name in ("script","style","template","nav","head"):
            return
        block=node.name in ("p","div","br","li","h1","h2","h3","address","tr","td","section","footer")
        if block:
            yield "\n"
        for child in node.children:
            yield from pieces(child)
        if block:
            yield "\n"
    lines=[" ".join(line.split()) for line in " ".join(pieces(section)).splitlines() if line.strip()]
    body="\n".join(lines)
    names={}
    declarations=[]
    proprietor=set()
    for i,line in enumerate(lines):
        label = re.search(rules["declaration"], line, re.I) if "declaration" in rules else None
        value=line
        if label:
            tail=line[label.end():].lstrip(" :,-")
            next_value=tail or next(iter(lines[i+1:i+2]),"")
            declarations.append(line if tail else line+" "+next_value)
            if label[1].casefold() in ("inhaber","inhaberin") and re.fullmatch(r"[A-ZÄÖÜ][\w'-]+(?: [A-ZÄÖÜ][\w'-]+){1,3}",next_value):
                proprietor.add(next_value)
            if label[1].casefold().startswith(("inhaber","betrieben")):
                value=tail
        prefix = rules.get("name_prefix")
        if prefix:
            value = re.sub(prefix, "", value, flags=re.I)
        match=name_pattern.fullmatch(value)
        if match:
            names[match[1]]=match[2]
        elif leading_form and (match := leading_form.fullmatch(value)):
            names[value] = match[1]
    if not names and len(proprietor)==1:
        names[proprietor.pop()]=""
    vats = {re.sub(r"\s", "", v.upper()) for v in re.findall(rules["vat"], body, re.I)} if rules["vat"] else set()
    courts = {v.casefold() for v in re.findall(rules["court"], body, re.I)} if "court" in rules else set()
    numbers = {typ+re.sub(r"\s","",num) for typ,num in re.findall(rules["register"], body)} if "register" in rules else set()
    if rules["registration"]:
        numbers = {re.sub(r"\s", "", v.upper()) for v in re.findall(rules["registration"], body, re.I)}
    if rules.get("establishment_registration"):
        numbers.update(re.sub(r"\s", "", v.upper()) for v in re.findall(rules["establishment_registration"], body, re.I))
    taxes = set(re.findall(rules["tax"], body, re.I)) if "tax" in rules else set()
    if any(len(s)>1 for s in (names,vats,numbers,courts,taxes)):
        return [dict(ambiguous=True)]
    if len(names)!=1:
        return []
    name,form=next(iter(names.items()))
    register=next(iter(numbers),"")
    court=next(iter(courts),"")
    vat=next(iter(vats),"")
    tax=next(iter(taxes),"")
    reg=vat or (f"{code}:{court}:{register}" if court and register else "")
    if not reg and register and rules["registration"]:
        reg = code + ":" + register
    if not reg and tax and declarations:
        reg=f"{code}:tax:{tax}:{name.casefold()}"
    address = rules.get("operator_address")
    if not reg and legal and declarations and address and re.search(address["postal"], body) and any(
            re.search(address["street"], line, re.I) for line in lines):
        reg="site_operator:"+digest([urlsplit(source.accessed_url).hostname,name.casefold()])
    if not reg:
        return []
    return [dict(entity_id=digest(["official_registration",reg]),registration=reg,name=name,legal_form=form,
                 vat_id=vat,tax_number=tax,commercial_register=register,register_court=court,
                 declaration="\n".join(declarations),url=source.accessed_url,snippet=body,
                 observed=source.observed_at,fingerprint=digest(body))]


def assess_mailboxes(domain,entity,operators,mailboxes):
    """A parent-domain address needs an explicit operator contact on an identity-bearing page."""
    from contact_preparation import mailbox_role
    identity_urls={o["url"]:o for o in operators if entity and o.get("entity_id")==entity}
    anchors={}
    for item in mailboxes:
        operator=identity_urls.get(item["final_url"])
        email=item["email"]
        if not operator or item.get("directory"):
            continue
        for occurrence in re.finditer(r"(?:^|\n)\s*E[- ]?Mail\s*:?\s*"+re.escape(email)+r"(?:\s|$)",operator["snippet"],re.I):
            context=operator["snippet"][max(0,occurrence.start()-700):occurrence.start()].casefold()
            start=context.rfind(operator["name"].casefold())
            if start>=0 and not re.search(r"konzern|holding|muttergesellschaft|datenschutzbeauftrag|third.party|externer|group contact",context[start:]):
                anchors[email]=operator["url"]
                break
    for item in mailboxes:
        email=item["email"]
        local,email_host=email.rsplit("@",1)
        page_host=urlsplit(item["final_url"]).hostname
        typ,permitted=mailbox_role(local)
        same_host=email_host==domain
        parent=parent_mail_host(page_host,email_host) and email in anchors
        owned=bool(entity and not item.get("directory") and (same_host or parent))
        official=owned
        permitted=permitted and not item.get("directory") and (same_host or parent)
        status=("official_business" if owned else "operator_unconfirmed") if permitted else "needs_review"
        purpose=typ if official and typ not in ("online_shop","other_business") else "needs_review"
        yield item,dict(entity_id=entity if owned else None,verification_status=status,email_type=typ,
                        email_purpose=purpose,outreach_suitability="business_contact" if permitted and purpose!="needs_review" else "needs_review",
                        page_host=page_host,email_host=email_host,identity_url=anchors.get(email) or next(iter(identity_urls),None) if owned else None,
                        official_email_found=int(official))


def evidence_table(db):
    return "assessed_emails" if db.execute("SELECT 1 FROM sqlite_master WHERE name='assessed_emails'").fetchone() else "email_evidence"


def qualification(db,entry):
    lead=entry["id"]
    scene=entry["scenario_id"]
    owners=db.execute("SELECT DISTINCT entity FROM operator_evidence_current WHERE lead=?",(lead,)).fetchall()
    entity=owners[0][0] if len(owners)==1 else None
    if entity:
        names={r[0].strip().casefold() for r in db.execute("SELECT DISTINCT name FROM operator_sources WHERE entity=?",(entity,))}
        if len(names)!=1:
            entity=None
    restricted=entry["contact_restricted"]
    if entity:
        restricted=restricted or bool(db.execute("""SELECT 1 FROM operator_sources s JOIN prospects p ON p.id=s.lead
          WHERE s.entity=? AND p.supplier=? AND (p.do_not_contact OR
          (SELECT value FROM state_events WHERE prospect_id=p.id AND field='unsubscribe' ORDER BY id DESC LIMIT 1)='true'
          OR EXISTS (SELECT 1 FROM scenarios WHERE prospect_id=p.id AND id=? AND review='declined')) LIMIT 1""",
          (entity,entry["supplier"],scene)).fetchone())
    table=evidence_table(db)
    emails=[r[0] for r in db.execute(f"""SELECT DISTINCT e.email FROM {table} e JOIN channel_runs r ON r.id=e.run
           WHERE e.prospect_id=? AND r.scenario_id=? AND e.entity_id=? AND e.verification_status='official_business'
           AND NOT EXISTS(SELECT 1 FROM state_events WHERE prospect_id=? AND field='invalid_channel' AND value=e.email)
           ORDER BY e.email""",(lead,scene,entity,lead))]
    published=[r[0] for r in db.execute(f"""SELECT DISTINCT email FROM {table} e JOIN channel_runs r ON r.id=e.run
        WHERE e.prospect_id=? AND r.scenario_id=? AND e.verification_status IN ('official_business','operator_unconfirmed')
        AND NOT EXISTS(SELECT 1 FROM state_events WHERE prospect_id=e.prospect_id AND field='invalid_channel' AND value=e.email)
        ORDER BY email""",(lead,scene))]
    identity_sources=[dict(r) for r in db.execute("""SELECT s.entity AS entity_id,e.registration,s.name,s.url,
        s.snippet,s.observed,s.fingerprint FROM operator_sources s JOIN outreach_entities e ON e.id=s.entity
        WHERE s.lead=? ORDER BY s.observed DESC""",(lead,))]
    related=entry["tier"] in ("A","B")
    return dict(entity_id=entity,entity_name=identity_sources[0]["name"] if entity else None,
                identity_sources=identity_sources,identity_status="identified" if entity else "identity_unresolved",
                published_emails=published,official_business_emails=emails,marketing_basis="unknown",contact_restricted=bool(restricted),
                email_contactable_prospect=bool(entity and related and emails and not restricted))
