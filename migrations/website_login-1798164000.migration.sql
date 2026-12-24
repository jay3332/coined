-- These are used to log in to the website, but were never created by a migration
ALTER TABLE users ADD COLUMN IF NOT EXISTS token TEXT;
ALTER TABLE users ADD COLUMN IF NOT EXISTS email TEXT;
