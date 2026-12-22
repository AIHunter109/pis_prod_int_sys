#!/usr/bin/env bash
# PIS HTTP end-to-end smoke test against the running stack.
#
# Requires: pis stack up, docker + curl.
# Env overrides:
#   PIS_API_URL        default http://localhost:8001/api/v1
#   PIS_API_TOKEN      optional  sent as Authorization: Bearer <token>
#   PSQL_CONTAINER     default pis-postgres
#   POSTGRES_USER      default postgresUser (psql inside container)
#   POSTGRES_DB        default postgresDB
#   E2E_DATE           default 2026-12-17 (YYYY-MM-DD; isolates IDs by date)
#   E2E_EMIT_WEBHOOK   default false (set true only if you intend to push to
#                      whatever ERPNEXT_WEBHOOK_URL the backend is configured with)
#   PYTHON             default python3
set -euo pipefail

API="${PIS_API_URL:-http://localhost:8001/api/v1}"
PIS_API_TOKEN="${PIS_API_TOKEN:-}"
E2E_DATE="${E2E_DATE:-2026-12-17}"
EMIT_WEBHOOK="${E2E_EMIT_WEBHOOK:-false}"
PYTHON_BIN="${PYTHON:-python3}"
PG_USER="${POSTGRES_USER:-postgresUser}"
PG_DB="${POSTGRES_DB:-postgresDB}"
PSQL=(docker exec -i "${PSQL_CONTAINER:-pis-postgres}" psql -U "$PG_USER" -d "$PG_DB" -v ON_ERROR_STOP=1 -tA)

api_curl() {
  if [[ -n "$PIS_API_TOKEN" ]]; then
    curl -fsS -H "Authorization: Bearer ${PIS_API_TOKEN}" "$@"
  else
    curl -fsS "$@"
  fi
}

case "$E2E_DATE" in
  [0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]) ;;
  *) echo "E2E_DATE must be YYYY-MM-DD" >&2; exit 2 ;;
esac

case "$EMIT_WEBHOOK" in
  true|false) ;;
  *) echo "E2E_EMIT_WEBHOOK must be true or false" >&2; exit 2 ;;
esac

COMPACT="${E2E_DATE//-/}"
WO_ID="MFG-WO-E2E-${COMPACT}"
OP10="OP-E2E-${COMPACT}-10"
OP20="OP-E2E-${COMPACT}-20"
RUN_ID="9${COMPACT}"
AUX_RES="SMOKE-AUX-${COMPACT}"
SCOPE_ID="DAY-${E2E_DATE}"
WINDOW_START="${E2E_DATE}T06:00:00Z"
WINDOW_END="${E2E_DATE}T14:00:00Z"

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

echo "== 1. seed APS plan data (${WO_ID}) =="
"${PSQL[@]}" <<SQL
INSERT INTO aps.resources (id, name) VALUES ('LINE-1', 'Line 1') ON CONFLICT DO NOTHING;
INSERT INTO aps.work_orders (id, target_item_id, quantity_to_make, due_date, status)
VALUES ('${WO_ID}', 'ITEM-E2E', 100, '${E2E_DATE} 23:59:00', 'Scheduled') ON CONFLICT DO NOTHING;
INSERT INTO aps.operations (id, work_order_id, sequence_number, duration_minutes, assigned_resource_id, status) VALUES
 ('${OP10}', '${WO_ID}', 10, 60, 'LINE-1', 'Scheduled'),
 ('${OP20}', '${WO_ID}', 20, 45, 'LINE-1', 'Scheduled') ON CONFLICT DO NOTHING;
INSERT INTO aps.scheduling_runs (id, run_status, started_at, completed_at)
VALUES (${RUN_ID}, 'Success', '${E2E_DATE} 05:00:00', '${E2E_DATE} 05:05:00') ON CONFLICT DO NOTHING;
INSERT INTO aps.scheduled_tasks (run_id, operation_id, optimized_start_minute, optimized_end_minute, scheduled_start_time, scheduled_end_time) VALUES
 (${RUN_ID}, '${OP10}', 0, 60, '${E2E_DATE} 06:00:00', '${E2E_DATE} 07:00:00'),
 (${RUN_ID}, '${OP20}', 60, 105, '${E2E_DATE} 07:00:00', '${E2E_DATE} 07:45:00')
 ON CONFLICT (run_id, operation_id) DO NOTHING;
SQL
echo "seeded"

echo "== 2. ingest MES/APS event batch =="
cat > "$TMP_DIR/events.json" <<JSON
{"events": [
 {"event_id":"E2E-${COMPACT}-START-10","source_system":"MES","event_type":"JOB_STARTED","work_order_id":"${WO_ID}","operation_id":"${OP10}","resource_id":"LINE-1","occurred_at":"${E2E_DATE}T06:30:00+00:00","window_start":"${WINDOW_START}","window_end":"${WINDOW_END}","shift_id":"A"},
 {"event_id":"E2E-${COMPACT}-COMP-10","source_system":"MES","event_type":"JOB_COMPLETED","work_order_id":"${WO_ID}","operation_id":"${OP10}","resource_id":"LINE-1","payload":{"good_qty":80,"scrap_qty":5},"occurred_at":"${E2E_DATE}T07:45:00+00:00","window_start":"${WINDOW_START}","window_end":"${WINDOW_END}","shift_id":"A"},
 {"event_id":"E2E-${COMPACT}-START-20","source_system":"MES","event_type":"JOB_STARTED","work_order_id":"${WO_ID}","operation_id":"${OP20}","resource_id":"LINE-1","occurred_at":"${E2E_DATE}T07:10:00+00:00","window_start":"${WINDOW_START}","window_end":"${WINDOW_END}","shift_id":"A"},
 {"event_id":"E2E-${COMPACT}-DOWN-1","source_system":"MES","event_type":"DOWNTIME_LOGGED","resource_id":"${AUX_RES}","payload":{"reason":"BREAKDOWN","duration_s":600},"occurred_at":"${E2E_DATE}T06:40:00+00:00","window_start":"${WINDOW_START}","window_end":"${WINDOW_END}","shift_id":"A"},
 {"event_id":"E2E-${COMPACT}-DOWN-2","source_system":"MES","event_type":"DOWNTIME_LOGGED","resource_id":"${AUX_RES}","payload":{"reason":"MATERIAL","duration_s":300},"occurred_at":"${E2E_DATE}T07:20:00+00:00","window_start":"${WINDOW_START}","window_end":"${WINDOW_END}","shift_id":"A"},
 {"event_id":"E2E-${COMPACT}-OEE-1","source_system":"MES","event_type":"OEE_REPORTED","resource_id":"${AUX_RES}","payload":{"oee_pct":82.53,"availability":0.95,"performance":0.9,"quality":0.965,"calculated_at":"${E2E_DATE}T07:50:00+00:00","is_frozen":false},"occurred_at":"${E2E_DATE}T07:50:00+00:00","window_start":"${WINDOW_START}","window_end":"${WINDOW_END}","shift_id":"A"}
]}
JSON
api_curl -X POST "$API/events" -H 'Content-Type: application/json' \
  --data @"$TMP_DIR/events.json" -o "$TMP_DIR/events1.json"
"$PYTHON_BIN" - "$TMP_DIR/events1.json" <<'PY'
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
assert d["accepted"] + d["duplicates"] == 6, d
assert len(d["event_ids"]) == 6, d
print(f"accepted={d['accepted']} duplicates={d['duplicates']}")
PY

echo "== 3. replay the same batch (idempotency) =="
api_curl -X POST "$API/events" -H 'Content-Type: application/json' \
  --data @"$TMP_DIR/events.json" -o "$TMP_DIR/events2.json"
"$PYTHON_BIN" - "$TMP_DIR/events2.json" <<'PY'
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
assert d["accepted"] == 0 and d["duplicates"] == 6, d
print(f"accepted={d['accepted']} duplicates={d['duplicates']}")
PY

echo "== 4. freeze the day window (emit_webhook=${EMIT_WEBHOOK}) =="
cat > "$TMP_DIR/freeze.json" <<JSON
{"scope_type":"WINDOW","scope_id":"${SCOPE_ID}","window_start":"${WINDOW_START}","window_end":"${WINDOW_END}","emit_webhook":${EMIT_WEBHOOK}}
JSON
api_curl -X POST "$API/snapshots/freeze" -H 'Content-Type: application/json' \
  --data @"$TMP_DIR/freeze.json" -o "$TMP_DIR/freeze1.json"
"$PYTHON_BIN" - "$TMP_DIR/freeze1.json" <<'PY'
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
s = d["snapshot"]
assert s["is_finalized"] is True, s
assert s["scope_type"] == "WINDOW", s
assert "snapshot_key" in s, s
print("snapshot_id:", s["id"], "| key:", s["snapshot_key"], "| webhook:", d["webhook"])
PY

echo "== 5. re-freeze same window (same snapshot/webhook idempotent) =="
api_curl -X POST "$API/snapshots/freeze" -H 'Content-Type: application/json' \
  --data @"$TMP_DIR/freeze.json" -o "$TMP_DIR/freeze2.json"
"$PYTHON_BIN" - "$TMP_DIR/freeze1.json" "$TMP_DIR/freeze2.json" <<'PY'
import json, sys
a = json.load(open(sys.argv[1], encoding="utf-8"))
b = json.load(open(sys.argv[2], encoding="utf-8"))
assert a["snapshot"]["id"] == b["snapshot"]["id"], (a, b)
assert a["snapshot"]["snapshot_key"] == b["snapshot"]["snapshot_key"], (a, b)
assert b["snapshot"]["is_finalized"] is True
print("idempotent re-freeze:", b["snapshot"]["snapshot_key"], "| webhook:", b["webhook"])
PY

echo "== 6. live summary: schedule variance for the work order =="
api_curl --get "$API/summary/schedule-variance" \
  --data-urlencode "work_order_id=${WO_ID}" \
  --data-urlencode "window_start=${WINDOW_START}" \
  --data-urlencode "window_end=${WINDOW_END}" -o "$TMP_DIR/variance.json"
"$PYTHON_BIN" - "$TMP_DIR/variance.json" "$OP10" "$OP20" <<'PY'
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
assert d["is_frozen"] is False and d["calculated_at"]
by_op = {r["operation_id"]: r for r in d["variance_rows"]}
op10, op20 = by_op[sys.argv[2]], by_op[sys.argv[3]]
assert op10["status"] == "COMPLETED" and op10["start_delay_mins"] == 30.0 and op10["end_delay_mins"] == 45.0, op10
assert op10["actual_good_qty"] == 80.0 and op10["actual_scrap_qty"] == 5.0 and op10["variance_qty"] == -20.0, op10
assert op20["status"] == "IN_PROGRESS" and op20["start_delay_mins"] == 10.0, op20
assert d["status_counts"] == {"COMPLETED": 1, "IN_PROGRESS": 1}, d["status_counts"]
print("status_counts:", d["status_counts"])
print("variance rows:", [(r["operation_id"], r["status"], r["start_delay_mins"], r["end_delay_mins"]) for r in d["variance_rows"]])
PY

echo "== 7. live summaries: OEE reference + downtime Pareto (isolated resource) =="
api_curl --get "$API/summary/oee-reference" \
  --data-urlencode "resource_id=${AUX_RES}" -o "$TMP_DIR/oee.json"
"$PYTHON_BIN" - "$TMP_DIR/oee.json" <<'PY'
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
assert d["is_frozen"] is False and d["count"] == 1, d
ref = d["references"][0]
assert ref["mes_oee_pct"] == 82.53 and ref["availability"] == 0.95, ref
print("OEE ref:", ref["resource_id"], ref["mes_oee_pct"])
PY
api_curl --get "$API/summary/downtime" \
  --data-urlencode "resource_id=${AUX_RES}" \
  --data-urlencode "window_start=${WINDOW_START}" \
  --data-urlencode "window_end=${WINDOW_END}" -o "$TMP_DIR/downtime.json"
"$PYTHON_BIN" - "$TMP_DIR/downtime.json" <<'PY'
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
assert d["is_frozen"] is False and d["calculated_at"], d
assert [r["reason"] for r in d["reasons"]] == ["BREAKDOWN", "MATERIAL"], d
assert abs(d["reasons"][0]["share_pct"] - 66.7) < 0.1, d
assert abs(d["reasons"][1]["share_pct"] - 33.3) < 0.1, d
print("downtime Pareto:", [(r["reason"], r["share_pct"]) for r in d["reasons"]])
PY

echo "== 8. snapshot list + fetch by key =="
api_curl --get "$API/snapshots" \
  --data-urlencode "scope_type=WINDOW" \
  --data-urlencode "scope_id=${SCOPE_ID}" -o "$TMP_DIR/snapshots.json"
KEY="$("$PYTHON_BIN" - "$TMP_DIR/freeze1.json" "$TMP_DIR/snapshots.json" <<'PY'
import json, sys
f = json.load(open(sys.argv[1], encoding="utf-8"))["snapshot"]
l = json.load(open(sys.argv[2], encoding="utf-8"))
keys = [row["snapshot_key"] for row in l["snapshots"]]
assert f["snapshot_key"] in keys, (f["snapshot_key"], keys)
print(f["snapshot_key"])
PY
)"
ENCODED_KEY="$("$PYTHON_BIN" -c 'import sys, urllib.parse; print(urllib.parse.quote(sys.argv[1], safe=""))' "$KEY")"
api_curl "$API/snapshots/${ENCODED_KEY}" -o "$TMP_DIR/snapshot.json"
"$PYTHON_BIN" - "$TMP_DIR/snapshot.json" "$KEY" <<'PY'
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
assert d["snapshot_key"] == sys.argv[2], d
assert d["is_finalized"] is True
assert float(d["actual_good_qty"]) == 80.0 and float(d["actual_scrap_qty"]) == 5.0, d
summary = d["summary_data"]
if isinstance(summary, str):
    summary = json.loads(summary)
assert summary["status_counts"] == {"COMPLETED": 1, "IN_PROGRESS": 1}, summary
print("fetched snapshot:", d["snapshot_key"])
PY

if [[ "$EMIT_WEBHOOK" == "true" ]]; then
  echo "== 9. webhook delivery row =="
  SNAP_ID="$("$PYTHON_BIN" -c 'import json,sys; print(json.load(open(sys.argv[1]))["snapshot"]["id"])' "$TMP_DIR/freeze1.json")"
  "${PSQL[@]}" -c "SELECT event_id || ' | ' || status || ' | attempts=' || attempt_count FROM pis.erpnext_webhooks WHERE snapshot_id = ${SNAP_ID}"
else
  echo "== 9. webhook delivery skipped (E2E_EMIT_WEBHOOK=false) =="
fi

echo "== E2E HTTP SMOKE DONE =="
