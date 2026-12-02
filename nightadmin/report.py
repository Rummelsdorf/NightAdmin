"""Markdown report rendering. News first, then the machine's health."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from .cleanup import CleanupPlan, CleanupResult
from .news import NewsDigest
from .state import RunRecord
from .system import Snapshot

GiB = 1024**3
MiB = 1024**2


def human_bytes(size: int | float | None) -> str:
    size = float(size or 0)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(size) < 1024 or unit == "TiB":
            return f"{size:.0f} {unit}" if unit in ("B", "KiB") else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TiB"


def human_duration(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    minutes, seconds = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m {seconds:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02d}m"


def esc(text: str) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ").strip()


def link(label: str, url: str) -> str:
    return f"[{esc(label)}](<{url}>)"


@dataclass
class ReportContext:
    started_at: datetime
    finished_at: datetime
    mode: str
    model: str
    snapshot: Snapshot
    news: NewsDigest | None
    plan: CleanupPlan | None
    cleanup: CleanupResult | None
    previous: RunRecord | None
    warnings: list[str]
    errors: list[str]
    config_path: Path | None = None
    news_enabled: bool = True
    cleanup_enabled: bool = True
    quarantine_dir: Path | None = None
    quarantine_days: int = 7
    disk_warn_percent: int = 85
    memory_warn_percent: int = 90


def render(ctx: ReportContext) -> str:
    snap = ctx.snapshot
    duration = (ctx.finished_at - ctx.started_at).total_seconds()
    level, findings = health(ctx)
    out: list[str] = []

    out.append(f"# NightAdmin report — {ctx.finished_at:%A, %d %B %Y}")
    out.append("")
    out.append(
        " · ".join(
            [
                f"**{ctx.finished_at:%H:%M}**",
                f"host `{snap.hostname}`",
                f"mode `{ctx.mode}`",
                f"model `{ctx.model}`",
                f"runtime {human_duration(duration)}",
            ]
        )
    )
    out.append("")
    out.append(f"**Health** {level}")
    out.append("")
    out.append(_headline_summary(ctx))
    out.append("")

    # -- 1. news ------------------------------------------------------------
    out.append("## 1. News — tech & AI")
    out.append("")
    if not ctx.news_enabled:
        out.append("_News collection is disabled, or was skipped with `--no-news`._")
    elif ctx.news is None:
        out.append("_News collection did not complete this time; see Diagnostics._")
    else:
        out.extend(_news_section(ctx.news))
    out.append("")

    # -- 2. system ----------------------------------------------------------
    out.append("## 2. Local system report")
    out.append("")
    out.extend(_health_section(snap))
    out.append("")
    out.extend(_logs_section(snap))
    out.append("")
    out.extend(_cleanup_section(ctx))
    out.append("")
    out.extend(_findings_section(findings, snap))
    out.append("")
    out.extend(_trend_section(ctx))
    out.append("")
    out.extend(_diagnostics_section(ctx))
    out.append("")

    return "\n".join(out).rstrip() + "\n"


# ---------------------------------------------------------------------------
# Sections
# ---------------------------------------------------------------------------


def _headline_summary(ctx: ReportContext) -> str:
    bits: list[str] = []
    if ctx.news and ctx.news.stories:
        bits.append(f"{len(ctx.news.stories)} top stories from {ctx.news.fresh} new items")
    if ctx.cleanup:
        if ctx.cleanup.dry_run:
            bits.append(
                f"would quarantine {human_bytes(ctx.cleanup.moved_bytes)} "
                f"in {len(ctx.cleanup.moved)} entries (dry run)"
            )
        else:
            bits.append(
                f"quarantined {human_bytes(ctx.cleanup.moved_bytes)} "
                f"in {len(ctx.cleanup.moved)} entries"
            )
    logs = ctx.snapshot.logs
    if logs.enabled and logs.issues:
        if logs.critical_count:
            bits.append(f"{logs.critical_count} critical log issue(s)")
        elif logs.error_groups:
            bits.append(f"{logs.error_groups} log error group(s)")
    if ctx.errors:
        bits.append(f"{len(ctx.errors)} error(s) — see diagnostics")
    return "> " + " · ".join(bits) + "." if bits else "> Quiet night: nothing to report."


def health(ctx: ReportContext) -> tuple[str, list[str]]:
    cfg = ctx.snapshot
    findings: list[str] = []
    critical = False
    disk_warn = ctx.disk_warn_percent
    mem_warn = ctx.memory_warn_percent
    for disk in cfg.disks:
        if disk.percent >= 95:
            critical = True
            findings.append(f"**{disk.mount} is {disk.percent:.0f}% full** — {human_bytes(disk.free)} left.")
        elif disk.percent >= disk_warn:
            findings.append(f"{disk.mount} is {disk.percent:.0f}% full ({human_bytes(disk.free)} free).")
    if cfg.mem_percent >= 95:
        critical = True
        findings.append(f"Memory pressure is critical: {cfg.mem_percent:.0f}% used.")
    elif cfg.mem_percent >= mem_warn:
        findings.append(f"Memory is {cfg.mem_percent:.0f}% used.")
    if cfg.failed_units:
        findings.append("Failed systemd units: " + ", ".join(f"`{u}`" for u in cfg.failed_units[:6]))
    if cfg.reboot_required:
        findings.append("A reboot is pending (kernel or library update).")
    if cfg.pending_updates:
        findings.append(f"{cfg.pending_updates} package update(s) available.")
    if cfg.journal_bytes and cfg.journal_bytes > 2 * GiB:
        findings.append(
            f"Journal is {human_bytes(cfg.journal_bytes)} — `sudo journalctl --vacuum-size=500M` could help."
        )
    logs = cfg.logs
    if logs.enabled:
        critical_logs = [issue for issue in logs.issues if issue.critical]
        error_logs = [issue for issue in logs.issues if issue.severity == "error"]
        if critical_logs:
            critical = True
            names = ", ".join(
                dict.fromkeys(issue.title for issue in critical_logs[:3])
            )
            findings.append(
                f"System logs show {len(critical_logs)} critical issue(s): {names}. "
                "See **System logs** for the suggested fix."
            )
        elif error_logs:
            findings.append(
                f"System logs contain {len(error_logs)} error group(s); "
                "see **System logs** for the suggested fix."
            )
    if ctx.news and ctx.news.llm_error:
        findings.append("News summarization was degraded; headlines are shown without analysis.")
    if ctx.plan and ctx.plan.llm_error:
        findings.append("Cleanup planning fell back to the deterministic safe plan this run.")
    if ctx.news and ctx.news.feeds and all(feed.error for feed in ctx.news.feeds):
        findings.append("All news feeds failed — check network or feed URLs.")
    if ctx.errors:
        findings.append("The run logged errors; see Diagnostics.")

    if critical:
        return "🔴 needs attention", findings
    if findings:
        return "🟡 minor issues", findings
    return "🟢 all clear", findings


def _news_section(news: NewsDigest) -> list[str]:
    out: list[str] = []
    if not news.stories:
        out.append("_No new stories since the previous run._")
    else:
        out.append("### Top stories")
        out.append("")
        for index, story in enumerate(news.stories, start=1):
            out.append(f"{index}. **{esc(story.title)}**")
            if story.why:
                out.append(f"   {esc(story.why)}")
            if story.sources:
                rendered = ", ".join(link(name, url) for name, url in story.sources)
                out.append(f"   _Source: {rendered}_")
            out.append("")
        if news.notable:
            out.append("### Also notable")
            out.append("")
            for line in news.notable:
                out.append(f"- {esc(line)}")
            out.append("")

    if news.llm_used:
        out.append(
            f"<sub>{news.fresh} new items · {news.fetched - news.skipped_seen} fetched · "
            f"{news.skipped_seen} already seen · summarized on-device</sub>"
        )
    else:
        out.append(
            f"<sub>{news.fresh} new items · {news.fetched - news.skipped_seen} fetched · "
            f"{news.skipped_seen} already seen · deterministic fallback (no LLM analysis)</sub>"
        )
    if news.llm_error:
        out.append("")
        out.append(f"> ⚠️ {esc(news.llm_error)}")

    if news.feeds:
        out.append("")
        out.append("### Feed status")
        out.append("")
        out.append("| Feed | Items | Status |")
        out.append("| --- | ---: | --- |")
        for feed in news.feeds:
            status = f"error: {esc(feed.error)}" if feed.error else "ok"
            out.append(f"| {esc(feed.name)} | {feed.items} | {status} |")
    return out


def _health_section(snap: Snapshot) -> list[str]:
    out: list[str] = ["### Machine", ""]
    out.append("| Metric | Value |")
    out.append("| --- | --- |")
    out.append(f"| Distro | {esc(snap.distro)} |")
    out.append(f"| Kernel | `{esc(snap.kernel)}` |")
    out.append(f"| Uptime | {human_duration(snap.uptime_seconds)} |")
    out.append(
        f"| Load | {snap.load[0]:.2f}, {snap.load[1]:.2f}, {snap.load[2]:.2f} "
        f"on {snap.cpu_count} CPUs |"
    )
    out.append(
        f"| Memory | {human_bytes(snap.mem_used)} / {human_bytes(snap.mem_total)} "
        f"({snap.mem_percent:.0f}%) |"
    )
    swap_used = snap.swap_total - snap.swap_free
    out.append(f"| Swap | {human_bytes(swap_used)} / {human_bytes(snap.swap_total)} |")
    out.append("")
    out.append("| Mount | Used | Free | Use |")
    out.append("| --- | ---: | ---: | ---: |")
    for disk in snap.disks:
        out.append(
            f"| `{esc(disk.mount)}` | {human_bytes(disk.used)} / {human_bytes(disk.total)} "
            f"| {human_bytes(disk.free)} | {disk.percent:.0f}% |"
        )
    if snap.caches:
        out.append("")
        out.append("Largest cache areas: " + " · ".join(
            f"`{Path(path).name}` {human_bytes(size)}" for path, size in snap.caches[:4]
        ) + ".")
    return out


def _logs_section(snap: Snapshot) -> list[str]:
    logs = snap.logs
    out: list[str] = ["### System logs", ""]
    if not logs.enabled:
        out.append("_System log scanning is disabled in the configuration._")
        return out

    readable = logs.readable_sources
    if not readable:
        out.append(
            "_No readable log sources were found. NightAdmin only reads logs the "
            "current user can open; see Diagnostics for permission notes._"
        )
        return out

    scope = f"the last {logs.window_hours}h"
    if not logs.issues:
        out.append(
            f"No error or warning messages were found in {len(readable)} readable "
            f"log source(s) over {scope} ({logs.scanned_lines} lines scanned)."
        )
        return out

    out.append(
        f"Scanned {logs.scanned_lines} lines from {len(readable)} readable source(s) "
        f"over {scope}: **{logs.error_groups} error group(s)**, "
        f"{logs.warning_groups} warning group(s)."
    )
    out.append("")
    for issue in logs.issues:
        if issue.critical:
            marker = "🔴"
        elif issue.severity == "error":
            marker = "⚠️"
        else:
            marker = "•"
        out.append(
            f"- {marker} **{issue.count}× {issue.severity} — {esc(issue.title)}**"
        )
        if issue.sample:
            out.append(f"  `{esc(issue.sample)}`")
        if issue.sources:
            rendered = ", ".join(f"`{esc(source)}`" for source in issue.sources[:4])
            out.append(f"  _Seen in: {rendered}_")
        if issue.nightadmin_help:
            out.append(f"  **NightAdmin can help:** {esc(issue.fix)}")
        else:
            out.append(f"  **Possible fix (manual):** {esc(issue.fix)}")
        out.append("")

    skipped = [source for source in logs.sources if not source.readable]
    if skipped:
        out.append("<details><summary>Unreadable log sources</summary>")
        out.append("")
        for source in skipped:
            out.append(f"- `{esc(source.path)}` — {esc(source.note or 'unavailable')}")
        out.append("")
        out.append("</details>")
    return out


def _cleanup_section(ctx: ReportContext) -> list[str]:
    out: list[str] = ["### Cleanup", ""]
    if not ctx.cleanup_enabled:
        out.append("_Cleanup is disabled, or was skipped with `--no-cleanup`._")
        return out
    if ctx.cleanup is None:
        out.append("_Cleanup did not complete this time; see Diagnostics._")
        return out
    result = ctx.cleanup
    plan = ctx.plan
    if result.dry_run:
        out.append(
            f"Dry run: **{len(result.moved)} entries, {human_bytes(result.moved_bytes)}** "
            "would move to quarantine. Nothing was changed."
        )
    elif result.moved:
        out.append(
            f"Moved **{len(result.moved)} entries, {human_bytes(result.moved_bytes)}** "
            f"to quarantine session `{result.session}`."
        )
    else:
        out.append("No files were moved this run.")
    out.append("")

    if result.moved:
        by_category: dict[str, tuple[int, int]] = {}
        for entry in result.moved:
            count, size = by_category.get(entry.category, (0, 0))
            by_category[entry.category] = (count + 1, size + entry.bytes)
        out.append("| Category | Entries | Size |")
        out.append("| --- | ---: | ---: |")
        for category, (count, size) in sorted(by_category.items(), key=lambda kv: kv[1][1], reverse=True):
            out.append(f"| {esc(category)} | {count} | {human_bytes(size)} |")
        out.append("")
        out.append("<details><summary>Largest entries</summary>")
        out.append("")
        for entry in sorted(result.moved, key=lambda e: e.bytes, reverse=True)[:8]:
            name = entry.relative or Path(entry.original).name
            out.append(f"- `{esc(name)}` — {human_bytes(entry.bytes)} — {esc(entry.reason)}")
        out.append("")
        out.append("</details>")
        out.append("")

    if plan:
        kept = [d for d in plan.decisions if d.action == "keep"]
        if kept:
            out.append(f"Planner chose to keep {len(kept)} candidate(s):")
            out.append("")
            for decision in kept[:5]:
                out.append(
                    f"- `{esc(decision.candidate.relative.as_posix())}` "
                    f"({human_bytes(decision.candidate.bytes)}) — {esc(decision.reason)}"
                )
            out.append("")
        if plan.llm_error:
            out.append(f"> ⚠️ Cleanup planner fallback: {esc(plan.llm_error)}")
            out.append("")
        out.append(
            f"<sub>{plan.candidates_considered} candidates scanned "
            f"of {plan.candidates_seen} entries in {plan.scan_seconds:.1f}s.</sub>"
        )
        out.append("")

    if result.rejected:
        out.append(f"Safety policy rejected {len(result.rejected)} planned deletion(s):")
        out.append("")
        for candidate, reason in result.rejected[:5]:
            out.append(f"- `{esc(candidate.relative.as_posix())}` — {esc(reason)}")
        if len(result.rejected) > 5:
            out.append(f"- … and {len(result.rejected) - 5} more")
        out.append("")
    if result.skipped:
        noun = "entry was" if len(result.skipped) == 1 else "entries were"
        out.append(f"{len(result.skipped)} eligible {noun} left for next time due to the run quota.")
        out.append("")

    if result.purged_sessions:
        action = "Would purge" if result.dry_run else "Purged"
        out.append(
            f"{action} {result.purged_sessions} quarantine session(s) older than "
            f"{ctx.quarantine_days} days ({human_bytes(result.purged_bytes)})."
        )
        out.append("")
    if result.session and ctx.quarantine_dir:
        out.append(
            f"Restore with `nightadmin undo {result.session}` "
            f"(kept until {ctx.quarantine_days} days have passed)."
        )
        out.append("")
    if result.error:
        out.append(f"> ⚠️ Cleanup error: {esc(result.error)}")
        out.append("")
    return out


def _findings_section(findings: list[str], snap: Snapshot) -> list[str]:
    out: list[str] = ["### Findings", ""]
    if not findings:
        out.append("Nothing needs attention.")
    else:
        out.extend(f"- {finding}" for finding in findings)
    if snap.large_files:
        out.append("")
        out.append("Large files worth reviewing:")
        for path, size in snap.large_files[:5]:
            out.append(f"- `{esc(path)}` — {human_bytes(size)}")
    if snap.broken_symlinks:
        out.append("")
        out.append(f"Broken symlinks ({len(snap.broken_symlinks)} found):")
        for path in snap.broken_symlinks[:5]:
            out.append(f"- `{esc(path)}`")
    return out


def _trend_section(ctx: ReportContext) -> list[str]:
    out: list[str] = ["### Compared with last run", ""]
    previous = ctx.previous
    if previous is None:
        out.append("This is the first recorded run — no trend data yet.")
        return out
    out.append(f"| | Previous | This run |")
    out.append("| --- | ---: | ---: |")
    out.append(
        f"| Quarantined | {human_bytes(previous.quarantined_bytes)} "
        f"({previous.quarantined_entries} entries) "
        f"| {human_bytes(ctx.cleanup.moved_bytes) if ctx.cleanup else '—'} "
        f"({len(ctx.cleanup.moved) if ctx.cleanup else 0} entries) |"
    )
    disk = next((d for d in ctx.snapshot.disks if d.mount == "/"), None)
    if disk and previous.disk_used and previous.disk_total:
        delta = disk.used - previous.disk_used
        arrow = "down" if delta < 0 else "up"
        out.append(
            f"| Root disk used | {human_bytes(previous.disk_used)} "
            f"| {human_bytes(disk.used)} ({arrow} {human_bytes(abs(delta))}) |"
        )
    out.append(
        f"| News items | {previous.news_items} | {len(ctx.news.items) if ctx.news else 0} |"
    )
    out.append(f"| Report | `{Path(previous.report_path).name if previous.report_path else '—'}` | this file |")
    return out


def _diagnostics_section(ctx: ReportContext) -> list[str]:
    out: list[str] = ["### Diagnostics", ""]
    out.append(f"- Config: `{ctx.config_path or 'defaults'}`")
    out.append(f"- Report mode: `{ctx.mode}`; model: `{ctx.model}`")
    if ctx.cleanup and not ctx.cleanup.moved and not ctx.cleanup.rejected:
        out.append("- Quarantine moved no files this run.")
    if ctx.plan and ctx.plan.llm_error:
        out.append(f"- Cleanup planner LLM: {esc(ctx.plan.llm_error)}")
    if ctx.news and ctx.news.llm_error:
        out.append(f"- News LLM: {esc(ctx.news.llm_error)}")
    if ctx.snapshot.notes:
        for note in ctx.snapshot.notes:
            out.append(f"- Probe note: {esc(note)}")
    if ctx.snapshot.logs.enabled:
        for source in ctx.snapshot.logs.sources:
            if not source.readable:
                out.append(
                    f"- Log source skipped: `{esc(source.path)}` — "
                    f"{esc(source.note or 'unavailable')}"
                )
    for error in ctx.errors:
        out.append(f"- Error: {esc(error)}")
    if not ctx.snapshot.notes and not ctx.errors and not (ctx.plan and ctx.plan.llm_error):
        out.append("- No probe or runtime errors.")
    return out


def to_json(ctx: ReportContext) -> dict[str, Any]:
    """Machine-readable sidecar for dashboards or future integrations."""
    return {
        "generated_at": ctx.finished_at.isoformat(),
        "started_at": ctx.started_at.isoformat(),
        "mode": ctx.mode,
        "model": ctx.model,
        "hostname": ctx.snapshot.hostname,
        "duration_seconds": round((ctx.finished_at - ctx.started_at).total_seconds(), 1),
        "news": {
            "enabled": ctx.news_enabled,
            "llm_used": ctx.news.llm_used if ctx.news else False,
            "llm_error": ctx.news.llm_error if ctx.news else None,
            "stories": [
                {
                    "title": story.title,
                    "why": story.why,
                    "sources": [{"name": name, "url": url} for name, url in story.sources],
                }
                for story in (ctx.news.stories if ctx.news else [])
            ],
            "notable": ctx.news.notable if ctx.news else [],
            "feeds": [
                {"name": feed.name, "items": feed.items, "error": feed.error}
                for feed in (ctx.news.feeds if ctx.news else [])
            ],
        },
        "system": {
            "distro": ctx.snapshot.distro,
            "kernel": ctx.snapshot.kernel,
            "uptime_seconds": round(ctx.snapshot.uptime_seconds),
            "load": list(ctx.snapshot.load),
            "memory_percent": round(ctx.snapshot.mem_percent, 1),
            "disks": [
                {
                    "mount": disk.mount,
                    "used": disk.used,
                    "total": disk.total,
                    "percent": round(disk.percent, 1),
                }
                for disk in ctx.snapshot.disks
            ],
            "failed_units": ctx.snapshot.failed_units,
            "pending_updates": ctx.snapshot.pending_updates,
            "reboot_required": ctx.snapshot.reboot_required,
            "journal_bytes": ctx.snapshot.journal_bytes,
            "large_files": [
                {"path": path, "bytes": size} for path, size in ctx.snapshot.large_files
            ],
            "broken_symlinks": ctx.snapshot.broken_symlinks,
        },
        "logs": {
            "enabled": ctx.snapshot.logs.enabled,
            "window_hours": ctx.snapshot.logs.window_hours,
            "scanned_lines": ctx.snapshot.logs.scanned_lines,
            "sources": [
                {
                    "path": source.path,
                    "readable": source.readable,
                    "lines": source.lines,
                    "matches": source.matches,
                    "note": source.note,
                }
                for source in ctx.snapshot.logs.sources
            ],
            "issues": [
                {
                    "title": issue.title,
                    "severity": issue.severity,
                    "count": issue.count,
                    "critical": issue.critical,
                    "nightadmin_help": issue.nightadmin_help,
                    "sources": issue.sources,
                    "sample": issue.sample,
                    "fix": issue.fix,
                }
                for issue in ctx.snapshot.logs.issues
            ],
        },
        "cleanup": {
            "enabled": ctx.cleanup_enabled,
            "dry_run": ctx.cleanup.dry_run if ctx.cleanup else True,
            "session": ctx.cleanup.session if ctx.cleanup else None,
            "entries": len(ctx.cleanup.moved) if ctx.cleanup else 0,
            "bytes": ctx.cleanup.moved_bytes if ctx.cleanup else 0,
            "rejected": len(ctx.cleanup.rejected) if ctx.cleanup else 0,
            "skipped": len(ctx.cleanup.skipped) if ctx.cleanup else 0,
            "llm_used": bool(ctx.plan and ctx.plan.llm_used),
            "llm_error": ctx.plan.llm_error if ctx.plan else None,
        },
        "warnings": ctx.warnings,
        "errors": ctx.errors,
    }
