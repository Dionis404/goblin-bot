-- Persist the quiet-hours occurrence independently of ordinary event dedup.
ALTER TABLE goblin_farm_notifications
    ADD COLUMN IF NOT EXISTS quiet_preview_at TIMESTAMPTZ;
