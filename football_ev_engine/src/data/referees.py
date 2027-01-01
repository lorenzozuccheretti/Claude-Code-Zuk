"""Serie A referees: who whistled past matches, and who is appointed for the next ones.

ESPN named the referee of each match until September 2026; those are kept in
``serie_a_referees.csv`` (ESPN event id, full name). Since then, and for the
fixtures to come, the appointments are read from Roba da Arbitri, which
posts every round about three days ahead through its public WordPress feed.
"""

from __future__ import annotations

import html
import re
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

import duckdb
import httpx
import pandas as pd

from src.data.alias_matcher import AliasMatcher
from src.data.database import upsert_df

SEED_FILE = Path(__file__).with_name("serie_a_referees.csv")
FEED = "https://robadaarbitri.eu/wp-json/wp/v2/posts"
_TITLE = re.compile(r"Designazioni Serie A\b.*giornata", re.I)
_MATCH = re.compile(r"<h3[^>]*>(?P<head>.*?)</h3>(?P<body>.*?)(?=<h3|\Z)", re.S)
_DAY = re.compile(r"\b(\d{1,2})/(\d{1,2})\b")
_REFEREE = re.compile(r"Arbitro:\s*</strong>\s*(?P<name>[^(<]+)", re.I)


@dataclass
class Appointment:
    match_date: date  # Italian local date
    home: str
    away: str
    referee: str  # surname as published


def _text(fragment: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", fragment))).strip()


def _key(name: str) -> str:
    ascii_name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z ]", "", ascii_name.lower()).strip()


def parse_post(content: str, published: datetime) -> list[Appointment]:
    """Every match of one round's post; the year comes from the publication date."""
    out = []
    for m in _MATCH.finditer(content):
        teams = re.split(r"\s+[–—-]\s+", _text(m["head"]).split(":")[0])
        day, referee = _DAY.search(_text(m["body"])), _REFEREE.search(m["body"])
        if len(teams) != 2 or not day or not referee:
            continue
        d, month = int(day[1]), int(day[2])
        year = published.year + (1 if month < published.month - 6 else 0)
        try:
            out.append(Appointment(date(year, month, d), teams[0], teams[1], _text(referee["name"])))
        except ValueError:
            continue
    return out


def known_referees() -> dict[str, str]:
    """ESPN event id -> referee's full name."""
    return pd.read_csv(SEED_FILE, dtype=str).set_index("event_id")["referee"].to_dict()


def full_name(published: str, known: list[str]) -> str:
    """Tie a published surname to a referee already on record; an unknown one keeps its surname."""
    key = _key(published)
    hits = sorted({n for n in known if _key(n) == key or _key(n).endswith(" " + key)})
    return hits[0] if len(hits) == 1 else published.title()


def refresh(con: duckdb.DuckDBPyConnection, now: datetime, seed: dict[str, str] | None = None,
            client: httpx.Client | None = None) -> int:
    """Store the appointments of every post of the season; returns the matches stored."""
    season_start = date(now.year if now.month >= 7 else now.year - 1, 8, 1)
    http = client or httpx.Client(timeout=30, headers={"User-Agent": "football-ev-engine"}, follow_redirects=True)
    try:
        resp = http.get(FEED, params={"search": "Designazioni Serie A giornata", "after": f"{season_start}T00:00:00",
                                      "per_page": 100, "_fields": "id,date,title,content"})
        resp.raise_for_status()
        posts = [p for p in resp.json() if _TITLE.search(html.unescape(p["title"]["rendered"]))]
    finally:
        if client is None:
            http.close()
    found = [a for p in posts for a in parse_post(p["content"]["rendered"], datetime.fromisoformat(p["date"]))]
    if not found:
        return 0
    teams = [r[0] for r in con.execute(
        "SELECT DISTINCT home_team FROM espn_matches WHERE league = 'I1' AND kickoff >= ?",
        [datetime.combine(season_start, datetime.min.time())]).fetchall()]
    matcher = AliasMatcher(con, "referees:I1", teams, seed={"Inter": "Internazionale", "Milan": "AC Milan",
                                                           "Roma": "AS Roma", "Verona": "Hellas Verona"})
    # One fixture at a time: a whole round would stop a team playing twice from matching again.
    known = sorted(set((known_referees() if seed is None else seed).values()))
    rows = []
    for a in found:
        names = matcher.match_many([a.home, a.away])
        home, away = names[a.home].canonical_name, names[a.away].canonical_name
        if home and away:
            rows.append({"league": "I1", "match_date": a.match_date, "home_team": home, "away_team": away,
                         "referee": full_name(a.referee, known)})
    return upsert_df(con, "match_referees", pd.DataFrame(rows)) if rows else 0


def appointed(con: duckdb.DuckDBPyConnection, league: str, home: str, away: str, kickoff: datetime) -> str | None:
    """Referee of a fixture; a match moved by a few days keeps its appointment."""
    row = con.execute(
        "SELECT referee FROM match_referees WHERE league = ? AND home_team = ? AND away_team = ? "
        "AND match_date BETWEEN ? AND ? ORDER BY match_date DESC LIMIT 1",
        [league, home, away, (kickoff - timedelta(days=4)).date(), (kickoff + timedelta(days=4)).date()]).fetchone()
    return row[0] if row else None


def attach(con: duckdb.DuckDBPyConnection, matches: pd.DataFrame, seed: dict[str, str] | None = None) -> pd.DataFrame:
    """``matches`` (ESPN rows) with a ``referee`` column: the stored name, else the published appointment."""
    out = matches.assign(referee=matches["event_id"].map(known_referees() if seed is None else seed).astype(object))
    posted = con.execute("SELECT league, home_team, away_team, match_date, referee AS posted FROM match_referees").df()
    if posted.empty:
        return out
    # Each pairing is played at home once a season, so the season identifies the match.
    def season(d: pd.Series) -> pd.Series:
        d = pd.to_datetime(d)
        return d.dt.year - (d.dt.month < 7).astype(int)
    posted = posted.assign(season=season(posted["match_date"])).drop(columns="match_date").drop_duplicates(
        ["league", "home_team", "away_team", "season"])
    out = out.assign(season=season(out["kickoff"])).merge(
        posted, on=["league", "home_team", "away_team", "season"], how="left")
    return out.assign(referee=out["referee"].fillna(out["posted"])).drop(columns=["season", "posted"])
