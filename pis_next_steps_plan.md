# Production Intelligence System (PIS) — Next Steps Plan: APS Schedule Exposure & Flow Plan-vs-Actual Loop

**Date:** 2026-12-29

**Context:** Core PIS Phases 1–3, the unified installer (`scripts/install.py`), `erpnext_aps_sync.py`, and `pis_bridge` (`production-analyst` agent + 4 PIS tools) are built and healthy. However, **PIS does not yet expose APS's latest optimized schedule**, `pis.schedule_baselines` only populates on snapshot freeze (with 4 E2E baselines and zero real `MFG-WO-2026-*` WOs), and all 22 execution events are fixtures.

**Goal:** Enable the minimal, high-value Frappe Flow operator loop on real work orders:
1. **"What does X look like now?"** → Latest APS schedule + live variance + OEE/downtime status.
2. **"Why is X late?"** → Plan-vs-actual slip + downtime blockers + ERPNext `Work Order` context.

**Non-Goals:** No new Flow agents, no extra databases, no monorepo rewrite, and no direct exposure of raw/unauthenticated APS CRUD tables to Flow.

---

## 1. Deterministic APS Current-Schedule Endpoint in `pis/`

### Objectives
* Give PIS (and Flow) a single, read-only, authenticated facade over APS's latest successful schedule without exposing solver internals or duplicating rows when multiple identical APS runs exist.

### Action Items
* **Store Layer (`pis/store/`)**
  * Add a read-only query that selects **one deterministic latest successful `scheduling_run_id`** from `aps.scheduling_runs` (filtering out failed/in-progress runs and breaking ties deterministically) and reads its `aps.scheduled_tasks`.
  * Keep all `aps.*` reads strictly isolated inside this single store module so a future service split only swaps this function for an HTTP call.
* **Intelligence Layer (`pis/intelligence/`)**
  * Reuse the same latest-successful-run selection rule for live schedule-variance lookups so `GET /api/v1/summary/schedule-variance` does not depend solely on `pis.schedule_baselines` populated during snapshot freeze.
  * Attach clear freshness/caveat metadata (`run_id`, `as_of` / `calculated_at`, `is_frozen: false`, plus optional caveats when `INCLUDE_CALENDARS` is off or `aps.materials` is empty).
* **API Layer (`pis/api/`)**
  * Add **`GET /api/v1/schedule/current`** behind `PIS_API_TOKEN` Bearer auth.
  * Support optional filters: `work_order_id`, `resource_id`, `shift_id`, and `operation_id`.
  * Return compact, LLM-friendly JSON: `run_id`, `as_of`, `work_order_id`, `operation_id`, `resource_id`, `scheduled_start`, `scheduled_end`, `planned_qty`, `status`, and `caveats`.

### Acceptance Criteria
* Calling `GET /api/v1/schedule/current` on the live stack returns the 19 real `MFG-WO-2026-*` work orders (38 real operations) from **one** deterministic `run_id` with zero duplicate rows.
* `pis/tests/test_layering.py` continues to pass (zero SQL outside `store/`, acyclic DAG).

---

## 2. Frappe Flow Tool Integration (`mes/repos/pis_bridge`)

### Objectives
* Close Flow's blind spot on APS schedules so `production-analyst` can answer *"what is scheduled?"* and *"why is X late?"* directly from ERPNext Desk (`Ctrl+I`).

### Action Items
* **New Flow Tool:**
  * Add a thin `pis_bridge` `@tool` (e.g., `pis_current_schedule`) that calls `GET /api/v1/schedule/current` using the existing `pis_api_base_url` / `pis_api_token` site config.
  * Register the tool on the existing `pis_bridge/production-analyst` agent alongside `pis_schedule_variance`, `pis_oee_reference`, `pis_downtime`, and `pis_frozen_snapshots`.
* **Skill / Prompt Tuning (`pis_bridge/production-rundown`):**
  * Add explicit routing guidance:
    * *"What does X look like now?"* → call `pis_current_schedule` (+ `pis_schedule_variance` / `pis_oee_reference` as needed).
    * *"Why is X late?"* → combine `pis_schedule_variance` + `pis_downtime` + `frappe/read_records` (`Work Order` due dates / status) to identify the specific blocker.
  * Preserve existing freshness rules (`PROVISIONAL_LIVE` vs `CONFIRMED_FROZEN`, cite `calculated_at`, display UTC+8).

### Acceptance Criteria
* Asking `production-analyst` *"What is the current schedule for MFG-WO-2026-00001?"* returns the exact APS-scheduled tasks, resource assignments, and `run_id`.
* Zero direct calls from Flow to `aps-backend:8000`.

---

## 3. Baseline Hygiene & Real `MFG-WO-2026-*` Event Verification

### Objectives
* Move beyond fixture-only data so *"why is X late?"* returns real plan-vs-actual blockers instead of empty results.

### Action Items
* **Duplicate-Run & Baseline Guardrail:**
  * Verify `pis.schedule_baselines` capture keys on `run_id` + task identity so freezing a snapshot never creates duplicate rows when multiple successful APS runs exist.
* **Real Work Order Seed / Smoke Test:**
  * Ingest a small, realistic batch of `JOB_STARTED`, `JOB_COMPLETED` (or delayed start), and `DOWNTIME_LOGGED` events for at least one real `MFG-WO-2026-*` work order via `POST /api/v1/events` (using deterministic `event_id`s and UTC `occurred_at`).
  * Run the two-step Flow prompt check:
    1. *"What does `MFG-WO-2026-00001` look like now?"*
    2. *"Why is `MFG-WO-2026-00001` late?"*
* **Optional Hygiene:**
  * Use `--prune-mock` / `--prune-e2e` (once added) or explicit filters so fixture rows (`LINE-1`, `SIM-LINE-*`, `PIS-E2E-*`) do not clutter real operator rundowns.

### Acceptance Criteria
* Flow accurately reports planned vs. actual variance and cites the injected downtime reason as the blocker for the delayed `MFG-WO-2026-*` work order.

---

## 4. Quick Doc Reconciliation & Push

### Action Items
* Update `erpnext-aps-data-bridge-plan.md` to reflect that the bridge is shipped and verified on `comp_demo` (rather than "planning").
* Document the new `GET /api/v1/schedule/current` contract in `pis/README.md`.
* Commit and push both the root repo and nested `mes/` repo once tests pass.

---

## Recommended Execution Order

1. **`pis/store/` + `pis/api/`:** Implement deterministic latest-successful-run query and `GET /api/v1/schedule/current` + unit/layering tests.
2. **`pis_bridge`:** Add `pis_current_schedule` `@tool`, register on `production-analyst`, and update `production-rundown` skill guidance.
3. **Baseline Deduplication + Real WO Test:** Ensure freeze/baseline logic keys cleanly on `run_id`, post test events for one `MFG-WO-2026-*` order, and verify both Flow prompts end-to-end.
4. **Docs & Sync:** Reconcile stale docs and push both repos.