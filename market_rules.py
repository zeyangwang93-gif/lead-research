"""Market names, search vocabulary and operator identity rules used by discovery."""
import json
from pathlib import Path

RESOURCES = Path(__file__).resolve().parent / "resources"
CONFIG = json.loads((RESOURCES / "search_markets.json").read_text("utf8"))
MARKETS = CONFIG["markets"]
LANGUAGES = CONFIG["languages"]
ROLES = CONFIG["roles"]
MARKET_IDS = {
    alias.casefold(): code
    for code, market in MARKETS.items()
    for alias in (code, market["label"], market["name"], *market["aliases"])
}


def market_ids(names):
    if isinstance(names, str):
        names = [names]
    return list(dict.fromkeys(MARKET_IDS[name.strip().casefold()] for name in names
                              if name.strip().casefold() in MARKET_IDS))


def market_language(name):
    code = MARKET_IDS.get(name.strip().casefold())
    return MARKETS[code]["language"] if code else None


def role_terms(names, requested):
    terms = set(requested)
    for code in market_ids(names):
        language = LANGUAGES[MARKETS[code]["language"]]
        for role in requested:
            terms.update(language.get("role_aliases", {}).get(role, []))
            if role in language["roles"]:
                terms.add(language["roles"][role])
    return sorted(terms, key=lambda term: (-len(term), term))


def legal_terms(names):
    return tuple(dict.fromkeys(term for code in market_ids(names)
                               for term in MARKETS[code]["legal_pages"]))
