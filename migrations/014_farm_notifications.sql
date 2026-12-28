-- Opt-in settings and persistent readiness deduplication (no game state is copied).
CREATE TABLE IF NOT EXISTS goblin_farm_notifications (
    telegram_id BIGINT PRIMARY KEY REFERENCES farmers(telegram_id) ON DELETE CASCADE,
    enabled BOOLEAN NOT NULL DEFAULT false,
    categories TEXT[] NOT NULL,
    utc_offset SMALLINT NOT NULL DEFAULT 180 CHECK (utc_offset BETWEEN -720 AND 840),
    quiet_start SMALLINT CHECK (quiet_start BETWEEN 0 AND 1439),
    quiet_end SMALLINT CHECK (quiet_end BETWEEN 0 AND 1439),
    notified JSONB NOT NULL DEFAULT '{}'::jsonb,
    revision BIGINT NOT NULL DEFAULT 0,
    last_snapshot_at TIMESTAMPTZ,
    last_requested_at TIMESTAMPTZ,
    next_check_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK ((quiet_start IS NULL AND quiet_end IS NULL) OR
           (quiet_start IS NOT NULL AND quiet_end IS NOT NULL AND quiet_start <> quiet_end))
);
CREATE INDEX IF NOT EXISTS goblin_farm_notifications_due
    ON goblin_farm_notifications(next_check_at) WHERE enabled;
