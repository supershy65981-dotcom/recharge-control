CREATE TABLE IF NOT EXISTS card_pools (
    pool_name TEXT PRIMARY KEY
        CHECK (pool_name IN ('public', 'plus', 'pro_5x', 'pro_20x')),
    minimum_balance_minor INTEGER,
    updated_at TEXT NOT NULL,
    CHECK (
        (pool_name = 'public' AND minimum_balance_minor IS NULL)
        OR
        (pool_name <> 'public' AND minimum_balance_minor IS NOT NULL AND minimum_balance_minor >= 0)
    )
);

INSERT OR IGNORE INTO card_pools (pool_name, minimum_balance_minor, updated_at)
VALUES
    ('public', NULL, '1970-01-01T00:00:00Z'),
    ('plus', 0, '1970-01-01T00:00:00Z'),
    ('pro_5x', 0, '1970-01-01T00:00:00Z'),
    ('pro_20x', 0, '1970-01-01T00:00:00Z');

CREATE TABLE IF NOT EXISTS cards (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    resource_ref TEXT NOT NULL UNIQUE COLLATE BINARY
        CHECK (length(trim(resource_ref)) > 0),
    pool_name TEXT NOT NULL DEFAULT 'public'
        REFERENCES card_pools(pool_name),
    operational_state TEXT NOT NULL DEFAULT 'idle'
        CHECK (operational_state IN ('idle', 'maintenance', 'retired')),
    occupied INTEGER NOT NULL DEFAULT 0
        CHECK (occupied IN (0, 1)),
    balance_minor INTEGER,
    balance_status TEXT NOT NULL DEFAULT 'missing'
        CHECK (balance_status IN ('ok', 'missing', 'error')),
    balance_checked_at TEXT,
    success_count INTEGER NOT NULL DEFAULT 0
        CHECK (success_count >= 0),
    failure_count INTEGER NOT NULL DEFAULT 0
        CHECK (failure_count >= 0),
    max_success INTEGER NOT NULL
        CHECK (max_success >= 0),
    failure_limit INTEGER NOT NULL
        CHECK (failure_limit >= 0),
    limit_paused INTEGER NOT NULL DEFAULT 0
        CHECK (limit_paused IN (0, 1)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CHECK (
        (balance_status = 'ok' AND balance_minor IS NOT NULL AND balance_minor >= 0)
        OR
        (balance_status <> 'ok' AND balance_minor IS NULL)
    ),
    CHECK (
        limit_paused = 1
        OR (success_count < max_success AND failure_count < failure_limit)
    )
);

CREATE TABLE IF NOT EXISTS reservations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id TEXT NOT NULL UNIQUE COLLATE BINARY
        CHECK (length(trim(request_id)) > 0),
    processing_order_ref TEXT NOT NULL UNIQUE COLLATE BINARY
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

CREATE UNIQUE INDEX IF NOT EXISTS uq_reservations_active_card
ON reservations(card_id)
WHERE status IN ('reserved', 'pending_result');

CREATE INDEX IF NOT EXISTS ix_reservations_status_category
ON reservations(status, category, dispatch_seq);

CREATE TABLE IF NOT EXISTS resource_request_bindings (
    request_id TEXT PRIMARY KEY COLLATE BINARY
        CHECK (length(trim(request_id)) > 0),
    processing_order_ref TEXT NOT NULL UNIQUE COLLATE BINARY
        CHECK (length(trim(processing_order_ref)) > 0),
    category TEXT NOT NULL
        CHECK (category IN ('plus', 'pro_5x', 'pro_20x')),
    dispatch_seq INTEGER NOT NULL
        CHECK (dispatch_seq >= 0),
    bound_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS reservation_results (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    reservation_id INTEGER NOT NULL UNIQUE REFERENCES reservations(id),
    outcome TEXT NOT NULL CHECK (outcome IN ('success', 'failure')),
    success_count_after INTEGER NOT NULL CHECK (success_count_after >= 0),
    failure_count_after INTEGER NOT NULL CHECK (failure_count_after >= 0),
    limit_paused_after INTEGER NOT NULL CHECK (limit_paused_after IN (0, 1)),
    recorded_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS opaque_card_refs (
    card_id INTEGER PRIMARY KEY REFERENCES cards(id),
    opaque_resource_ref TEXT NOT NULL UNIQUE COLLATE BINARY
        CHECK (length(opaque_resource_ref) >= 24),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS opaque_reservation_refs (
    reservation_id INTEGER PRIMARY KEY REFERENCES reservations(id),
    opaque_reservation_ref TEXT NOT NULL UNIQUE COLLATE BINARY
        CHECK (length(opaque_reservation_ref) >= 24),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS card_pool_moves (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    card_id INTEGER NOT NULL REFERENCES cards(id),
    from_pool TEXT NOT NULL REFERENCES card_pools(pool_name),
    to_pool TEXT NOT NULL REFERENCES card_pools(pool_name),
    actor TEXT NOT NULL CHECK (length(trim(actor)) > 0),
    reason TEXT NOT NULL CHECK (length(trim(reason)) > 0),
    moved_at TEXT NOT NULL,
    CHECK (from_pool <> to_pool)
);

CREATE INDEX IF NOT EXISTS ix_card_pool_moves_card
ON card_pool_moves(card_id, id);

CREATE TABLE IF NOT EXISTS card_admin_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    card_id INTEGER REFERENCES cards(id),
    action TEXT NOT NULL CHECK (
        action IN (
            'register_card',
            'set_pool_minimum_balance',
            'update_limits',
            'recover_from_limit',
            'set_operational_state',
            'set_occupied'
        )
    ),
    actor TEXT NOT NULL CHECK (length(trim(actor)) > 0),
    reason TEXT NOT NULL CHECK (length(trim(reason)) > 0),
    details_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS event_incidents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    incident_type TEXT NOT NULL CHECK (
        incident_type IN ('category_no_eligible_card', 'card_limit_reached', 'card_balance_anomaly')
    ),
    dedup_key TEXT NOT NULL COLLATE BINARY,
    status TEXT NOT NULL DEFAULT 'open'
        CHECK (status IN ('open', 'resolved')),
    category TEXT CHECK (category IN ('plus', 'pro_5x', 'pro_20x')),
    card_id INTEGER REFERENCES cards(id),
    occurrence_count INTEGER NOT NULL DEFAULT 1
        CHECK (occurrence_count >= 1),
    opened_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    resolved_at TEXT,
    CHECK (
        (status = 'open' AND resolved_at IS NULL)
        OR
        (status = 'resolved' AND resolved_at IS NOT NULL)
    )
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_event_incidents_open
ON event_incidents(incident_type, dedup_key)
WHERE status = 'open';

CREATE TABLE IF NOT EXISTS domain_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_type TEXT NOT NULL CHECK (
        event_type IN (
            'category_no_eligible_card',
            'card_limit_reached',
            'card_balance_anomaly',
            'category_resource_recovered'
        )
    ),
    dedup_token TEXT NOT NULL UNIQUE COLLATE BINARY,
    incident_id INTEGER NOT NULL REFERENCES event_incidents(id),
    category TEXT CHECK (category IN ('plus', 'pro_5x', 'pro_20x')),
    card_id INTEGER REFERENCES cards(id),
    payload_json TEXT NOT NULL DEFAULT '{}',
    notification_state TEXT NOT NULL DEFAULT 'pending'
        CHECK (notification_state IN ('pending', 'disabled', 'mocked')),
    created_at TEXT NOT NULL,
    delivered_at TEXT
);

CREATE INDEX IF NOT EXISTS ix_domain_events_delivery
ON domain_events(notification_state, id);

CREATE INDEX IF NOT EXISTS ix_cards_eligibility
ON cards(pool_name, operational_state, occupied, limit_paused, balance_status,
         success_count, failure_count, balance_minor, id);

CREATE TRIGGER IF NOT EXISTS trg_card_counters_never_decrease
BEFORE UPDATE OF success_count, failure_count ON cards
WHEN NEW.success_count < OLD.success_count OR NEW.failure_count < OLD.failure_count
BEGIN
    SELECT RAISE(ABORT, 'historical counters cannot decrease');
END;

CREATE TRIGGER IF NOT EXISTS trg_card_pool_move_requires_idle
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

CREATE TRIGGER IF NOT EXISTS trg_reservation_category_matches_card
BEFORE INSERT ON reservations
WHEN (
    SELECT pool_name
    FROM cards
    WHERE id = NEW.card_id
) <> NEW.category
BEGIN
    SELECT RAISE(ABORT, 'reservation category does not match card pool');
END;
