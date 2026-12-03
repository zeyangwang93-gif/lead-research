"""Offline Public Suffix List lookup, including wildcard, exception and private rules."""
from functools import lru_cache
from ipaddress import ip_address
from pathlib import Path
import re


@lru_cache(maxsize=1)
def suffix_rules():
    path = Path(__file__).with_name("resources") / "public_suffix_list.dat"
    return {line.encode("idna").decode("ascii").lower() for line in path.read_text("utf8").splitlines()
            if line and not line.startswith("//")}


@lru_cache(maxsize=8192)
def registrable_domain(host):
    try:
        labels = host.rstrip(".").encode("idna").decode("ascii").lower().split(".")
        ip_address(".".join(labels))
        return None
    except UnicodeError:
        return None
    except ValueError:
        pass
    if not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", label) for label in labels):
        return None
    rules = suffix_rules()
    for index in range(len(labels)):
        suffix = ".".join(labels[index:])
        if "!" + suffix in rules:
            return suffix
        wildcard = "*." + ".".join(labels[index+1:])
        if suffix in rules or wildcard in rules:
            return ".".join(labels[index-1:]) if index else None
    return None  # Unlisted suffixes supply no evidence for a cross-host association.


def parent_mail_host(page_host, email_host):
    registered = registrable_domain(page_host)
    return bool(registered and page_host != email_host and email_host == registered
                and registrable_domain(email_host) == registered)
