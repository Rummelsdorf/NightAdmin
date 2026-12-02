# NightAdmin — TODO

Status: **v0.1 prototype**. The nightly loop works end-to-end; the list below is
ordered by value, not by effort. Nothing here is a promise.

## Shipped in 0.1

- [x] Nightly systemd user timer (03:00, `Persistent=true`, catch-up after sleep)
- [x] Allowlist + age + quota + symlink-safe cleanup policy
- [x] Recoverable quarantine with manifest, retention purge, and `undo`
- [x] Local-LLM cleanup ranking by id (model cannot choose paths or actions)
- [x] Deterministic `safe` fallback when Ollama is unavailable
- [x] RSS/Atom fetching, cross-run de-duplication via SQLite, source balancing
- [x] Local news briefing with id-cited sources (no hallucinated links)
- [x] Report: news first, then machine health, cleanup, findings, trend, diagnostics
- [x] JSON sidecar + `latest.md` symlink + report rotation
- [x] Read-only, soft-failing probes: disks, memory, load, failed units,
      pending updates, journal size, large files, broken symlinks
- [x] Read-only system-log scan: tail readable files (or journald fallback),
      group errors/warnings, and attach a rule-based possible fix; flags the
      issues NightAdmin can mitigate itself (e.g. a full disk)
- [x] `doctor`, `news`, `cleanup`, `undo`, `quarantine`, `report`, `schedule` CLIs
- [x] 77 offline unit/integration tests + GitHub Actions matrix (3.11–3.13)
- [x] CPU performance budget and single-pass prompt design

## Next (v0.2) — make it more useful without making it riskier

- [ ] **Tool-calling agent loop.** Give the model read-only tools (`du`,
      `systemctl status`, `journalctl errors`) to investigate anomalies, with a
      hard step/time budget. Cleanup stays single-shot and policy-gated.
- [ ] **Journal vacuum as an explicit action.** Report the command today; later
      offer an opt-in polkit helper or a user-scoped `journalctl --user` vacuum.
- [ ] **HTML report + responsive single file.** Same data, nicer for phones.
- [ ] **Delivery plugins:** email (SMTP), Matrix/Telegram, ntfy, or just
      `notify-send` with a click-to-open action.
- [ ] **Weekly rollup.** Aggregate the last 7 reports: freed space, recurring
      warnings, most active news sources.
- [ ] **Config validation command** (`nightadmin config check`) with warnings for
      roots that overlap protected paths or are on a different filesystem.
- [ ] **Prompt regression fixtures.** Golden news items with expected citation
      constraints; run against 2B/4B before changing prompts.
- [ ] **Model benchmark/selection.** `nightadmin doctor --bench` measures tok/s
      and recommends a model/context for this machine.
- [ ] **Smarter cache age.** Track per-entry size deltas between runs and only
      quarantine entries that stopped growing (needs a small index).
- [ ] **Duplicate large files detector** (read-only report, then optional
      hardlink plan) with inode + size + partial hash confirmation.
- [ ] **Directory-level disk treemap** for the report (top 10 dirs under home).

## Later (v0.3+) — platform and polish

- [ ] `apt`/`dnf`/`pacman` update *check* via native libraries (still no installs)
- [ ] Package cleanup with a dedicated root helper and explicit user approval
      (`apt clean`, `paccache -r`), never silent
- [ ] SMART/NVMe health via `smartctl` when available (read-only)
- [ ] Snapshot-aware cleanup: skip candidates covered by an active btrfs/snapper
      snapshot so "freed" space is real
- [ ] LUKS/removable-drive handling: skip roots on unmounted or network filesystems
- [ ] Cross-distro test matrix (Fedora, Arch, Debian) and a container CI smoke test
- [ ] Package it: `.deb`, AUR `nightadmin-git`, and a Nix flake
- [ ] Installer that writes config with detected roots instead of shipping defaults
- [ ] Optional encrypted report (age/GPG) for shared machines
- [ ] macOS/BSD port? Probes are Linux-specific; likely a separate backend.
- [ ] TUI dashboard (`nightadmin tui`) over the JSON sidecars
- [ ] i18n for report labels (German first)
- [ ] Better fallback summaries with extractive TF-IDF when no LLM is present

## Known limitations / sharp edges

- The LLM planner is single-shot; it cannot explain *why* it kept an entry
  beyond the short reason string. A bounded agent loop is the v0.2 goal.
- `scan_home` is time-boxed (45 s) and skips hidden noise, so the "largest files"
  list can be partial on very large homes. The report says when it runs out of time.
- Age is based on the top-level entry's `mtime`. A cache directory touched by a
  single new file looks young and is skipped — safe, but occasionally slow to clean.
- Quarantine sessions are named to the second; two runs in the same second get a
  numeric suffix. Purge only considers sessions with a valid manifest.
- `Persistent=true` means a missed 03:00 run fires at the next wake-up, which may
  be during the workday. Tell the timer a maintenance window if that matters.
- The report writes real hostnames and paths. Keep the repo private if that is
  sensitive; `reports/` and `config.toml` are already gitignored.
- Notification requires a user D-Bus session; failures are silent by design.
- Log fixes are rule-based, not model-generated. Known patterns (disk I/O,
  OOM, ACPI, service failures, network, thermal, AppArmor, Tor, desktop apps)
  get a specific hint; everything else gets a generic "inspect and fix" hint.
  The scanner never edits logs and cannot run privileged repair tools.
- Log counts are grouped by a normalised message signature. Scanning both
  `syslog` and `kern.log` is de-duplicated by timestamp + message, but a line
  repeated with different volatile values may still appear in separate groups.
