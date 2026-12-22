# Production Intelligence System (PIS) — Next Steps & Roadmap Plan

**Date:** 2026-12-22  
**Context:** Phases 1–2 and Workstreams A–E are complete; the PIS side of Phase 3 (idempotent webhooks, frozen snapshots, replay simulators, shift-close automation, optional `PIS_API_TOKEN` auth, and structured JSON logging) is complete.  
**Protected Environment:** Never touch or restart the live `comp_demo` stack (ERPNext + `mes_oee` on port `8000`).

**Scope decision (2026-12-22):** `erpsim` is not required for PIS work. It is a packaged simulation fixture that depends on the owner's live ERPNext image and data (bundle/seed from another device). Defer `erpsim` until a full simulated factory demo is needed. Step 1 is split into a PIS-only pass (now) and a deferred full-ERPNext pass.

---

## 1. PIS Live Verification & Shift-Close Automation

### Objectives
* Prove PIS auth, ingestion, snapshots, replay idempotency, shift-close automation, and webhook lifecycle inside the non-`comp_demo` environment without needing `erpsim`.
* Keep full ERPNext + Frappe Flow verification as a separate, deferred gate that can use the existing `frappe_docker` bench or an `erpsim` bundle later.

### Action Items — 1A: PIS-only verification (now)
* **Safety wiring**
  * Clear `ERPNEXT_WEBHOOK_URL` and `ERPNEXT_WEBHOOK_TOKEN` in `pis/.env` while no non-`comp_demo` ERPNext target is configured; recreate only `pis-backend`.
  * Confirm `pis-postgres` and `pis-backend` are up on `pis_mes_net`, `/api/v1/health` returns `200`, unauthenticated `/api/v1/*` returns `401`, and a valid Bearer token returns `200`.
* **PIS-only live checks**
  * Run `pis/scripts/e2e_smoke.sh` with an isolated `E2E_DATE` and `E2E_EMIT_WEBHOOK=false`.
  * Run `pis/scripts/replay_simulator.py` with an isolated date/prefix and verify store invariants.
  * Run `pis/scripts/webhook_lifecycle.py` (local HTTP sink) to verify `FAILED → retry → SENT → no re-send`.
  * Run `pis/scripts/shift_close.py --dry-run`, then one real freeze for a known closed shift (webhook queues `PENDING` because the URL is empty); verify the snapshot and webhook row.
  * Confirm structured JSON request logs and a green unit/contract/layering test suite.
* **Shift-close scheduling**
  * Verify UTC query formatting (`Z` or `%2B` instead of raw `+`) across automated callers.
  * Keep the cron/runner template ready; enable webhook emission only after a non-`comp_demo` target is wired.

### Action Items — 1B: Full ERPNext/Frappe Flow verification (deferred)
* Provision a non-`comp_demo` ERPNext bench (lightweight `frappe_docker` bench first; `erpsim` bundle optional).
* Configure `ERPNEXT_WEBHOOK_URL` / `ERPNEXT_WEBHOOK_TOKEN`, install/migrate `pis_bridge`, and verify the `PIS Snapshot` DocType.
* Run smoke/lifecycle/replay against the target; verify `SENT`, retry behavior, and zero duplicate `PIS Snapshot` rows after re-freezing.
* Run the opt-in live pytest suite (`PIS_E2E=1`) and verify Frappe Flow live/frozen freshness disclosure.

### Acceptance Criteria
* **1A (now):** health `200`; unauthenticated API `401`; authenticated `200`; isolated live scripts pass; shift-close freezes the expected `SHIFT` window and queues a `PENDING` delivery; no new webhook traffic reaches `comp_demo`; structured logs present; tests green.
* **1B (deferred):** webhook reaches a non-`comp_demo` ERPNext target as `SENT`, duplicate `PIS Snapshot` count is zero, and Frappe Flow distinguishes provisional live data from confirmed frozen snapshots.

---

## 2. SPC & Data-Consistency Rules (Remaining Phase 3 Work)

### Objectives
* Add lightweight data-consistency checks and foundational SPC/control-limit rules inside `pis/intelligence/` without breaking the 3-layer DAG (`pis/tests/test_layering.py`) or recomputing MES-owned OEE math.

### Action Items
* **Data-Consistency Checks (First Pass)**
  * Flag impossible or negative quantities (`good_qty`, `scrap_qty`) and out-of-range `mes_oee_pct` values.
  * Detect stale or out-of-window `occurred_at` bursts arriving after outages or disconnects.
  * Detect missing `aps` schedule baseline coverage when execution events reference unknown work orders/operations.
  * Flag conflicting `shift_id` reports relative to `factory.shift_calendar`.
* **Foundational SPC / Control-Limit Rules**
  * Implement pure, deterministic rule functions in `pis/intelligence/` (e.g., rolling mean/variance, threshold breaches, run rules) backed by read-only queries from `pis/store/`.
  * Surface anomalies/flags inside live summaries and snapshot `summary_data` without mutating already-finalized (`is_frozen: true`) historical snapshots.
* **Testing & Layering**
  * Add unit tests covering consistency flags, boundary conditions, and immutable frozen snapshots.
  * Confirm `pis/tests/test_layering.py` continues to enforce zero SQL outside `store/` and zero upward/cyclic imports.

### Acceptance Criteria
* Consistency warnings and SPC flags appear cleanly in API summary payloads while leaving MES as the sole owner of the OEE formula.
* All unit tests and AST layering checks pass.

---

## 3. Frappe Flow & Operator Loop Hardening

### Objectives
* Validate prompt-driven rundowns in `pis_bridge` under realistic shift-close, live, and disconnected conditions.

### Action Items
* **Freshness & Provisional Data Checks**
  * Exercise `pis_schedule_variance`, `pis_oee_reference`, `pis_downtime`, and `pis_frozen_snapshots` against both live (`is_frozen: false`) and closed (`is_frozen: true`) windows.
  * Confirm the production-analyst prompt always cites `calculated_at` / `as of` and never presents stale or `FAILED` webhook deliveries as confirmed.
* **MES Reporter Reliability**
  * Validate `mes/tools/pis_oee_reporter.py` fraction-to-percent conversion (`×100`) and content-hashed `event_id` deduplication over multi-shift runs.
  * Keep the pre-existing uncommitted doc deletion in the nested `mes/` repo untouched.

### Acceptance Criteria
* Frappe Flow accurately distinguishes provisional live figures from confirmed frozen snapshots and surfaces ERPNext work-order context cleanly.

---

## 4. Operational Sustainment & Future R&D Scaling

### Objectives
* Keep the shared PostgreSQL persistence layer durable and prepare clean ingestion paths for future PLC/edge simulators.

### Action Items
* **Database Backup & Restore Drills**
  * Schedule regular `pg_dump` backups for the shared `aps`, `factory`, and `pis` schemas using the commands documented in `pis/README.md`.
  * Test restoring a backup into a disposable Postgres container and verify row counts and schema integrity.
* **Webhook & Log Monitoring**
  * Periodically inspect `pis.erpnext_webhooks` for stuck `PENDING` or `FAILED` rows and validate retry behavior.
  * Retain structured JSON request logs for tracing `event_id` flows across outages and delayed replays.
* **Future PLC / Edge Simulator Onboarding**
  * Onboard new R&D rigs or edge simulators strictly through `POST /api/v1/events` using deterministic `event_id` keys and timezone-aware `occurred_at` timestamps—no direct writes to PostgreSQL tables.

### Acceptance Criteria
* A documented backup/restore test succeeds cleanly on a disposable instance.
* All current and future data producers use the same HTTP contract and timestamp rules.

---

## Recommended Execution Order

1. **Step 1A — PIS-only live verification & `shift_close.py` scheduling** (now; no erpsim)
2. **Data-Consistency Rules** in `pis/intelligence/` + unit tests
3. **SPC / Control-Limit Rules** + summary/snapshot integration
4. **Frappe Flow Hardening & Multi-Shift Reporter Checks** (needs non-`comp_demo` bench)
5. **Backup/Restore Drill & Edge/PLC Adapter Readiness**
6. **Deferred — Step 1B full ERPNext/Frappe Flow loop** once `frappe_docker` bench or `erpsim` bundle is ready
