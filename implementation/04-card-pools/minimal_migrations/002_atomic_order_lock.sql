PRAGMA foreign_keys = ON;

BEGIN IMMEDIATE;

ALTER TABLE cards ADD COLUMN occupied_at TEXT
    CHECK (occupied_at IS NULL OR length(trim(occupied_at)) > 0);

ALTER TABLE cards ADD COLUMN processing_order_ref TEXT COLLATE BINARY
    CHECK (
        processing_order_ref IS NULL
        OR (
            length(processing_order_ref) BETWEEN 1 AND 128
            AND processing_order_ref = trim(processing_order_ref)
        )
    );

ALTER TABLE cards ADD COLUMN card_lock_ref TEXT COLLATE BINARY
    CHECK (
        card_lock_ref IS NULL
        OR (
            length(card_lock_ref) BETWEEN 1 AND 128
            AND card_lock_ref = trim(card_lock_ref)
        )
    );

ALTER TABLE cards ADD COLUMN result_pool_name TEXT COLLATE BINARY
    CHECK (
        result_pool_name IS NULL
        OR result_pool_name IN ('plus', 'pro_5x', 'pro_20x')
    );

ALTER TABLE cards ADD COLUMN result_order_ref TEXT COLLATE BINARY
    CHECK (
        result_order_ref IS NULL
        OR (
            length(result_order_ref) BETWEEN 1 AND 128
            AND result_order_ref = trim(result_order_ref)
        )
    );

ALTER TABLE cards ADD COLUMN result_lock_ref TEXT COLLATE BINARY
    CHECK (
        result_lock_ref IS NULL
        OR (
            length(result_lock_ref) BETWEEN 1 AND 128
            AND result_lock_ref = trim(result_lock_ref)
        )
    );

ALTER TABLE cards ADD COLUMN result_outcome TEXT COLLATE BINARY
    CHECK (
        result_outcome IS NULL
        OR result_outcome IN (
            'success', 'card_failure', 'session_failure',
            'provider_failure', 'unknown'
        )
    );

UPDATE cards
SET occupied_at = COALESCE(updated_at, created_at),
    processing_order_ref =
        'legacy_order_' || lower(printf('%016x', rowid)),
    card_lock_ref =
        'legacy_lock_' || lower(printf('%016x', rowid))
WHERE occupied = 1;

CREATE UNIQUE INDEX ux_cards_current_order
ON cards(processing_order_ref)
WHERE processing_order_ref IS NOT NULL;

CREATE UNIQUE INDEX ux_cards_current_lock
ON cards(card_lock_ref)
WHERE card_lock_ref IS NOT NULL;

CREATE UNIQUE INDEX ux_cards_result_order
ON cards(result_order_ref)
WHERE result_order_ref IS NOT NULL;

CREATE UNIQUE INDEX ux_cards_result_lock
ON cards(result_lock_ref)
WHERE result_lock_ref IS NOT NULL;

PRAGMA user_version = 2;

COMMIT;
