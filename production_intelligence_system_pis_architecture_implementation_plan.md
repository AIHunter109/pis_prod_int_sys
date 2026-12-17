# Production Intelligence System (PIS) Architecture & Implementation Plan

**Architecture Model:** Separate R&D / PIS Repository (Encapsulating APS, MES & PIS Intelligence + PostgreSQL) + Existing ERPNext Monorepo (`mes_oee`, `mes_web`, Frappe Flow)

**Primary Goal:** Support fast, unpredictable R&D iteration and future smart-factory growth while delivering *"everything is a prompt away"* rundowns in Frappe Flow and keeping ERPNext clean as the business system of record.

---

## 1. Executive Summary & Encapsulation Model

In an R&D-driven environment, shop-floor signals, scheduling logic, simulation fixtures, and analytics rules evolve rapidly. Treating the **PIS repository** as the encapsulation/umbrella for your manufacturing intelligence services lets you iterate freely without constantly rebuilding ERPNext Docker images or polluting ERPNext's database with experimental data.

### How Responsibilities Are Split

* **Separate PIS / R&D Repository (Encapsulating APS, MES, and PIS Analytics + PostgreSQL):**
  * **APS module (`aps/`):** Forward-looking finite-capacity planning, due dates, changeovers, and planned schedules (*"What should we make, on which machine, and when?"*).
  * **MES module (`mes/`):** Real-time/shift execution tracking, dispatch lists, downtime/defect capture, and actual timestamps (*"What is actually happening right now?"*).
  * **Core PIS & Analytics module (`engine/`):** Pure A/P/Q/OEE math, Plan-vs-Reality comparison, loss Pareto, and SPC/consistency rules (zero `frappe` imports).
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
|   [Ingestion, Normalization & Pure Analytics Engine (zero `frappe`)]    |
|     - Plan vs. Reality, A/P/Q/OEE, loss Pareto, SPC/consistency         |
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

1. **Maintain strict internal module boundaries:** Even though APS, MES, and PIS live in the same repository, keep them in separate folders (`aps/`, `mes/`, `engine/`, `store/`, `api/`, `webhooks/`). Because MES scope may evolve as R&D clarifies shop-floor gaps, modular boundaries make it easy to extend or swap pieces later.
2. **Prevent conflicting sources of truth:**
   * Keep **ERPNext** canonical for business state (`Work Order`, financials, formal sign-offs) and let webhooks push confirmed updates/summaries into ERPNext.
   * Share one base definition for **shift calendars, working hours, and planned maintenance windows** so APS planning and MES execution never disagree on when the factory is open.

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
2. **Normalization & Calculation:** The pure `engine/` computes Plan-vs-Reality variance, A/P/Q/OEE, and top loss reasons inside the PIS service, stamping `window_start`, `window_end`, `calculated_at`, and `is_frozen`.
3. **User Prompt in Frappe Flow:** Management asks *"How is Line 2 running this shift and why are we behind?"*
4. **Live API Pull:** A **Frappe Flow `@tool`** calls the PIS **Summary & Diagnostic API** to pull a **compact, pre-calculated JSON summary** (never raw telemetry streams).
5. **Contextual Join & Response:** Frappe Flow joins the immediate PIS summary with any relevant ERPNext business records (e.g., `Work Order` due dates) and delivers the rundown, citing the exact `calculated_at` / `as of` timestamp and flagging provisional (`is_frozen: false`) figures.

### Trace B: Business Data & Frozen Shift Close (Webhook Push Path)

1. **Shift Close / Milestone Reached:** When a shift ends or a production milestone is confirmed, the PIS service computes and locks a **frozen snapshot** (`is_frozen: true`) in **PostgreSQL**.
2. **Idempotent Webhook Emit:** The `webhooks/` emitter sends a timestamped payload (`event_id`, `window_start`, `window_end`, `calculated_at`, `emitted_at`) to ERPNext.
3. **ERPNext Ingestion:** ERPNext validates `event_id` to prevent duplicates and updates the corresponding business records/summaries in the ERPNext DB.
4. **Direct Flow & Visual Access:** Both **Frappe Flow** (via direct ERPNext DB reads) and **`mes_web`** (`/mes/plant-dashboard`) can now inspect the confirmed business data without repeatedly hitting live R&D computation services.

---

## 5. Suggested Repository Layout

### Separate PIS / R&D Repository (`pis-rnd/`)

```text
pis-rnd/
├── src/pis/
│   ├── aps/                # Forward-looking planning, finite capacity & shift schedules
│   ├── mes/                # Execution tracking, dispatch lists, downtime & defect capture
│   ├── engine/             # Pure OEE (A/P/Q/OEE), Plan-vs-Reality, Pareto & SPC (no frappe)
│   ├── ingestion/          # Event schema, idempotency (event_id), replay/disconnect handling
│   ├── store/              # PostgreSQL models, migrations & frozen shift snapshots
│   ├── api/                # Immediate summary & diagnostic endpoints for Frappe Flow
│   ├── webhooks/           # Idempotent timestamped webhook emitters to ERPNext
│   └── simulators/         # R&D test generators & disconnect/out-of-order replay scripts
└── tests/
```

### ERPNext Monorepo (Existing Apps + Thin Flow Tools)

```text
erpnext-monorepo/
├── repos/mes_oee/          # Existing OEE engine, ERPNext adapters, webhook receiver & Flow @tools
├── repos/mes_web/          # Existing /mes/plant-dashboard visual UI & bridge
└── sim/apps/erpsim_session/# Existing ERPNext/MES simulation & test harness
```

---

## 6. Phased Implementation Plan

### Phase 1: PIS Repo Skeleton, PostgreSQL & Core Contracts (Week 1)
* Set up `pis-rnd/` with clean `aps/`, `mes/`, `engine/`, `store/`, `api/`, and `webhooks/` folders.
* Provision **PostgreSQL** for PIS persistence and define the event/summary schemas with explicit timestamps (`event_id`, `occurred_at`, `window_start`, `window_end`, `calculated_at`, `emitted_at`, `is_frozen`).
* Establish a shared base calendar format (shifts, breaks, holidays) used by both `aps/` and `mes/`.

### Phase 2: Immediate API Pulls & Frappe Flow `@tool` Integration (Weeks 2–3)
* Expose compact, pre-calculated summary endpoints from `api/` (OEE, Plan-vs-Reality variance, top downtime/defect reasons).
* Build **Frappe Flow `@tool` wrappers** inside your ERPNext custom app layer that pull immediate summaries via API and join ERPNext business context directly from the ERPNext DB.
* Configure Flow prompts to always disclose `calculated_at` / `as of` freshness and provisional status (`is_frozen: false`).

### Phase 3: Idempotent Webhooks, Frozen Snapshots & R&D Growth (Week 4+)
* Implement `webhooks/` to push confirmed business updates and frozen shift snapshots (`is_frozen: true`) into ERPNext safely with `event_id` deduplication.
* Use `simulators/` to verify out-of-order events, network disconnects, and webhook retries.
* Expand `mes/` and `simulators/` / future machine collectors inside `pis-rnd/` as R&D clarifies shop-floor telemetry requirements—without disturbing ERPNext.