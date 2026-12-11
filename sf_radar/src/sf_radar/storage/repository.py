"""All SQL lives here; the rest of the code works with plain objects."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum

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
