"""Command line: `python -m sf_radar <command>`."""

from __future__ import annotations

import argparse
import logging
import sys

from sf_radar.config import Settings, load_registry
from sf_radar.http import HttpClient
from sf_radar.logging_setup import setup_logging
from sf_radar.pipeline import ingest
from sf_radar.storage.db import connect
from sf_radar.storage.repository import Repository

log = logging.getLogger("sf_radar")


def _cmd_ingest(args: argparse.Namespace, settings: Settings) -> int:
    registry = load_registry(settings.sources_path)
    only = set(args.source) if args.source else None
    if only:
        unknown = only - {s.id for s in registry.sources}
        if unknown:
            log.error("unknown source(s): %s", ", ".join(sorted(unknown)))
            return 2
    repo = Repository(connect(settings.db_path))
    with HttpClient(settings.user_agent, settings.http_timeout_s) as http:
        report = ingest(registry, repo, http, only=only)
    print(
        f"run {report.run_id}: {report.status} | fetched {report.total('fetched')} | "
        f"new {report.total('new')} | duplicates {report.total('duplicate')} | "
        f"failed sources {sum(not r.ok for r in report.results)}"
    )
    return 0 if report.status != "failed" else 1


def _cmd_sources(args: argparse.Namespace, settings: Settings) -> int:
    repo = Repository(connect(settings.db_path))
    repo.sync_sources(load_registry(settings.sources_path).sources)
    print(f"{'source':22} {'on':3} {'tier':4} {'status':13} {'fails':5} {'items':5}  last success / error")
    for r in repo.source_health():
        detail = r["last_error"] if r["last_status"] == "error" else (r["last_success_at"] or "-")
        print(
            f"{r['id']:22} {'y' if r['enabled'] else 'n':3} {r['tier']:<4} {r['last_status'] or 'never':13} "
            f"{r['consecutive_failures']:<5} {r['items_total']:<5}  {detail}"
        )
    return 0


def _cmd_stats(args: argparse.Namespace, settings: Settings) -> int:
    repo = Repository(connect(settings.db_path))
    print("items by status:", repo.item_counts() or "{}")
    for row in repo.items_by_status("new", limit=args.limit):
        print(f"  {(row['published_at'] or '')[:10]}  {row['source_id']:20} {row['title'][:100]}")
    return 0


def _cmd_releases(args: argparse.Namespace, settings: Settings) -> int:
    repo = Repository(connect(settings.db_path))
    for r in repo.upcoming_releases():
        print(f"{r['release_name']:12} {r['scope']:40} {r['first_start'][:10]} -> {r['last_end'][:10]}  ({r['instances']} istanze)")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="sf-radar", description="Salesforce intelligence & alerting pipeline")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("ingest", help="read every enabled source and store new items")
    p.add_argument("--source", action="append", help="only this source id (repeatable; also runs disabled ones)")
    p.set_defaults(func=_cmd_ingest)

    sub.add_parser("sources", help="health of every source").set_defaults(func=_cmd_sources)

    p = sub.add_parser("stats", help="item counts and the latest new items")
    p.add_argument("--limit", type=int, default=20)
    p.set_defaults(func=_cmd_stats)

    sub.add_parser("releases", help="upcoming major release windows").set_defaults(func=_cmd_releases)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    settings = Settings()
    setup_logging(settings.log_level, settings.log_json)
    try:
        return int(args.func(args, settings))
    except Exception:
        log.exception("command %s failed", args.command)
        return 1


if __name__ == "__main__":
    sys.exit(main())
