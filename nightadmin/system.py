"""Read-only system health collection.

Every probe is best-effort: a failing probe becomes a note instead of taking
the whole nightly run down. Nothing here modifies the system.
"""

from __future__ import annotations

import fnmatch
import os
import platform
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from .logs import LogScan, collect as collect_logs

GiB = 1024**3

# Broken links that every desktop has while idle; reporting them is pure noise.
NOISY_BROKEN_MARKERS = (
    "/node_modules/",
    "/.cache/",
    "/.local/share/pnpm/store/",
    "/.mozilla/",
    "/.config/google-chrome/",
)


@dataclass
class Disk:
    mount: str
    total: int
    used: int
    free: int

    @property
    def percent(self) -> float:
        return (self.used / self.total * 100) if self.total else 0.0


@dataclass
class Snapshot:
    collected_at: str
    hostname: str
    distro: str
    kernel: str
    uptime_seconds: float
    load: tuple[float, float, float]
    cpu_count: int
    mem_total: int
    mem_available: int
    swap_total: int
    swap_free: int
    disks: list[Disk] = field(default_factory=list)
    failed_units: list[str] = field(default_factory=list)
    pending_updates: int | None = None
    reboot_required: bool = False
    journal_bytes: int | None = None
    caches: list[tuple[str, int]] = field(default_factory=list)
    large_files: list[tuple[str, int]] = field(default_factory=list)
    broken_symlinks: list[str] = field(default_factory=list)
    logs: LogScan = field(default_factory=LogScan)
    notes: list[str] = field(default_factory=list)

    @property
    def mem_used(self) -> int:
        return max(0, self.mem_total - self.mem_available)

    @property
    def mem_percent(self) -> float:
        return (self.mem_used / self.mem_total * 100) if self.mem_total else 0.0


def _run(cmd: list[str], timeout: float = 15.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        env={**os.environ, "LC_ALL": "C"},
    )


def _meminfo() -> dict[str, int]:
    values: dict[str, int] = {}
    try:
        with open("/proc/meminfo", encoding="utf-8") as fh:
            for line in fh:
                key, _, rest = line.partition(":")
                values[key] = int(rest.strip().split()[0]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return values


def _uptime() -> float:
    try:
        return float(Path("/proc/uptime").read_text().split()[0])
    except (OSError, ValueError, IndexError):
        return 0.0


def _distro() -> str:
    try:
        for line in Path("/etc/os-release").read_text(encoding="utf-8").splitlines():
            if line.startswith("PRETTY_NAME="):
                return line.split("=", 1)[1].strip().strip('"')
    except OSError:
        pass
    return platform.system()


def _failed_units(ignore: list[str] | None = None) -> list[str]:
    try:
        proc = _run(["systemctl", "--failed", "--no-legend", "--plain"], timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return []
    patterns = ignore or []
    units = []
    for line in proc.stdout.splitlines():
        parts = line.split()
        if parts and not any(fnmatch.fnmatch(parts[0], pattern) for pattern in patterns):
            units.append(parts[0])
    return units


def _pending_updates() -> int | None:
    """Count upgradable packages without touching the dpkg lock."""
    try:
        proc = _run(["apt-get", "-s", "-o", "Debug::NoLocking=1", "upgrade"], timeout=40)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    for line in proc.stdout.splitlines():
        if " upgraded," in line and line.strip().endswith("upgraded."):
            try:
                return int(line.split()[0])
            except (ValueError, IndexError):
                return None
    return 0


def _journal_bytes() -> int | None:
    try:
        proc = _run(["journalctl", "--disk-usage"], timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    text = proc.stdout.strip()
    # e.g. "Archived and active journals take up 434.0M in the file system."
    match = re.search(r"take up ([\d.,]+)\s*([KMGT])", text)
    if not match:
        return None
    number = float(match.group(1).replace(",", "."))
    return int(number * {"K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4}[match.group(2)])


def path_size(path: Path, deadline: float, follow_symlinks: bool = False) -> int:
    """Recursively sum file sizes, never following symlinks and never raising."""
    total = 0
    stack = [str(path)]
    while stack:
        if time.monotonic() > deadline:
            break
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=follow_symlinks):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def collect_caches(roots: list[Path], deadline: float) -> list[tuple[str, int]]:
    sizes = []
    for root in roots:
        if root.is_dir():
            sizes.append((str(root), path_size(root, deadline)))
    return sorted(sizes, key=lambda item: item[1], reverse=True)


def scan_home(
    home: Path,
    threshold: int,
    limit: int,
    max_seconds: float,
    excludes: list[str],
) -> tuple[list[tuple[str, int]], list[str]]:
    """Find the largest files and broken symlinks under ``home``, time-boxed."""
    deadline = time.monotonic() + max_seconds
    large: list[tuple[str, int]] = []
    broken: list[str] = []
    excluded = set(excludes)
    stack = [str(home)]

    def is_excluded(path: str) -> bool:
        rel = os.path.relpath(path, home)
        parts = rel.split(os.sep)
        for rule in excluded:
            rule_parts = rule.strip(os.sep).split(os.sep)
            if len(rule_parts) == 1:
                if rule_parts[0] in parts:
                    return True
            elif parts[: len(rule_parts)] == rule_parts:
                return True
        return False

    while stack and time.monotonic() < deadline:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    if is_excluded(entry.path):
                        continue
                    try:
                        if entry.is_symlink():
                            noisy = entry.name == "lock" or any(
                                marker in entry.path for marker in NOISY_BROKEN_MARKERS
                            )
                            if not noisy and not os.path.exists(entry.path):
                                broken.append(entry.path)
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            size = entry.stat(follow_symlinks=False).st_size
                            if size >= threshold:
                                large.append((entry.path, size))
                    except OSError:
                        continue
        except OSError:
            continue
    large.sort(key=lambda item: item[1], reverse=True)
    return large[:limit], broken[:20]


def collect(cfg: dict[str, Any]) -> Snapshot:
    """Collect a full system snapshot. Probes fail soft."""
    mem = _meminfo()
    notes: list[str] = []
    snapshot = Snapshot(
        collected_at=datetime.now().astimezone().isoformat(timespec="minutes"),
        hostname=platform.node() or "unknown",
        distro=_distro(),
        kernel=platform.release(),
        uptime_seconds=_uptime(),
        load=os.getloadavg() if hasattr(os, "getloadavg") else (0.0, 0.0, 0.0),
        cpu_count=os.cpu_count() or 1,
        mem_total=mem.get("MemTotal", 0),
        mem_available=mem.get("MemAvailable", 0),
        swap_total=mem.get("SwapTotal", 0),
        swap_free=mem.get("SwapFree", 0),
        notes=notes,
    )

    for mount in ("/", str(Path.home())):
        try:
            usage = shutil.disk_usage(mount)
            snapshot.disks.append(Disk(mount, usage.total, usage.used, usage.free))
        except OSError as exc:
            notes.append(f"disk probe failed for {mount}: {exc}")
    # De-duplicate bind mounts / same filesystem.
    seen = set()
    unique = []
    for disk in snapshot.disks:
        if disk.mount not in seen:
            seen.add(disk.mount)
            unique.append(disk)
    snapshot.disks = unique

    try:
        snapshot.failed_units = _failed_units(
            list(cfg.get("system", {}).get("ignore_failed_units", []))
        )
    except Exception as exc:  # noqa: BLE001
        notes.append(f"failed-unit probe failed: {exc}")

    try:
        snapshot.pending_updates = _pending_updates()
    except Exception as exc:  # noqa: BLE001
        notes.append(f"update probe failed: {exc}")

    snapshot.reboot_required = Path("/var/run/reboot-required").exists()

    try:
        snapshot.journal_bytes = _journal_bytes()
    except Exception as exc:  # noqa: BLE001
        notes.append(f"journal probe failed: {exc}")

    try:
        snapshot.logs = collect_logs(cfg.get("logs", {}))
    except Exception as exc:  # noqa: BLE001
        notes.append(f"log scan failed: {exc}")

    deadline = time.monotonic() + 20
    cache_roots = [Path(os.path.expanduser("~/.cache")), Path(os.path.expanduser("~/.npm"))]
    try:
        snapshot.caches = collect_caches(cache_roots, deadline)
    except Exception as exc:  # noqa: BLE001
        notes.append(f"cache size probe failed: {exc}")

    system = cfg.get("system", {})
    try:
        snapshot.large_files, snapshot.broken_symlinks = scan_home(
            Path(os.path.expanduser(system.get("scan_home", "~"))),
            int(system.get("large_file_threshold_mb", 1024)) * 1024**2,
            int(system.get("large_file_limit", 10)),
            float(system.get("scan_max_seconds", 45)),
            list(system.get("scan_excludes", [])),
        )
    except Exception as exc:  # noqa: BLE001
        notes.append(f"home scan failed: {exc}")

    return snapshot
