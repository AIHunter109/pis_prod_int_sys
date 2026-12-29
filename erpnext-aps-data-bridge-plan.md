# ERPNext → APS data bridge — plan & delivery record

Status: **shipped & verified on `comp_demo` (2026-12-29)** — Shape A
pull-sync is implemented as `aps/tools/erpnext_aps_sync.py` (Phases 1–4,
§11) and live-synced 15 workstations, 64 items, 19 work orders (38
operations + 19 dependencies) into `aps.*`; APS scheduler runs 2–3 completed
`Success` over the real data. The design below is kept as built; the
architecture verification log is §10 and the delivery/verification log §11.
All open questions (§8) are resolved.

## 1. Problem

Today APS has **no ERPNext connection**. The backend is a pure PostgreSQL
solver (`adapters/db` only) and its `aps.*` tables are populated from mock
seed SQL (`pis/postgres/init/zz_aps_mock_data.sql`). Real ERPNext work orders
never reach the solver, so APS schedules demo data while ERPNext tracks the
real factory (`comp_demo` currently holds 19 Work Orders, 19 BOMs, 15
Workstations, 38 Job Cards).

Goal: get ERPNext demand (work orders + routings) and capacity
(workstations) into the `aps.*` tables so the solver plans the real factory,
without breaking any standing guardrail.

## 2. Guardrails (unchanged, non-negotiable)

- APS stays a **pure solver over PostgreSQL**; no ERPNext client code inside
  `aps_backend` itself.
- **No SQL outside `store/`** in PIS code, and the bridge writes **no SQL at
  all** anywhere (see the write path in §4).
- Frozen PIS snapshots are never rewritten; `pis.*` tables are never touched.
- Solver-owned tables (`scheduling_runs`, `scheduled_tasks`) are never
  written by the bridge — they are not in the APS CRUD allowlist anyway.
- UTC timestamps in queries use `Z` / `%2B`.
- The bridge never deletes rows (see cancellation policy, §5).

## 3. Candidate shapes

### Shape A — pull-sync adapter (recommended for v1)

A small stdlib-Python tool (house style of `mes/tools/pis_oee_reporter.py`)
run manually or on cron:

```
ERPNext REST ──pull──> erpnext_aps_sync.py ──HTTP──> APS CRUD REST ──> aps.* tables
(/api/resource/...)     (mapping + upsert)     (/api/v1/{table})
```

- **Reads** ERPNext via the existing REST API (`/api/resource/Work Order`,
  `Operation`, `BOM`, `Workstation`, `Item`) with a `modified >=` cursor.
- **Writes** exclusively through the APS backend's typed, allowlisted CRUD
  routes (`aps/aps_backend/api/crud_routes.py` — `work_orders`, `operations`,
  `resources`, `operation_dependencies`, `items`, ... are all allowlisted).
  Get-then-insert/PUT gives upsert semantics; no new SQL anywhere.
- Auth reuses the OEE-relay credential pattern (`MES_API_KEY`/`MES_API_SECRET`
  with the logged `ERPNEXT_WEBHOOK_TOKEN` fallback), read-only on ERPNext.
- `--dry-run` prints a diff report (rows to insert/update/skip) and writes
  nothing — same contract as the installer's OEE check.

**Pros:** zero ERPNext-side changes (no webhooks, no custom app code);
read-only against ERPNext so it can never corrupt the source of truth;
reuses two proven patterns (reporter CLI, APS CRUD routes); APS's DB-only
boundary is untouched; simplest to test (mapping is pure logic).

**Cons:** polling latency (minutes, not seconds); the pull client and cursor
state are new code; two systems each "own" a copy of the master data (mitigated
by ERPNext remaining the source and APS rows being re-asserted every run).

### Shape B — PIS-mediated push

ERPNext/MES pushes `WORK_ORDER_UPSERT`-style events into PIS
`POST /api/v1/events`; a translator maps them into `aps.*`.

**Pros:** "everything enters through PIS" as a single ingestion rule;
content-hashed `event_id` dedup and a durable audit trail; replayable.

**Cons:** more moving parts (ERPNext-side push code, translator service,
APS write path from inside the translator); and — the decisive finding for
v1 — `pis.production_events` is an **append-only analytics fact log** that PIS
interprets for variance/SPC. Using it as a command queue for APS master data
mixes control-plane sync into the analytics journal, and the translator would
still need its own APS write path (the CRUD REST routes, or new SQL). The
"everything through PIS" rule is really about *production intelligence data*,
not APS master data.

### Decision

**Shape A for v1.** Shape B stays a documented evolution: the pure mapping
logic built for A (Phase 1 below) is transport-agnostic and can be reused
behind a push trigger later if event-driven freshness becomes a requirement.
This *revises* the earlier roadmap note ("PIS-mediated is better architectural
fit") — that lean predates the discovery that APS already exposes typed CRUD
routes for exactly the tables the bridge needs, which removes Shape A's main
 objection (an untyped direct-SQL writer).

## 4. Architecture (Shape A, v1)

New file: **`aps/tools/erpnext_aps_sync.py`** (stdlib only, like the reporter;
APS-side tooling lives in the root repo, so no nested-`mes/` friction).

```
erpnext_aps_sync.py
├── mapping logic (pure): ERPNext payload → APS row dicts     [testable]
│   ├── work_order_row(wo)            → aps.work_orders
│   ├── operation_rows(wo)            → aps.operations (+ dependencies)
│   │     (v1 simplification, verified: the Work Order document embeds its
│   │      `operations` child table with workstation + time_in_mins, so no
│   │      BOM/Operation doctype join is needed for v1)
│   ├── resource_row(workstation)     → aps.resources
│   └── item_row(item)                → aps.items
├── pull: /api/resource/Work Order?filters=[[modified,">",cursor]]
│         (+ Workstation, Item), limit_page_length=..., pagination loop
├── upsert: GET /api/v1/{table}?... → POST (new) | PUT ?id= (changed)
│           skip when the mapped row is byte-identical (idempotent no-op)
├── cursor state: .aps_sync_state.json (next to the tool; gitignored)
└── CLI: --dry-run | --apply | --tables wo,ops,resources | --since ISO-date
         env: ERPNEXT base URL (reuse MES_BASE_URL, optional
         ERPNEXT_API_BASE_URL override), MES_API_KEY/MES_API_SECRET with
         ERPNEXT_WEBHOOK_TOKEN fallback, APS base URL (default
         http://localhost:8000 via the compose network)
```

Run from the host against the stack: ERPNext at `MES_BASE_URL`; the APS CRUD
API at `http://localhost:${APS_HTTP_PORT}/api/v1/...` through the nginx proxy
(the APS backend itself is internal-only). Verify in Phase 2 that the proxy
forwards `/api/v1/{table}` to aps-backend; if it does not, run the tool as a
one-off container on `pis_mes_net` instead — decided before the client is
built, not after.

## 5. Data mapping (v1 scope)

| ERPNext doctype | APS table | Mapping notes (field names verified against `comp_demo`, 2026-12-28) |
|---|---|---|
| Work Order | `aps.work_orders` | `name` (`MFG-WO-2026-000XX`)→`id`; `production_item`→`target_item_id`; `qty`→`quantity_to_make`; due date ← `planned_end_date` (`expected_delivery_date` is **null on all 19** WOs; see Q1); status ← Q2 |
| Work Order `operations` child rows | `aps.operations` | `{wo}-{idx}`→`id`; `idx`/`sequence_id`→`sequence_number`; `time_in_mins`→`duration_minutes` **as-is** (already the total for the operation, not per-unit — Q3 resolved); `workstation`→`assigned_resource_id` (only if the workstation is synced/known) |
| Operation child rows (consecutive) | `aps.operation_dependencies` | sequential chain `seq n → n+1` within each work order (v1); explicit dependencies later |
| Workstation | `aps.resources` | `name` (`P1-GKA-01` … — same names the MES OEE API already reports)→`id`; `disabled`→`is_active`; type `Machine` |
| Item | `aps.items` | `name`→`id`/`name`, `item_code`→`sku` |

**Out of v1 scope (documented follow-ups):** BOM components →
`aps.materials`/`aps.operation_materials` (needs a stock-availability source);
`factory_shifts`/`factory_holidays` (shared `factory` calendar already exists
for PIS — reconciling it with `aps.factory_shifts` is its own task); Job Card
actuals feedback into APS (actuals already flow to PIS via the OEE reporter
and edge events).

**Cancellation / deletion policy:** the bridge **never deletes**. Cancelled
ERPNext work orders are synced with their mapped status but excluded from
`--scheduling` relevance by a flag/policy decision (Q2); APS operators can
soft-delete via the existing UI if needed.

**Conflict policy:** ERPNext is the source of truth for the synced columns.
If an APS user edited a synced row out-of-band, the next sync re-asserts the
ERPNext value and logs the overwrite in `--dry-run` diffs. (Scheduled outputs
are solver-owned and never synced, so solver results can't be clobbered.)

## 6. Phased delivery

| Phase | Deliverable | Verification |
|---|---|---|
| **1. Mapping** | pure functions + status/id/duration mapping rules | unit tests in root `tests/` (no network); byte-stable row output |
| **2. Pull client** | pagination, `modified` cursor, field selection; `--dry-run` diff report against `comp_demo` | live dry-run: reports the 19 real work orders, writes nothing |
| **3. Write path** | upsert via APS CRUD REST, `--apply`, idempotent re-run (second run = all skips), state file | live apply on `comp_demo`; APS UI shows real WOs; re-run no-ops |
| **4. Ops & docs** | cron/Task-Scheduler example, README section, installer flag `--with-aps-sync` (config validation + dry-run, mirroring `--with-mes-oee`), `.env.example` entries | `--verify-only` pass; docs reviewed |
| **5. (later)** | Shape B push trigger reusing Phase-1 mapping; materials sync; shift/holiday reconciliation | separate planning round |

Estimated effort: Phases 1–3 are one focused sitting each (the reporter and
installer give the templates); Phase 4 is small.

**Delivery status (2026-12-29): Phases 1–4 shipped** — see §11. Phase 5
(Shape B push, materials sync, shift/holiday reconciliation) remains a
separate planning round.

- **Unauthenticated write path (pre-existing)**: the APS CRUD API has no
  auth — the APS UI depends on it and the stack assumes a trusted internal
  network. The bridge adds no new exposure (it uses the same path an APS
  user's browser already does), but anyone reachable on `APS_HTTP_PORT` can
  already overwrite master data today. Not a bridge blocker; flagged for the
  standing hardening backlog.
- **Past due dates on real WOs**: all 19 `comp_demo` WOs carry
  `planned_end_date` in early December (past) and status `Not Started`, so
  the solver will see a backlog of overdue demand. Realistic for the demo,
  but the schedule output will be lateness-heavy — worth stating in the
  demo script rather than "fixing" in code.
- **Mixed data in `aps.*`**: verified — mock seeds use `WO-2026-00X` ids,
  ERPNext uses `MFG-WO-2026-000XX`; no collision, both coexist. The UI will
  show mock + real side by side. Mitigation: a later `--prune-mock` flag,
  explicit and never automatic.
- **Mid-flight edits**: a work order in progress whose routing changes in
  ERPNext mid-run would re-assert `assigned_resource_id`. Mitigation: v1
  syncs everything but the dry-run diff makes such overwrites visible; a
  "skip In-Progress operations" policy is a one-line rule if desired (Q4).
- ~~**Proxy routing**~~ — verified 2026-12-28: `aps/nginx.conf` forwards
  `/api/v1/` to `aps-backend:8000`, and the host reaches it via
  `APS_HTTP_PORT`. No blocker.
- **ERPNext load**: cursor-based pulls with `limit_page_length` and a
  ≥60 s floor between runs; the demo site is small, so this is theoretical.

## 8. Open questions — all resolved (shipped 2026-12-29)

- **Q1 — due date: resolved.** `expected_delivery_date` is null on all 19
  WOs; this Frappe version exposes `planned_start_date`/`planned_end_date`
  instead. Use `planned_end_date`, falling back to
  `planned_start_date + sum(time_in_mins)`. (`aps.work_orders.due_date` is
  `NOT NULL`, so a WO with neither date must be skipped with a warning.)
- **Q2 — status mapping: resolved as proposed, plus edge cases.** Shipped
  mapping: `Draft`→Draft, `Not Started`/`Submitted`/`Stopped`→Approved,
  `In Process`→In Progress, `Completed`→Done; `Cancelled` work orders are
  skipped with a warning (never deleted, §5); unknown statuses map to Draft
  with a warning.
- **Q3 — operation duration: resolved — `time_in_mins` is already the total
  for the operation** (ERPNext stores the batch total), so it maps directly
  to `duration_minutes` with **no** qty scaling. The earlier per-unit
  recommendation is superseded by the shipped behaviour.
- **Q4 — In-Progress protection: resolved — sync everything**, relying on
  dry-run visibility; no status exemption in v1.
- **Q5 — sync trigger: resolved — manual runs plus the documented cron
  example**; the installer never installs cron jobs (standing guardrail),
  and `--with-aps-sync` only runs the read-only dry-run check.

## 9. Relation to the installer roadmap

`installer-roadmap.md` deferred backlog item "ERPNext → APS data bridge"
points here. Phase 4 adds the `--with-aps-sync` installer flag in the same
style as `--with-mes-oee` (validate config, read-only dry-run, persist base
URL to root `.env`; never auto-schedule).

## 10. Architecture verification log (2026-12-28)

Every load-bearing assumption in this plan was checked against the actual
code and the live `comp_demo` site before any code was written:

| # | Assumption | Verdict | Evidence |
|---|---|---|---|
| 1 | Host can reach the APS CRUD API | ✅ | `aps/nginx.conf` forwards `/api/v1/` → `aps-backend:8000`; host port `APS_HTTP_PORT` (8080 here) |
| 2 | CRUD routes cover the bridge's tables | ✅ | `crud_routes.py` `ALLOWED_TABLES` includes `work_orders`, `operations`, `operation_dependencies`, `resources`, `items`; solver tables (`scheduling_runs`, `scheduled_tasks`) excluded by design |
| 3 | Writes via CRUD = same path as UI edits | ✅ | `aps-frontend/src/api/config.js` uses the same `/api/v1` base URL — no new write path, no new SQL |
| 4 | Upsert semantics available | ✅ | `repository.py` exposes `fetch_all`/`add`/`update(id)`/`delete(id)`; get-then-add/update gives idempotent upserts |
| 5 | Solver consumes `aps.*` from Postgres only | ✅ | `/run_scheduler` pipeline reads through `Repository`/mappers; bridged rows become solver input with zero APS code changes |
| 6 | No ID collision with mock seeds | ✅ | Mocks use `WO-2026-00X` (`zz_aps_mock_data.sql`); ERPNext uses `MFG-WO-2026-000XX` (verified on site) |
| 7 | Real data is mappable | ✅ | 19 WOs with embedded `operations` child rows (`workstation`, `time_in_mins`, `idx`, `status`); workstation names (`P1-GKA-01`…) match the 13 stations the MES OEE API already reports |
| 8 | ERPNext auth pattern reusable | ✅ | same read path as `mes_oee.api.get_oee`, already proven with the webhook-credential fallback |
| 9 | Due-date source exists | ⚠️ | `expected_delivery_date` null on all 19 WOs; `planned_end_date` populated → Q1 resolved in §8 |
| 10 | PIS untouched by the design | ✅ | bridge writes only through APS CRUD; `pis.*` and `production_events` never referenced |

**Conclusion: the Shape A architecture is correct and viable as scoped.**
The one design simplification found during verification: v1 operations come
straight from the Work Order `operations` child table — no BOM/Operation
doctype joins needed.

## 11. Delivery & verification log (2026-12-28 → 2026-12-29)

| Check | Result |
|---|---|
| Phase 1–3 unit tests (mapping, pull, upsert; no network) | green (root `tests/`) |
| Live `--dry-run` full dataset | only the expected `status` re-assert drift; nothing else |
| Live `--apply` on `comp_demo` | 15 workstations, 64 items, 19 work orders (`MFG-WO-2026-00001..00019`), 38 operations, 19 `operation_dependencies` |
| Idempotent re-run | no-op — unchanged rows skipped, cursor stable |
| APS scheduler on real data | runs 2 & 3 `Success`, 42 tasks each (38 real + 4 E2E); all work orders `Scheduled` |
| Phase 4 docs & installer flag | root `README.md` section + `./install.sh --verify-only --with-aps-sync` (dry-run only) |
| Downstream consumption | PIS `GET /api/v1/schedule/current` serves run 3; Flow `production-analyst` answers "what is scheduled?" and "why is X late?" over the bridged data (verified 2026-12-29) |

Deferred follow-ups (unchanged from §5 "Out of v1 scope"): materials sync,
shift/holiday reconciliation, `--prune-mock`/`--prune-e2e` fixture cleanup,
Shape B push trigger.
