"""One daily agent run, end to end.

1. Refresh the current season from football-data.co.uk (full history on first run).
2. Settle earlier picks whose results are now in, and fill results the slow
   sources lack from The Odds API ``/scores`` (only for leagues that need it).
3. Refit Dixon-Coles for every league, and the totals calibration monthly.
4. Fetch fresh odds from The Odds API (2 credits per league).
5. Scan with the risk overrides (:mod:`src.engine.risk`), select at most
   ``MAX_DAILY_PICKS``, write reasoning. Picks from sandbox leagues are
   selected separately and recorded as paper trades, never sent.
6. Send to Telegram and record, or print everything in dry-run mode.

A failing step is recorded in the report and the run carries on where that
still makes sense. The exception is odds: without a fresh snapshot there
are no picks, because stale prices would make the EV figures fiction.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import duckdb

from src import pipeline
from src.agent import props_runner, store
from src.agent.reasoning import build_facts, write_reasoning
from src.agent.report import build_report, export_csv, format_report
from src.agent.selector import Pick, select, to_picks
from src.agent.settings import AgentSettings
from src.agent.telegram import TelegramClient, format_multiple, format_no_picks, format_pick, format_record
from src.config import LEAGUES, MODELLED, recent_seasons
from src.data.database import session
from src.data.budget import spare_credits
from src.data.ingest_odds_api import last_known_remaining
from src.data.live_results import sports_to_refresh
from src.engine.risk import RiskRules, top_attack
from src.engine.value import ValueRules, scan
from src.models.dixon_coles import DixonColes

log = logging.getLogger(__name__)


@dataclass
class RunReport:
    started_at: datetime
    dry_run: bool
    history_rows: int = 0
    live_results: int = 0  # provisional results added from The Odds API
    data_through: dict[str, str] = field(default_factory=dict)  # league -> latest result date
    settled: int = 0
    trained: list[str] = field(default_factory=list)
    odds_events: int = 0
    credits_remaining: int | None = None
    scanned: int = 0
    candidates: int = 0
    picks: list[Pick] = field(default_factory=list)
    sandbox: list[Pick] = field(default_factory=list)  # paper picks from sandbox leagues
    messages: list[str] = field(default_factory=list)
    sent: int = 0  # picks delivered
    notices: int = 0  # other messages delivered (no-pick notice, weekly report)
    skipped: str = ""  # why the run stopped early, if it did
    report_sent: bool = False
    calibrated: bool = False  # totals calibration refitted on this run
    budget_skipped: int = 0  # optional /scores calls left out to stay within the monthly credits
    errors: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)  # one line per priced fixture, for the log


def _refresh_history(con: duckdb.DuckDBPyConnection, s: AgentSettings, report: RunReport, fd_client) -> None:
    have = {r[0] for r in con.execute("SELECT DISTINCT league FROM matches").fetchall()}
    modelled = [lg for lg in LEAGUES.values() if lg.source != "market"]
    new = [lg for lg in modelled if lg.fd_code not in have]  # full history, once
    known = [lg for lg in modelled if lg.fd_code in have]    # current season only
    for leagues, seasons in ((new, recent_seasons(s.history_seasons)), (known, recent_seasons(1))):
        if not leagues:
            continue
        results = pipeline.fetch_historical(con, s, leagues, seasons, client=fd_client)
        report.history_rows += sum(r.rows for r in results)
        for r in results:
            # The current season's file can 404 in July; that's not worth an alert.
            if r.error and not (r.season == seasons[-1] and "404" in r.error):
                report.errors.append(f"history {r.league} {r.season}: {r.error}")


def _candidates(con: duckdb.DuckDBPyConnection, s: AgentSettings, now: datetime,
                report: RunReport) -> tuple[list[Pick], dict[str, DixonColes]]:
    rules = ValueRules.from_settings(s)
    risk = RiskRules.from_settings(s)
    cal = pipeline.load_calibration(con) if s.calibrate_totals else None
    latest = now + timedelta(hours=s.pick_horizon_hours)
    picks: list[Pick] = []
    models: dict[str, DixonColes] = {}
    for lg in LEAGUES.values():
        params = pipeline.load_params(con, lg.fd_code)
        model = DixonColes.from_params(params, s.max_goals) if params else None
        if model:
            models[lg.fd_code] = model
        fixtures = con.execute(
            "SELECT * FROM fixtures WHERE league = ? AND commence_time > ? AND commence_time <= ?",
            [lg.fd_code, now, latest],
        ).df()
        if fixtures.empty:
            continue
        report.scanned += len(fixtures)
        odds = con.execute(
            f"SELECT * FROM odds WHERE event_id IN ({', '.join('?' for _ in fixtures['event_id'])})",
            list(fixtures["event_id"]),
        ).df()

        def price(home: str, away: str, m=model):
            probs = m.predict(home, away) if m and m.can_price(home, away, s.min_team_matches) else None
            return cal.wrap(probs) if cal else probs

        top = top_attack(model.params.attack, risk.big_match_top_n, pipeline.current_teams(con, lg.fd_code)) if model else set()

        def risk_for(home: str, away: str, market: str, point: float, top=top):
            return risk.market_risk(market, point, home, away, top)

        bets, _ = scan(fixtures, odds, price, rules, s.sharp_bookmaker, s.soft_bookmakers, risk_for)
        picks.extend(to_picks(bets, fixtures, lg.name))
    report.candidates = len(picks)
    return picks, models


def _affordable_scores(con: duckdb.DuckDBPyConnection, s: AgentSettings, now: datetime, today,
                       report: RunReport) -> list[str]:
    """Sport keys for ``/scores`` (2 credits each) that fit the month's spare credits.

    Settling sent picks comes first, then fresh results for the model. What
    doesn't fit waits for football-data, which is free.
    """
    settle = sorted(store.unsettled_sports(con, now))
    fresh = [k for k in sports_to_refresh(con, now, timedelta(hours=24)) if k not in settle]
    spare = spare_credits(last_known_remaining(con), today, s.odds_api_daily_reserve)
    if spare is None:
        return settle + fresh
    keys = []
    for key in settle + fresh:
        if spare < 2:
            report.budget_skipped += 1
            continue
        keys.append(key)
        spare -= 2
    return keys


def _refresh_calibration(con: duckdb.DuckDBPyConnection, s: AgentSettings, now: datetime,
                         report: RunReport) -> None:
    """Refit the totals calibration when it is missing or older than CALIBRATION_REFRESH_DAYS."""
    cal = pipeline.load_calibration(con)
    if cal and cal.fitted_at and now - cal.fitted_at < timedelta(days=s.calibration_refresh_days):
        return
    try:
        pipeline.calibrate(con, s, list(LEAGUES.values()), now=now)
        report.calibrated = True
    except Exception as exc:  # noqa: BLE001 - the previous calibration (or none) still works
        report.errors.append(f"totals calibration not refreshed: {exc}")


def _reason(con, s: AgentSettings, pick: Pick, models: dict[str, DixonColes], llm_client) -> str:
    model = models.get(pick.league)
    if pick.league not in MODELLED:
        return (f"{pick.league_name} sides come from different leagues, which the goal model can't compare, so "
                f"this pick rests on Pinnacle's de-vigged price alone: {pick.p_model:.0%} for "
                f"{pick.selection_label}. At {pick.price:.2f} that is a {pick.ev:+.1%} edge over the sharpest book.")
    if model is None or pick.p_dc is None:
        sharp = f" against {pick.p_sharp:.0%} implied by Pinnacle" if pick.p_sharp is not None else ""
        return (f"At least one side has too few league matches for the goal model, so this pick rests on the "
                f"de-vigged market alone. {pick.selection_label} is rated {pick.p_model:.0%}{sharp}, "
                f"and {pick.price:.2f} beats that by {pick.ev:+.1%}.")
    facts = build_facts(con, pick, model)
    return write_reasoning(facts, s.anthropic_api_key, s.reasoning_model, s.reasoning_language, llm_client)


def _goals_candidates(con, s: AgentSettings, now: datetime, local_today, report: RunReport, refresh: bool,
                      fetch: bool, fd_client, odds_client) -> tuple[list[Pick], dict[str, DixonColes]] | None:
    """The goals strategy's steps 1-5; None when the odds fetch failed (no picks today)."""
    if refresh:
        try:
            _refresh_history(con, s, report, fd_client)
        except Exception as exc:  # noqa: BLE001 - stored history is still usable
            report.errors.append(f"history refresh failed: {exc}")
    report.settled = store.settle(con, now)
    if fetch:
        try:
            keys = _affordable_scores(con, s, now, local_today, report)
            settled, report.live_results = pipeline.fetch_scores(con, s, keys, client=odds_client, now=now)
            report.settled += settled
        except Exception as exc:  # noqa: BLE001 - the history sources will catch up later
            report.errors.append(f"live results unavailable: {exc}")

    report.data_through = {lg: str(d) for lg, d in con.execute(
        "SELECT league, max(match_date) FROM matches GROUP BY 1 ORDER BY 1").fetchall()}
    for lg in LEAGUES.values():
        if lg.source == "market":
            continue
        try:
            pipeline.train(con, s, lg, ml_kind=None)
            report.trained.append(lg.slug)
        except ValueError as exc:
            report.errors.append(f"train {lg.slug}: {exc}")

    if s.calibrate_totals:
        _refresh_calibration(con, s, now, report)

    if fetch:
        try:
            window = (now + timedelta(minutes=s.min_lead_minutes), now + timedelta(hours=s.pick_horizon_hours))
            reports, quota = pipeline.fetch_odds(con, s, list(LEAGUES.values()), client=odds_client,
                                                 window=window)
            report.odds_events = sum(r.events for r in reports)
            report.credits_remaining = quota.remaining
            report.errors += [f"odds {r.league}: {r.error}" for r in reports if r.error]
            report.errors += [f"odds {r.league}: unmatched {', '.join(r.unmatched)}"
                              for r in reports if r.unmatched]
        except Exception as exc:  # noqa: BLE001
            report.errors.append(f"odds fetch failed, no picks today: {exc}")
            return None

    return _candidates(con, s, now, report)


def run_daily(
    settings: AgentSettings,
    now: datetime | None = None,
    dry_run: bool = False,
    refresh: bool = True,
    fetch: bool = True,
    telegram: TelegramClient | None = None,
    fd_client=None,
    odds_client=None,
    llm_client=None,
    force: bool = False,
) -> RunReport:
    s = settings
    now = now or store.utcnow()
    report = RunReport(started_at=now, dry_run=dry_run)
    local_today = now.replace(tzinfo=timezone.utc).astimezone(s.tz).date()
    if not dry_run and telegram is None:
        if not s.telegram_configured:
            raise ValueError("TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID must be set (or use --dry-run)")
        telegram = TelegramClient(s.telegram_bot_token, s.telegram_chat_id)

    with session(s.db_file) as con:
        # Backup runs (and accidental re-runs) stop here once the day's run is done.
        if not dry_run and not force and store.event_done(con, "daily_run", local_today):
            report.skipped = "today's run already completed"
            return report
        if s.strategy == "props":
            if refresh:
                try:
                    _refresh_history(con, s, report, fd_client)  # free; still settles earlier goal picks
                except Exception as exc:  # noqa: BLE001
                    report.errors.append(f"history refresh failed: {exc}")
            report.settled = store.settle(con, now)
            candidates = props_runner.candidates(con, s, now, report, odds_client) if fetch else []
            models: dict[str, DixonColes] = {}
        else:
            found = _goals_candidates(con, s, now, local_today, report, refresh, fetch, fd_client, odds_client)
            if found is None:
                return report
            candidates, models = found
        risk = RiskRules.from_settings(s)
        live = [c for c in candidates if not risk.is_sandboxed(c.league)]
        paper = [c for c in candidates if risk.is_sandboxed(c.league)]
        blocked = store.blocked_fixtures(con)
        sent_today = store.sent_count_on(con, local_today, s.tz)
        report.picks = select(live, now, blocked, sent_today,
                              s.max_daily_picks, s.pick_horizon_hours, s.min_lead_minutes)
        # Sandbox picks get their own daily cap, so they never take a real pick's slot.
        paper_today = store.sent_count_on(con, local_today, s.tz, ("sandbox",))
        report.sandbox = select(paper, now, blocked, paper_today,
                                s.max_daily_picks, s.pick_horizon_hours, s.min_lead_minutes)
        if not dry_run:
            for pick in report.sandbox:
                store.record_sending(con, pick.db_row(), status="sandbox")

        for pick in report.picks:
            pick.reasoning = pick.reasoning or _reason(con, s, pick, models, llm_client)
        test = s.strategy == "props" and s.props_test_mode
        record_line = format_record(store.track_record(con, s.record_markets))
        bankroll = store.current_bankroll(con, s.bankroll, s.bankroll_start, s.tz, s.record_markets)
        total = len(report.picks)
        for i, pick in enumerate(report.picks, start=1):
            text = format_pick(pick, s.tz, i, total, bankroll, test)
            if i == total:
                text += "\n\n" + record_line
            report.messages.append(text)
            if dry_run:
                continue
            store.record_sending(con, pick.db_row())
            try:
                message_id = asyncio.run(telegram.send(text))
            except Exception as exc:  # noqa: BLE001
                store.mark(con, pick.fixture_key, "failed")
                report.errors.append(f"telegram send failed for {pick.home_team} v {pick.away_team}: {exc}")
                continue
            store.mark(con, pick.fixture_key, "sent", message_id)
            report.sent += 1

        combo = props_runner.multiple(report.picks) if s.strategy == "props" and s.props_multiple else None
        if combo and report.sent == len(report.picks):
            text = format_multiple(combo.legs, combo.price, combo.probability, s.tz, bankroll, test)
            report.messages.append(text)
            if not dry_run:
                try:
                    asyncio.run(telegram.send(text))
                    report.notices += 1
                except Exception as exc:  # noqa: BLE001
                    report.errors.append(f"telegram send failed: {exc}")

        if (not report.picks and s.notify_no_picks and sent_today == 0
                and not store.event_done(con, "no_picks_notice", local_today)):
            text = format_no_picks(now, s.tz, report.scanned, report.candidates) + "\n\n" + record_line
            report.messages.append(text)
            if not dry_run:
                try:
                    asyncio.run(telegram.send(text))
                    store.record_event(con, "no_picks_notice", local_today)
                    report.notices += 1
                except Exception as exc:  # noqa: BLE001
                    report.errors.append(f"telegram send failed: {exc}")

        if s.report_weekday == local_today.weekday():
            week_start = local_today - timedelta(days=6)
            if not store.event_done_since(con, "weekly_report", week_start) or dry_run:
                report.report_sent = send_report(con, s, telegram, now, report, dry_run)
                if report.report_sent and not dry_run:
                    store.record_event(con, "weekly_report", local_today)
                    report.notices += 1

        # A failed Telegram send leaves the day open, so a backup run can retry it.
        if not dry_run and not any("telegram" in e for e in report.errors):
            store.record_event(con, "daily_run", local_today, f"sent={report.sent}")
    return report


def send_report(con, s: AgentSettings, telegram: TelegramClient | None, now: datetime,
                report: RunReport | None = None, dry_run: bool = False, days: int = 7,
                title: str = "Weekly report") -> bool:
    """Send the summary message plus the CSV history. Returns True on success."""
    text = format_report(build_report(con, s.tz, days=days, now=now, bankroll=s.bankroll,
                                      bankroll_start=s.bankroll_start, markets=s.record_markets), title)
    if s.strategy == "props":
        text += "\n\n" + props_runner.format_scoreboard(props_runner.scoreboard(con, s.props_model_weight))
    if report is not None:
        report.messages.append(text)
    if dry_run:
        return True
    csv_path = s.resolve(s.db_path).parent / "picks_history.csv"
    rows = export_csv(con, csv_path)
    try:
        asyncio.run(telegram.send(text))
        if rows:
            asyncio.run(telegram.send_document(csv_path, f"Full pick history · {rows} picks"))
        return True
    except Exception as exc:  # noqa: BLE001
        if report is not None:
            report.errors.append(f"telegram report failed: {exc}")
        return False

