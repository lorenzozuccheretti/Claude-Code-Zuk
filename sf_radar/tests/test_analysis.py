"""LLM client, analyzer and retirements register, all without network."""

from __future__ import annotations

import json
from datetime import date, datetime, timezone
from pathlib import Path

import httpx
import pytest

from sf_radar.analysis import extractive
from sf_radar.analysis.analyzer import Analyzer
from sf_radar.analysis.llm import PROVIDERS, LLMClient, LLMError, QuotaExceeded, _parse_duration
from sf_radar.analysis.schemas import RESPONSE_SCHEMA, ItemAnalysis, RetirementInfo
from sf_radar.config import SourceConfig
from sf_radar.filtering.prefilter import Prefilter
from sf_radar.models import RawItem

KEYWORDS = Path(__file__).resolve().parents[1] / "config" / "keywords.yaml"
NOW = datetime(2026, 12, 11, tzinfo=timezone.utc)


def _completion(items: list[dict]) -> httpx.Response:
    body = {
        "choices": [{"message": {"content": json.dumps({"items": items})}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 1000, "completion_tokens": 300},
    }
    return httpx.Response(200, json=body)


def _analysis(item_id: int, **over) -> dict:
    base = {
        "id": item_id, "relevant": True, "category": "NOVITA", "urgency": "MEDIO", "relevance_score": 70,
        "title_it": "Titolo di prova", "executive_summary": "Sintesi per il manager della delivery.",
        "action_item": "Verificare l'impatto sulle org dei clienti.", "products": ["Platform"],
        "needs_verification": False, "retirement": None,
    }
    base.update(over)
    return base


def _client(handler, sleeps=None) -> LLMClient:
    from dataclasses import replace

    return LLMClient(
        replace(PROVIDERS["groq"], min_interval_s=0.0), "test-key", transport=httpx.MockTransport(handler),
        sleep=(sleeps.append if sleeps is not None else (lambda s: None)),
    )


# --- LLM client ---------------------------------------------------------------
def test_client_sends_strict_json_schema_and_tracks_usage():
    seen = {}

    def handler(request):
        seen.update(json.loads(request.content))
        seen["auth"] = request.headers["Authorization"]
        return _completion([_analysis(1)])

    client = _client(handler)
    out = client.complete_json("sys", "user", RESPONSE_SCHEMA)
    assert out.data["items"][0]["id"] == 1
    assert seen["response_format"]["type"] == "json_schema" and seen["response_format"]["json_schema"]["strict"]
    assert seen["model"] == "openai/gpt-oss-120b" and seen["auth"] == "Bearer test-key"
    assert client.usage.calls == 1 and client.usage.input_tokens == 1000


def test_client_waits_on_short_rate_limit_then_succeeds():
    calls, sleeps = {"n": 0}, []

    def handler(request):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, headers={"retry-after": "7"}, text="slow down")
        return _completion([_analysis(1)])

    assert _client(handler, sleeps).complete_json("s", "u", RESPONSE_SCHEMA).data["items"]
    assert sleeps == [8.0]


def test_per_minute_cap_does_not_count_as_exhausted_quota():
    calls, sleeps = {"n": 0}, []

    def handler(request):
        calls["n"] += 1
        if calls["n"] <= 4:  # more short waits than `attempts`
            return httpx.Response(429, headers={"retry-after": "12"}, text="TPM")
        return _completion([_analysis(1)])

    assert _client(handler, sleeps).complete_json("s", "u", RESPONSE_SCHEMA, attempts=3).data["items"]
    assert sleeps == [13.0] * 4


def test_calls_are_spaced_by_min_interval():
    sleeps, now = [], {"t": 0.0}
    client = LLMClient(PROVIDERS["groq"], "k", transport=httpx.MockTransport(lambda r: _completion([_analysis(1)])),
                       sleep=sleeps.append, clock=lambda: now["t"])
    client.complete_json("s", "u", RESPONSE_SCHEMA)
    now["t"] = 10.0
    client.complete_json("s", "u", RESPONSE_SCHEMA)
    assert sleeps == [30.0]


def test_client_raises_quota_exceeded_on_long_wait_or_bad_key():
    long_wait = lambda r: httpx.Response(429, headers={"retry-after": "3600"}, text="daily limit")  # noqa: E731
    with pytest.raises(QuotaExceeded):
        _client(long_wait).complete_json("s", "u", RESPONSE_SCHEMA)
    with pytest.raises(QuotaExceeded):
        _client(lambda r: httpx.Response(401, text="bad key")).complete_json("s", "u", RESPONSE_SCHEMA)


def test_client_retries_unparseable_output_then_fails():
    bad = {"choices": [{"message": {"content": "not json"}, "finish_reason": "length"}], "usage": {}}
    with pytest.raises(LLMError, match="unparseable"):
        _client(lambda r: httpx.Response(200, json=bad)).complete_json("s", "u", RESPONSE_SCHEMA)


def test_groq_duration_headers():
    assert _parse_duration("2m59.56s") == pytest.approx(179.56)
    assert _parse_duration("7.66s") == pytest.approx(7.66)


# --- schemas and extractive fallback --------------------------------------------
def test_empty_retirement_object_becomes_none():
    a = ItemAnalysis.model_validate(_analysis(1, retirement={"feature_name": "", "date_confidence": "tbd"}))
    assert a.retirement is None


def test_extractive_classifies_without_inventing():
    today = date(2026, 12, 11)
    a = extractive.analyse(5, "Salesforce Authenticator Deprecation for B2C Commerce", None, 7, today)
    assert (a.category, a.urgency, a.needs_verification) == ("DISMISSIONE_EOL", "MEDIO", True)
    soon = extractive.analyse(7, "OAuth User-Agent Flow Retirement by February 20, 2027", None, 7, today)
    assert soon.urgency == "ALTO" and extractive.first_date(soon.title_it) == date(2027, 2, 20)
    late = extractive.analyse(8, "Feature X retirement in March 2028", None, 7, today)
    assert late.urgency == "MEDIO"
    assert extractive.analyse(9, "Security Advisory: Knit Connected Applications", None, 7, today).urgency == "ALTO"
    assert "solo il titolo" in a.executive_summary
    b = extractive.analyse(6, "New Agent and MCP Pricing", "Salesforce confirmed the new pricing. It applies from February.", 4)
    assert b.category == "LICENSING_AI" and not b.needs_verification and "pricing" in b.executive_summary


# --- analyzer end to end ----------------------------------------------------------
def _seed(repo, titles: list[tuple[str, str | None]]) -> list[int]:
    repo.sync_sources([SourceConfig(id="news", name="News", kind="rss", url="https://x.example/feed", tier=1)])
    for i, (title, body) in enumerate(titles):
        repo.insert_item(
            RawItem(source_id="news", guid=str(i), url=f"https://x.example/{i}", title=title, content=body, published_at=NOW),
            now=NOW,
        )
    return [r["id"] for r in repo.conn.execute("SELECT id FROM items ORDER BY id")]


def test_analyzer_with_llm_stores_analyses_and_retirements(repo):
    ids = _seed(repo, [
        ("Workflow Rules retirement confirmed", "Workflow Rules retire on 2027-12-31. Migrate to Flow."),
        ("Salesforce stock falls", None),  # dropped by the pre-filter, never sent
        ("Agentforce pricing update", "New per-action pricing."),
    ])

    def handler(request):
        sent = json.loads(json.loads(request.content)["messages"][1]["content"].split("\n\n", 1)[1])
        assert [i["id"] for i in sent["items"]] == [ids[0], ids[2]]
        return _completion([
            _analysis(ids[0], category="DISMISSIONE_EOL", urgency="ALTO", retirement={
                "feature_name": "Workflow Rules", "product_area": "Platform", "retirement_date": "2027-12-31",
                "enforcement_date": None, "date_confidence": "confirmed", "impact": None, "migration_path": "Flow"}),
            _analysis(ids[2], category="LICENSING_AI", relevant=False),
        ])

    report = Analyzer(repo, Prefilter.from_yaml(KEYWORDS), _client(handler), today=date(2026, 12, 11)).run()
    assert (report.filtered_out, report.analyzed_llm, report.irrelevant, report.retirements_changed) == (1, 2, 1, 1)
    assert repo.item_counts() == {"analyzed": 1, "irrelevant": 1, "filtered_out": 1}
    ret = repo.retirements()[0]
    assert (ret["feature_key"], ret["retirement_date"], ret["migration_path"]) == ("workflow-rules", "2027-12-31", "Flow")


def test_analyzer_falls_back_to_extractive_when_quota_runs_out(repo):
    _seed(repo, [(f"Agentforce launch {i}", "Body text that is long enough to be a sentence here.") for i in range(7)])
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        sent = json.loads(json.loads(request.content)["messages"][1]["content"].split("\n\n", 1)[1])
        if calls["n"] == 1:
            return _completion([_analysis(i["id"]) for i in sent["items"]])
        return httpx.Response(429, headers={"retry-after": "86400"}, text="tokens per day exceeded")

    report = Analyzer(repo, Prefilter.from_yaml(KEYWORDS), _client(handler), batch_size=5).run()
    assert report.quota_exhausted and report.analyzed_llm == 5 and report.analyzed_extractive == 2
    models = {r[0] for r in repo.conn.execute("SELECT model FROM analyses")}
    assert models == {"groq:openai/gpt-oss-120b", "extractive"}


def test_analyzer_leaves_items_queued_when_a_batch_fails(repo):
    _seed(repo, [("Agentforce launch", "Body text that is long enough to be a sentence here.")])
    report = Analyzer(repo, Prefilter.from_yaml(KEYWORDS), _client(lambda r: httpx.Response(500))).run()
    assert report.llm_errors == 1 and repo.item_counts() == {"new": 1}


def test_analyzer_without_llm_is_fully_extractive(repo):
    _seed(repo, [("Agentforce launch", None)])
    report = Analyzer(repo, Prefilter.from_yaml(KEYWORDS), None).run()
    assert report.analyzed_extractive == 1 and repo.item_counts() == {"analyzed": 1}


# --- retirements register --------------------------------------------------------
def test_retirement_postponed_and_confidence_rules(repo):
    ids = _seed(repo, [("a", None), ("b", None), ("c", None)])
    info = lambda d, conf: RetirementInfo(feature_name="Workflow Rules", retirement_date=d, date_confidence=conf)  # noqa: E731
    assert repo.upsert_retirement(info(date(2025, 12, 31), "confirmed"), ids[0], None)
    # a later confirmed date: postponed, event logged
    assert repo.upsert_retirement(info(date(2026, 12, 31), "confirmed"), ids[1], None)
    # a less certain date never overwrites a confirmed one
    assert not repo.upsert_retirement(info(date(2030, 1, 1), "estimated"), ids[2], None)
    row = repo.retirements()[0]
    assert (row["retirement_date"], row["status"]) == ("2026-12-31", "postponed")
    events = [r["change_type"] for r in repo.conn.execute("SELECT change_type FROM retirement_events ORDER BY id")]
    assert events == ["created", "date_changed"]


def test_backlog_older_than_max_age_is_not_analysed(repo):
    repo.sync_sources([SourceConfig(id="news", name="News", kind="rss", url="https://x.example/feed", tier=1)])
    old = datetime(2026, 11, 1, tzinfo=timezone.utc)
    repo.insert_item(RawItem(source_id="news", guid="o", url="https://x.example/o", title="Agentforce launch old", published_at=old), now=NOW)
    repo.insert_item(RawItem(source_id="news", guid="n", url="https://x.example/n", title="Agentforce launch new", published_at=NOW), now=NOW)
    report = Analyzer(repo, Prefilter.from_yaml(KEYWORDS), None, today=date(2026, 12, 11)).run()
    assert report.filtered_out == 1 and report.analyzed_extractive == 1


def test_resolved_trust_advisory_is_not_high_urgency():
    a = extractive.analyse(1, "Security Advisory: Talent Rover Integrations", "Status: Resolved\nRe-enabled.", 7, date(2026, 12, 11))
    assert a.urgency == "MEDIO"
