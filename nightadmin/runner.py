"""The nightly orchestration: quarantine, collect, read, summarize, report."""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .cleanup import (
    CleanupPlan,
    CleanupResult,
    Policy,
    Quarantine,
    execute,
    fallback_decisions,
    llm_decisions,
    roots_from_config,
    scan_candidates,
)
from .config import Config
from .llm import Ollama
from .news import NewsDigest
from .news import collect as collect_news
from .report import ReportContext, health, human_bytes, human_duration, render, to_json
from .state import State
from .system import Snapshot, collect as collect_system

log = logging.getLogger("nightadmin")
MiB = 1024**2
REPORT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}_\d{6}\.md$")


@dataclass
class RunOutcome:
    mode: str = "dry-run"
    report_path: Path | None = None
    json_path: Path | None = None
    summary: str = ""
    errors: list[str] = field(default_factory=list)


def run(
    cfg: Config,
    *,
    dry_run: bool | None = None,
    no_news: bool = False,
    no_cleanup: bool = False,
) -> RunOutcome:
    started = datetime.now()
    started_mono = time.monotonic()
    general = cfg.section("general")
    deadline = started_mono + int(general["max_runtime_minutes"]) * 60

    cfg.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    cfg.log_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    cfg.report_dir.mkdir(parents=True, exist_ok=True)

    cleanup_enabled = not no_cleanup and bool(cfg.section("cleanup")["enabled"])
    news_enabled = not no_news and bool(cfg.section("news")["enabled"])
    apply = bool(cfg.section("cleanup")["apply"])
    if dry_run is not None:
        apply = not dry_run
    mode = "apply" if (apply and cleanup_enabled) else "dry-run"
    if not cleanup_enabled:
        mode = "dry-run"

    outcome = RunOutcome(mode=mode)
    state = State(cfg.state_db)
    state.prune_seen(60)
    run_id = state.start_run(mode, cfg.model)
    log.info("run %s started (mode=%s, model=%s)", run_id, mode, cfg.model)

    errors: list[str] = []
    news: NewsDigest | None = None
    plan: CleanupPlan | None = None
    cleanup: CleanupResult | None = None
    quarantine = Quarantine(cfg.quarantine_dir, int(general["quarantine_days"]))

    # An old quarantine is purged before measuring the disk, so the report
    # reflects the state the machine will actually be in.
    purged_sessions = purged_bytes = 0
    if cleanup_enabled and apply:
        try:
            purged_sessions, purged_bytes = quarantine.purge()
            if purged_sessions:
                log.info(
                    "purged %s quarantine session(s), %s",
                    purged_sessions,
                    human_bytes(purged_bytes),
                )
        except OSError as exc:
            errors.append(f"quarantine purge failed: {exc}")

    try:
        snapshot = collect_system(cfg.data)
    except Exception as exc:  # noqa: BLE001
        errors.append(f"system collection failed: {exc}")
        snapshot = _minimal_snapshot(exc)

    client = Ollama(
        base_url=str(cfg.section("llm")["base_url"]),
        model=cfg.model,
        timeout=float(cfg.section("llm")["timeout_seconds"]),
    )
    llm_ok, llm_detail = client.available()
    if not llm_ok:
        log.warning("LLM unavailable: %s", llm_detail)
    else:
        log.info("LLM ready: %s", llm_detail)

    # -- cleanup ------------------------------------------------------------
    if cleanup_enabled:
        cleanup_cfg = cfg.section("cleanup")
        try:
            plan, cleanup = _cleanup_phase(
                cfg,
                client,
                llm_ok,
                llm_detail,
                quarantine,
                apply=apply,
                deadline=deadline,
            )
            cleanup.purged_sessions = purged_sessions
            cleanup.purged_bytes = purged_bytes
            log.info(
                "cleanup: %s entries, %s%s",
                len(cleanup.moved),
                human_bytes(cleanup.moved_bytes),
                " (dry run)" if cleanup.dry_run else "",
            )
        except Exception as exc:  # noqa: BLE001
            errors.append(f"cleanup phase failed: {exc}")
            log.exception("cleanup phase failed")

    # Refresh disk numbers so the report shows the post-cleanup reality.
    try:
        usage = shutil.disk_usage("/")
        for disk in snapshot.disks:
            if disk.mount == "/":
                disk.used, disk.free, disk.total = usage.used, usage.free, usage.total
    except OSError as exc:
        errors.append(f"post-cleanup disk probe failed: {exc}")

    # -- news ---------------------------------------------------------------
    if news_enabled:
        try:
            news = collect_news(
                cfg.data,
                client,
                seen_urls=state.recent_seen_urls(days=3),
                deadline=deadline,
            )
            state.mark_seen([(item.link, item.title) for item in news.items])
            log.info(
                "news: %s stories from %s items (%s LLM)",
                len(news.stories),
                news.fresh,
                "with" if news.llm_used else "without",
            )
        except Exception as exc:  # noqa: BLE001
            errors.append(f"news phase failed: {exc}")
            log.exception("news phase failed")

    # -- report -------------------------------------------------------------
    finished = datetime.now()
    disk_root = next((d for d in snapshot.disks if d.mount == "/"), None)
    ctx = ReportContext(
        started_at=started,
        finished_at=finished,
        mode=mode,
        model=cfg.model,
        snapshot=snapshot,
        news=news,
        plan=plan,
        cleanup=cleanup,
        previous=state.previous_run(run_id),
        warnings=[],
        errors=errors,
        config_path=cfg.path,
        news_enabled=news_enabled,
        cleanup_enabled=cleanup_enabled,
        quarantine_dir=cfg.quarantine_dir,
        quarantine_days=int(general["quarantine_days"]),
        disk_warn_percent=int(cfg.section("system")["disk_warn_percent"]),
        memory_warn_percent=int(cfg.section("system")["memory_warn_percent"]),
    )
    _, findings = health(ctx)
    ctx.warnings = findings

    markdown = render(ctx)
    stamp = finished.strftime("%Y-%m-%d_%H%M%S")
    report_path = cfg.report_dir / f"{stamp}.md"
    json_path = cfg.report_dir / f"{stamp}.json"
    _write_atomic(report_path, markdown)
    _write_atomic(json_path, json.dumps(to_json(ctx), indent=2) + "\n")
    _update_latest(cfg.report_dir, report_path)
    _prune_reports(cfg.report_dir, int(general["keep_reports"]))
    outcome.report_path = report_path
    outcome.json_path = json_path

    disk_used = disk_root.used if disk_root else None
    disk_total = disk_root.total if disk_root else None
    state.finish_run(
        run_id,
        report_path=str(report_path),
        news_items=len(news.items) if news else 0,
        quarantined_entries=len(cleanup.moved) if cleanup else 0,
        quarantined_bytes=cleanup.moved_bytes if cleanup else 0,
        disk_used=disk_used,
        disk_total=disk_total,
        error="; ".join(errors) if errors else None,
    )

    outcome.errors = errors
    outcome.summary = _summary_line(ctx)
    log.info(
        "run %s finished in %s — %s",
        run_id,
        human_duration((finished - started).total_seconds()),
        outcome.summary,
    )
    if bool(general.get("notify", True)):
        _notify(outcome.summary, has_errors=bool(errors))
    state.close()
    return outcome


def _cleanup_phase(
    cfg: Config,
    client: Ollama,
    llm_ok: bool,
    llm_detail: str,
    quarantine: Quarantine,
    *,
    apply: bool,
    deadline: float,
) -> tuple[CleanupPlan, CleanupResult]:
    cleanup_cfg = cfg.section("cleanup")
    roots = roots_from_config(cleanup_cfg)
    if not roots:
        return (
            CleanupPlan([], False, "no configured cleanup roots exist on this machine"),
            CleanupResult(dry_run=not apply),
        )

    remaining = deadline - time.monotonic()
    scan_budget = max(5.0, min(120.0, remaining))
    candidates, seen_count, scan_seconds = scan_candidates(
        roots,
        max_candidates=int(cfg.section("llm")["max_candidates"]),
        time_budget=scan_budget,
        max_entry_bytes=int(cleanup_cfg["max_megabytes_per_run"]) * MiB or None,
    )
    log.info("cleanup scan: %s candidates of %s entries in %.1fs", len(candidates), seen_count, scan_seconds)

    decisions = []
    llm_error: str | None = None
    llm_used = False
    if candidates:
        if llm_ok:
            decisions, llm_error = llm_decisions(
                client,
                candidates,
                int(cleanup_cfg["max_megabytes_per_run"]),
            )
            llm_used = llm_error is None
            if llm_error:
                log.warning("cleanup planner failed: %s", llm_error)
        else:
            llm_error = llm_detail

        if not decisions and llm_error:
            if cleanup_cfg["fallback"] == "safe":
                decisions = fallback_decisions(
                    candidates,
                    "LLM unavailable; safe fallback on pre-vetted candidates",
                )
                log.info("cleanup: using deterministic safe fallback")
            else:
                log.info("cleanup: report-only fallback, nothing will be moved")

    plan = CleanupPlan(
        decisions=decisions,
        llm_used=llm_used,
        llm_error=llm_error,
        candidates_seen=seen_count,
        candidates_considered=len(candidates),
        scan_seconds=scan_seconds,
    )
    policy = Policy(roots, cleanup_cfg["protected"], cfg.quarantine_dir)
    result = execute(
        plan,
        policy,
        quarantine,
        dry_run=not apply,
        max_entries=int(cleanup_cfg["max_entries_per_run"]),
        max_bytes=int(cleanup_cfg["max_megabytes_per_run"]) * MiB,
    )
    if result.rejected:
        log.info("cleanup: policy rejected %s planned deletion(s)", len(result.rejected))
    return plan, result


def _minimal_snapshot(exc: Exception) -> Snapshot:
    import platform

    return Snapshot(
        collected_at=datetime.now().astimezone().isoformat(timespec="minutes"),
        hostname=platform.node() or "unknown",
        distro="unknown",
        kernel=platform.release(),
        uptime_seconds=0.0,
        load=(0.0, 0.0, 0.0),
        cpu_count=os.cpu_count() or 1,
        mem_total=0,
        mem_available=0,
        swap_total=0,
        swap_free=0,
        notes=[f"system collection failed: {exc}"],
    )


def _write_atomic(path: Path, content: str) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)


def _update_latest(report_dir: Path, report_path: Path) -> None:
    latest = report_dir / "latest.md"
    tmp = report_dir / ".latest.md.tmp"
    try:
        tmp.unlink(missing_ok=True)
        tmp.symlink_to(report_path.name)
        os.replace(tmp, latest)
    except OSError:
        # Symlinks can fail on odd filesystems; a regular copy still helps.
        try:
            shutil.copy2(report_path, latest)
        except OSError:
            pass


def _prune_reports(report_dir: Path, keep: int) -> None:
    if keep <= 0:
        return
    reports = sorted(p for p in report_dir.glob("*.md") if REPORT_RE.match(p.name))
    for old in reports[:-keep]:
        try:
            old.unlink()
            old.with_suffix(".json").unlink(missing_ok=True)
        except OSError:
            continue


def _summary_line(ctx: ReportContext) -> str:
    parts = []
    if ctx.cleanup:
        prefix = "would quarantine" if ctx.cleanup.dry_run else "quarantined"
        parts.append(f"{prefix} {human_bytes(ctx.cleanup.moved_bytes)}")
    if ctx.news:
        parts.append(f"{len(ctx.news.stories)} news stories")
    logs = ctx.snapshot.logs
    if logs.enabled and logs.issues:
        parts.append(f"{logs.error_groups} log error group(s)")
    if ctx.errors:
        parts.append(f"{len(ctx.errors)} error(s)")
    if not parts:
        parts.append("quiet night")
    return " · ".join(parts)


def _notify(summary: str, *, has_errors: bool) -> None:
    if not shutil.which("notify-send"):
        return
    title = "NightAdmin — errors" if has_errors else "NightAdmin — report ready"
    try:
        subprocess.run(
            ["notify-send", "-a", "NightAdmin", "-u", "normal", title, summary],
            check=False,
            timeout=8,
            capture_output=True,
        )
    except (OSError, subprocess.TimeoutExpired):
        pass
