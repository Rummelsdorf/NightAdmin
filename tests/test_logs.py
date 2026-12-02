import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from nightadmin.logs import LogIssue, LogScan, collect

NOW = datetime(2026, 12, 2, 3, 0, tzinfo=timezone.utc)


def log_line(when: datetime, body: str, host: str = "testbox") -> str:
    return f"{when.isoformat()} {host} {body}"


class LogScanTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def scan(self, lines, **cfg):
        path = self.tmp / "syslog"
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        options = {"paths": [str(path)], "use_journal": False, "window_hours": 24}
        options.update(cfg)
        return collect(options, now=NOW)

    def test_collects_and_groups_errors_without_old_entries(self) -> None:
        scan = self.scan(
            [
                log_line(NOW - timedelta(hours=48), "kernel: Buffer I/O error on dev sda"),
                log_line(NOW - timedelta(hours=1), "kernel: Buffer I/O error on dev sda, block 123"),
                log_line(NOW - timedelta(minutes=5), "kernel: Buffer I/O error on dev sda, block 456"),
                log_line(NOW - timedelta(minutes=4), "kernel: usb 1-1: new high-speed USB device"),
            ]
        )

        self.assertTrue(scan.enabled)
        self.assertEqual(len(scan.issues), 1)
        issue = scan.issues[0]
        self.assertEqual(issue.count, 2)
        self.assertEqual(issue.severity, "error")
        self.assertEqual(issue.title, "Storage I/O error")
        self.assertTrue(issue.critical)
        self.assertIn("Buffer I/O error", issue.sample)
        self.assertEqual(issue.sources, [str(self.tmp / "syslog")])
        self.assertIn("smartctl", issue.fix)

    def test_message_repeated_is_counted(self) -> None:
        scan = self.scan(
            [
                log_line(
                    NOW - timedelta(minutes=2),
                    "systemd[1]: message repeated 4 times: [ Failed to start foo.service: Unit not found]",
                )
            ]
        )
        self.assertEqual(len(scan.issues), 1)
        self.assertEqual(scan.issues[0].count, 4)
        self.assertIn("foo.service", scan.issues[0].fix)

    def test_ignore_patterns_remove_noise(self) -> None:
        scan = self.scan(
            [
                log_line(
                    NOW - timedelta(minutes=1),
                    "xdg-desktop-por[2810]: Realtime error: Could not get pidns: pidns required",
                )
            ],
            ignore_patterns=["Could not get pidns"],
        )
        self.assertEqual(scan.issues, [])
        self.assertEqual(scan.scanned_lines, 1)

    def test_missing_file_is_reported_without_raising(self) -> None:
        missing = self.tmp / "missing.log"
        scan = collect(
            {"paths": [str(missing)], "use_journal": False},
            now=NOW,
        )
        self.assertEqual(len(scan.sources), 1)
        self.assertFalse(scan.sources[0].readable)
        self.assertIn("not found", scan.sources[0].note)
        self.assertEqual(scan.issues, [])

    def test_unreadable_file_is_skipped(self) -> None:
        if os.geteuid() == 0:
            self.skipTest("root can read everything")
        path = self.tmp / "private.log"
        path.write_text(log_line(NOW, "kernel: error: secret") + "\n", encoding="utf-8")
        path.chmod(0o000)
        try:
            scan = collect({"paths": [str(path)], "use_journal": False}, now=NOW)
        finally:
            path.chmod(0o600)
        self.assertFalse(scan.sources[0].readable)
        self.assertIn("permission", scan.sources[0].note.lower())

    def test_disk_full_is_flagged_as_self_helpable(self) -> None:
        scan = self.scan(
            [log_line(NOW - timedelta(minutes=3), "kernel: EXT4-fs: No space left on device")]
        )
        issue = scan.issues[0]
        self.assertEqual(issue.title, "Disk full")
        self.assertTrue(issue.critical)
        self.assertTrue(issue.nightadmin_help)
        self.assertIn("nightadmin cleanup", issue.fix)

    def test_warnings_are_kept_separate_from_errors(self) -> None:
        scan = self.scan(
            [log_line(NOW - timedelta(minutes=3), "NetworkManager[12]: warning: carrier lost")]
        )
        issue = scan.issues[0]
        self.assertEqual(issue.severity, "warning")
        self.assertEqual(issue.title, "Network link problem")
        self.assertFalse(issue.critical)

    def test_max_issues_limits_groups(self) -> None:
        lines = [
            log_line(NOW - timedelta(minutes=i), f"app[1]: error: distinct failure {i}")
            for i in range(5)
        ]
        scan = self.scan(lines, max_issues=2)
        self.assertEqual(len(scan.issues), 2)

    def test_journal_lines_are_used_when_files_are_unreadable(self) -> None:
        scan = collect(
            {
                "paths": [str(self.tmp / "missing.log")],
                "use_journal": True,
            },
            now=NOW,
            journal=[log_line(NOW - timedelta(minutes=1), "kernel: Out of memory: Killed process 42")],
        )
        self.assertEqual(len(scan.issues), 1)
        self.assertEqual(scan.issues[0].title, "Out of memory")
        self.assertIn("journald", [source.name for source in scan.sources if source.readable])

    def test_disabled_scan_does_nothing(self) -> None:
        scan = collect({"enabled": False, "paths": []}, now=NOW)
        self.assertFalse(scan.enabled)
        self.assertEqual(scan.issues, [])

    def test_scsi_hardware_error_is_critical_storage(self) -> None:
        scan = self.scan(
            [
                log_line(
                    NOW - timedelta(minutes=1),
                    "kernel: sd 2:0:0:0: [sdc] Sense Key : Hardware Error [current]",
                )
            ]
        )
        issue = scan.issues[0]
        self.assertEqual(issue.title, "Storage I/O error")
        self.assertTrue(issue.critical)
        self.assertIn("smartctl", issue.fix)

    def test_acpi_errors_are_warnings_not_critical(self) -> None:
        scan = self.scan(
            [
                log_line(
                    NOW - timedelta(minutes=1),
                    "kernel: ACPI BIOS Error (bug): Could not resolve symbol "
                    "[\\_SB.UBTC.RUCC], AE_NOT_FOUND",
                )
            ]
        )
        issue = scan.issues[0]
        self.assertEqual(issue.severity, "warning")
        self.assertFalse(issue.critical)
        self.assertIn("firmware", issue.fix.lower())

    def test_oom_killer_phrase_is_critical(self) -> None:
        scan = self.scan(
            [
                log_line(
                    NOW - timedelta(minutes=1),
                    "systemd[1]: app.slice: A process of this unit has been "
                    "killed by the OOM killer.",
                )
            ]
        )
        issue = scan.issues[0]
        self.assertEqual(issue.title, "Out of memory")
        self.assertTrue(issue.critical)

    def test_python_traceback_lines_merge_into_one_crash(self) -> None:
        scan = self.scan(
            [
                log_line(NOW - timedelta(minutes=2), "app[1]: Error in sys.excepthook:"),
                log_line(NOW - timedelta(minutes=1), "app[1]: Original exception was:"),
            ]
        )
        self.assertEqual(len(scan.issues), 1)
        issue = scan.issues[0]
        self.assertEqual(issue.title, "Application crash")
        self.assertEqual(issue.count, 2)
        self.assertIn("app", issue.fix)

    def test_same_line_in_two_files_is_not_double_counted(self) -> None:
        line = log_line(
            NOW - timedelta(minutes=1),
            "kernel: Buffer I/O error on dev sda, block 9",
        )
        first = self.tmp / "a.log"
        second = self.tmp / "b.log"
        first.write_text(line + "\n", encoding="utf-8")
        second.write_text(line + "\n", encoding="utf-8")
        scan = collect(
            {"paths": [str(first), str(second)], "use_journal": False},
            now=NOW,
        )
        self.assertEqual(len(scan.issues), 1)
        self.assertEqual(scan.issues[0].count, 1)

    def test_info_level_structured_lines_are_skipped(self) -> None:
        scan = self.scan(
            [
                log_line(
                    NOW - timedelta(minutes=1),
                    'llama-server[1]: time=2026-12-02T03:00:00+00:00 '
                    'level=INFO msg="request error"',
                )
            ]
        )
        self.assertEqual(scan.issues, [])


class LogDataclassTests(unittest.TestCase):
    def test_counts_by_severity(self) -> None:
        scan = LogScan(
            issues=[
                LogIssue("A", "error", 2, "a", [], "fix"),
                LogIssue("B", "warning", 1, "b", [], "fix"),
            ]
        )
        self.assertEqual(scan.error_groups, 1)
        self.assertEqual(scan.warning_groups, 1)
        self.assertEqual(scan.total_occurrences, 3)


if __name__ == "__main__":
    unittest.main()
