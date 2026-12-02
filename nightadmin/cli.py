"""Command line interface for NightAdmin."""

from __future__ import annotations

import argparse
import logging
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path

from . import __version__
from .cleanup import Quarantine, roots_from_config
from .config import Config, ConfigError, default_config_path
from .llm import Ollama
from .news import fetch_all, select_items, summarize
from .report import human_bytes
from .runner import run
from .schedule import install as install_timer
from .schedule import status as timer_status
from .schedule import uninstall as uninstall_timer
from .system import collect as collect_system

log = logging.getLogger("nightadmin")


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def setup_logging(cfg: Config, verbose: bool) -> None:
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    root.handlers.clear()
    console = logging.StreamHandler(sys.stderr)
    console.setLevel(logging.DEBUG if verbose else logging.INFO)
    console.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
    root.addHandler(console)
    try:
        cfg.log_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        file_handler = RotatingFileHandler(
            cfg.log_dir / "nightadmin.log", maxBytes=1_000_000, backupCount=3
        )
        file_handler.setLevel(logging.DEBUG)
        file_handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
        )
        root.addHandler(file_handler)
    except OSError as exc:
        log.warning("cannot write log file: %s", exc)


def load_config(path: Path | None) -> Config:
    return Config.load(path)


def _print_config_hint(exc: Exception) -> None:
    print(f"Configuration error: {exc}", file=sys.stderr)
    print(f"Edit {default_config_path()} or run `nightadmin init`.", file=sys.stderr)


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def cmd_run(args: argparse.Namespace, cfg: Config) -> int:
    dry_run = None
    if args.dry_run:
        dry_run = True
    elif args.apply:
        dry_run = False
    outcome = run(
        cfg,
        dry_run=dry_run,
        no_news=args.no_news,
        no_cleanup=args.no_cleanup,
    )
    if outcome.report_path:
        print(f"Report: {outcome.report_path}")
        print(f"Summary: {outcome.summary}")
    for error in outcome.errors:
        print(f"error: {error}", file=sys.stderr)
    return 0 if outcome.report_path else 1


def cmd_cleanup(args: argparse.Namespace, cfg: Config) -> int:
    dry_run = False if args.apply else True
    outcome = run(cfg, dry_run=dry_run, no_news=True)
    if outcome.report_path:
        print(f"Report: {outcome.report_path}")
        print(f"Summary: {outcome.summary}")
    return 0 if outcome.report_path else 1


def cmd_news(args: argparse.Namespace, cfg: Config) -> int:
    news_cfg = cfg.section("news")
    limit = args.limit or int(news_cfg["max_total_items"])
    statuses, items = fetch_all(
        list(news_cfg["feeds"]),
        timeout=float(news_cfg.get("timeout_seconds", 20)),
        limit=int(news_cfg.get("max_items_per_feed", 8)),
    )
    selected, skipped, fetched = select_items(
        items,
        seen_urls=set(),
        max_total=limit,
        max_age_hours=int(news_cfg.get("max_age_hours", 48)),
    )
    client = Ollama(
        base_url=str(cfg.section("llm")["base_url"]),
        model=cfg.model,
        timeout=float(cfg.section("llm")["timeout_seconds"]),
    )
    ok, detail = client.available()
    if not ok:
        print(f"LLM unavailable: {detail}", file=sys.stderr)
    digest = summarize(selected, client, max_top=args.top)
    digest.feeds = statuses
    digest.fetched = fetched
    digest.fresh = len(selected)
    digest.skipped_seen = skipped
    if digest.llm_error:
        print(f"note: {digest.llm_error}", file=sys.stderr)
    for index, story in enumerate(digest.stories, start=1):
        print(f"{index}. {story.title}")
        if story.why:
            print(f"   {story.why}")
        for name, url in story.sources:
            print(f"   {name}: {url}")
    if digest.notable:
        print("\nAlso notable:")
        for line in digest.notable:
            print(f"- {line}")
    failed = [feed for feed in statuses if feed.error]
    print(
        f"\n{fetched} fetched · {len(selected)} new · "
        f"{len(digest.stories)} stories · {len(failed)} failed feed(s)",
        file=sys.stderr,
    )
    for feed in failed:
        print(f"  {feed.name}: {feed.error}", file=sys.stderr)
    return 0


def cmd_doctor(args: argparse.Namespace, cfg: Config) -> int:
    problems = 0
    print(f"NightAdmin {__version__} · python {sys.version.split()[0]}")
    print(f"Config: {cfg.path}{'' if cfg.path and cfg.path.exists() else ' (defaults)'}")
    print(f"Model:  {cfg.model}")
    print(f"Reports: {cfg.report_dir}")
    print(f"Data:    {cfg.data_dir}")

    for label, path in (("report", cfg.report_dir), ("data", cfg.data_dir)):
        try:
            path.mkdir(parents=True, exist_ok=True)
            probe = path / ".write-test"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
            print(f"[ok] {label} directory writable: {path}")
        except OSError as exc:
            print(f"[!!] {label} directory not writable: {path} ({exc})")
            problems += 1

    client = Ollama(
        base_url=str(cfg.section("llm")["base_url"]),
        model=cfg.model,
        timeout=10,
    )
    ok, detail = client.available()
    print(f"[{'ok' if ok else '!!'}] Ollama: {detail}")
    if not ok:
        problems += 1
        print("     start it with: systemctl --user start ollama   (or: ollama serve)")

    disk = shutil.disk_usage("/")
    print(
        f"[ok] Root disk: {human_bytes(disk.used)} used, "
        f"{human_bytes(disk.free)} free ({disk.used / disk.total * 100:.0f}%)"
    )

    snapshot = collect_system(cfg.data)
    print(
        f"[{'!!' if snapshot.failed_units else 'ok'}] systemd failed units: "
        f"{', '.join(snapshot.failed_units) if snapshot.failed_units else 'none'}"
    )
    # Failed units are reported but do not block the nightly run; the report
    # surfaces them every night until they are fixed.

    logs = snapshot.logs
    if logs.enabled:
        marker = "!!" if logs.critical_count else "ok"
        print(
            f"[{marker}] Logs: {len(logs.readable_sources)} readable source(s), "
            f"{logs.scanned_lines} lines, {logs.error_groups} error group(s), "
            f"{logs.warning_groups} warning group(s)"
        )
        for issue in logs.issues[:3]:
            print(f"     {issue.severity}: {issue.title} ({issue.count}×)")
        for source in logs.sources:
            if not source.readable:
                print(f"     skipped {source.path}: {source.note or 'unavailable'}")
    else:
        print("[--] Log scanning disabled")

    roots = roots_from_config(cfg.section("cleanup"))
    print(f"[ok] Cleanup roots that exist: {len(roots)}")
    for root in roots:
        print(f"     {root.category:<12} {root.path}")

    q = Quarantine(cfg.quarantine_dir, int(cfg.section("general")["quarantine_days"]))
    sessions = q.sessions()
    if sessions:
        print(f"[ok] Quarantine sessions: {len(sessions)} (oldest: {sessions[0].name})")
    else:
        print("[ok] Quarantine: empty")

    if args.offline:
        print("[--] Feed check skipped (--offline)")
    else:
        statuses, _ = fetch_all(
            list(cfg.section("news")["feeds"]),
            timeout=min(10.0, float(cfg.section("news").get("timeout_seconds", 20))),
            limit=3,
        )
        for feed in statuses:
            if feed.error:
                print(f"[!!] Feed {feed.name}: {feed.error}")
                problems += 1
            else:
                print(f"[ok] Feed {feed.name}: {feed.items} items")

    schedule = timer_status()
    print(
        f"[{'ok' if schedule.installed else '--'}] Timer: {schedule.enabled}, "
        f"{schedule.active}, next: {schedule.next_run}"
    )
    print(f"[ok] Notification tool: {'notify-send' if shutil.which('notify-send') else 'missing'}")

    print("\nDiagnosis: " + ("ready for tonight." if not problems else f"{problems} issue(s) to fix."))
    return 1 if problems else 0


def cmd_undo(args: argparse.Namespace, cfg: Config) -> int:
    name = args.session
    if "/" in name or "\\" in name or not name.strip():
        print("Refusing an unsafe session name.", file=sys.stderr)
        return 2
    quarantine = Quarantine(cfg.quarantine_dir, int(cfg.section("general")["quarantine_days"]))
    restored, total, problems = quarantine.restore(name)
    print(f"Restored {restored} entries ({human_bytes(total)}).")
    for problem in problems:
        print(f"  {problem}", file=sys.stderr)
    return 0 if restored or not problems else 1


def cmd_quarantine(args: argparse.Namespace, cfg: Config) -> int:
    days = int(cfg.section("general")["quarantine_days"])
    quarantine = Quarantine(cfg.quarantine_dir, days)
    if args.action == "purge":
        count, freed = quarantine.purge(dry_run=args.dry_run)
        verb = "Would purge" if args.dry_run else "Purged"
        print(f"{verb} {count} session(s), {human_bytes(freed)}.")
        return 0
    sessions = quarantine.sessions()
    if not sessions:
        print("Quarantine is empty.")
        return 0
    print(f"{'Session':<20} {'Age':>8} {'Size':>10}  Entries")
    now = datetime.now(timezone.utc)
    for session in sessions:
        import json

        manifest = json.loads((session / "manifest.json").read_text(encoding="utf-8"))
        created = datetime.fromisoformat(manifest["created_at"])
        age = (now - created).days
        size = sum(int(entry.get("bytes", 0)) for entry in manifest.get("entries", []))
        print(f"{session.name:<20} {age:>6}d {human_bytes(size):>12}  {len(manifest.get('entries', []))}")
    print(f"\nSessions are purged after {days} days. Restore one with `nightadmin undo <session>`.")
    return 0


def cmd_report(args: argparse.Namespace, cfg: Config) -> int:
    latest = cfg.report_dir / "latest.md"
    if not latest.exists():
        print("No report yet. Run `nightadmin run`.", file=sys.stderr)
        return 1
    if args.open:
        opener = shutil.which("xdg-open")
        if not opener:
            print("xdg-open not available.", file=sys.stderr)
            return 1
        subprocess.Popen([opener, str(latest.resolve())])
        print(f"Opened {latest.resolve()}")
        return 0
    print(latest.read_text(encoding="utf-8"))
    return 0


def cmd_init(args: argparse.Namespace, cfg: Config) -> int:
    target = default_config_path()
    if target.exists() and not args.force:
        print(f"Config already exists: {target}")
        return 0
    example = Path(__file__).resolve().parent.parent / "config.example.toml"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(example.read_text(encoding="utf-8"), encoding="utf-8")
    print(f"Wrote {target}")
    print("Set llm.model and cleanup.roots to match this machine, then run `nightadmin doctor`.")
    return 0


def cmd_schedule(args: argparse.Namespace, cfg: Config) -> int:
    if args.action == "install":
        service, timer, detail = install_timer(cfg.path)
        print(f"Installed {service}")
        print(f"Installed {timer}")
        if detail:
            print(detail)
        status = timer_status()
        print(f"Next run: {status.next_run}")
        return 0
    if args.action == "uninstall":
        print(uninstall_timer() or "Timer removed.")
        return 0
    status = timer_status()
    print(f"Unit: {status.timer_path}")
    print(f"Enabled: {status.enabled}")
    print(f"Active: {status.active}")
    print(f"Next run: {status.next_run}")
    return 0


# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="nightadmin",
        description="Local-LLM nightly tidy-up, news briefing, and system report.",
    )
    parser.add_argument("--config", type=Path, help="path to config.toml")
    parser.add_argument("-v", "--verbose", action="store_true")
    parser.add_argument("--version", action="version", version=f"nightadmin {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    run_parser = sub.add_parser("run", help="run the full nightly pipeline")
    mode = run_parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="plan and report, change nothing")
    mode.add_argument("--apply", action="store_true", help="force applying the cleanup")
    run_parser.add_argument("--no-news", action="store_true")
    run_parser.add_argument("--no-cleanup", action="store_true")

    cleanup_parser = sub.add_parser("cleanup", help="cleanup only (dry-run unless --apply)")
    cleanup_parser.add_argument("--apply", action="store_true")

    news_parser = sub.add_parser("news", help="fetch and summarize news now, print it")
    news_parser.add_argument("--limit", type=int, help="maximum items to summarize")
    news_parser.add_argument("--top", type=int, default=6)

    doctor = sub.add_parser("doctor", help="check this machine is ready")
    doctor.add_argument("--offline", action="store_true", help="skip feed checks")

    undo = sub.add_parser("undo", help="restore a quarantine session")
    undo.add_argument("session")

    quarantine = sub.add_parser("quarantine", help="inspect or purge the quarantine")
    quarantine.add_argument("action", choices=["list", "purge"])
    quarantine.add_argument("--dry-run", action="store_true")

    report = sub.add_parser("report", help="print the latest report")
    report.add_argument("--open", action="store_true")

    init = sub.add_parser("init", help="write a config.toml from the example")
    init.add_argument("--force", action="store_true")

    schedule = sub.add_parser("schedule", help="install or inspect the 03:00 timer")
    schedule.add_argument("action", choices=["install", "uninstall", "status"])

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        cfg = load_config(args.config)
    except ConfigError as exc:
        _print_config_hint(exc)
        return 2

    if args.command == "init":
        return cmd_init(args, cfg)

    setup_logging(cfg, args.verbose)
    commands = {
        "run": cmd_run,
        "cleanup": cmd_cleanup,
        "news": cmd_news,
        "doctor": cmd_doctor,
        "undo": cmd_undo,
        "quarantine": cmd_quarantine,
        "report": cmd_report,
        "schedule": cmd_schedule,
    }
    try:
        return commands[args.command](args, cfg)
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        return 130
    except Exception as exc:  # noqa: BLE001
        log.exception("unhandled error")
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
