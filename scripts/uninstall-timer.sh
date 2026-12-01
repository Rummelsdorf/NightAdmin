#!/usr/bin/env bash
# Remove the NightAdmin user timer and service.
set -euo pipefail
cd "$(dirname "$0")/.."
exec python3 -m nightadmin "$@" schedule uninstall
