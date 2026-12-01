"""SQLite-backed run history and news de-duplication."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    mode TEXT NOT NULL,
    model TEXT,
    report_path TEXT,
    news_items INTEGER DEFAULT 0,
    quarantined_entries INTEGER DEFAULT 0,
    quarantined_bytes INTEGER DEFAULT 0,
    disk_used INTEGER,
    disk_total INTEGER,
    error TEXT
);
CREATE TABLE IF NOT EXISTS seen_news (
    url TEXT PRIMARY KEY,
    title TEXT,
    first_seen TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_seen_news_first_seen ON seen_news(first_seen);
"""


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class RunRecord:
    id: int
    started_at: str
    finished_at: str | None
    mode: str
    model: str | None
    report_path: str | None
    news_items: int
    quarantined_entries: int
    quarantined_bytes: int
    disk_used: int | None
    disk_total: int | None
    error: str | None


class State:
    """Thin wrapper around the state database. Safe for one process at a time."""

    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "State":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def start_run(self, mode: str, model: str | None) -> int:
        cur = self.conn.execute(
            "INSERT INTO runs (started_at, mode, model) VALUES (?, ?, ?)",
            (utcnow(), mode, model),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def finish_run(
        self,
        run_id: int,
        *,
        report_path: str | None,
        news_items: int = 0,
        quarantined_entries: int = 0,
        quarantined_bytes: int = 0,
        disk_used: int | None = None,
        disk_total: int | None = None,
        error: str | None = None,
    ) -> None:
        self.conn.execute(
            """UPDATE runs SET finished_at = ?, report_path = ?, news_items = ?,
                   quarantined_entries = ?, quarantined_bytes = ?,
                   disk_used = ?, disk_total = ?, error = ?
               WHERE id = ?""",
            (
                utcnow(),
                report_path,
                news_items,
                quarantined_entries,
                quarantined_bytes,
                disk_used,
                disk_total,
                error,
                run_id,
            ),
        )
        self.conn.commit()

    def previous_run(self, run_id: int) -> RunRecord | None:
        row = self.conn.execute(
            "SELECT * FROM runs WHERE id < ? AND finished_at IS NOT NULL "
            "ORDER BY id DESC LIMIT 1",
            (run_id,),
        ).fetchone()
        return RunRecord(**dict(row)) if row else None

    def last_run(self) -> RunRecord | None:
        row = self.conn.execute(
            "SELECT * FROM runs WHERE finished_at IS NOT NULL ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return RunRecord(**dict(row)) if row else None

    def seen_urls(self, urls: list[str]) -> set[str]:
        if not urls:
            return set()
        placeholders = ",".join("?" for _ in urls)
        rows = self.conn.execute(
            f"SELECT url FROM seen_news WHERE url IN ({placeholders})", urls
        ).fetchall()
        return {row["url"] for row in rows}

    def recent_seen_urls(self, days: int = 3) -> set[str]:
        """Recent URLs only: feed items older than the news window are pruned anyway."""
        rows = self.conn.execute(
            "SELECT url FROM seen_news WHERE first_seen >= datetime('now', ?)",
            (f"-{int(days)} days",),
        ).fetchall()
        return {row["url"] for row in rows}

    def mark_seen(self, items: list[tuple[str, str]]) -> None:
        now = utcnow()
        self.conn.executemany(
            "INSERT OR IGNORE INTO seen_news (url, title, first_seen) VALUES (?, ?, ?)",
            [(url, title, now) for url, title in items],
        )
        self.conn.commit()

    def prune_seen(self, keep_days: int = 60) -> None:
        self.conn.execute(
            "DELETE FROM seen_news WHERE first_seen < datetime('now', ?)",
            (f"-{int(keep_days)} days",),
        )
        self.conn.commit()
