"""Bounded first-party crawl. Every redirect and robots request consumes one web request."""
import time
import re
from collections import deque
from urllib.parse import urldefrag, urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import httpx
from bs4 import BeautifulSoup

from outreach_store import BudgetStop
from domain_identity import registrable_domain
import config
from fetcher import _pick_links, _to_page, SKIP_EXT
from sources import SourceSnapshot


def same_site(url, domain):
    parsed = urlsplit(url)
    return (parsed.scheme in {"http", "https"} and parsed.hostname and not parsed.username
            and parsed.hostname.lower().removeprefix("www.") == domain
            and parsed.port in (None, 80, 443))


def page_key(url):
    return str(httpx.URL(urldefrag(url)[0]))


def collect(url, domain, sources, budget, terms, ledger, errors, *, on_page=None, targeted_only=False, request_meter=None, legal_terms=()):
    pages = {}
    aliases = {}
    seeds = []
    for s in sources:
        if s.kind == "page":
            key = page_key(s.accessed_url)
            pages.setdefault(key, s)
            aliases[page_key(s.original_url or s.accessed_url)] = key
        elif s.original_url:
            seeds.append(s.original_url)
    queue = deque(dict.fromkeys(([url]+seeds) if targeted_only else (seeds+[url])))
    priorities = {}
    satisfied = False
    visited = set()
    robots = {}

    def fetch_once(client, target,stage,attempt):
        if len(ledger) >= budget.web_requests:
            raise ValueError("web_request_budget")
        event = {"url":target,"stage":stage,"attempt":attempt,"final_url":None}
        if request_meter:
            cached=request_meter.replay(target)
            if cached:
                ledger.append(dict(cached["event"],replayed=True))
                if cached.get("error"):
                    if cached.get("event",{}).get("attempt")==1:
                        kind=cached["error"]
                        message=cached["event"].get("reason","")
                        if kind in ("ReadTimeout","ConnectTimeout","PoolTimeout"):
                            raise httpx.TimeoutException(message)
                        if kind=="ReadError" or kind=="ConnectError" and "EOF" in message.upper():
                            raise httpx.ReadError(message)
                    raise ValueError(cached["error"])
                return cached["status"],cached["headers"],cached["body"]
        receipt = request_meter.start(target) if request_meter else None
        saved={}
        ledger.append(event)
        start = time.monotonic()
        try:
            with client.stream("GET", target) as response:
                event["status"] = response.status_code
                event["final_url"]=str(response.url)
                if response.is_redirect:
                    event["location"] = response.headers.get("location")
                    saved.update(status=response.status_code,headers={"location":event["location"]},body="")
                    return response.status_code, response.headers, ""
                chunks = bytearray()
                for chunk in response.iter_bytes():
                    chunks.extend(chunk)
                    if len(chunks) > 5_000_000:
                        raise ValueError("page_size_limit")
                decoded = httpx.Response(status_code=response.status_code, headers={
                    "content-type": response.headers.get("content-type", "")}, content=bytes(chunks))
                saved.update(status=response.status_code,headers={"content-type":response.headers.get("content-type","")},body=decoded.text)
                return response.status_code, response.headers, decoded.text
        except (ValueError, httpx.HTTPError) as exc:
            event["error"] = type(exc).__name__
            saved["error"]=event["error"]
            event["reason"]=str(exc)[:300]
            raise
        finally:
            event["seconds"] = round(time.monotonic() - start, 3)
            if request_meter:
                request_meter.finish(receipt,dict(event=event,**saved))

    def get(client,target,stage="page"):
        try:
            result=fetch_once(client,target,stage,1)
        except (httpx.TimeoutException,httpx.ConnectError,httpx.ReadError) as exc:
            recoverable=isinstance(exc,(httpx.TimeoutException,httpx.ReadError)) or "EOF" in str(exc).upper()
            if not targeted_only or not recoverable or len(ledger)>=budget.web_requests:
                raise
            return fetch_once(client,target,stage,2)
        if targeted_only and result[0] in (500,502,503,504) and len(ledger)<budget.web_requests:
            result=fetch_once(client,target,stage,2)
        return result

    def permitted(client, target):
        p = urlsplit(target)
        origin = f"{p.scheme}://{p.netloc}"
        if origin not in robots:
            robots[origin] = None
            rp = RobotFileParser()
            robots_url = origin + "/robots.txt"
            seen = set()
            while robots_url not in seen and same_site(robots_url, domain):
                seen.add(robots_url)
                status, headers, body = get(client, robots_url,"robots")
                if status not in (301, 302, 303, 307, 308) or not headers.get("location"):
                    break
                robots_url = page_key(urljoin(robots_url, headers["location"]))
            else:
                raise ValueError("robots_redirect_outside_scope_or_loop")
            if status == 200:
                rp.parse(body.splitlines())
            elif status in (404, 410):
                rp.parse([])
            else:
                raise ValueError(f"robots HTTP {status}")
            robots[origin] = rp
        return robots[origin] and robots[origin].can_fetch(config.ROBOTS_AGENT, target)

    with httpx.Client(timeout=config.REQUEST_TIMEOUT, follow_redirects=False,
                      headers={"User-Agent": config.USER_AGENT}) as client:
        while queue and len(pages) < budget.pages and len(ledger) < budget.web_requests:
            original = queue.popleft()
            target = page_key(original)
            chain = []
            try:
                while target not in visited and target not in pages and target not in aliases:
                    if not same_site(target, domain):
                        raise ValueError("off_site_redirect")
                    visited.add(target)
                    chain.append(target)
                    if not permitted(client, target):
                        raise ValueError("robots_denied")
                    status, headers, body = get(client, target)
                    if status in (301, 302, 303, 307, 308) and headers.get("location"):
                        target = page_key(urljoin(target, headers["location"]))
                        continue
                    if targeted_only and original==url and status in (404,410) and registrable_domain(domain)==domain:
                        alternate=domain if urlsplit(url).hostname.startswith("www.") else "www."+domain
                        queue.appendleft("https://"+alternate+"/")
                    if status != 200 or "text/html" not in headers.get("content-type", "").lower():
                        raise ValueError(f"unusable page HTTP {status}")
                    page = _to_page(target, body, original)
                    pages[target] = SourceSnapshot.from_page(domain, original, target, page.title, page.text)
                    soup = BeautifulSoup(body, "lxml")
                    if on_page is not None:
                        satisfied = bool(on_page(pages[target], soup))
                        if satisfied:
                            queue.clear()
                            break
                    scored = {}
                    for link in soup.find_all("a", href=True):
                        href = urldefrag(urljoin(target, link["href"]))[0]
                        if not same_site(href, domain) or urlsplit(href).path.lower().endswith(SKIP_EXT):
                            continue
                        label = (urlsplit(href).path + " " + link.get_text(" ", strip=True)).casefold()
                        score = sum(term in label for term in terms)
                        if targeted_only:
                            if any(term in label for term in legal_terms):
                                score = 101
                            for priority,pattern in enumerate((r"kontakt|contact",r"about|company|über uns|ueber uns")):
                                if re.search(pattern,label):
                                    score=max(score,100-priority)
                                    break
                        if score:
                            scored[href] = max(scored.get(href, 0), score)
                    if targeted_only:
                        priorities.update(scored)
                        queue=deque(sorted((k for k in dict.fromkeys([*queue,*scored]) if page_key(k) not in visited),
                                           key=lambda k:-priorities.get(k,0)))
                    else:
                        queue.extend(sorted(scored, key=lambda k: -scored[k]))
                    if not targeted_only:
                        queue.extend(_pick_links(body, target, budget.pages))
                    break
                final = aliases.get(target, target)
                if final in pages:
                    aliases.update(dict.fromkeys(chain, final))
                elif chain:
                    raise ValueError("redirect_loop_or_failed_target")
            except BudgetStop as exc:
                errors.append({"url":original,"reason":str(exc),"stop_reason":str(exc)})
                break
            except (ValueError, httpx.HTTPError) as exc:
                event=ledger[-1] if ledger else {}
                stage="robots" if event.get("stage")=="robots" or str(exc).startswith("robots") else "page"
                errors.append({"url":event.get("url",original) if stage=="robots" else original,
                               "requested_page":original,"stage":stage,"reason":str(exc) or type(exc).__name__})
    pending=[k for k in queue if page_key(k) not in visited and (k in priorities or k==url)]
    if targeted_only and not satisfied and pending:
        errors.append({"url": pending[0], "reason": "page_limit" if len(pages)>=budget.pages else "web_request_budget"})
    return list(pages.values()), aliases
