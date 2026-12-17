"""Orchestration. Phase 2 covers ingestion: fetch -> normalise -> dedup -> store."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from sf_radar.config import SourceConfig, SourceRegistry
from sf_radar.http import FetchError, HttpClient
from sf_radar.ingestion import get_adapter
from sf_radar.ingestion.base import ParseError
from sf_radar.storage.repository import InsertResult, Repository

log = logging.getLogger(__name__)

DEGRADED_AFTER = 3  # consecutive failures before a source is flagged in the digest


@dataclass
class SourceResult:
    source_id: str
    ok: bool
    fetched: int = 0
    new: int = 0
    duplicate: int = 0
    releases: int = 0
    not_modified: bool = False
    error: str | None = None
    consecutive_failures: int = 0
    via_fallback_for: str | None = None

    @property
    def degraded(self) -> bool:
        return self.consecutive_failures >= DEGRADED_AFTER


@dataclass
class IngestReport:
    run_id: int
    results: list[SourceResult] = field(default_factory=list)

    @property
    def status(self) -> str:
        if not self.results:
            return "failed"
        rescued = {r.via_fallback_for for r in self.results if r.ok and r.via_fallback_for}
        failed = [r for r in self.results if not r.ok and r.source_id not in rescued]
        if not failed:
            return "ok"
        return "failed" if len(failed) == len(self.results) else "partial"

    def total(self, attr: str) -> int:
        return sum(getattr(r, attr) for r in self.results)


def _ingest_source(
    source: SourceConfig, registry: SourceRegistry, repo: Repository, http: HttpClient, run_id: int
) -> SourceResult:
    adapter = get_adapter(source, registry.defaults)
    try:
        outcome = adapter.fetch(http, repo.source_state(source.id))
    except (FetchError, ParseError) as exc:
        error = f"{type(exc).__name__}: {exc}"
    except Exception as exc:  # an adapter bug must not stop the other sources
        log.exception("unexpected error in source %s", source.id)
        error = f"{type(exc).__name__}: {exc}"
    else:
        result = SourceResult(source.id, ok=True, fetched=len(outcome.items), not_modified=outcome.not_modified)
        for item in outcome.items:
            inserted = repo.insert_item(item, run_id=run_id)
            if inserted is InsertResult.NEW:
                result.new += 1
            elif inserted is InsertResult.DUPLICATE:
                result.duplicate += 1
        if outcome.releases:
            result.releases = repo.upsert_releases(outcome.releases)
        repo.record_source_success(source.id, outcome.not_modified, outcome.etag, outcome.last_modified)
        log.info(
            "%-20s ok   fetched=%-3d new=%-3d dup=%-3d%s",
            source.id,
            result.fetched,
            result.new,
            result.duplicate,
            f" releases={result.releases}" if result.releases else "",
        )
        return result

    failures = repo.record_source_failure(source.id, error)
    log.warning("%-20s FAIL %s (consecutive failures: %d)", source.id, error, failures)
    return SourceResult(source.id, ok=False, error=error, consecutive_failures=failures)


def ingest(registry: SourceRegistry, repo: Repository, http: HttpClient, only: set[str] | None = None) -> IngestReport:
    repo.sync_sources(registry.sources)
    run_id = repo.start_run()
    report = IngestReport(run_id=run_id)
    try:
        for source in registry.sources:
            if only is not None:
                if source.id not in only:
                    continue
            elif not source.enabled:
                continue
            result = _ingest_source(source, registry, repo, http, run_id)
            report.results.append(result)
            if not result.ok and source.fallback:
                fallback = registry.get(source.fallback)
                log.info("%-20s using fallback %s", source.id, fallback.id)
                fb_result = _ingest_source(fallback, registry, repo, http, run_id)
                fb_result.via_fallback_for = source.id
                report.results.append(fb_result)
    except Exception as exc:
        repo.finish_run(run_id, "failed", report.total("fetched"), report.total("new"), report.total("duplicate"), str(exc))
        raise
    repo.finish_run(
        run_id,
        report.status,
        report.total("fetched"),
        report.total("new"),
        report.total("duplicate"),
        "; ".join(f"{r.source_id}: {r.error}" for r in report.results if r.error) or None,
    )
    return report
