#!/usr/bin/env bash
# Install the NightAdmin user timer (runs daily at 03:00, catches up after sleep).
set -euo pipefail
cd "$(dirname "$0")/.."
exec python3 -m nightadmin "$@" schedule install
