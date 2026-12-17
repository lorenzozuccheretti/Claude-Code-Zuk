"""Domain objects passed between ingestion, storage and analysis."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field


class RawItem(BaseModel):
    """One piece of news as read from a source, before any analysis."""

    source_id: str
    guid: str
    url: str
    title: str
    published_at: datetime | None = None
    publisher: str | None = None
    summary: str | None = None
    content: str | None = None


class ReleaseWindow(BaseModel):
    """A major release rolling out on a scope (Core, Marketing Cloud, ...)."""

    release_name: str  # "Spring '27"
    scope: str  # "Core", "Health Cloud", ...
    first_start: datetime
    last_end: datetime
    instances: int = Field(ge=0)


class FetchOutcome(BaseModel):
    """What one adapter returned for one source in one run."""

    items: list[RawItem] = []
    releases: list[ReleaseWindow] = []
    not_modified: bool = False
    etag: str | None = None
    last_modified: str | None = None
