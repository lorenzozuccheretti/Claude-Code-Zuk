r"""Total cards model from ESPN match statistics.

Each side's cards are Poisson in a log-linear model, relative to its
league's card rate:

* form, as exponentially weighted means (half-life 15 matches): cards the
  side gets, cards its opponent draws, its fouls, the fouls its opponent
  draws, and the possession difference;
* match balance, from Elo ratings built on the same results: an even match
  sees more cards than a mismatch, and the weaker side gets more of them;
* playing at home;
* the referee, where known (Serie A): their cards against what the model
  expected from the teams they were given, shrunk to the average.

One model is fitted on all leagues together. The match total is the sum of
the two sides with a negative-binomial spread from the training residuals.

In Serie A, counting cards as bookmakers do, the referee took the gain over
the average on 422 matches since July 2025 from 5.6% to 8.6% (paired z = 4.7;
5.6% to 6.5%, z = 1.9, on 2023-25, where the shrinkage was chosen). Player
card rates, actual or likely line-ups, derbies and the stage of the season
added nothing reliable on top.

The figures below are for all leagues without the referee. Walk-forward on July 2025 - December 2026 (2,405 matches the choices were
not made on), log loss over lines 2.5-5.5 beat the league average by 2.9%.
Without match balance it was 1.7% and the difference is significant
(paired z = 4). Most of the gain is in the 30% of matches the model puts
furthest from the average (+7.8%, against +0.7% for the rest), which is why
the agent spends its credits on those.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import pandas as pd
import statsmodels.api as sm
from scipy.stats import nbinom

VERSION = "cards-3"  # stored with every priced line; change it when predictions change
HALF_LIFE = 15  # matches
LEAGUE_HALF_LIFE = 400  # team-matches
MIN_MATCHES = 8  # of form before a team is priced
MIN_TRAIN = 200
TRAIN_DAYS = 900
DECAY = 0.002  # per day, for the training weights
ELO_HOME = 60
REFEREE_PRIOR = 120.0  # expected cards added to each referee's record at the average (~28 matches)
_STATS = ("cards", "drawn", "fouls", "fouls_drawn", "poss")


def elo_ratings(matches: pd.DataFrame) -> tuple[np.ndarray, dict[str, float]]:
    """Pre-match balance (2 x home expectancy - 1) of each match in order, and final ratings."""
    ratings: dict[str, float] = {}
    balance = np.zeros(len(matches))
    for i, (home, away, hg, ag) in enumerate(zip(
            matches["home_team"], matches["away_team"], matches["home_goals"], matches["away_goals"])):
        rh, ra = ratings.get(home, 1500.0), ratings.get(away, 1500.0)
        expected = _expectancy(rh, ra)
        balance[i] = 2 * expected - 1
        if pd.isna(hg) or pd.isna(ag):
            continue
        result = 1.0 if hg > ag else 0.5 if hg == ag else 0.0
        step = 20 * np.sqrt(max(1.0, abs(hg - ag))) * (result - expected)
        ratings[home], ratings[away] = rh + step, ra - step
    return balance, ratings


def _expectancy(home: float, away: float) -> float:
    return 1 / (1 + 10 ** (-(home - away + ELO_HOME) / 400))


def _sides(matches: pd.DataFrame) -> pd.DataFrame:
    """One row per team per match: what it did and what its opponent did."""
    parts = []
    for me, op, home in (("home", "away", 1), ("away", "home", 0)):
        parts.append(pd.DataFrame({
            "match": matches.index, "home": home, "league": matches["league"], "kickoff": matches["kickoff"],
            "team": matches[f"{me}_team"], "cards": matches[f"{me}_cards"], "drawn": matches[f"{op}_cards"],
            "fouls": matches[f"{me}_fouls"], "fouls_drawn": matches[f"{op}_fouls"], "poss": matches[f"{me}_poss"],
        }))
    return pd.concat(parts).sort_values(["kickoff", "match"]).reset_index(drop=True)


def _relative(stat: str, team, league):
    """Team form on the model's scale: log ratio to the league, or possession points from 50."""
    if stat == "poss":
        return (team - 50) / 100
    return np.log(np.clip(team, 0.05, None) / league)


def _design(me, op, home: float, balance) -> np.ndarray:
    """Feature columns for one side; ``balance`` is from the home side's view."""
    own = np.asarray(balance, dtype=float) * (1 if home else -1)
    cols = [me["cards"], op["drawn"], me["fouls"], op["fouls_drawn"], np.asarray(me["poss"]) - np.asarray(op["poss"]),
            -np.abs(own), own]
    cols = [np.atleast_1d(np.asarray(c, dtype=float)) for c in cols]
    n = len(cols[0])
    return np.column_stack([np.ones(n), np.full(n, float(home)), *cols])


def nb_over(mean: float, disp: float, line: float) -> float:
    """P(total > line) for a negative binomial with variance = disp x mean."""
    disp = max(disp, 1.0001)
    p = 1 / disp
    return float(1 - nbinom.cdf(np.floor(line), mean * p / (1 - p), p))


@dataclass
class CardsModel:
    params: np.ndarray
    disp: float
    form: dict[str, dict[str, float]] = field(default_factory=dict)  # team -> relative form
    elo: dict[str, float] = field(default_factory=dict)
    league_rate: dict[str, float] = field(default_factory=dict)  # league -> cards per side
    referees: dict[str, float] = field(default_factory=dict)  # referee -> actual / expected cards, shrunk to 1
    samples: int = 0

    def can_price(self, league: str, home: str, away: str) -> bool:
        return league in self.league_rate and home in self.form and away in self.form

    def mean(self, league: str, home: str, away: str, referee: str | None = None) -> float:
        h, a = self.form[home], self.form[away]
        balance = 2 * _expectancy(self.elo.get(home, 1500.0), self.elo.get(away, 1500.0)) - 1
        x = np.vstack([_design(h, a, 1, balance), _design(a, h, 0, balance)])
        return float(np.exp(x @ self.params).sum() * self.league_rate[league]) * self.referees.get(referee, 1.0)

    def league_mean(self, league: str) -> float:
        return 2 * self.league_rate[league]

    def p_over(self, league: str, home: str, away: str, line: float, referee: str | None = None) -> float:
        return nb_over(self.mean(league, home, away, referee), self.disp, line)


def fit(matches: pd.DataFrame, as_of: pd.Timestamp) -> CardsModel:
    """Fit on every league's ESPN rows before ``as_of``; a ``referee`` column is used when present."""
    hist = matches[matches["kickoff"] < as_of].dropna(
        subset=[f"{s}_{c}" for s in ("home", "away") for c in ("cards", "fouls", "poss")])
    hist = hist.sort_values(["kickoff", "event_id"]).reset_index(drop=True)
    if len(hist) < MIN_TRAIN:
        raise ValueError(f"only {len(hist)} matches of history for the cards model")
    balance, elo = elo_ratings(hist)

    side = _sides(hist)
    by_team, by_league = side.groupby("team"), side.groupby("league")
    for c in _STATS:
        team = by_team[c].transform(
            lambda v: v.shift().ewm(halflife=HALF_LIFE, min_periods=MIN_MATCHES).mean())
        # Shifted by two rounds of team-rows so a match never sees its own round.
        side[f"lg_{c}"] = by_league[c].transform(
            lambda v: v.shift(20).ewm(halflife=LEAGUE_HALF_LIFE, min_periods=100).mean())
        side[f"f_{c}"] = _relative(c, team, side[f"lg_{c}"])
    rows = side.set_index(["match", "home"])
    sides = {h: rows.xs(h, level="home").sort_index() for h in (1, 0)}
    usable = pd.concat([s[[f"f_{c}" for c in _STATS] + ["lg_cards"]] for s in sides.values()], axis=1).notna().all(axis=1)
    keep = (usable & (hist["kickoff"] >= as_of - pd.Timedelta(days=TRAIN_DAYS))).to_numpy()
    if keep.sum() < MIN_TRAIN:
        raise ValueError(f"only {keep.sum()} matches with form to fit the cards model")

    def form_of(h):
        return {c: sides[h].loc[keep, f"f_{c}"].to_numpy() for c in _STATS}
    H, A = form_of(1), form_of(0)
    X = np.vstack([_design(H, A, 1, balance[keep]), _design(A, H, 0, balance[keep])])
    rate = np.concatenate([sides[h].loc[keep, "lg_cards"].to_numpy() for h in (1, 0)])
    y = np.concatenate([hist.loc[keep, "home_cards"], hist.loc[keep, "away_cards"]]).astype(float)
    w = np.exp(-DECAY * (as_of - hist.loc[keep, "kickoff"]).dt.days.to_numpy(float))
    params = np.asarray(sm.GLM(y, X, family=sm.families.Poisson(), offset=np.log(rate),
                               freq_weights=np.tile(w, 2)).fit().params)
    n = int(keep.sum())
    mu = np.exp(X @ params) * rate
    total_mu, total = mu[:n] + mu[n:], y[:n] + y[n:]
    disp = max(float(np.average((total - total_mu) ** 2 / total_mu, weights=w)), 1.0001)

    # Current form: every match played so far, for the fixtures to come.
    league_now = {c: by_league[c].apply(lambda v: v.ewm(halflife=LEAGUE_HALF_LIFE).mean().iloc[-1]) for c in _STATS}
    current = {}
    for team, g in by_team:
        if len(g) >= MIN_MATCHES:
            lg = g["league"].iloc[-1]
            current[team] = {c: float(_relative(c, g[c].ewm(halflife=HALF_LIFE).mean().iloc[-1], league_now[c][lg]))
                             for c in _STATS}
    return CardsModel(params, disp, current, elo, {k: float(v) for k, v in league_now["cards"].items()},
                      _referees(hist, keep, total, total_mu), n)


def _referees(hist: pd.DataFrame, keep: np.ndarray, total: np.ndarray, expected: np.ndarray) -> dict[str, float]:
    """Each referee's cards against what the model expected from the teams they were given."""
    if "referee" not in hist:
        return {}
    sums = (pd.DataFrame({"referee": hist.loc[keep, "referee"].to_numpy(), "total": total, "expected": expected})
            .dropna(subset=["referee"]).groupby("referee").sum())
    return ((sums["total"] + REFEREE_PRIOR) / (sums["expected"] + REFEREE_PRIOR)).to_dict()
