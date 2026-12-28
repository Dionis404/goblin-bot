ALTER TABLE goblin_farm_notifications
    ADD COLUMN IF NOT EXISTS farm_activity_hash TEXT,
    ADD COLUMN IF NOT EXISTS farm_activity_seen_at TIMESTAMPTZ;
