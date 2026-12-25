-- An idle database looks the same as a broken archive unless something is
-- written regularly. One row a minute is enough to tell them apart.
CREATE SCHEMA IF NOT EXISTS drill;
CREATE TABLE IF NOT EXISTS drill.heartbeat (at timestamptz PRIMARY KEY);
INSERT INTO drill.heartbeat VALUES (clock_timestamp());
DELETE FROM drill.heartbeat WHERE at < now() - interval '1 day';
