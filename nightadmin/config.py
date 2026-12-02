"""Configuration loading and validation.

The configuration is TOML (stdlib ``tomllib``). User values are deep-merged
over the defaults below, so a config file only needs the keys it changes.
"""

from __future__ import annotations

import copy
import os
import tomllib
from pathlib import Path
from typing import Any

DEFAULTS: dict[str, Any] = {
    "general": {
        # Where Markdown reports are written. `latest.md` is kept as a symlink.
        "report_dir": "~/projects/NightAdmin/reports",
        # Runtime state: SQLite database, logs, quarantine.
        "data_dir": "~/.local/share/nightadmin",
        "quarantine_days": 7,
        "max_runtime_minutes": 25,
        "notify": True,
        "keep_reports": 90,
    },
    "llm": {
        "base_url": "http://127.0.0.1:11434",
        "model": "qwen3.5:2b",
        # CPU generation can take several minutes; this is a socket read timeout.
        "timeout_seconds": 600,
        "temperature": 0.2,
        "num_ctx": 4096,
        "max_candidates": 25,
    },
    "cleanup": {
        "enabled": True,
        # The nightly timer applies changes. Quarantine makes this recoverable.
        "apply": True,
        "min_age_days": 7,
        "max_entries_per_run": 200,
        "max_megabytes_per_run": 2048,
        # "safe": if the LLM is unavailable, quarantine every policy-eligible
        # entry. "report_only": never touch files without a working LLM.
        "fallback": "safe",
        "roots": [
            {"path": "~/.cache/pip", "category": "pip", "min_age_days": 14},
            {"path": "~/.cache/uv", "category": "uv", "min_age_days": 14},
            {"path": "~/.npm/_cacache", "category": "npm", "min_age_days": 14},
            {"path": "~/.cache/pnpm", "category": "pnpm", "min_age_days": 14},
            {"path": "~/.cache/yarn", "category": "yarn", "min_age_days": 14},
            {"path": "~/.cache/go-build", "category": "go-build", "min_age_days": 14},
            {"path": "~/.cache/ccache", "category": "ccache", "min_age_days": 14},
            {"path": "~/.cache/thumbnails", "category": "thumbnails", "min_age_days": 7},
            {"path": "~/.local/share/Trash/files", "category": "trash", "min_age_days": 30},
        ],
        # Defence in depth. Nothing here may ever be quarantined, even if a
        # (buggy) root glob would otherwise match it.
        "protected": [
            "~",
            "~/.cache",
            "~/.local",
            "~/.local/share",
            "~/.local/share/nightadmin",
            "~/.ssh",
            "~/.gnupg",
            "~/.config",
            "~/.password-store",
            "~/Documents",
            "~/Pictures",
            "~/Videos",
            "~/Music",
            "~/projects",
            "~/Downloads",
            "~/Desktop",
        ],
    },
    "news": {
        "enabled": True,
        "max_items_per_feed": 8,
        "max_total_items": 24,
        "max_age_hours": 48,
        "timeout_seconds": 20,
        "feeds": [
            {
                "name": "Hacker News",
                "url": "https://hnrss.org/frontpage",
            },
            {
                "name": "Ars Technica",
                "url": "https://feeds.arstechnica.com/arstechnica/index",
            },
            {
                "name": "Heise",
                "url": "https://www.heise.de/rss/heise-atom.xml",
            },
            {
                "name": "The Verge",
                "url": "https://www.theverge.com/rss/index.xml",
            },
        ],
    },
    "logs": {
        # Read-only scan of user-readable log files. Nothing is modified.
        "enabled": True,
        "paths": [
            "/var/log/syslog",
            "/var/log/messages",
            "/var/log/kern.log",
            "/var/log/auth.log",
            "/var/log/daemon.log",
        ],
        # Fall back to journald when no file above is readable (or when all
        # are missing). This avoids double-reporting on rsyslog systems.
        "use_journal": True,
        "window_hours": 24,
        # Only the tail of each file is read, so huge logs stay cheap.
        "max_bytes_per_file": 2_000_000,
        "max_issues": 8,
        # Routine desktop noise that should not reach the report.
        "ignore_patterns": [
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
        ],
    },
    "system": {
        "disk_warn_percent": 85,
        "memory_warn_percent": 90,
        "large_file_threshold_mb": 1024,
        "large_file_limit": 10,
        "scan_home": "~",
        "scan_max_seconds": 45,
        # Transient session scopes fail routinely and are not actionable.
        "ignore_failed_units": ["*.scope"],
        "scan_excludes": [
            ".git",
            "node_modules",
            ".cache",
            ".local/share/Trash",
            "VirtualBox VMs",
            ".venv",
            "venv",
            "__pycache__",
        ],
    },
}


class ConfigError(ValueError):
    """Raised when a configuration value is unusable."""


def expand_path(value: str) -> Path:
    """Expand ``~``, environment variables, and return an absolute path."""
    return Path(os.path.expandvars(os.path.expanduser(str(value)))).absolute()


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Recursively merge ``override`` into a copy of ``base``."""
    result = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


class Config:
    """Merged configuration with typed convenience accessors."""

    def __init__(self, data: dict[str, Any] | None = None, path: Path | None = None):
        self.data = deep_merge(DEFAULTS, data or {})
        self.path = path
        self.validate()

    @classmethod
    def load(cls, path: Path | None = None) -> "Config":
        path = path or default_config_path()
        if path.exists():
            try:
                with path.open("rb") as fh:
                    return cls(tomllib.load(fh), path=path)
            except tomllib.TOMLDecodeError as exc:
                raise ConfigError(f"cannot parse {path}: {exc}") from exc
        return cls(path=path)

    def validate(self) -> None:
        general = self.data["general"]
        if int(general["quarantine_days"]) < 0:
            raise ConfigError("general.quarantine_days must be >= 0")
        if int(general["max_runtime_minutes"]) < 1:
            raise ConfigError("general.max_runtime_minutes must be >= 1")

        llm = self.data["llm"]
        if not str(llm["model"]).strip():
            raise ConfigError("llm.model must not be empty")
        if float(llm["timeout_seconds"]) <= 0:
            raise ConfigError("llm.timeout_seconds must be > 0")

        cleanup = self.data["cleanup"]
        if cleanup["fallback"] not in ("safe", "report_only"):
            raise ConfigError("cleanup.fallback must be 'safe' or 'report_only'")
        if int(cleanup["max_megabytes_per_run"]) < 0:
            raise ConfigError("cleanup.max_megabytes_per_run must be >= 0")
        if not isinstance(cleanup["roots"], list):
            raise ConfigError("cleanup.roots must be an array of tables")
        for entry in cleanup["roots"]:
            if not isinstance(entry, dict) or "path" not in entry:
                raise ConfigError("each cleanup.roots entry needs a 'path'")

        news = self.data["news"]
        if not isinstance(news["feeds"], list):
            raise ConfigError("news.feeds must be an array of tables")
        for feed in news["feeds"]:
            if not isinstance(feed, dict) or "url" not in feed:
                raise ConfigError("each news.feeds entry needs a 'url'")
            feed.setdefault("name", feed["url"])

        logs = self.data["logs"]
        if not isinstance(logs["paths"], list):
            raise ConfigError("logs.paths must be an array of paths")
        if int(logs["max_bytes_per_file"]) <= 0:
            raise ConfigError("logs.max_bytes_per_file must be > 0")
        if int(logs["window_hours"]) < 1:
            raise ConfigError("logs.window_hours must be >= 1")
        if int(logs["max_issues"]) < 1:
            raise ConfigError("logs.max_issues must be >= 1")
        if not isinstance(logs["ignore_patterns"], list):
            raise ConfigError("logs.ignore_patterns must be an array of strings")

    # -- convenience accessors -------------------------------------------------

    @property
    def report_dir(self) -> Path:
        return expand_path(self.data["general"]["report_dir"])

    @property
    def data_dir(self) -> Path:
        return expand_path(self.data["general"]["data_dir"])

    @property
    def quarantine_dir(self) -> Path:
        return self.data_dir / "quarantine"

    @property
    def state_db(self) -> Path:
        return self.data_dir / "state.db"

    @property
    def log_dir(self) -> Path:
        return self.data_dir / "logs"

    @property
    def model(self) -> str:
        return str(self.data["llm"]["model"])

    def section(self, name: str) -> dict[str, Any]:
        return self.data[name]


def default_config_path() -> Path:
    """Prefer a checkout's config.toml, then the XDG config location."""
    env = os.environ.get("NIGHTADMIN_CONFIG")
    if env:
        return expand_path(env)
    project = Path(__file__).resolve().parent.parent
    if (project / "pyproject.toml").exists():
        return project / "config.toml"
    return expand_path("~/.config/nightadmin/config.toml")
