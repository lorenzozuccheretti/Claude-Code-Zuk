"""Keyword scoring: cheap, explainable, and keeps the LLM inside its free quota."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field


class Rule(BaseModel):
    name: str
    weight: int
    pattern: str
    scope: Literal["all", "title"] = "all"


class PrefilterConfig(BaseModel):
    threshold: int = 2
    tier_base: dict[int, int] = Field(default_factory=lambda: {1: 2, 2: 0, 3: 1})
    require_title_signal: list[str] = []
    rules: list[Rule]


@dataclass(frozen=True)
class Verdict:
    score: int
    passed: bool
    matched: tuple[str, ...]


class Prefilter:
    def __init__(self, config: PrefilterConfig) -> None:
        self.config = config
        self._rules = [(r.name, r.weight, r.scope, re.compile(r.pattern, re.IGNORECASE)) for r in config.rules]

    @classmethod
    def from_yaml(cls, path: Path) -> "Prefilter":
        with path.open(encoding="utf-8") as fh:
            return cls(PrefilterConfig.model_validate(yaml.safe_load(fh)))

    def _match(self, title: str, body: str | None) -> list[tuple[str, int]]:
        hits = []
        for name, weight, scope, rx in self._rules:
            text = title if scope == "title" or not body else f"{title}\n{body[:4000]}"
            if rx.search(text):
                hits.append((name, weight))
        return hits

    def score(self, source_id: str, tier: int, title: str, body: str | None) -> Verdict:
        if source_id in self.config.require_title_signal:
            hits = self._match(title, None)
            if not any(w > 0 for _, w in hits):
                names = tuple(n for n, _ in hits)
                return Verdict(score=min(0, sum(w for _, w in hits)), passed=False, matched=names)
        else:
            hits = self._match(title, body)
        score = self.config.tier_base.get(tier, 0) + sum(w for _, w in hits)
        return Verdict(score=score, passed=score >= self.config.threshold, matched=tuple(n for n, _ in hits))
