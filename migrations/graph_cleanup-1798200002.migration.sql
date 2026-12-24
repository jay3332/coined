-- Old data is now deleted once per hour by the bot, as this trigger searched the entire table whenever coins changed.
DROP TRIGGER IF EXISTS expire_graph_data_trigger ON user_coins_graph_data;
DROP FUNCTION IF EXISTS expire_graph_data();

CREATE INDEX IF NOT EXISTS user_coins_graph_data_user_id_idx ON user_coins_graph_data (user_id, timestamp);
CREATE INDEX IF NOT EXISTS user_coins_graph_data_timestamp_idx ON user_coins_graph_data (timestamp);
