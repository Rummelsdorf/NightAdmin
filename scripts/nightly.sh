#!/usr/bin/env bash
# Cron-friendly entry point: 15 3 * * * /path/to/NightAdmin/scripts/nightly.sh
# Prefer the systemd timer; it handles sleep and wake-ups better.
set -euo pipefail
cd "$(dirname "$0")/.."
exec python3 -m nightadmin "$@" run
