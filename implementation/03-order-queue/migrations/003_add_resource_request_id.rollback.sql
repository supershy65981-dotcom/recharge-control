-- Roll back v3 only after stopping all queue writers and taking a DB copy.
-- Requires SQLite 3.35+ for ALTER TABLE ... DROP COLUMN.
PRAGMA foreign_keys = ON;
BEGIN IMMEDIATE;

CREATE TABLE IF NOT EXISTS order_queue_v3_resource_request_rollback (
    processing_order_ref TEXT PRIMARY KEY,
    resource_request_id TEXT NOT NULL,
    captured_at TEXT NOT NULL
);

INSERT INTO order_queue_v3_resource_request_rollback(
    processing_order_ref, resource_request_id, captured_at
)
SELECT processing_order_ref, resource_request_id,
       strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
FROM processing_orders
WHERE resource_request_id IS NOT NULL
ON CONFLICT(processing_order_ref) DO UPDATE SET
    resource_request_id = excluded.resource_request_id,
    captured_at = excluded.captured_at;

DROP INDEX IF EXISTS uq_processing_orders_resource_request;
ALTER TABLE processing_orders DROP COLUMN resource_request_id;
DELETE FROM order_queue_schema_migrations WHERE version = 3;

COMMIT;
PRAGMA foreign_key_check;
