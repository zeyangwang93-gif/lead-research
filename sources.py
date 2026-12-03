"""Immutable source content, distinct from the query which retrieved it."""
import hashlib
import json
import re
from datetime import datetime, timezone
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, computed_field, field_validator


def digest(value) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class SearchHit(BaseModel):
    model_config = ConfigDict(frozen=True)
    url: str | None  # None for historical CSVs without an original result URL
    title: str
    snippet: str
    query: str | None = None
    target_market: str | None = None
    query_index: int | None = Field(default=None, ge=1)
    rank: int | None = Field(default=None, ge=1)
    observed_at: str | None = None

    @field_validator("url")
    @classmethod
    def valid_url(cls, value):
        if value is not None:
            p = urlsplit(value)
            if p.scheme not in ("https", "http") or not p.hostname or p.username is not None or "\\" in value:
                raise ValueError("搜索命中必须是 HTTP(S) 页面")
            _ = p.port  # validate port syntax/range
        return value


class SourceSnapshot(BaseModel):
    model_config = ConfigDict(frozen=True)
    candidate_id: str
    kind: Literal["search", "page"]
    original_url: str | None
    accessed_url: str | None = None
    observed_at: str | None
    title: str
    text: str

    @computed_field
    @property
    def content_hash(self) -> str:
        return digest([self.title, self.text])

    @computed_field
    @property
    def source_id(self) -> str:
        return digest([self.candidate_id, self.kind, self.original_url, self.accessed_url, self.content_hash])[:24]

    @classmethod
    def from_page(cls, candidate_id: str, requested_url: str | None, final_url: str, title: str, text: str):
        return cls(candidate_id=candidate_id, kind="page", original_url=requested_url, accessed_url=final_url,
                   observed_at=utc_now(), title=title, text=text)


class Fragment(BaseModel):
    fragment_id: str
    source_id: str
    field: Literal["title", "text"]
    start: int
    end: int
    text: str


def search_sources(row: dict) -> list[SourceSnapshot]:
    hits = row.get("search_hits") or [SearchHit(url=None, title=row["title"], snippet=row["snippet"])]
    unique = {}
    for hit in hits:
        source = SourceSnapshot(candidate_id=row["domain"], kind="search", original_url=hit.url,
                                observed_at=hit.observed_at, title=hit.title, text=hit.snippet)
        unique.setdefault(source.source_id, source)
    return list(unique.values())


def fragments(sources: list[SourceSnapshot], *, max_sources: int = 3, chars_per_field: int = 300) -> list[Fragment]:
    """Bound prompt cost without discarding other hits from storage. Offsets reference full snapshots."""
    result = []
    for source in sources[:max_sources]:
        for field in ("title", "text"):
            text = getattr(source, field)[:chars_per_field]
            for match in re.finditer(r"[^\n.!?。！？]+[.!?。！？]*", text):
                part = match.group().strip()
                if part:
                    start = match.start() + len(match.group()) - len(match.group().lstrip())
                    result.append(Fragment(fragment_id=f"{source.source_id}:{field}:{start}",
                                           source_id=source.source_id, field=field, start=start,
                                           end=start + len(part), text=part))
    return result


def search_passages(source):
    """Whole search-title / snippet passages. Preserve decimal numbers, qualification and source offsets."""
    source_id = source.source_id
    for field in ("title", "text"):
        text = getattr(source, field)
        for match in re.finditer(r"[^\n]+", text):
            line = match.group()
            start = 0
            # Keep decimal points and URL punctuation inside the passage.
            for boundary in re.finditer(r"(?<=[.!?。！？])\s+|\s*\[\.\.\.\]\s*|\s+[◆▪•+]\s+|\s+(?=#{2,}\s)|$", line):
                part = line[start:boundary.start()]
                value = part.strip()
                if value:
                    offset = match.start() + start + len(part) - len(part.lstrip())
                    yield Fragment(fragment_id=f"{source_id}:{field}:{offset}", source_id=source_id,
                                   field=field, start=offset, end=offset+len(value), text=value)
                start = boundary.end()
