"""Page-level attribution cues. A search listing describes the publisher or a listed party."""
import re


DIRECTORY_TITLE = re.compile(
    r"\b(?:supplier directory|business directory|annuaire (?:des? |d['’])(?:entreprises|fournisseurs)|"
    r"members? directory|dealer locator|dealer directory|association members|mitgliederverzeichnis|händlersuche|händlerverzeichnis|autorisierte händler|"
    r"annuaire des adhérents|annuaire des revendeurs|firmenverzeichnis|lieferantenverzeichnis|herstellerverzeichnis)\b", re.I)
LOCATION_LISTING = re.compile(
    r"\b(?:hersteller aus|lieferant aus|supplier based in|fabricant situé à)\s+[^\n(•]{2,55}", re.I)
# Extract the names listed alongside distinct location entries without requiring a local corporate suffix.
LISTED_FIRM = re.compile(r"(?m)^[ \t]*[-•][ \t]*([^\W\d_][^\n•]{1,95})$")


def directory_listing(title, body):
    """Return source evidence and possible lookup seeds, never invented corporate domains."""
    marker = DIRECTORY_TITLE.search(title)
    locations = {m.group().strip().casefold() for m in LOCATION_LISTING.finditer(body)}
    names = list(dict.fromkeys(m[1].strip() for m in LISTED_FIRM.finditer(body)))
    if marker or (len(locations) >= 2 and len(names) >= 2):
        return {"marker": marker.group() if marker else "multiple_company_location_entries",
                "mentioned_companies": names}
    return None


# Use ownership language and a commercial inventory cue together within one product passage.
OWN_RANGE = re.compile(r"\b(?:notre boutique|notre (?:sélection|catalogue)|unsere(?:m|r)? (?:auswahl|sortiment)|"
                       r"our (?:store|catalogue|selection|assortment))\b", re.I)
STOCK_OR_BRANDS = re.compile(r"\b(?:en stock|de différentes marques|auf lager|in stock|from brands including)\b"
                            r"|\bvon [^.;!,\n]{2,40},\s*\w+", re.I)


def assortment_cue(text):
    owner = OWN_RANGE.search(text)
    return owner if owner and STOCK_OR_BRANDS.search(text) else None
