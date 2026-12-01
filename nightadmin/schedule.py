"""Install the nightly systemd user timer.

A user timer is used (not a system service) because NightAdmin works on the
user's home directory and needs no root. If the machine is asleep at 03:00,
``Persistent=true`` runs the job at the next wake-up or boot.
"""

from __future__ import annotations

import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

SERVICE_NAME = "nightadmin.service"
TIMER_NAME = "nightadmin.timer"

SERVICE_TEMPLATE = """[Unit]
Description=NightAdmin nightly tidy-up, news briefing and report
Documentation=file://{project}/README.md
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
WorkingDirectory={project}
ExecStart={python} -m nightadmin run
Environment=PYTHONUNBUFFERED=1
Environment=NIGHTADMIN_CONFIG={config}
Nice=10
IOSchedulingClass=idle
TimeoutStartSec=45min
"""

TIMER_TEMPLATE = """[Unit]
Description=Run NightAdmin every night at 03:00

[Timer]
OnCalendar=*-*-* 03:00:00
Persistent=true
RandomizedDelaySec=300
AccuracySec=1min
Unit={service}

[Install]
WantedBy=timers.target
"""


@dataclass
class ScheduleStatus:
    installed: bool
    enabled: str
    active: str
    next_run: str
    timer_path: Path


def _unit_dir() -> Path:
    return Path.home() / ".config" / "systemd" / "user"


def _project_dir() -> Path:
    return Path(__file__).resolve().parent.parent


def _systemctl(*args: str, check: bool = False) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["systemctl", "--user", *args],
        capture_output=True,
        text=True,
        check=check,
        timeout=20,
    )


def install(config_path: Path | None) -> tuple[Path, Path, str]:
    project = _project_dir()
    config = config_path or (project / "config.toml")
    unit_dir = _unit_dir()
    unit_dir.mkdir(parents=True, exist_ok=True)
    service_path = unit_dir / SERVICE_NAME
    timer_path = unit_dir / TIMER_NAME
    service_path.write_text(
        SERVICE_TEMPLATE.format(
            project=project,
            python=sys.executable,
            config=config,
        ),
        encoding="utf-8",
    )
    timer_path.write_text(TIMER_TEMPLATE.format(service=SERVICE_NAME), encoding="utf-8")
    _systemctl("daemon-reload")
    result = _systemctl("enable", "--now", TIMER_NAME)
    detail = (result.stdout + result.stderr).strip()
    return service_path, timer_path, detail


def uninstall() -> str:
    detail = []
    result = _systemctl("disable", "--now", TIMER_NAME)
    detail.append((result.stdout + result.stderr).strip())
    for path in (_unit_dir() / TIMER_NAME, _unit_dir() / SERVICE_NAME):
        try:
            path.unlink()
            detail.append(f"removed {path}")
        except FileNotFoundError:
            pass
    _systemctl("daemon-reload")
    return "\n".join(part for part in detail if part)


def status() -> ScheduleStatus:
    timer_path = _unit_dir() / TIMER_NAME
    enabled = _systemctl("is-enabled", TIMER_NAME).stdout.strip()
    if enabled not in ("enabled", "disabled", "static"):
        enabled = "not installed"
    active = _systemctl("is-active", TIMER_NAME).stdout.strip()
    if active not in ("active", "inactive", "failed"):
        active = "inactive"
    next_run = ""
    listing = _systemctl("list-timers", TIMER_NAME, "--no-pager").stdout
    for line in listing.splitlines():
        if TIMER_NAME in line:
            next_run = " ".join(line.split()[:3])
            break
    return ScheduleStatus(
        installed=timer_path.exists() and enabled == "enabled",
        enabled=enabled,
        active=active,
        next_run=next_run or "not scheduled",
        timer_path=timer_path,
    )
