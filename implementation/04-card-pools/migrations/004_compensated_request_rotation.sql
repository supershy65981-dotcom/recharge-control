PRAGMA defer_foreign_keys = ON;

DROP TRIGGER IF EXISTS trg_card_pool_move_requires_idle;
DROP TRIGGER IF EXISTS trg_reservation_category_matches_card;
DROP INDEX IF EXISTS uq_reservations_active_card;
DROP INDEX IF EXISTS ix_reservations_status_category;

ALTER TABLE reservation_results RENAME TO reservation_results_v3;
ALTER TABLE opaque_reservation_refs RENAME TO opaque_reservation_refs_v3;
ALTER TABLE reservations RENAME TO reservations_v3;

CREATE TABLE reservations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id TEXT NOT NULL UNIQUE COLLATE BINARY
        CHECK (length(trim(request_id)) > 0),
    processing_order_ref TEXT NOT NULL COLLATE BINARY
        CHECK (length(trim(processing_order_ref)) > 0),
    category TEXT NOT NULL
        CHECK (category IN ('plus', 'pro_5x', 'pro_20x')),
    dispatch_seq INTEGER NOT NULL
        CHECK (dispatch_seq >= 0),
    card_id INTEGER NOT NULL REFERENCES cards(id),
    status TEXT NOT NULL DEFAULT 'reserved'
        CHECK (status IN ('reserved', 'pending_result', 'released', 'completed')),
    reserved_at TEXT NOT NULL,
    pending_result_at TEXT,
    released_at TEXT,
    completed_at TEXT,
    CHECK (
        (status = 'reserved' AND pending_result_at IS NULL AND released_at IS NULL AND completed_at IS NULL)
        OR
        (status = 'pending_result' AND pending_result_at IS NOT NULL AND released_at IS NULL AND completed_at IS NULL)
        OR
        (status = 'released' AND released_at IS NOT NULL AND completed_at IS NULL)
        OR
        (status = 'completed' AND pending_result_at IS NOT NULL
         AND released_at IS NOT NULL AND completed_at IS NOT NULL)
    )
);

INSERT INTO reservations (
    id, request_id, processing_order_ref, category, dispatch_seq, card_id,
    status, reserved_at, pending_result_at, released_at, completed_at
)
SELECT
    id, request_id, processing_order_ref, category, dispatch_seq, card_id,
    status, reserved_at, pending_result_at, released_at, completed_at
FROM reservations_v3;

CREATE UNIQUE INDEX uq_reservations_active_card
ON reservations(card_id)
WHERE status IN ('reserved', 'pending_result');

CREATE UNIQUE INDEX uq_reservations_active_order
ON reservations(processing_order_ref)
WHERE status IN ('reserved', 'pending_result');

CREATE INDEX ix_reservations_status_category
ON reservations(status, category, dispatch_seq);

CREATE TABLE reservation_results (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    reservation_id INTEGER NOT NULL UNIQUE REFERENCES reservations(id),
    outcome TEXT NOT NULL CHECK (outcome IN ('success', 'failure')),
    success_count_after INTEGER NOT NULL CHECK (success_count_after >= 0),
    failure_count_after INTEGER NOT NULL CHECK (failure_count_after >= 0),
    limit_paused_after INTEGER NOT NULL CHECK (limit_paused_after IN (0, 1)),
    recorded_at TEXT NOT NULL,
    use_count_after INTEGER NOT NULL CHECK (use_count_after >= 0)
);

INSERT INTO reservation_results (
    id, reservation_id, outcome, success_count_after, failure_count_after,
    limit_paused_after, recorded_at, use_count_after
)
SELECT
    id, reservation_id, outcome, success_count_after, failure_count_after,
    limit_paused_after, recorded_at, use_count_after
FROM reservation_results_v3;

CREATE TABLE opaque_reservation_refs (
    reservation_id INTEGER PRIMARY KEY REFERENCES reservations(id),
    opaque_reservation_ref TEXT NOT NULL UNIQUE COLLATE BINARY
        CHECK (length(opaque_reservation_ref) >= 24),
    created_at TEXT NOT NULL
);

INSERT INTO opaque_reservation_refs (
    reservation_id, opaque_reservation_ref, created_at
)
SELECT reservation_id, opaque_reservation_ref, created_at
FROM opaque_reservation_refs_v3;

DROP TABLE reservation_results_v3;
DROP TABLE opaque_reservation_refs_v3;
DROP TABLE reservations_v3;

CREATE TRIGGER trg_card_pool_move_requires_idle
BEFORE UPDATE OF pool_name ON cards
WHEN NEW.pool_name <> OLD.pool_name
BEGIN
    SELECT CASE
        WHEN OLD.operational_state <> 'idle' THEN
            RAISE(ABORT, 'card is not idle')
        WHEN OLD.occupied <> 0 THEN
            RAISE(ABORT, 'card is occupied')
        WHEN EXISTS (
            SELECT 1
            FROM reservations AS r
            WHERE r.card_id = OLD.id
              AND r.status IN ('reserved', 'pending_result')
        ) THEN
            RAISE(ABORT, 'card has an active lease or pending result')
    END;
END;

CREATE TRIGGER trg_reservation_category_matches_card
BEFORE INSERT ON reservations
WHEN (
    SELECT pool_name
    FROM cards
    WHERE id = NEW.card_id
) <> NEW.category
BEGIN
    SELECT RAISE(ABORT, 'reservation category does not match card pool');
END;

DROP INDEX IF EXISTS uq_resource_request_bindings_active_order;
DROP INDEX IF EXISTS ix_resource_request_bindings_order_history;
ALTER TABLE resource_request_bindings RENAME TO resource_request_bindings_v3;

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
        CHECK (state IN ('active_waiting', 'reserved', 'released', 'superseded')),
    bound_at TEXT NOT NULL,
    superseded_at TEXT,
    reserved_at TEXT,
    released_at TEXT,
    CHECK (
        (state = 'active_waiting' AND superseded_at IS NULL
         AND reserved_at IS NULL AND released_at IS NULL)
        OR
        (state = 'reserved' AND superseded_at IS NULL
         AND reserved_at IS NOT NULL AND released_at IS NULL)
        OR
        (state = 'released' AND superseded_at IS NULL
         AND reserved_at IS NOT NULL AND released_at IS NOT NULL)
        OR
        (state = 'superseded' AND superseded_at IS NOT NULL)
    )
);

INSERT INTO resource_request_bindings (
    request_id, processing_order_ref, category, dispatch_seq, state,
    bound_at, superseded_at, reserved_at, released_at
)
SELECT
    binding.request_id,
    binding.processing_order_ref,
    binding.category,
    binding.dispatch_seq,
    CASE
        WHEN binding.state = 'reserved' AND reservation.status = 'released'
            THEN 'released'
        ELSE binding.state
    END,
    binding.bound_at,
    binding.superseded_at,
    binding.reserved_at,
    CASE
        WHEN binding.state = 'reserved' AND reservation.status = 'released'
            THEN reservation.released_at
        ELSE NULL
    END
FROM resource_request_bindings_v3 AS binding
LEFT JOIN reservations AS reservation
  ON reservation.request_id = binding.request_id;

DROP TABLE resource_request_bindings_v3;

CREATE UNIQUE INDEX uq_resource_request_bindings_active_order
ON resource_request_bindings(processing_order_ref)
WHERE state IN ('active_waiting', 'reserved', 'released');

CREATE INDEX ix_resource_request_bindings_order_history
ON resource_request_bindings(processing_order_ref, bound_at, request_id);
