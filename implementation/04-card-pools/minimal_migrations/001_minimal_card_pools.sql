PRAGMA foreign_keys = ON;

BEGIN IMMEDIATE;

CREATE TABLE card_pools (
    pool_name TEXT PRIMARY KEY COLLATE BINARY
        CHECK (pool_name IN ('public', 'plus', 'pro_5x', 'pro_20x')),
    minimum_balance_minor INTEGER,
    CHECK (
        (pool_name = 'public' AND minimum_balance_minor IS NULL)
        OR
        (pool_name <> 'public'
         AND minimum_balance_minor IS NOT NULL
         AND minimum_balance_minor >= 0)
    )
);

CREATE TABLE cards (
    card_id TEXT PRIMARY KEY COLLATE BINARY
        CHECK (
            length(card_id) BETWEEN 1 AND 128
            AND card_id = trim(card_id)
        ),
    pool_name TEXT NOT NULL COLLATE BINARY
        REFERENCES card_pools(pool_name)
        ON UPDATE RESTRICT ON DELETE RESTRICT,
    balance_minor INTEGER
        CHECK (balance_minor IS NULL OR balance_minor >= 0),
    currency TEXT NOT NULL COLLATE BINARY
        CHECK (
            length(currency) = 3
            AND currency GLOB '[A-Z][A-Z][A-Z]'
        ),
    success_count INTEGER NOT NULL DEFAULT 0
        CHECK (success_count >= 0),
    failure_count INTEGER NOT NULL DEFAULT 0
        CHECK (failure_count >= 0),
    total_use_count INTEGER NOT NULL DEFAULT 0
        CHECK (
            total_use_count >= 0
            AND total_use_count = success_count + failure_count
        ),
    use_limit INTEGER
        CHECK (use_limit IS NULL OR use_limit >= 0),
    failure_limit INTEGER
        CHECK (failure_limit IS NULL OR failure_limit >= 0),
    occupied INTEGER NOT NULL DEFAULT 0
        CHECK (occupied IN (0, 1)),
    enabled INTEGER NOT NULL DEFAULT 1
        CHECK (enabled IN (0, 1)),
    created_at TEXT NOT NULL
        CHECK (length(trim(created_at)) > 0),
    updated_at TEXT NOT NULL
        CHECK (length(trim(updated_at)) > 0)
);

CREATE INDEX ix_cards_pool_eligibility
ON cards(
    pool_name,
    enabled,
    occupied,
    balance_minor,
    total_use_count,
    failure_count,
    card_id
);

INSERT INTO card_pools(pool_name, minimum_balance_minor) VALUES
    ('public', NULL),
    ('plus', 0),
    ('pro_5x', 0),
    ('pro_20x', 0);

PRAGMA user_version = 1;

COMMIT;
