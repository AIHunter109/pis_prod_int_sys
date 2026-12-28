# Production Intelligence System (PIS) Architecture & Implementation Plan

**Architecture Model:** Separate R&D / PIS Repository (Encapsulating APS, MES & PIS Intelligence + PostgreSQL) + Existing ERPNext Monorepo (`mes_oee`, `mes_web`, Frappe Flow)

**Primary Goal:** Support fast, unpredictable R&D iteration and future smart-factory growth while delivering *"everything is a prompt away"* rundowns in Frappe Flow and keeping ERPNext clean as the business system of record.

**Status (2026-12-28):** Phases 1–2 and Workstreams A–E are complete; the
first Phase 3 consistency/SPC slice, backup/restore drill, webhook delivery to
the disposable bench and `comp_demo`, and Flow Agent verification are complete.

---

## 1. Executive Summary & Encapsulation Model

In an R&D-driven environment, shop-floor signals, scheduling logic, simulation fixtures, and analytics rules evolve rapidly. Treating the **PIS repository** as the encapsulation/umbrella for your manufacturing intelligence services lets you iterate freely without constantly rebuilding ERPNext Docker images or polluting ERPNext's database with experimental data.

### How Responsibilities Are Split

* **Separate PIS / R&D Repository (Encapsulating APS, MES, and PIS Analytics + PostgreSQL):**
  * **APS module (`aps/`):** Forward-looking finite-capacity planning, due dates, changeovers, and planned schedules (*"What should we make, on which machine, and when?"*).
  * **MES module (`mes/`):** Real-time/shift execution tracking, dispatch lists, downtime/defect capture, and actual timestamps (*"What is actually happening right now?"*).
  * **Core PIS & Analytics module (`pis/`):** Plan-vs-Reality variance, loss Pareto, frozen window/shift snapshots, and advisory SPC/consistency rules (zero `frappe` imports). **MES owns the OEE formula**; PIS stores `mes_oee_pct` as a reference metric and never recomputes it.
  * **PostgreSQL Data Store:** Robust transactional persistence for schedules, execution events, normalized logs, and frozen historical/shift snapshots—with room for time-series scaling later.
  * **Dual Output Layer:**
    * **Immediate API Pulls:** On-demand, compact JSON summaries served directly to **Frappe Flow `@tool`s** when someone asks a prompt for live/immediate operational data.
    * **Webhooks to ERPNext:** Confirmed business outcomes and frozen shift summaries pushed via idempotent webhooks into ERPNext's database.
* **ERPNext Monorepo (`mes_oee`, `mes_web`, Frappe Flow):**
  * Remains the canonical business system of record (`Work Order`, `Job Card`, `Downtime Entry`, `MES Defect Report`) and visual dashboard host (`mes_web` at `/mes/plant-dashboard`).
  * **Frappe Flow** combines **direct ERPNext DB access** (for business records) with **API pulls from PIS** (for immediate schedules, live status, and analytical summaries).

---

## 2. Target Architecture

```text
+-------------------------------------------------------------------------+
|              SEPARATE PIS / R&D REPOSITORY (ENCAPSULATION)              |
|                                                                         |
|   [APS Module]         [MES Module]         [R&D Simulators / Edge]     |
|   (Plan / Schedule)    (Actual Execution)   (Future Machine / PLC)      |
|          \                  |                   /                       |
|           v                 v                  v                        |
|   [Ingestion, Normalization & Analytics (zero `frappe`)]                |
|     - Plan vs. Reality variance, loss Pareto, SPC/consistency           |
|     - Stores MES-reported OEE as a reference metric                     |
|                               |                                         |
|                               v                                         |
|                 [PostgreSQL Database (PIS Store)]                       |
|     - Schedules, execution events, rollups, frozen window snapshots     |
|                               |                                         |
|              +----------------+----------------+                        |
|              |                                 |                        |
|              v (Immediate Pulls via API)       v (Webhooks: Business)   |
|     [Summary & Diagnostic API]         [Webhook Emitter (Idempotent)]   |
+--------------|---------------------------------|------------------------+
               |                                 |
               v                                 v
+-------------------------------------------------------------------------+
|                       ERPNEXT MONOREPO (DOCKER)                         |
|                                                                         |
|   [Frappe Flow @tools]           [ERPNext DB & mes_oee / mes_web]       |
|   - Immediate API pulls          - Receives webhook business updates    |
|   - Direct ERPNext DB reads      - Canonical business records           |
|   - Prompt-driven rundowns       - /mes/plant-dashboard visual UI       |
+-------------------------------------------------------------------------+
```

### Guardrails for Keeping the Encapsulation Clean

1. **Maintain strict internal module boundaries:** Keep the top-level systems separate (`aps/` planning, nested `mes/` repo for execution + OEE, `pis/` ingestion/intelligence/store/webhooks). Inside `pis/`, the three-layer DAG (interface → intelligence → store/config) is enforced by `pis/tests/test_layering.py`.
2. **Prevent conflicting sources of truth:**
   * Keep **ERPNext** canonical for business state (`Work Order`, financials, formal sign-offs) and let webhooks push confirmed updates/summaries into ERPNext.
   * Share one canonical definition for **shift calendars, working hours, and breaks** (`factory.shift_calendar`, `factory.shift_breaks`) so APS planning and MES/PIS execution never disagree.

---

## 3. Mandatory Timestamps & Disconnect / Stale-Data Rules

Network drops, R&D rig disconnects, delayed webhook retries, and open shifts are normal. Every ingested event, API response, and webhook payload must carry explicit timestamps rather than relying on implicit arrival time:

* **`event_id`:** Unique or deterministic key per event/webhook batch so retries after a disconnect never double-count.
* **`occurred_at` (UTC ISO-8601):** When the underlying shop-floor, MES, or R&D event actually happened.
* **`window_start` & `window_end` (UTC ISO-8601) + `shift_id`:** Exact time bounds and shift covered by a summary or snapshot.
* **`calculated_at` (UTC ISO-8601) + `is_frozen`:** When the summary was computed and whether the window is locked (`true`) or still live/open (`false`).
* **`emitted_at` (UTC ISO-8601):** When an event or webhook was sent (critical for spotting delayed delivery after an outage).
* **Staleness & Disconnect Disclosure:** If `calculated_at` lags behind current time—or if `is_frozen` is `false`—Frappe Flow explicitly surfaces the `as of` timestamp and marks the rundown as live/provisional.

---

## 4. End-to-End Data Tracer (Workflow Across the Architecture)

Use these traces to follow how data moves from planning and execution through PostgreSQL to both immediate Frappe Flow prompts and ERPNext business records.

### Trace A: Immediate Operational / Analytical Prompt (API Pull Path)

1. **Plan & Execution Creation:** `APS` writes planned schedule windows into **PostgreSQL**, while `MES` (or an R&D simulator) logs actual execution, cycle counts, downtime, and defects with `event_id` and `occurred_at`.
2. **Calculation & Reference Ingest:** The PIS service computes Plan-vs-Reality variance and loss Pareto inside `pis/intelligence/`, stores MES-reported OEE (`OEE_REPORTED`) as a reference metric without recomputing the formula, and stamps `window_start`, `window_end`, `calculated_at`, and `is_frozen`.
3. **User Prompt in Frappe Flow:** Management asks *"How is Line 2 running this shift and why are we behind?"*
4. **Live API Pull:** A **Frappe Flow `@tool`** calls the PIS **Summary & Diagnostic API** to pull a **compact, pre-calculated JSON summary** (never raw telemetry streams).
5. **Contextual Join & Response:** Frappe Flow joins the immediate PIS summary with any relevant ERPNext business records (e.g., `Work Order` due dates) and delivers the rundown, citing the exact `calculated_at` / `as of` timestamp and flagging provisional (`is_frozen: false`) figures.

### Trace B: Business Data & Frozen Shift Close (Webhook Push Path)

1. **Shift Close / Milestone Reached:** When a shift ends or a production milestone is confirmed, the PIS service computes and locks a **frozen snapshot** (`is_frozen: true`) in **PostgreSQL**.
2. **Idempotent Webhook Emit:** The `webhooks/` emitter sends a timestamped payload (`event_id`, `window_start`, `window_end`, `calculated_at`, `emitted_at`) to ERPNext.
3. **ERPNext Ingestion:** ERPNext validates `event_id` to prevent duplicates and updates the corresponding business records/summaries in the ERPNext DB.
4. **Direct Flow & Visual Access:** Both **Frappe Flow** (via direct ERPNext DB reads) and **`mes_web`** (`/mes/plant-dashboard`) can now inspect the confirmed business data without repeatedly hitting live R&D computation services.

---

## 5. Repository Layout (as built)

The original `pis-rnd/src/pis` monorepo sketch was superseded by the actual layout:

```text
pis_prod_int_sys/
├── aps/                         # APS backend, frontend, compose (`include`s ../pis/compose.yaml)
├── mes/                         # Nested Git repo (`Main`): MES simulator, tools, ERPNext apps
│   ├── tools/pis_oee_reporter.py    # relays MES-computed OEE to PIS
│   ├── repos/pis_bridge/            # ERPNext app: webhook receiver, PIS Snapshot, Flow @tools
│   └── sim/                         # MES/ERPNext simulation stack joining pis_mes_net
├── pis/                         # PIS service (this repo)
│   ├── main.py                  # FastAPI app: routes, auth middleware, request logging
│   ├── config.py                # Pydantic settings (POSTGRES_*, webhooks, PIS_API_TOKEN, LOG_LEVEL)
│   ├── logging_config.py        # JSON log formatter + configure_logging
│   ├── schemas.py               # Pydantic contract models
│   ├── ingestion/               # Event ingestion workflow (idempotent by event_id)
│   ├── intelligence/            # Calendar, variance, summaries/, snapshots/
│   ├── store/                   # All SQL: db, events, baselines, snapshots, webhooks, calendar
│   ├── webhooks/                # Idempotent ERPNext snapshot emitter
│   ├── scripts/                 # e2e_smoke.sh, webhook_lifecycle.py, replay_simulator.py, shift_close.py
│   ├── tests/                   # Unit/contract/layering tests + opt-in PIS_E2E=1 live checks
│   ├── postgres/init/           # Fresh-volume schema/seed (shared APS + PIS + factory calendar)
│   ├── compose.yaml             # pis-postgres + pis-backend, fixed pis_mes_net network
│   └── README.md                # Run, API, auth, logging, backup/restore, scripts
├── production_intelligence_system_pis_architecture_implementation_plan.md
└── pis-implementation-status-and-next-actions.md
```

### ERPNext side (`mes/` nested repo)

- `repos/pis_bridge`: receives `SNAPSHOT_FINALIZED` webhooks into `PIS Snapshot`, exposes Flow `@tools` (`pis_schedule_variance`, `pis_oee_reference`, `pis_downtime`, `pis_frozen_snapshots`) and freshness disclosure.
- `tools/pis_oee_reporter.py`: pulls `mes_oee.api.get_oee` and pushes `OEE_REPORTED` events to PIS.

---

## 6. Phased Implementation Plan — Status

### Phase 1: PIS Repo Skeleton, PostgreSQL & Core Contracts — ✅ Complete

- Actual repo layout is top-level `aps/` + `mes/` + `pis/` (not `pis-rnd/src/pis`).
- `pis/` has the 3-layer DAG enforced by `pis/tests/test_layering.py`; all SQL lives in `store/`.
- Shared PostgreSQL schema (`pis` + `factory` + `aps`) with explicit timestamps and `factory.shift_calendar` / `factory.shift_breaks`.
- Shared calendar consumed by APS planning, PIS validation/SHIFT summaries, and MES reporter `shift_id`.

### Phase 2: Immediate API Pulls & Frappe Flow `@tool` Integration — ✅ Complete

- Compact live summary endpoints: schedule variance, MES OEE reference, downtime Pareto; frozen snapshot list/fetch.
- `pis_bridge` Flow `@tools` call PIS summaries and read frozen `PIS Snapshot` documents.
- Production-analyst prompt/skill discloses `calculated_at` / `is_frozen` freshness (live = provisional, frozen = confirmed).

### Phase 3: Idempotent Webhooks, Frozen Snapshots & R&D Growth — ✅ PIS side complete

- Idempotent snapshot webhook emitter (`PENDING`/`SENT`/`FAILED`, retry up to max attempts, never re-sends `SENT`).
- `pis_bridge.receive_snapshot` validates and idempotently upserts `PIS Snapshot` by `event_id`.
- Replay/disconnect simulator, webhook lifecycle test, safe HTTP smoke test, calendar-driven shift-close automation; opt-in `PIS_E2E=1` live checks.
- The opt-in `PIS_E2E=1` live pytest suite has not been run.
- Optional `PIS_API_TOKEN` Bearer auth (health exempt), structured JSON request logging, and documented PostgreSQL backup/restore.
- Data-consistency rules: advisory flags (`pis/intelligence/consistency.py`) for impossible quantities, out-of-range MES OEE, out-of-window timestamps, execution events without an APS baseline, and unknown/inactive shifts; surfaced in live summaries and new snapshot `summary_data`. Frozen rows are never backfilled, and MES remains the sole owner of the OEE formula.
- SPC/control-limit rules: advisory threshold/control-limit, run, trend, 2-of-3 beyond 2-sigma, and 4-of-5 beyond 1-sigma zone flags are surfaced in live summaries and new snapshot `summary_data`; `spc_series` carries sample size, center, sigma, and control limits. MES remains the sole owner of the OEE formula.
- Operational verification: the backup/restore drill matched schema, counts, and hashes; the `comp_demo` webhook delivered pending row #40 and the production-analyst rundown demonstrated live/provisional and frozen/confirmed disclosure.
- Edge/PLC onboarding: `pis/scripts/edge_adapter.py` provides the HTTP-only reference producer (JSON/JSONL -> `POST /api/v1/events`) with UTC timestamp normalization, deterministic content-hash `event_id`s, and 1000-event batching. Contract tests and dry-run checks pass; no real event POST has been performed, so live adapter ingestion remains deferred.
- Non-blocking future work: additional SPC rules/policy beyond the implemented zone rules, duplicate demo fixture cleanup, and a full `erpsim` factory simulation.

### Intentional deviations from the original sketch

1. **OEE ownership:** The original `engine/` "pure A/P/Q/OEE math" was superseded — **MES owns the OEE formula**; PIS stores `mes_oee_pct` as a reference metric and computes variance/Pareto only.
2. **Layout:** The code lives in top-level `aps/`, `mes/` (nested repo), and `pis/` rather than `pis-rnd/src/pis/`.