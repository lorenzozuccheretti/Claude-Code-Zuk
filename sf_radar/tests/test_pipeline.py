"""End-to-end ingestion against a fake network (httpx.MockTransport)."""

from __future__ import annotations

import json

import httpx

from sf_radar.config import SourceRegistry
from sf_radar.http import HttpClient
from sf_radar.pipeline import ingest


def _registry() -> SourceRegistry:
    return SourceRegistry.model_validate({
        "sources": [
            {"id": "newsroom", "name": "Newsroom", "kind": "rss", "url": "https://www.salesforce.com/news/feed/"},
            {"id": "trust", "name": "Trust", "kind": "trust_messages", "url": "https://api.status.salesforce.com/v1/generalMessages"},
            {"id": "ben", "name": "Ben", "kind": "rss", "url": "https://www.salesforceben.com/feed/", "fallback": "gn_ben"},
            {"id": "gn_ben", "name": "Ben via GN", "kind": "google_news", "query": "site:salesforceben.com", "enabled": False},
            {"id": "broken", "name": "Broken", "kind": "rss", "url": "https://broken.example/feed"},
        ]
    })


def _transport(fixture_bytes, calls: list[str]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        host = request.url.host
        if host == "www.salesforce.com":
            if request.headers.get("If-None-Match") == '"v1"':
                return httpx.Response(304)
            return httpx.Response(200, content=fixture_bytes("newsroom.xml"), headers={"ETag": '"v1"'})
        if host == "api.status.salesforce.com":
            return httpx.Response(200, content=fixture_bytes("trust_messages.json"))
        if host == "www.salesforceben.com":
            return httpx.Response(403, text="Just a moment...")
        if host == "news.google.com":
            return httpx.Response(200, content=fixture_bytes("google_news_sfben.xml"))
        return httpx.Response(200, text="<html>not a feed</html>")

    return httpx.MockTransport(handler)


def test_ingest_isolates_failures_uses_fallback_and_is_idempotent(repo, fixture_bytes):
    calls: list[str] = []
    http = HttpClient("test", retries=0, transport=_transport(fixture_bytes, calls))

    first = ingest(_registry(), repo, http)
    by_id = {r.source_id: r for r in first.results}
    assert by_id["newsroom"].new == 3
    assert by_id["trust"].new == 3
    assert not by_id["ben"].ok and by_id["ben"].error == "FetchError: HTTP 403"
    assert by_id["gn_ben"].ok and by_id["gn_ben"].via_fallback_for == "ben" and by_id["gn_ben"].new == 5
    assert not by_id["broken"].ok and "ParseError" in by_id["broken"].error
    assert first.status == "partial"  # 'broken' failed with no fallback
    assert repo.item_counts() == {"new": 11}

    second = ingest(_registry(), repo, http)
    by_id = {r.source_id: r for r in second.results}
    assert by_id["newsroom"].not_modified  # conditional GET answered 304
    assert second.total("new") == 0
    assert repo.source_state("broken").consecutive_failures == 2
    run = repo.conn.execute("SELECT * FROM runs WHERE id = ?", (second.run_id,)).fetchone()
    assert run["status"] == "partial" and run["items_new"] == 0


def test_rescued_failure_does_not_degrade_run_status(repo, fixture_bytes):
    http = HttpClient("test", retries=0, transport=_transport(fixture_bytes, []))
    reg = _registry()
    reg.sources = [s for s in reg.sources if s.id != "broken"]
    assert ingest(reg, repo, http).status == "ok"


def test_only_runs_the_named_sources_even_if_disabled(repo, fixture_bytes):
    http = HttpClient("test", retries=0, transport=_transport(fixture_bytes, []))
    report = ingest(_registry(), repo, http, only={"gn_ben"})
    assert [r.source_id for r in report.results] == ["gn_ben"]


def test_retry_on_server_error_then_success(fixture_bytes):
    attempts = {"n": 0}

    def handler(request):
        attempts["n"] += 1
        if attempts["n"] == 1:
            return httpx.Response(503)
        return httpx.Response(200, content=json.dumps([]).encode())

    http = HttpClient("test", retries=2, backoff_s=0, transport=httpx.MockTransport(handler))
    assert http.get("https://x.example").status == 200
    assert attempts["n"] == 2
