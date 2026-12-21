-- =========================================================================
-- PIS SCHEMA BOOTSTRAP (IDEMPOTENT)
-- =========================================================================
-- Applied by the PIS service on every start (store/db.py: ensure_schema).
--
-- This mirrors the PIS section of postgres/init/database_schema_init.sql —
-- which only runs when a *fresh* database volume is initialised — but uses
-- CREATE ... IF NOT EXISTS instead of DROP/CREATE, so restarting or upgrading
-- the service never destroys ingested data. Both definitions must stay in
-- sync: same columns, same constraints, same indexes.
-- =========================================================================

CREATE SCHEMA IF NOT EXISTS pis;

-- 1. Idempotent Execution & Schedule Events (from MES / APS)
CREATE TABLE IF NOT EXISTS pis.production_events (
    id BIGSERIAL PRIMARY KEY,
    event_id VARCHAR(100) UNIQUE NOT NULL,       -- Idempotency key across retries
    source_system VARCHAR(30) NOT NULL,          -- 'MES', 'APS', 'SYSTEM'
    event_type VARCHAR(50) NOT NULL,             -- e.g., 'JOB_STARTED', 'DOWNTIME_LOGGED', 'JOB_COMPLETED', 'OEE_REPORTED'
    work_order_id VARCHAR(50),
    operation_id VARCHAR(50),
    resource_id VARCHAR(50),
    payload JSONB NOT NULL DEFAULT '{}'::jsonb,  -- Raw/normalized metrics (good/scrap qty, downtime reason, MES OEE, etc.)

    -- Explicit time anchors (never rely solely on arrival time)
    occurred_at TIMESTAMPTZ NOT NULL,
    window_start TIMESTAMPTZ,
    window_end TIMESTAMPTZ,
    shift_id VARCHAR(50),
    received_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 2. Planned Schedule Reference Cache (correlated with APS schedule snapshots)
CREATE TABLE IF NOT EXISTS pis.schedule_baselines (
    id BIGSERIAL PRIMARY KEY,
    aps_run_id INT,
    work_order_id VARCHAR(50) NOT NULL,
    operation_id VARCHAR(50) NOT NULL,
    resource_id VARCHAR(50),
    planned_qty NUMERIC(12, 4),
    planned_start TIMESTAMPTZ NOT NULL,
    planned_end TIMESTAMPTZ NOT NULL,
    captured_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_pis_schedule_baseline UNIQUE (aps_run_id, operation_id)
);

-- 3. Frozen Intelligence & Variance Snapshots (for Frappe Flow @tools & history)
CREATE TABLE IF NOT EXISTS pis.intelligence_snapshots (
    id BIGSERIAL PRIMARY KEY,
    snapshot_key VARCHAR(120) UNIQUE NOT NULL,   -- e.g., 'SHIFT:2026-12-17:A:LINE-1' or 'WO:MFG-WO-2026-00001'
    scope_type VARCHAR(30) NOT NULL,             -- 'WORK_ORDER', 'OPERATION', 'RESOURCE', 'SHIFT', 'WINDOW'
    scope_id VARCHAR(100) NOT NULL,

    -- Explicit window & calculation timestamps
    window_start TIMESTAMPTZ NOT NULL,
    window_end TIMESTAMPTZ NOT NULL,
    calculated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    -- Schedule vs. actual & floor execution summary fields
    planned_qty NUMERIC(12, 4) DEFAULT 0,
    actual_good_qty NUMERIC(12, 4) DEFAULT 0,
    actual_scrap_qty NUMERIC(12, 4) DEFAULT 0,
    schedule_variance_qty NUMERIC(12, 4) DEFAULT 0,
    schedule_variance_mins INT DEFAULT 0,
    mes_oee_pct NUMERIC(6, 2),                   -- Reference metric reported by MES (not recomputed in PIS)
    summary_data JSONB NOT NULL DEFAULT '{}'::jsonb,
    is_finalized BOOLEAN NOT NULL DEFAULT FALSE
);

-- 4. Outbound ERPNext Webhook Delivery Log
CREATE TABLE IF NOT EXISTS pis.erpnext_webhooks (
    id BIGSERIAL PRIMARY KEY,
    event_id VARCHAR(100) UNIQUE NOT NULL,       -- Idempotency key sent to ERPNext
    snapshot_id BIGINT REFERENCES pis.intelligence_snapshots(id) ON DELETE SET NULL,
    target_doctype VARCHAR(60),
    target_docname VARCHAR(100),
    webhook_topic VARCHAR(60) NOT NULL,          -- e.g., 'SNAPSHOT_FINALIZED', 'WORK_ORDER_PROGRESS'
    request_payload JSONB NOT NULL,

    -- Explicit timestamps & retry state
    window_start TIMESTAMPTZ,
    window_end TIMESTAMPTZ,
    calculated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    status VARCHAR(20) NOT NULL DEFAULT 'PENDING', -- 'PENDING', 'SENT', 'FAILED'
    attempt_count INT NOT NULL DEFAULT 0,
    last_attempt_at TIMESTAMPTZ,
    delivered_at TIMESTAMPTZ,
    last_error TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- -------------------------------------------------------------------------
-- ADDITIVE DRIFT REPAIR (safe on databases initialised before a column was
-- added; never removes or changes existing columns)
-- -------------------------------------------------------------------------
ALTER TABLE pis.production_events ADD COLUMN IF NOT EXISTS shift_id VARCHAR(50);

-- -------------------------------------------------------------------------
-- PIS INDEX OPTIMIZATIONS
-- -------------------------------------------------------------------------
CREATE INDEX IF NOT EXISTS idx_pis_events_wo_op ON pis.production_events(work_order_id, operation_id);
CREATE INDEX IF NOT EXISTS idx_pis_events_occurred ON pis.production_events(occurred_at);
CREATE INDEX IF NOT EXISTS idx_pis_snapshots_scope ON pis.intelligence_snapshots(scope_type, scope_id, window_start, window_end);
CREATE INDEX IF NOT EXISTS idx_pis_webhooks_status ON pis.erpnext_webhooks(status, last_attempt_at);

-- =========================================================================
-- SHARED FACTORY CALENDAR (APS + PIS + MES)
-- =========================================================================
-- Mirrors postgres/init/factory_calendar_init.sql. Idempotent so restarting
-- the PIS service upgrades an existing volume without destroying data.
-- =========================================================================

CREATE SCHEMA IF NOT EXISTS factory;

CREATE TABLE IF NOT EXISTS factory.shift_calendar (
    shift_id      VARCHAR(20) PRIMARY KEY,
    name          VARCHAR(100) NOT NULL,
    days_of_week  SMALLINT[] NOT NULL DEFAULT ARRAY[1,2,3,4,5]::SMALLINT[],
    start_time    TIME NOT NULL,
    end_time      TIME NOT NULL,
    active        BOOLEAN NOT NULL DEFAULT TRUE,
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT chk_shift_days CHECK (
        cardinality(days_of_week) > 0
        AND days_of_week <@ ARRAY[1,2,3,4,5,6,7]::SMALLINT[]
    )
);

CREATE TABLE IF NOT EXISTS factory.shift_breaks (
    id          BIGSERIAL PRIMARY KEY,
    shift_id    VARCHAR(20) NOT NULL REFERENCES factory.shift_calendar(shift_id) ON DELETE CASCADE,
    start_time  TIME NOT NULL,
    end_time    TIME NOT NULL,
    CONSTRAINT chk_break_window CHECK (start_time < end_time),
    CONSTRAINT uq_shift_break UNIQUE (shift_id, start_time, end_time)
);

INSERT INTO factory.shift_calendar
    (shift_id, name, days_of_week, start_time, end_time)
VALUES
    ('A', 'Shift A (06:00-14:00 UTC)', ARRAY[1,2,3,4,5]::SMALLINT[], TIME '06:00', TIME '14:00'),
    ('B', 'Shift B (14:00-22:00 UTC)', ARRAY[1,2,3,4,5]::SMALLINT[], TIME '14:00', TIME '22:00'),
    ('N', 'Night shift (22:00-06:00 UTC)', ARRAY[1,2,3,4,5,6,7]::SMALLINT[], TIME '22:00', TIME '06:00')
ON CONFLICT (shift_id) DO NOTHING;

INSERT INTO factory.shift_breaks (shift_id, start_time, end_time)
VALUES
    ('A', TIME '09:00', TIME '09:15'),
    ('B', TIME '17:00', TIME '17:15'),
    ('N', TIME '01:00', TIME '01:15')
ON CONFLICT (shift_id, start_time, end_time) DO NOTHING;
