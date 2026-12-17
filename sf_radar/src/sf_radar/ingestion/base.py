"""The adapter interface and the kind -> adapter registry."""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime, timezone
from time import struct_time
from typing import TYPE_CHECKING, ClassVar

from sf_radar.config import RegistryDefaults, SourceConfig
from sf_radar.http import HttpClient
from sf_radar.models import FetchOutcome

if TYPE_CHECKING:
    from sf_radar.storage.repository import SourceState


class ParseError(RuntimeError):
    """The source answered, but not with what the adapter expects."""


class SourceAdapter(ABC):
    kind: ClassVar[str]

    def __init__(self, source: SourceConfig, defaults: RegistryDefaults) -> None:
        self.source = source
        self.defaults = defaults

    @abstractmethod
    def fetch(self, http: HttpClient, state: "SourceState | None" = None) -> FetchOutcome:
        """Read the source. Raises FetchError (network) or ParseError (content)."""


_REGISTRY: dict[str, type[SourceAdapter]] = {}


def register(cls: type[SourceAdapter]) -> type[SourceAdapter]:
    _REGISTRY[cls.kind] = cls
    return cls


def get_adapter(source: SourceConfig, defaults: RegistryDefaults) -> SourceAdapter:
    # Importing the modules registers their adapters.
    from sf_radar.ingestion import google_news, rss, trust_api  # noqa: F401

    try:
        return _REGISTRY[source.kind](source, defaults)
    except KeyError as exc:
        raise ValueError(f"no adapter for kind {source.kind!r}") from exc


def struct_to_dt(value: struct_time | None) -> datetime | None:
    if not value:
        return None
    return datetime(*value[:6], tzinfo=timezone.utc)


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
