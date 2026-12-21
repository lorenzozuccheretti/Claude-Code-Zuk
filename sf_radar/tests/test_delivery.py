"""Digest assembly, rendering, email building and the digest command."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from email import message_from_bytes

import pytest

from sf_radar import cli
from sf_radar.analysis.schemas import ItemAnalysis, RetirementInfo
from sf_radar.config import SourceConfig
from sf_radar.delivery.channels import EmailChannel
from sf_radar.delivery.digest import build_digest
from sf_radar.delivery.render import to_html, to_markdown
from sf_radar.models import RawItem

NOW = datetime.now(timezone.utc)
TODAY = date(2026, 12, 14)  # a Monday


def _seed(repo, n: int = 3) -> list[int]:
    repo.sync_sources([SourceConfig(id="news", name="Newsroom", kind="rss", url="https://x.example/feed", tier=1)])
    ids = []
    specs = [
        ("DISMISSIONE_EOL", "ALTO", 90, "Workflow Rules: ritiro definitivo"),
        ("LICENSING_AI", "MEDIO", 70, "Nuovi prezzi Agentforce <per azione>"),
        ("NOVITA", "BASSO", 45, "Novità Flow in Spring '27"),
        ("NOVITA", "BASSO", 10, "Rumore di marketing"),
    ][:n]
    for k, (cat, urg, score, title) in enumerate(specs):
        repo.insert_item(
            RawItem(source_id="news", guid=str(k), url=f"https://x.example/{k}", title=f"Original {k}", published_at=NOW, publisher="Salesforce"),
            now=NOW,
        )
        item_id = repo.conn.execute("SELECT MAX(id) FROM items").fetchone()[0]
        ids.append(item_id)
        repo.save_analysis(
            ItemAnalysis(id=item_id, relevant=True, category=cat, urgency=urg, relevance_score=score, title_it=title,
                         executive_summary="Sintesi per la delivery.", action_item="Verificare le org dei clienti.",
                         products=["Platform"], needs_verification=(k == 1)),
            model="groq:openai/gpt-oss-120b", prompt_version="v2",
        )
    return ids


def test_daily_digest_orders_by_urgency_and_hides_low_relevance(repo):
    _seed(repo, 4)
    d = build_digest(repo, TODAY, "daily", min_score=40)
    assert [i.urgency for i in d.items] == ["ALTO", "MEDIO", "BASSO"]
    assert [c for c, _ in d.by_category()] == ["DISMISSIONE_EOL", "LICENSING_AI", "NOVITA"]
    assert d.subject == "[SF Radar] Digest 14/12/2026: 3 novità, 1 ad alta urgenza"


def test_delivered_items_are_not_sent_again_on_the_same_channel(repo):
    ids = _seed(repo, 3)
    run = repo.start_run()
    repo.record_delivery(run, "email", ids[:2], "2026-12-14 <id>", "sent")
    assert [i.item_id for i in build_digest(repo, TODAY, "daily").items] == [ids[2]]
    assert len(build_digest(repo, TODAY, "daily", channel="markdown").items) == 3
    assert repo.digest_sent_on("email", "2026-12-14") and not repo.digest_sent_on("email", "2026-12-15")


def test_weekly_digest_has_deadlines_releases_and_flags_postponements(repo):
    ids = _seed(repo, 1)
    repo.upsert_retirement(RetirementInfo(feature_name="Workflow Rules", retirement_date=date(2027, 3, 1), date_confidence="confirmed"), ids[0], None)
    repo.upsert_retirement(RetirementInfo(feature_name="Workflow Rules", retirement_date=date(2027, 6, 1), date_confidence="confirmed"), ids[0], None)
    d = build_digest(repo, TODAY, "weekly")
    assert d.deadlines[0].feature == "Workflow Rules" and d.deadlines[0].status == "postponed"
    assert d.postponements == ["Workflow Rules: 2027-03-01 → 2027-06-01"]
    md = to_markdown(d)
    assert "Registro dismissioni" in md and "Calendario release" in md and "Date di dismissione cambiate" in md


def test_render_contains_required_fields_and_escapes_html(repo):
    _seed(repo, 2)
    d = build_digest(repo, TODAY, "daily")
    html = to_html(d)
    for label in ("Executive Summary:", "Action Item:", "URGENZA ALTO", "DISMISSIONE / EOL", "LICENSING / AI"):
        assert label in html
    assert "&lt;per azione&gt;" in html and "<per azione>" not in html
    assert "basato sul solo titolo" in html
    md = to_markdown(d)
    assert "**Fonte & Data:** [Salesforce](https://x.example/0)" in md


def test_email_message_is_multipart_with_subject_and_recipients(repo):
    _seed(repo, 1)
    msg = EmailChannel("me@example.com", "pw", ["a@example.com", "b@example.com"]).build_message(
        build_digest(repo, TODAY, "daily")
    )
    parsed = message_from_bytes(msg.as_bytes())
    assert parsed["To"] == "a@example.com, b@example.com" and parsed["Subject"].startswith("[SF Radar]")
    assert {p.get_content_type() for p in parsed.walk()} >= {"text/plain", "text/html"}


def test_email_from_env_reports_missing_settings(monkeypatch):
    for var in ("GMAIL_USER", "GMAIL_APP_PASSWORD", "MAIL_TO"):
        monkeypatch.delenv(var, raising=False)
    with pytest.raises(Exception, match="GMAIL_USER"):
        EmailChannel.from_env()
    monkeypatch.setenv("GMAIL_USER", "me@example.com")
    monkeypatch.setenv("GMAIL_APP_PASSWORD", "abcd efgh ijkl mnop")
    ch = EmailChannel.from_env()
    assert ch.to == ["me@example.com"] and ch.app_password == "abcdefghijklmnop"


# --- the digest command -------------------------------------------------------------
class _FakeChannel:
    sent: list = []

    def __init__(self, name):
        self.name = name

    def send(self, digest):
        _FakeChannel.sent.append((self.name, digest.mode, len(digest.items)))
        return f"{digest.day.isoformat()} fake"


@pytest.fixture
def cli_env(tmp_path, monkeypatch):
    db = tmp_path / "radar.db"
    monkeypatch.setenv("SF_RADAR_DB", str(db))
    monkeypatch.setenv("SF_RADAR_OUTPUT", str(tmp_path / "out"))
    monkeypatch.setattr(cli, "make_channel", lambda name, out: _FakeChannel(name))
    _FakeChannel.sent = []
    from sf_radar.storage.db import connect
    from sf_radar.storage.repository import Repository

    repo = Repository(connect(db))
    return repo


def test_digest_command_sends_once_per_day(cli_env):
    _seed(cli_env, 2)
    assert cli.main(["digest", "--mode", "daily", "--channels", "email"]) == 0
    assert cli.main(["digest", "--mode", "daily", "--channels", "email"]) == 0  # backup cron: no resend
    assert _FakeChannel.sent == [("email", "daily", 2)]


def test_empty_daily_digest_is_not_sent_but_weekly_is(cli_env):
    _seed(cli_env, 0)
    cli.main(["digest", "--mode", "daily", "--channels", "email"])
    assert _FakeChannel.sent == []
    cli.main(["digest", "--mode", "weekly", "--channels", "email"])
    assert _FakeChannel.sent == [("email", "weekly", 0)]


# --- robustness to late or dropped scheduled runs ---------------------------------------
MONDAY = date(2026, 12, 21)


def _on(monkeypatch, day):
    monkeypatch.setattr(cli, "_today", lambda settings: day)


def test_auto_mode_sends_weekly_on_monday_then_daily(cli_env, monkeypatch):
    _seed(cli_env, 2)
    _on(monkeypatch, MONDAY)
    assert cli.main(["digest", "--channels", "email"]) == 0
    _on(monkeypatch, MONDAY + timedelta(days=1))
    assert cli.main(["digest", "--channels", "email"]) == 0
    assert [s[1] for s in _FakeChannel.sent] == ["weekly"]  # Tuesday: nothing new, no daily


def test_missed_monday_recap_is_caught_up_on_tuesday(cli_env, monkeypatch):
    _seed(cli_env, 2)
    _on(monkeypatch, MONDAY + timedelta(days=1))
    cli.main(["digest", "--channels", "email"])
    _on(monkeypatch, MONDAY + timedelta(days=2))
    cli.main(["digest", "--channels", "email", "--force"])
    assert [s[1] for s in _FakeChannel.sent] == ["weekly", "daily"]


def test_recap_sent_with_the_old_artifact_format_counts(cli_env, monkeypatch):
    run_id = cli_env.start_run()
    cli_env.record_delivery(run_id, "email", [], f"{MONDAY.isoformat()} <msg@id>", "sent")
    assert cli_env.weekly_sent_since("email", MONDAY)
    cli_env.record_delivery(run_id, "email", [], f"{MONDAY.isoformat()} daily <msg@id>", "sent")
    assert not cli_env.weekly_sent_since("markdown", MONDAY)


def test_due_reports_until_the_day_is_handled(cli_env, monkeypatch, capsys):
    _seed(cli_env, 0)
    _on(monkeypatch, MONDAY + timedelta(days=1))
    cli.main(["digest", "--mode", "daily", "--channels", "email"])  # empty: skipped, not lost
    capsys.readouterr()
    cli.main(["due", "--channels", "email"])
    assert capsys.readouterr().out.strip() == "done"
    _on(monkeypatch, MONDAY + timedelta(days=2))
    cli.main(["due", "--channels", "email"])
    assert capsys.readouterr().out.strip() == "due"
    _on(monkeypatch, MONDAY + timedelta(days=5))  # Saturday
    cli.main(["due", "--channels", "email"])
    assert capsys.readouterr().out.strip() == "done"


def test_late_run_does_not_resend_after_empty_daily(cli_env, monkeypatch):
    _on(monkeypatch, MONDAY + timedelta(days=1))
    run_id = cli_env.start_run()
    cli_env.record_delivery(run_id, "email", [], f"{MONDAY.isoformat()} weekly <m>", "sent")
    cli.main(["digest", "--channels", "email"])  # nothing new
    _seed(cli_env, 2)
    cli.main(["digest", "--channels", "email"])  # backup run the same day
    assert _FakeChannel.sent == []
