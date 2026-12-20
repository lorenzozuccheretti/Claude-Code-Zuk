"""Corners and cards strategy: ESPN ingest, model, pricing, picks, settlement, head-to-head."""

from datetime import date, datetime, timedelta

import httpx
import numpy as np
import pandas as pd
import pytest
import respx

from src.agent import props_runner, store
from src.agent.runner import run_daily
from src.agent.settings import AgentSettings
from src.data import ingest_espn
from src.data.database import connect, init_schema, upsert_df
from src.models import props

API = "https://api.the-odds-api.com/v4"
QUOTA = {"x-requests-used": "10", "x-requests-remaining": "400", "x-requests-last": "4"}
NOW = datetime(2026, 12, 20, 8, 41)
TEAMS = ["Inter", "AC Milan", "Napoli", "Juventus", "AS Roma", "Lazio", "Atalanta", "Bologna", "Torino", "Genoa",
         "Udinese", "Lecce", "Como", "Parma", "Cagliari", "Verona", "Empoli", "Monza", "Sassuolo", "Pisa"]


def espn_history(seed=1, end=NOW) -> pd.DataFrame:
    """Two seasons of a 20-team league with team-dependent corner and card rates."""
    rng = np.random.default_rng(seed)
    corner_rate = dict(zip(TEAMS, rng.uniform(3.5, 6.5, len(TEAMS))))
    card_rate = dict(zip(TEAMS, rng.uniform(1.4, 2.6, len(TEAMS))))
    rows, day, i = [], end - timedelta(days=700), 0
    while day < end - timedelta(days=1):
        order = rng.permutation(TEAMS)
        for h, a in zip(order[::2], order[1::2]):
            rows.append({"event_id": f"x{i}", "league": "I1", "kickoff": day, "home_team": h, "away_team": a,
                         "home_goals": 1.0, "away_goals": 1.0,
                         "home_corners": float(rng.poisson(corner_rate[h] * 1.1)), "away_corners": float(rng.poisson(corner_rate[a])),
                         "home_cards": float(rng.poisson(card_rate[h])), "away_cards": float(rng.poisson(card_rate[a] * 1.1)),
                         "home_fouls": float(rng.poisson(11 + 2 * card_rate[h])), "away_fouls": float(rng.poisson(11 + 2 * card_rate[a])),
                         "home_shots": float(rng.poisson(2.5 * corner_rate[h])), "away_shots": float(rng.poisson(2.5 * corner_rate[a])),
                         "home_sot": 4.0, "away_sot": 4.0, "home_poss": 50.0 + rng.normal(0, 5), "away_poss": 50.0})
            i += 1
        day += timedelta(days=4)
    return pd.DataFrame(rows)


def test_parse_scoreboard_reads_stats_and_cards():
    def team(tid, name, side, score, corners):
        return {"homeAway": side, "score": score, "team": {"id": tid, "displayName": name},
                "statistics": [{"name": "wonCorners", "displayValue": corners}, {"name": "foulsCommitted", "displayValue": "12"},
                               {"name": "totalShots", "displayValue": "14"}, {"name": "possessionPct", "displayValue": "55.5"}]}
    done = {"id": "1", "date": "2026-12-13T19:45Z", "competitions": [{
        "status": {"type": {"completed": True}},
        "competitors": [team("10", "Lazio", "home", "0", "2"), team("20", "AS Roma", "away", "1", "13")],
        "details": [{"team": {"id": "10"}, "yellowCard": True}, {"team": {"id": "20"}, "yellowCard": True},
                    {"team": {"id": "20"}, "redCard": True}, {"team": {"id": "20"}, "scoringPlay": True}]}]}
    live = {"id": "2", "date": "2026-12-14T19:45Z", "competitions": [{"status": {"type": {"completed": False}}, "competitors": []}]}
    df = ingest_espn.parse_scoreboard({"events": [done, live]}, "I1")
    assert len(df) == 1
    r = df.iloc[0]
    assert (r.home_team, r.away_team, r.home_corners, r.away_corners) == ("Lazio", "AS Roma", 2, 13)
    assert (r.home_cards, r.away_cards, r.home_fouls, r.home_poss) == (1, 2, 12, 55.5)
    assert r.kickoff == pd.Timestamp("2026-12-13 19:45")


def test_missing_months_refetches_only_gaps_and_the_last_two(con):
    upsert_df(con, "espn_matches", espn_history().query("kickoff >= '2025-09-01'").head(5))
    months = ingest_espn.missing_months(con, "I1", date(2026, 12, 20))
    assert months[0] == "202308" and "202606" not in months and months[-2:] == ["202611", "202612"]
    assert "202509" not in months  # already have it


def test_model_learns_team_rates():
    hist = espn_history()
    m = props.fit(hist, "corners", pd.Timestamp(NOW))
    by_rate = hist.groupby("home_team")["home_corners"].mean().sort_values()
    low, high = by_rate.index[0], by_rate.index[-1]
    assert m.mean(high, low) > m.mean(low, high)
    assert 0 < m.p_over(high, low, 11.5) < m.p_over(high, low, 8.5) < 1
    with pytest.raises(ValueError):
        props.fit(hist.head(50), "cards", pd.Timestamp(NOW))


def test_lines_keep_pinnacle_and_listed_soft_books_on_half_lines():
    event = {"bookmakers": [
        {"key": "pinnacle", "markets": [{"key": "alternate_totals_corners", "outcomes": [
            {"name": "Over", "price": 2.0, "point": 9.5}, {"name": "Under", "price": 1.85, "point": 9.5},
            {"name": "Over", "price": 1.8, "point": 9.0}]}]},
        {"key": "paddypower", "markets": [{"key": "alternate_totals_corners", "outcomes": [
            {"name": "Over", "price": 2.1, "point": 9.5}]}]},
        {"key": "betfair_ex_uk", "markets": [{"key": "alternate_totals_corners", "outcomes": [
            {"name": "Over", "price": 2.5, "point": 9.5}]}]},
        {"key": "onexbet", "markets": [{"key": "alternate_totals_corners", "outcomes": [
            {"name": "Over", "price": 2.6, "point": 9.5}]}]}]}
    lines = props_runner._lines(event, {"paddypower"})
    assert set(lines) == {("corners", 9.5)}
    assert lines[("corners", 9.5)] == {"pin": {"over": 2.0, "under": 1.85}, "soft": {"over": (2.1, "paddypower")}}


def test_budget_paces_fixtures_through_the_month(con):
    con.execute("INSERT INTO api_usage VALUES (?, 'x', 200, 0, 100, 4)", [datetime.now()])
    today = datetime.now().date()
    import calendar
    left = calendar.monthrange(today.year, today.month)[1] - today.day + 1
    assert props_runner.matches_affordable(con, today, 3, 20) == min(3, int((100 - 20) / left // 4))
    assert props_runner.matches_affordable(con, today, 0, 20) == 0


def test_multiple_needs_two_positive_legs_on_different_matches():
    from tests.test_agent_telegram import pick
    a = pick(fixture_key="a", price=1.5, p_model=0.7, ev=0.05)
    b = pick(fixture_key="b", price=1.6, p_model=0.66, ev=0.056)
    combo = props_runner.multiple([a, b])
    assert combo.price == pytest.approx(2.4) and combo.probability == pytest.approx(0.462)
    assert combo.ev == pytest.approx(0.462 * 2.4 - 1)
    assert props_runner.multiple([a]) is None and props_runner.multiple([a, pick(fixture_key="a", ev=0.05)]) is None


@pytest.fixture
def props_settings(tmp_path):
    db = tmp_path / "props.duckdb"
    con = connect(db)
    init_schema(con)
    upsert_df(con, "espn_matches", espn_history())
    con.close()
    return AgentSettings(_env_file=None, db_path=db, aliases_json=tmp_path / "a.json", odds_api_key="k",
                         telegram_bot_token="T", telegram_chat_id="1", timezone="Europe/Rome", report_weekday=-1,
                         strategy="props", props_matches_per_day=1, notify_no_picks=False)


def odds_event(kick):
    def book(key, over, under, cards_over, cards_under):
        return {"key": key, "markets": [
            {"key": "alternate_totals_corners", "outcomes": [{"name": "Over", "price": over, "point": 9.5},
                                                             {"name": "Under", "price": under, "point": 9.5}]},
            {"key": "alternate_totals_cards", "outcomes": [{"name": "Over", "price": cards_over, "point": 3.5},
                                                           {"name": "Under", "price": cards_under, "point": 3.5}]}]}
    return {"id": "ev1", "sport_key": "soccer_italy_serie_a", "commence_time": kick, "home_team": "Inter Milan",
            "away_team": "AC Milan", "bookmakers": [book("pinnacle", 1.95, 1.90, 2.0, 1.85),
                                                    book("paddypower", 2.40, 1.70, 1.95, 1.80)]}


@respx.mock
def test_props_run_prices_sends_and_settles(props_settings):
    respx.get(url__regex=r"https://site\.api\.espn\.com/.*").mock(return_value=httpx.Response(200, json={"events": []}))
    kick = (NOW + timedelta(hours=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
    respx.get(url__regex=rf"{API}/sports/[a-z_]+/events$").mock(return_value=httpx.Response(200, json=[], headers=QUOTA))
    respx.get(f"{API}/sports/soccer_italy_serie_a/events").mock(return_value=httpx.Response(200, headers=QUOTA, json=[
        {k: v for k, v in odds_event(kick).items() if k != "bookmakers"}]))
    odds = respx.get(f"{API}/sports/soccer_italy_serie_a/events/ev1/odds").mock(
        return_value=httpx.Response(200, json=odds_event(kick), headers=QUOTA))
    tg = respx.post("https://api.telegram.org/botT/sendMessage").mock(
        return_value=httpx.Response(200, json={"ok": True, "result": {"message_id": 7}}))

    r = run_daily(props_settings, now=NOW, refresh=False)
    assert odds.call_count == 1 and odds.calls[0].request.url.params["regions"] == "eu,uk"
    assert r.scanned == 1 and r.odds_events == 1
    (p,) = r.picks
    assert (p.market, p.outcome, p.point, p.bookmaker, p.price) == ("corners", "over", 9.5, "paddypower", 2.40)
    assert p.home_team == "Inter" and p.selection_label == "Over 9.5 corners"
    assert "TEST · Value Pick" in r.messages[0] and "Pinnacle" in p.reasoning and tg.call_count == 1
    con = connect(props_settings.db_file)
    quotes = con.execute("SELECT market, point, p_model, p_pinnacle FROM props_quotes ORDER BY market").fetchall()
    assert [q[:2] for q in quotes] == [("cards", 3.5), ("corners", 9.5)]
    # The same fixture is never bought twice.
    con.close()
    run_daily(props_settings, now=NOW + timedelta(hours=1), refresh=False, force=True)
    assert odds.call_count == 1

    # Result in: the pick and both lines are graded from ESPN, and the scoreboard counts them.
    con = connect(props_settings.db_file)
    upsert_df(con, "espn_matches", pd.DataFrame([{
        "event_id": "real", "league": "I1", "kickoff": NOW + timedelta(hours=10), "home_team": "Inter",
        "away_team": "AC Milan", "home_corners": 7.0, "away_corners": 4.0, "home_cards": 1.0, "away_cards": 2.0}]))
    assert props_runner.settle(con) == 1
    assert con.execute("SELECT won, profit_units FROM sent_picks").fetchone() == (True, pytest.approx(1.4))
    sb = props_runner.scoreboard(con, 0.5)
    assert (sb.lines, sb.matches) == (2, 1) and sb.loss_pinnacle is not None
    assert "Too early" in props_runner.format_scoreboard(sb)
    assert store.settle(con, NOW + timedelta(days=2)) == 0  # the goals settlement leaves props alone
    con.close()
