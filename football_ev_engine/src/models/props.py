r"""Corners and cards model from team form (ESPN match statistics).

Each side's count is Poisson in a log-linear model of the two teams' recent
form - an exponentially weighted mean of their last matches (half-life 8):

* corners: own corners won, opponent's corners conceded, own shots,
  opponent's shots conceded, possession difference, home flag;
* cards: own cards, cards the opponent draws, own fouls, fouls the opponent
  draws, possession difference, home flag.

The match total is the sum of the two sides, with a negative-binomial
spread fitted on the training residuals (both counts are overdispersed).
Walk-forward on 2025-27 (about 2,400 matches) it beat the league average by
0.5-0.8% log loss on corners and 1.1-1.4% on cards: a small edge, so the
agent blends it with Pinnacle's price rather than trusting it alone.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import pandas as pd
import statsmodels.api as sm
from scipy.stats import nbinom

TARGETS = ("corners", "cards")
HALF_LIFE = 8  # matches
MIN_MATCHES = 8  # of form before a team is priced
TRAIN_DAYS = 730
DECAY = 0.004  # per day, for the training weights
_STATS = ("corners", "corners_ag", "shots", "shots_ag", "poss", "fouls", "fouls_drawn", "cards", "cards_drawn")


def _sides(matches: pd.DataFrame) -> pd.DataFrame:
    """One row per team per match: what it did and what it allowed."""
    parts = []
    for me, op, home in (("home", "away", 1), ("away", "home", 0)):
        parts.append(pd.DataFrame({
            "event_id": matches["event_id"], "kickoff": matches["kickoff"], "team": matches[f"{me}_team"], "home": home,
            "corners": matches[f"{me}_corners"], "corners_ag": matches[f"{op}_corners"],
            "shots": matches[f"{me}_shots"], "shots_ag": matches[f"{op}_shots"], "poss": matches[f"{me}_poss"],
            "fouls": matches[f"{me}_fouls"], "fouls_drawn": matches[f"{op}_fouls"],
            "cards": matches[f"{me}_cards"], "cards_drawn": matches[f"{op}_cards"],
        }))
    return pd.concat(parts).sort_values(["kickoff", "event_id"]).reset_index(drop=True)


def form_table(matches: pd.DataFrame) -> tuple[pd.DataFrame, dict[str, dict[str, float]]]:
    """Pre-match form for every historical side, and each team's current form."""
    side = _sides(matches)
    grouped = side.groupby("team")
    for c in _STATS:
        side[f"f_{c}"] = grouped[c].transform(lambda v: v.shift().ewm(halflife=HALF_LIFE, min_periods=MIN_MATCHES).mean())
    side["n_prev"] = grouped.cumcount()
    current = {}
    for team, g in grouped:
        if len(g) >= MIN_MATCHES:
            current[team] = {c: float(g[c].ewm(halflife=HALF_LIFE).mean().iloc[-1]) for c in _STATS}
    return side, current


def _log(v):
    return np.log(np.clip(np.asarray(v, dtype=float), 0.05, None))


def _features(target: str, me: dict | pd.DataFrame, op: dict | pd.DataFrame, home) -> np.ndarray:
    g = (lambda f, k: f[f"f_{k}"]) if isinstance(me, pd.DataFrame) else (lambda f, k: f[k])
    poss = (np.asarray(g(me, "poss"), dtype=float) - np.asarray(g(op, "poss"), dtype=float)) / 100
    if target == "corners":
        cols = [_log(g(me, "corners")), _log(g(op, "corners_ag")), _log(g(me, "shots")), _log(g(op, "shots_ag")), poss]
    else:
        cols = [_log(g(me, "cards")), _log(g(op, "cards_drawn")), _log(g(me, "fouls")), _log(g(op, "fouls_drawn")), poss]
    home = np.broadcast_to(np.asarray(home, dtype=float), np.shape(cols[0]))
    return np.column_stack([np.ones_like(home), home, *cols])


def nb_over(mean: float, disp: float, line: float) -> float:
    """P(total > line) for a negative binomial with variance = disp x mean."""
    disp = max(disp, 1.0001)
    p = 1 / disp
    return float(1 - nbinom.cdf(np.floor(line), mean * p / (1 - p), p))


@dataclass
class PropsModel:
    target: str
    params: np.ndarray
    disp: float
    form: dict[str, dict[str, float]] = field(default_factory=dict)
    league_mean: float = 0.0

    def can_price(self, home: str, away: str) -> bool:
        return home in self.form and away in self.form

    def mean(self, home: str, away: str) -> float:
        h, a = self.form[home], self.form[away]
        x = np.vstack([_features(self.target, h, a, 1.0), _features(self.target, a, h, 0.0)])
        return float(np.exp(x @ self.params).sum())

    def p_over(self, home: str, away: str, line: float) -> float:
        return nb_over(self.mean(home, away), self.disp, line)


def fit(matches: pd.DataFrame, target: str, as_of: pd.Timestamp) -> PropsModel:
    """Fit on the ``TRAIN_DAYS`` before ``as_of`` (ESPN rows of one league)."""
    hist = matches[matches["kickoff"] < as_of]
    if len(hist) < 200:
        raise ValueError(f"only {len(hist)} matches of history for the {target} model")
    side, current = form_table(hist)
    pre = side.set_index(["event_id", "home"])
    h, a = pre.xs(1, level="home"), pre.xs(0, level="home")
    m = hist.set_index("event_id").join(h.add_prefix("H_"), how="inner").join(a.add_prefix("A_"), how="inner")
    need = [f"{p}_f_{c}" for p in ("H", "A") for c in _STATS]
    m = m[(m["H_n_prev"] >= MIN_MATCHES) & (m["A_n_prev"] >= MIN_MATCHES)].dropna(subset=need)
    m = m[m["kickoff"] >= as_of - pd.Timedelta(days=TRAIN_DAYS)]
    if len(m) < 200:
        raise ValueError(f"only {len(m)} matches with form to fit the {target} model")
    def prefixed(prefix):
        return m[[f"{prefix}_f_{c}" for c in _STATS]].rename(columns=lambda c: c[len(prefix) + 1:])
    H, A = prefixed("H"), prefixed("A")
    X = np.vstack([_features(target, H, A, 1.0), _features(target, A, H, 0.0)])
    y = np.concatenate([m[f"home_{target}"].to_numpy(float), m[f"away_{target}"].to_numpy(float)])
    w = np.exp(-DECAY * (as_of - m["kickoff"]).dt.days.to_numpy(float))
    res = sm.GLM(y, X, family=sm.families.Poisson(), freq_weights=np.tile(w, 2)).fit()
    params = np.asarray(res.params)
    mu = np.exp(X @ params)
    total_mu = mu[: len(m)] + mu[len(m):]
    total = y[: len(m)] + y[len(m):]
    disp = max(float(np.average((total - total_mu) ** 2 / total_mu, weights=w)), 1.0001)
    return PropsModel(target, params, disp, current, float(np.average(total, weights=w)))
