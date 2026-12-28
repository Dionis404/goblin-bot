-- Private diagnostic state, independent of preference revision and dedup counters.
ALTER TABLE goblin_farm_notifications
    ADD COLUMN IF NOT EXISTS last_delivery_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS last_delivery_attempt_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS last_delivery_status TEXT,
    ADD COLUMN IF NOT EXISTS last_delivery_categories TEXT[] NOT NULL DEFAULT '{}',
    ADD COLUMN IF NOT EXISTS last_check_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS last_check_status TEXT;
