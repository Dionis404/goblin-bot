-- Default fast only changes the closed pilot's timing mode; never enables subscriptions.
ALTER TABLE goblin_farm_notifications ADD COLUMN IF NOT EXISTS fast_mode BOOLEAN NOT NULL DEFAULT true;
