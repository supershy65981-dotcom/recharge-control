ALTER TABLE cards ADD COLUMN use_count INTEGER NOT NULL DEFAULT 0
    CHECK (use_count >= 0);

ALTER TABLE cards ADD COLUMN max_use INTEGER NOT NULL DEFAULT 0
    CHECK (max_use >= 0);

UPDATE cards
SET use_count = success_count + failure_count,
    max_use = max_success;

ALTER TABLE reservation_results ADD COLUMN use_count_after INTEGER NOT NULL DEFAULT 0
    CHECK (use_count_after >= 0);

UPDATE reservation_results
SET use_count_after = success_count_after + failure_count_after;

ALTER TABLE resource_request_bindings RENAME TO resource_request_bindings_v1;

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
        CHECK (state IN ('active_waiting', 'superseded', 'reserved')),
    bound_at TEXT NOT NULL,
    superseded_at TEXT,
    reserved_at TEXT,
    CHECK (
        (state = 'active_waiting' AND superseded_at IS NULL AND reserved_at IS NULL)
        OR
        (state = 'superseded' AND superseded_at IS NOT NULL AND reserved_at IS NULL)
        OR
        (state = 'reserved' AND superseded_at IS NULL AND reserved_at IS NOT NULL)
    )
);

INSERT INTO resource_request_bindings (
    request_id, processing_order_ref, category, dispatch_seq,
    state, bound_at, superseded_at, reserved_at
)
SELECT
    binding.request_id,
    binding.processing_order_ref,
    binding.category,
    binding.dispatch_seq,
    CASE WHEN reservation.id IS NULL THEN 'active_waiting' ELSE 'reserved' END,
    binding.bound_at,
    NULL,
    CASE WHEN reservation.id IS NULL THEN NULL ELSE binding.bound_at END
FROM resource_request_bindings_v1 AS binding
LEFT JOIN reservations AS reservation
  ON reservation.request_id = binding.request_id
 AND reservation.processing_order_ref = binding.processing_order_ref;

DROP TABLE resource_request_bindings_v1;

CREATE UNIQUE INDEX uq_resource_request_bindings_active_order
ON resource_request_bindings(processing_order_ref)
WHERE state IN ('active_waiting', 'reserved');

CREATE INDEX ix_resource_request_bindings_order_history
ON resource_request_bindings(processing_order_ref, bound_at, request_id);

DROP INDEX ix_cards_eligibility;

CREATE INDEX ix_cards_eligibility
ON cards(pool_name, operational_state, occupied, limit_paused, balance_status,
         use_count, failure_count, balance_minor, id);

DROP TRIGGER trg_card_counters_never_decrease;

CREATE TRIGGER trg_card_counters_never_decrease
BEFORE UPDATE OF use_count, success_count, failure_count ON cards
WHEN NEW.use_count < OLD.use_count
  OR NEW.success_count < OLD.success_count
  OR NEW.failure_count < OLD.failure_count
  OR NEW.use_count <> NEW.success_count + NEW.failure_count
BEGIN
    SELECT RAISE(ABORT, 'historical counters cannot decrease or diverge');
END;

CREATE TRIGGER trg_card_usage_insert_consistent
BEFORE INSERT ON cards
WHEN NEW.use_count <> NEW.success_count + NEW.failure_count
  OR NEW.max_use <> NEW.max_success
BEGIN
    SELECT RAISE(ABORT, 'usage counters or max_use alias are inconsistent');
END;

CREATE TRIGGER trg_card_max_use_alias_update
BEFORE UPDATE OF max_use, max_success ON cards
WHEN NEW.max_use <> NEW.max_success
BEGIN
    SELECT RAISE(ABORT, 'max_success must equal max_use');
END;
