#!/usr/bin/env bash
# DEPRECATED: the APS installer now lives at the repository root and installs
# the full stack (shared database + PIS + APS) as one Compose project.
#
# This shim forwards every argument to the root installer so old habits keep
# working:  aps/install.sh [--check|--dry-run|--verify-only|--build]
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

echo "[INFO] aps/install.sh is deprecated; delegating to the root installer."
echo "[INFO] (aps/install.sh previously set up an APS-private database;"
echo "[INFO]  the shared pis_postgres-data volume is now canonical.)"
echo

exec "$ROOT/install.sh" "$@"
