# Football +EV Engine

A command-line engine that prices football matches with a Dixon-Coles model,
strips the margin from sharp (Pinnacle) odds, looks for positive expected
value (+EV) at soft bookmakers, and sizes stakes with quarter-Kelly.

It covers Serie A, the Premier League, La Liga, the Bundesliga, Ligue 1 and the UEFA Nations League, and scans the Champions League, Europa League and Conference League against the market.
Club history comes from football-data.co.uk, national-team history from
[martj42/international_results](https://github.com/martj42/international_results), and live odds from The Odds API.

> **Read this first.** Closing lines at sharp books are among the most
> efficient prices in sport. Most days, the honest result of this engine is
> "no bets pass the filters". Run the backtest and check the CLV line before
> you stake real money. None of this is financial advice, and betting may be
> restricted where you live.

## Setup

```bash
cd football_ev_engine
python -m venv .venv && source .venv/bin/activate   # Python 3.11+
pip install -r requirements.txt
cp .env.example .env            # then put your key in ODDS_API_KEY
```

A free key from [the-odds-api.com](https://the-odds-api.com) gives you 500 credits a month.
Each `fetch-odds` call costs 2 credits per league (2 markets × 1 region), and listing the sports is free.

## Commands

```bash
python main.py init-db                         # create the DuckDB schema
python main.py fetch-historical                # current season + 4 previous, all 5 leagues
python main.py train                           # fit Dixon-Coles + ML benchmark per league
python main.py fetch-odds                      # upcoming odds, team names mapped to history
python main.py predict --league serie-a        # +EV table with stakes
python main.py backtest --league serie-a --seasons 2023-2024,2024-2025
python main.py aliases --league serie-a        # review name mappings
python main.py aliases --league serie-a --set "Inter Milan=Inter"   # pin one by hand
```

Useful options:

| Command | Option | Purpose |
|---|---|---|
| `fetch-historical` | `--league premier-league,la-liga` `--seasons 2022-2023,2023-2024` `--n-seasons 3` | Limit what is downloaded |
| `train` | `--ml gbm` / `--ml none` | Choose the benchmark classifier |
| `predict` | `--bankroll 500` `--min-ev 0.05` `--model-weight 0.5` `--show-skipped` | Override filters for one run |
| `backtest` | `--refit-days 14` `--no-totals` `--model-weight 0.2` `--ml none` | Simulation settings |

The league names are `serie-a`, `premier-league` (or `epl`), `la-liga`, `bundesliga` and `ligue-1`.
Every threshold can also be set in `.env`. See `.env.example` for the list.

## How it works

### 1. Data

| Table | Contents |
|---|---|
| `matches` | Results, shots, Bet365 and Pinnacle 1X2 odds (pre-match and closing), market average, and O/U 2.5 odds |
| `fixtures` / `odds` | The latest Odds API snapshot. Team names are mapped to the history's naming |
| `team_aliases` | Cached name mappings, with the method (exact/seed/fuzzy/manual) and a verified flag |
| `model_params` | Fitted Dixon-Coles parameters (JSON) per league |
| `api_usage` | Odds API quota headers from every call |
| `value_bets` | Every bet `predict` recommended, for later review |

The CSV parser handles the format changes between seasons, including older column names,
`dd/mm/yy` versus `dd/mm/yyyy` dates, trailing empty columns and latin-1 encoding.
Re-running an ingest updates rows in place and never duplicates them.

### 2. Team names

API names are resolved to the historical names in this order:

1. A cached or hand-pinned alias.
2. An exact match after normalisation (accents and tokens like "FC"/"AC"/"Calcio" removed).
3. A seed list of known mismatches (`src/data/team_aliases.json`, e.g. *Inter Milan → Inter*, *Nottingham Forest → Nott'm Forest*).
4. `rapidfuzz.process.extractOne` with a score cutoff of 80.

Matching is one-to-one within each fetch, so a fuzzy guess can't take a team that another name already matched exactly.
Fuzzy matches are saved as *unverified*, and you can review them with `aliases`.
The table is exported to `data/team_aliases.json` after every fetch, so it survives a database rebuild.

### 3. Dixon-Coles (`src/models/dixon_coles.py`)

λ = exp(α_home + β_away + γ) and μ = exp(α_away + β_home), with the Dixon-Coles
τ correction on 0-0, 1-0, 0-1 and 1-1. The model maximises the time-weighted
log-likelihood with weight e^(−ξ·days). The default ξ is 0.005/day, a
half-life of about 139 days. It uses L-BFGS-B with an **analytic gradient**,
and the constraint Σα = 0 keeps the model identifiable.

Cold starts come from an independent-Poisson GLM (statsmodels). Refits in the
backtest are warm-started from the previous fit. One fit takes well under a
second. The test suite checks that the model recovers the known parameters of simulated leagues.

### European cups (market-priced)

Champions League, Europa League and Conference League matches put together clubs from leagues the model has never compared. Each domestic Dixon-Coles fit is centred on its own league, so an Inter rating and a Benfica rating aren't on the same scale. No free source carries the current cup season's results either: ClubElo's API is down, and openfootball stops at 2025-26.

So the cups have no goal model. A pick needs a soft price beating **Pinnacle's de-vigged line** by the usual `MIN_EV`, with the same odds window and risk rules; without a Pinnacle quote there is no pick. That is the strictest form of value betting, against the sharpest book in the market, so expect few picks.
- **Cost:** odds cost 2 credits per cup, only on days with a cup fixture in the pick window.
- **Results:** settled through `/scores`; there is no free history to backfill.
- **CLV:** comes from the pre-kick-off closing snapshot.

### National teams (UEFA Nations League)

National-team results come from one free CSV: every men's international since 1872, with a neutral-venue flag. The model keeps 4 years of these, with a slower decay (half-life about a year), because a national side plays only about 10 matches a year. Home advantage is switched off at neutral venues, both in fitting and in prediction. Non-FIFA sides (CONIFA and similar) are left out.

On 1,009 internationals held out of the fit (July 2025 onwards), the model's Brier score was 0.491, against 0.635 for "always the average". **No archive of past odds exists for internationals, so the betting strategy cannot be backtested there.** The only market test is the bot's own recorded CLV. Two more limits: the dataset is maintained by hand and can lag real results by days or weeks, so recent form may be missing and settlement waits for the update; and national sides rotate squads far more than clubs do.

### 4. De-vigging, value and stakes

* **De-vig** (`engine/devig.py`): P_fair = (1/O) / (1 + M). A `power` method is also available (`DEVIG_METHOD=power`); it puts more of the margin on longshots.
* **Probability** (`engine/value.py`): P_model = w · P_DixonColes + (1 − w) · P_Pinnacle, with `MODEL_WEIGHT` w = 0.35 by default. If Pinnacle has no price, the de-vigged consensus of the soft books is used instead (marked `*` in the table).
* **EV** = P_model × O_soft − 1. Only the best soft price per selection is kept.
* **Filters**: EV ≥ 3%, P_model ≥ 0.35 and 1.40 ≤ odds ≤ 4.50.
* **Stake** (`engine/staking.py`): f = 0.25 × (p·b − q)/b, capped at 2.5% of the bankroll.

**Why the blend?** The spec's formula uses P_model. If P_model were the raw
Dixon-Coles number, every gap between the model and a sharp line would count as
"value". Most of those gaps are model error, not market error. Moving the
estimate toward the de-vigged Pinnacle price keeps only the gaps that are large
enough to matter. `--model-weight 1` gives the pure-model engine, and
`--model-weight 0` gives a pure "soft book vs sharp line" scanner. Pick *w*
from the backtest's Brier table rather than by feel.

Markets priced: 1X2 (`h2h`) and totals on half-goal lines. Integer and
quarter lines are skipped because they need push handling.

**Totals calibration** (`src/models/calibration.py`). Walk-forward, Dixon-Coles is overconfident on goal totals. Its ratings spread the matches too far apart:

| Model says | Model avg | Actual |
|---|---|---|
| Over 3.5 at 55%+ | 64.0% | 51.4% |
| Under 2.5 at 55–65% | 59.7% | 54.1% |
| Under 2.5 at 65%+ | 72.5% | 59.1% |

So every half-goal line is recalibrated with `logit P' = a + b·logit P`. The coefficients are fitted on out-of-sample predictions only (refit every 14 days, predict the next block) and pooled across the six competitions; *b* comes out at about 0.5 on every line. `python main.py calibrate` refits them, and the agent does so by itself every 30 days (`CALIBRATE_TOTALS`, `CALIBRATION_REFRESH_DAYS`).

How it was checked: coefficients fitted on predictions before July 2025, then tested on 2025-26.
- Log loss improved on every line (Over 2.5: 0.6925 → 0.6777).
- The calibrated averages matched the observed rates in every probability band.
- In the backtest it removed 111 of 128 Over/Under 2.5 bets. Those bets had a −16% yield and −4.4% CLV: the "value" was the miscalibration.

1X2 is left alone.

**Risk overrides** (`src/engine/risk.py`) tighten the rules further. Each is set in `.env` and switched off with 0 (or `[]`):

| Rule | Default | Effect |
|---|---|---|
| Extreme totals lines | **on**, `EXTREME_LINE_MIN_EV=0.12` | Over 3.5 and above, and Under 1.5 and below, need EV ≥ 12% instead of `MIN_EV`. This rule cannot be backtested, because the odds archive has only 2.5 lines |
| Big-match unders | off (`BIG_MATCH_UNDER_PENALTY=0`) | When both sides rank in their league's top `BIG_MATCH_TOP_N` attacks, Under 2.5 loses that much P_model before EV and stake. Off because it fired on 8 of 562 backtest bets, and the calibration fixes the general under bias |
| Sandbox leagues | off (`SANDBOX_LEAGUES=[]`) | The agent records and settles those leagues' picks as paper trades, never sends them, and reports them separately with their own daily cap. Off because Ligue 1 wasn't an outlier in the backtest (−8.5% yield, against −18% for Serie A) |

A probability penalty feeds the Kelly stake too, and a rejected bet never reaches staking. The backtest takes `risk` and `calibration` as well (`--no-risk` to compare).

Neither change creates an edge. Pinnacle's pre-match price beats every blend with the model on Brier score, for both 1X2 and totals, so the honest test remains the recorded CLV.

### 5. Backtest (`backtest/backtester.py`)

The backtest is walk-forward. Every `--refit-days` (default 7), Dixon-Coles is
refit only on matches **before** that block and then prices the block. A test
confirms that rewriting later results never changes an earlier bet.

It bets Bet365 pre-match prices against Pinnacle pre-match prices, using the
same `evaluate_market` rules as the live engine. Stakes are sized on each match
day's opening bankroll.

| Metric | Meaning |
|---|---|
| Yield | profit / total staked |
| ROI | bankroll growth over the period |
| Max drawdown | largest peak-to-trough fall of the bankroll |
| Avg CLV | EV of each bet price against Pinnacle's de-vigged *closing* line. Consistently positive CLV is the best evidence of a real edge. Yield over a few hundred bets is mostly noise |
| Brier / log loss | 1X2 accuracy of Dixon-Coles, de-vigged Pinnacle, the blend and the ML benchmark, all scored on the same matches |

The ML benchmark (`models/ml_classifier.py`) uses rolling pre-match form
(goals, shots, shots on target, points) with multinomial logistic regression,
or `--ml gbm` for scikit-learn's gradient boosting. XGBoost isn't needed. The
benchmark is refit before each test season.

## Cards strategy (`STRATEGY=props`)

The workflow runs a single-market bot: **total cards**. The goals model never beat Pinnacle, in the top divisions or the second ones. Corners were priced in late December 2026 and dropped, because the statistics predicted them only half as well as cards.

1. **Data.** ESPN's public scoreboard (`src/data/ingest_espn.py`) gives each match's fouls, possession, score and card events. One request returns a league's month, free and without a key, but ESPN gives no guarantees for it. ESPN also lists cards shown to **coaches and staff**, which bookmakers don't count. They are kept out (`staff_cards`), which brought the count into line with football-data's yellow + red in 89% of matches, from 79%, and removed a bias of +0.13 cards a match.
2. **Model** (`src/models/props.py`). One Poisson model for all five leagues, relative to each league's card rate, on both teams' form (cards, cards drawn, fouls, fouls drawn, possession; half-life 15 matches) and **match balance** from Elo ratings built on the same results. Log loss against the league average, on matches from July 2025 on that no choice was made on:

   | Model | Gain |
   |---|---|
   | First version (form, one model per league) | +1.5% |
   | One model for all leagues, longer form | +1.7% |
   | + match balance (current) | **+2.9%** |

   The step from match balance is significant (paired z = 4), and the predicted average was 4.01 cards against 4.06. On the 30% of matches furthest from the average the gain is +7.8%; on the rest, +0.7%. Shrinking predictions towards the average and using the referee (Premier League only) did not help.
3. **Credits.** The free `/events` list gives the fixtures 1–36 h away, ranked at no cost by distance from the league average. Cards odds are bought for the top `PROPS_MATCHES_PER_DAY` (6), 2 credits each (`eu` for Pinnacle, `uk` for the books), paced to what the month has left.
4. **Pricing.** The model is blended with Pinnacle's de-vigged line (`PROPS_MODEL_WEIGHT`, 0.5). An outcome is kept when the best price among `PROPS_SOFT_BOOKMAKERS` (no exchanges) gives EV ≥ `PROPS_MIN_EV` (5%) within `PROPS_MIN_ODDS`–`PROPS_MAX_ODDS` (1.30–2.50). Only half-card lines are priced. Stakes are quarter Kelly.
5. **Daily multiple.** With two picks from different matches, both +EV, the agent also sends them combined. The edge compounds and so does the variance, so stake the multiple *instead of* the singles.
6. **The verdict.** There is no archive of cards odds, so beating the league average is not proof of beating the bookmaker. Every priced line is stored in `props_quotes` with our P(over) next to Pinnacle's, then graded from ESPN. The weekly report compares them match by match, since lines of one match move together. After 100 matches, the edge counts as real only if the blend leads by 2 standard errors. Until then picks are labelled **TEST** (`PROPS_TEST_MODE`).
7. **Track record.** Messages and the weekly report count cards picks only. Goals and corners picks are summed in one *Archive* line, and the CSV keeps every pick.

**Settlement rules differ between bookmakers.** The model counts one per card shown to a player, so a second yellow and its red make two in total. Some bookmakers count a red as two or leave out the second yellow. Check the rules of the one you use, mainly for lines close to the expected count.

## Daily Telegram agent

`python main.py agent run` does the whole day's job in one pass and posts at
most two picks to a Telegram chat:

1. Refreshes the current season from football-data (the full history on the first run) and settles earlier picks.
   Results the slow sources don't have yet (football-data updates a couple of times a week; the national-team file can lag by weeks) are filled from The Odds API `/scores` as *provisional* rows, so the model trains on last night's games. It only calls `/scores` for a league whose round is over, or whose oldest missing result is about to leave the API's 3-day window: about 2 credits per league per round. Provisional rows are dropped once the official source publishes the match.
2. Refits Dixon-Coles for all five leagues.
3. Fetches fresh odds, 2 credits per competition. It first checks the free `/events` list, and only pays for competitions with a fixture kicking off in the pick window (1–36 hours away). In October 2026 that was 90 credits for the five leagues instead of 250. See **Credit budget** below.
4. Keeps outcomes priced **1.75–2.25** with **EV ≥ +3.5%** and kick-off 1–36 hours away. It ranks them by **EV × P_model** and sends the top 1–2 (0 if nothing qualifies).
5. Never sends a fixture twice. Only one pick per match is allowed, because a home win and an under on the same game are correlated. The cap is 2 per local calendar day, even if the job runs more than once.

Each message carries the match, local kick-off time, selection, best soft price with its bookmaker,
engine probability and fair odds, EV, a quarter-Kelly stake (as a share of bankroll and in euro on `BANKROLL`), and a two-sentence rationale. From `BANKROLL_START` on, settled picks compound the bankroll, so the stakes follow it; the weekly report shows the bankroll in euro. The last message of the day also shows the running track record.

**The rationale.** It is built from facts the engine computed: last-five form,
the model's expected goals, defensive rank, and the shots-on-target trend.
football-data has no xG, so the model's expected goals and shots on target
stand in for it. With `ANTHROPIC_API_KEY` set, Claude (`claude-opus-5`, low
effort) writes the two sentences under a "use only these facts" instruction,
with server-side refusal fallback enabled. Without a key, or if the call
fails, a deterministic template writes them.

**The track record.** Each pick is graded the day after the match from The Odds API's results endpoint (2 credits per competition with a pending pick), or from football-data when credits are short. Once football-data publishes the closing prices, the pick also gets its **CLV against the de-vigged closing line**. That is Pinnacle's close when present; the 2026-27 files dropped it, so the market-average close is used instead. After 50–100 picks, the CLV tells you whether the edge is real, long before profit does.

**Reporting.** Every Monday (`REPORT_WEEKDAY`, 0 = Monday, -1 = off), the agent posts a summary. It covers the week and all-time results, P/L at flat 1-unit stakes and at the suggested Kelly stakes, average odds, EV and CLV, a breakdown by competition, market and month, and the last 10 picks with ✅/❌/⏳. A verdict line is based on CLV. The full history comes attached as `picks_history.csv`, which opens in Excel or Google Sheets. On demand: `python main.py agent report [--send] [--days 30] [--csv file.csv]`, or **Run workflow → mode: report** on GitHub. `agent history` lists each pick.

**Once a day, even with retries.** Every run records itself. A second run on the same local day (a backup cron, or a re-run) stops before spending any credits, unless it is started with `--force`. The "no pick today" notice and the weekly report are also sent at most once. A failed Telegram send leaves the day open, so the next backup retries it.

### Setup

1. Create a bot: message [@BotFather](https://t.me/BotFather), send `/newbot`, and copy the token.
2. Get your chat id: send any message to the bot, then open `https://api.telegram.org/bot<TOKEN>/getUpdates` and read `message.chat.id`. For a channel, add the bot as an admin and use `@channelname` or the channel's `-100…` id.
3. Put `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` and `ODDS_API_KEY` in `.env` (see `.env.example`).
4. Check the connection with `python main.py agent test-telegram`, and preview a run with `python main.py agent run --dry-run`.

### Running it every day

| Where | How |
|---|---|
| Local machine or server | `python main.py agent schedule` runs every day at `RUN_TIME` in `TIMEZONE` (APScheduler). Add `--run-now` to also run once immediately |
| Docker | `docker compose up -d --build` runs the scheduler, with the database in `./data` |
| GitHub Actions | `.github/workflows/football-agent.yml` runs daily at 07:41 UTC, with backups at 09:23 and 11:07 that do nothing once the day is done (GitHub often starts top-of-the-hour schedules late, or skips them). It can also be started by hand in `run`, `dry-run`, `report` or `closing` mode. Add the secrets it lists. The database is carried between runs in the Actions cache, and GitHub evicts that cache after 7 days without a run |
| cron | `0 10 * * * cd /path/football_ev_engine && python main.py agent run` |

**Closing line (CLV).** football-data's closing prices cover 1X2 and Over/Under 2.5 in the club leagues for free. `python main.py agent closing` covers only the rest: national teams and other totals lines. An external scheduler (cron-job.org) starts it hourly from 11:20 to 21:20 Rome time, with a `workflow_dispatch` in `closing` mode; GitHub's own hourly schedule ran only 4–5 of 11 slots a day, hours late. For each pick (sent or sandbox) kicking off within 70 minutes, it fetches that event's market and stores the de-vigged closing probability and `clv = price × closing fair probability − 1`. It falls back to the soft-book consensus when Pinnacle doesn't quote the line. Each pick costs 1 credit, or 2 when the line is only quoted under `alternate_totals`. The snapshot is taken 10–70 minutes before kick-off, so it is a close proxy for the closing line, not the final price. Settlement keeps it, and football-data's close only fills picks the snapshot missed. The weekly report shows the average CLV and the share of picks that beat the close.

### Credit budget

The free plan gives 500 credits a month, reset on the 1st. October 2026 used about 14.5 a day before these limits. With them, a typical month should come to roughly 250:

| Call | Cost | When |
|---|---|---|
| Odds (`/odds`) | 2 per competition | Only for competitions with a fixture 1–36 h away (the free `/events` list decides) |
| Results (`/scores`) | 2 per competition | Settling sent picks first, then fresh results once a round is over |
| Closing line | 1 per pick | National-team picks and totals lines other than 2.5 only |
| Sports and events lists | free | Every run |

Everything except the odds is optional. It only spends credits above a reserve of `ODDS_API_DAILY_RESERVE` (12) for every day left in the month, so the daily picks can't run dry before the reset. Skipped results come from football-data a day or two later, for free. The client also refuses any call that would leave fewer than `ODDS_API_MIN_REMAINING` (20).

### What the backtest says about these rules

These are the agent's exact rules, run walk-forward over 2024-25 and 2025-26 on
all five leagues. Stakes are 1 unit on Bet365 prices, with the default model
weight of 0.35:

| Picks | Hit rate | Yield | Avg CLV |
|---|---|---|---|
| 277 | 46.2% | −8.1% | −4.4% |

At every model weight tested (0.2–1.0), CLV comes out around −4.5%. That is
about the soft book's margin, so the chosen prices are no better than random
ones. Live, the agent takes the best price across ~16 bookmakers rather than
Bet365 alone, which helps somewhat. Still, treat the first weeks as a paper
trial, and let the recorded CLV decide.

## Tests

```bash
cd football_ev_engine
pytest -q
```

There are 136 tests. They run offline: HTTP is mocked with `respx`, and a
synthetic league generator (`tests/synthetic.py`) produces files in the
football-data and Odds API formats. `tests/test_cli.py` runs every command from
start to finish.

## Known limits

* **Bookmaker keys.** The default soft books are the ~16 mainstream European books The Odds API returns for `regions=eu` (William Hill, Unibet, Betclic, Winamax, Tipico, Codere and others; see `soft_bookmakers` in `src/config.py`). Bet365 is not offered there. Exchanges and offshore books are left out. To bet only where you hold an account (for example ADM-licensed books in Italy), set `SOFT_BOOKMAKERS='["codere_it","williamhill",...]'`.
* **Promoted teams** can't be priced by Dixon-Coles until they have played in the league. For those fixtures the engine uses the Pinnacle price alone, or skips them if there is none.
* **Correlated bets.** Several bets on one match (e.g. home win and under 2.5) are each staked on their own. The 2.5% cap limits the exposure, but the stakes are not jointly optimised.
* **Kick-off timing.** The historical "pre-match" odds were collected a day or two before kick-off (football-data's convention), so live execution at other times will differ.
