PRAGMA recursive_triggers = ON;

BEGIN IMMEDIATE;

CREATE TABLE IF NOT EXISTS cdks (
    id INTEGER PRIMARY KEY,
    code TEXT NOT NULL COLLATE BINARY UNIQUE,
    category TEXT NOT NULL COLLATE BINARY CHECK (
        category IN ('plus', 'pro_5x', 'pro_20x')
    ),
    status TEXT NOT NULL COLLATE BINARY DEFAULT 'unused' CHECK (
        status IN (
            'unused', 'submitted', 'processing',
            'manual_required', 'success', 'failed'
        )
    ),

    issued_at TEXT,
    issued_to TEXT COLLATE BINARY,
    issue_note TEXT,
    issue_source TEXT COLLATE BINARY CHECK (
        issue_source IN ('manual', 'store')
    ),
    issue_batch_ref TEXT COLLATE BINARY,
    issue_item_no INTEGER,

    store_order_ref TEXT COLLATE BINARY,
    store_order_item_no INTEGER,
    reserved_at TEXT,
    reserved_until TEXT,
    store_batch_ref TEXT COLLATE BINARY,
    store_generation INTEGER,
    store_issue_event_id TEXT COLLATE BINARY,
    store_issue_finalized_at TEXT,
    last_store_release_order_ref TEXT COLLATE BINARY,
    last_store_release_event_id TEXT COLLATE BINARY,
    last_store_released_at TEXT,
    last_store_release_item_no INTEGER,

    processing_order_ref TEXT COLLATE BINARY UNIQUE,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    submitted_at TEXT,
    processing_at TEXT,
    manual_required_at TEXT,
    success_at TEXT,
    failed_at TEXT,
    failure_reason TEXT,

    UNIQUE (issue_source, issue_batch_ref, issue_item_no),
    UNIQUE (store_order_ref, store_order_item_no),

    CHECK (length(code) > 0 AND code = trim(code)),
    CHECK (issued_to IS NULL OR (length(issued_to) > 0 AND issued_to = trim(issued_to))),
    CHECK (issue_batch_ref IS NULL OR (
        length(issue_batch_ref) > 0 AND issue_batch_ref = trim(issue_batch_ref)
    )),
    CHECK (store_order_ref IS NULL OR (
        length(store_order_ref) > 0 AND store_order_ref = trim(store_order_ref)
    )),
    CHECK (store_batch_ref IS NULL OR (
        length(store_batch_ref) > 0 AND store_batch_ref = trim(store_batch_ref)
    )),
    CHECK (store_issue_event_id IS NULL OR (
        length(store_issue_event_id) > 0 AND
        store_issue_event_id = trim(store_issue_event_id)
    )),
    CHECK (last_store_release_order_ref IS NULL OR (
        length(last_store_release_order_ref) > 0 AND
        last_store_release_order_ref = trim(last_store_release_order_ref)
    )),
    CHECK (last_store_release_event_id IS NULL OR (
        length(last_store_release_event_id) > 0 AND
        last_store_release_event_id = trim(last_store_release_event_id)
    )),
    CHECK (processing_order_ref IS NULL OR (
        length(processing_order_ref) > 0 AND processing_order_ref = trim(processing_order_ref)
    )),
    CHECK (failure_reason IS NULL OR (
        length(failure_reason) > 0 AND failure_reason = trim(failure_reason)
    )),

    CHECK (
        (issued_at IS NULL AND issued_to IS NULL AND issue_note IS NULL AND
            issue_source IS NULL AND issue_batch_ref IS NULL AND issue_item_no IS NULL) OR
        (issued_at IS NOT NULL AND issued_to IS NOT NULL AND
            issue_source IS NOT NULL AND issue_batch_ref IS NOT NULL AND
            issue_item_no IS NOT NULL AND issue_item_no > 0)
    ),
    CHECK (
        issue_source <> 'store' OR (
            issue_note = '商城自动发货'
        )
    ),
    CHECK (
        (store_order_ref IS NULL AND store_order_item_no IS NULL AND
            reserved_at IS NULL AND reserved_until IS NULL) OR
        (store_order_ref IS NOT NULL AND store_order_item_no IS NOT NULL AND
            store_order_item_no > 0 AND reserved_at IS NOT NULL AND
            reserved_until IS NOT NULL AND
            length(reserved_at) = 27 AND length(reserved_until) = 27 AND
            reserved_at GLOB
                '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9].[0-9][0-9][0-9][0-9][0-9][0-9]Z' AND
            reserved_until GLOB
                '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9].[0-9][0-9][0-9][0-9][0-9][0-9]Z' AND
            julianday(reserved_at) IS NOT NULL AND
            julianday(reserved_until) IS NOT NULL AND
            substr(reserved_at, 20, 7) = substr(reserved_until, 20, 7) AND
            abs(
                (julianday(reserved_until) - julianday(reserved_at)) * 86400.0
                - 300.0
            ) < 0.0001)
    ),
    CHECK (
        (store_batch_ref IS NULL AND store_generation IS NULL) OR
        (store_batch_ref IS NOT NULL AND store_generation IS NOT NULL AND
            store_generation > 0)
    ),
    CHECK (
        (store_issue_event_id IS NULL AND store_issue_finalized_at IS NULL) OR
        (store_issue_event_id IS NOT NULL AND
            store_issue_finalized_at IS NOT NULL AND
            issued_at IS NOT NULL AND issue_source = 'store' AND
            store_batch_ref = issue_batch_ref COLLATE BINARY AND
            store_issue_finalized_at = issued_at)
    ),
    CHECK (
        (last_store_release_order_ref IS NULL AND
            last_store_release_event_id IS NULL AND
            last_store_released_at IS NULL AND
            last_store_release_item_no IS NULL) OR
        (last_store_release_order_ref IS NOT NULL AND
            last_store_release_event_id IS NOT NULL AND
            last_store_released_at IS NOT NULL AND
            last_store_release_item_no IS NOT NULL AND
            last_store_release_item_no > 0)
    ),
    CHECK (
        store_order_ref IS NULL OR store_batch_ref IS NULL OR
        store_generation = 1
    ),
    CHECK (issued_at IS NULL OR store_order_ref IS NULL),
    CHECK (store_order_ref IS NULL OR (status = 'unused' AND issued_at IS NULL)),

    CHECK (
        (status = 'unused' AND processing_order_ref IS NULL AND
            submitted_at IS NULL AND processing_at IS NULL AND
            manual_required_at IS NULL AND success_at IS NULL AND
            failed_at IS NULL AND failure_reason IS NULL) OR
        (status = 'submitted' AND processing_order_ref IS NOT NULL AND
            issued_at IS NOT NULL AND submitted_at IS NOT NULL AND
            processing_at IS NULL AND manual_required_at IS NULL AND
            success_at IS NULL AND failed_at IS NULL AND failure_reason IS NULL) OR
        (status = 'processing' AND processing_order_ref IS NOT NULL AND
            issued_at IS NOT NULL AND submitted_at IS NOT NULL AND
            processing_at IS NOT NULL AND success_at IS NULL AND
            failed_at IS NULL AND failure_reason IS NULL) OR
        (status = 'manual_required' AND processing_order_ref IS NOT NULL AND
            issued_at IS NOT NULL AND submitted_at IS NOT NULL AND
            manual_required_at IS NOT NULL AND success_at IS NULL AND
            failed_at IS NULL AND failure_reason IS NULL) OR
        (status = 'success' AND processing_order_ref IS NOT NULL AND
            issued_at IS NOT NULL AND submitted_at IS NOT NULL AND
            success_at IS NOT NULL AND failed_at IS NULL AND failure_reason IS NULL) OR
        (status = 'failed' AND processing_order_ref IS NOT NULL AND
            issued_at IS NOT NULL AND submitted_at IS NOT NULL AND
            failed_at IS NOT NULL AND failure_reason IS NOT NULL AND
            success_at IS NULL)
    )
);

CREATE INDEX IF NOT EXISTS ix_cdks_category_status_id
ON cdks(category, status, id);

CREATE INDEX IF NOT EXISTS ix_cdks_inventory
ON cdks(category, status, issued_at, reserved_until, id);

CREATE INDEX IF NOT EXISTS ix_cdks_store_order
ON cdks(store_order_ref, store_order_item_no, id);

CREATE INDEX IF NOT EXISTS ix_cdks_issue_batch
ON cdks(issue_source, issue_batch_ref, issue_item_no, id);

CREATE INDEX IF NOT EXISTS ix_cdks_store_issue_order
ON cdks(issue_source, issued_to, store_generation, issue_item_no, id);

CREATE INDEX IF NOT EXISTS ix_cdks_last_store_release
ON cdks(last_store_release_order_ref, last_store_release_item_no, id);

CREATE TRIGGER IF NOT EXISTS cdks_immutable_identity
BEFORE UPDATE ON cdks
WHEN NEW.id IS NOT OLD.id
  OR NEW.code IS NOT OLD.code
  OR NEW.category IS NOT OLD.category
  OR NEW.created_at IS NOT OLD.created_at
BEGIN
    SELECT RAISE(ABORT, 'CDK identity and category are immutable');
END;

CREATE TRIGGER IF NOT EXISTS cdks_immutable_issue
BEFORE UPDATE ON cdks
WHEN OLD.issued_at IS NOT NULL AND (
    NEW.issued_at IS NOT OLD.issued_at OR
    NEW.issued_to IS NOT OLD.issued_to OR
    NEW.issue_note IS NOT OLD.issue_note OR
    NEW.issue_source IS NOT OLD.issue_source OR
    NEW.issue_batch_ref IS NOT OLD.issue_batch_ref OR
    NEW.issue_item_no IS NOT OLD.issue_item_no OR
    NEW.store_batch_ref IS NOT OLD.store_batch_ref OR
    NEW.store_generation IS NOT OLD.store_generation OR
    NEW.store_issue_event_id IS NOT OLD.store_issue_event_id OR
    NEW.store_issue_finalized_at IS NOT OLD.store_issue_finalized_at OR
    NEW.last_store_release_order_ref IS NOT OLD.last_store_release_order_ref OR
    NEW.last_store_release_event_id IS NOT OLD.last_store_release_event_id OR
    NEW.last_store_released_at IS NOT OLD.last_store_released_at OR
    NEW.last_store_release_item_no IS NOT OLD.last_store_release_item_no
)
BEGIN
    SELECT RAISE(ABORT, 'CDK issuance is immutable');
END;

CREATE TRIGGER IF NOT EXISTS cdks_immutable_processing_binding
BEFORE UPDATE ON cdks
WHEN (OLD.processing_order_ref IS NOT NULL AND
        NEW.processing_order_ref IS NOT OLD.processing_order_ref)
  OR (OLD.submitted_at IS NOT NULL AND NEW.submitted_at IS NOT OLD.submitted_at)
  OR (OLD.failed_at IS NOT NULL AND (
        NEW.failed_at IS NOT OLD.failed_at OR
        NEW.failure_reason IS NOT OLD.failure_reason
  ))
BEGIN
    SELECT RAISE(ABORT, 'CDK processing binding is immutable');
END;

CREATE TRIGGER IF NOT EXISTS cdks_legal_status_transition
BEFORE UPDATE OF status ON cdks
WHEN NEW.status <> OLD.status
 AND NOT (
    (OLD.status = 'unused' AND NEW.status = 'submitted') OR
    (OLD.status = 'submitted' AND NEW.status IN ('processing', 'manual_required', 'failed')) OR
    (OLD.status = 'processing' AND NEW.status IN ('manual_required', 'success', 'failed')) OR
    (OLD.status = 'manual_required' AND NEW.status IN ('processing', 'success', 'failed'))
 )
BEGIN
    SELECT RAISE(ABORT, 'illegal CDK status transition');
END;

CREATE TRIGGER IF NOT EXISTS cdks_store_group_consistent_insert
BEFORE INSERT ON cdks
WHEN NEW.store_order_ref IS NOT NULL AND EXISTS (
    SELECT 1 FROM cdks
    WHERE store_order_ref = NEW.store_order_ref COLLATE BINARY
      AND (category IS NOT NEW.category OR
           reserved_at IS NOT NEW.reserved_at OR
           reserved_until IS NOT NEW.reserved_until OR
           store_batch_ref IS NOT NEW.store_batch_ref OR
           store_generation IS NOT NEW.store_generation)
)
BEGIN
    SELECT RAISE(ABORT, 'store reservation batch is inconsistent');
END;

CREATE TRIGGER IF NOT EXISTS cdks_store_group_consistent_update
BEFORE UPDATE OF store_order_ref, store_order_item_no, reserved_at, reserved_until,
    store_batch_ref, store_generation ON cdks
WHEN NEW.store_order_ref IS NOT NULL AND EXISTS (
    SELECT 1 FROM cdks
    WHERE store_order_ref = NEW.store_order_ref COLLATE BINARY
      AND id <> OLD.id
      AND (category IS NOT NEW.category OR
           reserved_at IS NOT NEW.reserved_at OR
           reserved_until IS NOT NEW.reserved_until OR
           store_batch_ref IS NOT NEW.store_batch_ref OR
           store_generation IS NOT NEW.store_generation)
)
BEGIN
    SELECT RAISE(ABORT, 'store reservation batch is inconsistent');
END;

CREATE TRIGGER IF NOT EXISTS cdks_issue_group_consistent_insert
BEFORE INSERT ON cdks
WHEN NEW.issue_source IS NOT NULL AND EXISTS (
    SELECT 1 FROM cdks
    WHERE issue_source = NEW.issue_source COLLATE BINARY
      AND issue_batch_ref = NEW.issue_batch_ref COLLATE BINARY
      AND (category IS NOT NEW.category OR
           issued_at IS NOT NEW.issued_at OR
           issued_to IS NOT NEW.issued_to OR
           issue_note IS NOT NEW.issue_note OR
           store_generation IS NOT NEW.store_generation OR
           store_issue_event_id IS NOT NEW.store_issue_event_id OR
           store_issue_finalized_at IS NOT NEW.store_issue_finalized_at)
)
BEGIN
    SELECT RAISE(ABORT, 'issuance batch is inconsistent');
END;

CREATE TRIGGER IF NOT EXISTS cdks_issue_group_consistent_update
BEFORE UPDATE OF issued_at, issued_to, issue_note, issue_source, issue_batch_ref,
    issue_item_no, store_generation, store_issue_event_id,
    store_issue_finalized_at ON cdks
WHEN NEW.issue_source IS NOT NULL AND EXISTS (
    SELECT 1 FROM cdks
    WHERE issue_source = NEW.issue_source COLLATE BINARY
      AND issue_batch_ref = NEW.issue_batch_ref COLLATE BINARY
      AND id <> OLD.id
      AND (category IS NOT NEW.category OR
           issued_at IS NOT NEW.issued_at OR
           issued_to IS NOT NEW.issued_to OR
           issue_note IS NOT NEW.issue_note OR
           store_generation IS NOT NEW.store_generation OR
           store_issue_event_id IS NOT NEW.store_issue_event_id OR
           store_issue_finalized_at IS NOT NEW.store_issue_finalized_at)
)
BEGIN
    SELECT RAISE(ABORT, 'issuance batch is inconsistent');
END;

CREATE TRIGGER IF NOT EXISTS cdks_prevent_replace
BEFORE INSERT ON cdks
WHEN EXISTS (
    SELECT 1 FROM cdks
    WHERE id = NEW.id OR code = NEW.code COLLATE BINARY
       OR (NEW.processing_order_ref IS NOT NULL AND
           processing_order_ref = NEW.processing_order_ref COLLATE BINARY)
       OR (NEW.issue_source IS NOT NULL AND
           issue_source = NEW.issue_source COLLATE BINARY AND
           issue_batch_ref = NEW.issue_batch_ref COLLATE BINARY AND
           issue_item_no = NEW.issue_item_no)
       OR (NEW.store_order_ref IS NOT NULL AND
           store_order_ref = NEW.store_order_ref COLLATE BINARY AND
           store_order_item_no = NEW.store_order_item_no)
)
BEGIN
    SELECT RAISE(ABORT, 'existing CDK must not be replaced');
END;

CREATE TRIGGER IF NOT EXISTS cdks_prevent_update_replace
BEFORE UPDATE ON cdks
WHEN EXISTS (
    SELECT 1 FROM cdks
    WHERE id <> OLD.id AND (
        id = NEW.id OR code = NEW.code COLLATE BINARY
        OR (NEW.processing_order_ref IS NOT NULL AND
            processing_order_ref = NEW.processing_order_ref COLLATE BINARY)
        OR (NEW.issue_source IS NOT NULL AND
            issue_source = NEW.issue_source COLLATE BINARY AND
            issue_batch_ref = NEW.issue_batch_ref COLLATE BINARY AND
            issue_item_no = NEW.issue_item_no)
        OR (NEW.store_order_ref IS NOT NULL AND
            store_order_ref = NEW.store_order_ref COLLATE BINARY AND
            store_order_item_no = NEW.store_order_item_no)
    )
)
BEGIN
    SELECT RAISE(ABORT, 'existing CDK must not be replaced by update');
END;

CREATE TRIGGER IF NOT EXISTS cdks_controlled_delete
BEFORE DELETE ON cdks
WHEN cdk_delete_authorized(
    OLD.id, OLD.status, OLD.processing_order_ref, OLD.updated_at
) <> 1
BEGIN
    SELECT RAISE(ABORT, 'CDK deletion requires domain authorization');
END;

COMMIT;
