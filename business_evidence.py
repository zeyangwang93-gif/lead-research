"""Conservative recognition of operator statements. No buyer inference from selling or operating."""
import re
import unicodedata
from dataclasses import dataclass


def clean(text):
    return " ".join(unicodedata.normalize("NFKC", text).casefold().replace("’", "'").split())


_UNCERTAIN = re.compile(
    r"\b(?:not|never|no longer|formerly|if|unless|except|might|may|kein\w*|nicht|nie|nur wenn|"
    r"ehemalig\w*|früher|außer|ausser|ohne|könnt\w*|möcht\w*|wollen|wollten|wenn|würde\w*|"
    r"pas|jamais|aucun\w*|sans|sauf|hors|autrefois|ancien\w*|si|pourrait|souhait\w*|"
    r"ne|désormais plus|voudrions|gegebenenfalls|kann|können|planen|möchten)\b|\bn['’]|\?|n['’]t\b"
)
_ROLE_HEAD = re.compile(r"(?:votre |ihr |der )?(?:grossiste|distributeur|fabricant|revendeur|marque|"
                        r"hersteller|gro(?:ß|ss)händler|vertriebshändler|marke|[a-zäöü]+spezialist|"
                        r"wholesaler|manufacturer|distributor|brand)\b")

_ROLE_NAMES = {
    "grossiste": "wholesaler", "grosshändler": "wholesaler", "wholesaler": "wholesaler",
    "fabricant": "manufacturer", "hersteller": "manufacturer", "manufacturer": "manufacturer",
    "distributeur": "distributor", "vertriebshändler": "distributor", "distributor": "distributor",
    "vendeur": "seller", "revendeur": "reseller", "marque": "brand", "marke": "brand", "brand": "brand",
}


def stated_roles(argument):
    """Read only coordinated role heads, never roles of the firm's customers or suppliers."""
    words = re.sub(r"^(?:votre|ihr|der)\s+", "", clean(argument))
    roles = []
    for part in re.split(r"\s+(?:et|und|and)\s+", words):
        match = re.match(r"(\w+)\b(.*)$", part)
        if not match:
            break
        role = _ROLE_NAMES.get(match[1])
        if not role and match[1].endswith("spezialist"):
            role = "specialist"
        if not role:
            break
        if role not in roles:
            roles.append(role)
        if match[2]:
            break
    return roles


@dataclass(frozen=True)
class Statement:
    predicate: str
    market_bound: bool = False
    brand_bound: bool = False
    identity_fragment_id: str | None = None


def uncertain(passage):
    return bool(_UNCERTAIN.search(clean(passage)))


def operator_statement(fact, passage, domain, source, visible):
    """Bind the predicate argument to an explicit construction on the candidate's own source."""
    if fact.subject.kind != "site_operator" or fact.subject.name or uncertain(passage):
        return None
    text = clean(passage).strip(" #▪•◆.!–")
    obj = clean(fact.object).strip(".")
    literal = re.escape(obj)
    # Only match an explicit site name in grammatical subject position. No guessed group aliases.
    site = re.escape(clean(domain.removeprefix("www.").split(".")[0]))
    pred = fact.predicate

    if pred == "operates_as" and _ROLE_HEAD.match(obj):
        subject = rf"(?:(?:{site} est|nous sommes) (?:un[e]? |des )?|wir sind (?:ein[e]? )?|{site} ist (?:ein[e]? )?|{site} *, *)"
        if re.fullmatch(subject + literal + r"(?: tout le catalogue)?", text):
            return Statement(pred)
        if text == obj and re.fullmatch(r"der \w+spezialist seit \d{4}", obj):
            # A bare slogan may refer to a featured brand. Require a visible signed
            # version on the same snapshot, also consistent with its site title.
            site_name = domain.removeprefix("www.").split(".")[0].split("-")[0]
            if re.match(re.escape(site_name) + r"\b", clean(source.title)):
                for f in visible:
                    if (f.source_id == source.source_id and f.start >= 0
                            and f.fragment_id == f"{source.source_id}:{f.field}:{f.start}"
                            and getattr(source, f.field)[f.start:f.end] == f.text
                            and re.fullmatch(re.escape(site_name) + r"\s*[-–—:]\s*" + literal + r"\.?", clean(f.text))):
                        return Statement(pred, identity_fragment_id=f.fragment_id)
    if pred == "offers_product":
        if re.fullmatch(r"(?:nous (?:fournissons|vendons|proposons) (?:des |les |de la )?|wir (?:verkaufen|liefern) )" + literal, text):
            return Statement(pred)
    if pred == "manufactures":
        match = re.fullmatch(r"(?:seit (?:über )?\d+ jahren sind wir stolz darauf, |wir sind stolz darauf, )"
                             r"(?P<goods>[\w -]+) (?:herzustellen|zu fertigen)(?:, die [\w ,'-]+)?", text)
        if match and not re.search(r"\b(?:helfen|lassen|partner\w*|kunden|zu|durch)\b", match["goods"]) and (
                      obj == text.split(", die ")[0] or obj == match["goods"]
                      or obj == clean(fact.product) and re.search(r"\b" + literal + r"\b", match["goods"])):
            return Statement(pred)
        if re.fullmatch(r"wir stellen " + literal + " her", text) or re.fullmatch(
                r"(?:wir (?:produzieren|fertigen)|nous (?:fabriquons|produisons)(?: des| les)?) " + literal, text):
            return Statement(pred)
    if pred == "purchases_goods" and re.fullmatch(
            r"(?:nous (?:achetons|importons) (?:des |les )?|wir (?:kaufen|importieren) )" + literal, text):
        return Statement(pred)
    if pred == "commissions_manufacture" and re.fullmatch(
            r"(?:wir lassen " + literal + r" (?:extern|von externen herstellern) (?:fertigen|produzieren)|"
            r"nous confions la fabrication (?:de |des |d')" + literal + r" à (?:une usine externe|un fabricant externe))", text):
        return Statement(pred)
    if pred in ("carries_brands", "resells_brands"):
        if re.fullmatch(r"(?:nous proposons les marques |wir führen die marken |we carry the brands |"
                        r"les marques(?: d'[\w -]+)? que vous retrouverez(?: principalement)? sur "
                        + site + " sont )" + literal, text):
            return Statement("carries_brands")
    if pred in ("operates_in", "ships_to"):
        market = re.fullmatch(rf"(?:(?:en [\w -]+, )?{site} est (?:devenu )?(?:en quelques années )?"
                              rf"un acteur (?:majeur )?de la distribution (?:d'|de |des )[\w-]+ en |"
                              rf"nous (?:opérons|distribuons nos produits) en |wir vertreiben unsere produkte in |"
                              rf"we (?:operate in|supply dealers throughout) )"
                              + literal, text)
        raw_regions = re.split(r"\s+(?:et en|und in)\s+", fact.object.rstrip("."), flags=re.I)
        regions = [clean(region) for region in raw_regions]
        # Preserve proper place names and avoid interpreting "en ligne"/"en gros" or a year as a market.
        if market and all(re.fullmatch(r"[^\W\d_]+(?:[ -][^\W\d_]+){0,3}", region) and
                          region[0].isupper() for region in raw_regions):
            return Statement("operates_in", market_bound=clean(fact.market) in regions)
    if pred == "owns_brand" and fact.brand:
        brand = clean(fact.brand)
        phrase = f"unserer {brand} eigenmarke"
        if brand == clean(domain.removeprefix("www.").split(".")[0]) and obj == phrase and re.fullmatch(
            rf"bei {site} finden sie (?:ein|unser) [\w ,äöü-]+ und (?:natürlich )?{re.escape(phrase)}", text
        ):
            return Statement(pred, brand_bound=True)
    if pred == "recruits_dealers" and obj == text and re.fullmatch(
        r"(?:jetzt |bei uns )?händler werden|devenez (?:notre )?(?:revendeur|distributeur)", text
    ):
        return Statement(pred)
    if pred == "lists_product":
        entries, sep, rest = text.partition(" : ")
        if sep and rest.startswith("vous trouvez chez nous ") and obj in [t.strip() for t in entries.split(",")]:
            return Statement(pred)
    return None
