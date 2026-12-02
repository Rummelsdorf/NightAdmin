# NightAdmin report — Wednesday, 02 December 2026

**03:00** · host `mintbox` · mode `apply` · model `qwen3.5:2b` · runtime 6m 41s

**Health** 🔴 needs attention

> 5 top stories from 21 new items · quarantined 2.0 GiB in 37 entries · 3 critical log issue(s).

## 1. News — tech & AI

### Top stories

1. **Small models get a faster CPU runtime**
   A new quantized kernel claims 40% higher throughput on AVX2, which makes local nightly agents cheaper to run.
   _Source: [Hacker News](<https://news.ycombinator.com/item?id=000000>), [Ars Technica](<https://arstechnica.com/example>)_
2. **Open-weight model release targets agent workloads**
   The 8B variant ships with a tool-use template and a permissive license; independent evals are still pending.
   _Source: [Heise](<https://www.heise.de/example>)_
3. **Browser engine fixes a long-standing sandbox bypass**
   Patches are available; restart the browser to pick them up.
   _Source: [The Verge](<https://www.theverge.com/example>)_

### Also notable

- A popular package registry tightened token scoping after a supply-chain scare (Hacker News).
- Linux 6.9 improves scheduler latency on hybrid CPUs (Heise).
- Two AI startups published reproducible eval harnesses instead of headline scores (Ars Technica).

<sub>21 new items · 28 fetched · 7 already seen · summarized on-device</sub>

### Feed status

| Feed | Items | Status |
| --- | ---: | --- |
| Ars Technica | 8 | ok |
| Hacker News | 8 | ok |
| Heise | 8 | ok |
| The Verge | 4 | ok |

## 2. Local system report

### Machine

| Metric | Value |
| --- | --- |
| Distro | Linux Mint 22.3 (Zena) |
| Kernel | `6.8.0-90-generic` |
| Uptime | 2d 04h |
| Load | 0.31, 0.44, 0.39 on 4 CPUs |
| Memory | 5.2 GiB / 15.5 GiB (34%) |
| Swap | 0 B / 2.0 GiB |

| Mount | Used | Free | Use |
| --- | ---: | ---: | ---: |
| `/` | 304.1 GiB / 465.0 GiB | 160.9 GiB | 65% |

Largest cache areas: `cache` 10.1 GiB · `.npm` 1.1 GiB.

### System logs

Scanned 16,422 lines from 3 readable source(s) over the last 24h: **2 error group(s)**, **2 warning group(s)**.

- 🔴 **8× error — Storage I/O error**
  `kernel: sd 2:0:0:0: [sdc] Sense Key : Hardware Error [current]`
  _Seen in: `/var/log/kern.log`, `/var/log/syslog`_
  **Possible fix (manual):** Back up important data now and check the drive's health with `sudo smartctl -a /dev/sdX` (package `smartmontools`). If the error count keeps rising, replace the disk before it fails completely.

- 🔴 **3× error — Out of memory**
  `systemd[1642]: app-org.gnome.Terminal.slice: A process of this unit has been killed by the OOM killer.`
  _Seen in: `/var/log/syslog`_
  **Possible fix (manual):** A process was killed for using too much memory. Close heavy apps, add swap, or cap the process with `systemd-run --scope -p MemoryMax=2G ...`.

- ⚠️ **14× warning — Desktop portal error**
  `xdg-desktop-por[3245849]: Backend call failed: GDBus.Error:org.gnome.SessionManager.GeneralError: Application ID not specified`
  _Seen in: `/var/log/syslog`_
  **Possible fix (manual):** Log out and back in, or restart the portal with `systemctl --user restart xdg-desktop-portal`. This is usually cosmetic.

- ⚠️ **4× warning — ACPI firmware error**
  `kernel: ACPI BIOS Error (bug): Could not resolve symbol [\_SB.UBTC.RUCC], AE_NOT_FOUND`
  _Seen in: `/var/log/kern.log`, `/var/log/syslog`_
  **Possible fix (manual):** These come from the BIOS/UEFI tables, not failing hardware. Update the firmware from the vendor, or ignore them if the machine is stable.

<details><summary>Unreadable log sources</summary>

- `/var/log/messages` — not found
- `/var/log/daemon.log` — not found

</details>

### Cleanup

Moved **37 entries, 2.0 GiB** to quarantine session `20261202-030000`.

| Category | Entries | Size |
| --- | ---: | ---: |
| pip | 14 | 1.7 GiB |
| npm | 8 | 241.0 MiB |
| thumbnails | 12 | 61.2 MiB |
| trash | 3 | 12.0 MiB |

<details><summary>Largest entries</summary>

- `http-v2` — 1.1 GiB — selected by the local planner
- `_cacache` — 241.0 MiB — selected by the local planner
- `wheels` — 402.0 MiB — selected by the local planner

</details>

Planner chose to keep 2 candidate(s):

- `torch` (523.0 MiB) — likely model/runtime cache, expensive to rebuild
- `selfcheck.json` (1.0 KiB) — pip metadata, not worth touching

<sub>25 candidates scanned of 61 entries in 8.4s.</sub>

Restore with `nightadmin undo 20261202-030000` (kept until 7 days have passed).

### Findings

- A reboot is pending (kernel or library update).
- 4 package update(s) available.
- Failed systemd units: `casper-md5check.service`
- System logs show 3 critical issue(s): Storage I/O error, Out of memory. See **System logs** for the suggested fix.
- News summarization was degraded; headlines are shown without analysis.

Large files worth reviewing:
- `/home/user/VirtualBox VMs/win11/win11.vdi` — 34.2 GiB
- `/home/user/Downloads/ubuntu-24.04.iso` — 6.1 GiB

Broken symlinks (2 found):
- `/home/user/bin/old-tool`

### Compared with last run

| | Previous | This run |
| --- | ---: | ---: |
| Quarantined | 1.4 GiB (21 entries) | 2.0 GiB (37 entries) |
| Root disk used | 304.1 GiB | 304.1 GiB (space is released on purge) |
| News items | 18 | 21 |
| Report | `2026-12-01_030002.md` | this file |

### Diagnostics

- Config: `/home/user/projects/NightAdmin/config.toml`
- Report mode: `apply`; model: `qwen3.5:2b`
- No probe or runtime errors.
