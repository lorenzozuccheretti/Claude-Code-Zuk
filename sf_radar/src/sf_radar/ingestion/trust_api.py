"""Salesforce Trust status API: security/service advisories and the release calendar."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

from sf_radar.http import HttpClient
from sf_radar.ingestion.base import ParseError, SourceAdapter, parse_iso, register
from sf_radar.models import FetchOutcome, RawItem, ReleaseWindow
from sf_radar.textutil import html_to_text

if TYPE_CHECKING:
    from sf_radar.storage.repository import SourceState

MESSAGE_URL = "https://status.salesforce.com/generalmessages/{id}"
_RELEASE = re.compile(r"(Spring|Summer|Winter)\s+'(\d{2})")
_PAGE_SIZE = 1000
_MAX_PAGES = 10


def _load_list(payload: bytes) -> list[dict[str, Any]]:
    try:
        data = json.loads(payload)
    except ValueError as exc:
        raise ParseError(f"invalid JSON: {exc}") from exc
    if not isinstance(data, list):
        raise ParseError(f"expected a JSON list, got {type(data).__name__}")
    return data


def parse_messages(source_id: str, payload: bytes, limit: int) -> list[RawItem]:
    items: list[RawItem] = []
    for msg in _load_list(payload):
        if not msg.get("isVisible", True) or not msg.get("subject"):
            continue
        updates = [u.get("message", "") for u in msg.get("InformationalMessageUpdates") or []]
        body = "\n\n".join(filter(None, [msg.get("body"), *updates]))
        status = msg.get("status") or "n/a"
        text = f"Status: {status}\n" + (html_to_text(body) or "")
        items.append(
            RawItem(
                source_id=source_id,
                guid=str(msg["id"]),
                url=MESSAGE_URL.format(id=msg["id"]),
                title=msg["subject"].strip(),
                published_at=parse_iso(msg.get("startDate") or msg.get("createdAt")),
                publisher="Salesforce Trust",
                summary=text[:500],
                content=text,
            )
        )
    items.sort(key=lambda i: i.published_at or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    return items[:limit]


def release_key(name: str) -> tuple[str, str] | None:
    """"Health Cloud - Spring '27 - Major Release" -> ("Spring '27", "Health Cloud")."""
    match = _RELEASE.search(name)
    if not match:
        return None
    release = f"{match.group(1)} '{match.group(2)}"
    scope = name[: match.start()].strip(" -") or "Core"
    return release, scope


def aggregate_releases(records: list[dict[str, Any]], now: datetime) -> list[ReleaseWindow]:
    """One window per (release, scope): first instance start, last instance end."""
    windows: dict[tuple[str, str], dict[str, Any]] = defaultdict(
        lambda: {"start": None, "end": None, "instances": set()}
    )
    horizon = now - timedelta(days=30)
    for rec in records:
        if rec.get("type") != "release" or rec.get("releaseType") != "Major":
            continue
        key = release_key(rec.get("name") or "")
        start, end = parse_iso(rec.get("plannedStartTime")), parse_iso(rec.get("plannedEndTime"))
        if not key or not start or not end or end < horizon:
            continue
        w = windows[key]
        w["start"] = min(filter(None, [w["start"], start]))
        w["end"] = max(filter(None, [w["end"], end]))
        w["instances"].update(rec.get("instanceKeys") or [str(rec.get("id"))])
    return sorted(
        (
            ReleaseWindow(
                release_name=rel, scope=scope, first_start=w["start"], last_end=w["end"], instances=len(w["instances"])
            )
            for (rel, scope), w in windows.items()
        ),
        key=lambda r: (r.first_start, r.scope),
    )


@register
class TrustMessagesAdapter(SourceAdapter):
    kind = "trust_messages"

    def fetch(self, http: HttpClient, state: "SourceState | None" = None) -> FetchOutcome:
        assert self.source.url
        resp = http.get(self.source.url)
        return FetchOutcome(items=parse_messages(self.source.id, resp.content, self.defaults.max_items_per_source))


@register
class TrustReleasesAdapter(SourceAdapter):
    kind = "trust_releases"

    def fetch(self, http: HttpClient, state: "SourceState | None" = None) -> FetchOutcome:
        assert self.source.url
        records: list[dict[str, Any]] = []
        for page in range(_MAX_PAGES):
            resp = http.get(self.source.url, params={"limit": _PAGE_SIZE, "offset": page * _PAGE_SIZE})
            batch = _load_list(resp.content)
            records.extend(batch)
            if len(batch) < _PAGE_SIZE:
                break
        return FetchOutcome(releases=aggregate_releases(records, datetime.now(timezone.utc)))
