"""Settings for the daily Telegram agent.

The agent reads the same ``.env`` as the CLI. ``MIN_ODDS``, ``MAX_ODDS`` and
``MIN_EV`` are shared names, so values set there apply to both; only the
code defaults differ (the agent's odds window is 1.75-2.25 and its EV floor
3.5%).
"""

from __future__ import annotations

from datetime import date
from functools import lru_cache
from zoneinfo import ZoneInfo

from pydantic import Field, field_validator

from src.config import Settings


class AgentSettings(Settings):
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""

    min_odds: float = 1.75
    max_odds: float = 2.25
    min_ev: float = 0.035
    # The odds window already implies P > 0.46 at +3.5% EV, so no separate floor.
    min_model_prob: float = 0.0
    max_daily_picks: int = Field(2, ge=0, le=2)

    timezone: str = "Europe/Rome"
    run_time: str = "10:00"  # local time for the scheduler
    # Only fixtures kicking off between MIN_LEAD_MINUTES and PICK_HORIZON_HOURS from now.
    pick_horizon_hours: int = Field(36, gt=0)
    min_lead_minutes: int = Field(60, ge=0)
    notify_no_picks: bool = True
    # Weekly summary + CSV on this local weekday (0 = Monday); -1 disables it.
    report_weekday: int = Field(0, ge=-1, le=6)

    # Stakes in euro: BANKROLL (shared setting, default 1000) is the starting
    # capital. From BANKROLL_START on, settled picks compound it, so the Kelly
    # stake follows the bankroll; before that (or unset) it stays fixed.
    bankroll_start: date | None = None

    # "goals": the Dixon-Coles 1X2 and goal totals picks. "props": total
    # cards picks from ESPN statistics (src/agent/props_runner.py).
    strategy: str = "goals"
    props_matches_per_day: int = Field(10, ge=0)  # fixtures whose cards odds are bought (2 credits each)
    props_leagues: list[str] = ["I1"]  # leagues bet on (football-data codes); the model learns from all five
    props_model_weight: float = Field(0.5, ge=0, le=1)  # model vs Pinnacle in the blended probability
    props_min_ev: float = 0.05
    props_min_odds: float = 1.30
    props_max_odds: float = 2.50
    props_regions: str = "eu,uk"  # eu has Pinnacle; uk most of the books that price cards
    props_soft_bookmakers: list[str] = [
        "paddypower", "betway", "leovegas", "williamhill", "skybet", "ladbrokes_uk", "coral", "virginbet",
        "livescorebet", "betfred_uk", "unibet_uk", "unibet_fr", "unibet_nl", "unibet_se", "sport888", "betvictor",
        "boylesports", "grosvenor", "casumo", "betano_uk", "betsson", "nordicbet", "marathonbet",
        "coolbet", "tipico_de", "codere_it",
    ]
    props_test_mode: bool = True  # label props picks as a test until the head-to-head is in
    props_multiple: bool = True  # also send the day's picks combined when there are two or more

    # Reasoning: Claude writes it when a key is configured, otherwise a template does.
    anthropic_api_key: str = ""
    reasoning_model: str = "claude-opus-5"
    reasoning_language: str = "English"

    @field_validator("timezone")
    @classmethod
    def _tz(cls, v: str) -> str:
        ZoneInfo(v)  # raises for unknown zones
        return v

    @field_validator("run_time")
    @classmethod
    def _hhmm(cls, v: str) -> str:
        h, _, m = v.partition(":")
        if not (h.isdigit() and m.isdigit() and 0 <= int(h) < 24 and 0 <= int(m) < 60):
            raise ValueError("RUN_TIME must be HH:MM")
        return v

    @field_validator("strategy")
    @classmethod
    def _strategy(cls, v: str) -> str:
        if v not in ("goals", "props"):
            raise ValueError("STRATEGY must be 'goals' or 'props'")
        return v

    @property
    def record_markets(self) -> tuple[str, ...]:
        """Markets the running strategy is judged on; picks of retired ones are archived."""
        return ("cards",) if self.strategy == "props" else ("h2h", "totals")

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    @property
    def telegram_configured(self) -> bool:
        return bool(self.telegram_bot_token and self.telegram_chat_id
                    and self.telegram_bot_token != "your_telegram_bot_token")

    @property
    def llm_reasoning(self) -> bool:
        return bool(self.anthropic_api_key)


@lru_cache
def get_agent_settings() -> AgentSettings:
    return AgentSettings()
