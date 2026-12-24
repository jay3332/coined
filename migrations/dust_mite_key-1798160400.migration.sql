-- The key of the dust mite used to be misspelled as "dust_mte"
INSERT INTO items (user_id, item, count)
    SELECT user_id, 'dust_mite', count FROM items WHERE item = 'dust_mte'
    ON CONFLICT (user_id, item) DO UPDATE SET count = items.count + EXCLUDED.count;

DELETE FROM items WHERE item = 'dust_mte';

UPDATE notifications SET data = jsonb_set(data, '{item}', '"dust_mite"') WHERE data->>'item' = 'dust_mte';
UPDATE notifications SET data = jsonb_set(data, '{item_lost}', '"dust_mite"') WHERE data->>'item_lost' = 'dust_mte';
UPDATE quests SET extra = 'dust_mite' WHERE extra = 'dust_mte';
