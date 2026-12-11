"""What goes into one digest: new items, plus the weekly sections on Mondays."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Literal

from sf_radar.analysis import extractive
from sf_radar.analysis.schemas import CATEGORY_LABEL
from sf_radar.pipeline import DEGRADED_AFTER
from sf_radar.storage.repository import Repository

Mode = Literal["daily", "weekly"]
URGENCY_ORDER = {"ALTO": 0, "MEDIO": 1, "BASSO": 2}
CATEGORY_ORDER = ["DISMISSIONE_EOL", "LICENSING_AI", "NOVITA"]


@dataclass(frozen=True)
class DigestItem:
    item_id: int
    category: str
    urgency: str
    relevance: int
    title: str
    original_title: str
    summary: str
    action: str
    products: list[str]
    url: str
    source: str
    published: str | None
    needs_verification: bool
    ai_summary: bool

    @property
    def category_label(self) -> str:
        return CATEGORY_LABEL[self.category]


@dataclass(frozen=True)
class Deadline:
    feature: str
    product_area: str | None
    date: str | None
    confidence: str
    status: str
    migration_path: str | None
    url: str | None
    days_left: int | None


@dataclass
class Digest:
    day: date
    mode: Mode
    items: list[DigestItem]
    deadlines: list[Deadline] = field(default_factory=list)
    postponements: list[str] = field(default_factory=list)
    releases: list[sqlite3.Row] = field(default_factory=list)
    week_highlights: list[DigestItem] = field(default_factory=list)
    degraded_sources: list[str] = field(default_factory=list)

    @property
    def is_empty(self) -> bool:
        return not self.items and not self.postponements

    def by_category(self) -> list[tuple[str, list[DigestItem]]]:
        return [(c, [i for i in self.items if i.category == c]) for c in CATEGORY_ORDER if any(i.category == c for i in self.items)]

    def count(self, urgency: str) -> int:
        return sum(i.urgency == urgency for i in self.items)

    @property
    def subject(self) -> str:
        kind = "Riepilogo settimanale" if self.mode == "weekly" else "Digest"
        high = self.count("ALTO")
        head = f"[SF Radar] {kind} {self.day.strftime('%d/%m/%Y')}: {len(self.items)} novità"
        return head + (f", {high} ad alta urgenza" if high else "")


def _to_item(row: sqlite3.Row) -> DigestItem:
    return DigestItem(
        item_id=row["item_id"],
        category=row["category"],
        urgency=row["urgency"],
        relevance=row["relevance_score"],
        title=row["title_it"],
        original_title=row["original_title"],
        summary=row["executive_summary"],
        action=row["action_item"],
        products=json.loads(row["products"] or "[]"),
        url=row["url"],
        source=row["publisher"] or row["source_name"],
        published=(row["published_at"] or "")[:10] or None,
        needs_verification=bool(row["needs_verification"]),
        ai_summary=row["model"] != extractive.MODEL_NAME,
    )


def _sort(items: list[DigestItem]) -> list[DigestItem]:
    return sorted(items, key=lambda i: (URGENCY_ORDER[i.urgency], -i.relevance, i.published or ""))


def build_digest(
    repo: Repository,
    day: date,
    mode: Mode,
    channel: str = "email",
    min_score: int = 40,
    max_items: int = 40,
    deadline_horizon_days: int = 540,
) -> Digest:
    now = datetime.now(timezone.utc)
    items = _sort([_to_item(r) for r in repo.undelivered_analyses(channel, min_score)])[:max_items]
    postponements = [
        f"{r['feature_name']}: {r['old_value'] or 'n.d.'} → {r['new_value']}"
        for r in repo.retirement_changes_since(now - timedelta(days=7 if mode == "weekly" else 1))
    ]
    digest = Digest(day=day, mode=mode, items=items, postponements=postponements)
    digest.degraded_sources = [
        f"{r['name']} ({r['last_error']})"
        for r in repo.source_health()
        if r["enabled"] and r["consecutive_failures"] >= DEGRADED_AFTER
    ]
    if mode == "weekly":
        horizon = day + timedelta(days=deadline_horizon_days)
        for r in repo.retirements():
            d = date.fromisoformat(r["retirement_date"]) if r["retirement_date"] else None
            if d is not None and (d < day - timedelta(days=30) or d > horizon):
                continue
            digest.deadlines.append(
                Deadline(
                    feature=r["feature_name"], product_area=r["product_area"], date=r["retirement_date"],
                    confidence=r["date_confidence"], status=r["status"], migration_path=r["migration_path"],
                    url=r["source_url"], days_left=(d - day).days if d else None,
                )
            )
        digest.releases = repo.upcoming_releases(now)
        new_ids = {i.item_id for i in items}
        digest.week_highlights = [
            i for i in _sort([_to_item(r) for r in repo.recent_analyses(now - timedelta(days=7), 60, 30)])
            if i.item_id not in new_ids
        ][:8]
    return digest
