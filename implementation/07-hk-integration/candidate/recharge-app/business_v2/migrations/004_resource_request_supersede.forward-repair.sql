-- Controlled v3 -> v4 repair for synthetic/offline acceptance.
-- The normal entry point is OrderQueue.migrate(); do not run both concurrently.
PRAGMA foreign_keys = ON;
BEGIN IMMEDIATE;

CREATE TABLE resource_request_bindings (
    request_id TEXT PRIMARY KEY,
    processing_order_ref TEXT NOT NULL,
    category TEXT NOT NULL CHECK (category IN ('plus', 'pro_5x', 'pro_20x')),
    dispatch_seq INTEGER NOT NULL CHECK (dispatch_seq > 0),
    state TEXT NOT NULL CHECK (state IN ('CURRENT', 'SUPERSEDED', 'RETIRED')),
    superseded_by_request_id TEXT,
    reason_code TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY(processing_order_ref)
        REFERENCES processing_orders(processing_order_ref),
    UNIQUE(request_id, processing_order_ref, category, dispatch_seq),
    FOREIGN KEY(
        superseded_by_request_id, processing_order_ref, category, dispatch_seq
    ) REFERENCES resource_request_bindings(
        request_id, processing_order_ref, category, dispatch_seq
    ) DEFERRABLE INITIALLY DEFERRED,
    CHECK (superseded_by_request_id IS NULL OR superseded_by_request_id <> request_id),
    CHECK (
        (state = 'CURRENT' AND superseded_by_request_id IS NULL)
        OR (
            state = 'SUPERSEDED'
            AND superseded_by_request_id IS NOT NULL
            AND reason_code = 'REQUEST_SUPERSEDED'
        )
        OR (
            state = 'RETIRED'
            AND superseded_by_request_id IS NULL
            AND reason_code = 'MANUAL_REQUEUE'
        )
    )
);

INSERT INTO resource_request_bindings(
    request_id, processing_order_ref, category, dispatch_seq,
    state, superseded_by_request_id, reason_code, created_at, updated_at
)
SELECT resource_request_id, processing_order_ref, category, dispatch_seq,
       'CURRENT', NULL,
       CASE
           WHEN status = 'waiting_resource' THEN 'NO_ELIGIBLE_RESOURCE'
           ELSE NULL
       END,
       strftime('%Y-%m-%dT%H:%M:%fZ', 'now'),
       strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
FROM processing_orders
WHERE resource_request_id IS NOT NULL;

CREATE UNIQUE INDEX uq_resource_request_binding_current_order
ON resource_request_bindings(processing_order_ref)
WHERE state = 'CURRENT';

CREATE INDEX idx_resource_request_binding_order_history
ON resource_request_bindings(processing_order_ref, dispatch_seq, created_at);

CREATE TRIGGER trg_resource_request_binding_identity_immutable
BEFORE UPDATE OF request_id, processing_order_ref, category, dispatch_seq, created_at
ON resource_request_bindings
BEGIN
    SELECT RAISE(ABORT, 'resource request binding identity is immutable');
END;

CREATE TRIGGER trg_resource_request_binding_state_forward_only
BEFORE UPDATE OF state ON resource_request_bindings
WHEN OLD.state <> 'CURRENT' OR NEW.state NOT IN ('SUPERSEDED', 'RETIRED')
BEGIN
    SELECT RAISE(ABORT, 'resource request binding state is forward-only');
END;

CREATE TRIGGER trg_resource_request_binding_terminal_immutable
BEFORE UPDATE ON resource_request_bindings
WHEN OLD.state IN ('SUPERSEDED', 'RETIRED')
BEGIN
    SELECT RAISE(ABORT, 'terminal resource request binding is immutable');
END;

CREATE TRIGGER trg_resource_request_binding_no_delete
BEFORE DELETE ON resource_request_bindings
BEGIN
    SELECT RAISE(ABORT, 'resource request bindings cannot be deleted');
END;

CREATE TRIGGER trg_processing_order_current_request
BEFORE UPDATE OF resource_request_id, dispatch_seq ON processing_orders
WHEN (OLD.resource_request_id IS NOT NULL AND NEW.resource_request_id IS NULL)
 OR (
     NEW.resource_request_id IS NOT NULL
     AND NOT EXISTS (
         SELECT 1 FROM resource_request_bindings AS binding
         WHERE binding.request_id = NEW.resource_request_id
           AND binding.processing_order_ref = NEW.processing_order_ref
           AND binding.category = NEW.category
           AND binding.dispatch_seq = NEW.dispatch_seq
           AND binding.state = 'CURRENT'
     )
 )
BEGIN
    SELECT RAISE(ABORT, 'processing order requires one current request binding');
END;

CREATE TEMP TABLE order_queue_v4_guard (
    invalid_count INTEGER NOT NULL CHECK (invalid_count = 0)
);
INSERT INTO order_queue_v4_guard(invalid_count)
SELECT COUNT(*)
FROM processing_orders AS orders
LEFT JOIN resource_request_bindings AS binding
  ON binding.request_id = orders.resource_request_id
 AND binding.processing_order_ref = orders.processing_order_ref
 AND binding.category = orders.category
 AND binding.dispatch_seq = orders.dispatch_seq
 AND binding.state = 'CURRENT'
WHERE orders.resource_request_id IS NOT NULL
  AND binding.request_id IS NULL;
DROP TABLE order_queue_v4_guard;

INSERT INTO order_queue_schema_migrations(version, name, applied_at)
VALUES (
    4,
    'add_resource_request_binding_lifecycle',
    strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
);

COMMIT;
PRAGMA foreign_key_check;
