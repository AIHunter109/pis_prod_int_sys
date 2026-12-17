-- =========================================================================
-- COMPLETE SHARED POSTGRESQL DATABASE SCHEMA (APS + PIS)
-- =========================================================================
-- Schemas:
--   1. aps  : Advanced Planning & Scheduling (resources, BOM, DAG routing,
--             calendars, scheduling runs, and decoupled schedule snapshots)
--   2. pis  : Production Intelligence System (idempotent event ingestion,
--             schedule baselines, frozen variance snapshots, ERPNext webhooks)
--
-- Note: ERPNext owns its own business database (orders, items, accounting).
--       MES owns shop-floor execution and sends events to PIS over HTTP.
-- =========================================================================

-- =========================================================================
-- SCHEMA 1: APS (ADVANCED PLANNING & SCHEDULING)
-- =========================================================================
CREATE SCHEMA IF NOT EXISTS aps;
SET search_path TO aps, public;

-- 1. DROP EXISTING APS TABLES IN REVERSE ORDER OF FOREIGN KEY DEPENDENCIES
DROP TABLE IF EXISTS aps.scheduled_tasks CASCADE;
DROP TABLE IF EXISTS aps.scheduling_runs CASCADE;
DROP TABLE IF EXISTS aps.users CASCADE;
DROP TABLE IF EXISTS aps.routing_templates CASCADE;
DROP TABLE IF EXISTS aps.items CASCADE;
DROP TABLE IF EXISTS aps.factory_holidays CASCADE;
DROP TABLE IF EXISTS aps.factory_shifts CASCADE;
DROP TABLE IF EXISTS aps.operation_materials CASCADE;
DROP TABLE IF EXISTS aps.operation_dependencies CASCADE;
DROP TABLE IF EXISTS aps.operations CASCADE;
DROP TABLE IF EXISTS aps.work_orders CASCADE;
DROP TABLE IF EXISTS aps.materials CASCADE;
DROP TABLE IF EXISTS aps.resources CASCADE;

-- -------------------------------------------------------------------------
-- ZONE A: CORE FACTORY MODEL (DYNAMIC INPUTS & LIVE STATE)
-- -------------------------------------------------------------------------

-- 1. Resources / Work Centers
CREATE TABLE aps.resources (
    id VARCHAR(50) PRIMARY KEY,
    name VARCHAR(100) NOT NULL,
    resource_type VARCHAR(50) DEFAULT 'Machine', -- 'Machine', 'Human', 'Tooling'
    is_active BOOLEAN DEFAULT TRUE,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

COMMENT ON TABLE aps.resources IS 'Physical production assets and shop floor capacities capable of executing factory routing tasks.';
COMMENT ON COLUMN aps.resources.id IS 'Unique identifier for the work center. Maps to ResourceNode.id (e.g., workstation name from ERPNext).';
COMMENT ON COLUMN aps.resources.resource_type IS 'The resource categorization boundary. Acceptable types include: Machine, Human, Tooling.';
COMMENT ON COLUMN aps.resources.is_active IS 'Toggle constraint flag to temporarily remove broken or unavailable assets from the solver view.';

-- 2. Materials / Inventory Items
CREATE TABLE aps.materials (
    id VARCHAR(50) PRIMARY KEY,
    name VARCHAR(100) NOT NULL,
    quantity_available NUMERIC(12, 4) DEFAULT 0.0,
    available_date_minutes INT DEFAULT 0 -- Earliest available time converted to timeline integer minutes
);

COMMENT ON TABLE aps.materials IS 'Raw stock material tracking registry ledger used for bill-of-materials restriction lookups.';
COMMENT ON COLUMN aps.materials.id IS 'Unique material stock keeping code identifier. Maps to the Item Code properties in ERPNext.';
COMMENT ON COLUMN aps.materials.quantity_available IS 'The raw numeric current physical stock level available immediately inside warehouse storage containers.';
COMMENT ON COLUMN aps.materials.available_date_minutes IS 'Calculated timeline arrival offset integer representing when upcoming purchase receipts land on disk.';

-- 3. Manufacturing / Work Orders
CREATE TABLE aps.work_orders (
    id VARCHAR(50) PRIMARY KEY,
    target_item_id VARCHAR(50) NOT NULL,
    quantity_to_make INT NOT NULL,
    due_date TIMESTAMP NOT NULL,
    status VARCHAR(20) DEFAULT 'Draft' -- 'Draft', 'Approved', 'Scheduled', 'In Progress', 'Done'
);

COMMENT ON TABLE aps.work_orders IS 'The ultimate parent customer demand orders anchoring manufacturing requirements.';
COMMENT ON COLUMN aps.work_orders.id IS 'Primary Work Order sequence code key (e.g., standard serialized nomenclature MFG-WO-2026-00001).';
COMMENT ON COLUMN aps.work_orders.due_date IS 'The ultimate customer delivery deadline used by the solver objective loop to calculate total system lateness.';
COMMENT ON COLUMN aps.work_orders.status IS 'Transactional state lifecycles: Draft, Approved, Scheduled, In Progress, Done.';

-- -------------------------------------------------------------------------
-- ZONE B: THE GRAPH ENGINE & RESULTS (THE TRANSITION LAYER)
-- -------------------------------------------------------------------------

-- 4. Operations / Processing Steps
CREATE TABLE aps.operations (
    id VARCHAR(50) PRIMARY KEY,
    work_order_id VARCHAR(50) REFERENCES aps.work_orders(id) ON DELETE CASCADE,
    sequence_number INT NOT NULL,     -- Route hierarchy tracking (10, 20, 30...)
    duration_minutes INT NOT NULL,
    assigned_resource_id VARCHAR(50) REFERENCES aps.resources(id),
    status VARCHAR(20) DEFAULT 'Draft'
);

COMMENT ON TABLE aps.operations IS 'Individual step-by-step processing tasks that populate active memory as ProcessNode graph objects.';
COMMENT ON COLUMN aps.operations.id IS 'Unique child operation step primary key. Instantiated via ERPNext child table operation row hashes.';
COMMENT ON COLUMN aps.operations.sequence_number IS 'The engineering workflow route processing hierarchy priority order index (e.g., 10, 20, 30).';
COMMENT ON COLUMN aps.operations.duration_minutes IS 'The raw processing runtime capacity window required to execute the job task step block.';
COMMENT ON COLUMN aps.operations.status IS 'The active execution state of this individual task step. Tracking values include: Draft, Scheduled, In Progress, Done.';

-- 5. DAG Edges Matrix (Connects operations as a structural network graph in memory)
CREATE TABLE aps.operation_dependencies (
    upstream_op_id VARCHAR(50) REFERENCES aps.operations(id) ON DELETE CASCADE,
    downstream_op_id VARCHAR(50) REFERENCES aps.operations(id) ON DELETE CASCADE,
    PRIMARY KEY (upstream_op_id, downstream_op_id)
);

COMMENT ON TABLE aps.operation_dependencies IS 'The multi-dependency network adjacency matrix storing directed acyclic graph (DAG) connection pointers.';
COMMENT ON COLUMN aps.operation_dependencies.upstream_op_id IS 'The source operation block task required to finish executing first before unlocking the subsequent child node path.';
COMMENT ON COLUMN aps.operation_dependencies.downstream_op_id IS 'The destination dependent operation step blocked until the preceding parental processing window collapses.';

-- 6. Operation Materials Link (BOM Requirements)
CREATE TABLE aps.operation_materials (
    operation_id VARCHAR(50) REFERENCES aps.operations(id) ON DELETE CASCADE,
    material_id VARCHAR(50) REFERENCES aps.materials(id) ON DELETE CASCADE,
    quantity_required NUMERIC(12, 4) NOT NULL,
    PRIMARY KEY (operation_id, material_id)
);

COMMENT ON TABLE aps.operation_materials IS 'Junction profile link defining specific bill of materials inventory draw demands for particular operations.';

-- -------------------------------------------------------------------------
-- ZONE C: CALENDARS, SHIFTS, & ITEM MASTER TEMPLATES
-- -------------------------------------------------------------------------

-- 7. Factory Work Shifts
CREATE TABLE aps.factory_shifts (
    id SERIAL PRIMARY KEY,
    resource_id VARCHAR(50) REFERENCES aps.resources(id) ON DELETE CASCADE,
    day_of_week INT NOT NULL CHECK (day_of_week BETWEEN 1 AND 7), -- 1 (Monday) to 7 (Sunday)
    start_time TIME NOT NULL,
    end_time TIME NOT NULL
);

COMMENT ON TABLE aps.factory_shifts IS 'Operational working time parameters defining resource runtime availability ranges across the weekly horizon.';

-- 8. Factory Closures & Holidays
CREATE TABLE aps.factory_holidays (
    id SERIAL PRIMARY KEY,
    holiday_date DATE UNIQUE NOT NULL,
    description VARCHAR(100)
);

COMMENT ON TABLE aps.factory_holidays IS 'Global blackout dates representing factory closures where all processing variables are strictly frozen.';

-- 9. Product Masters (SKU Blueprint Library)
CREATE TABLE aps.items (
    id VARCHAR(50) PRIMARY KEY,
    name VARCHAR(100) NOT NULL,
    sku VARCHAR(50) UNIQUE NOT NULL
);

COMMENT ON TABLE aps.items IS 'The item master definition catalog profile storing finished product templates.';

-- 10. Routing Blueprint Templates (Used to auto-generate operations for new orders)
CREATE TABLE aps.routing_templates (
    id SERIAL PRIMARY KEY,
    target_item_id VARCHAR(50) REFERENCES aps.items(id) ON DELETE CASCADE,
    step_sequence INT NOT NULL,
    required_resource_type VARCHAR(50) NOT NULL,
    standard_duration_minutes INT NOT NULL
);

COMMENT ON TABLE aps.routing_templates IS 'Engineering blueprint masters used to auto-generate baseline operations arrays whenever a fresh manufacturing request arrives.';

-- -------------------------------------------------------------------------
-- ZONE D: MANAGEMENT, RUN LOGS, & ACCESS CONTROL
-- -------------------------------------------------------------------------

-- 11. System Users
CREATE TABLE aps.users (
    id SERIAL PRIMARY KEY,
    username VARCHAR(50) UNIQUE NOT NULL,
    password_hash VARCHAR(255) NOT NULL,
    role VARCHAR(20) DEFAULT 'Planner' -- 'Admin', 'Planner', 'Viewer'
);

-- 12. Optimization Run History (Auditing Engine Activity)
CREATE TABLE aps.scheduling_runs (
    id SERIAL PRIMARY KEY,
    triggered_by INT REFERENCES aps.users(id) ON DELETE SET NULL,
    run_status VARCHAR(20) NOT NULL,  -- 'Running', 'Success', 'Failed'
    started_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    completed_at TIMESTAMP,
    log_messages TEXT                 -- Captures solver stats or data errors
);

COMMENT ON TABLE aps.scheduling_runs IS 'System audit history tracking logs recording calculation run states, duration markers, and solver exceptions.';

-- 13. Decoupled Output Schedule Snapshots
CREATE TABLE aps.scheduled_tasks (
    id SERIAL PRIMARY KEY,
    run_id INT NOT NULL REFERENCES aps.scheduling_runs(id) ON DELETE CASCADE,
    operation_id VARCHAR(50) NOT NULL REFERENCES aps.operations(id) ON DELETE CASCADE,

    -- Decoupled Output Variables
    optimized_start_minute INT NOT NULL,
    optimized_end_minute INT NOT NULL,
    scheduled_start_time TIMESTAMP NOT NULL,
    scheduled_end_time TIMESTAMP NOT NULL,

    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uniq_run_operation UNIQUE (run_id, operation_id)
);

COMMENT ON TABLE aps.scheduled_tasks IS 'Stores static runtime snapshots generated by the scheduler, protecting active live operations tables.';
COMMENT ON COLUMN aps.scheduled_tasks.optimized_start_minute IS 'The raw mathematical integer start offset calculated by Google OR-Tools.';
COMMENT ON COLUMN aps.scheduled_tasks.scheduled_start_time IS 'Real calendar datetime timestamp generated matching optimization output timeline.';

-- -------------------------------------------------------------------------
-- APS INDEX OPTIMIZATIONS
-- -------------------------------------------------------------------------
CREATE INDEX idx_sched_tasks_run ON aps.scheduled_tasks(run_id);
CREATE INDEX idx_ops_work_order ON aps.operations(work_order_id);
CREATE INDEX idx_ops_resource ON aps.operations(assigned_resource_id);
CREATE INDEX idx_shifts_resource ON aps.factory_shifts(resource_id);
CREATE INDEX idx_routing_item ON aps.routing_templates(target_item_id);


-- =========================================================================
-- SCHEMA 2: PIS (PRODUCTION INTELLIGENCE SYSTEM)
-- =========================================================================
CREATE SCHEMA IF NOT EXISTS pis;
SET search_path TO pis, public;

-- DROP EXISTING PIS TABLES IN REVERSE ORDER OF FOREIGN KEY DEPENDENCIES
DROP TABLE IF EXISTS pis.erpnext_webhooks CASCADE;
DROP TABLE IF EXISTS pis.intelligence_snapshots CASCADE;
DROP TABLE IF EXISTS pis.schedule_baselines CASCADE;
DROP TABLE IF EXISTS pis.production_events CASCADE;

-- 1. Idempotent Execution & Schedule Events (from MES / APS)
CREATE TABLE pis.production_events (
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

COMMENT ON TABLE pis.production_events IS 'Deduplicated execution and schedule events with explicit event and window timestamps.';
COMMENT ON COLUMN pis.production_events.event_id IS 'Caller-generated unique idempotency key to prevent double counting on HTTP retries.';
COMMENT ON COLUMN pis.production_events.occurred_at IS 'Timezone-aware timestamp when the event actually occurred on the shop floor or scheduler.';
COMMENT ON COLUMN pis.production_events.shift_id IS 'Shift identifier the event belongs to, when the source system tracks shifts.';

-- 2. Planned Schedule Reference Cache (correlated with APS schedule snapshots)
CREATE TABLE pis.schedule_baselines (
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

COMMENT ON TABLE pis.schedule_baselines IS 'Schedule baseline snapshots used by PIS to compute schedule-vs-actual variance.';

-- 3. Frozen Intelligence & Variance Snapshots (for Frappe Flow @tools & history)
CREATE TABLE pis.intelligence_snapshots (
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

COMMENT ON TABLE pis.intelligence_snapshots IS 'Point-in-time schedule-vs-actual and execution snapshots so historical numbers stay frozen.';

-- 4. Outbound ERPNext Webhook Delivery Log
CREATE TABLE pis.erpnext_webhooks (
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

COMMENT ON TABLE pis.erpnext_webhooks IS 'Tracks outbound summary/update webhooks to ERPNext with retries and timestamps.';

-- -------------------------------------------------------------------------
-- PIS INDEX OPTIMIZATIONS
-- -------------------------------------------------------------------------
CREATE INDEX idx_pis_events_wo_op ON pis.production_events(work_order_id, operation_id);
CREATE INDEX idx_pis_events_occurred ON pis.production_events(occurred_at);
CREATE INDEX idx_pis_snapshots_scope ON pis.intelligence_snapshots(scope_type, scope_id, window_start, window_end);
CREATE INDEX idx_pis_webhooks_status ON pis.erpnext_webhooks(status, last_attempt_at);
