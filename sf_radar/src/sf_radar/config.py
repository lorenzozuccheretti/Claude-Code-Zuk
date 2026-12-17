"""Runtime settings (environment) and the source registry (YAML)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, model_validator

PROJECT_ROOT = Path(__file__).resolve().parents[2]

SourceKind = Literal["rss", "google_news", "trust_messages", "trust_releases"]


class SourceConfig(BaseModel):
    id: str = Field(pattern=r"^[a-z0-9_]+$")
    name: str
    kind: SourceKind
    url: str | None = None
    query: str | None = None
    tier: int = Field(default=2, ge=1, le=3)
    enabled: bool = True
    fallback: str | None = None

    @model_validator(mode="after")
    def _target_present(self) -> "SourceConfig":
        if self.kind == "google_news":
            if not self.query:
                raise ValueError(f"source {self.id}: google_news needs 'query'")
            self.query = " ".join(self.query.split())
        elif not self.url:
            raise ValueError(f"source {self.id}: kind {self.kind} needs 'url'")
        return self


class RegistryDefaults(BaseModel):
    google_news_window_days: int = Field(default=7, ge=1, le=30)
    max_items_per_source: int = Field(default=60, ge=1, le=500)


class SourceRegistry(BaseModel):
    defaults: RegistryDefaults = RegistryDefaults()
    sources: list[SourceConfig]

    @model_validator(mode="after")
    def _consistent(self) -> "SourceRegistry":
        ids = [s.id for s in self.sources]
        dupes = {i for i in ids if ids.count(i) > 1}
        if dupes:
            raise ValueError(f"duplicate source ids: {sorted(dupes)}")
        for s in self.sources:
            if s.fallback and s.fallback not in ids:
                raise ValueError(f"source {s.id}: unknown fallback {s.fallback}")
        return self

    def get(self, source_id: str) -> SourceConfig:
        for s in self.sources:
            if s.id == source_id:
                return s
        raise KeyError(source_id)


def load_registry(path: Path) -> SourceRegistry:
    with path.open(encoding="utf-8") as fh:
        return SourceRegistry.model_validate(yaml.safe_load(fh))


def _env_path(name: str, default: Path) -> Path:
    value = os.environ.get(name)
    return Path(value).expanduser() if value else default


@dataclass(frozen=True)
class Settings:
    db_path: Path = field(default_factory=lambda: _env_path("SF_RADAR_DB", PROJECT_ROOT / "data" / "sf_radar.db"))
    sources_path: Path = field(
        default_factory=lambda: _env_path("SF_RADAR_SOURCES", PROJECT_ROOT / "config" / "sources.yaml")
    )
    http_timeout_s: float = field(default_factory=lambda: float(os.environ.get("SF_RADAR_HTTP_TIMEOUT", "25")))
    keywords_path: Path = field(
        default_factory=lambda: _env_path("SF_RADAR_KEYWORDS", PROJECT_ROOT / "config" / "keywords.yaml")
    )
    # LLM: "groq" (default, free plan), "gemini", "openrouter" or "none" (extractive only).
    llm_provider: str = field(default_factory=lambda: os.environ.get("SF_RADAR_LLM_PROVIDER", "groq"))
    llm_model: str | None = field(default_factory=lambda: os.environ.get("SF_RADAR_LLM_MODEL") or None)
    llm_batch_size: int = field(default_factory=lambda: int(os.environ.get("SF_RADAR_LLM_BATCH", "5")))
    llm_max_items: int = field(default_factory=lambda: int(os.environ.get("SF_RADAR_LLM_MAX_ITEMS", "60")))
    output_dir: Path = field(default_factory=lambda: _env_path("SF_RADAR_OUTPUT", PROJECT_ROOT / "output" / "digests"))
    min_score: int = field(default_factory=lambda: int(os.environ.get("SF_RADAR_MIN_SCORE", "40")))
    timezone: str = field(default_factory=lambda: os.environ.get("SF_RADAR_TZ", "Europe/Rome"))
    # An honest client name: sources that refuse automated clients are read
    # through other channels, never by pretending to be a browser.
    user_agent: str = "sf-radar/0.2 (+automated news digest; github.com)"
    log_level: str = field(default_factory=lambda: os.environ.get("SF_RADAR_LOG_LEVEL", "INFO"))
    log_json: bool = field(default_factory=lambda: os.environ.get("SF_RADAR_LOG_JSON", "") == "1")
