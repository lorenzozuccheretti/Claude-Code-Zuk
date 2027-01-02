"""Total cards picks (``STRATEGY=props``): one market, one league.

Each run:

1. Refreshes ESPN match statistics (free) and grades earlier picks and
   priced lines from them.
2. Reads the appointed Serie A referees (:mod:`src.data.referees`) and fits
   the cards model (:mod:`src.models.props`) on all leagues.
3. Lists upcoming fixtures of ``PROPS_LEAGUES`` (Serie A) from The Odds API's free ``/events`` and ranks
   them, at no cost, by how far the model's expected cards are from the
   league average: that is where the model beats the average most. A Serie A
   match without a known referee waits for the next run, as the referee is
   the model's strongest single input there.
4. Buys cards odds (``eu,uk``: Pinnacle plus UK books, 2 credits a match)
   for as many of the top fixtures as the month's credits allow, up to
   ``PROPS_MATCHES_PER_DAY``.
5. Blends the model with Pinnacle's de-vigged line (``PROPS_MODEL_WEIGHT``)
   and keeps outcomes whose best soft price clears ``PROPS_MIN_EV``.

Each run prices every open fixture again, as prices move; one already
picked is left alone. Every priced line is stored in ``props_quotes`` with our probability next to
Pinnacle's, the latest price replacing earlier ones, so once results are in, :func:`scoreboard` says which of the two
predicts better: the evidence on which this strategy stands or falls.

Corners were priced too until January 2027; their open picks still settle.
"""

from __future__ import annotations

import asyncio
import calendar
import math
from dataclasses import dataclass
from datetime import datetime, timedelta

import duckdb
import numpy as np
import pandas as pd

from src.agent import store
from src.agent.selector import Pick
from src.config import LEAGUES
from src.data import ingest_espn, referees
from src.data.alias_matcher import AliasMatcher, load_seed
from src.data.database import upsert_df
from src.data.ingest_odds_api import OddsApiClient, last_known_remaining
from src.engine.devig import devig
from src.engine.staking import stake_fraction
from src.models import props

MARKET_KEY = "alternate_totals_cards"
MARKET = "cards"
SETTLED_MARKETS = ("corners", "cards")
EXCHANGES = ("betfair_ex_uk", "betfair_ex_eu", "betfair_ex_au", "smarkets", "matchbook")
CREDITS_PER_MATCH = 2  # 1 market x 2 regions
# Odds API names that fuzzy matching can't tie to ESPN's.
ESPN_SEED = {
    "Inter Milan": "Internazionale", "Inter": "Internazionale", "1. FC Köln": "FC Cologne", "FC Koln": "FC Cologne",
    "1. FC Koln": "FC Cologne", "Hamburger SV": "Hamburg SV", "FSV Mainz 05": "Mainz", "Mainz 05": "Mainz",
    "Le Havre": "Le Havre AC", "Bournemouth": "AFC Bournemouth", "Wolves": "Wolverhampton Wanderers",
    "Paris SG": "Paris Saint-Germain", "Athletic Bilbao": "Athletic Club", "Deportivo La Coruña": "Deportivo",
    "Union Berlin": "1. FC Union Berlin", "Heidenheim": "1. FC Heidenheim 1846", "Auxerre": "AJ Auxerre",
}


@dataclass
class Fixture:
    event_id: str
    sport_key: str
    league: str  # football-data code
    league_name: str
    kickoff: datetime
    home: str  # ESPN names
    away: str
    referee: str | None = None
    priority: float = -1.0  # below 0: the model cannot price it


def _months_days_left(today) -> int:
    return calendar.monthrange(today.year, today.month)[1] - today.day + 1


def matches_affordable(con: duckdb.DuckDBPyConnection, today, wanted: int, floor: int) -> int:
    """How many fixtures' odds the month's remaining credits allow today.

    Matches cluster at weekends, so the pace is weekly: seven days' share of
    what is left, less what the last six days of this month already spent.
    """
    remaining = last_known_remaining(con)
    if remaining is None:
        return wanted
    days_left = _months_days_left(today)
    spent = con.execute(
        "SELECT coalesce(sum(last_cost), 0) FROM api_usage WHERE CAST(requested_at AS DATE) BETWEEN ? AND ?",
        [max(today - timedelta(days=6), today.replace(day=1)), today]).fetchone()[0]  # credits reset on the 1st
    week = (remaining - floor) * min(7, days_left) / days_left
    budget = min(week - spent, remaining - floor) if days_left > 7 else remaining - floor
    return max(0, min(wanted, int(budget // CREDITS_PER_MATCH)))


def settle(con: duckdb.DuckDBPyConnection) -> int:
    """Grade props picks and priced lines from ESPN results; returns the newly settled picks.

    Already graded ones are checked again, so a corrected ESPN count corrects the record.
    """
    settled = 0
    pending = con.execute(
        "SELECT fixture_key, league, home_team, away_team, commence_time, market, outcome, point, price, won "
        "FROM sent_picks WHERE status IN ('sent', 'sandbox') AND market IN ('corners', 'cards')"
    ).fetchall()
    for key, league, home, away, kick, market, outcome, point, price, before in pending:
        row = con.execute(
            f"SELECT home_{market} + away_{market} FROM espn_matches WHERE league = ? AND home_team = ? "
            "AND away_team = ? AND kickoff BETWEEN ? AND ?",
            [league, home, away, kick - timedelta(days=1), kick + timedelta(days=1)]).fetchone()
        if row is None or row[0] is None:
            continue
        won = (row[0] > point) == (outcome == "over")
        if won == before:
            continue
        con.execute("UPDATE sent_picks SET won = ?, profit_units = ? WHERE fixture_key = ?",
                    [won, float(price - 1) if won else -1.0, key])
        settled += before is None
    for market in SETTLED_MARKETS:
        con.execute(
            f"UPDATE props_quotes q SET total = e.home_{market} + e.away_{market} FROM espn_matches e "
            "WHERE q.market = ? AND e.league = q.espn_league AND e.home_team = q.home_team "
            "AND e.away_team = q.away_team AND e.kickoff BETWEEN q.kickoff - INTERVAL 1 DAY AND q.kickoff + INTERVAL 1 DAY",
            [market])
    return settled


@dataclass
class Scoreboard:
    lines: int
    matches: int
    loss_model: float | None = None
    loss_pinnacle: float | None = None
    loss_blend: float | None = None
    z: float | None = None  # blend's advantage over Pinnacle in standard errors, match by match


def scoreboard(con: duckdb.DuckDBPyConnection, weight: float) -> Scoreboard:
    """Log loss of our P(over cards) against Pinnacle's, on lines the current model priced.

    Lines of one match rise and fall together, so significance is judged on
    each match's average, not on lines as if they were independent.
    """
    q = con.execute("SELECT * FROM props_quotes WHERE total IS NOT NULL AND market = ? AND version = ?",
                    [MARKET, props.VERSION]).df()
    if q.empty:
        return Scoreboard(0, 0)
    y = (q["total"] > q["point"]).astype(float)

    def loss(p: pd.Series) -> pd.Series:
        p = p.clip(1e-6, 1 - 1e-6)
        return -(y * np.log(p) + (1 - y) * np.log(1 - p))

    model, pinnacle = loss(q["p_model"]), loss(q["p_pinnacle"])
    blend = loss(weight * q["p_model"] + (1 - weight) * q["p_pinnacle"])
    edge = (pinnacle - blend).groupby(q["event_id"]).mean()
    spread = float(edge.std()) if len(edge) > 1 else 0.0
    z = float(edge.mean() / (spread / math.sqrt(len(edge)))) if spread > 0 else None
    return Scoreboard(len(q), len(edge), float(model.mean()), float(pinnacle.mean()), float(blend.mean()), z)


def _lines(event: dict, soft_books: set[str]) -> dict[float, dict]:
    """line -> {'pin': {over, under}, 'soft': {outcome: (price, book)}} for half-card lines."""
    out: dict[float, dict] = {}
    for bk in event.get("bookmakers", []):
        book = bk["key"]
        if book != "pinnacle" and (book in EXCHANGES or book not in soft_books):
            continue
        for mk in bk.get("markets", []):
            if mk["key"] != MARKET_KEY:
                continue
            for oc in mk.get("outcomes", []):
                point, name = oc.get("point"), str(oc.get("name", "")).lower()
                if point is None or float(point) % 1 != 0.5 or name not in ("over", "under") or oc["price"] <= 1:
                    continue
                slot = out.setdefault(float(point), {"pin": {}, "soft": {}})
                if book == "pinnacle":
                    slot["pin"][name] = float(oc["price"])
                elif oc["price"] > slot["soft"].get(name, (0, ""))[0]:
                    slot["soft"][name] = (float(oc["price"]), book)
    return out


def _reason(f: Fixture, strictness: float, mean: float, base: float, line: float, outcome: str, p_model: float, p_pin: float,
            p: float, price: float, ev: float) -> str:
    side = "above" if mean > base else "below"
    pm, pp = (p_model, p_pin) if outcome == "over" else (1 - p_model, 1 - p_pin)
    referee = ""
    if f.referee:
        kind = "strict" if strictness > 1.03 else "lenient" if strictness < 0.97 else "average"
        referee = f"Referee {f.referee} is {kind} ({strictness - 1:+.0%} cards). "
    return (f"{referee}From both sides' cards and fouls and how evenly they are matched, the model expects {mean:.1f} cards, "
            f"{side} the league's {base:.1f}, and rates {outcome.capitalize()} {line:g} at {pm:.0%} against {pp:.0%} "
            f"from Pinnacle. Blended at {p:.0%}, the price of {price:.2f} is a {ev:+.1%} edge.")


def candidates(con: duckdb.DuckDBPyConnection, s, now: datetime, report, odds_client=None) -> list[Pick]:
    today = now.date()
    try:
        r = ingest_espn.refresh(con, today)
        report.history_rows += r.rows
        report.errors += r.errors or []
    except Exception as exc:  # noqa: BLE001 - stored statistics are still usable
        report.errors.append(f"ESPN refresh failed: {exc}")
    report.settled += settle(con)
    if "I1" in s.props_leagues:
        try:
            referees.refresh(con, now)
        except Exception as exc:  # noqa: BLE001 - appointments already stored are still usable
            report.errors.append(f"referee appointments: {exc}")

    try:
        model = props.fit(referees.attach(con, ingest_espn.load(con)), pd.Timestamp(now))
    except ValueError as exc:
        report.errors.append(f"cards model: {exc}")
        return []
    report.trained = sorted(model.league_rate)

    start, end = now + timedelta(minutes=s.min_lead_minutes), now + timedelta(hours=s.pick_horizon_hours)
    blocked = store.blocked_fixtures(con)
    picks: list[Pick] = []

    async def run() -> None:
        async with OddsApiClient(s, con, client=odds_client) as api:
            fixtures = []
            for lg in LEAGUES.values():
                if lg.fd_code not in ingest_espn.ESPN_SLUGS or lg.fd_code not in s.props_leagues:
                    continue
                try:
                    events = await api.events(lg.odds_api_key)
                except Exception as exc:  # noqa: BLE001
                    report.errors.append(f"props events {lg.slug}: {exc}")
                    continue
                fixtures += _map_events(con, lg, events, start, end, report)
            report.scanned = len(fixtures)
            for f in fixtures:
                f.referee = referees.appointed(con, f.league, f.home, f.away, f.kickoff)
                if f.league == "I1" and f.referee is None:
                    report.errors.append(f"props {f.home} v {f.away}: referee not known yet, skipped")
                elif model.can_price(f.league, f.home, f.away):
                    f.priority = abs(math.log(model.mean(f.league, f.home, f.away, f.referee) / model.league_mean(f.league)))
            todo = [f for f in sorted(fixtures, key=lambda f: -f.priority)
                    if f.priority >= 0
                    and store.fixture_key(f.league, f.home, f.away, f.kickoff) not in blocked]
            n = matches_affordable(con, today, s.props_matches_per_day, s.odds_api_min_remaining)
            for f in todo[:n]:
                try:
                    event = await api.event_odds_raw(f.sport_key, f.event_id, MARKET_KEY, s.props_regions)
                except Exception as exc:  # noqa: BLE001
                    report.errors.append(f"props odds {f.home} v {f.away}: {exc}")
                    continue
                report.odds_events += 1
                picks.extend(_price(con, s, f, event, model, now, report))
            report.credits_remaining = api.quota.remaining

    asyncio.run(run())
    report.candidates = len(picks)
    return picks


def _map_events(con, lg, events: list[dict], start: datetime, end: datetime, report) -> list[Fixture]:
    names = [r[0] for r in con.execute(
        "SELECT home_team FROM espn_matches WHERE league = ? AND kickoff > ? UNION "
        "SELECT away_team FROM espn_matches WHERE league = ? AND kickoff > ?",
        [lg.fd_code, start - timedelta(days=400), lg.fd_code, start - timedelta(days=400)]).fetchall()]
    if not names:
        return []
    matcher = AliasMatcher(con, f"espn:{lg.fd_code}", names, seed={**load_seed(), **ESPN_SEED})
    out = []
    for ev in events:
        kick = pd.Timestamp(ev["commence_time"])
        kick = (kick.tz_convert("UTC").tz_localize(None) if kick.tzinfo else kick).to_pydatetime()
        if not start <= kick <= end:
            continue
        resolved = matcher.match_many([ev["home_team"], ev["away_team"]])
        home, away = resolved[ev["home_team"]].canonical_name, resolved[ev["away_team"]].canonical_name
        if home and away:
            out.append(Fixture(ev["id"], lg.odds_api_key, lg.fd_code, lg.name, kick, home, away))
        else:
            report.errors.append(f"props {lg.slug}: no ESPN name for {ev['home_team']} v {ev['away_team']}")
    return out


def _price(con, s, f: Fixture, event: dict, model: props.CardsModel, now: datetime, report) -> list[Pick]:
    quotes, picks, best = [], [], None
    mean, base = model.mean(f.league, f.home, f.away, f.referee), model.league_mean(f.league)
    for line, slot in _lines(event, set(s.props_soft_bookmakers)).items():
        pin = slot["pin"]
        if not {"over", "under"} <= set(pin):
            continue
        p_pin = float(devig([pin["over"], pin["under"]], s.devig_method)[0])
        p_model = model.p_over(f.league, f.home, f.away, line, f.referee)
        quotes.append({"event_id": f.event_id, "espn_league": f.league, "home_team": f.home, "away_team": f.away,
                       "kickoff": f.kickoff, "market": MARKET, "point": line, "p_model": p_model, "p_pinnacle": p_pin,
                       "best_over": slot["soft"].get("over", (None,))[0],
                       "best_under": slot["soft"].get("under", (None,))[0], "fetched_at": now,
                       "version": props.VERSION})
        p_over = s.props_model_weight * p_model + (1 - s.props_model_weight) * p_pin
        for outcome, p in (("over", p_over), ("under", 1 - p_over)):
            if outcome not in slot["soft"]:
                continue
            price, book = slot["soft"][outcome]
            ev = p * price - 1
            if s.props_min_odds <= price <= s.props_max_odds and (best is None or ev > best[0]):
                best = (ev, f"{outcome} {line:g} @ {price:.2f} ({book}), model {p_model if outcome == 'over' else 1 - p_model:.0%}, "
                            f"Pinnacle {p_pin if outcome == 'over' else 1 - p_pin:.0%}, EV {ev:+.1%}")
            if ev < s.props_min_ev or not s.props_min_odds <= price <= s.props_max_odds:
                continue
            picks.append(Pick(
                fixture_key=store.fixture_key(f.league, f.home, f.away, f.kickoff), event_id=f.event_id,
                league=f.league, league_name=f.league_name, home_team=f.home, away_team=f.away,
                commence_time=f.kickoff, market=MARKET, outcome=outcome, point=line, bookmaker=book, price=price,
                p_model=p, p_dc=p_model if outcome == "over" else 1 - p_model,
                p_sharp=p_pin if outcome == "over" else 1 - p_pin, ev=ev,
                stake_pct=stake_fraction(p, price, s.kelly_fraction, s.max_stake_pct),
                reasoning=_reason(f, model.referees.get(f.referee, 1.0), mean, base, line, outcome, p_model, p_pin, p, price, ev)))
    report.notes.append(f"{f.home} v {f.away}: {mean:.1f} cards expected, {len(quotes)} lines; "
                        + (f"best {best[1]}" if best else "no usable price"))
    if quotes:
        upsert_df(con, "props_quotes", pd.DataFrame(quotes))
    return picks


@dataclass
class Multiple:
    legs: list[Pick]
    price: float
    probability: float

    @property
    def ev(self) -> float:
        return self.probability * self.price - 1


def multiple(picks: list[Pick]) -> Multiple | None:
    """The day's picks combined (different matches, so independent): only when every leg is +EV."""
    if len(picks) < 2 or len({p.fixture_key for p in picks}) < len(picks) or any(p.ev <= 0 for p in picks):
        return None
    return Multiple(picks, float(np.prod([p.price for p in picks])), float(np.prod([p.p_model for p in picks])))


MIN_MATCHES_FOR_VERDICT = 100


def format_scoreboard(sb: Scoreboard) -> str:
    """The weekly line that says whether the cards model beats Pinnacle."""
    if not sb.lines:
        return "⚖️ <b>Cards model vs Pinnacle</b>: no line from the current model graded yet."
    text = (f"⚖️ <b>Cards model vs Pinnacle</b> on {sb.matches} matches ({sb.lines} lines), log loss "
            f"(lower is better): model {sb.loss_model:.4f} · Pinnacle {sb.loss_pinnacle:.4f} · blend {sb.loss_blend:.4f}")
    if sb.matches < MIN_MATCHES_FOR_VERDICT:
        return text + f"\n<i>Too early: {sb.matches}/{MIN_MATCHES_FOR_VERDICT} matches needed for a verdict.</i>"
    z = sb.z or 0.0
    if z >= 2:
        return text + f"\n<i>The blend beats Pinnacle by more than luck explains (z {z:+.1f}): the edge looks real.</i>"
    if z <= 0:
        return text + f"\n<i>Pinnacle predicts at least as well (z {z:+.1f}): the picks have no proven edge.</i>"
    return text + f"\n<i>The blend is ahead, but it could still be luck (z {z:+.1f}, 2 needed).</i>"
