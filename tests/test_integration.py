import json
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from nightadmin.config import Config
from nightadmin.logs import LogScan, LogSource
from nightadmin.runner import run
from nightadmin.system import Disk, Snapshot

GiB = 1024**3


def make_old_dir(root: Path, name: str, size: int = 4096) -> Path:
    path = root / name
    path.mkdir(parents=True)
    (path / "data.bin").write_bytes(b"x" * size)
    stamp = time.time() - 30 * 86400
    os.utime(path, (stamp, stamp))
    return path


class EndToEndTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.cache = self.tmp / "cache"
        self.cache.mkdir()
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.cfg = Config(
            {
                "general": {
                    "data_dir": str(self.tmp / "data"),
                    "report_dir": str(self.tmp / "reports"),
                    "notify": False,
                    "max_runtime_minutes": 3,
                    "keep_reports": 5,
                    "quarantine_days": 7,
                },
                "llm": {
                    "base_url": "http://127.0.0.1:9",
                    "model": "test:1b",
                    "timeout_seconds": 1,
                },
                "cleanup": {
                    "apply": True,
                    "min_age_days": 1,
                    "max_entries_per_run": 10,
                    "max_megabytes_per_run": 10,
                    "fallback": "safe",
                    "roots": [
                        {
                            "path": str(self.cache),
                            "category": "test-cache",
                            "min_age_days": 1,
                        }
                    ],
                    "protected": [],
                },
                "news": {"enabled": False},
                "system": {
                    "scan_home": str(self.home),
                    "scan_max_seconds": 1,
                    "large_file_threshold_mb": 1024,
                },
            }
        )
        self.snapshot = Snapshot(
            collected_at="2026-12-02T03:00+01:00",
            hostname="testbox",
            distro="Test Linux",
            kernel="6.8.0",
            uptime_seconds=3600,
            load=(0.0, 0.0, 0.0),
            cpu_count=4,
            mem_total=16 * GiB,
            mem_available=12 * GiB,
            swap_total=2 * GiB,
            swap_free=2 * GiB,
            disks=[Disk("/", 100 * GiB, 50 * GiB, 50 * GiB)],
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def run_agent(self, **kwargs):
        with mock.patch("nightadmin.runner.collect_system", return_value=self.snapshot), \
             mock.patch(
                 "nightadmin.runner.Ollama.available",
                 return_value=(False, "model test:1b is not installed"),
             ):
            return run(self.cfg, no_news=True, **kwargs)

    def test_apply_moves_to_quarantine_and_writes_report(self) -> None:
        entry = make_old_dir(self.cache, "http-v2", size=8192)
        outcome = self.run_agent(dry_run=False)

        self.assertIsNotNone(outcome.report_path)
        self.assertFalse(entry.exists())
        report = outcome.report_path.read_text(encoding="utf-8")
        self.assertIn("## 1. News", report)
        self.assertIn("## 2. Local system report", report)
        self.assertIn("mode `apply`", report)
        self.assertIn("safe fallback", report.lower())

        sessions = list(self.cfg.quarantine_dir.iterdir())
        self.assertEqual(len(sessions), 1)
        manifest = json.loads((sessions[0] / "manifest.json").read_text())
        self.assertEqual(manifest["entries"][0]["original"], str(entry))

        latest = self.cfg.report_dir / "latest.md"
        self.assertTrue(latest.is_symlink())
        self.assertEqual(latest.resolve(), outcome.report_path.resolve())
        self.assertTrue(outcome.json_path.exists())

        with sqlite3.connect(self.cfg.state_db) as conn:
            row = conn.execute("SELECT mode, quarantined_entries, quarantined_bytes FROM runs").fetchone()
        self.assertEqual(row[0], "apply")
        self.assertEqual(row[1], 1)
        self.assertEqual(row[2], 8192)

    def test_dry_run_changes_nothing(self) -> None:
        entry = make_old_dir(self.cache, "uv-cache", size=1024)
        outcome = self.run_agent(dry_run=True)
        self.assertTrue(entry.exists())
        self.assertFalse(self.cfg.quarantine_dir.exists())
        report = outcome.report_path.read_text(encoding="utf-8")
        self.assertIn("Dry run", report)
        self.assertIn("mode `dry-run`", report)

    def test_second_run_reports_trend(self) -> None:
        make_old_dir(self.cache, "first", size=512)
        self.run_agent(dry_run=False)
        make_old_dir(self.cache, "second", size=512)
        outcome = self.run_agent(dry_run=False)
        report = outcome.report_path.read_text(encoding="utf-8")
        self.assertIn("Compared with last run", report)
        self.assertIn("Root disk used", report)

    def test_quarantine_purge_after_retention(self) -> None:
        entry = make_old_dir(self.cache, "old", size=256)
        self.run_agent(dry_run=False)
        session = next(self.cfg.quarantine_dir.iterdir())
        manifest_path = session / "manifest.json"
        manifest = json.loads(manifest_path.read_text())
        manifest["created_at"] = "2020-01-01T00:00:00+00:00"
        manifest_path.write_text(json.dumps(manifest))
        make_old_dir(self.cache, "new", size=256)
        # Session names have one-second resolution; wait so the new session
        # cannot reuse the purged name.
        time.sleep(1.1)
        self.run_agent(dry_run=False)
        self.assertFalse(session.exists())


if __name__ == "__main__":
    unittest.main()
