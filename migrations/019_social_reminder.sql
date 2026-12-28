-- Opt-in, local-time daily reminder; independent of farm snapshots.
ALTER TABLE goblin_farm_notifications
    ADD COLUMN IF NOT EXISTS social_reminder_minute SMALLINT CHECK (social_reminder_minute BETWEEN 0 AND 1439),
    ADD COLUMN IF NOT EXISTS social_reminder_sent_day DATE,
    ADD COLUMN IF NOT EXISTS social_reminder_retry_at TIMESTAMPTZ;
