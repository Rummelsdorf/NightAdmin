import unittest
from datetime import datetime, timedelta
from pathlib import Path

from nightadmin.cleanup import Candidate, CleanupPlan, CleanupResult, Decision, MovedEntry, Root
from nightadmin.logs import LogIssue, LogScan, LogSource
from nightadmin.news import FeedStatus, NewsDigest, Story
from nightadmin.report import ReportContext, health, human_bytes, human_duration, render, to_json
from nightadmin.system import Disk, Snapshot

GiB = 1024**3
MiB = 1024**2


def snapshot(disk_percent: float = 50, mem_percent: float = 40) -> Snapshot:
    return Snapshot(
        collected_at="2026-12-02T03:00+01:00",
        hostname="testbox",
        distro="Linux Mint 22.3",
        kernel="6.8.0-test",
        uptime_seconds=3725,
        load=(0.1, 0.2, 0.3),
        cpu_count=4,
        mem_total=16 * GiB,
        mem_available=int(16 * GiB * (1 - mem_percent / 100)),
        swap_total=2 * GiB,
        swap_free=2 * GiB,
        disks=[Disk("/", 100 * GiB, int(100 * GiB * disk_percent / 100), 100 * GiB)],
        failed_units=["broken.service"],
        pending_updates=4,
        journal_bytes=434 * MiB,
        caches=[("/home/u/.cache", 12 * GiB)],
        large_files=[("/home/u/big.iso", 2 * GiB)],
        broken_symlinks=["/home/u/dead"],
        logs=LogScan(
            sources=[
                LogSource("/var/log/syslog", True, lines=400, matches=0),
                LogSource("/var/log/messages", False, note="not found"),
            ],
            scanned_lines=400,
            window_hours=24,
        ),
    )


def context(disk_percent: float = 50, mem_percent: float = 40, dry_run: bool = True) -> ReportContext:
    root = Root(Path("/home/u/.cache/pip"), "pip", 7)
    candidate = Candidate(0, Path("/home/u/.cache/pip/http-v2"), root, "dir", 800 * MiB, 30)
    plan = CleanupPlan(
        decisions=[
            Decision(candidate, "delete", "regenerable download cache", "llm"),
            Decision(candidate, "keep", "looked useful", "llm"),
        ],
        llm_used=True,
        candidates_seen=50,
        candidates_considered=25,
        scan_seconds=1.4,
    )
    cleanup = CleanupResult(
        session=None if dry_run else "20261202-030000",
        dry_run=dry_run,
        moved=[
            MovedEntry(
                original="/home/u/.cache/pip/http-v2",
                stored="" if dry_run else "pip/http-v2",
                bytes=800 * MiB,
                category="pip",
                reason="regenerable download cache",
            )
        ],
        rejected=[(candidate, "symlink in path")],
        skipped=[(candidate, "per-run byte budget reached")],
    )
    news = NewsDigest(
        stories=[Story("Chip breakthrough", "Faster inference.", [("Ars Technica", "https://a/1")])],
        notable=["Small model released"],
        feeds=[
            FeedStatus("Ars Technica", "https://a/feed", 8),
            FeedStatus("Bad|Feed", "https://b/feed", 0, "timeout"),
        ],
        fetched=20,
        fresh=12,
        skipped_seen=8,
        llm_used=True,
    )
    return ReportContext(
        started_at=datetime(2026, 12, 2, 3, 0, 0),
        finished_at=datetime(2026, 12, 2, 3, 4, 12),
        mode="dry-run" if dry_run else "apply",
        model="qwen3.5:2b",
        snapshot=snapshot(disk_percent, mem_percent),
        news=news,
        plan=plan,
        cleanup=cleanup,
        previous=None,
        warnings=[],
        errors=[],
        config_path=Path("/home/u/projects/NightAdmin/config.toml"),
        cleanup_enabled=True,
        news_enabled=True,
        quarantine_dir=Path("/home/u/.local/share/nightadmin/quarantine"),
        quarantine_days=7,
    )


class RenderTests(unittest.TestCase):
    def test_news_comes_before_system(self) -> None:
        text = render(context())
        self.assertLess(text.index("## 1. News"), text.index("## 2. Local system report"))
        self.assertIn("Chip breakthrough", text)
        self.assertIn("https://a/1", text)

    def test_dry_run_wording_and_undo_hint(self) -> None:
        text = render(context(dry_run=True))
        self.assertIn("Dry run", text)
        self.assertNotIn("nightadmin undo", text)
        applied = render(context(dry_run=False))
        self.assertIn("nightadmin undo 20261202-030000", applied)

    def test_health_levels(self) -> None:
        self.assertTrue(health(context())[0].startswith("🟡"))
        self.assertTrue(health(context(disk_percent=96))[0].startswith("🔴"))
        clear = context()
        clear.snapshot.failed_units = []
        clear.snapshot.pending_updates = 0
        self.assertTrue(health(clear)[0].startswith("🟢"))

    def test_pipes_are_escaped_in_tables(self) -> None:
        text = render(context())
        self.assertIn("Bad\\|Feed", text)

    def test_json_sidecar(self) -> None:
        payload = to_json(context())
        self.assertEqual(payload["news"]["stories"][0]["title"], "Chip breakthrough")
        self.assertTrue(payload["cleanup"]["llm_used"])
        self.assertEqual(payload["system"]["disks"][0]["mount"], "/")

    def test_system_logs_section_reports_issues_and_fixes(self) -> None:
        ctx = context()
        ctx.snapshot.logs.issues.append(
            LogIssue(
                title="Storage I/O error",
                severity="error",
                count=3,
                sample="kernel: Buffer I/O error on dev sda",
                sources=["/var/log/kern.log"],
                fix="Back up important data and check the drive with smartctl.",
                nightadmin_help=False,
                critical=True,
            )
        )

        text = render(ctx)
        self.assertIn("### System logs", text)
        self.assertIn("3× error", text)
        self.assertIn("Storage I/O error", text)
        self.assertIn("Possible fix", text)
        self.assertIn("smartctl", text)
        self.assertTrue(health(ctx)[0].startswith("🔴"))

        payload = to_json(ctx)
        self.assertEqual(payload["logs"]["issues"][0]["title"], "Storage I/O error")
        self.assertTrue(payload["logs"]["issues"][0]["critical"])

    def test_system_logs_section_when_clean(self) -> None:
        text = render(context())
        self.assertIn("### System logs", text)
        self.assertIn("No error or warning", text)
        self.assertNotIn("Possible fix", text)

    def test_human_formatters(self) -> None:
        self.assertEqual(human_bytes(0), "0 B")
        self.assertEqual(human_bytes(800 * MiB), "800.0 MiB")
        self.assertEqual(human_duration(3725), "1h 02m")
        self.assertEqual(human_duration(45), "45s")
        self.assertEqual(human_duration(154), "2m 34s")


if __name__ == "__main__":
    unittest.main()
