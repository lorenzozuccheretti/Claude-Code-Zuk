"""DuckDB schema and connection management.

All tables are created idempotently by :func:`init_schema`. Writes go through
small helpers that upsert pandas DataFrames, so re-running an ingest never
duplicates rows.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import duckdb
import pandas as pd

SCHEMA: tuple[str, ...] = (
    # Historical results and closing/opening prices from football-data.co.uk.
    """
    CREATE TABLE IF NOT EXISTS matches (
        league      VARCHAR NOT NULL,   -- football-data code, e.g. I1
        season      VARCHAR NOT NULL,   -- 2024-2025
        match_date  DATE    NOT NULL,
        home_team   VARCHAR NOT NULL,
        away_team   VARCHAR NOT NULL,
        fthg        INTEGER NOT NULL,
        ftag        INTEGER NOT NULL,
        ftr         VARCHAR NOT NULL,   -- H / D / A
        hs  INTEGER, as_ INTEGER, hst INTEGER, ast INTEGER,
        -- Bet365 pre-match and closing 1X2
        b365h DOUBLE, b365d DOUBLE, b365a DOUBLE,
        b365ch DOUBLE, b365cd DOUBLE, b365ca DOUBLE,
        -- Pinnacle pre-match and closing 1X2
        psh DOUBLE, psd DOUBLE, psa DOUBLE,
        psch DOUBLE, pscd DOUBLE, psca DOUBLE,
        -- Market average 1X2
        avgh DOUBLE, avgd DOUBLE, avga DOUBLE,
        -- Over/Under 2.5 goals
        b365_over25 DOUBLE, b365_under25 DOUBLE,
        ps_over25 DOUBLE, ps_under25 DOUBLE,
        psc_over25 DOUBLE, psc_under25 DOUBLE,
        -- Market-average closing 1X2 and Over/Under 2.5
        avgch DOUBLE, avgcd DOUBLE, avgca DOUBLE,
        avgc_over25 DOUBLE, avgc_under25 DOUBLE,
        neutral BOOLEAN DEFAULT false,      -- played at a neutral venue (internationals)
        provisional BOOLEAN DEFAULT false,  -- score from The Odds API, until the slow source has it
        PRIMARY KEY (league, match_date, home_team, away_team)
    )
    """,
    # Upcoming events from The Odds API, with team names mapped to the
    # historical (canonical) naming.
    """
    CREATE TABLE IF NOT EXISTS fixtures (
        event_id       VARCHAR PRIMARY KEY,
        league         VARCHAR NOT NULL,
        sport_key      VARCHAR NOT NULL,
        commence_time  TIMESTAMP NOT NULL,
        home_team_raw  VARCHAR NOT NULL,
        away_team_raw  VARCHAR NOT NULL,
        home_team      VARCHAR,          -- NULL when no alias could be matched
        away_team      VARCHAR,
        fetched_at     TIMESTAMP NOT NULL
    )
    """,
    # Latest snapshot of every bookmaker price for those events.
    """
    CREATE TABLE IF NOT EXISTS odds (
        event_id     VARCHAR NOT NULL,
        bookmaker    VARCHAR NOT NULL,
        market       VARCHAR NOT NULL,   -- h2h / totals
        outcome      VARCHAR NOT NULL,   -- home / draw / away / over / under
        point        DOUBLE  NOT NULL DEFAULT 0,  -- totals line; 0 for h2h
        price        DOUBLE  NOT NULL,
        last_update  TIMESTAMP,
        fetched_at   TIMESTAMP NOT NULL,
        PRIMARY KEY (event_id, bookmaker, market, outcome, point)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS team_aliases (
        league          VARCHAR NOT NULL,
        source          VARCHAR NOT NULL,   -- e.g. odds_api
        raw_name        VARCHAR NOT NULL,
        canonical_name  VARCHAR NOT NULL,
        score           DOUBLE  NOT NULL,
        method          VARCHAR NOT NULL,   -- exact / seed / fuzzy / manual
        verified        BOOLEAN NOT NULL,
        updated_at      TIMESTAMP NOT NULL DEFAULT current_timestamp,
        PRIMARY KEY (league, source, raw_name)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS model_params (
        model      VARCHAR NOT NULL,
        league     VARCHAR NOT NULL,
        fitted_at  TIMESTAMP NOT NULL,
        params     JSON NOT NULL,
        PRIMARY KEY (model, league)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS api_usage (
        requested_at        TIMESTAMP NOT NULL,
        endpoint            VARCHAR NOT NULL,
        status_code         INTEGER NOT NULL,
        requests_used       INTEGER,
        requests_remaining  INTEGER,
        last_cost           INTEGER
    )
    """,
    # Per-match team statistics from ESPN (src/data/ingest_espn.py).
    """
    CREATE TABLE IF NOT EXISTS espn_matches (
        event_id      VARCHAR PRIMARY KEY,
        league        VARCHAR NOT NULL,      -- football-data code
        kickoff       TIMESTAMP NOT NULL,    -- UTC
        home_team     VARCHAR NOT NULL,      -- ESPN names
        away_team     VARCHAR NOT NULL,
        home_goals DOUBLE, away_goals DOUBLE,
        home_corners DOUBLE, away_corners DOUBLE,
        home_cards DOUBLE, away_cards DOUBLE,  -- yellow 1, red 2, max 3 a player
        staff_cards DOUBLE,                    -- cards to coaches and staff, not counted
        count_rule INTEGER,                    -- ingest_espn.COUNT_RULE; older rows are fetched again
        home_fouls DOUBLE, away_fouls DOUBLE,
        home_shots DOUBLE, away_shots DOUBLE,
        home_sot DOUBLE, away_sot DOUBLE,
        home_poss DOUBLE, away_poss DOUBLE
    )
    """,
    # Appointed referees (src/data/referees.py).
    """
    CREATE TABLE IF NOT EXISTS match_referees (
        league      VARCHAR NOT NULL,
        home_team   VARCHAR NOT NULL,        -- ESPN names
        away_team   VARCHAR NOT NULL,
        match_date  DATE NOT NULL,
        referee     VARCHAR NOT NULL,
        PRIMARY KEY (league, home_team, away_team, match_date)
    )
    """,
    # Every cards line the props agent priced (corners too, until January 2027): our probability next to
    # Pinnacle's, graded after the match. The head-to-head that decides whether
    # the model beats the market.
    """
    CREATE TABLE IF NOT EXISTS props_quotes (
        event_id     VARCHAR NOT NULL,       -- Odds API event
        espn_league  VARCHAR NOT NULL,
        home_team    VARCHAR NOT NULL,       -- ESPN names
        away_team    VARCHAR NOT NULL,
        kickoff      TIMESTAMP NOT NULL,
        market       VARCHAR NOT NULL,       -- corners / cards
        point        DOUBLE NOT NULL,
        p_model      DOUBLE NOT NULL,        -- P(over), our model
        p_pinnacle   DOUBLE NOT NULL,        -- P(over), Pinnacle de-vigged
        best_over    DOUBLE, best_under DOUBLE,  -- best soft prices
        fetched_at   TIMESTAMP NOT NULL,
        total        DOUBLE,                 -- actual count, once known
        version      VARCHAR,                -- props.VERSION that priced it; NULL = before cards-2
        PRIMARY KEY (event_id, market, point)
    )
    """,
    # Picks the Telegram agent has dispatched. fixture_key is unique so the
    # same fixture is never sent twice, whatever the market.
    """
    CREATE TABLE IF NOT EXISTS sent_picks (
        fixture_key    VARCHAR PRIMARY KEY,  -- league|home|away|kickoff date
        event_id       VARCHAR NOT NULL,
        league         VARCHAR NOT NULL,
        home_team      VARCHAR NOT NULL,
        away_team      VARCHAR NOT NULL,
        commence_time  TIMESTAMP NOT NULL,   -- UTC
        market         VARCHAR NOT NULL,
        outcome        VARCHAR NOT NULL,
        point          DOUBLE NOT NULL,
        bookmaker      VARCHAR NOT NULL,
        price          DOUBLE NOT NULL,
        p_model        DOUBLE NOT NULL,
        p_dc           DOUBLE,
        p_sharp        DOUBLE,
        ev             DOUBLE NOT NULL,
        stake_pct      DOUBLE NOT NULL,
        reasoning      VARCHAR,
        status         VARCHAR NOT NULL,     -- sending / sent / failed
        sent_at        TIMESTAMP NOT NULL,   -- UTC
        telegram_message_id BIGINT,
        -- Filled in by settlement once football-data has the result.
        won            BOOLEAN,
        profit_units   DOUBLE,               -- per 1 unit staked
        clv            DOUBLE,               -- EV vs the de-vigged closing line
        -- Near-kick-off snapshot taken by `agent closing` (all markets and lines).
        closing_price  DOUBLE,               -- sharp price for the pick's outcome, if quoted
        closing_prob   DOUBLE,               -- de-vigged fair probability of the outcome
        closing_source VARCHAR,              -- pinnacle / consensus
        closing_at     TIMESTAMP             -- UTC time of the snapshot
    )
    """,
    # Once-a-day agent events (daily run, no-pick notice, weekly report), so a
    # backup run or a retry never repeats them.
    """
    CREATE TABLE IF NOT EXISTS agent_events (
        kind        VARCHAR NOT NULL,
        local_date  DATE NOT NULL,
        created_at  TIMESTAMP NOT NULL,
        detail      VARCHAR,
        PRIMARY KEY (kind, local_date)
    )
    """,
    # Every bet the predict command recommends, for later review.
    """
    CREATE TABLE IF NOT EXISTS value_bets (
        created_at   TIMESTAMP NOT NULL,
        event_id     VARCHAR NOT NULL,
        league       VARCHAR NOT NULL,
        home_team    VARCHAR NOT NULL,
        away_team    VARCHAR NOT NULL,
        commence_time TIMESTAMP NOT NULL,
        market       VARCHAR NOT NULL,
        outcome      VARCHAR NOT NULL,
        point        DOUBLE NOT NULL,
        bookmaker    VARCHAR NOT NULL,
        price        DOUBLE NOT NULL,
        p_model      DOUBLE NOT NULL,
        p_dc         DOUBLE,
        p_sharp      DOUBLE,
        ev           DOUBLE NOT NULL,
        stake_pct    DOUBLE NOT NULL,
        PRIMARY KEY (event_id, market, outcome, point, bookmaker, created_at)
    )
    """,
)


def connect(path: Path | str, read_only: bool = False) -> duckdb.DuckDBPyConnection:
    """Open (and create the folder for) a DuckDB database. ``":memory:"`` works too."""
    if str(path) != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    return duckdb.connect(str(path), read_only=read_only)


@contextmanager
def session(path: Path | str) -> Iterator[duckdb.DuckDBPyConnection]:
    """Context-managed connection with the schema guaranteed to exist."""
    con = connect(path)
    try:
        init_schema(con)
        yield con
    finally:
        con.close()


# Columns added after the first release; ALTER keeps existing databases in step.
MIGRATIONS: tuple[str, ...] = (
    "ALTER TABLE matches ADD COLUMN IF NOT EXISTS neutral BOOLEAN DEFAULT false",
    "ALTER TABLE matches ADD COLUMN IF NOT EXISTS provisional BOOLEAN DEFAULT false",
    *(f"ALTER TABLE matches ADD COLUMN IF NOT EXISTS {c} DOUBLE"
      for c in ("avgch", "avgcd", "avgca", "avgc_over25", "avgc_under25")),
    "ALTER TABLE espn_matches ADD COLUMN IF NOT EXISTS staff_cards DOUBLE",
    "ALTER TABLE espn_matches ADD COLUMN IF NOT EXISTS count_rule INTEGER",
    "ALTER TABLE props_quotes ADD COLUMN IF NOT EXISTS version VARCHAR",
    "ALTER TABLE sent_picks ADD COLUMN IF NOT EXISTS closing_price DOUBLE",
    "ALTER TABLE sent_picks ADD COLUMN IF NOT EXISTS closing_prob DOUBLE",
    "ALTER TABLE sent_picks ADD COLUMN IF NOT EXISTS closing_source VARCHAR",
    "ALTER TABLE sent_picks ADD COLUMN IF NOT EXISTS closing_at TIMESTAMP",
)


def init_schema(con: duckdb.DuckDBPyConnection) -> None:
    for ddl in SCHEMA:
        con.execute(ddl)
    for ddl in MIGRATIONS:
        con.execute(ddl)


def table_columns(con: duckdb.DuckDBPyConnection, table: str) -> list[str]:
    return [row[0] for row in con.execute(f"DESCRIBE {table}").fetchall()]


def upsert_df(con: duckdb.DuckDBPyConnection, table: str, df: pd.DataFrame) -> int:
    """Insert rows, replacing any that collide on the primary key.

    Columns missing from ``df`` are left NULL/default; extra columns are
    ignored. Returns the number of rows written.
    """
    if df.empty:
        return 0
    cols = [c for c in table_columns(con, table) if c in df.columns]
    frame = df[cols]
    con.register("_upsert_src", frame)
    try:
        col_list = ", ".join(cols)
        con.execute(f"INSERT OR REPLACE INTO {table} ({col_list}) SELECT {col_list} FROM _upsert_src")
    finally:
        con.unregister("_upsert_src")
    return len(frame)


def load_matches(
    con: duckdb.DuckDBPyConnection,
    league: str | None = None,
    seasons: list[str] | None = None,
) -> pd.DataFrame:
    """Historical matches ordered by date, optionally filtered."""
    where, params = [], []
    if league:
        where.append("league = ?")
        params.append(league)
    if seasons:
        where.append(f"season IN ({', '.join('?' for _ in seasons)})")
        params.extend(seasons)
    clause = f"WHERE {' AND '.join(where)}" if where else ""
    df = con.execute(
        f"SELECT * FROM matches {clause} ORDER BY match_date, home_team", params
    ).df()
    if not df.empty:
        df["match_date"] = pd.to_datetime(df["match_date"])
    return df
