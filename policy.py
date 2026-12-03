"""Pure, replayable research triage. A deep-research invitation is not a sales recommendation."""
import re
from typing import Literal

from pydantic import BaseModel, Field

from facts import Claim, normalized
from schemas import ICP, ResearchContext
from product_match import ProductMatch, matches_product, product_match

POLICY_VERSION = "fact-triage-v2"
Context = ICP | ResearchContext
MODE_RELATIONS = {
    "brand_distribution": {"resells_brands"}, "wholesale": {"purchases_goods", "resells_brands"},
    "oem": {"commissions_manufacture"}, "odm": {"commissions_design"},
}


class Decision(BaseModel):
    version: str = POLICY_VERSION
    stage: Literal["triage"] = "triage"
    label: Literal["likely_customer", "unsure", "irrelevant", "excluded"]
    next_action: Literal["research", "check_market", "check_channel", "check_identity", "hold", "screen_out", "review"]
    support_ids: list[str]
    counter_ids: list[str]
    gaps: list[str]
    reason: str
    observed_specifications: dict[str, list[str]] = Field(default_factory=dict)
    product_matches: dict[str, ProductMatch] = Field(default_factory=dict)


def decide(context: Context, candidate_id: str, claims: list[Claim]) -> Decision:
    facts = [c for c in claims if c.candidate_id == candidate_id and c.located and c.applicable
             and c.semantic_status == "supported"]
    if isinstance(context, ResearchContext):
        modes = MODE_RELATIONS[context.mode]
        rules = context.exclusions
    else:
        modes = set().union(*MODE_RELATIONS.values())
        rules = context.exclude

    def related(value):
        return matches_product(context, value)

    targets = {normalized(m) for m in context.target_markets}
    listings = [c for c in facts if c.predicate in ("lists_product", "offers_product", "manufactures")]
    matches = {c.claim_id: product_match(context, c.object) for c in listings}
    product = [c for c in listings if matches[c.claim_id].level == "series"]
    specs = {c.claim_id: matches[c.claim_id].specifications for c in product if matches[c.claim_id].specifications}
    detailed_listing = isinstance(context, ResearchContext) and any(
        len(specs.get(c.claim_id, [])) == len(context.product.specifications) >= 2
        and c.predicate in {"lists_product", "offers_product"}
        and not re.search(r"\b(?:reviews?|guides?|versus|vs|or|and|ou|et|oder|und|compatible with)\b|[,/;|]",
                          normalized(c.passage))
        for c in product)
    role = [c for c in facts if c.predicate in modes and (not c.product or related(c.product))
            and (c.predicate != "purchases_goods" or related(c.product or c.object))
            and (not c.market or not targets or normalized(c.market) in targets)]
    wanted = {normalized(t) for t in context.target_customer_types}
    identities = [c for c in facts if c.predicate == "operates_as" and normalized(c.object) in wanted]
    def implied_identity(claim: Claim) -> str | None:
        passage = normalized(claim.passage)
        if claim.predicate == "resells_brands":
            if re.match(r"(?:trade )?wholesaler of ", passage):
                return "wholesaler"
            if re.match(r"we distribute |distributeur ", passage):
                return "distributor"
        if passage.startswith("we import "):
            return "importer"
        if claim.predicate.startswith("commissions_") and "our own brand" in passage:
            return "brand"
        return None

    compatible = not wanted or bool(identities) or any(implied_identity(c) in wanted for c in role)
    hints = [c for c in facts if c.predicate in ("owns_brand", "recruits_dealers")]
    market = [c for c in facts if c.predicate == "ships_to" and normalized(c.object) in targets
              and (not c.product or related(c.product))]
    refused = [c for c in facts if c.predicate == "refuses_market" and c.reviewer and (not c.product or related(c.product))
               and normalized(c.object) in targets]
    exclusion = [c for c in facts if c.reviewer and c.exclusion_rule in rules and (not c.product or related(c.product))]
    media = [c for c in facts if c.predicate == "publishes_reviews" and
             (c.reviewer or re.fullmatch(r"we exclusively publish independent editorial reviews[.!]?", normalized(c.passage)))]
    negative = exclusion + media
    if targets and {normalized(c.object) for c in refused} == targets:
        negative += refused
    support = list(dict.fromkeys(c.claim_id for c in product + role + market + identities + hints))
    counter = list(dict.fromkeys(c.claim_id for c in negative + refused))
    gaps = [name for name, missing in (("product", not product), ("channel", not role),
                                       ("customer_identity", not compatible), ("market", targets and not market)) if missing]

    if ((exclusion and product and role) or {normalized(c.object) for c in market} & {normalized(c.object) for c in refused}
            or (media and role)):
        label, action, reason = "unsure", "review", "证据冲突，需复核主体及适用范围"
    elif negative:
        label, action = "excluded" if exclusion else "irrelevant", "screen_out"
        reason = "已核实的档案排除条件" if exclusion else "明确的非目标主体或服务范围"
    elif product and role and not compatible:
        label, action, reason = "unsure", "check_identity", "已有交易线索，目标客户身份待核实"
    elif product and role:
        # Market unknown may warrant one targeted check; it never establishes a current order.
        label, action, reason = "likely_customer", "check_market" if "market" in gaps else "research", "产品及合作方向值得调查"
    elif product and (market or hints):
        label, action, reason = "unsure", "check_channel", "有产品及经营线索，需定向核实交易方向"
    elif detailed_listing and not media:
        label, action, reason = "unsure", "check_channel", "同一产品条目列有目标规格，渠道身份与交易方向待核实"
    else:
        label, action, reason = "unsure", "hold", "现有证据不足，暂缓进一步调用"
    return Decision(label=label, next_action=action, support_ids=support, counter_ids=counter, gaps=gaps,
                    reason=reason, observed_specifications=specs, product_matches=matches)
