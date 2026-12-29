# Production Intelligence System (PIS)

Repository for the shop-floor production-intelligence stack: a shared
PostgreSQL/AGE database, the **PIS** analytics backend, and the **APS**
(Advanced Planning & Scheduling) scheduler, plus hooks toward ERPNext/MES.

```
aps/     APS scheduler (FastAPI backend, React frontend, nginx proxy)
pis/     PIS backend (FastAPI) + shared database definition (compose.yaml)
mes/     nested MES/ERPNext repo (separate remote; gitignored here)
scripts/ installer implementation (Python, stdlib only)
```

Everything runs as **one Docker Compose project** (`pis`): the database,
PIS and APS share the single `pis_postgres-data` volume and the fixed
`pis_mes_net` network, so MES/ERPNext containers can reach the services by
container name (`pis-postgres:5432`, `pis-backend:8000`).

## Quick start

Prerequisites: Docker Engine ≥ 20.10, Docker Compose ≥ 2.20 (for `include`),
Python ≥ 3.10 on the host.

```bash
# 0. get the code (PIS + APS + installer are one repo)
git clone https://github.com/AIHunter109/pis_prod_int_sys.git
cd pis_prod_int_sys

# optional but recommended: the MES repo (pis_bridge app, OEE reporter,
# pis_site_link.py, setup-all.ps1) is a SEPARATE repository - clone it
# into mes/ if you want the ERPNext wiring, OEE relay, or APS sync docs
git clone https://github.com/AIHunter109/mes_x_erp.git mes
```

```bash
./install.sh            # install or update everything (idempotent)
./install.sh --check    # preflight only - changes nothing
./install.sh --dry-run  # print the plan - changes nothing
./install.sh --verify-only
./install.sh --build    # force an image rebuild before start
```

The first run generates strong `POSTGRES_PASSWORD` / `PIS_API_TOKEN` values
into the root `.env` (gitignored, mode 600). Re-runs preserve all existing
secrets and data; changed `.env` files are backed up as `.env.bak.<timestamp>`.

On Windows use `.\install.ps1` (same flags). `aps/install.sh` and
`aps/install.ps1` still work but are deprecated shims that delegate here.

### What gets started

| Service          | Container           | URL                                        |
|------------------|---------------------|--------------------------------------------|
| Shared DB        | `pis-postgres`      | `localhost:${POSTGRES_PORT}` (5432)        |
| PIS API          | `pis-backend`       | `http://localhost:${PIS_API_PORT}` (8001)  |
| APS backend      | `aps-backend`       | internal (`/api/v1/*` via the proxy)       |
| APS frontend     | `aps-frontend`      | via proxy                                   |
| APS proxy        | `aps-reverse-proxy` | `http://localhost:${APS_HTTP_PORT}` (80)   |

Host ports are configurable in the root `.env` (`POSTGRES_PORT`,
`PIS_API_PORT`, `APS_HTTP_PORT`). The installer refuses to start if a port
is occupied by a foreign process.

## Configuration

The root `.env` is the single source of truth (template: `.env.example`).
`pis/.env` and `aps/.env` are **managed copies** regenerated from it on
every install - edit the root file and re-run the installer.

When the PIS API token is set, every `/api/v1/*` route except
`/api/v1/health` requires `Authorization: Bearer <token>`.

## Verification

`./install.sh` verifies automatically at the end (and `--verify-only` can
re-run it): container health, PIS health + auth behaviour, APS `/ready`
(aps schema), the frontend through the proxy, and the `aps` / `pis` /
`factory` database schemas. The installer log is `install.log` (secrets
redacted).

Older installs may have leftover `aps_postgres-data` /
`aps_scheduling_postgres-data` volumes from the APS-private-database era.
The installer warns about them but never deletes them; inspect and remove
them manually once you are sure their data is not needed.

## ERPNext wiring (pis_bridge)

Optional, idempotent wiring of an ERPNext bench (Frappe v16 + Flow).
Requires the MES repo cloned into `mes/` (the `pis_bridge` app is copied
from `mes/repos/pis_bridge`):

```bash
# container bench (auto-detected when exactly one bench container is on pis_mes_net)
./install.sh --with-erpnext --erpnext-site frontend

# be explicit, or use a bench on the host
./install.sh --with-erpnext --erpnext-site frontend --erpnext-bench-container comp_demo-bench-1
./install.sh --with-erpnext --erpnext-site frontend --erpnext-bench-path /path/to/frappe-bench
```

What it does (all steps are safe to re-run):

1. Installs/refreshes the `pis_bridge` app on the bench (copy from
   `mes/repos/pis_bridge`, `pip install -e`, `sites/apps.txt`, `install-app`).
2. Connects the bench container to `pis_mes_net` when needed and computes the
   best PIS URL for the bench (`http://pis-backend:8000` on the shared network,
   `http://localhost:<PIS_API_PORT>` for host benches).
3. Validates the existing `ERPNEXT_WEBHOOK_TOKEN` against the receiver; only
   generates a new API credential pair (`generate_keys`) when the current one
   is missing or rejected. Note: generating **rotates** that user's
   `api_secret`.
4. Updates `site_config.json` (`pis_api_base_url`, `pis_api_token`,
   `pis_api_timeout`, optionally `--erpnext-flow-model`) with a timestamped
   backup, then runs `bench --site <site> migrate` (registers the Flow tools,
   skill, and — when a Flow Model is configured — the `production-analyst`
   agent).
5. Points PIS at the receiver (`ERPNEXT_WEBHOOK_URL` / `ERPNEXT_WEBHOOK_TOKEN`
   in the root `.env`), recreates only `pis-backend`, and probes the route
   from inside `pis-backend` (unauthenticated request must be rejected, the
   configured credential must be accepted).

Useful flags: `--erpnext-user` (default `Administrator`),
`--restart-bench` (restart the bench container so running workers pick up the
new site config immediately — Frappe caches site config per worker),
`--erpnext-flow-model` (set the Flow Model so the agent gets registered).

Without `--erpnext-flow-model` (or an existing `pis_flow_model` in site
config) the Flow Agent is skipped with a warning; set one and re-run (or
`bench --site <site> migrate`) to register it.

MES-side extras (`pis_oee_reporter`, the `erpsim` simulator) are covered by
the optional flags below; `erpsim` itself stays deferred (see
`installer-roadmap.md`).

### ERPNext on another device

`--with-erpnext` assumes a bench on the same machine. When ERPNext runs on a
different PC, use the remote flags instead (mutually exclusive):

```bash
./install.sh --remote-erpnext-url http://192.168.1.50:8000 \
    [--remote-erpnext-token <api_key>:<api_secret>] [--remote-lan-ip IP]
```

The installer then persists `ERPNEXT_WEBHOOK_URL` (the remote site's
`pis_bridge` receiver) and, when supplied, `ERPNEXT_WEBHOOK_TOKEN` in the root
`.env`, brings the stack up, and probes the receiver from inside `pis-backend`
(never fatal — the remote device may not be wired yet). At the end it prints
the exact commands for the ERPNext machine. On that machine the same job is
one command (cross-platform Python, idempotent, never prints tokens):

```bash
python mes/tools/pis_site_link.py --pis-url http://<this-machine-LAN-IP>:8001 \
    --pis-token <PIS_API_TOKEN> [--rotate-webhook-keys]
```

(`mes/setup-all.ps1 -PisUrl ... -PisToken ...` calls it for the demo bench.)
The ERPNext machine needs the MES repo (`git clone
https://github.com/AIHunter109/mes_x_erp.git`) and Python ≥ 3.10, plus
Docker for a container bench or a frappe-bench on PATH for a host bench.
`--rotate-webhook-keys` prints a fresh `ERPNEXT_WEBHOOK_TOKEN=<api_key>:<api_secret>`
once — paste it into the PIS machine's root `.env` and re-run the installer to
verify the route.

## MES OEE relay (optional, phase 3)

The MES owns the OEE formula (`mes_oee`); the relay
`mes/tools/pis_oee_reporter.py` pulls the MES numbers and pushes
`OEE_REPORTED` events into PIS (content-hashed event ids make re-runs
no-ops). The installer validates the wiring for you:

```bash
./install.sh --with-mes-oee --mes-base-url http://localhost:8000 [--mes-shift-id A]
# or just re-check a running stack:
./install.sh --verify-only --with-mes-oee
```

What it does: persists `MES_BASE_URL` / `PIS_SHIFT_ID` in the root `.env`
and runs a **read-only** `--dry-run` pull (queries the MES site, prints the
events it would push, writes nothing).

Credentials for the MES read: set `MES_API_KEY` / `MES_API_SECRET` in the
root `.env` when the site needs auth. When they are unset the installer
reuses the `ERPNEXT_WEBHOOK_TOKEN` pair (logged explicitly) - fine for a
single-site setup. The user behind the credential needs read permission on
`Workstation`, `Job Card` and `Downtime Entry` (the standard **Manufacturing
User** role covers all three; `System Manager` alone does not).

Scheduling is manual (the installer never installs cron jobs). Example,
report yesterday's OEE daily at 06:30 after shift close:

```cron
30 6 * * * cd /path/to/pis_prod_int_sys && set -a && . ./.env && set +a && MES_BASE_URL="$MES_BASE_URL" PIS_BASE_URL="http://localhost:$PIS_API_PORT" python3 mes/tools/pis_oee_reporter.py --days 1 >> oee_relay.log 2>&1
```

"no calculable workstation OEE" is a normal, correct outcome on sites with
no filled Job Cards for the window - the relay is a no-op then.

### erpsim simulator (deferred)

`./install.sh --with-erpsim` prints a readiness report only (simulator files
+ `ERPSIM_HOME`) and starts nothing. `erpsim` itself is deferred by the
2026-12-28 scope decision: it needs the owner's bundled ERPNext image/seed
from the demo device. See `mes/sim/README.md` and `installer-roadmap.md`.

## ERPNext → APS sync (optional, phase 4)

The pull-sync tool `aps/tools/erpnext_aps_sync.py` copies ERPNext Work Orders
(with their operations), Workstations and Items into the `aps.*` tables
through the APS CRUD API (no new SQL; solver tables and `pis.*` are never
touched). It is read-only against ERPNext and idempotent: unchanged rows are
skipped, cancelled/invalid work orders are reported and skipped, and nothing
is ever deleted.

```bash
# read-only diff (default; writes nothing, never advances the cursor):
python3 aps/tools/erpnext_aps_sync.py --dry-run
# write new/changed rows and advance the incremental cursor:
python3 aps/tools/erpnext_aps_sync.py --apply
# installer check (read-only dry-run over the full dataset):
./install.sh --verify-only --with-aps-sync
Environment: MES_BASE_URL + APS_BASE_URL (or --mes-url/--aps-url;
the installer derives APS_BASE_URL from APS_HTTP_PORT), and
MES_API_KEY/MES_API_SECRET (falls back to ERPNEXT_WEBHOOK_TOKEN,
logged). --since ISO and --tables wo,ops,resources,items,dependencies
narrow a run; the cursor lives in .aps_sync_state.json (gitignored) and is
only advanced by a full --apply run.
Scheduling stays manual. Example, sync every 15 minutes:
*/15 * * * * cd /path/to/pis_prod_int_sys && set -a && . ./.env && set +a && MES_BASE_URL="$MES_BASE_URL" APS_BASE_URL="http://localhost:$APS_HTTP_PORT" python3 aps/tools/erpnext_aps_sync.py --apply >> aps_sync.log 2>&1
Notes: ERPNext remains the source of truth for synced columns; synced rows
coexist with any pre-existing APS rows (mock/E2E ids do not collide). Work
Order status mapping is Draft→Draft, Not Started/Submitted/Stopped→Approved,
In Process→In Progress, Completed→Done (Cancelled skipped). Operation
durations use ERPNext `time_in_mins` as-is — it is already the total for the
operation, not per-unit. Due dates use
planned_end_date (converted from the site timezone to naive UTC). Set
INCLUDE_DUE_DATES=true in the root .env to make the solver optimize
against those deadlines. See erpnext-aps-data-bridge-plan.md for the
design record.

## Further reading

- `erpnext-aps-data-bridge-plan.md` - ERPNext → APS sync design record and
  delivery log (pull-sync via APS CRUD; shipped and verified 2026-12-29)
- `installer-roadmap.md` - installer phase plan, deferred backlog (incl. the
  ERPNext-to-APS data bridge), standing guardrails
- `pis/README.md` - PIS API, auth, webhooks, backups, edge adapter
- `aps/README.md` - APS architecture and scheduling policy flags
- `mes/README.md` - ERPNext/MES side (web MES, `pis_bridge`, simulator)
