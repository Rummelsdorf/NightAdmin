"""Disk tidy-up with a deterministic safety layer.

The local LLM is only allowed to *rank pre-vetted candidates by id*. It never
sees a shell, never supplies a path, and never decides policy. Every deletion
is re-validated here, is limited by quotas, and moves files into a quarantine
that can be restored for ``quarantine_days``.
"""

from __future__ import annotations

import glob
import json
import os
import shutil
import stat
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from .llm import ChatOptions, LLMError, Ollama
from .system import path_size

GiB = 1024**3
MiB = 1024**2


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Root:
    path: Path
    category: str
    min_age_days: float

    @property
    def resolved(self) -> Path:
        return self.path.resolve()


@dataclass
class Candidate:
    id: int
    path: Path
    root: Root
    kind: str
    bytes: int
    age_days: float
    # Path relative to the root. Large directories are split into children so
    # a single huge cache can be cleaned across several nights.
    rel: Path | None = None

    @property
    def category(self) -> str:
        return self.root.category

    @property
    def relative(self) -> Path:
        return self.rel if self.rel is not None else Path(self.path.name)

    @property
    def display(self) -> str:
        return str(self.path)


@dataclass
class Decision:
    candidate: Candidate
    action: str  # "delete" | "keep"
    reason: str
    source: str  # "llm" | "fallback"


@dataclass
class MovedEntry:
    original: str
    stored: str
    bytes: int
    category: str
    reason: str
    relative: str = ""


@dataclass
class CleanupPlan:
    decisions: list[Decision]
    llm_used: bool
    llm_error: str | None = None
    candidates_seen: int = 0
    candidates_considered: int = 0
    scan_seconds: float = 0.0

    @property
    def to_delete(self) -> list[Decision]:
        return [d for d in self.decisions if d.action == "delete"]


@dataclass
class CleanupResult:
    session: str | None = None
    dry_run: bool = True
    moved: list[MovedEntry] = field(default_factory=list)
    skipped: list[tuple[Candidate, str]] = field(default_factory=list)
    rejected: list[tuple[Candidate, str]] = field(default_factory=list)
    purged_sessions: int = 0
    purged_bytes: int = 0
    error: str | None = None

    @property
    def moved_bytes(self) -> int:
        return sum(entry.bytes for entry in self.moved)


# ---------------------------------------------------------------------------
# Configuration helpers
# ---------------------------------------------------------------------------


def roots_from_config(config: dict[str, Any]) -> list[Root]:
    """Expand configured cache roots. Globs may match several directories."""
    roots: list[Root] = []
    default_age = float(config.get("min_age_days", 7))
    for entry in config.get("roots", []):
        pattern = os.path.expandvars(os.path.expanduser(str(entry["path"])))
        paths = [Path(p) for p in glob.glob(pattern)]
        if not paths:
            # Keep a non-existent configured root out of the scan, but do not
            # fail: caches appear and disappear between runs.
            continue
        for path in paths:
            if path.is_symlink() or not path.is_dir():
                continue
            roots.append(
                Root(
                    path=path.absolute(),
                    category=str(entry.get("category", path.name)),
                    min_age_days=float(entry.get("min_age_days", default_age)),
                )
            )
    # Longest path first so nested roots resolve to the most specific category.
    roots.sort(key=lambda root: len(str(root.path)), reverse=True)
    return roots


def protected_sets(protected: Iterable[str], roots: Iterable[Root]) -> tuple[set[Path], set[Path]]:
    """Split protected paths into exact-only ancestors of roots and safe trees.

    ``~/.cache`` must be protected from deletion as a whole, yet its children
    are legitimate roots. Sensitive directories such as ``~/.ssh`` should
    protect their entire subtree.
    """
    root_paths = [root.resolved for root in roots]
    exact: set[Path] = set()
    trees: set[Path] = set()
    for raw in protected:
        path = Path(os.path.expandvars(os.path.expanduser(str(raw)))).resolve()
        if any(root == path or root.is_relative_to(path) for root in root_paths):
            exact.add(path)
        else:
            trees.add(path)
    return exact, trees


# ---------------------------------------------------------------------------
# Scanning
# ---------------------------------------------------------------------------


def _entry_age_days(path: Path) -> float:
    try:
        mtime = path.stat(follow_symlinks=False).st_mtime
    except OSError:
        return -1.0
    return max(0.0, (time.time() - mtime) / 86400)


MAX_EXPAND_DEPTH = 2


def scan_candidates(
    roots: list[Root],
    *,
    max_candidates: int = 400,
    time_budget: float = 90.0,
    max_entry_bytes: int | None = None,
) -> tuple[list[Candidate], int, float]:
    """List quarantinable entries inside each root, largest first.

    A directory bigger than the per-run byte budget cannot be moved in one
    piece; instead its children become candidates (up to two levels deep), so
    a 6 GB cache is cleaned over several nights rather than never.
    """
    started = time.monotonic()
    deadline = started + time_budget
    raw: list[Candidate] = []
    seen_count = 0
    # Give each root a slice of the raw pool so a huge cache with tiny children
    # cannot starve the other roots before the largest-first sort happens.
    per_root_cap = max(12, (max_candidates * 8) // max(1, len(roots)))

    def consider(path: Path, root: Root, rel: Path, depth: int, bucket: list[Candidate]) -> None:
        nonlocal seen_count
        if len(bucket) >= per_root_cap or time.monotonic() > deadline:
            return
        seen_count += 1
        try:
            st = path.lstat()
        except OSError:
            return
        if stat.S_ISLNK(st.st_mode):
            return
        if not (stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode)):
            return
        age = _entry_age_days(path)
        if age < root.min_age_days:
            return
        size = st.st_size if stat.S_ISREG(st.st_mode) else path_size(path, deadline)
        if size <= 0:
            return

        if (
            stat.S_ISDIR(st.st_mode)
            and max_entry_bytes
            and size > max_entry_bytes
            and depth < MAX_EXPAND_DEPTH
        ):
            try:
                children = list(os.scandir(path))
            except OSError:
                children = []
            if children:
                for child in children:
                    consider(Path(child.path), root, rel / child.name, depth + 1, bucket)
                return

        bucket.append(
            Candidate(
                id=0,
                path=path,
                root=root,
                kind="dir" if stat.S_ISDIR(st.st_mode) else "file",
                bytes=size,
                age_days=age,
                rel=rel,
            )
        )

    for root in roots:
        if time.monotonic() > deadline:
            break
        try:
            entries = list(os.scandir(root.path))
        except OSError:
            continue
        bucket: list[Candidate] = []
        for entry in entries:
            consider(Path(entry.path), root, Path(entry.name), 0, bucket)
        raw.extend(bucket)

    raw.sort(key=lambda cand: cand.bytes, reverse=True)
    raw = raw[:max_candidates]
    for index, candidate in enumerate(raw):
        candidate.id = index
    return raw, seen_count, time.monotonic() - started


# ---------------------------------------------------------------------------
# Safety policy
# ---------------------------------------------------------------------------


class Policy:
    """The final authority on what may be quarantined."""

    def __init__(self, roots: list[Root], protected: Iterable[str], quarantine_dir: Path):
        self.roots = roots
        self.protected_exact, self.protected_trees = protected_sets(protected, roots)
        self.quarantine_dir = quarantine_dir.resolve()

    def check(self, candidate: Candidate) -> tuple[bool, str]:
        path = candidate.path
        if not path.is_absolute():
            return False, "path is not absolute"
        try:
            st = path.lstat()
        except OSError as exc:
            return False, f"cannot stat: {exc}"
        if stat.S_ISLNK(st.st_mode):
            return False, "path is a symlink"
        if not (stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode)):
            return False, "not a regular file or directory"
        if path == self.quarantine_dir or path.is_relative_to(self.quarantine_dir):
            return False, "inside the quarantine"
        if os.path.ismount(path):
            return False, "path is a mount point"

        root = candidate.root.resolved
        try:
            resolved = path.resolve(strict=True)
        except OSError as exc:
            return False, f"cannot resolve: {exc}"
        if resolved != root and not resolved.is_relative_to(root):
            return False, "outside its configured root"
        if resolved == root:
            return False, "refusing to quarantine a root itself"

        # Refuse if any path component below the root is a symlink.
        probe = path
        while probe != root:
            if probe.is_symlink():
                return False, f"symlink in path: {probe}"
            parent = probe.parent
            if parent == probe:
                break
            probe = parent

        if resolved in self.protected_exact:
            return False, "path is protected"
        for tree in self.protected_trees:
            if resolved == tree or resolved.is_relative_to(tree):
                return False, f"inside protected directory {tree}"

        age = _entry_age_days(path)
        if age < 0:
            return False, "cannot determine age"
        if age < candidate.root.min_age_days:
            return False, (
                f"touched {age:.1f} days ago, minimum is "
                f"{candidate.root.min_age_days:.0f} days"
            )
        return True, "eligible"


# ---------------------------------------------------------------------------
# LLM ranking
# ---------------------------------------------------------------------------

CLEANUP_SYSTEM = """You are NightAdmin's cleanup planner, running offline on the user's own computer.
Every listed entry already passed a strict safety policy: it is inside an
approved cache root, is at least the minimum age, is not a symlink, and is a
regenerable pip/npm/uv/ccache/thumbnail cache. A careful admin would clean
these. Decide which ids to move to a 7-day quarantine tonight.

Rules:
- Select every clearly regenerable cache entry.
- Exclude anything that looks like models, datasets, source code, documents,
  credentials, or game data.
- Prefer large entries when in doubt: the goal is to reclaim space.
- Use ONLY the numeric ids provided. Never invent an id or a path.
- Reply with JSON only, shaped exactly as: {"delete": [3, 7]}
"""


def llm_decisions(
    client: Ollama,
    candidates: list[Candidate],
    constraint_mb: int,
) -> tuple[list[Decision], str | None]:
    """Ask the model which ids to delete. Returns ([], error) if it cannot help."""
    if not candidates:
        return [], None
    lines = [
        f"{c.id} | {c.bytes / MiB:8.1f} MB | {c.age_days:5.1f} d | "
        f"{c.category:<12} | {c.kind:<4} | {c.display}"
        for c in candidates
    ]
    user = (
        f"Tonight's budget is about {constraint_mb} MB. Candidate cache entries:\n\n"
        + "\n".join(lines)
        + "\n\nReturn the JSON ids to delete now."
    )
    # Compact output keeps a 2B CPU model inside the nightly time budget.
    options = ChatOptions(temperature=0.1, num_ctx=4096, num_predict=220, json_mode=True)
    try:
        payload = client.chat_json(CLEANUP_SYSTEM, user, options)
    except LLMError as exc:
        return [], str(exc)

    if not isinstance(payload, dict):
        return [], "model returned JSON that is not an object"

    ids: list = []
    if isinstance(payload.get("delete"), list):
        ids = payload["delete"]
    elif isinstance(payload.get("decisions"), list):
        # Tolerate the more verbose schema from older prompts.
        for item in payload["decisions"]:
            if isinstance(item, dict) and str(item.get("action", "")).lower() == "delete":
                ids.append(item.get("id"))
    else:
        return [], "model returned JSON without a 'delete' list"

    by_id = {c.id: c for c in candidates}
    decisions: list[Decision] = []
    seen: set[int] = set()
    for raw_id in ids:
        try:
            cid = int(raw_id)
        except (TypeError, ValueError):
            continue
        if cid not in by_id or cid in seen:
            continue
        seen.add(cid)
        decisions.append(Decision(by_id[cid], "delete", "selected by the local planner", "llm"))
    return decisions, None


def fallback_decisions(candidates: list[Candidate], reason: str) -> list[Decision]:
    return [Decision(c, "delete", reason, "fallback") for c in candidates]


# ---------------------------------------------------------------------------
# Quarantine
# ---------------------------------------------------------------------------


class Quarantine:
    """Recoverable storage for quarantined cache entries."""

    def __init__(self, root: Path, retention_days: int):
        self.root = root
        self.retention_days = retention_days

    def _session_dir(self) -> Path:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        path = self.root / stamp
        suffix = 1
        while path.exists():
            path = self.root / f"{stamp}-{suffix}"
            suffix += 1
        return path

    @staticmethod
    def _manifest_path(session: Path) -> Path:
        return session / "manifest.json"

    def _write_manifest(self, session: Path, entries: list[MovedEntry]) -> None:
        payload = {
            "session": session.name,
            "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "retention_days": self.retention_days,
            "entries": [
                {
                    "original": entry.original,
                    "stored": entry.stored,
                    "bytes": entry.bytes,
                    "category": entry.category,
                    "reason": entry.reason,
                }
                for entry in entries
            ],
        }
        tmp = self._manifest_path(session).with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        os.replace(tmp, self._manifest_path(session))

    def move(self, decisions: list[Decision]) -> tuple[str | None, list[MovedEntry], list[tuple[Candidate, str]]]:
        """Move entries into a new session. Returns (session, moved, errors)."""
        if not decisions:
            return None, [], []
        session = self._session_dir()
        try:
            session.mkdir(parents=True, exist_ok=False)
        except OSError as exc:
            return None, [], [(d.candidate, f"cannot create quarantine session: {exc}") for d in decisions]

        moved: list[MovedEntry] = []
        errors: list[tuple[Candidate, str]] = []
        for decision in decisions:
            candidate = decision.candidate
            relative = candidate.relative
            if relative.is_absolute() or ".." in relative.parts:
                errors.append((candidate, "unsafe relative path"))
                continue
            dest = session / candidate.category / relative
            try:
                dest.parent.mkdir(parents=True, exist_ok=True)
                if dest.exists():
                    raise OSError(f"destination already exists: {dest}")
                shutil.move(str(candidate.path), str(dest))
            except OSError as exc:
                errors.append((candidate, str(exc)))
                continue
            stored = str(dest.relative_to(session))
            moved.append(
                MovedEntry(
                    original=str(candidate.path),
                    stored=stored,
                    bytes=candidate.bytes,
                    category=candidate.category,
                    reason=decision.reason,
                    relative=relative.as_posix(),
                )
            )
            self._write_manifest(session, moved)

        if not moved:
            try:
                shutil.rmtree(session)
            except OSError:
                pass
            return None, [], errors
        self._write_manifest(session, moved)
        return session.name, moved, errors

    def sessions(self) -> list[Path]:
        if not self.root.is_dir():
            return []
        return sorted(
            path
            for path in self.root.iterdir()
            if path.is_dir() and self._manifest_path(path).exists()
        )

    def purge(self, *, dry_run: bool = False, now: float | None = None) -> tuple[int, int]:
        """Remove sessions older than the retention period. Returns (n, bytes)."""
        now = now if now is not None else time.time()
        cutoff = now - self.retention_days * 86400
        count, freed = 0, 0
        for session in self.sessions():
            try:
                manifest = json.loads(self._manifest_path(session).read_text(encoding="utf-8"))
                created = datetime.fromisoformat(manifest["created_at"]).timestamp()
                size = sum(int(entry.get("bytes", 0)) for entry in manifest.get("entries", []))
            except (OSError, ValueError, KeyError, TypeError):
                continue
            if created >= cutoff:
                continue
            count += 1
            freed += size
            if not dry_run:
                try:
                    shutil.rmtree(session)
                except OSError:
                    count -= 1
                    freed -= size
        return count, freed

    def restore(self, session_name: str) -> tuple[int, int, list[str]]:
        """Undo a quarantine session. Returns (restored, bytes, problems)."""
        session = self.root / session_name
        manifest_path = self._manifest_path(session)
        if not manifest_path.exists():
            return 0, 0, [f"no manifest for session {session_name}"]
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        restored, total, problems = 0, 0, []
        for entry in manifest.get("entries", []):
            source = (session / entry["stored"]).resolve()
            if not source.is_relative_to(session.resolve()):
                problems.append(f"unsafe stored path: {entry['stored']}")
                continue
            target = Path(entry["original"])
            if not source.exists():
                problems.append(f"missing in quarantine: {entry['stored']}")
                continue
            if target.exists():
                problems.append(f"target exists, not overwriting: {target}")
                continue
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(source), str(target))
            except OSError as exc:
                problems.append(f"{target}: {exc}")
                continue
            restored += 1
            total += int(entry.get("bytes", 0))
        if restored and not problems:
            try:
                shutil.rmtree(session)
            except OSError as exc:
                problems.append(f"could not remove empty session: {exc}")
        return restored, total, problems


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------


def execute(
    plan: CleanupPlan,
    policy: Policy,
    quarantine: Quarantine,
    *,
    dry_run: bool,
    max_entries: int,
    max_bytes: int,
    now: float | None = None,
) -> CleanupResult:
    """Validate and apply a plan under quotas. Never raises for one bad entry."""
    result = CleanupResult(dry_run=dry_run)
    eligible: list[Decision] = []
    for decision in plan.to_delete:
        ok, why = policy.check(decision.candidate)
        if not ok:
            result.rejected.append((decision.candidate, why))
            continue
        eligible.append(decision)

    # Largest first: the point is to free space, not to delete the most files.
    eligible.sort(key=lambda d: d.candidate.bytes, reverse=True)
    budget = max_bytes
    accepted: list[Decision] = []
    for decision in eligible:
        candidate = decision.candidate
        if len(accepted) >= max_entries:
            result.skipped.append((candidate, f"entry quota of {max_entries} reached"))
            continue
        if candidate.bytes > budget:
            result.skipped.append((candidate, "per-run byte budget reached"))
            continue
        budget -= candidate.bytes
        accepted.append(decision)

    if dry_run:
        result.moved = [
            MovedEntry(
                str(d.candidate.path),
                "",
                d.candidate.bytes,
                d.candidate.category,
                d.reason,
                d.candidate.relative.as_posix(),
            )
            for d in accepted
        ]
        result.session = None
        return result

    session, moved, errors = quarantine.move(accepted)
    result.session = session
    result.moved = moved
    result.rejected.extend(errors)
    return result
