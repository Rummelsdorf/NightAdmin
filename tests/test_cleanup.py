import json
import os
import tempfile
import time
import unittest
from pathlib import Path

from nightadmin.cleanup import (
    Candidate,
    CleanupPlan,
    Decision,
    Policy,
    Quarantine,
    Root,
    execute,
    fallback_decisions,
    llm_decisions,
    protected_sets,
    roots_from_config,
    scan_candidates,
)

MiB = 1024**2


def set_age_days(path: Path, days: float) -> None:
    stamp = time.time() - days * 86400
    os.utime(path, (stamp, stamp), follow_symlinks=False)


class CleanupTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.home = self.tmp / "home"
        self.cache = self.home / ".cache"
        self.root_dir = self.cache / "pip"
        self.root_dir.mkdir(parents=True)
        self.root = Root(self.root_dir, "pip", min_age_days=7)
        self.quarantine_dir = self.home / ".local" / "share" / "nightadmin" / "quarantine"
        self.messages: list[str] = []

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def make_entry(self, name: str, age_days: float = 30, size: int = 2048) -> Path:
        path = self.root_dir / name
        path.mkdir()
        (path / "blob.bin").write_bytes(b"x" * size)
        set_age_days(path, age_days)
        return path

    def policy(self, protected: list[str] | None = None) -> Policy:
        return Policy(
            [self.root],
            protected if protected is not None else [str(self.home), str(self.cache)],
            self.quarantine_dir,
        )

    def candidate(self, path: Path, size: int = 2048, age: float = 30) -> Candidate:
        return Candidate(0, path, self.root, "dir", size, age)


class PolicyTests(CleanupTestBase):
    def test_accepts_old_cache_entry(self) -> None:
        entry = self.make_entry("http-v2")
        ok, why = self.policy().check(self.candidate(entry))
        self.assertTrue(ok, why)

    def test_rejects_young_entry(self) -> None:
        entry = self.make_entry("fresh", age_days=1)
        ok, why = self.policy().check(self.candidate(entry))
        self.assertFalse(ok)
        self.assertIn("minimum is 7", why)

    def test_rejects_symlink(self) -> None:
        target = self.tmp / "outside"
        target.mkdir()
        link = self.root_dir / "link"
        link.symlink_to(target)
        ok, why = self.policy().check(self.candidate(link))
        self.assertFalse(ok)
        self.assertIn("symlink", why)

    def test_rejects_root_itself(self) -> None:
        ok, why = self.policy().check(self.candidate(self.root_dir))
        self.assertFalse(ok)
        self.assertIn("root itself", why)

    def test_rejects_path_outside_root(self) -> None:
        outside = self.tmp / "elsewhere"
        outside.mkdir()
        ok, why = self.policy().check(self.candidate(outside))
        self.assertFalse(ok)
        self.assertIn("outside", why)

    def test_rejects_protected_tree(self) -> None:
        root_dir = self.tmp / "cache"
        protected = root_dir / "precious"
        entry = protected / "keep"
        entry.mkdir(parents=True)
        set_age_days(entry, 30)
        root = Root(root_dir, "fake", min_age_days=0)
        # A protected subtree *inside* a root must protect its contents.
        policy = Policy([root], [str(protected)], self.quarantine_dir)
        candidate = Candidate(0, entry, root, "dir", 10, 30)
        ok, why = policy.check(candidate)
        self.assertFalse(ok)
        self.assertIn("protected", why)

    def test_protected_ancestors_are_exact_only(self) -> None:
        exact, trees = protected_sets([str(self.home), str(self.cache)], [self.root])
        self.assertIn(self.cache.resolve(), exact)
        self.assertIn(self.home.resolve(), exact)
        self.assertNotIn(self.cache.resolve(), trees)


class QuarantineTests(CleanupTestBase):
    def test_move_and_restore_roundtrip(self) -> None:
        entry = self.make_entry("http-v2", size=5000)
        quarantine = Quarantine(self.quarantine_dir, retention_days=7)
        decision = Decision(self.candidate(entry, size=5000), "delete", "old cache", "llm")

        session, moved, errors = quarantine.move([decision])
        self.assertIsNotNone(session)
        self.assertEqual(errors, [])
        self.assertFalse(entry.exists())
        self.assertEqual(len(moved), 1)
        manifest = json.loads((self.quarantine_dir / session / "manifest.json").read_text())
        self.assertEqual(manifest["entries"][0]["original"], str(entry))

        restored, total, problems = quarantine.restore(session)
        self.assertEqual(restored, 1)
        self.assertEqual(total, 5000)
        self.assertEqual(problems, [])
        self.assertTrue((entry / "blob.bin").exists())
        self.assertFalse((self.quarantine_dir / session).exists())

    def test_restore_refuses_to_overwrite(self) -> None:
        entry = self.make_entry("npm", size=10)
        quarantine = Quarantine(self.quarantine_dir, retention_days=7)
        decision = Decision(self.candidate(entry, size=10), "delete", "old", "llm")
        session, _, _ = quarantine.move([decision])
        entry.mkdir()  # something reappeared at the original location
        restored, _, problems = quarantine.restore(session)  # type: ignore[arg-type]
        self.assertEqual(restored, 0)
        self.assertTrue(any("not overwriting" in problem for problem in problems))

    def test_purge_only_removes_expired_sessions(self) -> None:
        quarantine = Quarantine(self.quarantine_dir, retention_days=7)
        old = self.make_entry("old", size=10)
        new = self.make_entry("new", size=20)
        s1, _, _ = quarantine.move([Decision(self.candidate(old, 10), "delete", "x", "llm")])
        s2, _, _ = quarantine.move([Decision(self.candidate(new, 20), "delete", "x", "llm")])
        manifest_path = self.quarantine_dir / s1 / "manifest.json"
        manifest = json.loads(manifest_path.read_text())
        manifest["created_at"] = "2020-01-01T00:00:00+00:00"
        manifest_path.write_text(json.dumps(manifest))

        count, freed = quarantine.purge()
        self.assertEqual(count, 1)
        self.assertEqual(freed, 10)
        self.assertFalse((self.quarantine_dir / s1).exists())
        self.assertTrue((self.quarantine_dir / s2).exists())


class ExecuteTests(CleanupTestBase):
    def test_dry_run_moves_nothing(self) -> None:
        entry = self.make_entry("big", size=100)
        plan = CleanupPlan([Decision(self.candidate(entry, 100), "delete", "old", "llm")], True)
        result = execute(
            plan,
            self.policy(),
            Quarantine(self.quarantine_dir, 7),
            dry_run=True,
            max_entries=10,
            max_bytes=MiB,
        )
        self.assertTrue(entry.exists())
        self.assertEqual(len(result.moved), 1)
        self.assertTrue(result.dry_run)

    def test_quotas_pick_largest_and_respect_byte_budget(self) -> None:
        a = self.make_entry("a", size=10)
        b = self.make_entry("b", size=10)
        c = self.make_entry("c", size=10)
        decisions = [
            Decision(self.candidate(a, 5 * MiB), "delete", "", "llm"),
            Decision(self.candidate(b, 3 * MiB), "delete", "", "llm"),
            Decision(self.candidate(c, 1 * MiB), "delete", "", "llm"),
        ]
        result = execute(
            CleanupPlan(decisions, True),
            self.policy(),
            Quarantine(self.quarantine_dir, 7),
            dry_run=False,
            max_entries=2,
            max_bytes=4 * MiB,
        )
        self.assertEqual([Path(e.original).name for e in result.moved], ["b", "c"])
        self.assertTrue(a.exists())
        self.assertFalse(b.exists())
        self.assertFalse(c.exists())
        self.assertTrue(
            any("quota" in why or "budget" in why for _, why in result.skipped)
        )

    def test_policy_rejections_are_reported(self) -> None:
        young = self.make_entry("young", age_days=1)
        plan = CleanupPlan([Decision(self.candidate(young, 10), "delete", "", "llm")], True)
        result = execute(
            plan,
            self.policy(),
            Quarantine(self.quarantine_dir, 7),
            dry_run=False,
            max_entries=10,
            max_bytes=MiB,
        )
        self.assertEqual(result.moved, [])
        self.assertEqual(len(result.rejected), 1)
        self.assertTrue(young.exists())


class ScanTests(CleanupTestBase):
    def test_scans_only_old_entries_and_sorts_by_size(self) -> None:
        big = self.make_entry("big", size=4096)
        small = self.make_entry("small", size=64)
        self.make_entry("young", age_days=1, size=9999)
        candidates, seen, seconds = scan_candidates([self.root], max_candidates=10)
        names = [candidate.path.name for candidate in candidates]
        self.assertEqual(names, ["big", "small"])
        self.assertEqual([candidate.id for candidate in candidates], [0, 1])
        self.assertGreaterEqual(seen, 3)
        self.assertGreaterEqual(seconds, 0)
        self.assertEqual(candidates[0].bytes, 4096)

    def test_roots_from_globs_and_ages(self) -> None:
        second = self.cache / "uv"
        second.mkdir()
        config = {
            "roots": [
                {"path": str(self.cache / "*"), "category": "generic", "min_age_days": 3},
                {"path": str(self.cache / "missing"), "category": "missing"},
            ],
            "min_age_days": 9,
        }
        roots = roots_from_config(config)
        self.assertEqual({root.path.name for root in roots}, {"pip", "uv"})
        self.assertTrue(all(root.min_age_days == 3 for root in roots))

    def test_fallback_marks_everything(self) -> None:
        a = self.make_entry("a")
        decisions = fallback_decisions([self.candidate(a)], "model down")
        self.assertEqual(len(decisions), 1)
        self.assertEqual(decisions[0].action, "delete")
        self.assertEqual(decisions[0].source, "fallback")

    def test_oversized_directory_is_split_into_children(self) -> None:
        big = self.root_dir / "http-v2"
        big.mkdir()
        for index in range(3):
            part = big / f"part{index}"
            part.mkdir()
            (part / "blob").write_bytes(b"x" * 100)
            set_age_days(part, 30)
        set_age_days(big, 30)

        candidates, _, _ = scan_candidates(
            [self.root], max_candidates=10, max_entry_bytes=250
        )
        relatives = {candidate.relative.as_posix() for candidate in candidates}
        self.assertNotIn("http-v2", relatives)
        self.assertEqual(
            relatives,
            {"http-v2/part0", "http-v2/part1", "http-v2/part2"},
        )
        self.assertTrue(all(candidate.bytes == 100 for candidate in candidates))


class LlmDecisionTests(unittest.TestCase):
    class FakeClient:
        def __init__(self, payload):
            self.payload = payload

        def chat_json(self, system, user, options=None):
            return self.payload

    def candidates(self) -> list[Candidate]:
        root = Root(Path("/tmp/cache"), "pip", 7)
        return [
            Candidate(0, Path("/tmp/cache/a"), root, "dir", 10, 30),
            Candidate(1, Path("/tmp/cache/b"), root, "dir", 20, 30),
        ]

    def test_compact_schema(self) -> None:
        decisions, error = llm_decisions(
            self.FakeClient({"delete": [1, 99, "bad"]}), self.candidates(), 100
        )
        self.assertIsNone(error)
        self.assertEqual([d.candidate.id for d in decisions], [1])
        self.assertEqual(decisions[0].source, "llm")

    def test_legacy_schema_is_tolerated(self) -> None:
        payload = {
            "decisions": [
                {"id": 0, "action": "delete", "reason": "old"},
                {"id": 1, "action": "keep", "reason": "keep"},
            ]
        }
        decisions, error = llm_decisions(self.FakeClient(payload), self.candidates(), 100)
        self.assertIsNone(error)
        self.assertEqual([d.candidate.id for d in decisions], [0])

    def test_missing_schema_is_an_error(self) -> None:
        decisions, error = llm_decisions(self.FakeClient({"oops": []}), self.candidates(), 100)
        self.assertEqual(decisions, [])
        self.assertIn("delete", error or "")

    def test_empty_delete_list_is_a_valid_noop(self) -> None:
        decisions, error = llm_decisions(self.FakeClient({"delete": []}), self.candidates(), 100)
        self.assertIsNone(error)
        self.assertEqual(decisions, [])


if __name__ == "__main__":
    unittest.main()
