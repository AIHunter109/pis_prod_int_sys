#!/usr/bin/env bash
# Root installer entry point (Linux / macOS).
#
#   ./install.sh              install / update PIS + APS + shared database
#   ./install.sh --check      preflight only
#   ./install.sh --dry-run    print the plan, change nothing
#   ./install.sh --verify-only
#
# All logic lives in scripts/install.py (Python 3.10+ standard library).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if ! command -v python3 >/dev/null 2>&1; then
    echo "[FAIL] python3 not found. Install Python 3.10+ and re-run." >&2
    exit 1
fi

exec python3 "$ROOT/scripts/install.py" "$@"
