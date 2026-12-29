# PIS — Production Intelligence System

PIS turns the repo's three systems into one feedback loop: **APS** plans,
**MES** executes (and owns the OEE formula), **PIS** correlates the two.

PIS deliberately does **not** recompute OEE. MES reports it; PIS stores the
report as a reference metric (`mes_oee_pct`) next to schedule-vs-actual
variance, freezes window/shift snapshots, serves summaries to Frappe Flow
`@tools`, and pushes finalized snapshots to ERPNext over idempotent webhooks.

## Run

```bash
# from this directory (postgres + backend):
docker compose up -d --build          # backend on http://localhost:8001

# or as part of the APS stack (compose `include`, needs Compose >= 2.20):
docker compose -f ../aps/docker-compose.yaml up -d
```

The shared network `pis_mes_net` has a fixed name, so the MES simulator
(`../mes/sim/docker-compose.yml`) joins it too and its bench reaches
`http://pis-backend:8000` by container name. Start this stack (or
`docker network create pis_mes_net`) before the simulator.

Configuration: see `.env.example` (`POSTGRES_*`, `ERPNEXT_WEBHOOK_URL`, ...).
On every start the backend applies `store/schema.sql` idempotently — existing
data is never touched. `postgres/init/` seeds a fresh volume with the full
APS + PIS schema.

## What it stores

| Table | Purpose |
| --- | --- |
| `pis.production_events` | Idempotent event log (`event_id` unique). MES `OEE_REPORTED`, job start/complete, downtime. Explicit timestamps: `occurred_at`, `window_start`/`window_end`, `shift_id`. |
| `pis.schedule_baselines` | Cached APS plan, captured on demand at freeze time. Rows are kept per APS run (`UNIQUE (aps_run_id, operation_id)`, so re-capturing a run is a no-op), but reads dedupe to the **latest successful run per operation** — variance never double-counts an operation that appears in more than one run. |
| `pis.intelligence_snapshots` | Frozen variance snapshots per scope+window (`snapshot_key` unique), `mes_oee_pct` reference, `is_finalized` freeze flag. |
| `pis.erpnext_webhooks` | Outbound delivery log: deterministic `event_id`, PENDING/SENT/FAILED, attempt tracking. |
| `factory.shift_calendar` | Canonical shared shift definitions: shift ID, name, ISO weekday schedule, UTC start/end times, and active state. |
| `factory.shift_breaks` | Shared shift break definitions associated with `factory.shift_calendar` for planning blackouts and shift windows. |

## API (all timestamps are explicit UTC ISO-8601)

| Method & path | What it does |
| --- | --- |
| `GET /api/v1/health` | Liveness + database reachability. |
| `POST /api/v1/events` | Batch-ingest events (max 1000). Dedup by `event_id`; replays are counted, never double-stored. |
| `POST /api/v1/snapshots/freeze` | Freeze one scope (`WORK_ORDER`/`OPERATION`/`RESOURCE`/`SHIFT`/`WINDOW`) over a window: captures APS baselines, computes variance, stores the MES OEE reference, sets `is_finalized`, optionally emits the webhook. Re-freezing the same scope+window updates the same snapshot; a delivered webhook is never re-sent. |
| `GET /api/v1/snapshots` | List frozen snapshots (filter `scope_type`, `scope_id`, `is_finalized`, `limit`). |
| `GET /api/v1/snapshots/{snapshot_key}` | One frozen snapshot with its full `summary_data`. |
| `GET /api/v1/schedule/current` | **Live** view of the latest successful APS schedule — one deterministic run (`max(created_at) DESC, id DESC` among `run_status='Success'`; failed/in-progress runs excluded). Filters: `work_order_id`, `operation_id`, `resource_id`, `shift_id` (all optional). Returns `run_id`, `as_of`, `run_started_at`/`run_completed_at`, per-task plan rows (`work_order_id`, `operation_id`, `resource_id`, `sequence_number`, `duration_minutes`, `scheduled_start`/`scheduled_end`, `planned_qty`, `status`) and `caveats` (e.g. `aps.materials` empty, calendars disabled via `INCLUDE_CALENDARS=false`, unassigned operations). Read-only facade: never calls the APS HTTP API, never writes to APS. |
| `GET /api/v1/summary/schedule-variance` | **Live** (non-frozen) variance for a scope: per-operation planned vs actual times/qty, status counts, downtime Pareto, MES OEE references, advisory `consistency_flags` and `spc_flags`/`spc_series` (data-quality/process findings only — never a rejection, and MES still owns OEE). SPC includes threshold/control-limit, run/trend, 2-of-3 beyond 2-sigma and 4-of-5 beyond 1-sigma zone rules. Params: one of `work_order_id`/`operation_id`/`resource_id`/`shift_id`, optional `window_start`/`window_end`. |
| `GET /api/v1/summary/oee-reference` | Latest MES-reported OEE per resource (`resource_id` optional). `null` means MES could not calculate it — PIS never fills it in. |
| `GET /api/v1/summary/downtime` | Downtime loss Pareto (reason → seconds + share). |
| `GET /api/v1/calendar/shifts` | Shared factory shift definitions and schedules for APS/MES/PIS calendar alignment. |

These GET endpoints are plain JSON — a Frappe Flow `@tool` calls them over
HTTP. For a number that must not move, freeze a snapshot and read it back.

The plan side differs between the two variance readers: live
`GET /api/v1/summary/schedule-variance` reads APS's latest successful run
directly (the same deterministic selection as `GET /api/v1/schedule/current`),
while snapshot freezes compare against the cached `pis.schedule_baselines`
(latest run per operation, see the table above). For both, supplying
`window_start` **and** `window_end` together restricts the plan to tasks whose
planned interval overlaps that window; a bound given on its own is ignored,
and without a window the full plan for the scope is used.

> **URL encoding:** in query strings, `+` means space. Send offsets as `Z`
> (`window_start=2026-12-17T06:00:00Z`) or encode them (`%2B00:00`).

## API authentication

Set `PIS_API_TOKEN` to enable shared-token authentication. When non-empty,
every `/api/v1/*` route except `GET /api/v1/health` requires
`Authorization: Bearer <token>`; missing or invalid tokens return `401`.
Leave it empty for local-only development (the default).

```bash
# generate a token
python3 -c 'import secrets; print(secrets.token_urlsafe(32))'

# add to pis/.env (and aps/.env when started via the APS stack)
PIS_API_TOKEN=<generated-token>
```

Clients that send the Bearer token:

- Frappe Flow `pis_bridge` tools: `pis_api_token` in site config or `PIS_API_TOKEN`
- MES reporter: `PIS_API_TOKEN`
- `pis/scripts/{replay_simulator.py,shift_close.py,e2e_smoke.sh}`: `PIS_API_TOKEN`
- `curl`: `-H "Authorization: Bearer $PIS_API_TOKEN"`

`GET /api/v1/health` stays open for container health checks.

Optional auth smoke check (development stack only; do not restart the live
`comp_demo` stack):

```bash
# Run from the pis/ directory.
# Set a non-empty PIS_API_TOKEN in .env first.
unset PIS_API_TOKEN
docker compose up -d --build --force-recreate pis-backend
until curl -fsS http://localhost:8001/api/v1/health >/dev/null; do sleep 1; done
TOKEN="$(sed -n 's/^PIS_API_TOKEN=//p' .env | tail -n 1)"
test -n "$TOKEN" || { echo "PIS_API_TOKEN is empty in .env"; exit 1; }

curl -sS -o /dev/null -w '%{http_code}\n' \
  http://localhost:8001/api/v1/health                         # 200
curl -sS -o /dev/null -w '%{http_code}\n' \
  http://localhost:8001/api/v1/calendar/shifts                # 401
curl -sS -o /dev/null -w '%{http_code}\n' \
  -H "Authorization: Bearer $TOKEN" \
  http://localhost:8001/api/v1/calendar/shifts                # 200
```

## Logging

The backend emits one JSON object per line to stdout: `timestamp`, `level`,
`logger`, `message`, plus HTTP access fields `method`, `path`, `status_code`,
and `duration_ms`. `LOG_LEVEL` controls verbosity. Follow logs with:

```bash
docker logs -f pis-backend
```

## Monitoring & log retention

The read-only webhook delivery monitor exits with status `1` when any delivery
needs attention:

```bash
cd pis
.venv/bin/python scripts/check_webhooks.py       # human-readable summary
.venv/bin/python scripts/check_webhooks.py --json # machine-readable report
```

Cron example (every 15 minutes):

```cron
*/15 * * * * cd /path/to/pis_prod_int_sys/pis && .venv/bin/python scripts/check_webhooks.py >> /var/log/pis-webhook-monitor.log 2>&1
```

- `PENDING` rows older than `--stale-minutes` (default 15) usually mean
  `ERPNEXT_WEBHOOK_URL` is empty. The queued delivery is attempted when that
  snapshot is re-frozen after a target is configured.
- `FAILED` rows below `ERPNEXT_WEBHOOK_MAX_ATTEMPTS` can be retried with
  `webhooks.erpnext.retry_failed()` (see `scripts/webhook_lifecycle.py`);
  rows at or above the limit need manual inspection of `last_error`.

Backend logs are JSON lines on container stdout/stderr, subject to Docker's
logging driver. Check the configured driver/rotation and query recent request
lines with:

```bash
docker inspect pis-backend --format '{{json .HostConfig.LogConfig}}'
docker logs --since 24h pis-backend | grep '"message":"request"' | tail -20
docker logs --since 24h pis-backend | grep '/api/v1/snapshots/freeze' | tail -10
```

If the Docker daemon has no log rotation configured, add this under the
`pis-backend` service in `compose.yaml` and recreate that service to apply it:

```yaml
logging:
  driver: json-file
  options:
    max-size: "10m"
    max-file: "5"
```

## PostgreSQL backup & restore

The database lives in the Docker volume mounted at `/var/lib/postgresql/data`
in `pis-postgres` (default `pis_postgres-data`; if started through the APS
stack the name may be prefixed, e.g. `aps_postgres-data`). Check the real name:

```bash
docker inspect pis-postgres --format '{{range .Mounts}}{{println .Name .Destination}}{{end}}'
```

Logical backup (custom format, safe while running):

```bash
mkdir -p backups
docker exec pis-postgres sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' \
  > "backups/pis_$(date +%Y%m%d_%H%M%S).dump"
```

Restore (stop writers first; run on a dev stack and take a backup beforehand):

```bash
docker stop pis-backend
docker exec -i pis-postgres sh -c \
  'pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --clean --if-exists --no-owner --no-privileges' \
  < backups/pis_YYYYMMDD_HHMMSS.dump
docker start pis-backend
```

Verify:

```bash
docker exec pis-postgres sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "\dt pis.*"'
curl -s http://localhost:8001/api/v1/health
```

For a raw volume snapshot, stop the database before copying:

```bash
docker stop pis-postgres
docker run --rm -v <volume-name>:/data:ro -v "$PWD/backups":/backup alpine \
  tar czf /backup/pis_pgdata_$(date +%Y%m%d_%H%M%S).tar.gz -C /data .
docker start pis-postgres
```

### Restore drill (verified 2026-12-23)

A logical backup was restored into a disposable `--network none`
`apache/age:release_PG15_1.6.0` container with
`pg_restore --no-owner --no-privileges --exit-on-error`. All 19
`aps`/`factory`/`pis` tables, row counts and content hashes matched the
source. When diffing `pg_extension`, expect the throwaway `apache/age` image
to report its built-in `age` extension in addition to `plpgsql`; that is an
image artifact, not a restore mismatch.

## MES integration

MES pushes its reports with `../mes/tools/pis_oee_reporter.py` (pulls
`mes_oee.api.get_oee`, converts fractions to percent, posts idempotent
`OEE_REPORTED` events — content-hashed `event_id`, so unchanged data is a
no-op and new numbers land as new events).

```bash
MES_BASE_URL=http://localhost:8000 PIS_BASE_URL=http://localhost:8001 \
    PIS_SHIFT_ID=A python3 ../mes/tools/pis_oee_reporter.py --days 1
```

Use `--shift-id A` to stamp a shift explicitly for one run, or set
`PIS_SHIFT_ID=A` to apply the canonical shift ID to all OEE events by default.

## Webhooks to ERPNext

Set `ERPNEXT_WEBHOOK_URL` to enable. Every finalized snapshot is POSTed as

```json
{ "event_id": "SNAPSHOT_FINALIZED:<snapshot_key>", "topic": "SNAPSHOT_FINALIZED",
  "source": "PIS", "emitted_at": "...", "snapshot": { ...wire fields... } }
```

with the same `event_id` in the `X-Event-Id` header. Delivery is logged in
`pis.erpnext_webhooks`: `SENT` deliveries are never repeated; `FAILED` ones
are retried on the next freeze up to `ERPNEXT_WEBHOOK_MAX_ATTEMPTS`. Without
a URL, snapshots still freeze and deliveries queue as `PENDING`.

The receiver authenticates with `ERPNEXT_WEBHOOK_TOKEN` (`<api_key>:<api_secret>`
from an ERPNext API user), sent as `Authorization: token <token>`. The
reference receiver is the `pis_bridge` app in `../mes/repos/pis_bridge`
(`POST /api/method/pis_bridge.api.receive_snapshot`): it stores each delivery
as a `PIS Snapshot` document, keyed by `event_id` — repeated deliveries
(network retries, re-frozen snapshots) update the row instead of duplicating
it, and malformed deliveries are rejected. Any 2xx counts as `SENT`; anything
else is `FAILED` and retried.

## Edge / PLC adapter onboarding

New R&D rigs and edge/PLC simulators must ingest through the HTTP API only —
never write to PostgreSQL tables directly. The reference adapter is
`pis/scripts/edge_adapter.py` (standard library only):

- Posts batches of at most 1000 events to `POST /api/v1/events`.
- Requires timezone-aware timestamps and normalizes them to UTC; naive
  timestamps are rejected.
- Keeps `occurred_at` explicit (never arrival time).
- Derives a deterministic `event_id` from canonical event content when omitted;
  re-running the same file is idempotent. An explicit `event_id` is preserved.
- Sends `Authorization: Bearer $PIS_API_TOKEN` when configured.

Sample JSONL record (`window_start`/`window_end` optional; `source_system`
defaults to `MES`):

    {"event_type":"JOB_STARTED","resource_id":"EDGE-LINE-1","work_order_id":"WO-EDGE-1","operation_id":"OP-EDGE-10","occurred_at":"2026-12-30T14:30:00+08:00","window_start":"2026-12-30T06:00:00Z","window_end":"2026-12-30T14:00:00Z","payload":{}}

Dry-run, then send (use an isolated test date/resource on shared databases):

    .venv/bin/python scripts/edge_adapter.py \
      --input /tmp/edge_events.jsonl --url http://localhost:8001 --dry-run

    PIS_API_TOKEN=... .venv/bin/python scripts/edge_adapter.py \
      --input /tmp/edge_events.jsonl --url http://localhost:8001

## Tests

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt -r requirements-dev.txt
.venv/bin/python -m pytest tests/ -q
```

Unit, contract, authentication, and logging tests need no database. Live E2E
checks remain opt-in with `PIS_E2E=1` and require the PIS stack and PostgreSQL
to be reachable.

Opt-in live HTTP checks require the PIS stack up and `POSTGRES_*` reachable
on `localhost:5432`. Choose an unused `E2E_DATE` to isolate the seeded APS/MES
records. Keep webhook emission disabled unless you explicitly intend to send
to the backend's configured ERPNext webhook URL:

```bash
PIS_E2E=1 E2E_DATE=2026-12-21 E2E_EMIT_WEBHOOK=false \
    .venv/bin/python -m pytest tests/ -q
```

## E2E, replay & shift-close scripts

```bash
# Run these commands from the pis/ directory.
# full HTTP smoke test (safe by default: E2E_EMIT_WEBHOOK=false)
bash scripts/e2e_smoke.sh

# webhook lifecycle FAILED -> retry -> SENT -> idempotent skip
.venv/bin/python scripts/webhook_lifecycle.py

# shuffled/duplicate replay simulator + store invariants
.venv/bin/python scripts/replay_simulator.py

# preview shift-close actions using the shared calendar
.venv/bin/python scripts/shift_close.py --dry-run
```

`shift_close.py` reads `GET /api/v1/calendar/shifts`, then freezes each shift
that ended in the lookback window via `POST /api/v1/snapshots/freeze` with
`emit_webhook=true`. Existing windows are skipped by default. Preview with
`--dry-run` before enabling scheduled execution; if an ERPNext webhook URL is
configured, a real freeze can send a webhook.

Example cron entry (every five minutes, 60-minute lookback):

```cron
*/5 * * * * cd /path/to/pis_prod_int_sys/pis && .venv/bin/python scripts/shift_close.py --lookback-minutes 60 >> /var/log/pis-shift-close.log 2>&1
