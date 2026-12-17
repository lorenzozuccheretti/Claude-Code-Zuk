"""Provider-agnostic client for OpenAI-compatible chat completion APIs.

Free providers verified on 2026-12-11 (see docs): Groq (default), Gemini,
OpenRouter. Only the base URL, model, key variable and JSON mode differ.
"""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

log = logging.getLogger(__name__)


class LLMError(RuntimeError):
    """The call failed or returned something unusable; safe to retry later."""


class QuotaExceeded(LLMError):
    """The provider's (free) quota is used up for now: stop calling it this run."""


@dataclass(frozen=True)
class ProviderSpec:
    name: str
    base_url: str
    default_model: str
    key_env: str
    json_mode: str  # "json_schema" (strict) or "json_object"
    extra_body: dict[str, Any] = field(default_factory=dict)
    # Pause between calls so a tokens-per-minute cap is not hit in the first place.
    min_interval_s: float = 0.0


PROVIDERS: dict[str, ProviderSpec] = {
    # Free plan: 30 req/min, 1K req/day, 8K tokens/min, 200K tokens/day for gpt-oss-120b.
    # Strict json_schema supported; inference data not retained by default.
    "groq": ProviderSpec(
        name="groq",
        base_url="https://api.groq.com/openai/v1",
        default_model="openai/gpt-oss-120b",
        key_env="GROQ_API_KEY",
        json_mode="json_schema",
        extra_body={"reasoning_effort": "low"},
        min_interval_s=40.0,  # ~4K tokens per batch against an 8K tokens/minute cap
    ),
    # Free tier: content may be used by Google to improve its products (public news only here).
    "gemini": ProviderSpec(
        name="gemini",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        default_model="gemini-3.6-flash",
        key_env="GEMINI_API_KEY",
        json_mode="json_object",
    ),
    # Free ":free" models: 20 req/min, 50 req/day without purchased credits.
    "openrouter": ProviderSpec(
        name="openrouter",
        base_url="https://openrouter.ai/api/v1",
        default_model="openai/gpt-oss-120b:free",
        key_env="OPENROUTER_API_KEY",
        json_mode="json_object",
    ),
}


@dataclass
class Usage:
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0


@dataclass(frozen=True)
class Completion:
    data: dict[str, Any]
    input_tokens: int
    output_tokens: int


class LLMClient:
    """Chat completions with JSON output, retries on transient errors and 429 pacing."""

    def __init__(
        self,
        spec: ProviderSpec,
        api_key: str,
        model: str | None = None,
        timeout_s: float = 120.0,
        max_wait_s: float = 90.0,
        transport: httpx.BaseTransport | None = None,
        sleep: Any = time.sleep,
        clock: Any = time.monotonic,
        max_rate_waits: int = 8,
    ) -> None:
        self._clock = clock
        self._last_call: float | None = None
        self.max_rate_waits = max_rate_waits
        self.spec = spec
        self.model = model or spec.default_model
        self.max_wait_s = max_wait_s
        self.usage = Usage()
        self._sleep = sleep
        self._http = httpx.Client(
            base_url=spec.base_url,
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            timeout=timeout_s,
            transport=transport,
        )

    @property
    def label(self) -> str:
        return f"{self.spec.name}:{self.model}"

    def close(self) -> None:
        self._http.close()

    def _response_format(self, schema: dict[str, Any]) -> dict[str, Any]:
        if self.spec.json_mode == "json_schema":
            return {"type": "json_schema", "json_schema": {"name": "analysis", "strict": True, "schema": schema}}
        return {"type": "json_object"}

    def complete_json(
        self, system: str, user: str, schema: dict[str, Any], max_output_tokens: int = 4000, attempts: int = 3
    ) -> Completion:
        system_text = system
        if self.spec.json_mode != "json_schema":
            system_text += "\n\nJSON schema da rispettare:\n" + json.dumps(schema, ensure_ascii=False)
        body = {
            "model": self.model,
            "messages": [{"role": "system", "content": system_text}, {"role": "user", "content": user}],
            "response_format": self._response_format(schema),
            "max_completion_tokens": max_output_tokens,
            **self.spec.extra_body,
        }
        last_error = "no attempt made"
        attempt, rate_waits = 0, 0
        while attempt < attempts:
            attempt += 1
            if self._last_call is not None and self.spec.min_interval_s:
                gap = self.spec.min_interval_s - (self._clock() - self._last_call)
                if gap > 0:
                    self._sleep(gap)
            self._last_call = self._clock()
            try:
                resp = self._http.post("/chat/completions", json=body)
            except httpx.TransportError as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                self._sleep(min(2**attempt, 10))
                continue

            if resp.status_code == 429:
                # A short wait is a per-minute cap: wait and retry without using up an
                # attempt. A long one (or none) is the daily quota: stop for this run.
                wait = _retry_after_seconds(resp)
                if wait is None or wait > self.max_wait_s or rate_waits >= self.max_rate_waits:
                    raise QuotaExceeded(f"{self.label} rate limit: {resp.text[:200]}")
                rate_waits += 1
                attempt -= 1
                log.info("%s rate limited, waiting %.0fs", self.label, wait + 1)
                self._sleep(wait + 1)
                continue
            if resp.status_code in (401, 403):
                raise QuotaExceeded(f"{self.label} refused the key (HTTP {resp.status_code})")
            if resp.status_code >= 500:
                last_error = f"HTTP {resp.status_code}"
                self._sleep(min(2**attempt, 10))
                continue
            if resp.status_code != 200:
                raise LLMError(f"{self.label} HTTP {resp.status_code}: {resp.text[:300]}")

            payload = resp.json()
            usage = payload.get("usage") or {}
            self.usage.calls += 1
            self.usage.input_tokens += int(usage.get("prompt_tokens") or 0)
            self.usage.output_tokens += int(usage.get("completion_tokens") or 0)
            try:
                choice = payload["choices"][0]
                text = choice["message"]["content"] or ""
                data = json.loads(_strip_fences(text))
            except (KeyError, IndexError, TypeError, ValueError) as exc:
                last_error = f"unparseable output ({type(exc).__name__}); finish_reason={_finish(payload)}"
                continue
            return Completion(data, int(usage.get("prompt_tokens") or 0), int(usage.get("completion_tokens") or 0))
        raise LLMError(f"{self.label}: {last_error}")


def _finish(payload: dict[str, Any]) -> str | None:
    try:
        return payload["choices"][0].get("finish_reason")
    except (KeyError, IndexError, TypeError):
        return None


def _strip_fences(text: str) -> str:
    text = text.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1] if "\n" in text else ""
        text = text.rsplit("```", 1)[0]
    return text


def _retry_after_seconds(resp: httpx.Response) -> float | None:
    for header in ("retry-after", "x-ratelimit-reset-tokens", "x-ratelimit-reset-requests"):
        value = resp.headers.get(header)
        if not value:
            continue
        try:
            return float(value)
        except ValueError:
            seconds = _parse_duration(value)
            if seconds is not None:
                return seconds
    return None


def _parse_duration(value: str) -> float | None:
    """Groq style durations: '7.66s', '2m59.56s', '1h2m'."""
    import re

    parts = re.findall(r"(\d+(?:\.\d+)?)(ms|h|m|s)", value)
    if not parts:
        return None
    scale = {"h": 3600, "m": 60, "s": 1, "ms": 0.001}
    return sum(float(n) * scale[u] for n, u in parts)


def client_from_env(provider: str, model: str | None = None) -> LLMClient | None:
    """None when the provider is 'none' or its key is missing (extractive mode)."""
    if provider == "none":
        return None
    spec = PROVIDERS.get(provider)
    if spec is None:
        raise ValueError(f"unknown LLM provider {provider!r}; choose one of {sorted(PROVIDERS)} or 'none'")
    key = os.environ.get(spec.key_env, "").strip()
    if not key:
        log.warning("%s is not set: running in extractive mode (no LLM)", spec.key_env)
        return None
    return LLMClient(spec, key, model=model)
