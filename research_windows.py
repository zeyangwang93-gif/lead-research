"""Select exact slices of source text independently for each investigation question."""
import re

from pydantic import BaseModel, ConfigDict, Field
from typing import Literal

from sources import Fragment, SourceSnapshot

TOPICS = {
    "operator": ("operator", "registered", "company"),
    "channel": ("authorized", "marques", "revendeur", "professionnel", "wholesale", "distributeur", "fachhandel", "brands"),
    "product": ("catalogue", "sortiment", "assortiment", "product", "produit"),
    "outsourcing": ("sourcing", "manufacturing partners", "manufactured for us", "outsource", "oem", "supply chain", "fertigung", "sous-trait"),
    "market": ("shipping", "delivery", "livraison", "versand", "lieferung"),
    "general": (),
}


class ResearchQuestion(BaseModel):
    text: str = Field(min_length=1, max_length=600, pattern=r"\S")
    topic: Literal["operator", "channel", "product", "outsourcing", "market", "general"] = "general"
    terms: list[str] = Field(default_factory=list, max_length=12)


class ResearchBudget(BaseModel):
    model_config = ConfigDict(extra="forbid")
    pages: int = Field(3, ge=0, le=10)
    web_requests: int = Field(10, ge=0, le=40)
    model_requests: int = Field(1, ge=0, le=1)
    window_chars: int = Field(7200, ge=1200, le=24000)
    output_tokens: int = Field(1400, ge=200, le=4000)


from market_rules import legal_terms


def terms_for(question, markets=()):
    words = re.findall(r"[\w-]{4,}", question.text.casefold())
    common = {"what", "which", "does", "this", "that", "with", "from", "their", "company", "please", "site"}
    return list(dict.fromkeys([t.casefold() for t in question.terms if t.strip()] +
                               list(TOPICS[question.topic]) + (list(legal_terms(markets)) if question.topic == "operator" else []) + [w for w in words if w not in common]))


def select_windows(sources: list[SourceSnapshot], questions: list[ResearchQuestion], limit: int, markets=()):
    """Round-robin questions. Score distinct cues in overlapping blocks; keep original offsets."""
    size = min(1000, limit // len(questions))
    blocks = []
    for source in sources:
        source_id = source.source_id
        for field in ("title", "text"):
            content = getattr(source, field)
            for start in range(0, len(content), max(1, size * 3 // 4)):
                value = content[start:start + size]
                blocks.append(Fragment(fragment_id=f"{source_id}:{field}:{start}",
                                       source_id=source_id, field=field, start=start,
                                       end=start + len(value), text=value))
                if start + size >= len(content):
                    break
    ranked = []
    for question in questions:
        cues = terms_for(question, markets)
        ranked.append(iter(sorted(blocks, key=lambda b: (
            -sum(term in b.text.casefold() for term in cues), b.field != "text", b.start))))
    selected = []
    remaining = limit
    while remaining and ranked:
        exhausted = []
        for ranking in ranked:
            for block in ranking:
                if len(block.text) > remaining or any(
                    b.source_id == block.source_id and b.field == block.field and
                    b.start < block.end and block.start < b.end for b in selected
                ):
                    continue
                selected.append(block)
                remaining -= len(block.text)
                break
            else:
                exhausted.append(ranking)
        ranked = [r for r in ranked if r not in exhausted]
    return selected
