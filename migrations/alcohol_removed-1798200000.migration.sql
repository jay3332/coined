-- The effects of alcohol can be removed early, but the cooldown for drinking it again still applies.
ALTER TABLE users ADD COLUMN IF NOT EXISTS alcohol_removed_at TIMESTAMP WITH TIME ZONE;
