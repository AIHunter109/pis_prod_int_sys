-- =========================================================================
-- SHARED FACTORY CALENDAR (APS + PIS + MES)
-- =========================================================================
-- Canonical shift definitions live in `factory` so APS planning and PIS
-- validation use the same open-hours contract. Times are UTC; days_of_week
-- uses ISO weekday numbers (1=Monday .. 7=Sunday). A shift with end_time <=
-- start_time crosses midnight.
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

COMMENT ON TABLE factory.shift_calendar IS
'Canonical factory shifts shared by APS planning and PIS event/scope validation.';

CREATE TABLE IF NOT EXISTS factory.shift_breaks (
    id          BIGSERIAL PRIMARY KEY,
    shift_id    VARCHAR(20) NOT NULL REFERENCES factory.shift_calendar(shift_id) ON DELETE CASCADE,
    start_time  TIME NOT NULL,
    end_time    TIME NOT NULL,
    CONSTRAINT chk_break_window CHECK (start_time < end_time),
    CONSTRAINT uq_shift_break UNIQUE (shift_id, start_time, end_time)
);

COMMENT ON TABLE factory.shift_breaks IS
'Breaks inside a canonical shift; they apply on every working day of that shift.';

-- Idempotent demo seed. Safe on a fresh database and on an existing volume.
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
