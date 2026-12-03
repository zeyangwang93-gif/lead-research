"""Evaluate contact preparation from archived evidence and collect public business channels."""
import re
from bs4 import Comment
from urllib.parse import unquote, urljoin, urlsplit

from business_evidence import stated_roles, uncertain
from source_roles import assortment_cue, directory_listing
from facts import normalized
from fetcher import EMAIL_RE
from product_match import product_match
from research_fetch import collect, same_site
from research_windows import ResearchBudget
from sources import SourceSnapshot, utc_now, digest
from market_rules import legal_terms
from outreach_identity import operator_evidence

CONTACT_TERMS = ("contact", "kontakt", "nous-contacter", "contatti",
                 "customer-service", "service-client", "business-enquiries", "vertrieb", "wholesale",
                 "procurement", "purchasing", "einkauf", "achats")
CONTACT_PAGE = re.compile(r"\b(contacts?|kontakt(?:formular)?|contactez|contacter|contatti|customer.service|service.client)\b", re.I)
SALES = {"sales", "vente", "ventes", "commercial", "vertrieb", "wholesale", "trade", "b2b", "business"}
PURCHASING = {"purchasing", "procurement", "sourcing", "achat", "achats", "einkauf"}
GENERAL = {"info", "contact", "kontakt", "office", "enquiries", "inquiries", "service", "support",
           "hello", "bonjour", "accueil", "kundenservice", "serviceclient", "customer-service", "general"}
OPERATION = {"offers_product", "manufactures", "operates_as", "resells_brands", "carries_brands",
             "purchases_goods", "commissions_manufacture", "commissions_design"}
CATALOGUE = re.compile(r"\b(buy|acheter|kaufen|shop|professionnels|wholesale|add to cart|sortiment)\b"
                       r"|/(?:p|product|products|produkte|produits)/", re.I)


def legacy_readiness(context, observation):
    triage = observation["inferences"].get("archived_triage") or {}
    signals = {"product_claim_ids": [], "business_claim_ids": [], "counter_claim_ids": []}
    if observation["prescreen_status"] not in ("ok","hold"):
        return dict(status="technical_failure", reason=observation["prescreen_status"], **signals)
    verified = observation["verified_source_statements"]
    if triage.get("label") in {"irrelevant", "excluded"} and triage.get("next_action") == "screen_out":
        ids = {f["claim_id"] for f in verified}
        signals["counter_claim_ids"] = [c for c in triage.get("counter_ids", []) if c in ids]
        if signals["counter_claim_ids"]:
            return dict(status="not_relevant", reason="supported_exclusion", **signals)
    for fact in verified:
        if fact["predicate"] in OPERATION:
            signals["business_claim_ids"].append(fact["claim_id"])
        if fact["predicate"] not in {"lists_product", "offers_product", "manufactures"}:
            continue
        if product_match(context, fact["object"]).level != "series":
            continue
        signals["product_claim_ids"].append(fact["claim_id"])
        if fact.get("evidence_url") and CATALOGUE.search(fact["passage"] + " " + urlsplit(fact["evidence_url"]).path):
            if fact["claim_id"] not in signals["business_claim_ids"]:
                signals["business_claim_ids"].append(fact["claim_id"])
    if triage.get("next_action") == "review":
        status, reason = "needs_evidence", "conflicting_evidence"
    elif not signals["product_claim_ids"]:
        status, reason = "needs_evidence", "target_series_unconfirmed"
    elif not signals["business_claim_ids"]:
        status, reason = "needs_evidence", "business_activity_unconfirmed"
    else:
        status, reason = "ready", "target_series_and_business_activity"
    return dict(status=status, reason=reason, **signals)


FINDABLE = {"ready_to_find_contact", "find_contact_with_review"}
LEGACY_STATUS = {"ready": "find_contact_with_review", "not_relevant": "unrelated"}
PRODUCT_RELATIONS = {"lists_product", "offers_product", "manufactures"}
MODE_ROLES = {
    "oem": {"brand", "importer"}, "odm": {"brand", "importer"},
    "brand_distribution": {"distributor", "wholesaler", "importer", "retailer"},
    "wholesale": {"distributor", "wholesaler", "importer", "retailer"},
}
BUYER_RELATIONS = {
    "oem": {"commissions_manufacture"}, "odm": {"commissions_design"},
    "brand_distribution": {"resells_brands"}, "wholesale": {"purchases_goods", "resells_brands"},
}
WHOLESALE_TITLE = re.compile(r"\b(?:votre grossiste en|your (?:trade )?wholesaler of|ihr großhändler für)\b", re.I)
SPECIALIST = re.compile(r"(?:^|[.!?\n])\s*(?:der [a-zäöüß]+spezialist seit \d{4}|"
                        r"the [a-z -]+ specialist since \d{4})[.!]", re.I)
OEM_PROVIDER = re.compile(r"\b(?:we (?:offer|provide) (?:oem|odm|contract manufacturing)|"
                          r"nous proposons (?:des services oem|la fabrication sous contrat)|"
                          r"wir bieten (?:oem|auftragsfertigung))\b")
EXCLUSIVE_NON_BUYER = re.compile(
    r"^(?:we (?:only|exclusively) (?:provide (?:freight forwarding|logistics services)|"
    r"publish (?:independent )?(?:editorial reviews|directories)))[.!]?$")


def _official_search_hints(domain, sources, matching_urls):
    """Page-cited operating hints, separate from accepted claims and buyer relationships."""
    hints = []
    for source in sources:
        url = source.get("accessed_url") or source.get("original_url")
        if not url or not same_site(url, domain) or url not in matching_urls:
            continue
        for field, pattern, kind in (("title", WHOLESALE_TITLE, "wholesale_self_description"),
                                     ("text", SPECIALIST, "specialist_self_description")):
            text = source[field]
            match = pattern.search(text)
            if match:
                hints.append(dict(kind=kind, source_id=source["source_id"], url=url, field=field,
                                  start=match.start(), end=match.end(), quote=match.group()))
    return hints


def layered_readiness(context, observation):
    """Decide whether to look for a channel, using evidence scoped to this supplier scenario."""
    legacy = legacy_readiness(context, observation)
    if observation.get("search_status") not in (None, "ok"):
        legacy.update(status="technical_failure", reason=observation["search_status"])
    triage = observation["inferences"].get("archived_triage") or {}
    verified = observation["verified_source_statements"] if legacy["status"] != "technical_failure" else []
    matches = {
        f["claim_id"]: product_match(context, f["object"]) for f in verified
        if f["predicate"] in PRODUCT_RELATIONS
    }
    products = [f for f in verified if f["claim_id"] in matches
                and matches[f["claim_id"]].level != "no_catalogue_term"]
    territory = {normalized(m) for m in context.target_markets}
    market = [f for f in verified if f["predicate"] in {"ships_to", "operates_in"}
              and normalized(f["object"]) in territory and (
                  not f.get("product") or product_match(context, f["product"]).level != "no_catalogue_term")]
    requested = {normalized(role) for role in context.target_customer_types}
    allowed_roles = MODE_ROLES[context.mode] & requested
    role_signals, buyer_signals, unscoped_buyers, commerce, adverse, providers = [], [], [], [], [], []
    for fact in verified:
        predicate = fact["predicate"]
        text = normalized(fact["passage"])
        product_scope = fact.get("product")
        if not product_scope and predicate == "purchases_goods":
            product_scope = fact.get("object")
        in_scope = not product_scope or product_match(context, product_scope).level != "no_catalogue_term"
        in_market = not fact.get("market") or normalized(fact["market"]) in territory
        roles = set()
        if predicate == "operates_as":
            roles = set(fact.get("stated_roles") or stated_roles(fact["object"]))
            if not roles:
                roles.add(normalized(fact["object"]))
        if predicate == "owns_brand":
            roles.add("brand")
        if roles.intersection(allowed_roles) and in_scope and in_market:
            role_signals.append(fact)
        if predicate in BUYER_RELATIONS[context.mode] and in_scope and in_market:
            if product_scope:
                role_signals.append(fact)
                buyer_signals.append(fact)
            else:
                unscoped_buyers.append(fact)
        if predicate == "publishes_reviews" or roles.intersection({
            "media", "media outlet", "publisher", "directory", "business directory", "service", "service provider",
            "logistics", "logistics provider", "freight forwarder",
        }):
            adverse.append(fact)
        if predicate == "only_offers" and EXCLUSIVE_NON_BUYER.fullmatch(text):
            adverse.append(fact)
        if context.mode in {"oem", "odm"} and not uncertain(text) and OEM_PROVIDER.match(text):
            providers.append(fact)

    for fact in products:
        url = fact.get("evidence_url")
        if fact["predicate"] == "offers_product" or (url and CATALOGUE.search(fact["passage"] + " " + urlsplit(url).path)):
            commerce.append(fact)
        elif any(m["predicate"] == "ships_to" and m["source_id"] == fact["source_id"] for m in market):
            # A product listing paired with the operator's own delivery statement is a commerce clue.
            commerce.append(fact)

    urls = {f["evidence_url"] for f in products if f.get("evidence_url")}
    domain = products[0]["candidate_id"] if products else None
    hints = _official_search_hints(domain, observation.get("sources", []), urls) if domain else []
    hints = [h for h in hints if (h["kind"] == "specialist_self_description" or "wholesaler" in allowed_roles)]
    series = any(m.level == "series" for m in matches.values())
    gaps = []
    if not series:
        gaps.append("confirm_target_series" if products else "confirm_product_category")
    if not role_signals:
        gaps.append("confirm_compatible_business_role")
    if not market:
        gaps.append("confirm_target_market")
    if products and any(not fact.get("evidence_url") for fact in products):
        gaps.append("confirm_original_product_source")
    if providers:
        gaps.append("differentiate_oem_provider_from_buyer")
    if not buyer_signals:
        gaps.append("confirm_cooperation_direction")
    if triage.get("next_action") == "review" or adverse and (role_signals or unscoped_buyers or commerce or hints):
        gaps.append("resolve_conflicting_business_evidence")

    explicit_negative = [f for f in adverse if EXCLUSIVE_NON_BUYER.fullmatch(normalized(f["passage"]))]
    if legacy["status"] == "technical_failure":
        status, reason = "technical_failure", legacy["reason"]
    elif legacy["status"] == "not_relevant" or (explicit_negative and not role_signals):
        status, reason = "unrelated", "supported_exclusion"
    elif "resolve_conflicting_business_evidence" in gaps:
        status, reason = "needs_evidence", "conflicting_evidence"
    elif adverse:
        status, reason = "needs_evidence", "editorial_or_service_only_evidence"
    elif not products:
        status, reason = "needs_evidence", "product_category_unconfirmed"
    elif providers and not role_signals:
        status, reason = "needs_evidence", "oem_supplier_direction_only"
    elif role_signals and any(matches[f["claim_id"]].level == "series" and f.get("evidence_url") for f in products):
        status, reason = "ready_to_find_contact", "series_and_compatible_role"
    elif role_signals or unscoped_buyers or commerce or hints:
        status, reason = "find_contact_with_review", "relevant_product_with_commercial_clue"
    else:
        status, reason = "needs_evidence", "business_activity_unconfirmed"
    return dict(
        status=status, reason=reason, rule_version="contact-preparation-v2", review_questions=gaps,
        product_matches={k: v.model_dump() for k, v in matches.items()},
        product_claim_ids=[f["claim_id"] for f in products],
        business_claim_ids=list(dict.fromkeys(
            f["claim_id"] for f in role_signals + unscoped_buyers + commerce + providers)),
        buyer_relation_claim_ids=[f["claim_id"] for f in buyer_signals],
        market_claim_ids=[f["claim_id"] for f in market],
        counter_claim_ids=list(dict.fromkeys(legacy["counter_claim_ids"] + [f["claim_id"] for f in adverse])),
        operating_hints=hints,
    )


TIERS = {"ready_to_find_contact": "A", "find_contact_with_review": "B", "needs_evidence": "C",
         "unrelated": "D", "technical_failure": "technical_failure"}
RETAIL_CLUE = re.compile(r"\b(add to cart|shop online|in den warenkorb|acheter en ligne|ajouter au panier|"
                         r"our (?:brands|range)|unser sortiment|nos marques|notre gamme|online.shop|"
                         r"grossiste|großhandel|wholesaler|importateur|fachhandel)\b", re.I)
LOW_INTENT = re.compile(r"\b(editorial|reviews?|vergleichstest|testbericht|annuaire|directory|yellow pages|"
                        r"marketplace|freight forwarding|logistics services|classement)\b", re.I)
NEGATED_OFFER = re.compile(r"\b(?:do not|don't|no longer|nicht mehr|keine?[nrs]?|ne vendons (?:pas|plus)|"
                           r"ne proposons (?:pas|plus))\b", re.I)


def readiness(context, observation):
    directories = {}
    for s in observation.get("sources", []):
        listing = directory_listing(s["title"], s["text"])
        if listing:
            directories[s["source_id"]] = dict(**listing, source_id=s["source_id"], url=s.get("original_url"))
    if directories:
        # Archived claims from legacy verifiers must not qualify the directory publisher either.
        observation = dict(observation, verified_source_statements=[
            f for f in observation["verified_source_statements"] if f["source_id"] not in directories])
    result = layered_readiness(context, observation)
    result.update(rule_version="development-tier-v2", search_clues=[], directory_sources=list(directories.values()))
    if result["status"] not in {"technical_failure", "unrelated"}:
        for s in observation.get("sources", []):
            if s["source_id"] in directories:
                continue
            url = s.get("accessed_url") or s.get("original_url")
            if not url or not same_site(url, s["candidate_id"]):
                continue
            title, body = s["title"], s["text"]
            if LOW_INTENT.search(title + " " + urlsplit(url).path):
                continue
            if context.mode in {"oem", "odm"} and OEM_PROVIDER.search(normalized(body + " " + title)):
                if not result["buyer_relation_claim_ids"]:
                    result.update(status="needs_evidence", reason="oem_supplier_direction_only")
                    break
            # Pair a complete product phrase with an observable trading cue from the same hit.
            # Query text, inferred country and business names are never inputs to this test.
            for field, value in (("title", title), ("text", body)):
                for segment in re.finditer(r"[^\n.!?;|]{3,360}", value):
                    if NEGATED_OFFER.search(segment.group()):
                        continue
                    match = product_match(context, segment.group())
                    if match.level == "no_catalogue_term":
                        continue
                    inventory = assortment_cue(segment.group())
                    cue = inventory or RETAIL_CLUE.search(title) or RETAIL_CLUE.search(body)
                    if cue:
                        result["search_clues"].append(dict(source_id=s["source_id"], url=url, field=field,
                            start=segment.start(), end=segment.end(), product_excerpt=segment.group(),
                            match=match.model_dump(), trade_excerpt=cue.group(),
                            trade_start=segment.start()+cue.start() if inventory else cue.start(),
                            trade_field=field if inventory else ("title" if RETAIL_CLUE.search(title) else "text")))
                        break
                else:
                    continue
                break
        if (result["search_clues"] and result["status"] == "needs_evidence" and
                result["reason"] in {"business_activity_unconfirmed", "product_category_unconfirmed"} and
                not result["counter_claim_ids"]):
            if not any(f.get("semantic_status") == "revoked" for f in observation.get("unconfirmed_or_revoked_claims", [])):
                result.update(status="find_contact_with_review", reason="product_and_trade_in_search_hit")
                result["review_questions"].append("verify_search_snippet_before_personalization")
    if directories and result["status"] == "needs_evidence":
        result["review_questions"].append("identify_listed_company_and_find_its_own_site")
    result["tier"] = TIERS[result["status"]]
    return result


def page_channels(domain, source, soup):
    """Keep same-host, role-based addresses and identifiable first-party contact endpoints."""
    url = source.accessed_url
    heading = " ".join(tag.get_text(" ", strip=True) for tag in soup.find_all(["title", "h1"]))
    is_contact_page = CONTACT_PAGE.search(urlsplit(url).path + " " + heading)
    records = {}

    def add(kind, value, department=None):
        records[kind, value] = dict(kind=kind, value=value, department=department, source_url=url,
                                    requested_url=source.original_url, discovered_at=source.observed_at,
                                    verification="official_site_listed",
                                    deliverability="not_tested" if kind == "business_email" else "not_applicable")

    if is_contact_page:
        add("contact_page", url)
    for form in soup.find_all("form"):
        endpoint = urljoin(url, form.get("action") or url)
        fields = {str(field.get("name", "")).casefold() for field in form.find_all("textarea")}
        form_hint = " ".join([str(form.get("id", "")), " ".join(form.get("class", [])), endpoint])
        # A contact page can also contain product-search and subscription forms.
        if (is_contact_page and fields and same_site(endpoint, domain)
                and not re.search(r"newsletter|subscribe|search|login|comment", form_hint, re.I)):
            add("contact_form", url)
    for tag in soup(["script", "style", "noscript", "template", "svg", "iframe", "head"]):
        tag.decompose()
    addresses = {
        *EMAIL_RE.findall(soup.get_text(" ", strip=True)),
        *(unquote(tag["href"][7:].split("?", 1)[0]) for tag in soup.select('a[href^="mailto:" i]')),
    }
    for address in addresses:
        if not EMAIL_RE.fullmatch(address):
            continue
        local, email_host = address.casefold().rsplit("@", 1)
        if email_host.removeprefix("www.") != domain:
            continue
        department = ("sales" if local in SALES else "purchasing" if local in PURCHASING
                      else "general" if local in GENERAL else None)
        if department:
            add("business_email", address.casefold(), department)
    return list(records.values())


def mailbox_role(local):
    typ=("online_shop" if local in {"onlineshop","online-shop"} else "sales" if local in SALES else "purchasing" if local in PURCHASING else
             "info" if local=="info" else "support" if local in {"support","kundenservice","customer-service","service","serviceclient"} else
             "general_business" if local in GENERAL else "other_business")
    eligible= (typ in ("online_shop","sales","purchasing","general_business","info") or
                                    local in {"partners","partnerschaften","partnerships","handel","export"})
    return typ,eligible


def mailbox_evidence(domain,source,soup):
    raw=str(soup)
    fingerprint=digest(raw)
    occurrences=[]
    for a in soup.select('a[href^="mailto:" i]'):
        if a.find_parent(["template","noscript","head","iframe"]):
            continue
        href=a["href"]
        occurrences.append((unquote(href[7:].split("?",1)[0]),"mailto",href))
    for node in soup.find_all(string=True):
        if isinstance(node,Comment) or node.find_parent(["style","script","head","template","noscript","svg","iframe"]):
            continue
        for match in EMAIL_RE.finditer(str(node)):
            occurrences.append((match.group(),"page_text",str(node)[max(0,match.start()-75):match.end()+75]))
    result=[]
    for address,kind,snippet in dict.fromkeys(occurrences):
        if not EMAIL_RE.fullmatch(address):
            continue
        email=address.casefold()
        local,host=email.rsplit("@",1)
        typ,allowed=mailbox_role(local)
        eligible=host==domain and allowed
        result.append(dict(email=email,email_type=typ,source_url=source.original_url,final_url=source.accessed_url,
            page_title=source.title,source_type=kind,raw_evidence_snippet=snippet,observed_at=source.observed_at,
            snapshot_hash=fingerprint,eligible=eligible))
    return result


def find_channels(homepage, domain, seeds, *, pages, requests, request_meter=None, targeted=False, markets=None):
    started = utc_now()
    ledger, errors, channels = [], [], []

    owners,mailboxes,visits=[],[],[]
    prior_entity=None
    def inspect(source, soup):
        nonlocal prior_entity
        directory=bool(directory_listing(source.title,soup.get_text(" ",strip=True)))
        evidence=mailbox_evidence(domain,source,soup)
        identities=operator_evidence(source,soup,markets) if not directory else [dict(ambiguous=True)]
        owners.extend(identities)
        for item in evidence:
            item["directory"]=directory
            item["eligible"] &= not directory
        mailboxes.extend(evidence)
        found=page_channels(domain,source,soup) if not directory else []
        listed={c["value"] for c in found if c["kind"]=="business_email"}
        for item in evidence:
            if item["eligible"] and item["email"] not in listed:
                found.append(dict(kind="business_email",value=item["email"],department=item["email_type"],
                                  source_url=item["final_url"],requested_url=item["source_url"],
                                  discovered_at=item["observed_at"],verification="official_site_listed",deliverability="not_tested"))
                listed.add(item["email"])
        channels.extend(found)
        visits.append(dict(url=source.original_url,final_url=source.accessed_url,status=200,
                           emails=len(evidence),channels=len(found),operator_sources=len(identities)))
        if targeted and hasattr(request_meter,"previously_verified"):
            found_ids={o.get("entity_id") for o in identities}
            if len(found_ids)==1 and None not in found_ids:
                entity=found_ids.pop()
                if request_meter.previously_verified(entity):
                    prior_entity=entity
                    return True
        return (not targeted and len({o.get("entity_id") for o in owners})==1 and all("entity_id" in o for o in owners)
                and any(e["eligible"] for e in mailboxes))

    snapshots = [SourceSnapshot(candidate_id=domain, kind="search", original_url=url,
                                observed_at=None, title="", text="")
                 for url in seeds if same_site(url, domain)]
    notices = legal_terms(markets or [domain.rsplit(".", 1)[-1]])
    fetched, _ = collect(homepage, domain, snapshots,
                         ResearchBudget(pages=min(pages,4), web_requests=requests, model_requests=0),
                         (*CONTACT_TERMS, *notices), ledger, errors, legal_terms=notices, on_page=inspect, targeted_only=True,request_meter=request_meter)
    return dict(previously_verified_entity=prior_entity,verification_sources=[p.model_dump() for p in fetched] if targeted else [],started_at=started, pages=[p.accessed_url for p in fetched], requests=ledger,
                errors=errors, channels=channels, operators=owners,mailboxes=mailboxes,visits=visits,paid_api_cost_usd=0)
