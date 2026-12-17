"""Generic RSS / Atom adapter (Newsroom, Salesforce Blog, Salesforce Ben, ...)."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import feedparser

from sf_radar.http import HttpClient
from sf_radar.ingestion.base import ParseError, SourceAdapter, register, struct_to_dt
from sf_radar.models import FetchOutcome, RawItem
from sf_radar.textutil import html_to_text

if TYPE_CHECKING:
    from sf_radar.storage.repository import SourceState

log = logging.getLogger(__name__)


def parse_feed(source_id: str, payload: bytes, limit: int) -> list[RawItem]:
    feed = feedparser.parse(payload)
    if not feed.entries and (feed.bozo or not feed.get("version")):
        # An HTML page (login wall, WAF challenge) served with HTTP 200 must
        # count as a failure, not as an empty feed.
        reason = feed.get("bozo_exception") or "no RSS/Atom root element"
        raise ParseError(f"not a feed: {reason!r}"[:300])
    items: list[RawItem] = []
    for entry in feed.entries[:limit]:
        link = entry.get("link")
        title = (entry.get("title") or "").strip()
        if not link or not title:
            continue
        content = None
        if entry.get("content"):
            content = html_to_text(entry.content[0].get("value"))
        summary = html_to_text(entry.get("summary"), max_chars=2_000)
        items.append(
            RawItem(
                source_id=source_id,
                guid=entry.get("id") or link,
                url=link,
                title=html_to_text(title, max_chars=500) or title,
                published_at=struct_to_dt(entry.get("published_parsed") or entry.get("updated_parsed")),
                publisher=feed.feed.get("title"),
                summary=summary,
                content=content or summary,
            )
        )
    return items


@register
class RssAdapter(SourceAdapter):
    kind = "rss"

    def fetch(self, http: HttpClient, state: "SourceState | None" = None) -> FetchOutcome:
        assert self.source.url
        resp = http.get(
            self.source.url,
            etag=state.etag if state else None,
            last_modified=state.last_modified if state else None,
        )
        if resp.not_modified:
            return FetchOutcome(not_modified=True, etag=resp.etag, last_modified=resp.last_modified)
        items = parse_feed(self.source.id, resp.content, self.defaults.max_items_per_source)
        return FetchOutcome(items=items, etag=resp.etag, last_modified=resp.last_modified)
