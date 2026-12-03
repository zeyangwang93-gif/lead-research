"""Match maintained catalogue terms inside a single phrase; retain exact evidence separately."""
import re
from functools import lru_cache
from typing import Literal

from pydantic import BaseModel

from facts import normalized
from schemas import ResearchContext


@lru_cache(maxsize=512)
def _terms(names):
    patterns = []
    modifiers = set()
    for name in names:
        tokens = re.findall(r"[^\W_]+", name)
        modifiers.update(normalized(t) for t in tokens if t.isascii() and t.isupper() and len(t) > 1)
        term = tuple(_form(t) for t in tokens)
        if term:
            patterns.append((name, term))
    return patterns, modifiers


def _form(word):
    word = normalized(word)
    if len(word) > 3 and word.endswith("s") and not word.endswith(("ss", "us", "is")):
        return word[:-1]
    return word


def _matching_term(names, value):
    patterns, modifiers = _terms(tuple(names))
    for part in re.findall(r"[^\W_]+(?:[ \t-]+[^\W_]+)*", value):
        tokens = [_form(t) for t in re.findall(r"[^\W_]+", part)]
        for name, term in patterns:
            for i in range(len(tokens)):
                # Accept a contiguous alias, moving or inserting one known catalogue modifier.
                for size in (len(term), len(term) + 1):
                    window = tokens[i:i + size]
                    if len(window) != size:
                        continue
                    if tuple(window) == term:
                        return name
                    for j, token in enumerate(window):
                        if token in modifiers:
                            rest = tuple(window[:j] + window[j+1:])
                            if rest == term or (token in term and rest == tuple(t for t in term if t != token)):
                                return name
    return None


class ProductMatch(BaseModel):
    level: Literal["series", "category_only", "no_catalogue_term"]
    term: str | None
    specifications: list[str]


@lru_cache(maxsize=256)
def _spec_pattern(value):
    tokens = re.findall(r"\d+(?:[.,]\d+)?|[^\W\d_]+|[^\w\s]", normalized(value))
    parts = [re.sub(r"[.,]", "[.,]", t) if re.fullmatch(r"\d+(?:[.,]\d+)?", t) else re.escape(t) for t in tokens]
    return re.compile(r"(?<![\w.,])" + r"\s*".join(parts) + r"(?!\w|[.,]\d)")


def product_match(context, text):
    """Lexical evidence only. Keep the best single product phrase; never pool specs across items."""
    if isinstance(context, ResearchContext):
        p = context.product
        series = [p.name, *p.keywords, *p.aliases]
        category = ([p.category] if p.category else []) + p.category_aliases
        exclusions, specs = p.series_exclusions, p.specifications
    else:
        series, category = context.product_keywords or [context.our_products], []
        exclusions, specs = [], {}
    best = ProductMatch(level="no_catalogue_term", term=None, specifications=[])
    for phrase in re.split(r"[|;/!?\n]|(?<!\d)[.,]|[.,](?!\d)|\b(?:or|and|oder|und|ou|et)\b", text, flags=re.I):
        series_term = _matching_term(series, phrase)
        if series_term and not _matching_term(exclusions, phrase):
            level, term = "series", series_term
        else:
            term = _matching_term(category, phrase)
            if not term or best.level == "series":
                continue
            level = "category_only"
        mentioned = [k for k, v in specs.items() if _spec_pattern(v).search(normalized(phrase))]
        if best.level != level or len(mentioned) > len(best.specifications):
            best = ProductMatch(level=level, term=term, specifications=mentioned)
    return best


def matches_product(context, value):
    return product_match(context, value).level == "series"
