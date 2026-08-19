CREATE TABLE IF NOT EXISTS processing_orders (
    processing_order_ref TEXT NOT NULL COLLATE BINARY UNIQUE
        CHECK (length(processing_order_ref) > 0),
    cdk_code TEXT NOT NULL UNIQUE COLLATE BINARY
        CHECK (length(cdk_code) > 0),
    cdk_consumed_at TEXT NOT NULL CHECK (length(cdk_consumed_at) > 0),
    category TEXT NOT NULL COLLATE BINARY
        CHECK (category IN ('plus', 'pro_5x', 'pro_20x')),
    dispatch_seq INTEGER PRIMARY KEY AUTOINCREMENT
        CHECK (typeof(dispatch_seq) = 'integer' AND dispatch_seq > 0),
    status TEXT NOT NULL COLLATE BINARY
        CHECK (status IN (
            'waiting_resource',
            'ready_to_submit',
            'submitting',
            'provider_processing',
            'manual_review',
            'succeeded',
            'failed'
        )),
    session_json TEXT,
    session_digest TEXT NOT NULL COLLATE BINARY CHECK (
        length(session_digest) = 64 AND
        session_digest NOT GLOB '*[^0-9a-f]*'
    ),
    account_name TEXT NOT NULL CHECK (length(account_name) > 0),
    account_plan TEXT NOT NULL COLLATE BINARY CHECK (length(account_plan) > 0),
    email TEXT NOT NULL CHECK (length(email) > 0),
    result_summary TEXT CHECK (
        result_summary IS NULL OR length(result_summary) > 0
    ),
    card_lock_ref TEXT,
    create_attempted INTEGER NOT NULL DEFAULT 0
        CHECK (create_attempted IN (0, 1)),
    create_started_at_ms INTEGER
        CHECK (create_started_at_ms IS NULL OR create_started_at_ms >= 0),
    provider_order_no TEXT,
    card_key TEXT UNIQUE COLLATE BINARY,
    card_key_received_at_ms INTEGER
        CHECK (card_key_received_at_ms IS NULL OR card_key_received_at_ms >= 0),
    next_poll_at_ms INTEGER
        CHECK (next_poll_at_ms IS NULL OR next_poll_at_ms >= 0),
    poll_deadline_at_ms INTEGER
        CHECK (poll_deadline_at_ms IS NULL OR poll_deadline_at_ms >= 0),
    first_failed_at_ms INTEGER
        CHECK (first_failed_at_ms IS NULL OR first_failed_at_ms >= 0),
    failed_retry_attempt INTEGER
        CHECK (
            failed_retry_attempt IS NULL OR
            failed_retry_attempt BETWEEN 1 AND 3
        ),
    provider_retry_attempt INTEGER
        CHECK (
            provider_retry_attempt IS NULL OR
            provider_retry_attempt BETWEEN 1 AND 3
        ),
    failure_category TEXT COLLATE BINARY
        CHECK (failure_category IS NULL OR failure_category IN (
            'card', 'session', 'provider', 'unknown'
        )),
    card_outcome_reported INTEGER NOT NULL DEFAULT 0
        CHECK (card_outcome_reported IN (0, 1)),
    finished_at TEXT,
    created_at TEXT NOT NULL CHECK (length(created_at) > 0),
    updated_at TEXT NOT NULL CHECK (length(updated_at) > 0),
    CHECK (
        (status IN ('manual_review', 'succeeded', 'failed') AND
            session_json IS NULL AND result_summary IS NOT NULL) OR
        (status NOT IN ('manual_review', 'succeeded', 'failed') AND
            session_json IS NOT NULL AND length(session_json) > 0 AND
            result_summary IS NULL)
    )
);

DROP INDEX IF EXISTS idx_minimal_processing_orders_status_dispatch;
CREATE INDEX idx_minimal_processing_orders_status_dispatch
ON processing_orders(status, dispatch_seq);

DROP INDEX IF EXISTS idx_minimal_processing_orders_category_dispatch;
CREATE INDEX idx_minimal_processing_orders_category_dispatch
ON processing_orders(category, dispatch_seq);

DROP INDEX IF EXISTS uq_minimal_processing_orders_single_active;
CREATE UNIQUE INDEX uq_minimal_processing_orders_single_active
ON processing_orders((1))
WHERE status IN ('submitting', 'provider_processing', 'manual_review');

DROP TRIGGER IF EXISTS trg_minimal_processing_orders_no_identity_replace;
CREATE TRIGGER trg_minimal_processing_orders_no_identity_replace
BEFORE INSERT ON processing_orders
WHEN
    EXISTS (
        SELECT 1 FROM processing_orders
        WHERE processing_order_ref = NEW.processing_order_ref
    ) OR
    EXISTS (
        SELECT 1 FROM processing_orders
        WHERE cdk_code = NEW.cdk_code
    )
BEGIN
    SELECT RAISE(ABORT, 'order identity and consumed CDK cannot be replaced');
END;

DROP TRIGGER IF EXISTS trg_minimal_processing_orders_identity_immutable;
CREATE TRIGGER trg_minimal_processing_orders_identity_immutable
BEFORE UPDATE OF
    processing_order_ref,
    cdk_code,
    cdk_consumed_at,
    category,
    dispatch_seq,
    session_digest,
    account_name,
    account_plan,
    email,
    created_at
ON processing_orders
WHEN
    NEW.processing_order_ref IS NOT OLD.processing_order_ref OR
    NEW.cdk_code IS NOT OLD.cdk_code OR
    NEW.cdk_consumed_at IS NOT OLD.cdk_consumed_at OR
    NEW.category IS NOT OLD.category OR
    NEW.dispatch_seq IS NOT OLD.dispatch_seq OR
    NEW.session_digest IS NOT OLD.session_digest OR
    NEW.account_name IS NOT OLD.account_name OR
    NEW.account_plan IS NOT OLD.account_plan OR
    NEW.email IS NOT OLD.email OR
    NEW.created_at IS NOT OLD.created_at
BEGIN
    SELECT RAISE(ABORT, 'order identity, CDK, category, and Session digest are immutable');
END;

DROP TRIGGER IF EXISTS trg_minimal_processing_orders_session_retention;
CREATE TRIGGER trg_minimal_processing_orders_session_retention
BEFORE UPDATE OF status, session_json, session_digest
ON processing_orders
WHEN
    NEW.session_digest IS NOT OLD.session_digest OR
    (OLD.session_json IS NULL AND NEW.session_json IS NOT NULL) OR
    (OLD.session_json IS NOT NULL AND NEW.session_json IS NOT NULL AND
        NEW.session_json IS NOT OLD.session_json) OR
    (NEW.status IN ('manual_review', 'succeeded', 'failed') AND
        NEW.session_json IS NOT NULL) OR
    (NEW.status NOT IN ('manual_review', 'succeeded', 'failed') AND
        NEW.session_json IS NULL)
BEGIN
    SELECT RAISE(ABORT, 'Session raw JSON violates its active/manual/result lifecycle');
END;

DROP TRIGGER IF EXISTS trg_minimal_processing_orders_provider_ids_once;
CREATE TRIGGER trg_minimal_processing_orders_provider_ids_once
BEFORE UPDATE OF card_lock_ref, provider_order_no, card_key, card_key_received_at_ms
ON processing_orders
WHEN
    (OLD.card_lock_ref IS NOT NULL AND NEW.card_lock_ref IS NOT OLD.card_lock_ref) OR
    (OLD.provider_order_no IS NOT NULL AND NEW.provider_order_no IS NOT OLD.provider_order_no) OR
    (OLD.card_key IS NOT NULL AND NEW.card_key IS NOT OLD.card_key) OR
    (OLD.card_key_received_at_ms IS NOT NULL AND
        NEW.card_key_received_at_ms IS NOT OLD.card_key_received_at_ms)
BEGIN
    SELECT RAISE(ABORT, 'provider and card identities cannot be overwritten');
END;

DROP TRIGGER IF EXISTS trg_minimal_processing_orders_create_once;
CREATE TRIGGER trg_minimal_processing_orders_create_once
BEFORE UPDATE OF create_attempted ON processing_orders
WHEN
    NEW.create_attempted < OLD.create_attempted OR
    NEW.create_attempted > 1
BEGIN
    SELECT RAISE(ABORT, 'provider create can be attempted only once');
END;

DROP TRIGGER IF EXISTS trg_minimal_processing_orders_status_transition;
CREATE TRIGGER trg_minimal_processing_orders_status_transition
BEFORE UPDATE OF status ON processing_orders
WHEN NEW.status IS NOT OLD.status AND NOT (
    (OLD.status = 'waiting_resource' AND NEW.status = 'ready_to_submit') OR
    (OLD.status = 'ready_to_submit' AND NEW.status IN (
        'submitting', 'manual_review'
    )) OR
    (OLD.status = 'submitting' AND NEW.status IN (
        'provider_processing', 'manual_review'
    )) OR
    (OLD.status = 'provider_processing' AND NEW.status IN (
        'manual_review', 'succeeded', 'failed'
    )) OR
    (OLD.status IN (
        'waiting_resource',
        'ready_to_submit',
        'submitting',
        'provider_processing',
        'manual_review'
    ) AND NEW.status IN ('succeeded', 'failed'))
)
BEGIN
    SELECT RAISE(ABORT, 'invalid minimal order status transition');
END;

DROP TRIGGER IF EXISTS trg_minimal_processing_orders_provider_ready;
CREATE TRIGGER trg_minimal_processing_orders_provider_ready
BEFORE UPDATE OF status ON processing_orders
WHEN NEW.status = 'provider_processing' AND (
    NEW.provider_order_no IS NULL OR
    NEW.card_key IS NULL OR
    NEW.card_key_received_at_ms IS NULL OR
    NEW.next_poll_at_ms IS NULL OR
    NEW.poll_deadline_at_ms IS NULL
)
BEGIN
    SELECT RAISE(ABORT, 'provider processing requires persisted provider identity');
END;

DROP TRIGGER IF EXISTS trg_minimal_processing_orders_terminal_time;
CREATE TRIGGER trg_minimal_processing_orders_terminal_time
BEFORE UPDATE OF status ON processing_orders
WHEN NEW.status IN ('succeeded', 'failed') AND NEW.finished_at IS NULL
BEGIN
    SELECT RAISE(ABORT, 'terminal orders require finished_at');
END;

DROP TRIGGER IF EXISTS trg_minimal_processing_orders_no_delete;
CREATE TRIGGER trg_minimal_processing_orders_no_delete
BEFORE DELETE ON processing_orders
WHEN _03_order_delete_authorized() <> 1
BEGIN
    SELECT RAISE(ABORT, 'processing order deletion requires explicit authorization');
END;
