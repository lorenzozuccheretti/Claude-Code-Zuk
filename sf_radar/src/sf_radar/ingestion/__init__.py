"""Source adapters: one per source kind, all behind the same interface."""

from sf_radar.ingestion.base import SourceAdapter, get_adapter

__all__ = ["SourceAdapter", "get_adapter"]
