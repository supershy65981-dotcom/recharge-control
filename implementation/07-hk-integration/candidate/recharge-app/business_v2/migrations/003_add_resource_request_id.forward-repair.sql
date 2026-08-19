-- Controlled forward repair for a verified v2 order-queue database only.
-- The normal entry point is OrderQueue.migrate(); do not run both concurrently.
PRAGMA foreign_keys = ON;
BEGIN IMMEDIATE;

CREATE TABLE IF NOT EXISTS order_queue_v3_resource_request_rollback (
    processing_order_ref TEXT PRIMARY KEY,
    resource_request_id TEXT NOT NULL,
    captured_at TEXT NOT NULL
);

ALTER TABLE processing_orders ADD COLUMN resource_request_id TEXT;

UPDATE processing_orders
SET resource_request_id = (
    SELECT saved.resource_request_id
    FROM order_queue_v3_resource_request_rollback AS saved
    WHERE saved.processing_order_ref = processing_orders.processing_order_ref
)
WHERE resource_request_id IS NULL
  AND EXISTS (
      SELECT 1
      FROM order_queue_v3_resource_request_rollback AS saved
      WHERE saved.processing_order_ref = processing_orders.processing_order_ref
  );

WITH latest AS (
    SELECT orders.processing_order_ref, orders.dispatch_seq,
           (
               SELECT audit.request_id
               FROM order_state_audit AS audit
               WHERE audit.processing_order_ref = orders.processing_order_ref
                 AND audit.action IN ('resource_unavailable', 'claim')
                 AND audit.new_dispatch_seq = orders.dispatch_seq
               ORDER BY audit.event_id DESC
               LIMIT 1
           ) AS legacy_request_id
    FROM processing_orders AS orders
    WHERE orders.resource_request_id IS NULL
), ranked_legacy AS (
    SELECT processing_order_ref, legacy_request_id,
           row_number() OVER (
               PARTITION BY legacy_request_id
               ORDER BY dispatch_seq ASC, processing_order_ref ASC
           ) AS legacy_rank
    FROM latest
    WHERE legacy_request_id IS NOT NULL
)
UPDATE processing_orders
SET resource_request_id = (
    SELECT ranked_legacy.legacy_request_id
    FROM ranked_legacy
    WHERE ranked_legacy.processing_order_ref = processing_orders.processing_order_ref
)
WHERE resource_request_id IS NULL
  AND EXISTS (
      SELECT 1
      FROM ranked_legacy
      WHERE ranked_legacy.processing_order_ref = processing_orders.processing_order_ref
        AND ranked_legacy.legacy_rank = 1
  );

-- Duplicate legacy command IDs came from the old scan-wide request ID. Only
-- one could have been bound by a strict 04 adapter, so rotate the duplicates.
WITH latest AS (
    SELECT orders.processing_order_ref, orders.dispatch_seq,
           (
               SELECT audit.request_id
               FROM order_state_audit AS audit
               WHERE audit.processing_order_ref = orders.processing_order_ref
                 AND audit.action IN ('resource_unavailable', 'claim')
                 AND audit.new_dispatch_seq = orders.dispatch_seq
               ORDER BY audit.event_id DESC
               LIMIT 1
           ) AS legacy_request_id
    FROM processing_orders AS orders
    WHERE orders.resource_request_id IS NULL
)
UPDATE processing_orders
SET resource_request_id = 'rrq_repair_' || lower(hex(randomblob(24)))
WHERE resource_request_id IS NULL
  AND processing_order_ref IN (
      SELECT processing_order_ref
      FROM latest
      WHERE legacy_request_id IS NOT NULL
  );

CREATE TEMP TABLE order_queue_v3_guard (
    invalid_count INTEGER NOT NULL CHECK (invalid_count = 0)
);
INSERT INTO order_queue_v3_guard(invalid_count)
SELECT COUNT(*)
FROM processing_orders
WHERE status IN ('waiting_resource', 'processing')
  AND resource_request_id IS NULL;
DROP TABLE order_queue_v3_guard;

CREATE UNIQUE INDEX uq_processing_orders_resource_request
ON processing_orders(resource_request_id)
WHERE resource_request_id IS NOT NULL;

INSERT INTO order_queue_schema_migrations(version, name, applied_at)
VALUES (
    3,
    'add_per_order_resource_request_id',
    strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
);

COMMIT;
PRAGMA foreign_key_check;
