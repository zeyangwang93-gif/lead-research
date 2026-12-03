"""Extract observable relations. The model cannot confer verification or review status."""
import re
import unicodedata
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from schemas import ProfileText
from sources import Fragment, SourceSnapshot, digest
from business_evidence import operator_statement, stated_roles, uncertain
from source_roles import directory_listing


Predicate = Literal["lists_product", "offers_product", "manufactures", "owns_brand", "resells_brands",
                    "recruits_dealers", "purchases_goods", "commissions_manufacture",
                    "commissions_design", "ships_to", "operates_in", "carries_brands", "refuses_market", "only_offers", "publishes_reviews", "operates_as"]


class EntityRef(BaseModel):
    kind: Literal["site_operator", "named_company", "brand", "unknown"]
    name: str = ""


class ProposedFact(BaseModel):
    model_config = ConfigDict(extra="forbid")
    subject: EntityRef
    predicate: Predicate
    object: ProfileText  # a literal argument, not an inferred customer type
    fragment_id: str
    product: str = ""
    brand: str = ""
    market: str = ""


class CompanyFacts(BaseModel):
    domain: str
    claims: list[ProposedFact]


class FactBatch(BaseModel):
    items: list[CompanyFacts]


class Claim(ProposedFact):
    # A review verifies that the source supports the statement. Independent corroboration requires another source.
    evidence_basis: Literal["source_statement"] = "source_statement"
    identity_fragment_id: str | None = None
    stated_roles: list[str] = Field(default_factory=list)
    claim_id: str
    candidate_id: str
    source_id: str
    passage: str
    located: bool
    applicable: bool
    semantic_status: Literal["supported", "needs_review", "revoked"]
    issue: str = ""
    reviewer: str | None = None
    exclusion_rule: str | None = None
    original_proposal: dict = Field(default_factory=dict)
    field_status: dict[str, str] = Field(default_factory=dict)
    core_supported: bool | None = None
    scope_status: dict[str, str] = Field(default_factory=dict)
    relation_offsets: tuple[int, int] | None = None


def normalized(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


# Conservative anchors for triage. Unrecognised languages/constructions remain reviewable.
# Purchase/distribution checks describe the candidate as buyer, not recipients of its goods.
_RELATIONS = {
    "resells_brands": r"(?:we (?:distribute|stock|import)|wholesaler of|distributeurs? (?:en .{1,35} )?des marques|distributeur exclusif de la marque)",
    "purchases_goods": r"(?:we (?:purchase|buy|import|source)|wir (?:kaufen|importieren)|nous (?:achetons|importons))",
    "commissions_manufacture": r"(?:we (?:commission|outsource|seek manufacturing partners)|manufactured for us|we contract .{0,25}to manufactur)",
    "commissions_design": r"(?:we commission .{0,40}design|we seek .{0,25}design and manufactur)",
    "recruits_dealers": r"(?:become (?:a|our) dealer|distributor portal|händlershop|devenez distributeur)",
    "manufactures": r"(?:we manufactur|manufacturer|fabricant|producent|hersteller)",
    "owns_brand": r"(?:our own brand|we own the brand|notre (?:propre )?marque|unsere eigenmarke)",
    "publishes_reviews": r"(?:tried and tested by our expert test team|independent editorial reviews|we publish buying guides)",
}


def _contains_argument(passage: str, value: str) -> bool:
    value = normalized(value)
    # A substring inside a different Latin word is not a located argument ("tent" in "content").
    left = r"(?<![a-z0-9])" if re.match("[a-z0-9]", value) else ""
    right = r"(?![a-z0-9])" if re.search("[a-z0-9]$", value) else ""
    return bool(re.search(left + re.escape(value) + right, normalized(passage)))


def _shipping_clause(passage: str, region: str):
    """Return raw character offsets only for an affirmative operator shipping statement."""
    prefix = re.match(r"[\s\]•◆▪▶*|#–—-]*(?:(?:home|menu|shipping|delivery)\s*[|◆▪•]\s*)*", passage, re.I)
    start = prefix.end()
    item = re.split(r"[◆▪•|]", passage[start:], maxsplit=1)[0]
    parts = re.split(r"\s+[—–]\s+", item, maxsplit=1)
    lane = parts[0].rstrip()
    # A dash may introduce a restriction. Allow a separate tariff statement,
    # otherwise keep the whole assertion pending rather than remove its scope.
    if len(parts) > 1 and not re.fullmatch(r"[\w -]+ shipping from [€$£]\s*\d+(?:[.,]\d+)?[.!]?",
                                           normalized(parts[1])):
        return None
    if re.search(r"\b(?:except|excluding|excluded|suspended|paused|unavailable|subject to|only|"
                 r"partner|supplier|nur|außer|sauf|uniquement|keine?)\b", normalized(passage)):
        return None
    if re.fullmatch(r"(?:we (?:ship (?:to|within)|deliver (?:to|in))|"
                    r"(?:free )?shipping (?:to|within)|delivery (?:to|in)|livraison (?:partout )?en|"
                    r"versand (?:nach|innerhalb))\s+" + re.escape(normalized(region)) + r"[.!]?", normalized(lane)):
        return start, start + len(lane)
    return None


def _supported(fact: ProposedFact, passage: str, field: str) -> bool:
    text = normalized(passage)
    argument = normalized(fact.object)
    obj = re.escape(argument)
    if uncertain(text) or re.search(r"\b(?:neither|discontinued)\b|不再|不向", text):
        return False
    if "?" in text or re.search(r"\b(?:might|may|if|want to|could)\b", text):
        return False
    if fact.predicate == "ships_to":
        return _shipping_clause(passage, fact.object) is not None
    if fact.predicate == "lists_product":
        if re.search(r"\b(?:portal|sign in|log in)\b", argument):
            return False
        return (field == "title" or text.strip(" .") == argument.strip(" .")
                or bool(re.search(r"\badd to cart\s+" + obj + r"(?!\w)", text))
                or bool(re.fullmatch(obj + r"\s+\d+\.", text)))
    if fact.predicate == "publishes_reviews" and argument == text and "tested by our expert test team" in text:
        return True
    if fact.predicate == "offers_product":
        return bool(re.match(r"(?:we (?:offer|sell|stock)|our (?:range|catalogue) includes)\s+" + obj + r"(?!\w)", text))
    if fact.predicate == "operates_as":
        return bool(re.match(r"(?:we are (?:an? |the )?|nous sommes (?:un |une )?)" + obj + r"(?!\w)", text))
    marker = _RELATIONS.get(fact.predicate)
    if not marker:
        return False  # exclusivity and explicit market refusal require independent review
    match = re.search(marker, text)
    if not match:
        return False
    # The literal argument must belong to this assertion, not the opposite side of another clause.
    tail = re.split(r"[;:!?]|\b(?:but|whereas|while)\b", text[match.start():])[0]
    if fact.predicate in {"commissions_manufacture", "commissions_design", "purchases_goods", "resells_brands"}:
        if match.start() and not re.fullmatch(r"(?:trade |as a |as an? [\w -]+, )", text[:match.start()]):
            return False
        if fact.predicate == "resells_brands" and not re.search(
                r"(?:wholesaler of|we (?:stock|distribute|import)) (?:multiple |several )?(?:independent|third.party|external) "
                r"(?:[\w-]+ )?brands|distributeur exclusif de la marque|distributeurs? des marques", tail):
            return False
        if fact.predicate == "commissions_manufacture" and not re.search(
                r"we seek manufacturing partners|manufactured for us|we outsource (?:production|manufacturing)|"
                r"we (?:commission|contract) .{1,40} (?:to (?:manufacture|produce)|to make)", tail):
            return False
    if fact.predicate == "recruits_dealers" and ("distributor portal" in text or "händlershop" in text):
        return False  # an access link alone does not establish active recruitment
    if fact.predicate == "owns_brand":
        return bool(re.match(r"(?:our own brand|we own the brand|notre (?:propre )?marque|unsere eigenmarke)"
                             r"\s+" + obj + r"(?!\w)", text))
    if fact.predicate == "manufactures":
        return bool(re.match(r"(?:we manufacture|nous fabriquons|wir produzieren)\s+" + obj + r"(?!\w)", text))
    return all(normalized(v) in tail for v in (fact.object, fact.product, fact.market, fact.brand) if v)


def verify_claims(candidate_id: str, sources: list[SourceSnapshot], visible: list[Fragment], proposals: list):
    """Check individual facts; a malformed sibling cannot erase an independently usable one."""
    source_map = {s.source_id: s for s in sources if s.candidate_id == candidate_id}
    spans = {f.fragment_id: f for f in visible}
    claims, rejected = {}, []
    for index, raw in enumerate(proposals):
        if isinstance(raw, ProposedFact):
            raw = raw.model_dump()
        malformed = [name for name in ("product", "brand", "market")
                     if isinstance(raw, dict) and name in raw and not isinstance(raw[name], str)]
        candidate = {k: v for k, v in raw.items() if k not in malformed} if malformed else raw
        try:
            fact = ProposedFact.model_validate(candidate)
        except ValidationError:
            rejected.append({"index": index, "reason": "invalid_relation_schema"})
            continue
        span = spans.get(fact.fragment_id)
        source = source_map.get(span.source_id) if span else None
        if (not source or span.start < 0 or span.fragment_id != f"{span.source_id}:{span.field}:{span.start}"
                or getattr(source, span.field)[span.start:span.end] != span.text):
            rejected.append({"index": index, "reason": "unlocated_fragment"})
            continue
        fields = {"object": fact.object, "subject.name": fact.subject.name,
                  "product": fact.product, "brand": fact.brand, "market": fact.market}
        checks = {k: ("absent" if not v else "located" if _contains_argument(span.text, v) else "unlocated")
                  for k, v in fields.items()}
        checks.update(dict.fromkeys(malformed, "invalid_type"))
        if checks["object"] != "located":
            rejected.append({"index": index, "reason": "unlocated_argument", "field_status": checks})
            continue
        original = fact
        statement = operator_statement(fact, span.text, candidate_id, source, visible)
        if statement:
            fact = fact.model_copy(update={"predicate": statement.predicate})
        missing = [k for k in fields if checks[k] == "unlocated"]
        # Remove unverifiable qualifiers from the usable representation only.
        scope = dict.fromkeys(malformed, "invalid_type")
        for name in ("product", "brand", "market"):
            value = getattr(original, name)
            if not value:
                continue
            if checks[name] == "unlocated":
                scope[name] = "unlocated"
            elif statement and ((name == "market" and statement.market_bound) or
                                (name == "brand" and statement.brand_bound)):
                scope[name] = "bound"
            elif name == "market" and fact.predicate in {"ships_to", "refuses_market"}:
                scope[name] = "bound" if normalized(value) == normalized(fact.object) else "unconfirmed"
            elif name == "product" and _contains_argument(fact.object, value):
                scope[name] = "bound"
            else:
                # Co-occurrence alone does not bind a brand, geography or product to a transaction.
                scope[name] = "unconfirmed"
        isolated = [name for name, status in scope.items() if status != "bound"]
        updates = {name: "" for name in isolated}
        if "subject.name" in missing:
            updates["subject"] = EntityRef(kind="unknown")
        fact = fact.model_copy(update=updates)
        applicable = fact.subject.kind == "site_operator" and not fact.subject.name
        if source.kind == "search" and directory_listing(source.title, source.text):
            applicable = False
        location = source.accessed_url or source.original_url
        if location:
            host = (urlsplit(location).hostname or "").lower().removeprefix("www.")
            applicable = applicable and host == candidate_id
        bare = fact.model_copy(update={"product": "", "brand": "", "market": ""})
        core = bool(statement) or _supported(bare, span.text, span.field)
        # An unscoped listing or editorial observation is safe when independently
        # supported. Removing a market/product constraint from a deal is not.
        safe = not isolated or fact.predicate in {"lists_product", "publishes_reviews"}
        if isolated and fact.predicate == "lists_product" and span.field == "title":
            # A title mentioning a product is weaker than a catalogue title.
            safe = (normalized(fact.object) == normalized(span.text) or
                    bool(re.search(r"\b(?:buy|shop|catalogue|catalog|acheter|achetez|kaufen)\b",
                                   normalized(span.text))))
        supported = applicable and core and safe
        checks["subject"] = "applicable" if applicable else "unconfirmed"
        offsets = None
        if core and fact.predicate == "ships_to":
            offsets = tuple(span.start + n for n in _shipping_clause(span.text, fact.object))
        key = digest([candidate_id, raw if malformed else original.model_dump()])[:24]
        claims[key] = Claim(**fact.model_dump(), claim_id=key, source_id=span.source_id, candidate_id=candidate_id,
                            passage=span.text, located=True, applicable=applicable,
                            semantic_status="supported" if supported else "needs_review",
                            original_proposal=raw, field_status=checks, scope_status=scope, core_supported=core,
                            stated_roles=stated_roles(fact.object) if supported and fact.predicate == "operates_as" else [],
                            relation_offsets=offsets, identity_fragment_id=statement.identity_fragment_id if statement else None,
                            issue=("isolated: " + ", ".join(dict.fromkeys(missing + isolated))) if missing or isolated
                                  else ("" if supported else "subject_or_relation_unconfirmed"))
    return list(claims.values()), rejected


def review_claim(claim: Claim, reviewer: str, *, supported: bool, exclusion_rule: str | None = None) -> Claim:
    """Trusted application/human review, never fields accepted from the model."""
    if not reviewer.strip() or not claim.located or not claim.applicable:
        raise ValueError("复核需要可定位的原文、适用主体和复核人")
    if supported and claim.predicate not in {"lists_product", "publishes_reviews"} and any(
            v != "bound" for v in claim.scope_status.values()):
        raise ValueError("交易范围尚未核实，请先校正限定条件并重新核验")
    return claim.model_copy(update={"semantic_status": "supported" if supported else "revoked",
                                    "reviewer": reviewer, "exclusion_rule": exclusion_rule,
                                    "issue": "" if supported else "revoked_by_review"})
