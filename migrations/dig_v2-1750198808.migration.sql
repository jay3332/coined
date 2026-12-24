CREATE TABLE IF NOT EXISTS dig_biomes (
    user_id BIGINT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    biome VARCHAR(36) NOT NULL,
    session_count INTEGER DEFAULT 0 NOT NULL,
    deepest_dig INTEGER DEFAULT 0 NOT NULL,
    last_session_start TIMESTAMP WITH TIME ZONE,
    last_session_update TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP NOT NULL,
    last_session_state BYTEA,
    PRIMARY KEY (user_id, biome)
);

CREATE TABLE IF NOT EXISTS dig_drills (
    drill_id SERIAL PRIMARY KEY,
    user_id BIGINT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    exp BIGINT DEFAULT 0 NOT NULL,
    skin VARCHAR(36) DEFAULT 'default' NOT NULL,  -- skin key
    biome VARCHAR(36),
    -- these rows track state/battery
    state SMALLINT NOT NULL DEFAULT 0,  -- 0 = nothing, 1 = drilling, 2 = recharging
    state_changed_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP NOT NULL,
    last_updated_hp_dealt_since_state_changed INTEGER NOT NULL DEFAULT 0,  -- in hp
    last_updated_battery_remaining DOUBLE PRECISION NOT NULL,  -- in minutes
    last_updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP NOT NULL,
    -- drill stats which naturally increase as level increases
    extra_hp_per_minute INTEGER DEFAULT 0 NOT NULL,
    extra_battery_capacity INTEGER DEFAULT 0 NOT NULL, -- minutes
    FOREIGN KEY (user_id, biome)
        REFERENCES dig_biomes(user_id, biome) ON DELETE SET NULL
);

ALTER TABLE users
    ADD COLUMN IF NOT EXISTS dig_railgun_power_orbs INTEGER DEFAULT NULL,  -- hp per use
    ADD COLUMN IF NOT EXISTS dig_railgun_cooldown_orbs INTEGER DEFAULT NULL,
    ADD COLUMN IF NOT EXISTS dig_default_biome VARCHAR(36) DEFAULT 'backyard' NOT NULL,
    -- (minutes of drill use / drills recharging) per (minute of recharge)
    -- for example, 0.25 -> 1 minute of drill use per 4 minutes of recharge for 1 drill,
    -- but only 30 minutes of recharge per 4 minutes if 2 drills
    ADD COLUMN IF NOT EXISTS drill_recharge_efficiency DOUBLE PRECISION DEFAULT 0.25 NOT NULL,
    ADD COLUMN IF NOT EXISTS compact_digging BOOLEAN DEFAULT FALSE NOT NULL,
    ALTER COLUMN orbs SET DEFAULT 20;

ALTER TABLE users
    RENAME COLUMN railgun_cooldown_expires_at TO dig_railgun_cooldown_expires_at;

/* -- UPDATE QUERY --

UPDATE users SET orbs = 50 WHERE orbs = 0;

WITH has_railgun (id) AS (
   SELECT user_id id FROM items WHERE item = 'railgun' AND count > 0
)
UPDATE users SET dig_railgun_power = 30 WHERE user_id IN (SELECT id FROM has_railgun);

*/