import tempfile
import unittest
from pathlib import Path

from nightadmin.cleanup import protected_sets, roots_from_config
from nightadmin.config import Config, ConfigError, DEFAULTS, deep_merge, expand_path


class ConfigTests(unittest.TestCase):
    def test_defaults_are_present(self) -> None:
        cfg = Config()
        self.assertEqual(cfg.model, DEFAULTS["llm"]["model"])
        self.assertTrue(cfg.section("cleanup")["roots"])
        self.assertTrue(cfg.section("news")["feeds"])

    def test_deep_merge_does_not_mutate_defaults(self) -> None:
        base = {"a": {"b": 1, "c": 2}, "x": 1}
        merged = deep_merge(base, {"a": {"b": 9}})
        self.assertEqual(merged, {"a": {"b": 9, "c": 2}, "x": 1})
        self.assertEqual(base["a"]["b"], 1)

    def test_override_and_expansion(self) -> None:
        cfg = Config({"general": {"report_dir": "~/reports", "quarantine_days": 3}})
        self.assertEqual(cfg.report_dir, Path.home() / "reports")
        self.assertEqual(cfg.data_dir, expand_path(DEFAULTS["general"]["data_dir"]))
        self.assertEqual(cfg.section("general")["quarantine_days"], 3)
        # untouched sibling keys survive the merge
        self.assertEqual(cfg.section("general")["keep_reports"], 90)

    def test_invalid_values_rejected(self) -> None:
        with self.assertRaises(ConfigError):
            Config({"cleanup": {"fallback": "yolo"}})
        with self.assertRaises(ConfigError):
            Config({"general": {"max_runtime_minutes": 0}})
        with self.assertRaises(ConfigError):
            Config({"cleanup": {"roots": [{"category": "nopath"}]}})

    def test_feed_without_name_gets_url(self) -> None:
        cfg = Config({"news": {"feeds": [{"url": "https://example.com/feed"}]}})
        self.assertEqual(cfg.section("news")["feeds"][0]["name"], "https://example.com/feed")

    def test_scan_excludes_are_a_list(self) -> None:
        cfg = Config()
        self.assertIn(".git", cfg.section("system")["scan_excludes"])

    def test_log_defaults_and_validation(self) -> None:
        cfg = Config()
        self.assertTrue(cfg.section("logs")["enabled"])
        self.assertTrue(cfg.section("logs")["paths"])
        with self.assertRaises(ConfigError):
            Config({"logs": {"paths": "not-a-list"}})
        with self.assertRaises(ConfigError):
            Config({"logs": {"max_bytes_per_file": 0}})


class RootConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_glob_expansion_and_symlink_skip(self) -> None:
        (self.tmp / "a").mkdir()
        (self.tmp / "b").mkdir()
        (self.tmp / "link").symlink_to(self.tmp / "a")
        roots = roots_from_config(
            {
                "min_age_days": 9,
                "roots": [
                    {"path": str(self.tmp / "*"), "category": "cache"},
                    {"path": str(self.tmp / "nope"), "category": "nope"},
                ],
            }
        )
        self.assertEqual({root.path.name for root in roots}, {"a", "b"})
        self.assertTrue(all(root.min_age_days == 9 for root in roots))

    def test_protected_split(self) -> None:
        root = self.tmp / "root"
        root.mkdir()
        exact, trees = protected_sets(
            [str(self.tmp), str(self.tmp / "secret"), str(root / "nested")],
            [type("R", (), {"resolved": root.resolve()})()],
        )
        self.assertIn(self.tmp.resolve(), exact)
        self.assertIn(self.tmp.resolve() / "secret", trees)
        self.assertIn((root / "nested").resolve(), trees)


if __name__ == "__main__":
    unittest.main()
