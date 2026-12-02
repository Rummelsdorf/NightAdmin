"""Read-only scanning of system logs for errors and warnings.

NightAdmin never edits, truncates, or rotates a log. It reads only the tail of
each configured file (permission errors are reported, never raised), groups
repeated messages, and attaches a deterministic, human-readable fix.

Some issues are things NightAdmin can mitigate itself (a full disk, for
example, is handled by the cleanup phase). Everything else is left as an
explicit manual action: the report says what to run and why.
"""

from __future__ import annotations

import glob
import os
import re
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

# Paths that are useful on Debian/Ubuntu, Fedora, Arch, and most desktops.
DEFAULT_PATHS = [
    "/var/log/syslog",
    "/var/log/messages",
    "/var/log/kern.log",
    "/var/log/auth.log",
    "/var/log/daemon.log",
]

# Lines that look alarming but are routine desktop noise. Users can add more
# with ``logs.ignore_patterns``.
DEFAULT_IGNORE_PATTERNS = [
    "Could not get pidns",
    "Realtime error",
    "Failed to connect to bus: No such file or directory",
    "gkr-pam: unable to locate daemon control file",
    "A start job is running",
    "error: 0",
    "errors=0",
    "warnings=0",
    # NightAdmin's own Ollama traffic is not a system problem.
    "llama-server.*request cancelled while waiting for model",
    "llama-server.*Failed to read connection",
    "JSON schema conversion was incomplete",
    "Use --ui/--no-ui",
]

MONTHS = {
    "Jan": 1,
    "Feb": 2,
    "Mar": 3,
    "Apr": 4,
    "May": 5,
    "Jun": 6,
    "Jul": 7,
    "Aug": 8,
    "Sep": 9,
    "Oct": 10,
    "Nov": 11,
    "Dec": 12,
}

ISO_RE = re.compile(
    r"^(?P<ts>\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?"
    r"(?:Z|[+-]\d{2}:?\d{2})?)\s+(?P<rest>.*)$"
)
SYSLOG_RE = re.compile(
    r"^(?P<month>[A-Z][a-z]{2})\s+(?P<day>\d{1,2})\s+"
    r"(?P<hour>\d{2}):(?P<minute>\d{2}):(?P<second>\d{2})\s+(?P<rest>.*)$"
)
HOST_RE = re.compile(r"^[\w.-]+$")
PID_RE = re.compile(r"\[\d+\]")
HEX_RE = re.compile(r"0x[0-9a-fA-F]+")
UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
IP_RE = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b")
VOLATILE_RE = re.compile(
    r"\b(block|sector|inode|offset|address|port|pid|device|usb|line|byte|"
    r"bytes|page|slot|irq)\s+\d+(?:-\d+)?",
    re.IGNORECASE,
)
SCSI_DEVICE_RE = re.compile(r"\bsd \d+:\d+:\d+:\d+", re.IGNORECASE)
SPACE_RE = re.compile(r"\s+")
REPEAT_RE = re.compile(r"message repeated (\d+) times?", re.IGNORECASE)
ZERO_RE = re.compile(r"\b(?:errors?|warnings?|failures?)\s*[:=]\s*0\b", re.IGNORECASE)
INFO_LEVEL_RE = re.compile(r"\blevel[=:]\s*\"?(?:info|debug|trace)\b", re.IGNORECASE)

ERROR_RE = re.compile(
    r"\b(?:error|errors|err|failed|failure|fatal|panic|critical|crit|"
    r"segfault|segmentation fault|oops|kernel bug|"
    r"out of memory|oom(?:-killer)?|killed process|oom_reaper|"
    r"no space left|i/o error|input/output error|buffer i/o error|"
    r"bad sector|medium error|corrupt(?:ion|ed)?|"
    r"denied|refused|unable to|cannot|can't|exception|traceback|"
    r"watchdog|hung task|blocked for more than|timed out|timeout|"
    r"not responding|general protection fault)\b",
    re.IGNORECASE,
)
WARNING_RE = re.compile(
    r"\b(?:warn(?:ing)?|deprecated|degraded|retry(?:ing)?|"
    r"carrier lost|link is not ready|link down|throttl(?:ed|ing)|"
    r"temperature|thermal|low disk|high memory|"
    r"authentication failure)\b",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------


@dataclass
class LogSource:
    """One log file (or the journal) and how much of it could be read."""

    path: str
    readable: bool
    lines: int = 0
    matches: int = 0
    note: str = ""

    @property
    def name(self) -> str:
        return Path(self.path).name or self.path


@dataclass
class LogIssue:
    """A grouped error/warning with a suggested fix."""

    title: str
    severity: str
    count: int
    sample: str
    sources: list[str] = field(default_factory=list)
    fix: str = ""
    nightadmin_help: bool = False
    critical: bool = False


@dataclass
class LogScan:
    """Result of scanning the readable logs once."""

    issues: list[LogIssue] = field(default_factory=list)
    sources: list[LogSource] = field(default_factory=list)
    scanned_lines: int = 0
    window_hours: int = 24
    enabled: bool = True

    @property
    def readable_sources(self) -> list[LogSource]:
        return [source for source in self.sources if source.readable]

    @property
    def error_groups(self) -> int:
        return sum(1 for issue in self.issues if issue.severity == "error")

    @property
    def warning_groups(self) -> int:
        return sum(1 for issue in self.issues if issue.severity == "warning")

    @property
    def critical_count(self) -> int:
        return sum(1 for issue in self.issues if issue.critical)

    @property
    def total_occurrences(self) -> int:
        return sum(issue.count for issue in self.issues)


# ---------------------------------------------------------------------------
# Timestamp and text parsing
# ---------------------------------------------------------------------------


def _parse_iso(value: str, tz: timezone | Any) -> datetime | None:
    text = value.replace(",", ".")
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    text = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", text)
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=tz)
    return parsed.astimezone(timezone.utc)


def _parse_classic(match: re.Match[str], now: datetime) -> datetime | None:
    month = MONTHS.get(match.group("month"))
    if month is None:
        return None
    tz = now.tzinfo or timezone.utc
    try:
        parsed = datetime(
            now.year,
            month,
            int(match.group("day")),
            int(match.group("hour")),
            int(match.group("minute")),
            int(match.group("second")),
            tzinfo=tz,
        )
    except ValueError:
        return None
    # A December log read in January belongs to the previous year.
    if parsed.astimezone(timezone.utc) > now.astimezone(timezone.utc) + timedelta(days=1):
        try:
            parsed = parsed.replace(year=now.year - 1)
        except ValueError:
            pass
    return parsed.astimezone(timezone.utc)


def _strip_host(rest: str) -> str:
    """Drop the hostname token from ``host process[pid]: message`` lines."""
    parts = rest.split(maxsplit=1)
    if len(parts) == 2 and HOST_RE.match(parts[0]):
        body = parts[1]
        if ":" in body or "[" in body:
            return body
    return rest


def _parse_line(line: str, now: datetime) -> tuple[datetime | None, str] | None:
    match = ISO_RE.match(line)
    if match:
        return _parse_iso(match.group("ts"), now.tzinfo or timezone.utc), _strip_host(
            match.group("rest")
        )
    match = SYSLOG_RE.match(line)
    if match:
        return _parse_classic(match, now), _strip_host(match.group("rest"))
    return None, line


def _read_tail(path: Path, max_bytes: int) -> str:
    """Read at most ``max_bytes`` from the end of a file, dropping a cut line."""
    with path.open("rb") as handle:
        handle.seek(0, os.SEEK_END)
        size = handle.tell()
        start = max(0, size - max_bytes)
        handle.seek(start)
        data = handle.read()
    if start > 0:
        newline = data.find(b"\n")
        if newline != -1:
            data = data[newline + 1 :]
    return data.decode("utf-8", "replace")


def _expand(path_pattern: str) -> list[Path]:
    expanded = os.path.expandvars(os.path.expanduser(str(path_pattern)))
    matches = sorted(glob.glob(expanded))
    return [Path(item) for item in matches] if matches else [Path(expanded)]


# ---------------------------------------------------------------------------
# Detection and classification
# ---------------------------------------------------------------------------


def _detect_severity(body: str) -> str | None:
    if ERROR_RE.search(body):
        return "error"
    if WARNING_RE.search(body):
        return "warning"
    return None


def _repeat_count(body: str) -> int:
    match = REPEAT_RE.search(body)
    if not match:
        return 1
    try:
        return max(1, int(match.group(1)))
    except ValueError:
        return 1


def _is_ignored(body: str, patterns: Iterable[str]) -> bool:
    for pattern in patterns:
        try:
            if re.search(pattern, body, re.IGNORECASE):
                return True
        except re.error:
            if str(pattern).lower() in body.lower():
                return True
    return False


def _signature(body: str) -> str:
    """Normalise volatile values so repeated messages group together."""
    text = PID_RE.sub("", body.lower())
    # The two lines of one Python traceback should count as one crash.
    if (
        "sys.excepthook" in text
        or "original exception was" in text
        or "traceback (most recent call last)" in text
    ):
        return "application-crash"
    if (
        "out of memory" in text
        or "oom killer" in text
        or "oom-killer" in text
        or "killed process" in text
    ):
        return "out-of-memory"
    if SCSI_DEVICE_RE.search(text) and (
        "failed" in text or "error" in text or "sense key" in text
    ):
        device = re.search(r"\[(sd[a-z]+)\]", text)
        return f"storage-io:{device.group(1) if device else 'unknown'}"
    text = HEX_RE.sub("#", text)
    text = UUID_RE.sub("#", text)
    text = IP_RE.sub("#", text)
    text = VOLATILE_RE.sub(lambda match: f"{match.group(1)} #", text)
    text = SPACE_RE.sub(" ", text).strip()
    return text[:200]


def _unit_name(body: str) -> str:
    match = re.search(
        r"([\w@.:-]+\.(?:service|socket|timer|mount|target|path|slice))",
        body,
        re.IGNORECASE,
    )
    return match.group(1) if match else "the failing unit"


UPTIME_PREFIX_RE = re.compile(r"^\d+(?:\.\d+){2,}\s+[A-Z]\s+")


def _generic_title(body: str) -> str:
    text = UPTIME_PREFIX_RE.sub("", body.strip())
    text = re.sub(r"^\S+?:\s*", "", text)
    text = re.sub(r"^(?:error|warn|warning|err|crit|critical)\s*:\s*", "", text, flags=re.IGNORECASE)
    text = SPACE_RE.sub(" ", text).strip(" .,;:")
    return (text[:80].rstrip(" .,;:") or "Unclassified log message")


def _process_name(body: str) -> str:
    text = UPTIME_PREFIX_RE.sub("", body.strip())
    match = re.match(r"^([\w@.:-]+)(?:\[\d+\])?:", text)
    return match.group(1) if match else "a desktop application"


def _classify(body: str, detected: str) -> tuple[str, str, str, bool, bool]:
    """Return ``(title, severity, fix, critical, nightadmin_help)``."""
    low = body.lower()

    if (
        "buffer i/o error" in low
        or "i/o error" in low
        or "input/output error" in low
        or "bad sector" in low
        or "medium error" in low
        or "unrecovered read error" in low
        or ("sense key" in low and "hardware error" in low)
        or (
            SCSI_DEVICE_RE.search(low)
            and ("failed" in low or "error" in low or "cache data" in low)
        )
    ):
        return (
            "Storage I/O error",
            "error",
            "Back up important data now and check the drive's health with "
            "`sudo smartctl -a /dev/sdX` (package `smartmontools`). If the error "
            "count keeps rising, replace the disk before it fails completely.",
            True,
            False,
        )

    if "acpi bios error" in low or "acpi error" in low:
        return (
            "ACPI firmware error",
            "warning",
            "These messages come from the BIOS/UEFI tables, not from failing "
            "hardware. Update the firmware from the vendor, or ignore them if the "
            "machine is stable and the messages do not change.",
            False,
            False,
        )

    if (
        "sys.excepthook" in low
        or "original exception was" in low
        or "traceback (most recent call last)" in low
    ):
        process = _process_name(body)
        return (
            "Application crash",
            "error",
            f"A desktop application (`{process}`) hit an unhandled exception. "
            "Update or restart that application; if it repeats, inspect the full "
            "trace with `journalctl --user -b` around this timestamp. The rest of "
            "the system is unaffected.",
            False,
            False,
        )

    if (
        "got exception" in low
        or "http client error" in low
        or "failed to read connection" in low
        or "unhandled exception" in low
    ):
        process = _process_name(body)
        return (
            "Application error",
            "error",
            f"`{process}` reported an internal or network error. Restart that "
            "application and check for an update; if it persists, inspect its own "
            "log around this timestamp. This does not indicate a system-wide failure.",
            False,
            False,
        )

    if (
        "packet corrupt" in low
        or "invalid data found when processing input" in low
        or "error while decoding" in low
    ):
        return (
            "Media decode error",
            "warning",
            "A media file or stream is damaged. Re-download or re-encode it; if it "
            "comes from a camera or phone, check the storage card for errors.",
            False,
            False,
        )

    if "g-io-error-quark" in low or "gio error" in low:
        return (
            "Application I/O error",
            "warning",
            "A GLib/GIO application could not read or write a file or socket. "
            "Check free space and permissions, then restart the application. If it "
            "points at a removable or network drive, reconnect that drive.",
            False,
            False,
        )

    if "gdbus.error" in low or "backend call failed" in low or "application id not specified" in low:
        return (
            "Desktop portal error",
            "warning",
            "A desktop portal or session service rejected a request. Log out and "
            "back in, or restart the portal with "
            "`systemctl --user restart xdg-desktop-portal`. This is usually "
            "cosmetic and does not affect your files.",
            False,
            False,
        )

    if (
        "qwidget::render" in low
        or "inactive painter" in low
        or ("gtk_" in low and ("assertion" in low or "failed" in low))
    ):
        return (
            "GUI toolkit warning",
            "warning",
            "A Qt/GTK application hit a cosmetic drawing assertion. Update or "
            "restart that application; this is safe to ignore if it does not recur.",
            False,
            False,
        )

    if (
        "no space left on device" in low
        or "disk quota exceeded" in low
        or "filesystem is full" in low
    ):
        return (
            "Disk full",
            "error",
            "Free space with `nightadmin cleanup --apply` (NightAdmin can reclaim "
            "disposable caches automatically), empty the Trash, and check `df -h`. "
            "If the root disk stays full, remove old kernels or move large files.",
            True,
            True,
        )

    if (
        "out of memory" in low
        or "oom-killer" in low
        or "oom killer" in low
        or "oom_reaper" in low
        or "killed process" in low
        or "killed by the oom killer" in low
        or "process of this unit has been killed" in low
    ):
        return (
            "Out of memory",
            "error",
            "A process was killed for using too much memory. Close heavy apps, add "
            "swap, or cap the process with `systemd-run --scope -p MemoryMax=2G ...`. "
            "Find the culprit with `journalctl -k --since '-24 hours' | grep -i oom`.",
            True,
            False,
        )

    if (
        "ext4-fs error" in low
        or "xfs" in low and "error" in low
        or "btrfs" in low and ("error" in low or "corrupt" in low)
        or "filesystem corruption" in low
        or "corrupt" in low and "filesystem" in low
    ):
        return (
            "Filesystem corruption",
            "error",
            "Stop writing to the affected filesystem and boot a live system. Run "
            "`sudo fsck -f /dev/sdXN` (or the btrfs/xfs equivalent) after backing "
            "up important data. Repeated corruption can mean failing hardware.",
            True,
            False,
        )

    if "failed to start" in low or "failed to activate" in low or "unit not found" in low:
        unit = _unit_name(body)
        return (
            "Service failed to start",
            "error",
            f"Inspect `systemctl status {unit}` and `journalctl -u {unit} -b`, "
            f"then restart it with `sudo systemctl restart {unit}`. If it is "
            f"unused, disable it with `sudo systemctl disable --now {unit}`.",
            False,
            False,
        )

    if (
        "carrier lost" in low
        or "link is not ready" in low
        or "link down" in low
        or "network is unreachable" in low
        or "no route to host" in low
        or ("dhcp" in low and ("fail" in low or "timeout" in low))
    ):
        return (
            "Network link problem",
            "warning",
            "Check the cable or Wi-Fi, then run `nmcli device status` and "
            "`nmcli connection up <name>`. Inspect the driver with "
            "`journalctl -u NetworkManager -b`.",
            False,
            False,
        )

    if (
        "segfault" in low
        or "segmentation fault" in low
        or "general protection fault" in low
        or "kernel bug" in low
        or "kernel panic" in low
        or "oops" in low
    ):
        return (
            "Kernel or program crash",
            "error",
            "Update the kernel and the crashing application, then reproduce the "
            "problem and collect the trace with `journalctl -k -b`. A recurring "
            "oops or panic usually points to a driver or failing hardware.",
            True,
            False,
        )

    if "thermal" in low or "temperature" in low or "throttl" in low:
        return (
            "Thermal throttling",
            "warning",
            "Clean the fans and vents, check that the CPU/GPU cooler is seated, "
            "and inspect temperatures with `sensors` (package `lm-sensors`). "
            "Sustained throttling can also mean a failing fan or dried thermal paste.",
            False,
            False,
        )

    if "usb" in low and ("error" in low or "reset" in low or "disconnect" in low):
        return (
            "USB device problem",
            "warning",
            "Reconnect the device and try another port or cable. Check "
            "`dmesg | grep -i usb` for resets; a powered hub helps with "
            "bus-powered devices that draw too much current.",
            False,
            False,
        )

    if "authentication failure" in low or "failed password" in low or "permission denied" in low:
        return (
            "Permission or authentication failure",
            "warning",
            "Confirm the user and permissions involved, then inspect "
            "`journalctl -u ssh -b` or `/var/log/auth.log`. Repeated failures "
            "from an unknown address may be a brute-force attempt; consider "
            "fail2ban and key-only SSH.",
            False,
            False,
        )

    if "failed to mount" in low or "mount error" in low or "cannot mount" in low:
        return (
            "Mount failure",
            "error",
            "Check the device and `/etc/fstab` entry, then test with "
            "`sudo mount -a`. A missing UUID or an unplugged network share is "
            "the usual cause.",
            False,
            False,
        )

    if "apparmor" in low and ("denied" in low or "audit" in low):
        return (
            "AppArmor denial",
            "warning",
            "An AppArmor profile blocked an operation. Inspect it with "
            "`journalctl -k | grep -i apparmor`. If a legitimate application is "
            "affected, update its profile or the package; desktop-helper denials "
            "are often harmless.",
            False,
            False,
        )

    if "libcuda.so" in low or ("cannot load" in low and "cuda" in low):
        return (
            "Missing GPU library",
            "warning",
            "An application expected the NVIDIA CUDA driver (`libcuda.so.1`). "
            "Install the matching NVIDIA driver or switch the application to CPU. "
            "If you do not use CUDA, this message is harmless.",
            False,
            False,
        )

    if "failing more circuits" in low or ("tor" in low and "circuit" in low):
        return (
            "Tor circuit problem",
            "warning",
            "Tor could not build enough circuits, which usually means the network "
            "is overloaded or blocked. Check the firewall and system clock, then "
            "restart Tor or the Tor Browser. This is not a local disk problem.",
            False,
            False,
        )

    return (
        _generic_title(body),
        detected,
        "Review the surrounding lines with `journalctl -b --since '-24 hours'` or "
        "`grep -n -C3 <message> /var/log/syslog`, then fix the failing application "
        "or service. NightAdmin only reports this; it does not modify system services.",
        False,
        False,
    )


# ---------------------------------------------------------------------------
# Scanning
# ---------------------------------------------------------------------------


def _journal_lines(window_hours: int, timeout: float = 20.0) -> list[str]:
    command = [
        "journalctl",
        "--no-pager",
        "--since",
        f"-{int(window_hours)} hours",
        "-o",
        "short-iso",
        "-p",
        "warning",
    ]
    proc = subprocess.run(
        command,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip().splitlines()
        raise OSError(detail[0][:200] if detail else f"journalctl exited {proc.returncode}")
    return proc.stdout.splitlines()


def collect(
    options: dict[str, Any] | None = None,
    *,
    now: datetime | None = None,
    journal: list[str] | None = None,
) -> LogScan:
    """Scan readable logs for errors and warnings. Never raises for one source.

    ``journal`` is mainly for tests: when given, those lines are used instead of
    invoking ``journalctl``.
    """
    options = options or {}
    window_hours = max(1, int(options.get("window_hours", 24)))
    enabled = bool(options.get("enabled", True))
    if not enabled:
        return LogScan(enabled=False, window_hours=window_hours)

    now = now or datetime.now().astimezone()
    now_utc = now.astimezone(timezone.utc) if now.tzinfo else now.replace(tzinfo=timezone.utc)
    cutoff = now_utc - timedelta(hours=window_hours)
    max_bytes = max(1, int(options.get("max_bytes_per_file", 2_000_000)))
    max_issues = max(1, int(options.get("max_issues", 8)))
    ignore_patterns = list(options.get("ignore_patterns", DEFAULT_IGNORE_PATTERNS))
    use_journal = bool(options.get("use_journal", True))

    sources: list[LogSource] = []
    groups: dict[str, dict[str, Any]] = {}
    # syslog and kern.log often contain the same kernel line; keep only the
    # first copy when the exact timestamp and message repeat across sources.
    seen_lines: dict[tuple[str, str], str] = {}
    scanned_lines = 0

    def record(body: str, label: str, detected: str) -> None:
        sample = body.strip()[:300]
        increment = _repeat_count(body)
        key = _signature(body)
        title, severity, fix, critical, help_self = _classify(body, detected)

        group = groups.get(key)
        if group is None:
            groups[key] = {
                "title": title,
                "severity": severity,
                "count": increment,
                "sample": sample,
                "sources": {label},
                "fix": fix,
                "critical": critical,
                "nightadmin_help": help_self,
            }
            return
        group["count"] += increment
        group["sources"].add(label)
        if severity == "error":
            group["severity"] = "error"
        if critical:
            group["critical"] = True
            group["title"] = title
            group["fix"] = fix
        if help_self:
            group["nightadmin_help"] = True

    def consume(lines: Iterable[str], label: str, source: LogSource) -> None:
        nonlocal scanned_lines
        for raw in lines:
            line = raw.rstrip("\n")
            if not line.strip():
                continue
            scanned_lines += 1
            source.lines += 1
            parsed = _parse_line(line, now_utc)
            if parsed is None:
                continue
            timestamp, body = parsed
            if timestamp is not None and timestamp < cutoff:
                continue
            if (
                _is_ignored(body, ignore_patterns)
                or ZERO_RE.search(body)
                or INFO_LEVEL_RE.search(body)
            ):
                continue
            detected = _detect_severity(body)
            if detected is None:
                continue
            dedupe_key = (timestamp.isoformat() if timestamp else "", body.strip())
            previous = seen_lines.get(dedupe_key)
            if previous is not None and previous != label:
                continue
            seen_lines[dedupe_key] = label
            source.matches += 1
            record(body, label, detected)

    paths = options.get("paths", DEFAULT_PATHS)
    if not isinstance(paths, (list, tuple)):
        paths = [paths]
    for configured in paths:
        for path in _expand(str(configured)):
            label = str(path)
            try:
                if not path.is_file():
                    raise FileNotFoundError(path)
                text = _read_tail(path, max_bytes)
            except PermissionError:
                sources.append(
                    LogSource(
                        label,
                        False,
                        note="permission denied (add the user to the adm or "
                        "systemd-journal group to read it)",
                    )
                )
                continue
            except FileNotFoundError:
                sources.append(LogSource(label, False, note="not found"))
                continue
            except OSError as exc:
                sources.append(LogSource(label, False, note=str(exc)[:200]))
                continue
            source = LogSource(label, True)
            sources.append(source)
            consume(text.splitlines(), label, source)

    # Only fall back to journald when no file was readable, otherwise rsyslog
    # and journald would report the same message twice.
    if use_journal and (journal is not None or not any(item.readable for item in sources)):
        if journal is None:
            try:
                lines = _journal_lines(window_hours)
                note = "read via journalctl"
            except (OSError, subprocess.TimeoutExpired) as exc:
                sources.append(LogSource("journald", False, note=str(exc)[:200]))
                lines = None
                note = ""
        else:
            lines = journal
            note = "provided journal lines"
        if lines is not None:
            source = LogSource("journald", True, note=note)
            sources.append(source)
            consume(lines, "journald", source)

    issues = [
        LogIssue(
            title=group["title"],
            severity=group["severity"],
            count=group["count"],
            sample=group["sample"],
            sources=sorted(group["sources"]),
            fix=group["fix"],
            nightadmin_help=group["nightadmin_help"],
            critical=group["critical"],
        )
        for group in groups.values()
    ]
    issues.sort(
        key=lambda issue: (
            not issue.critical,
            issue.severity != "error",
            -issue.count,
            issue.title.lower(),
        )
    )
    return LogScan(
        issues=issues[:max_issues],
        sources=sources,
        scanned_lines=scanned_lines,
        window_hours=window_hours,
        enabled=True,
    )
