"""Optional single-page handoff. Callers supply retrieved content and proposals; this module performs no I/O."""
from urllib.parse import urlsplit

from pydantic import BaseModel

from market_rules import legal_terms
from facts import Claim, verify_claims
from policy import Context, Decision, decide
from sources import SearchHit, SourceSnapshot, fragments


class PageRequest(BaseModel):
    candidate_id: str
    gap: str
    url: str


_PAGE_HINTS = {
    "check_market": ("shipping", "delivery", "livraison", "versand", "service-area"),
    "check_channel": ("brands", "wholesale", "trade", "marques", "sourcing", "manufacturing-partners"),
    "check_identity": ("about", "legal", "company"),
}


def plan_page(domain: str, decision: Decision, hits: list[SearchHit], *, page_budget: int = 0,
              already_attempted: bool = False) -> PageRequest | None:
    """One known, relevant first-party URL at most. No generic homepage crawl or retry cascade."""
    hints = _PAGE_HINTS.get(decision.next_action)
    if not hints or page_budget < 1 or already_attempted:
        return None
    for hit in hits:
        if hit.url:
            p = urlsplit(hit.url)
            local = legal_terms([hit.target_market] if hit.target_market else [domain.rsplit(".", 1)[-1]]) if decision.next_action == "check_identity" else ()
            if p.hostname.lower().removeprefix("www.") == domain and any(h in p.path.casefold() for h in (*hints, *local)):
                return PageRequest(candidate_id=domain, gap=decision.next_action, url=hit.url)
    return None


def incorporate_page(context: Context, domain: str, prior: list[Claim], page: SourceSnapshot, proposals: list):
    """Reusable for one targeted page or each deep page. Retain prior reviews, including revocations."""
    if page.kind != "page" or page.candidate_id != domain or any(c.candidate_id != domain for c in prior):
        raise ValueError("页面和事实必须属于同一候选")
    spans = fragments([page], chars_per_field=3000)
    new, rejected = verify_claims(domain, [page], spans, proposals)
    facts = {c.claim_id: c for c in prior}
    added = [c for c in new if c.claim_id not in facts]
    facts.update((c.claim_id, c) for c in added)
    combined = list(facts.values())
    return combined, decide(context, domain, combined), rejected
