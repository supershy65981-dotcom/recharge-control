DROP INDEX IF EXISTS uq_resource_request_bindings_active_order;
DROP INDEX IF EXISTS ix_resource_request_bindings_order_history;

ALTER TABLE resource_request_bindings RENAME TO resource_request_bindings_v4;

CREATE TABLE resource_request_bindings (
    request_id TEXT PRIMARY KEY COLLATE BINARY
        CHECK (length(trim(request_id)) > 0),
    processing_order_ref TEXT NOT NULL COLLATE BINARY
        CHECK (length(trim(processing_order_ref)) > 0),
    category TEXT NOT NULL
        CHECK (category IN ('plus', 'pro_5x', 'pro_20x')),
    dispatch_seq INTEGER NOT NULL
        CHECK (dispatch_seq >= 0),
    state TEXT NOT NULL DEFAULT 'active_waiting'
        CHECK (state IN (
            'active_waiting', 'reserved', 'released', 'superseded', 'retired'
        )),
    bound_at TEXT NOT NULL,
    superseded_at TEXT,
    reserved_at TEXT,
    released_at TEXT,
    retired_at TEXT,
    retired_reason TEXT,
    last_decision_reason TEXT,
    retired_successor_request_id TEXT COLLATE BINARY
        REFERENCES resource_request_bindings(request_id)
        DEFERRABLE INITIALLY DEFERRED,
    CHECK (
        (state = 'active_waiting'
         AND superseded_at IS NULL
         AND reserved_at IS NULL
         AND released_at IS NULL
         AND retired_at IS NULL
         AND retired_reason IS NULL
         AND last_decision_reason = 'NO_ELIGIBLE_RESOURCE'
         AND retired_successor_request_id IS NULL)
        OR
        (state = 'reserved'
         AND superseded_at IS NULL
         AND reserved_at IS NOT NULL
         AND released_at IS NULL
         AND retired_at IS NULL
         AND retired_reason IS NULL
         AND last_decision_reason IS NULL
         AND retired_successor_request_id IS NULL)
        OR
        (state = 'released'
         AND superseded_at IS NULL
         AND reserved_at IS NOT NULL
         AND released_at IS NOT NULL
         AND retired_at IS NULL
         AND retired_reason IS NULL
         AND last_decision_reason IS NULL
         AND retired_successor_request_id IS NULL)
        OR
        (state = 'superseded'
         AND superseded_at IS NOT NULL
         AND retired_at IS NULL
         AND retired_reason IS NULL
         AND last_decision_reason IS NULL
         AND retired_successor_request_id IS NULL)
        OR
        (state = 'retired'
         AND superseded_at IS NULL
         AND reserved_at IS NULL
         AND released_at IS NULL
         AND retired_at IS NOT NULL
         AND retired_reason = 'MANUAL_REQUEUE'
         AND last_decision_reason = 'NO_ELIGIBLE_RESOURCE'
         AND (
             retired_successor_request_id IS NULL
             OR (
                 length(trim(retired_successor_request_id)) > 0
                 AND retired_successor_request_id <> request_id
             )
         ))
    )
);

INSERT INTO resource_request_bindings (
    request_id, processing_order_ref, category, dispatch_seq, state,
    bound_at, superseded_at, reserved_at, released_at,
    retired_at, retired_reason, last_decision_reason,
    retired_successor_request_id
)
SELECT
    request_id, processing_order_ref, category, dispatch_seq, state,
    bound_at, superseded_at, reserved_at, released_at,
    NULL, NULL,
    CASE
        WHEN state = 'active_waiting' THEN 'NO_ELIGIBLE_RESOURCE'
        ELSE NULL
    END,
    NULL
FROM resource_request_bindings_v4;

DROP TABLE resource_request_bindings_v4;

CREATE UNIQUE INDEX uq_resource_request_bindings_active_order
ON resource_request_bindings(processing_order_ref)
WHERE state IN ('active_waiting', 'reserved', 'released');

CREATE UNIQUE INDEX uq_resource_request_bindings_open_retirement
ON resource_request_bindings(processing_order_ref)
WHERE state = 'retired' AND retired_successor_request_id IS NULL;

CREATE INDEX ix_resource_request_bindings_order_history
ON resource_request_bindings(processing_order_ref, bound_at, request_id);

CREATE TRIGGER trg_resource_binding_identity_immutable
BEFORE UPDATE OF request_id, processing_order_ref, category, dispatch_seq, bound_at
ON resource_request_bindings
WHEN NEW.request_id <> OLD.request_id
  OR NEW.processing_order_ref <> OLD.processing_order_ref
  OR NEW.category <> OLD.category
  OR NEW.dispatch_seq <> OLD.dispatch_seq
  OR NEW.bound_at <> OLD.bound_at
BEGIN
    SELECT RAISE(ABORT, 'resource request binding identity is immutable');
END;

CREATE TRIGGER trg_resource_binding_state_transition
BEFORE UPDATE OF state ON resource_request_bindings
WHEN NEW.state <> OLD.state
 AND NOT (
     (OLD.state = 'active_waiting' AND NEW.state IN ('reserved', 'retired'))
     OR (OLD.state = 'reserved' AND NEW.state = 'released')
     OR (OLD.state = 'released' AND NEW.state = 'superseded')
 )
BEGIN
    SELECT RAISE(ABORT, 'invalid resource request binding transition');
END;

CREATE TRIGGER trg_resource_binding_terminal_audit_immutable
BEFORE UPDATE OF superseded_at, reserved_at, released_at,
                 retired_at, retired_reason, last_decision_reason
ON resource_request_bindings
WHEN OLD.state IN ('superseded', 'retired')
 AND (
     NEW.superseded_at IS NOT OLD.superseded_at
     OR NEW.reserved_at IS NOT OLD.reserved_at
     OR NEW.released_at IS NOT OLD.released_at
     OR NEW.retired_at IS NOT OLD.retired_at
     OR NEW.retired_reason IS NOT OLD.retired_reason
     OR NEW.last_decision_reason IS NOT OLD.last_decision_reason
 )
BEGIN
    SELECT RAISE(ABORT, 'terminal binding audit is immutable');
END;

CREATE TRIGGER trg_resource_binding_history_no_delete
BEFORE DELETE ON resource_request_bindings
BEGIN
    SELECT RAISE(ABORT, 'resource request binding history is permanent');
END;

CREATE TRIGGER trg_retired_successor_consistent
BEFORE UPDATE OF retired_successor_request_id ON resource_request_bindings
WHEN NEW.retired_successor_request_id IS NOT NULL
BEGIN
    SELECT CASE WHEN OLD.state <> 'retired'
        OR OLD.retired_successor_request_id IS NOT NULL
        OR NOT EXISTS (
            SELECT 1
            FROM resource_request_bindings AS successor
            WHERE successor.request_id = NEW.retired_successor_request_id
              AND successor.processing_order_ref = OLD.processing_order_ref
              AND successor.category = OLD.category
              AND successor.dispatch_seq <> OLD.dispatch_seq
        )
    THEN RAISE(ABORT, 'invalid retired binding successor') END;
END;

CREATE TRIGGER trg_retired_successor_immutable
BEFORE UPDATE OF retired_successor_request_id ON resource_request_bindings
WHEN OLD.retired_successor_request_id IS NOT NULL
 AND NEW.retired_successor_request_id IS NOT OLD.retired_successor_request_id
BEGIN
    SELECT RAISE(ABORT, 'retired binding successor is immutable');
END;

CREATE TRIGGER trg_reservation_result_usage_insert_consistent
BEFORE INSERT ON reservation_results
WHEN NEW.use_count_after <> NEW.success_count_after
BEGIN
    SELECT RAISE(ABORT, 'result use_count must equal success_count');
END;

CREATE TRIGGER trg_reservation_result_usage_update_consistent
BEFORE UPDATE OF use_count_after, success_count_after ON reservation_results
WHEN NEW.use_count_after <> NEW.success_count_after
BEGIN
    SELECT RAISE(ABORT, 'result use_count must equal success_count');
END;
