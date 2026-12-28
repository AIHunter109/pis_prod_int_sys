# Production Intelligence System (PIS) — Next Steps & Roadmap Plan

**Date:** 2026-12-28
**Context:** Phases 1–2 and Workstreams A–E, consistency/SPC, backup/restore, webhook delivery to the `comp_demo` frontend site, and Flow Agent live/frozen disclosure verification are complete.
**Protected Environment:** Treat the live `comp_demo` stack (ERPNext + `mes_oee` on port `8000`) carefully: change it only deliberately (e.g. webhook/Flow demo wiring) and avoid unnecessary restarts.

**Scope decision (2026-12-22, updated 2026-12-28):** `erpsim` is not required for PIS work. It is a packaged simulation fixture that depends on the owner's live ERPNext image and data (bundle/seed from another device). Defer `erpsim` until a full simulated factory demo is needed. The previously deferred Step 1B has since been verified on the disposable bench and `comp_demo`.

---

## 1. PIS Live Verification & Shift-Close Automation

### Objectives
* Prove PIS auth, ingestion, snapshots, replay idempotency, shift-close automation, and webhook lifecycle inside the non-`comp_demo` environment without needing `erpsim`.
* Production-analyst live/frozen disclosure has been verified; Flow Tools and Skill are registered.

### Action Items — 1A: PIS-only verification (now)
* **Safety wiring**
  * For PIS-only verification with webhook delivery disabled, clear `ERPNEXT_WEBHOOK_URL` and `ERPNEXT_WEBHOOK_TOKEN` in `pis/.env` and recreate only `pis-backend`.
  * Confirm `pis-postgres` and `pis-backend` are up on `pis_mes_net`, `/api/v1/health` returns `200`, unauthenticated `/api/v1/*` returns `401`, and a valid Bearer token returns `200`.
* **PIS-only live checks**
  * Run `pis/scripts/e2e_smoke.sh` with an isolated `E2E_DATE` and `E2E_EMIT_WEBHOOK=false`.
  * Run `pis/scripts/replay_simulator.py` with an isolated date/prefix and verify store invariants.
  * Run `pis/scripts/webhook_lifecycle.py` (local HTTP sink) to verify `FAILED → retry → SENT → no re-send`.
  * Run `pis/scripts/shift_close.py --dry-run`, then one real freeze for a known closed shift (webhook queues `PENDING` because the URL is empty); verify the snapshot and webhook row.
  * Confirm structured JSON request logs and a green unit/contract/layering test suite.
* **Shift-close scheduling**
  * Verify UTC query formatting (`Z` or `%2B` instead of raw `+`) across automated callers.
  * Keep the cron/runner template ready; webhook emission is now enabled toward the configured `comp_demo` frontend endpoint.

### Action Items — 1B: Full ERPNext/Frappe Flow verification ✅ complete
* ✅ Provisioned the disposable non-`comp_demo` `pis_ref` bench and installed `pis_bridge` on site `pisbridge`.
* ✅ Configured the webhook target and verified delivery to `PIS Snapshot` (`SENT`, one row); re-freezing the same scope returned the idempotent skip without a duplicate.
* ✅ Confirmed the four PIS Flow Tools and `production-rundown` Flow Skill are registered.
* ✅ Successful production-analyst rundown demonstrated live/provisional and frozen/confirmed disclosure.
* ✅ Configured the PIS webhook to the comp_demo `frontend` site, delivered pending row #40, and verified one matching snapshot and a healthy webhook monitor (exit 0).

### Acceptance Criteria
* **1A:** health `200`; unauthenticated API `401`; authenticated `200`; isolated live scripts pass; shift-close freezes the expected `SHIFT` window and queues a `PENDING` delivery when webhook delivery is disabled; structured logs present; tests green.
* **1B:** Webhook delivery, idempotent snapshot storage, Flow Tools/Skill registration, and production-analyst live/frozen disclosure are verified.

### Windowed key-scope baseline behavior (2026-12-28)
An explicit window now constrains APS baselines for key scopes such as `resource_id`. Live verification for `LINE-1`: with the shift window, 4 variance rows / planned quantity 400; without a window, 12 rows / planned quantity 1200.

---

## 2. SPC & Data-Consistency Rules (first slice complete)

### Objectives
* Maintain and extend the advisory data-consistency and SPC/control-limit rules inside `pis/intelligence/` without breaking the 3-layer DAG (`pis/tests/test_layering.py`) or recomputing MES-owned OEE math.

### Completed first slice
* **Data consistency:** advisory findings cover impossible quantities, out-of-range MES OEE, out-of-window timestamps, missing APS baselines, and unknown/inactive shifts.
* **SPC:** deterministic threshold/control-limit, run, trend, 2-of-3 beyond 2-sigma, and 4-of-5 beyond 1-sigma flags are emitted with `spc_series` sample size and control-limit context.
  * Uses deterministic defaults (`k=3`, run length 8, trend length 6); no operational tuning config has been added.
* **Summary/freeze wiring:** flags are included in live summaries and new snapshot `summary_data`; frozen rows are not backfilled, and MES remains the sole owner of OEE.
* **Tests/layering:** focused consistency/SPC wiring and layering tests cover these contracts.

Future work: additional SPC rules/policy beyond the implemented zone rules and operational review of advisory findings.

### Acceptance Criteria
* Consistency warnings and SPC flags appear cleanly in API summary payloads while leaving MES as the sole owner of the OEE formula.
* All unit tests and AST layering checks pass.

---

## 3. Frappe Flow & Operator Loop Hardening

### Objectives
* Validate prompt-driven rundowns in `pis_bridge` under realistic shift-close, live, and disconnected conditions.

### Action Items
* ✅ **Freshness & Provisional Data Checks**
  * Exercise `pis_schedule_variance`, `pis_oee_reference`, `pis_downtime`, and `pis_frozen_snapshots` against both live (`is_frozen: false`) and closed (`is_frozen: true`) windows.
  * Confirm the production-analyst prompt always cites `calculated_at` / `as of` and never presents stale or `FAILED` webhook deliveries as confirmed.
* **MES Reporter Reliability**
  * Validate `mes/tools/pis_oee_reporter.py` fraction-to-percent conversion (`×100`) and content-hashed `event_id` deduplication over multi-shift runs.
  * Keep unrelated changes out of the nested `mes/` repo; it is clean at `032e627`.

### Acceptance Criteria
* ✅ Frappe Flow accurately distinguishes provisional live figures from confirmed frozen snapshots and surfaces ERPNext work-order context cleanly.

---

## 4. Operational Sustainment & Future R&D Scaling

### Objectives
* Keep the shared PostgreSQL persistence layer durable and prepare clean ingestion paths for future PLC/edge simulators.

### Action Items
* **Database Backup & Restore Drills** ✅ **verified (2026-12-23)**
  * Schedule regular `pg_dump` backups for the shared `aps`, `factory`, and `pis` schemas using the commands documented in `pis/README.md`.
  * ✅ Restored a live `pg_dump -Fc` backup into a disposable `--network none` PostgreSQL container and verified all 19 `aps`/`factory`/`pis` tables, row counts and content hashes matched. (The `apache/age` throwaway image also lists its built-in `age` extension; expected image artifact.)
* **Webhook & Log Monitoring**
  * Periodically inspect `pis.erpnext_webhooks` for stuck `PENDING` or `FAILED` rows and validate retry behavior.
  * Retain structured JSON request logs for tracing `event_id` flows across outages and delayed replays.
* **Edge / PLC Adapter** — implemented and contract-tested (2026-12-28); live ingestion deferred
  * Reference adapter: `pis/scripts/edge_adapter.py` — validates JSON/JSONL records, normalizes timestamps to explicit UTC, derives deterministic content-hash `event_id`s, batches up to 1000 events, and posts only to `POST /api/v1/events` (optional bearer auth; never direct DB writes).
  * Contract tests and dry-run checks cover deterministic IDs, UTC enforcement, batch bounds, request shape, and JSON/JSONL loading; no real `POST /api/v1/events` has been performed. See `pis/README.md` "Edge / PLC adapter onboarding".

### Acceptance Criteria
* ✅ A documented backup/restore test succeeds cleanly on a disposable instance (2026-12-23).
* All current and future data producers use the same HTTP contract and timestamp rules.
* ✅ A reference edge/PLC adapter, contract tests, and dry-run demonstrate the HTTP-only contract with deterministic IDs and UTC timestamps. A real ingestion request remains deferred.

### Deferred, non-blocking follow-ups
* Run the opt-in live PIS E2E suite (`PIS_E2E=1`); it has not yet been run.
* Additional SPC rules/policy beyond the implemented zone rules, duplicate demo fixture cleanup, and full `erpsim` factory simulation are future work, not blockers.

---

## Recommended Execution Order

1. ✅ **Step 1A — PIS-only live verification & `shift_close.py` scheduling** (no erpsim)
2. ✅ **Data-Consistency Rules** in `pis/intelligence/` + unit tests
3. ✅ **SPC / Control-Limit Rules** + summary/snapshot integration
4. ✅ **Frappe Flow Agent Hardening & Multi-Shift Reporter Checks**
5. ✅ **Backup/Restore Drill** (2026-12-23)
6. **Future — live edge/PLC ingestion, additional SPC rules/policy, fixture cleanup, and full `erpsim` simulation** (non-blocking)
