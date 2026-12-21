"""All SQL lives here; the rest of the code works with plain objects."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from enum import Enum

from sf_radar.analysis.schemas import ItemAnalysis, RetirementInfo
from sf_radar.config import SourceConfig
from sf_radar.models import RawItem, ReleaseWindow
from sf_radar.textutil import canonical_url, normalize_title, sha256

# A headline seen again within this window, from any source, is the same news.
TITLE_DEDUP_WINDOW = timedelta(days=45)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


class InsertResult(Enum):
    NEW = "new"
    DUPLICATE = "duplicate"  # same news already stored from another url/source
    SEEN = "seen"  # exact url or guid already stored: nothing written


@dataclass(frozen=True)
class SourceState:
    id: str
    enabled: bool
    etag: str | None
    last_modified: str | None
    last_status: str | None
    consecutive_failures: int
    last_success_at: str | None
    last_error: str | None


class Repository:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    # --- sources -------------------------------------------------------
    def sync_sources(self, sources: list[SourceConfig]) -> None:
        """Mirror the YAML registry into the table, keeping health counters."""
        with self.conn:
            for s in sources:
                self.conn.execute(
                    """
                    INSERT INTO sources (id, name, kind, target, tier, enabled)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                      name=excluded.name, kind=excluded.kind, target=excluded.target,
                      tier=excluded.tier, enabled=excluded.enabled
                    """,
                    (s.id, s.name, s.kind, s.url or s.query, s.tier, int(s.enabled)),
                )

    def source_state(self, source_id: str) -> SourceState | None:
        row = self.conn.execute("SELECT * FROM sources WHERE id = ?", (source_id,)).fetchone()
        if row is None:
            return None
        return SourceState(
            id=row["id"],
            enabled=bool(row["enabled"]),
            etag=row["etag"],
            last_modified=row["last_modified"],
            last_status=row["last_status"],
            consecutive_failures=row["consecutive_failures"],
            last_success_at=row["last_success_at"],
            last_error=row["last_error"],
        )

    def record_source_success(
        self, source_id: str, not_modified: bool, etag: str | None, last_modified: str | None
    ) -> None:
        now = iso(utcnow())
        with self.conn:
            self.conn.execute(
                """
                UPDATE sources SET last_fetch_at=?, last_success_at=?, last_status=?,
                  consecutive_failures=0, last_error=NULL,
                  etag=COALESCE(?, etag), last_modified=COALESCE(?, last_modified)
                WHERE id=?
                """,
                (now, now, "not_modified" if not_modified else "ok", etag, last_modified, source_id),
            )

    def record_source_failure(self, source_id: str, error: str) -> int:
        with self.conn:
            self.conn.execute(
                """
                UPDATE sources SET last_fetch_at=?, last_status='error',
                  consecutive_failures=consecutive_failures+1, last_error=?
                WHERE id=?
                """,
                (iso(utcnow()), error[:500], source_id),
            )
        row = self.conn.execute("SELECT consecutive_failures FROM sources WHERE id=?", (source_id,)).fetchone()
        return int(row[0]) if row else 0

    def source_health(self) -> list[sqlite3.Row]:
        return self.conn.execute(
            """
            SELECT s.*, (SELECT COUNT(*) FROM items i WHERE i.source_id = s.id) AS items_total
            FROM sources s ORDER BY s.tier, s.id
            """
        ).fetchall()

    # --- runs ------------------------------------------------------------
    def start_run(self) -> int:
        with self.conn:
            cur = self.conn.execute("INSERT INTO runs (started_at, status) VALUES (?, 'running')", (iso(utcnow()),))
        return int(cur.lastrowid)

    def finish_run(self, run_id: int, status: str, fetched: int, new: int, duplicate: int, error: str | None) -> None:
        with self.conn:
            self.conn.execute(
                """
                UPDATE runs SET finished_at=?, status=?, items_fetched=?, items_new=?,
                  items_duplicate=?, error=? WHERE id=?
                """,
                (iso(utcnow()), status, fetched, new, duplicate, error, run_id),
            )

    # --- items -----------------------------------------------------------
    def insert_item(self, item: RawItem, run_id: int | None = None, now: datetime | None = None) -> InsertResult:
        now = now or utcnow()
        url_hash = sha256(canonical_url(item.url))
        title_hash = sha256(normalize_title(item.title))

        seen = self.conn.execute(
            "SELECT 1 FROM items WHERE url_hash = ? OR (source_id = ? AND guid = ?)",
            (url_hash, item.source_id, item.guid),
        ).fetchone()
        if seen:
            return InsertResult.SEEN

        reference = item.published_at or now
        original = self.conn.execute(
            """
            SELECT id FROM items
            WHERE title_hash = ? AND status != 'duplicate'
              AND COALESCE(published_at, fetched_at) >= ?
            ORDER BY id LIMIT 1
            """,
            (title_hash, iso(reference - TITLE_DEDUP_WINDOW)),
        ).fetchone()
        status, duplicate_of = ("duplicate", original["id"]) if original else ("new", None)

        with self.conn:
            self.conn.execute(
                """
                INSERT INTO items (source_id, guid, url, url_hash, title, title_hash, publisher,
                  published_at, fetched_at, summary, content, status, duplicate_of, first_run_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    item.source_id,
                    item.guid,
                    item.url,
                    url_hash,
                    item.title,
                    title_hash,
                    item.publisher,
                    iso(item.published_at),
                    iso(now),
                    item.summary,
                    item.content,
                    status,
                    duplicate_of,
                    run_id,
                ),
            )
        return InsertResult.DUPLICATE if original else InsertResult.NEW

    def items_by_status(self, status: str, limit: int = 500) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM items WHERE status = ? ORDER BY COALESCE(published_at, fetched_at) DESC LIMIT ?",
            (status, limit),
        ).fetchall()

    def item_counts(self) -> dict[str, int]:
        rows = self.conn.execute("SELECT status, COUNT(*) FROM items GROUP BY status").fetchall()
        return {r[0]: r[1] for r in rows}

    # --- releases --------------------------------------------------------
    def upsert_releases(self, releases: list[ReleaseWindow]) -> int:
        now = iso(utcnow())
        with self.conn:
            for r in releases:
                self.conn.execute(
                    """
                    INSERT INTO releases (release_name, scope, first_start, last_end, instances, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(release_name, scope) DO UPDATE SET
                      first_start=excluded.first_start, last_end=excluded.last_end,
                      instances=excluded.instances, updated_at=excluded.updated_at
                    """,
                    (r.release_name, r.scope, iso(r.first_start), iso(r.last_end), r.instances, now),
                )
        return len(releases)

    def upcoming_releases(self, now: datetime | None = None) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM releases WHERE last_end >= ? ORDER BY first_start, scope",
            (iso(now or utcnow()),),
        ).fetchall()

    # --- pre-filter and analysis -------------------------------------------
    def source_tiers(self) -> dict[str, int]:
        return {r["id"]: r["tier"] for r in self.conn.execute("SELECT id, tier FROM sources")}

    def unscored_new_items(self) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM items WHERE status = 'new' AND prefilter_score IS NULL ORDER BY id"
        ).fetchall()

    def set_prefilter(self, item_id: int, score: int, passed: bool) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE items SET prefilter_score = ?, status = ? WHERE id = ?",
                (score, "new" if passed else "filtered_out", item_id),
            )

    def analysis_candidates(self, limit: int) -> list[sqlite3.Row]:
        """Highest score first, then newest: what matters most is analysed first."""
        return self.conn.execute(
            """
            SELECT * FROM items WHERE status = 'new' AND prefilter_score IS NOT NULL
            ORDER BY prefilter_score DESC, COALESCE(published_at, fetched_at) DESC LIMIT ?
            """,
            (limit,),
        ).fetchall()

    def save_analysis(self, analysis: ItemAnalysis, model: str, prompt_version: str) -> None:
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO analyses (item_id, category, urgency, relevance_score, title_it, executive_summary,
                  action_item, products, needs_verification, model, prompt_version, analyzed_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(item_id) DO UPDATE SET
                  category=excluded.category, urgency=excluded.urgency, relevance_score=excluded.relevance_score,
                  title_it=excluded.title_it, executive_summary=excluded.executive_summary,
                  action_item=excluded.action_item, products=excluded.products,
                  needs_verification=excluded.needs_verification, model=excluded.model,
                  prompt_version=excluded.prompt_version, analyzed_at=excluded.analyzed_at
                """,
                (
                    analysis.id,
                    analysis.category,
                    analysis.urgency,
                    analysis.relevance_score,
                    analysis.title_it,
                    analysis.executive_summary,
                    analysis.action_item,
                    json.dumps(analysis.products, ensure_ascii=False),
                    int(analysis.needs_verification),
                    model,
                    prompt_version,
                    iso(utcnow()),
                ),
            )
            self.conn.execute(
                "UPDATE items SET status = ? WHERE id = ?",
                ("analyzed" if analysis.relevant else "irrelevant", analysis.id),
            )

    def record_run_llm_usage(self, run_id: int, analyzed: int, calls: int, input_tokens: int, output_tokens: int) -> None:
        with self.conn:
            self.conn.execute(
                """
                UPDATE runs SET items_analyzed = items_analyzed + ?, llm_calls = llm_calls + ?,
                  llm_input_tokens = llm_input_tokens + ?, llm_output_tokens = llm_output_tokens + ?
                WHERE id = ?
                """,
                (analyzed, calls, input_tokens, output_tokens, run_id),
            )

    # --- retirements register ----------------------------------------------
    _CONFIDENCE_RANK = {"tbd": 0, "estimated": 1, "confirmed": 2}

    def upsert_retirement(self, info: RetirementInfo, item_id: int, announced_at: str | None) -> bool:
        """Insert or update one retirement; log every change. True when something changed."""
        now = iso(utcnow())
        key = info.feature_key
        new_date = info.retirement_date.isoformat() if info.retirement_date else None
        new_enf = info.enforcement_date.isoformat() if info.enforcement_date else None
        row = self.conn.execute("SELECT * FROM retirements WHERE feature_key = ?", (key,)).fetchone()

        with self.conn:
            if row is None:
                cur = self.conn.execute(
                    """
                    INSERT INTO retirements (feature_key, feature_name, product_area, announced_at, retirement_date,
                      enforcement_date, date_confidence, impact, migration_path, first_item_id, last_item_id, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (key, info.feature_name, info.product_area, announced_at, new_date, new_enf, info.date_confidence,
                     info.impact, info.migration_path, item_id, item_id, now),
                )
                self._retirement_event(int(cur.lastrowid), item_id, "created", None, new_date, now)
                return True

            changed = False
            rid = row["id"]
            # A date is only replaced by one at least as certain as the stored one.
            certain_enough = self._CONFIDENCE_RANK[info.date_confidence] >= self._CONFIDENCE_RANK[row["date_confidence"]]
            if new_date and new_date != row["retirement_date"] and certain_enough:
                postponed = bool(row["retirement_date"]) and new_date > row["retirement_date"]
                self.conn.execute(
                    "UPDATE retirements SET retirement_date=?, date_confidence=?, status=? WHERE id=?",
                    (new_date, info.date_confidence, "postponed" if postponed else row["status"], rid),
                )
                self._retirement_event(rid, item_id, "date_changed", row["retirement_date"], new_date, now)
                changed = True
            if new_enf and new_enf != row["enforcement_date"] and certain_enough:
                self.conn.execute("UPDATE retirements SET enforcement_date=? WHERE id=?", (new_enf, rid))
                self._retirement_event(rid, item_id, "date_changed", row["enforcement_date"], new_enf, now)
                changed = True
            filled = {
                col: val
                for col, val in (("migration_path", info.migration_path), ("impact", info.impact), ("product_area", info.product_area))
                if val and not row[col]
            }
            if filled:
                sets = ", ".join(f"{c}=?" for c in filled)
                self.conn.execute(f"UPDATE retirements SET {sets} WHERE id=?", (*filled.values(), rid))
                self._retirement_event(rid, item_id, "info_updated", None, ", ".join(filled), now)
                changed = True
            self.conn.execute("UPDATE retirements SET last_item_id=?, updated_at=? WHERE id=?", (item_id, now, rid))
            return changed

    def _retirement_event(self, rid: int, item_id: int, change: str, old: str | None, new: str | None, now: str | None) -> None:
        self.conn.execute(
            """
            INSERT INTO retirement_events (retirement_id, item_id, change_type, old_value, new_value, observed_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (rid, item_id, change, old, new, now),
        )

    def retirements(self) -> list[sqlite3.Row]:
        """Dated first (soonest first), undated last."""
        return self.conn.execute(
            """
            SELECT r.*, i.url AS source_url FROM retirements r
            LEFT JOIN items i ON i.id = r.last_item_id
            WHERE r.status != 'cancelled'
            ORDER BY r.retirement_date IS NULL, r.retirement_date, r.feature_name
            """
        ).fetchall()

    # --- digest and deliveries -----------------------------------------------
    _DIGEST_SELECT = """
        SELECT a.*, i.id AS item_id, i.url, i.title AS original_title, i.publisher, i.published_at,
               i.source_id, s.name AS source_name, s.tier
        FROM analyses a JOIN items i ON i.id = a.item_id JOIN sources s ON s.id = i.source_id
        WHERE i.status = 'analyzed' AND a.relevance_score >= ?
    """

    def undelivered_analyses(self, channel: str, min_score: int) -> list[sqlite3.Row]:
        return self.conn.execute(
            self._DIGEST_SELECT
            + " AND NOT EXISTS (SELECT 1 FROM deliveries d WHERE d.channel = ? AND d.item_id = i.id AND d.status = 'sent')"
            + " ORDER BY a.relevance_score DESC",
            (min_score, channel),
        ).fetchall()

    def recent_analyses(self, since: datetime, min_score: int, limit: int) -> list[sqlite3.Row]:
        return self.conn.execute(
            self._DIGEST_SELECT + " AND a.analyzed_at >= ? ORDER BY a.relevance_score DESC LIMIT ?",
            (min_score, iso(since), limit),
        ).fetchall()

    def retirement_changes_since(self, since: datetime) -> list[sqlite3.Row]:
        return self.conn.execute(
            """
            SELECT e.*, r.feature_name FROM retirement_events e JOIN retirements r ON r.id = e.retirement_id
            WHERE e.change_type = 'date_changed' AND e.observed_at >= ? ORDER BY e.observed_at
            """,
            (iso(since),),
        ).fetchall()

    def digest_sent_on(self, channel: str, day_key: str) -> bool:
        return (
            self.conn.execute(
                "SELECT 1 FROM deliveries WHERE channel = ? AND item_id IS NULL AND status = 'sent' AND artifact LIKE ?",
                (channel, f"{day_key}%"),
            ).fetchone()
            is not None
        )

    def digest_handled_on(self, channel: str, day_key: str) -> bool:
        """True once today's digest was sent, or deliberately skipped because it was empty."""
        return (
            self.conn.execute(
                "SELECT 1 FROM deliveries WHERE channel = ? AND item_id IS NULL AND status IN ('sent', 'skipped')"
                " AND artifact LIKE ?",
                (channel, f"{day_key}%"),
            ).fetchone()
            is not None
        )

    def weekly_sent_since(self, channel: str, monday: date) -> bool:
        """True if this week's recap went out on this channel.

        Artifacts are "<day> <mode> <ref>". Older rows have no mode: one sent on
        the Monday itself was the automatic weekly recap.
        """
        day = monday.isoformat()
        return (
            self.conn.execute(
                """
                SELECT 1 FROM deliveries
                WHERE channel = ? AND item_id IS NULL AND status = 'sent' AND substr(artifact, 1, 10) >= ?
                  AND (artifact LIKE '____-__-__ weekly %'
                       OR (substr(artifact, 1, 10) = ? AND artifact NOT LIKE '____-__-__ daily %'))
                """,
                (channel, day, day),
            ).fetchone()
            is not None
        )

    def record_delivery(
        self, run_id: int, channel: str, item_ids: list[int], artifact: str, status: str, error: str | None = None
    ) -> None:
        now = iso(utcnow())
        with self.conn:
            self.conn.execute(
                "INSERT INTO deliveries (run_id, channel, item_id, artifact, status, sent_at, error) VALUES (?, ?, NULL, ?, ?, ?, ?)",
                (run_id, channel, artifact, status, now, error),
            )
            if status == "sent":
                self.conn.executemany(
                    """
                    INSERT INTO deliveries (run_id, channel, item_id, artifact, status, sent_at)
                    VALUES (?, ?, ?, ?, 'sent', ?) ON CONFLICT DO NOTHING
                    """,
                    [(run_id, channel, item_id, artifact, now) for item_id in item_ids],
                )

    def latest_run_id(self) -> int | None:
        row = self.conn.execute("SELECT MAX(id) FROM runs").fetchone()
        return row[0] if row and row[0] is not None else None

    # --- review ----------------------------------------------------------------
    def requeue_extractive(self) -> int:
        """Send items summarised without AI back to the queue (e.g. after a quota outage)."""
        with self.conn:
            ids = [r[0] for r in self.conn.execute("SELECT item_id FROM analyses WHERE model = 'extractive'")]
            self.conn.executemany("DELETE FROM analyses WHERE item_id = ?", [(i,) for i in ids])
            self.conn.executemany("UPDATE items SET status = 'new' WHERE id = ?", [(i,) for i in ids])
        return len(ids)

    def latest_analyses(self, limit: int) -> list[sqlite3.Row]:
        return self.conn.execute(
            """
            SELECT a.*, i.title AS original_title, i.source_id FROM analyses a JOIN items i ON i.id = a.item_id
            ORDER BY a.analyzed_at DESC, a.relevance_score DESC LIMIT ?
            """,
            (limit,),
        ).fetchall()
