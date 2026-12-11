"""Shared HTTP client: timeouts, bounded retries with backoff, conditional GET."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass

import httpx

log = logging.getLogger(__name__)

_RETRY_STATUS = {429, 500, 502, 503, 504}


class FetchError(RuntimeError):
    """A source could not be read. The message is safe to store and show."""


@dataclass(frozen=True)
class Response:
    status: int
    content: bytes
    etag: str | None
    last_modified: str | None

    @property
    def not_modified(self) -> bool:
        return self.status == 304


class HttpClient:
    def __init__(
        self,
        user_agent: str,
        timeout_s: float = 25.0,
        retries: int = 2,
        backoff_s: float = 1.5,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._retries = retries
        self._backoff_s = backoff_s
        self._client = httpx.Client(
            headers={"User-Agent": user_agent, "Accept": "application/rss+xml, application/xml, application/json, */*"},
            timeout=timeout_s,
            follow_redirects=True,
            transport=transport,
        )

    def __enter__(self) -> "HttpClient":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        self._client.close()

    def get(
        self,
        url: str,
        params: dict[str, str | int] | None = None,
        etag: str | None = None,
        last_modified: str | None = None,
    ) -> Response:
        headers: dict[str, str] = {}
        if etag:
            headers["If-None-Match"] = etag
        if last_modified:
            headers["If-Modified-Since"] = last_modified

        last_error = "unknown error"
        for attempt in range(self._retries + 1):
            try:
                resp = self._client.get(url, params=params, headers=headers)
            except httpx.TransportError as exc:
                last_error = f"{type(exc).__name__}: {exc}"
            else:
                if resp.status_code in (200, 304):
                    return Response(
                        status=resp.status_code,
                        content=resp.content,
                        etag=resp.headers.get("ETag"),
                        last_modified=resp.headers.get("Last-Modified"),
                    )
                last_error = f"HTTP {resp.status_code}"
                if resp.status_code not in _RETRY_STATUS:
                    break  # 403/404 will not change on retry
            if attempt < self._retries:
                delay = self._backoff_s * (2**attempt)
                log.debug("retrying %s in %.1fs after %s", url, delay, last_error)
                time.sleep(delay)
        raise FetchError(last_error)
