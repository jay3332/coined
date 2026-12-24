ALTER TABLE dig_drills
    ADD COLUMN IF NOT EXISTS unlocked_skins TEXT[] NOT NULL DEFAULT ARRAY[]::TEXT[];

-- Stamina is shared between biomes and refills over time. NULL means full.
ALTER TABLE users
    ADD COLUMN IF NOT EXISTS dig_stamina DOUBLE PRECISION,
    ADD COLUMN IF NOT EXISTS dig_stamina_updated_at TIMESTAMP WITH TIME ZONE;

-- Everyone gets to start this update with at least 50 orbs
UPDATE users SET orbs = 50 WHERE orbs < 50;

ALTER TABLE users
    DROP CONSTRAINT IF EXISTS users_orbs_not_negative,
    ADD CONSTRAINT users_orbs_not_negative CHECK (orbs >= 0);

-- The railgun is no longer an item, so unlock it for those who own one
UPDATE users SET
    dig_railgun_power_orbs = COALESCE(dig_railgun_power_orbs, 0),
    dig_railgun_cooldown_orbs = COALESCE(dig_railgun_cooldown_orbs, 0)
WHERE user_id IN (SELECT user_id FROM items WHERE item = 'railgun' AND count > 0);
