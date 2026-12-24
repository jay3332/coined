ALTER TABLE users
    ADD COLUMN IF NOT EXISTS block_word_traps BOOLEAN NOT NULL DEFAULT false;

ALTER TABLE guilds
    ADD COLUMN IF NOT EXISTS word_trap_mode TEXT NOT NULL DEFAULT 'agreement'
        CHECK (word_trap_mode IN ('agreement', 'surprise', 'off'));

-- Stakes are taken from wallets when a row is inserted, and paid out when it is deleted.
CREATE TABLE IF NOT EXISTS word_traps (
    id BIGSERIAL PRIMARY KEY,
    guild_id BIGINT NOT NULL,
    setter_id BIGINT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    target_id BIGINT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    word TEXT NOT NULL,
    stake BIGINT NOT NULL CHECK (stake > 0),
    agreed BOOLEAN NOT NULL,
    messages_seen SMALLINT NOT NULL DEFAULT 0,
    expires_at TIMESTAMP WITH TIME ZONE NOT NULL,
    UNIQUE (guild_id, setter_id, target_id)
);
