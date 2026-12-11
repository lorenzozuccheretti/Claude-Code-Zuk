"""Pre-filter, batch the survivors to the LLM, persist analyses and retirements."""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

from pydantic import ValidationError

from sf_radar.analysis import extractive
from sf_radar.analysis.llm import LLMClient, LLMError, QuotaExceeded
from sf_radar.analysis.prompts import PROMPT_VERSION, SYSTEM_PROMPT, build_user_message
from sf_radar.analysis.schemas import RESPONSE_SCHEMA, ItemAnalysis
from sf_radar.filtering.prefilter import Prefilter
from sf_radar.storage.repository import Repository

log = logging.getLogger(__name__)

BODY_CHARS = 1_200  # per item: keeps a 5-item batch well inside an 8K tokens/minute free plan


@dataclass
class AnalyzeReport:
    scored: int = 0
    filtered_out: int = 0
    analyzed_llm: int = 0
    analyzed_extractive: int = 0
    irrelevant: int = 0
    retirements_changed: int = 0
    llm_errors: int = 0
    quota_exhausted: bool = False
    llm_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0


def _payload(row: sqlite3.Row) -> dict:
    body = row["content"] or row["summary"] or ""
    return {
        "id": row["id"],
        "source": row["source_id"],
        "publisher": row["publisher"],
        "published_at": (row["published_at"] or "")[:10] or None,
        "title": row["title"],
        "body": body[:BODY_CHARS],
    }


class Analyzer:
    def __init__(
        self,
        repo: Repository,
        prefilter: Prefilter,
        llm: LLMClient | None,
        batch_size: int = 5,
        max_items: int = 60,
        today: date | None = None,
        max_age_days: int = 14,
    ) -> None:
        self.max_age_days = max_age_days
        self.repo = repo
        self.prefilter = prefilter
        self.llm = llm
        self.batch_size = batch_size
        self.max_items = max_items
        self.today = today or datetime.now(timezone.utc).date()

    # -- step 1 ------------------------------------------------------------
    def score_new_items(self, report: AnalyzeReport) -> None:
        tiers = self.repo.source_tiers()
        # News older than this when first seen is backlog (first run, feeds that
        # return a month of history): stored for dedup, never analysed or sent.
        oldest = (self.today - timedelta(days=self.max_age_days)).isoformat()
        for row in self.repo.unscored_new_items():
            verdict = self.prefilter.score(row["source_id"], tiers.get(row["source_id"], 2), row["title"], row["content"] or row["summary"])
            stale = bool(row["published_at"]) and row["published_at"][:10] < oldest
            passed = verdict.passed and not stale
            self.repo.set_prefilter(row["id"], verdict.score, passed)
            report.scored += 1
            report.filtered_out += not passed

    # -- step 2 ------------------------------------------------------------
    def _llm_batch(self, rows: list[sqlite3.Row], report: AnalyzeReport) -> dict[int, ItemAnalysis]:
        assert self.llm is not None
        completion = self.llm.complete_json(
            SYSTEM_PROMPT, build_user_message([_payload(r) for r in rows], self.today), RESPONSE_SCHEMA
        )
        wanted = {r["id"] for r in rows}
        results: dict[int, ItemAnalysis] = {}
        for raw in completion.data.get("items") or []:
            try:
                analysis = ItemAnalysis.model_validate(raw)
            except ValidationError as exc:
                log.warning("invalid analysis for item %s: %s", raw.get("id") if isinstance(raw, dict) else "?", exc.errors()[:2])
                continue
            if analysis.id in wanted:
                results[analysis.id] = analysis
        return results

    def _store(self, row: sqlite3.Row, analysis: ItemAnalysis, model: str, report: AnalyzeReport) -> None:
        self.repo.save_analysis(analysis, model=model, prompt_version=PROMPT_VERSION)
        if not analysis.relevant:
            report.irrelevant += 1
        if analysis.relevant and analysis.category == "DISMISSIONE_EOL" and analysis.retirement:
            if self.repo.upsert_retirement(analysis.retirement, row["id"], row["published_at"]):
                report.retirements_changed += 1

    def run(self) -> AnalyzeReport:
        report = AnalyzeReport()
        self.score_new_items(report)
        candidates = self.repo.analysis_candidates(self.max_items)
        llm_available = self.llm is not None

        for start in range(0, len(candidates), self.batch_size):
            batch = candidates[start : start + self.batch_size]
            results: dict[int, ItemAnalysis] = {}
            if llm_available:
                try:
                    results = self._llm_batch(batch, report)
                except QuotaExceeded as exc:
                    log.warning("LLM quota exhausted, switching to extractive mode: %s", exc)
                    report.quota_exhausted, llm_available = True, False
                except LLMError as exc:
                    log.warning("LLM batch failed, items stay queued for the next run: %s", exc)
                    report.llm_errors += 1
                    continue
            for row in batch:
                analysis = results.get(row["id"])
                if analysis is not None:
                    self._store(row, analysis, self.llm.label if self.llm else "?", report)
                    report.analyzed_llm += 1
                elif not llm_available:
                    fallback = extractive.analyse(row["id"], row["title"], row["content"] or row["summary"], row["prefilter_score"] or 0, self.today)
                    self._store(row, fallback, extractive.MODEL_NAME, report)
                    report.analyzed_extractive += 1
                # else: the LLM skipped it; it stays 'new' and is retried next run

        if self.llm is not None:
            report.llm_calls = self.llm.usage.calls
            report.input_tokens = self.llm.usage.input_tokens
            report.output_tokens = self.llm.usage.output_tokens
        log.info(
            "analysis: scored=%d filtered_out=%d llm=%d extractive=%d irrelevant=%d retirements=%d calls=%d tokens=%d/%d%s",
            report.scored, report.filtered_out, report.analyzed_llm, report.analyzed_extractive, report.irrelevant,
            report.retirements_changed, report.llm_calls, report.input_tokens, report.output_tokens,
            " QUOTA EXHAUSTED" if report.quota_exhausted else "",
        )
        return report
