"""Total cards strategy: ESPN ingest, model, pricing, picks, settlement, head-to-head."""

from datetime import date, datetime, timedelta

import httpx
import numpy as np
import pandas as pd
import pytest
import respx

from src.agent import props_runner, store
from src.agent.report import build_report, format_report
from src.agent.runner import run_daily
from src.agent.settings import AgentSettings
from src.data import ingest_espn, referees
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
                         "home_goals": float(rng.poisson(1.5)), "away_goals": float(rng.poisson(1.2)), "staff_cards": 0.0, "count_rule": ingest_espn.COUNT_RULE,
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
        "details": [{"team": {"id": "10"}, "yellowCard": True, "athletesInvolved": [{"id": "1"}]},
                    {"team": {"id": "20"}, "yellowCard": True, "athletesInvolved": [{"id": "2"}]},
                    {"team": {"id": "20"}, "yellowCard": True, "athletesInvolved": [{"id": "2"}]},  # second yellow: ignored
                    {"team": {"id": "20"}, "redCard": True, "athletesInvolved": [{"id": "2"}]},
                    {"team": {"id": "10"}, "redCard": True},  # a coach: no player, not counted
                    {"team": {"id": "20"}, "scoringPlay": True}]}]}
    live = {"id": "2", "date": "2026-12-14T19:45Z", "competitions": [{"status": {"type": {"completed": False}}, "competitors": []}]}
    df = ingest_espn.parse_scoreboard({"events": [done, live]}, "I1")
    assert len(df) == 1
    r = df.iloc[0]
    assert (r.home_team, r.away_team, r.home_corners, r.away_corners) == ("Lazio", "AS Roma", 2, 13)
    assert (r.home_cards, r.away_cards, r.home_fouls, r.home_poss) == (1, 3, 12, 55.5)  # yellow 1 + red 2
    assert r.staff_cards == 1
    assert r.kickoff == pd.Timestamp("2026-12-13 19:45")


def test_missing_months_refetches_only_gaps_and_the_last_two(con):
    upsert_df(con, "espn_matches", espn_history().query("kickoff >= '2025-09-01'").head(5))
    months = ingest_espn.missing_months(con, "I1", date(2026, 12, 20))
    assert months[0] == "202308" and "202606" not in months and months[-2:] == ["202611", "202612"]
    assert "202509" not in months  # already have it
    con.execute("UPDATE espn_matches SET count_rule = NULL WHERE event_id = (SELECT min(event_id) FROM espn_matches)")
    assert "202509" in ingest_espn.missing_months(con, "I1", date(2026, 12, 20))  # holds an old-count row


def test_model_learns_team_rates_and_match_balance():
    hist = espn_history()
    m = props.fit(hist, pd.Timestamp(NOW))
    rates = pd.concat([hist.groupby("home_team")["home_cards"].mean(), hist.groupby("away_team")["away_cards"].mean()],
                      axis=1).sum(axis=1).sort_values()
    low, high = rates.index[:2], rates.index[-2:]
    assert m.mean("I1", *high) > m.mean("I1", *low)
    assert 0 < m.p_over("I1", *high, 5.5) < m.p_over("I1", *high, 3.5) < 1
    total = (hist["home_cards"] + hist["away_cards"]).mean()
    assert m.league_mean("I1") == pytest.approx(total, rel=0.05)
    assert not m.can_price("I1", "Inter", "Nowhere") and not m.can_price("E0", "Inter", "Lazio")
    with pytest.raises(ValueError):
        props.fit(hist.head(50), pd.Timestamp(NOW))


def test_referee_scales_the_expected_cards():
    hist = espn_history()
    hist["referee"] = np.where(np.arange(len(hist)) % 2, "Strict", "Lenient")
    strict = hist["referee"] == "Strict"
    hist.loc[strict, ["home_cards", "away_cards"]] += 1
    m = props.fit(hist, pd.Timestamp(NOW))
    assert m.referees["Strict"] > 1.1 > 0.9 > m.referees["Lenient"]
    plain = m.mean("I1", "Inter", "Lazio")
    assert m.mean("I1", "Inter", "Lazio", "Strict") == pytest.approx(plain * m.referees["Strict"])
    assert m.mean("I1", "Inter", "Lazio", "Never seen") == plain


def test_fit_ignores_matches_from_as_of_on():
    hist = espn_history()
    cut = pd.Timestamp(NOW) - pd.Timedelta(days=60)
    full, trimmed = props.fit(hist, cut), props.fit(hist[hist["kickoff"] < cut], cut)
    assert np.allclose(full.params, trimmed.params) and full.form == trimmed.form and full.elo == trimmed.elo


def test_elo_balance_is_pre_match():
    hist = pd.DataFrame({"home_team": ["A", "A"], "away_team": ["B", "B"], "home_goals": [3.0, 0.0], "away_goals": [0.0, 1.0]})
    balance, final = props.elo_ratings(hist)
    assert 0 < balance[0] < balance[1]  # the first win counts only from the second match on
    assert final["A"] + final["B"] == pytest.approx(3000)


def test_lines_keep_pinnacle_and_listed_soft_books_on_half_lines():
    event = {"bookmakers": [
        {"key": "pinnacle", "markets": [{"key": "alternate_totals_cards", "outcomes": [
            {"name": "Over", "price": 2.0, "point": 3.5}, {"name": "Under", "price": 1.85, "point": 3.5},
            {"name": "Over", "price": 1.8, "point": 3.0}]}]},
        {"key": "paddypower", "markets": [{"key": "alternate_totals_corners", "outcomes": [
            {"name": "Over", "price": 2.9, "point": 9.5}]}, {"key": "alternate_totals_cards", "outcomes": [
            {"name": "Over", "price": 2.1, "point": 3.5}]}]},
        {"key": "betfair_ex_uk", "markets": [{"key": "alternate_totals_cards", "outcomes": [
            {"name": "Over", "price": 2.5, "point": 3.5}]}]},
        {"key": "onexbet", "markets": [{"key": "alternate_totals_cards", "outcomes": [
            {"name": "Over", "price": 2.6, "point": 3.5}]}]}]}
    lines = props_runner._lines(event, {"paddypower"})
    assert set(lines) == {3.5}
    assert lines[3.5] == {"pin": {"over": 2.0, "under": 1.85}, "soft": {"over": (2.1, "paddypower")}}


def test_budget_covers_a_full_round_but_paces_the_week(con, monkeypatch):
    monkeypatch.setattr(props_runner, "last_known_remaining", lambda _: 488)
    day = date(2027, 1, 2)  # 30 days left: a week's share is 109 credits, 54 matches
    assert props_runner.matches_affordable(con, day, 10, 20) == 10
    con.execute("INSERT INTO api_usage VALUES (?, 'x', 200, 12, 488, 100)", [datetime(2027, 1, 1)])
    con.execute("INSERT INTO api_usage VALUES (?, 'x', 200, 12, 20, 300)", [datetime(2026, 12, 30)])  # before the reset
    assert props_runner.matches_affordable(con, day, 10, 20) == 4  # the week's share is nearly spent
    assert props_runner.matches_affordable(con, date(2027, 1, 9), 10, 20) == 10  # a new week
    monkeypatch.setattr(props_runner, "last_known_remaining", lambda _: 25)
    assert props_runner.matches_affordable(con, date(2027, 1, 30), 10, 20) == 2  # never below the floor
    monkeypatch.setattr(props_runner, "last_known_remaining", lambda _: None)
    assert props_runner.matches_affordable(con, day, 3, 20) == 3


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
    def book(key, over, under):
        return {"key": key, "markets": [{"key": "alternate_totals_cards", "outcomes": [
            {"name": "Over", "price": over, "point": 3.5}, {"name": "Under", "price": under, "point": 3.5}]}]}
    return {"id": "ev1", "sport_key": "soccer_italy_serie_a", "commence_time": kick, "home_team": "Inter Milan",
            "away_team": "AC Milan", "bookmakers": [book("pinnacle", 1.95, 1.90), book("paddypower", 2.45, 1.60)]}


REFEREE_POST = ("<h3>Inter &#8211; Milan: arbitra Maresca</h3><p>Domenica 20/12 · ore 19:41</p>"
                "<ul><li><strong>Arbitro:</strong> MARESCA (Napoli)</li><li><strong>VAR:</strong> ABISSO (Palermo)</li></ul>"
                "<h3>Le altre</h3><p>nessuna partita</p>")


def add_old_picks(con):
    """A lost goals pick and an open corners pick from the retired strategies."""
    for key, market, home in (("g", "totals", "Torino"), ("c", "corners", "Genoa")):
        store.record_sending(con, dict(
            fixture_key=key, event_id=key, league="I1", home_team=home, away_team="Lecce", commence_time=NOW - timedelta(days=3),
            market=market, outcome="over", point=2.5, bookmaker="x", price=2.0, p_model=0.5, p_dc=0.5, p_sharp=0.5, ev=0.04,
            stake_pct=0.01, reasoning=""))
        store.mark(con, key, "sent")
    con.execute("UPDATE sent_picks SET won = false, profit_units = -1 WHERE fixture_key = 'g'")


@respx.mock
def test_cards_run_prices_sends_and_settles(props_settings, monkeypatch):
    monkeypatch.setattr(ingest_espn, "HISTORY_START", date(2026, 11, 1))  # no long backfill to mock
    con = connect(props_settings.db_file)
    add_old_picks(con)
    upsert_df(con, "espn_matches", pd.DataFrame([{
        "event_id": "gl", "league": "I1", "kickoff": NOW - timedelta(days=3), "home_team": "Genoa", "away_team": "Lecce",
        "home_corners": 6.0, "away_corners": 4.0}]))
    con.close()
    respx.get(url__regex=r"https://site\.api\.espn\.com/.*").mock(return_value=httpx.Response(200, json={"events": []}))
    posts = respx.get(referees.FEED).mock(return_value=httpx.Response(200, json=[]))
    kick = (NOW + timedelta(hours=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
    respx.get(url__regex=rf"{API}/sports/[a-z_]+/events$").mock(return_value=httpx.Response(200, json=[], headers=QUOTA))
    respx.get(f"{API}/sports/soccer_italy_serie_a/events").mock(return_value=httpx.Response(200, headers=QUOTA, json=[
        {k: v for k, v in odds_event(kick).items() if k != "bookmakers"}]))
    odds = respx.get(f"{API}/sports/soccer_italy_serie_a/events/ev1/odds").mock(
        return_value=httpx.Response(200, json=odds_event(kick), headers=QUOTA))
    tg = respx.post("https://api.telegram.org/botT/sendMessage").mock(
        return_value=httpx.Response(200, json={"ok": True, "result": {"message_id": 7}}))

    # No referee appointed yet: nothing is bought, and the run says why.
    waiting = run_daily(props_settings, now=NOW - timedelta(hours=1), refresh=False, dry_run=True)
    assert waiting.settled == 1  # the old corners pick still settles
    assert odds.call_count == 0 and any("referee not known" in e for e in waiting.errors)

    posts.mock(return_value=httpx.Response(200, json=[{
        "id": 1, "date": "2026-12-17T11:00:00", "title": {"rendered": "Designazioni Serie A &#8211; 16ª giornata"},
        "content": {"rendered": REFEREE_POST}}]))
    # An open fixture is priced again by every run, as prices move: no value at first, then a pick.
    dull = odds_event(kick)
    dull["bookmakers"][1]["markets"][0]["outcomes"][0]["price"] = 1.80
    odds.mock(return_value=httpx.Response(200, json=dull, headers=QUOTA))
    assert run_daily(props_settings, now=NOW - timedelta(minutes=30), refresh=False).picks == []
    odds.mock(return_value=httpx.Response(200, json=odds_event(kick), headers=QUOTA))
    con = connect(props_settings.db_file)
    con.execute("DELETE FROM agent_events")
    con.close()

    r = run_daily(props_settings, now=NOW, refresh=False)
    params = odds.calls.last.request.url.params
    assert odds.call_count == 2 and (params["regions"], params["markets"]) == ("eu,uk", "alternate_totals_cards")
    assert r.scanned == 1 and r.odds_events == 1
    assert len(r.notes) == 1 and "best over 3.5 @ 2.45 (paddypower)" in r.notes[0]
    (p,) = r.picks
    assert (p.market, p.outcome, p.point, p.bookmaker, p.price) == ("cards", "over", 3.5, "paddypower", 2.45)
    assert p.home_team == "Inter" and p.selection_label == "Over 3.5 cards" and p.ev >= 0.05
    assert "TEST · Value Pick" in r.messages[0] and "Pinnacle" in p.reasoning and "Referee Fabio Maresca" in p.reasoning and tg.call_count == 1
    assert "0 picks sent" in r.messages[0]  # old goals and corners picks are not in this record
    con = connect(props_settings.db_file)
    assert con.execute("SELECT market, point, version FROM props_quotes").fetchall() == [("cards", 3.5, props.VERSION)]
    con.close()
    # A fixture already picked is not bought again.
    run_daily(props_settings, now=NOW + timedelta(hours=1), refresh=False, force=True)
    assert odds.call_count == 2

    # Result in: the pick and its line are graded, and a later ESPN correction is followed.
    con = connect(props_settings.db_file)
    result = {"event_id": "real", "league": "I1", "kickoff": NOW + timedelta(hours=10), "home_team": "Inter",
              "away_team": "AC Milan", "home_cards": 1.0, "away_cards": 3.0, "count_rule": ingest_espn.COUNT_RULE}
    upsert_df(con, "espn_matches", pd.DataFrame([result]))
    assert props_runner.settle(con) == 1
    grade = "SELECT won, profit_units FROM sent_picks WHERE market = 'cards'"
    assert con.execute(grade).fetchone() == (True, pytest.approx(1.45))
    upsert_df(con, "espn_matches", pd.DataFrame([{**result, "away_cards": 2.0}]))
    assert props_runner.settle(con) == 0  # corrected, not newly settled
    assert con.execute(grade).fetchone() == (False, pytest.approx(-1.0))
    sb = props_runner.scoreboard(con, 0.5)
    assert (sb.lines, sb.matches) == (1, 1) and sb.loss_pinnacle is not None
    assert "1/100 matches" in props_runner.format_scoreboard(sb)
    assert store.settle(con, NOW + timedelta(days=2)) == 0  # the goals settlement leaves props alone

    text = format_report(build_report(con, props_settings.tz, now=NOW + timedelta(days=1), markets=("cards",)))
    assert "<b>All time:</b> 1 picks · 0/1 won" in text and "Archive" in text and "2 picks · 1/2 won" in text
    con.close()


def quote(event, point, p_model, p_pinnacle, total, version=props.VERSION):
    return {"event_id": event, "espn_league": "I1", "home_team": "A", "away_team": "B", "kickoff": NOW, "market": "cards",
            "point": point, "p_model": p_model, "p_pinnacle": p_pinnacle, "fetched_at": NOW, "total": total, "version": version}


def test_scoreboard_judges_matches_and_only_the_current_model(con):
    rng = np.random.default_rng(0)
    rows = [quote("old", 3.5, 0.01, 0.9, 9.0, version=None)]
    for i in range(120):
        p = rng.uniform(0.3, 0.7)
        total = 5.0 if rng.uniform() < p else 2.0
        rows += [quote(f"m{i}", line, p, 0.5, total) for line in (3.5, 4.5)]
    upsert_df(con, "props_quotes", pd.DataFrame(rows))
    sb = props_runner.scoreboard(con, 0.5)
    assert (sb.lines, sb.matches) == (240, 120) and sb.loss_model < sb.loss_pinnacle
    verdict = props_runner.Scoreboard
    assert "edge looks real" in props_runner.format_scoreboard(verdict(300, 100, .6, .62, .61, 2.3))
    assert "could still be luck" in props_runner.format_scoreboard(verdict(300, 100, .6, .62, .61, 1.1))
    assert "no proven edge" in props_runner.format_scoreboard(verdict(300, 100, .63, .62, .625, -0.5))
