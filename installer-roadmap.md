# Unified Installer — Phased Roadmap

Tracks the phased delivery of the unified install/update script
(`install.sh` / `install.ps1` → `scripts/install.py`). This file covers the
**installer workstream only**; service-level planning lives in
`pis_next_steps_plan.md` and `pis-implementation-status-and-next-actions.md`.

Status legend: ✅ complete & live-verified · 🔶 in progress · ⏸ deferred by decision

---

## Phase 1 — Core installer ✅ (2026-12-28)

One canonical install path for the shared PostgreSQL + PIS + APS stack.

- Shared Python core (`scripts/install.py`, stdlib only, Python 3.10+) with
  thin `install.sh` / `install.ps1` wrappers.
- Root `.env` is the single source of truth; `pis/.env` and `aps/.env` are
  managed copies regenerated each run (timestamped backups, mode 600).
- Secrets (`POSTGRES_PASSWORD`, `PIS_API_TOKEN`) generated once, preserved on
  re-runs, redacted from console and `install.log`.
- Credentials resolved by probing the running `pis-postgres` (`SELECT 1`);
  existing stacks/volumes adopted, never reinitialized.
- Canonical compose invocation `docker compose -p pis ...` with `name: pis`
  pinned; legacy `aps_*` volumes detected and warned about, never deleted.
- Host ports configurable (`POSTGRES_PORT`, `PIS_API_PORT`, `APS_HTTP_PORT`);
  foreign port occupants are detected and cause a hard fail (no mutation).
- Verification: container health, PIS health/auth, APS `/ready`, frontend via
  proxy, `aps`/`pis`/`factory` schemas. Modes: `--check`, `--dry-run`,
  `--verify-only`, `--build`.
- `aps/install.sh` / `aps/install.ps1` replaced by deprecation shims.
- Tests: `tests/test_install_config.py` (pure logic, no docker).

## Phase 2 — ERPNext / `pis_bridge` wiring ✅ (2026-12-28)

Opt-in connection between the stack and an ERPNext bench.

- `--with-erpnext` + `--erpnext-bench-container` / `--erpnext-bench-path`,
  `--erpnext-site`, `--erpnext-user`, `--erpnext-flow-model`, `--restart-bench`.
- Bench container auto-detected when exactly one sits on `pis_mes_net`.
- Idempotent: pis_bridge app install/refresh → network join → webhook token
  validate-or-generate (never rotates a working credential) →
  `site_config.json` update with backup + read-back verification →
  `bench migrate` → PIS env update → recreate only `pis-backend` →
  receiver route probe from inside `pis-backend`.
- Frappe status-code semantics handled (403 = auth failure, 417 = validation).

## Phase 3 — MES hooks, Windows parity, docs/tests ✅ (2026-12-28)

Original scope: MES OEE reporter and `erpsim` as explicit optional profiles,
Windows parity polish, docs/test finish.

- **MES OEE relay hook** ✅ — `--with-mes-oee` (+ `--mes-base-url`,
  `--mes-shift-id`): validates `mes/tools/pis_oee_reporter.py` configuration
  and runs a read-only `--dry-run` pull against the MES site; persists
  `MES_BASE_URL` / `PIS_SHIFT_ID` in the root `.env`. Works with
  `--verify-only` too. When `MES_API_KEY`/`MES_API_SECRET` are unset it
  reuses (and logs) the `ERPNEXT_WEBHOOK_TOKEN` pair. Scheduling (cron/Task
  Scheduler) stays manual and documented in `README.md`.
  - Live-verified against `comp_demo`: required granting the dedicated
    `pis-webhook@shrdc.local` user the standard **Manufacturing User** role
    (read on `Workstation`/`Job Card`/`Downtime Entry`; System Manager alone
    is denied). Site currently has no calculable OEE windows, so the relay
    correctly no-ops ("no calculable workstation OEE").
  - Fixed two latent bugs in `mes/tools/pis_oee_reporter.py` `main()` (the
    default CLI path had evidently never run end-to-end): crash when
    `--workstation` was omitted, and a `date` object (instead of ISO string)
    passed when `--to-date` was omitted. Regression test added in
    `pis/tests/test_reporter.py`. The nested `mes/` change is uncommitted -
    commit it deliberately in that repo.
- **`erpsim` profile** ✅ — `--with-erpsim`: preflight-only readiness report
  (files + `ERPSIM_HOME`), never starts anything. ⏸ `erpsim` itself remains
  deferred per the 2026-12-28 scope decision (needs the owner's bundled
  ERPNext image/seed from the demo device; see `pis_next_steps_plan.md`).
- **Windows parity** ✅ — `install.ps1` hardened: Python discovery that
  rejects Microsoft Store stubs (verifies `--version` actually runs),
  UTF-8 console output, explicit actionable error, explicit exit code.
- **Docs/tests** ✅ — README "MES OEE relay" + erpsim sections; 9 new
  pure-logic tests (44 total across both suites green), including a
  regression test for a redaction bug found live (an unset secret in the
  redaction list made `replace("")` shred every console line).

## Deferred backlog ⏸

### ERPNext → APS data bridge (planned — see `erpnext-aps-data-bridge-plan.md`)

> **2026-12-28 update:** planning started; the full design record lives in
> **`erpnext-aps-data-bridge-plan.md`** (mapping, phases, risks, open
> questions). Provisional decision: **Shape A (pull-sync adapter writing via
> the APS CRUD REST routes)** for v1, Shape B (PIS-mediated push) as a later
> evolution — see §3 of the plan for why this revises the earlier lean.

Today APS has **no ERPNext connection**: the backend is pure PostgreSQL
(`adapters/db` only) and its `aps.*` tables are populated from mock seed SQL
(`pis/postgres/init/zz_aps_mock_data.sql`). Real ERPNext work orders do not
reach the APS solver.

Candidate shapes (decision pending):

1. **Sync adapter (pull):** a small service/cron calling the ERPNext REST API
   (`/api/resource/Work Order`, `/api/resource/BOM`, ...) and upserting into
   the `aps` schema. APS stays a pure solver over Postgres.
2. **PIS-mediated (push):** ERPNext/MES pushes Work Order events into PIS
   `POST /api/v1/events` (same channel as edge events); a translator writes
   them into `aps.*`. Keeps "everything enters through PIS" as the single
   ingestion rule — better architectural fit, more moving parts.

Constraints to respect either way: no SQL outside `store/` in PIS code,
APS keeps its DB-only boundary, frozen snapshots are never rewritten,
UTC timestamps in queries use `Z`/`%2B`.

### Automatic free-port selection

On a foreign port conflict the installer currently hard-fails with a message.
Planned: probe for a free port (default+1…, ephemeral bind), write it into the
root `.env`, log loudly, and print the downstream references that hardcode the
old port (e.g. `pis_api_base_url` in ERPNext site config, MES reporter env).

### MES setup-all / demo-PC orchestration

`mes/setup-all.ps1` remains the demo-PC entry point; folding its checks into
the root installer is future work (Windows-only target, owner secrets).

---

## Standing guardrails (all phases)

- PIS 3-layer DAG preserved (`pis/tests/test_layering.py`); zero SQL outside
  `store/`.
- MES owns the OEE formula; PIS only stores/references MES numbers.
- Frozen snapshots are never rewritten; advisory consistency/SPC flags only.
- The nested `mes/` repository is kept clean unless deliberately committed.
- Live `comp_demo` stack is changed only deliberately; user's uncommitted
  SPC/docs work is never swept into commits (pathspec-limited `git add`).