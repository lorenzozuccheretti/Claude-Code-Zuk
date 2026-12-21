"""Command line: `python -m sf_radar <command>`."""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from sf_radar.analysis.analyzer import Analyzer, AnalyzeReport
from sf_radar.analysis.llm import client_from_env
from sf_radar.config import Settings, load_registry
from sf_radar.delivery.channels import DeliveryError, make_channel
from sf_radar.delivery.digest import Mode, build_digest
from sf_radar.filtering.prefilter import Prefilter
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


def _analyze(repo: Repository, settings: Settings, run_id: int | None) -> AnalyzeReport:
    llm = client_from_env(settings.llm_provider, settings.llm_model)
    try:
        analyzer = Analyzer(
            repo,
            Prefilter.from_yaml(settings.keywords_path),
            llm,
            batch_size=settings.llm_batch_size,
            max_items=settings.llm_max_items,
        )
        report = analyzer.run()
    finally:
        if llm is not None:
            llm.close()
    if run_id is not None:
        repo.record_run_llm_usage(
            run_id, report.analyzed_llm + report.analyzed_extractive, report.llm_calls, report.input_tokens, report.output_tokens
        )
    print(
        f"analysis: filtered out {report.filtered_out}/{report.scored} | LLM {report.analyzed_llm} | "
        f"extractive {report.analyzed_extractive} | not relevant {report.irrelevant} | "
        f"retirements changed {report.retirements_changed} | calls {report.llm_calls}"
        + (" | QUOTA EXHAUSTED" if report.quota_exhausted else "")
    )
    return report


def _cmd_analyze(args: argparse.Namespace, settings: Settings) -> int:
    repo = Repository(connect(settings.db_path))
    if args.requeue_extractive:
        print(f"requeued {repo.requeue_extractive()} items summarised without AI")
    _analyze(repo, settings, run_id=None)
    return 0


def _cmd_review(args: argparse.Namespace, settings: Settings) -> int:
    repo = Repository(connect(settings.db_path))
    for r in repo.latest_analyses(args.limit):
        print(f"[{r['category']}|{r['urgency']}|{r['relevance_score']}] {r['title_it']}  ({r['model']}, {r['source_id']})")
        print(f"   orig:    {r['original_title'][:120]}")
        print(f"   summary: {r['executive_summary']}")
        print(f"   action:  {r['action_item']}\n")
    return 0


def _cmd_run(args: argparse.Namespace, settings: Settings) -> int:
    registry = load_registry(settings.sources_path)
    repo = Repository(connect(settings.db_path))
    with HttpClient(settings.user_agent, settings.http_timeout_s) as http:
        report = ingest(registry, repo, http)
    print(f"run {report.run_id}: ingestion {report.status} | new {report.total('new')} | duplicates {report.total('duplicate')}")
    _analyze(repo, settings, run_id=report.run_id)
    return 0 if report.status != "failed" else 1


def _today(settings: Settings) -> date:
    return datetime.now(ZoneInfo(settings.timezone)).date()


def _auto_mode(repo: Repository, channel: str, today: date) -> Mode:
    """Weekly recap for the first digest of the week, daily otherwise.

    The recap is due from Monday and stays due until it goes out, so a Monday
    lost to a late or dropped scheduled run is caught up on the next weekday.
    """
    monday = today - timedelta(days=today.weekday())
    return "daily" if repo.weekly_sent_since(channel, monday) else "weekly"


def _channels(args: argparse.Namespace) -> list[str]:
    return [c.strip() for c in args.channels.split(",") if c.strip()]


def _cmd_due(args: argparse.Namespace, settings: Settings) -> int:
    """Print "due" if a digest still has to go out today on any channel, else "done"."""
    repo = Repository(connect(settings.db_path))
    today = _today(settings)
    due = today.weekday() < 5 and any(not repo.digest_handled_on(name, today.isoformat()) for name in _channels(args))
    print("due" if due else "done")
    return 0


def _cmd_digest(args: argparse.Namespace, settings: Settings) -> int:
    repo = Repository(connect(settings.db_path))
    today = _today(settings)
    if args.mode == "auto" and today.weekday() >= 5 and not args.force:
        print(f"{today}: weekend, no digest")
        return 0

    run_id = repo.latest_run_id() or repo.start_run()
    failures = 0
    for name in _channels(args):
        # An empty daily digest counts as handled, so a later backup run stays quiet;
        # an explicit weekly request is only blocked by a digest that really went out.
        done = repo.digest_sent_on if args.mode == "weekly" else repo.digest_handled_on
        if not args.dry_run and not args.force and done(name, today.isoformat()):
            print(f"{name}: today's digest already handled, skipping")
            continue
        mode: Mode = _auto_mode(repo, name, today) if args.mode == "auto" else args.mode
        digest = build_digest(repo, today, mode, channel=name, min_score=settings.min_score)
        if mode == "daily" and digest.is_empty and not args.force:
            print(f"{name}: nothing new, no daily digest")
            if not args.dry_run:
                repo.record_delivery(run_id, name, [], f"{today.isoformat()} daily empty", "skipped")
            continue
        if args.dry_run:
            path = make_channel("markdown", settings.output_dir).send(digest)
            print(f"{name}: DRY RUN, {len(digest.items)} items, subject: {digest.subject}\n  preview: {path.split(' ', 1)[1]}")
            continue
        try:
            artifact = make_channel(name, settings.output_dir).send(digest)
        except DeliveryError as exc:
            failures += 1
            log.error("%s delivery failed: %s", name, exc)
            repo.record_delivery(run_id, name, [], f"{today.isoformat()} {mode} failed", "failed", str(exc)[:500])
            continue
        ref = artifact.split(" ", 1)[1] if artifact.startswith(today.isoformat() + " ") else artifact
        repo.record_delivery(run_id, name, [i.item_id for i in digest.items], f"{today.isoformat()} {mode} {ref}", "sent")
        print(f"{name}: sent {mode} digest with {len(digest.items)} items ({digest.subject})")
    return 1 if failures else 0


def _cmd_deadlines(args: argparse.Namespace, settings: Settings) -> int:
    repo = Repository(connect(settings.db_path))
    rows = repo.retirements()
    if not rows:
        print("no retirements recorded yet")
    for r in rows:
        when = r["retirement_date"] or "data n.d."
        print(f"{when:10} [{r['date_confidence']:9}] {r['status']:9} {r['feature_name'][:60]:60} {r['product_area'] or ''}")
    return 0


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

    p = sub.add_parser("analyze", help="pre-filter and analyse queued items (LLM or extractive)")
    p.add_argument("--requeue-extractive", action="store_true", help="re-analyse items summarised without AI")
    p.set_defaults(func=_cmd_analyze)

    p = sub.add_parser("review", help="print the latest analyses (quality check)")
    p.add_argument("--limit", type=int, default=20)
    p.set_defaults(func=_cmd_review)
    sub.add_parser("run", help="ingest, then analyse").set_defaults(func=_cmd_run)
    p = sub.add_parser("digest", help="build and deliver the digest")
    p.add_argument("--mode", choices=["auto", "daily", "weekly"], default="auto",
                   help="auto: weekly recap first (Monday, or the next weekday if Monday was missed), then daily; nothing at weekends")
    p.add_argument("--channels", default="markdown", help="comma separated: markdown,email,slack,teams")
    p.add_argument("--dry-run", action="store_true", help="render a preview, send and record nothing")
    p.add_argument("--force", action="store_true", help="send even if empty, at weekends, or already sent today")
    p.set_defaults(func=_cmd_digest)

    p = sub.add_parser("due", help='print "due" if today\'s digest has not gone out yet, else "done"')
    p.add_argument("--channels", default="markdown", help="comma separated: markdown,email,slack,teams")
    p.set_defaults(func=_cmd_due)

    sub.add_parser("deadlines", help="retirements register, soonest first").set_defaults(func=_cmd_deadlines)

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
