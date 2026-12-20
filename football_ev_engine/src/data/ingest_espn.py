"""Per-match team statistics from ESPN's public scoreboard (free, no key).

One request returns a league's whole month: corners, fouls, shots, shots on
target, possession and the card events of every finished match. That feeds
the corners and cards model (:mod:`src.models.props`) and settles its picks.
ESPN publishes this feed without guarantees, so a failed month is reported
and retried on the next run rather than stopping the agent.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import date

import duckdb
import httpx
import pandas as pd

from src.data.database import upsert_df

BASE_URL = "https://site.api.espn.com/apis/site/v2/sports/soccer"
# football-data code -> ESPN league slug
ESPN_SLUGS = {"I1": "ita.1", "E0": "eng.1", "SP1": "esp.1", "D1": "ger.1", "F1": "fra.1"}
STAT_KEYS = {"foulsCommitted": "fouls", "wonCorners": "corners", "possessionPct": "poss",
             "totalShots": "shots", "shotsOnTarget": "sot"}
HISTORY_START = date(2023, 8, 1)


@dataclass
class EspnRefresh:
    months: int = 0
    rows: int = 0
    errors: list[str] | None = None


def _num(v) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def parse_scoreboard(payload: dict, league: str) -> pd.DataFrame:
    """Finished matches of a scoreboard payload, one row per match."""
    rows = []
    for ev in payload.get("events", []):
        comp = (ev.get("competitions") or [{}])[0]
        if not comp.get("status", {}).get("type", {}).get("completed"):
            continue
        teams = {t.get("homeAway"): t for t in comp.get("competitors", [])}
        if set(teams) != {"home", "away"}:
            continue
        row = {"event_id": str(ev["id"]), "league": league,
               "kickoff": pd.Timestamp(ev["date"]).tz_convert("UTC").tz_localize(None),
               "home_team": teams["home"]["team"]["displayName"], "away_team": teams["away"]["team"]["displayName"],
               "home_goals": _num(teams["home"].get("score")), "away_goals": _num(teams["away"].get("score"))}
        side_of = {teams["home"]["team"]["id"]: "home", teams["away"]["team"]["id"]: "away"}
        for side in ("home", "away"):
            stats = {s.get("name"): s.get("displayValue") for s in teams[side].get("statistics", [])}
            for key, col in STAT_KEYS.items():
                row[f"{side}_{col}"] = _num(stats.get(key))
            row[f"{side}_cards"] = 0.0
        for d in comp.get("details", []):
            side = side_of.get(d.get("team", {}).get("id"))
            if side and (d.get("yellowCard") or d.get("redCard")):
                row[f"{side}_cards"] += 1
        if row["home_corners"] is None or row["away_corners"] is None:
            continue  # stats not published for this match
        rows.append(row)
    return pd.DataFrame(rows)


def months_between(start: date, end: date) -> list[str]:
    out, y, m = [], start.year, start.month
    while (y, m) <= (end.year, end.month):
        out.append(f"{y}{m:02d}")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def missing_months(con: duckdb.DuckDBPyConnection, league: str, today: date) -> list[str]:
    """Months never fetched for ``league`` plus the current and previous month (still filling)."""
    have = {r[0] for r in con.execute(
        "SELECT DISTINCT strftime(kickoff, '%Y%m') FROM espn_matches WHERE league = ?", [league]).fetchall()}
    months = [m for m in months_between(HISTORY_START, today) if int(m[4:]) not in (6, 7)]
    recent = set(months[-2:])
    return [m for m in months if m not in have or m in recent]


async def _fetch(client: httpx.AsyncClient, slug: str, month: str) -> dict:
    resp = await client.get(f"{BASE_URL}/{slug}/scoreboard", params={"dates": month, "limit": 200})
    resp.raise_for_status()
    return resp.json()


def refresh(con: duckdb.DuckDBPyConnection, today: date, leagues: list[str] | None = None,
            client: httpx.AsyncClient | None = None) -> EspnRefresh:
    report = EspnRefresh(errors=[])
    leagues = leagues or list(ESPN_SLUGS)

    async def run() -> None:
        own = client is None
        c = client or httpx.AsyncClient(timeout=30, headers={"User-Agent": "football-ev-engine"})
        try:
            for lg in leagues:
                for month in missing_months(con, lg, today):
                    try:
                        frame = parse_scoreboard(await _fetch(c, ESPN_SLUGS[lg], month), lg)
                    except (httpx.HTTPError, ValueError, KeyError) as exc:
                        report.errors.append(f"ESPN {lg} {month}: {exc}")
                        continue
                    report.months += 1
                    report.rows += upsert_df(con, "espn_matches", frame)
                    await asyncio.sleep(0.2)
        finally:
            if own:
                await c.aclose()

    asyncio.run(run())
    return report


def load(con: duckdb.DuckDBPyConnection, league: str) -> pd.DataFrame:
    return con.execute("SELECT * FROM espn_matches WHERE league = ? ORDER BY kickoff", [league]).df()
