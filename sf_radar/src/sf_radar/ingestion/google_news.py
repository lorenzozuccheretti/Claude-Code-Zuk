"""Google News RSS search.

Used for official pages that cannot be read directly: Salesforce Help (a
JavaScript app) and blogs that refuse automated clients. It returns headlines,
publisher and date only, so items from here carry no body text.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import feedparser

from sf_radar.http import HttpClient
from sf_radar.ingestion.base import ParseError, SourceAdapter, register, struct_to_dt
from sf_radar.models import FetchOutcome, RawItem
from sf_radar.textutil import strip_publisher_suffix

if TYPE_CHECKING:
    from sf_radar.storage.repository import SourceState

ENDPOINT = "https://news.google.com/rss/search"


def build_params(query: str, window_days: int) -> dict[str, str | int]:
    return {"q": f"{query} when:{window_days}d", "hl": "en-US", "gl": "US", "ceid": "US:en"}


def parse_google_news(source_id: str, payload: bytes, limit: int) -> list[RawItem]:
    feed = feedparser.parse(payload)
    if not feed.entries and (feed.bozo or not feed.get("version")):
        # An HTML page (login wall, WAF challenge) served with HTTP 200 must
        # count as a failure, not as an empty feed.
        reason = feed.get("bozo_exception") or "no RSS/Atom root element"
        raise ParseError(f"not a feed: {reason!r}"[:300])
    entries = sorted(
        feed.entries,
        key=lambda e: e.get("published_parsed") or (0,) * 9,
        reverse=True,
    )
    items: list[RawItem] = []
    for entry in entries[:limit]:
        publisher = (entry.get("source") or {}).get("title")
        title = strip_publisher_suffix(entry.get("title") or "", publisher)
        if not title or not entry.get("link"):
            continue
        items.append(
            RawItem(
                source_id=source_id,
                guid=entry.get("id") or entry.link,
                url=entry.link,  # Google redirect; opens the original page in a browser
                title=title,
                published_at=struct_to_dt(entry.get("published_parsed")),
                publisher=publisher,
            )
        )
    return items


@register
class GoogleNewsAdapter(SourceAdapter):
    kind = "google_news"

    def fetch(self, http: HttpClient, state: "SourceState | None" = None) -> FetchOutcome:
        assert self.source.query
        resp = http.get(ENDPOINT, params=build_params(self.source.query, self.defaults.google_news_window_days))
        return FetchOutcome(
            items=parse_google_news(self.source.id, resp.content, self.defaults.max_items_per_source)
        )
