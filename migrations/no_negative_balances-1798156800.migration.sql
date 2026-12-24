-- Prevents any bug from being able to give users more coins or items than they should have
UPDATE users SET wallet = 0 WHERE wallet < 0;
UPDATE users SET bank = 0 WHERE bank < 0;
UPDATE items SET count = 0 WHERE count < 0;

ALTER TABLE users
    DROP CONSTRAINT IF EXISTS users_wallet_not_negative,
    DROP CONSTRAINT IF EXISTS users_bank_not_negative,
    ADD CONSTRAINT users_wallet_not_negative CHECK (wallet >= 0),
    ADD CONSTRAINT users_bank_not_negative CHECK (bank >= 0);

ALTER TABLE items
    DROP CONSTRAINT IF EXISTS items_count_not_negative,
    ADD CONSTRAINT items_count_not_negative CHECK (count >= 0);
