# NightAdmin

**A local-LLM night shift for your PC.** While you sleep, NightAdmin quietly
moves disposable caches into a recoverable quarantine, checks your machine's
health, reads the tech/AI news, and leaves one Markdown report on your desk:
**news summary first, system report second**.

No cloud API. No accounts. No telemetry. The only network traffic is the RSS
feeds you configure; all summarization runs on `localhost` through
[Ollama](https://ollama.com).

```
┌──────────────────────────────────────────────────────────────┐
│ 03:00  systemd user timer (catches up after sleep)           │
└───────────────────────────┬──────────────────────────────────┘
                            ▼
        ┌───────────────────────────────────────────┐
        │ scan pre-vetted cache roots               │
        │  └─ age + quota policy                    │
        │     └─ local LLM ranks entries by id      │◄── Ollama
        │        └─ policy re-validates every entry │
        │           └─ move → quarantine (7 days)   │
        ├───────────────────────────────────────────┤
        │ fetch RSS/Atom → de-dupe → local LLM      │◄── Ollama
        │  └─ top stories (ids only, never URLs)    │
        ├───────────────────────────────────────────┤
        │ scan readable logs → grouped errors       │
        │  └─ rule-based fixes (never edits logs)   │
        ├───────────────────────────────────────────┤
        │ collect system health + trends            │
        └───────────────────┬───────────────────────┘
                            ▼
             reports/2026-12-02_030012.md
             reports/2026-12-02_030012.json
             reports/latest.md  →  latest report
```

---

## What the report contains

1. **News — tech & AI** — 3–6 top stories with a one-sentence "why it matters",
   source links, notable extras, and per-feed status.
2. **Local system report** — distro/kernel/uptime/load/memory/disks, a
   **System logs** section that groups errors and warnings from readable log
   files and attaches a possible fix to each, cleanup actions by category,
   safety rejections, findings such as failed units or pending updates, and a
   comparison with the previous run.

See [`examples/report.example.md`](examples/report.example.md) for the full shape.

## Quick start

Requirements: Linux, Python **3.11+**, [Ollama](https://ollama.com) running,
and a small model (`qwen3.5:2b` is the default; anything that follows
instructions works).

```bash
git clone https://github.com/Rummelsdorf/NightAdmin.git
cd NightAdmin

ollama pull qwen3.5:2b
cp config.example.toml config.toml    # optional: defaults work
python3 -m nightadmin doctor          # checks model, feeds, dirs, timer
python3 -m nightadmin run --dry-run   # first look: report only, no changes
python3 -m nightadmin schedule install  # nightly at 03:00
```

Then read `reports/latest.md`. No `pip install` is needed; the project is
dependency-free and runs straight from the checkout. `pip install -e .`
only adds the `nightadmin` command to your `PATH`.

## Commands

| Command | What it does |
| --- | --- |
| `nightadmin run --dry-run` | Full pipeline, but quarantine nothing. |
| `nightadmin run --apply` | Force applying, even if config says `apply = false`. |
| `nightadmin run --no-news` | Tidy + system report only. |
| `nightadmin cleanup` | Cleanup only; dry-run unless `--apply`. |
| `nightadmin news` | Fetch and summarize now, print to stdout. |
| `nightadmin doctor` | Check model, feeds, permissions, timer, disk. `--offline` skips feeds. |
| `nightadmin report` | Print the latest report (`--open` opens it). |
| `nightadmin undo <session>` | Restore a quarantine session. |
| `nightadmin quarantine list` | Show sessions, ages, sizes. |
| `nightadmin quarantine purge` | Purge expired sessions now (`--dry-run` to preview). |
| `nightadmin schedule install` | Install/enable the systemd user timer. |
| `nightadmin schedule status` | Show enabled/active state and next run. |
| `nightadmin init` | Write `config.toml` from the example. |

Global flags: `--config PATH`, `-v/--verbose`.

## The safety model

Cleanup is the one part that can lose data, so it is deliberately boring and
deterministic. The LLM is an *advisor*, not an actor.

- **The model never sees a path it can act on directly.** It receives numbered
  candidates from a pre-scanned, pre-aged list and may only answer
  `{"id": 12, "action": "delete"}`. Unknown ids and invalid actions are ignored.
- **Policy is re-checked at execution time**, after the model answers: absolute
  path, direct child of a configured root, no symlinks in any component, not a
  mount point, old enough, not inside a protected directory.
- **Allowlist only.** Nothing outside `cleanup.roots` can ever be touched. Your
  projects, documents, SSH keys, browser profile, model caches
  (`huggingface`, `torch`, `whisper`) and Downloads are not in the default list.
- **Quotas** cap entries and bytes per night (default: 200 entries / 2 GiB),
  largest-first, so a bad plan cannot eat the disk in one run.
- **Quarantine, not delete.** Files are moved to
  `~/.local/share/nightadmin/quarantine/<timestamp>/` with a manifest, and are
  purged only after `quarantine_days` (default 7). `nightadmin undo <session>`
  restores them.
- **Space is reclaimed on purge, not on move.** By default quarantine lives on
  the same filesystem, so the nightly move is reversible rather than instant
  relief. Disk usage drops when the retention window expires. If you want
  immediate reclamation, point `general.data_dir` at another mounted disk (the
  move then becomes a real cross-device copy).
- **Oversized caches are split.** A cache directory larger than the nightly
  byte budget is expanded into its children (up to two levels), so a 6 GB
  folder is cleaned over several nights instead of never.
- **No privilege escalation.** NightAdmin never calls `sudo`, never updates
  packages, never edits configs. Suggestions such as `journalctl --vacuum-size`
  are printed for *you* to run.
- **Logs are read-only.** NightAdmin reads only the tail of logs the current
  user can already open. It never truncates, rotates, or edits them, and log
  contents never leave the machine. Missing or unreadable files are reported,
  not treated as errors. Each grouped issue gets a deterministic fix; the few
  problems NightAdmin can mitigate itself (for example a full disk, via its
  cleanup phase) are labelled **NightAdmin can help**.
- **LLM down? Safe fallback.** If Ollama is unavailable, the default
  `fallback = "safe"` still quarantines only policy-eligible, pre-vetted cache
  entries. Set `fallback = "report_only"` if you want it to do nothing without
  a model. News always has a deterministic headline fallback.

## Scheduling

`python3 -m nightadmin schedule install` writes two user units:

- `~/.config/systemd/user/nightadmin.service`
- `~/.config/systemd/user/nightadmin.timer` (`OnCalendar=*-*-* 03:00:00`)

The timer is `Persistent=true`: if the machine is asleep or off at 03:00, the
run happens at the next wake-up/boot. `RandomizedDelaySec=300` avoids a thundering
herd if you have several machines. Logs go to
`~/.local/share/nightadmin/logs/nightadmin.log` and `journalctl --user -u nightadmin`.

Cron users can call `scripts/nightly.sh` instead. The systemd timer is better
because it understands suspend/resume and does not need a login shell.

## Configuration

Everything lives in `config.toml` (gitignored); see
[`config.example.toml`](config.example.toml) for all keys and comments.

Most useful knobs:

| Key | Default | Meaning |
| --- | --- | --- |
| `llm.model` | `qwen3.5:2b` | Ollama model used for both tasks. |
| `cleanup.apply` | `true` | Apply automatically; CLI `--dry-run` overrides. |
| `cleanup.max_megabytes_per_run` | `2048` | Nightly quarantine budget. |
| `cleanup.roots[].min_age_days` | per root | "Not modified in N days". |
| `cleanup.fallback` | `safe` | `safe` or `report_only` when the LLM is down. |
| `quarantine_days` | `7` | Recoverable window before purging. |
| `news.feeds` | HN, Ars, Heise, Verge | Any RSS/Atom URLs. |
| `news.max_total_items` | `24` | Prompt size / CPU time control. |
| `logs.enabled` | `true` | Scan readable system logs for errors/warnings. |
| `logs.paths` | syslog, messages, kern, auth, daemon | Files to read (tail only). |
| `logs.use_journal` | `true` | Fall back to `journalctl` when no file is readable. |
| `logs.window_hours` | `24` | Only recent log lines are considered. |
| `logs.max_issues` | `8` | Grouped issues shown in the report. |
| `logs.ignore_patterns` | desktop noise | Regexes for messages to skip. |
| `system.disk_warn_percent` | `85` | Yellow health threshold. |

Add a root only if losing it is harmless. For example, browser caches are
excluded by default because browsers may be open; opt in deliberately:

```toml
[[cleanup.roots]]
path = "~/.cache/mozilla/firefox/*/cache2"
category = "firefox-cache"
min_age_days = 14
```

## Performance and model choice

Measured on this project's reference machine (4 vCPUs, 15 GiB RAM, no GPU,
`qwen3.5:2b`, non-thinking):

| Task | Prompt | Time |
| --- | --- | ---: |
| 2B generation | short | ~2.6 tok/s |
| 4B generation | short | ~1.6 tok/s |
| Cleanup planning (25 candidates, compact id output) | ~1k tokens | 1–2 min |
| News briefing (24 items) | ~2–3k tokens | 3–6 min |
| Full nightly run | | ~5–8 min |

The 2B model is the default for a reason: the 4B produces somewhat better prose
but roughly doubles the night's runtime. Raise `llm.timeout_seconds` and
`general.max_runtime_minutes` if you pick a larger model, or run a bigger model
on a GPU and let NightAdmin use it through the same Ollama endpoint.

## Privacy

- Headlines, summaries, file paths, and sizes are sent to **`127.0.0.1:11434`
  only** — your own Ollama instance.
- Log lines are parsed locally and are **not** sent to the LLM or any network
  service; only the resulting short issue titles and fix hints appear in the
  report.
- Reports are local files and are gitignored. Keep the repo private if your
  hostname/paths are sensitive; the code is public.
- RSS requests reveal your IP to those publishers, as any feed reader does.
- No analytics, no update checks, no hidden network calls.

## Project layout

```
nightadmin/
├── cli.py        # argparse commands, doctor, quarantine UI
├── runner.py     # nightly orchestration + report/state writing
├── cleanup.py    # scanner, policy, LLM ranking, quarantine, quotas
├── news.py       # RSS/Atom parsing, de-dupe, summarization, fallback
├── logs.py       # read-only log scan, grouping, rule-based fixes
├── system.py     # read-only health probes (soft-fail)
├── report.py     # Markdown + JSON rendering
├── state.py      # SQLite run history and seen-news de-dupe
├── llm.py        # minimal Ollama client + robust JSON parsing
├── schedule.py   # systemd user timer install/status
└── config.py     # TOML defaults, merge, validation
tests/            # 77 stdlib unittest tests, no network required
```

## Development

```bash
python3 -m unittest discover -s tests -v
python3 -m nightadmin run --dry-run --no-news
```

The test suite mocks Ollama and the network, and uses temporary directories, so
it never touches your real caches. CI runs it on Python 3.11–3.13.

## Limitations / roadmap

This is a **0.1 prototype**. It does not vacuum the system journal, run package
updates, deduplicate files, or monitor SMART data — all deliberate, because
those need root or carry more risk. Log fixes are rule-based: NightAdmin
explains the likely cause and the command to run, but never edits logs or
executes privileged repair tools. See [TODO.md](TODO.md) for the prioritized
backlog, including a true tool-calling agent loop and pluggable report delivery.

## License

MIT — see [LICENSE](LICENSE).
