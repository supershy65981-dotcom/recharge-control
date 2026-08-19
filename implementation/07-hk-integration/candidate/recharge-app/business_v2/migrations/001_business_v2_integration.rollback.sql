-- Stop all recharge-app writers and copy the isolated database before use.
-- This removes only the isolated 07 saga records. It does not undo committed
-- 01 CDK state or 03 queue state. No legacy execution row is written by v2.
PRAGMA foreign_keys = ON;
BEGIN IMMEDIATE;

DROP TRIGGER IF EXISTS business_v2_saga_event_no_delete;
DROP TRIGGER IF EXISTS business_v2_saga_event_no_update;
DROP TRIGGER IF EXISTS business_v2_saga_no_delete;
DROP TRIGGER IF EXISTS business_v2_saga_state_monotonic;
DROP TRIGGER IF EXISTS business_v2_saga_identity_immutable;
DROP TABLE IF EXISTS business_v2_saga_events;
DROP TABLE IF EXISTS business_v2_submission_sagas;
DELETE FROM business_v2_schema_migrations WHERE version IN (1, 2);
DROP TABLE IF EXISTS business_v2_schema_migrations;

COMMIT;
PRAGMA foreign_key_check;
