"""Corners and cards picks: the statistics strategy (``STRATEGY=props``).

Each run:

1. Refreshes ESPN match statistics (free) and settles earlier props picks
   and priced lines from them.
2. Fits the corners and cards models (:mod:`src.models.props`) per league.
3. Lists upcoming fixtures from The Odds API's free ``/events`` and ranks
   them, at no cost, by how far the model's expected count is from the
   league average.
4. Buys corners and cards odds (``eu,uk``: Pinnacle plus UK books, 4
   credits a match) for as many of the top fixtures as the month's credits
   allow, up to ``PROPS_MATCHES_PER_DAY``.
5. Blends the model with Pinnacle's de-vigged line (``PROPS_MODEL_WEIGHT``)
   and keeps outcomes whose best soft price clears ``PROPS_MIN_EV``.

Every priced line is stored in ``props_quotes`` with our probability next to
Pinnacle's, so once results are in, :func:`scoreboard` says which of the two
predicts better: the evidence on which this strategy stands or falls.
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
from src.data import ingest_espn
from src.data.alias_matcher import AliasMatcher, load_seed
from src.data.database import upsert_df
from src.data.ingest_odds_api import OddsApiClient, last_known_remaining
from src.engine.devig import devig
from src.engine.staking import stake_fraction
from src.models import props

MARKETS = {"alternate_totals_corners": "corners", "alternate_totals_cards": "cards"}
EXCHANGES = ("betfair_ex_uk", "betfair_ex_eu", "betfair_ex_au", "smarkets", "matchbook")
CREDITS_PER_MATCH = 4  # 2 markets x 2 regions
UNITS = {"corners": "corners", "cards": "cards"}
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
    priority: float = 0.0


def _months_days_left(today) -> int:
    return calendar.monthrange(today.year, today.month)[1] - today.day + 1


def matches_affordable(con: duckdb.DuckDBPyConnection, today, wanted: int, floor: int) -> int:
    """How many fixtures' odds today's share of the month's credits pays for."""
    remaining = last_known_remaining(con)
    if remaining is None:
        return wanted
    per_day = (remaining - floor) / _months_days_left(today)
    return max(0, min(wanted, int(per_day // CREDITS_PER_MATCH)))


def settle(con: duckdb.DuckDBPyConnection) -> int:
    """Grade props picks and fill the totals of priced lines from ESPN results."""
    settled = 0
    pending = con.execute(
        "SELECT fixture_key, league, home_team, away_team, commence_time, market, outcome, point, price "
        "FROM sent_picks WHERE status IN ('sent', 'sandbox') AND won IS NULL AND market IN ('corners', 'cards')"
    ).fetchall()
    for key, league, home, away, kick, market, outcome, point, price in pending:
        row = con.execute(
            f"SELECT home_{market} + away_{market} FROM espn_matches WHERE league = ? AND home_team = ? "
            "AND away_team = ? AND kickoff BETWEEN ? AND ?",
            [league, home, away, kick - timedelta(days=1), kick + timedelta(days=1)]).fetchone()
        if row is None or row[0] is None:
            continue
        won = (row[0] > point) == (outcome == "over")
        con.execute("UPDATE sent_picks SET won = ?, profit_units = ? WHERE fixture_key = ?",
                    [won, float(price - 1) if won else -1.0, key])
        settled += 1
    for market in props.TARGETS:
        con.execute(
            f"UPDATE props_quotes q SET total = e.home_{market} + e.away_{market} FROM espn_matches e "
            "WHERE q.total IS NULL AND q.market = ? AND e.league = q.espn_league AND e.home_team = q.home_team "
            "AND e.away_team = q.away_team AND e.kickoff BETWEEN q.kickoff - INTERVAL 1 DAY AND q.kickoff + INTERVAL 1 DAY",
            [market])
    return settled


@dataclass
class Scoreboard:
    lines: int
    matches: int
    loss_model: float | None
    loss_pinnacle: float | None
    loss_blend: float | None


def scoreboard(con: duckdb.DuckDBPyConnection, weight: float) -> Scoreboard:
    """Log loss of our P(over) against Pinnacle's on every graded line."""
    q = con.execute("SELECT * FROM props_quotes WHERE total IS NOT NULL").df()
    if q.empty:
        return Scoreboard(0, 0, None, None, None)
    y = (q["total"] > q["point"]).to_numpy(float)

    def loss(p) -> float:
        p = np.clip(np.asarray(p, float), 1e-6, 1 - 1e-6)
        return float(-np.mean(y * np.log(p) + (1 - y) * np.log(1 - p)))

    blend = weight * q["p_model"] + (1 - weight) * q["p_pinnacle"]
    return Scoreboard(len(q), q["event_id"].nunique(), loss(q["p_model"]), loss(q["p_pinnacle"]), loss(blend))


def _lines(event: dict, soft_books: set[str]) -> dict[tuple[str, float], dict]:
    """(market, line) -> {'pin': {over, under}, 'soft': {outcome: (price, book)}} for half-goal lines."""
    out: dict[tuple[str, float], dict] = {}
    for bk in event.get("bookmakers", []):
        book = bk["key"]
        if book != "pinnacle" and (book in EXCHANGES or book not in soft_books):
            continue
        for mk in bk.get("markets", []):
            target = MARKETS.get(mk["key"])
            if target is None:
                continue
            for oc in mk.get("outcomes", []):
                point, name = oc.get("point"), str(oc.get("name", "")).lower()
                if point is None or float(point) % 1 != 0.5 or name not in ("over", "under") or oc["price"] <= 1:
                    continue
                slot = out.setdefault((target, float(point)), {"pin": {}, "soft": {}})
                if book == "pinnacle":
                    slot["pin"][name] = float(oc["price"])
                elif oc["price"] > slot["soft"].get(name, (0, ""))[0]:
                    slot["soft"][name] = (float(oc["price"]), book)
    return out


def _reason(f: Fixture, target: str, mean: float, base: float, line: float, outcome: str,
            p_model: float, p_pin: float, p: float, price: float, ev: float) -> str:
    unit = UNITS[target]
    side = "above" if mean > base else "below"
    pm, pp = (p_model, p_pin) if outcome == "over" else (1 - p_model, 1 - p_pin)
    return (f"From both sides' recent form the model expects {mean:.1f} {unit}, {side} the league's {base:.1f}, "
            f"and rates {outcome.capitalize()} {line:g} at {pm:.0%} against {pp:.0%} from Pinnacle. "
            f"Blended at {p:.0%}, the price of {price:.2f} is a {ev:+.1%} edge.")


def candidates(con: duckdb.DuckDBPyConnection, s, now: datetime, report, odds_client=None) -> list[Pick]:
    today = now.date()
    try:
        r = ingest_espn.refresh(con, today)
        report.history_rows += r.rows
        report.errors += r.errors or []
    except Exception as exc:  # noqa: BLE001 - stored statistics are still usable
        report.errors.append(f"ESPN refresh failed: {exc}")
    report.settled += settle(con)

    models: dict[tuple[str, str], props.PropsModel] = {}
    for code in ingest_espn.ESPN_SLUGS:
        hist = ingest_espn.load(con, code)
        for target in props.TARGETS:
            try:
                models[(code, target)] = props.fit(hist, target, pd.Timestamp(now))
            except ValueError as exc:
                report.errors.append(f"props model {code} {target}: {exc}")
    report.trained = sorted({c for c, _ in models})

    start, end = now + timedelta(minutes=s.min_lead_minutes), now + timedelta(hours=s.pick_horizon_hours)
    seen = {r[0] for r in con.execute("SELECT DISTINCT event_id FROM props_quotes").fetchall()}
    blocked = store.blocked_fixtures(con)
    picks: list[Pick] = []

    async def run() -> None:
        async with OddsApiClient(s, con, client=odds_client) as api:
            fixtures = []
            for lg in LEAGUES.values():
                if lg.fd_code not in ingest_espn.ESPN_SLUGS:
                    continue
                try:
                    events = await api.events(lg.odds_api_key)
                except Exception as exc:  # noqa: BLE001
                    report.errors.append(f"props events {lg.slug}: {exc}")
                    continue
                fixtures += _map_events(con, lg, events, start, end, report)
            report.scanned = len(fixtures)
            for f in fixtures:
                devs = []
                for target in props.TARGETS:
                    m = models.get((f.league, target))
                    if m and m.can_price(f.home, f.away):
                        devs.append(abs(math.log(m.mean(f.home, f.away) / m.league_mean)))
                f.priority = max(devs) if devs else -1
            todo = [f for f in sorted(fixtures, key=lambda f: -f.priority)
                    if f.priority >= 0 and f.event_id not in seen
                    and store.fixture_key(f.league, f.home, f.away, f.kickoff) not in blocked]
            n = matches_affordable(con, today, s.props_matches_per_day, s.odds_api_min_remaining)
            for f in todo[:n]:
                try:
                    event = await api.event_odds_raw(f.sport_key, f.event_id, ",".join(MARKETS), s.props_regions)
                except Exception as exc:  # noqa: BLE001
                    report.errors.append(f"props odds {f.home} v {f.away}: {exc}")
                    continue
                report.odds_events += 1
                picks.extend(_price(con, s, f, event, models, now))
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


def _price(con, s, f: Fixture, event: dict, models, now: datetime) -> list[Pick]:
    soft = set(s.props_soft_bookmakers)
    quotes, picks = [], []
    for (target, line), slot in _lines(event, soft).items():
        model = models.get((f.league, target))
        pin = slot["pin"]
        if model is None or not model.can_price(f.home, f.away) or not {"over", "under"} <= set(pin):
            continue
        p_pin = float(devig([pin["over"], pin["under"]], s.devig_method)[0])
        p_model = model.p_over(f.home, f.away, line)
        quotes.append({"event_id": f.event_id, "espn_league": f.league, "home_team": f.home, "away_team": f.away,
                       "kickoff": f.kickoff, "market": target, "point": line, "p_model": p_model, "p_pinnacle": p_pin,
                       "best_over": slot["soft"].get("over", (None,))[0],
                       "best_under": slot["soft"].get("under", (None,))[0], "fetched_at": now})
        p_over = s.props_model_weight * p_model + (1 - s.props_model_weight) * p_pin
        for outcome, p in (("over", p_over), ("under", 1 - p_over)):
            if outcome not in slot["soft"]:
                continue
            price, book = slot["soft"][outcome]
            ev = p * price - 1
            if ev < s.props_min_ev or not s.props_min_odds <= price <= s.props_max_odds:
                continue
            mean = model.mean(f.home, f.away)
            picks.append(Pick(
                fixture_key=store.fixture_key(f.league, f.home, f.away, f.kickoff), event_id=f.event_id,
                league=f.league, league_name=f.league_name, home_team=f.home, away_team=f.away,
                commence_time=f.kickoff, market=target, outcome=outcome, point=line, bookmaker=book, price=price,
                p_model=p, p_dc=p_model if outcome == "over" else 1 - p_model,
                p_sharp=p_pin if outcome == "over" else 1 - p_pin, ev=ev,
                stake_pct=stake_fraction(p, price, s.kelly_fraction, s.max_stake_pct),
                reasoning=_reason(f, target, mean, model.league_mean, line, outcome, p_model, p_pin, p, price, ev)))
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


MIN_LINES_FOR_VERDICT = 300


def format_scoreboard(sb: Scoreboard) -> str:
    """The weekly line that says whether the corners/cards model beats Pinnacle."""
    if not sb.lines:
        return "⚖️ <b>Model vs Pinnacle</b>: no corners/cards line graded yet."
    text = (f"⚖️ <b>Model vs Pinnacle</b> on {sb.lines} corners/cards lines ({sb.matches} matches), log loss "
            f"(lower is better): model {sb.loss_model:.4f} · Pinnacle {sb.loss_pinnacle:.4f} · blend {sb.loss_blend:.4f}")
    if sb.lines < MIN_LINES_FOR_VERDICT:
        return text + f"\n<i>Too early: {MIN_LINES_FOR_VERDICT} graded lines needed for a verdict.</i>"
    if sb.loss_blend < sb.loss_pinnacle:
        return text + "\n<i>The blend predicts better than Pinnacle: the edge looks real.</i>"
    return text + "\n<i>Pinnacle predicts better than our blend: the picks have no real edge.</i>"
