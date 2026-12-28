# PIS Implementation — Status Assessment & Next Actions

**Updated:** 2026-12-23 · **Repo:** `~/Programming/SHRDC_Internship/pis_prod_int_sys`
**Pairs with:** `production_intelligence_system_pis_architecture_implementation_plan.md` (repo root)
**Branch:** `main` (root) + nested `mes/` repo branch `Main`

---

## 1. Current stage (verified against the repo, not from memory)

The architecture doc defines 3 phases. Verdict: **Phases 1 and 2 complete; Phase 3 partially complete.**

### Phase 1 — Repo skeleton, PostgreSQL & core contracts: ✅ Done
| Plan item | Status |
|---|---|
| Repo folders (engine/ingestion/store/api/webhooks) | ✅ Adapted: `pis/` service, 3-layer split — `intelligence/` ≈ `engine/`, `main.py`+`schemas.py` ≈ `api/`, plus `ingestion/`, `store/`, `webhooks/`. DAG enforced by `pis/tests/test_layering.py` (AST: no upward imports, no cycles, no SQL outside `store/`) |
| PostgreSQL + event/summary schemas, explicit timestamps | ✅ `pis/store/schema.sql` + `pis/postgres/init/database_schema_init.sql`; full contract (`event_id`, `occurred_at`, `window_start/end`, `shift_id`, `calculated_at`, `is_frozen`, `emitted_at`); naive datetimes rejected |
| Shared base calendar (shifts, breaks, holidays) | ✅ Canonical `factory.shift_calendar` and `factory.shift_breaks` tables added alongside `aps.factory_holidays`; PIS ingests and validates shift IDs |

### Phase 2 — Immediate API pulls & Frappe Flow @tools: ✅ Done
| Plan item | Status |
|---|---|
| Compact pre-calculated summary endpoints | ✅ All 8 endpoints live + e2e-verified (see Appendix A/B) |
| Frappe Flow `@tool` wrappers | ✅ Live PIS summaries and frozen snapshot tools exist in `pis_bridge` |
| Prompt freshness disclosure (`calculated_at`/`is_frozen`) | ✅ Production-analyst instructions label live data provisional and frozen data confirmed |

### Phase 3 — Webhooks, frozen snapshots & R&D growth: 🔶 PIS side done early
| Plan item | Status |
|---|---|
| Idempotent webhook emitter | ✅ Built + lifecycle-tested (PENDING→FAILED→retry→SENT→never-re-send); see Appendix B |
| ERPNext ingestion of webhooks (Trace B step 3) | ✅ `pis_bridge.receive_snapshot` validates, persists, and idempotently upserts `PIS Snapshot` documents |
| MES→PIS OEE reporting | ✅ `mes/tools/pis_oee_reporter.py` + `pis_mes_net` network wiring (erpsim bench joins) |
| Simulators (out-of-order/disconnect/retry) | ✅ `pis/scripts/e2e_smoke.sh`, `webhook_lifecycle.py`, `replay_simulator.py`, `shift_close.py`; pytest-runnable with `PIS_E2E=1` |
| SPC/consistency rules | ✅ Advisory consistency and SPC flags (threshold/control-limit, run/trend, 2-of-3 beyond 2-sigma, and 4-of-5 beyond 1-sigma) are surfaced in live summaries and new snapshot `summary_data`; `spc_series` carries sample size and limits. |

### Two intentional deviations (documented in the architecture doc)
1. Doc's `engine/` "pure A/P/Q/OEE math" superseded: **MES owns the OEE formula**; PIS stores `mes_oee_pct` as a reference metric and only computes variance/Pareto.
2. Layout is top-level `aps/` + `mes/` + `pis/` (nested mes repo), not `pis-rnd/src/pis/`.

### Commits already on the branch
Root repo (`feat/pis-intelligence-service`):
- `deacff5` fix(db): database_schema_init.sql plain SQL + shift_id
- `d51c928` chore(pis): ignore bytecode
- `67b8b51` feat(pis): production intelligence backend service
- `bf59a97` feat(compose): pis-backend on shared pis_mes_net
- `e3a50bc` docs(pis): README
- `e802aa5` refactor(pis): three-layer architecture + enforced DAG

Nested `mes/` repo (`Main`): `4d4a374` feat(tools): OEE relay to PIS + pis_mes_net join.
(Note: `mes/` has a pre-existing uncommitted deletion of an architecture-doc copy — leave untouched.)

---

## 2. Action plan (workstreams, with acceptance criteria)

### Workstream B — ERPNext webhook receiver  ✅ **done** (2026-12-18)
The missing Trace B endpoint; unblocks the visible "everything is a prompt away" demo.
1. ~~In `mes/` (nested repo): whitelisted receiver, e.g. `pis_bridge.api.receive_snapshot`~~ → built as the `pis_bridge` app (`mes/repos/pis_bridge`): whitelisted `receive_snapshot`, `X-Event-Id` vs body `event_id` validation, `PIS Snapshot` DocType, idempotent upsert on unique `event_id` with a race fallback. PIS side gained `ERPNEXT_WEBHOOK_TOKEN` → `Authorization: token <key>:<secret>`.
2. ~~Point `ERPNEXT_WEBHOOK_URL` at it~~ → verified against a throwaway `frappe/erpnext:v16.54.0` mini-stack (mariadb + redis + bench, no simulator) on `pis_mes_net`: freeze → webhook SENT → one `PIS Snapshot` row with correct numbers (naive-UTC timestamps, quantities, `mes_oee_pct` 82.53) → re-freeze and manual replay produce zero duplicates → wrong topic/header mismatch rejected (417), unauthenticated 403 → second scope delivers independently. 16/16 e2e checks.

**Accept:** ~~replayed webhook creates zero duplicates; frozen snapshot visible in ERPNext DB; delivery log shows SENT.~~ All met.

Commits: `mes@Main` *feat(pis-bridge): add inbound webhook receiver for finalized PIS snapshots*; root `84019dc` *feat(webhooks): optional ERPNext API token for snapshot deliveries*. Throwaway bench torn down afterwards.

### Workstream C — Frappe Flow @tools (Phase 2 proper) ✅ **done**
3. Build 3–4 `@tool` wrappers in the ERPNext custom app layer:
   - live pulls: `GET /api/v1/summary/schedule-variance`, `/summary/oee-reference`, `/summary/downtime`
   - frozen read: from the receiver's DocType via direct ERPNext DB (no PIS dependency at read time)
4. Prompt/config rules per doc §3: every rundown cites `calculated_at`/`as of`; `is_frozen: false` marked provisional; never present stale/FAILED deliveries as confirmed.

**Accept:** ✅ Met. The ERPNext app exposes PIS live/frozen tools, and the production-analyst agent prompt joins ERPNext work-order context with PIS numbers and freshness flags.

### Workstream A — Shared factory calendar (close Phase 1) ✅ **done** (2026-12-21)
5. Canonical calendar: extend Postgres with `factory.shift_calendar` (shift_id, name, start/end, breaks) alongside `aps.factory_holidays`; seed via `postgres/init/`.
6. APS reads it for planning hours; MES/reporter stamp correct `shift_id`; PIS validates `shift_id` on ingest and buckets SHIFT-scope summaries from it.

**Accept:** ✅ Met after 35 PIS tests and 23 APS calendar/scheduling tests passed. APS and MES/PIS use the shared shift calendar, and unknown PIS shift IDs are rejected.

### Workstream D — Simulators & resilience (Phase 3) ✅ **done** (2026-12-21)
7. ~~Promote Appendix A/B scripts into the repo (`pis/tests/e2e/` or `pis/scripts/`), wired to CI-ish `pytest`-runnable checks.~~ → `pis/scripts/{e2e_smoke.sh,webhook_lifecycle.py}` + opt-in `PIS_E2E=1` pytest wrappers.
8. ~~Disconnect/out-of-order replay simulator: reuse reporter's content-hashed `event_id`; fire shuffled + duplicated batches; assert store invariants.~~ → `pis/scripts/replay_simulator.py`.
9. ~~Shift-close automation: scheduler (cron/automation) calling `POST /api/v1/snapshots/freeze` with `emit_webhook=true` at shift boundaries using Workstream A's calendar.~~ → `pis/scripts/shift_close.py` + cron example in README.

### Workstream E — Hygiene (parallel, cheap) ✅ **done** (2026-12-22)
10. ~~Update `production_intelligence_system_pis_architecture_implementation_plan.md`: actual layout, MES-owns-OEE decision, tick off completed items.~~ → Architecture doc reconciled with actual `aps/` + `mes/` + `pis/` layout, MES-owns-OEE decision, phased status and intentional deviations.
11. ~~API auth for PIS (currently open on internal network — add shared token before anything production-ish); structured logging; volume backup note.~~ → Optional `PIS_API_TOKEN` Bearer auth on `/api/v1/*` (health exempt), client updates (MES reporter and scripts; Flow tools already supported), JSON structured logging + request logs, PostgreSQL backup/restore notes in `pis/README.md`. Dev-stack auth smoke check verified: health `200`, missing token `401`, valid Bearer token `200`; live `comp_demo` was not restarted.

**Status:** Workstreams A–E and the first Phase 3 consistency/SPC slice are complete. PIS tests pass (`165 passed, 4 skipped`); the opt-in live E2E suite (`PIS_E2E=1`) has not been run. The non-`comp_demo` `pisbridge` bench accepted a finalized snapshot; re-freeze was idempotent with one ERPNext row, and `comp_demo` accepted the pending `SHIFT:A` snapshot through the configured webhook.

### Step 4 hardening and live verification (updated 2026-12-28)
- Added Flow guidance to report non-empty `consistency_flags` and `spc_flags` as advisory findings, using matching `spc_series` limits when explaining SPC.
- Confirmed the four PIS Flow Tools and `production-rundown` Flow Skill are registered on `pisbridge`. The production-analyst rundown on `comp_demo` demonstrated live/provisional and frozen/confirmed disclosure; Step 1B Flow Agent verification is complete.
- The `comp_demo` webhook is configured through the `frontend` site. PIS webhook row `#40` for `SHIFT:A:2026-12-21` was delivered (`SENT`, attempt 1), one matching ERPNext `PIS Snapshot` row exists, and `check_webhooks.py --json` reports healthy with exit code 0.

### Windowed key-scope baseline verification (2026-12-28)
- Fixed key-scope summaries to apply an explicitly supplied time window to APS baseline selection.
- Live verification: windowed `LINE-1` returns 4 rows / planned quantity 400; the same resource query without a window returns 12 rows / planned quantity 1200.

### Edge/PLC adapter contract and dry-run verification (2026-12-28)
- Added `pis/scripts/edge_adapter.py`, a standard-library reference adapter that validates JSON/JSONL edge records, normalizes timestamps to explicit UTC, derives deterministic content-hash `event_id` values when absent, chunks batches to 1000, and posts only to `POST /api/v1/events` with optional bearer auth.
- Contract tests and dry-run checks cover deterministic IDs, UTC enforcement, batch bounds, request shape, and JSON/JSONL loading; the adapter never writes to PostgreSQL directly. No real `POST /api/v1/events` has been performed yet; live ingestion is deferred, not a blocker.

### SPC zone-rule slice (2026-12-28)
- Added advisory `SPC_TWO_OF_THREE_HIGH/LOW` (at least 2 of 3 points beyond ±2 sigma) and `SPC_FOUR_OF_FIVE_HIGH/LOW` (at least 4 of 5 beyond ±1 sigma). The rules use the series center/sample sigma and appear in live summaries and newly frozen `summary_data`.
- SPC policy continues to use deterministic defaults; no runtime tuning configuration was added. Focused summary/snapshot tests and byte-identical refreeze coverage pass.

### Deferred, non-blocking follow-ups
- Run the opt-in live E2E suite with `PIS_E2E=1` when a suitable target is available.
- Consider additional SPC rules/policy beyond the implemented zone rules, duplicate demo fixture cleanup, and a full `erpsim` factory simulation when needed; these are not blockers for the verified PIS workflow.

### Step 5C backup/restore drill (2026-12-23)
- Took a `pg_dump -Fc` logical backup of the live `pis-postgres` database and restored it with `pg_restore --no-owner --no-privileges --exit-on-error` into a disposable `apache/age:release_PG15_1.6.0` container started with `--network none`.
- Verified all 19 `aps`/`factory`/`pis` tables, row counts (e.g. `production_events=44`, `intelligence_snapshots=10`, `erpnext_webhooks=8`, `schedule_baselines=12`, `shift_calendar=3`, `work_orders=6`) and MD5 content hashes matched the source database.
- The only diff was an extra `extension=age` reported by the throwaway `apache/age` image; it is an image artifact, not a restore mismatch. PIS health stayed `200` and `comp_demo` was not touched.

---

## 3. Resume commands (after reboot)

```bash
cd ~/Programming/SHRDC_Internship/pis_prod_int_sys
git log --oneline -6                      # confirm recent PIS commits
git -C mes log --oneline -1               # confirm 032e627

# Create a repository-local PIS test venv if needed:
python3 -m venv pis/.venv
pis/.venv/bin/pip install -r pis/requirements.txt -r pis/requirements-dev.txt
cd pis && .venv/bin/python -m pytest tests/ -q   # expect 165 passed, 4 skipped

# Bring the stack up (backend :8001, postgres :5432):
docker compose -f pis/compose.yaml up -d --build
curl -s http://localhost:8001/api/v1/health   # {"status":"ok","database":"ok"}
```

Key facts to remember:
- Shared network name is **`pis_mes_net`** (fixed, not project-prefixed) — start `pis/` or `aps/` stack before the erpsim bench.
- Credentials fallback: `postgresUser` / `postgresPass` / `postgresDB` (also in `aps/.env`).
- PIS port mapping: host **8001** → container 8000. `ERPNEXT_WEBHOOK_URL` empty = emission disabled (deliveries queue PENDING).
- URL query gotcha: `+` means space — send offsets as `Z` or `%2B`.
- Be deliberate with the live `comp_demo` stack (ERPNext + mes_oee on port 8000): modify only what is agreed and avoid unnecessary restarts.
- MES `get_oee` returns fractions; PIS `mes_oee_pct` is percent (reporter converts ×100).

---

## Appendix A — HTTP e2e smoke script (recreate as `pis/scripts/e2e_smoke.sh`)

Prereqs: stack up (Section 3), venv at `/tmp/opencode/pis-venv`. Run with `bash`.
Note: dates are hardcoded to 2026-12-17 — update when reusing later.

```bash
#!/usr/bin/env bash
# PIS end-to-end smoke test against the running stack (localhost:8001 / pis-postgres:5432).
set -euo pipefail
PSQL="docker exec -i pis-postgres psql -U postgresUser -d postgresDB -v ON_ERROR_STOP=1 -tA"
API=http://localhost:8001/api/v1

echo "== 1. seed APS plan data (run 9001, WO with 2 operations on LINE-1) =="
$PSQL <<'SQL'
INSERT INTO aps.resources (id, name) VALUES ('LINE-1','Line 1') ON CONFLICT DO NOTHING;
INSERT INTO aps.work_orders (id, target_item_id, quantity_to_make, due_date, status)
VALUES ('MFG-WO-E2E-00001','ITEM-E2E',100,'2026-12-18 00:00:00','Scheduled') ON CONFLICT DO NOTHING;
INSERT INTO aps.operations (id, work_order_id, sequence_number, duration_minutes, assigned_resource_id, status) VALUES
 ('OP-E2E-10','MFG-WO-E2E-00001',10,60,'LINE-1','Scheduled'),
 ('OP-E2E-20','MFG-WO-E2E-00001',20,45,'LINE-1','Scheduled') ON CONFLICT DO NOTHING;
INSERT INTO aps.scheduling_runs (id, run_status, started_at, completed_at)
VALUES (9001,'Success','2026-12-17 05:00:00','2026-12-17 05:05:00') ON CONFLICT DO NOTHING;
INSERT INTO aps.scheduled_tasks (run_id, operation_id, optimized_start_minute, optimized_end_minute, scheduled_start_time, scheduled_end_time) VALUES
 (9001,'OP-E2E-10',0,60,'2026-12-17 06:00:00','2026-12-17 07:00:00'),
 (9001,'OP-E2E-20',60,105,'2026-12-17 07:00:00','2026-12-17 07:45:00')
 ON CONFLICT (run_id, operation_id) DO NOTHING;
SQL
echo "seeded"

echo "== 2. ingest MES/APS event batch =="
cat > /tmp/opencode/e2e_events.json <<'JSON'
{"events": [
 {"event_id":"E2E-START-10","source_system":"MES","event_type":"JOB_STARTED","work_order_id":"MFG-WO-E2E-00001","operation_id":"OP-E2E-10","resource_id":"LINE-1","occurred_at":"2026-12-17T06:30:00+00:00","window_start":"2026-12-17T06:00:00Z","window_end":"2026-12-17T14:00:00Z","shift_id":"A"},
 {"event_id":"E2E-COMP-10","source_system":"MES","event_type":"JOB_COMPLETED","work_order_id":"MFG-WO-E2E-00001","operation_id":"OP-E2E-10","resource_id":"LINE-1","payload":{"good_qty":80,"scrap_qty":5},"occurred_at":"2026-12-17T07:45:00+00:00","window_start":"2026-12-17T06:00:00Z","window_end":"2026-12-17T14:00:00Z","shift_id":"A"},
 {"event_id":"E2E-START-20","source_system":"MES","event_type":"JOB_STARTED","work_order_id":"MFG-WO-E2E-00001","operation_id":"OP-E2E-20","resource_id":"LINE-1","occurred_at":"2026-12-17T07:10:00+00:00","window_start":"2026-12-17T06:00:00Z","window_end":"2026-12-17T14:00:00Z","shift_id":"A"},
 {"event_id":"E2E-DOWN-1","source_system":"MES","event_type":"DOWNTIME_LOGGED","resource_id":"LINE-1","payload":{"reason":"BREAKDOWN","duration_s":600},"occurred_at":"2026-12-17T06:40:00+00:00","window_start":"2026-12-17T06:00:00Z","window_end":"2026-12-17T14:00:00Z","shift_id":"A"},
 {"event_id":"E2E-DOWN-2","source_system":"MES","event_type":"DOWNTIME_LOGGED","resource_id":"LINE-1","payload":{"reason":"MATERIAL","duration_s":300},"occurred_at":"2026-12-17T07:20:00+00:00","window_start":"2026-12-17T06:00:00Z","window_end":"2026-12-17T14:00:00Z","shift_id":"A"},
 {"event_id":"E2E-OEE-1","source_system":"MES","event_type":"OEE_REPORTED","resource_id":"LINE-1","payload":{"oee_pct":82.53,"availability":0.95,"performance":0.9,"quality":0.965,"calculated_at":"2026-12-17T07:50:00+00:00","is_frozen":false},"occurred_at":"2026-12-17T07:50:00+00:00","window_start":"2026-12-17T06:00:00Z","window_end":"2026-12-17T14:00:00Z","shift_id":"A"}
]}
JSON
curl -sS -X POST "$API/events" -H 'Content-Type: application/json' --data @/tmp/opencode/e2e_events.json; echo

echo "== 3. replay the same batch (idempotency) =="
curl -sS -X POST "$API/events" -H 'Content-Type: application/json' --data @/tmp/opencode/e2e_events.json; echo

echo "== 4. freeze the day window (no webhook URL configured -> PENDING) =="
curl -sS -X POST "$API/snapshots/freeze" -H 'Content-Type: application/json' -d '{
  "scope_type":"WINDOW","scope_id":"DAY-2026-12-17",
  "window_start":"2026-12-17T06:00:00Z","window_end":"2026-12-17T14:00:00Z",
  "emit_webhook":true}' | /tmp/opencode/pis-venv/bin/python -m json.tool; echo

echo "== 5. re-freeze same window (same snapshot_key, webhook stays idempotent) =="
curl -sS -X POST "$API/snapshots/freeze" -H 'Content-Type: application/json' -d '{
  "scope_type":"WINDOW","scope_id":"DAY-2026-12-17",
  "window_start":"2026-12-17T06:00:00Z","window_end":"2026-12-17T14:00:00Z",
  "emit_webhook":true}' | /tmp/opencode/pis-venv/bin/python -c "import json,sys; d=json.load(sys.stdin); print('snapshot_id:', d['snapshot']['id'], '| key:', d['snapshot']['snapshot_key'], '| webhook:', d['webhook'])"

echo "== 6. live summary: schedule variance for the work order =="
curl -sS "$API/summary/schedule-variance?work_order_id=MFG-WO-E2E-00001&window_start=2026-12-17T06:00:00%2B00:00&window_end=2026-12-17T14:00:00Z" \
 | /tmp/opencode/pis-venv/bin/python -c "
import json,sys
d = json.load(sys.stdin)
print('status_counts:', d['status_counts'])
for r in d['variance_rows']:
    print(f\"  {r['operation_id']}: {r['status']} start_delay={r['start_delay_mins']} end_delay={r['end_delay_mins']} variance_qty={r['variance_qty']}\")
print('mes_oee_references:', [(x['resource_id'], x['mes_oee_pct']) for x in d['mes_oee_references']])"

echo "== 7. summary: OEE reference + downtime Pareto =="
curl -sS "$API/summary/oee-reference?resource_id=LINE-1"; echo
curl -sS "$API/summary/downtime?resource_id=LINE-1"; echo

echo "== 8. snapshot list + fetch by key =="
curl -sS "$API/snapshots?scope_type=WINDOW" | /tmp/opencode/pis-venv/bin/python -c "import json,sys; d=json.load(sys.stdin); print('count:', d['count']); [print(' ', s['snapshot_key'], '| finalized:', s['is_finalized'], '| oee:', s['mes_oee_pct']) for s in d['snapshots']]"
KEY=$($PSQL -c "SELECT snapshot_key FROM pis.intelligence_snapshots LIMIT 1")
curl -sS "$API/snapshots/$KEY" | /tmp/opencode/pis-venv/bin/python -c "
import json,sys
d = json.load(sys.stdin)
print('fetched:', d['snapshot_key'], '| planned:', d['planned_qty'], '| good:', d['actual_good_qty'], '| scrap:', d['actual_scrap_qty'], '| var_qty:', d['schedule_variance_qty'], '| var_mins:', d['schedule_variance_mins'], '| mes_oee_pct:', d['mes_oee_pct'])
print('summary_data keys:', sorted(d['summary_data']))"

echo "== 9. webhook delivery log (PENDING, no URL configured) =="
$PSQL -c "SELECT event_id, status, attempt_count FROM pis.erpnext_webhooks"

echo "== E2E HTTP SMOKE DONE =="
```

Expected on a clean DB: step 2 `accepted:6, duplicates:0`; step 3 `accepted:0, duplicates:6`;
step 5 same `snapshot_id`/key, webhook PENDING; step 6 `OP-E2E-10 COMPLETED start_delay=30.0 end_delay=45.0`,
`OP-E2E-20 IN_PROGRESS start_delay=10.0`; step 7 OEE `82.53`, Pareto BREAKDOWN 66.7% / MATERIAL 33.3%.

## Appendix B — Webhook lifecycle script (recreate as `pis/scripts/webhook_lifecycle.py`)

Runs on the host against the live `pis-postgres` (port 5432 exposed) with a local HTTP sink
standing in for ERPNext. Requires: stack up, Appendix A run first (a snapshot must exist),
venv at `/tmp/opencode/pis-venv`. Run: `PIS_DIR=$PWD/pis /tmp/opencode/pis-venv/bin/python webhook_lifecycle.py`.
Mutates the webhook row to SENT — re-run Appendix A after a fresh `TRUNCATE pis.*` to reset.

```python
"""Webhook lifecycle e2e: FAILED -> retry via retry_failed -> SENT -> idempotent skip."""
import http.server
import json
import os
import sys
import threading

PIS_DIR = os.environ["PIS_DIR"]
sys.path.insert(0, PIS_DIR)

os.environ.update(
    POSTGRES_HOST="localhost",
    POSTGRES_USER="postgresUser",
    POSTGRES_PASSWORD="postgresPass",
    POSTGRES_DB="postgresDB",
)

from config import Settings  # noqa: E402
from intelligence.snapshots.service import get_snapshot  # noqa: E402
from store.db import Database  # noqa: E402
from webhooks.erpnext import emit_snapshot_webhook, retry_failed  # noqa: E402

received: list[tuple[str | None, dict]] = []


class Sink(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        received.append((self.headers.get("X-Event-Id"), json.loads(body)))
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"ok":true}')

    def log_message(self, *args):
        pass


def check(name: str, condition: bool, detail: str = "") -> None:
    print(("PASS" if condition else "FAIL"), name, detail)
    if not condition:
        raise SystemExit(1)


def main() -> None:
    db = Database(Settings())

    with db.cursor() as cur:
        cur.execute("SELECT snapshot_key FROM pis.intelligence_snapshots ORDER BY id LIMIT 1")
        key = cur.fetchone()["snapshot_key"]
    snapshot = get_snapshot(db, key)
    check("snapshot exists", snapshot is not None, key)

    # Phase A: unreachable target -> FAILED, attempt 1
    dead = Settings(erpnext_webhook_url="http://127.0.0.1:9/hook")
    report = emit_snapshot_webhook(db, snapshot, settings=dead)
    check("unreachable -> FAILED", report["status"] == "FAILED" and report["attempts"] == 1, str(report))

    # Phase B: local sink up -> retry_failed delivers
    sink = http.server.ThreadingHTTPServer(("127.0.0.1", 18080), Sink)
    threading.Thread(target=sink.serve_forever, daemon=True).start()
    live = Settings(erpnext_webhook_url="http://127.0.0.1:18080/hook")
    reports = retry_failed(db, settings=live)
    check("retry_failed delivered", len(reports) == 1 and reports[0]["status"] == "SENT", str(reports))
    check("sink got the event", len(received) == 1 and received[0][0] == report["event_id"],
          str([r[0] for r in received]))
    payload = received[0][1]
    check("payload topic/snapshot", payload["topic"] == "SNAPSHOT_FINALIZED"
          and payload["snapshot"]["snapshot_key"] == key
          and payload["snapshot"]["mes_oee_pct"] == 82.53)

    # Phase C: re-emit an already SENT delivery -> idempotent skip, no second POST
    again = emit_snapshot_webhook(db, snapshot, settings=live)
    check("SENT never re-sent", again["emitted"] is False and again["status"] == "SENT"
          and "already delivered" in again.get("reason", ""), str(again))
    check("still exactly one POST", len(received) == 1)

    with db.cursor() as cur:
        cur.execute("SELECT status, attempt_count, delivered_at IS NOT NULL AS delivered "
                    "FROM pis.erpnext_webhooks")
        row = cur.fetchone()
    check("db row SENT/2/delivered", row["status"] == "SENT" and row["attempt_count"] == 2
          and row["delivered"], str(dict(row)))

    sink.shutdown()
    print("WEBHOOK LIFECYCLE E2E DONE")


if __name__ == "__main__":
    main()
```
