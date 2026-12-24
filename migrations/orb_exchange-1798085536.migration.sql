-- How many orbs were bought and sold for coins on orb_exchange_date (UTC). On any other day, both count as 0.
ALTER TABLE users
    ADD COLUMN IF NOT EXISTS orb_exchange_date DATE,
    ADD COLUMN IF NOT EXISTS orbs_bought INTEGER NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS orbs_sold INTEGER NOT NULL DEFAULT 0;
