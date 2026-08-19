CREATE TABLE IF NOT EXISTS business_v2_schema_migrations (
    version INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    applied_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS business_v2_submission_sagas (
    processing_order_ref TEXT PRIMARY KEY,
    submission_idempotency_key TEXT NOT NULL UNIQUE,
    queue_request_id TEXT NOT NULL UNIQUE,
    cdk_id INTEGER NOT NULL UNIQUE,
    category TEXT NOT NULL CHECK (category IN ('plus', 'pro_5x', 'pro_20x')),
    state TEXT NOT NULL CHECK (
        state IN ('cdk_submitted', 'queue_created', 'complete')
    ),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (cdk_id) REFERENCES cdk_codes(id)
);

CREATE TABLE IF NOT EXISTS business_v2_saga_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    processing_order_ref TEXT NOT NULL,
    state TEXT NOT NULL CHECK (
        state IN ('cdk_submitted', 'queue_created', 'complete')
    ),
    created_at TEXT NOT NULL,
    UNIQUE (processing_order_ref, state),
    FOREIGN KEY (processing_order_ref)
        REFERENCES business_v2_submission_sagas(processing_order_ref)
);

CREATE TRIGGER IF NOT EXISTS business_v2_saga_identity_immutable
BEFORE UPDATE OF processing_order_ref, submission_idempotency_key,
                 queue_request_id, cdk_id, category, created_at
ON business_v2_submission_sagas
BEGIN
    SELECT RAISE(ABORT, 'business v2 saga identity is immutable');
END;

CREATE TRIGGER IF NOT EXISTS business_v2_saga_state_monotonic
BEFORE UPDATE OF state ON business_v2_submission_sagas
WHEN CASE OLD.state
         WHEN 'cdk_submitted' THEN 1
         WHEN 'queue_created' THEN 2
         WHEN 'complete' THEN 3
     END >
     CASE NEW.state
         WHEN 'cdk_submitted' THEN 1
         WHEN 'queue_created' THEN 2
         WHEN 'complete' THEN 3
     END
BEGIN
    SELECT RAISE(ABORT, 'business v2 saga state cannot regress');
END;

CREATE TRIGGER IF NOT EXISTS business_v2_saga_no_delete
BEFORE DELETE ON business_v2_submission_sagas
BEGIN
    SELECT RAISE(ABORT, 'business v2 sagas cannot be deleted');
END;

CREATE TRIGGER IF NOT EXISTS business_v2_saga_event_no_update
BEFORE UPDATE ON business_v2_saga_events
BEGIN
    SELECT RAISE(ABORT, 'business v2 saga events are immutable');
END;

CREATE TRIGGER IF NOT EXISTS business_v2_saga_event_no_delete
BEFORE DELETE ON business_v2_saga_events
BEGIN
    SELECT RAISE(ABORT, 'business v2 saga events cannot be deleted');
END;

INSERT INTO business_v2_schema_migrations(version, name, applied_at)
SELECT 1, 'submission_queue_saga', strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
WHERE NOT EXISTS (
    SELECT 1 FROM business_v2_schema_migrations WHERE version = 1
);
