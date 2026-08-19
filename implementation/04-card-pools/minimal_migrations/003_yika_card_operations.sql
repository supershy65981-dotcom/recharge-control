PRAGMA foreign_keys = ON;

BEGIN IMMEDIATE;

ALTER TABLE cards ADD COLUMN available_balance_minor INTEGER
    CHECK (available_balance_minor IS NULL OR available_balance_minor >= 0);

ALTER TABLE cards ADD COLUMN frozen_balance_minor INTEGER
    CHECK (frozen_balance_minor IS NULL OR frozen_balance_minor >= 0);

ALTER TABLE cards ADD COLUMN balance_checked_at TEXT
    CHECK (balance_checked_at IS NULL OR length(trim(balance_checked_at)) > 0);

ALTER TABLE cards ADD COLUMN ledger_updated_at TEXT
    CHECK (ledger_updated_at IS NULL OR length(trim(ledger_updated_at)) > 0);

ALTER TABLE cards ADD COLUMN yika_status TEXT NOT NULL DEFAULT 'UNKNOWN'
    COLLATE BINARY
    CHECK (
        yika_status IN (
            'UNKNOWN', 'PENDING', 'ACTIVE', 'FROZEN', 'CANCELED', 'FAILED'
        )
    );

CREATE TABLE yika_card_operations (
    operation_id TEXT PRIMARY KEY COLLATE BINARY
        CHECK (
            length(operation_id) BETWEEN 1 AND 128
            AND operation_id = trim(operation_id)
        ),
    -- The application generates exactly yik_ plus 48 lowercase hex digits.
    -- This wider check is only a storage-defense boundary for inspected data.
    idempotency_key TEXT NOT NULL UNIQUE COLLATE BINARY
        CHECK (
            length(idempotency_key) BETWEEN 8 AND 200
            AND idempotency_key = trim(idempotency_key)
        ),
    operation_type TEXT NOT NULL COLLATE BINARY
        CHECK (
            operation_type IN (
                'OPEN_CARD', 'RECHARGE', 'REFUND',
                'FREEZE', 'UNFREEZE', 'LIMIT_UPDATE'
            )
        ),
    card_id TEXT COLLATE BINARY
        REFERENCES cards(card_id)
        ON UPDATE RESTRICT ON DELETE RESTRICT,
    status TEXT NOT NULL COLLATE BINARY
        CHECK (
            status IN (
                'UNCERTAIN', 'PENDING', 'SUCCEEDED', 'FAILED', 'MANUAL_REVIEW'
            )
        ),
    attempt_count INTEGER NOT NULL
        CHECK (attempt_count IN (1, 2)),
    provider_order_id TEXT COLLATE BINARY
        CHECK (
            provider_order_id IS NULL
            OR (
                length(provider_order_id) BETWEEN 1 AND 128
                AND provider_order_id = trim(provider_order_id)
            )
        ),
    provider_request_id TEXT COLLATE BINARY
        CHECK (
            provider_request_id IS NULL
            OR (
                length(provider_request_id) BETWEEN 1 AND 128
                AND provider_request_id = trim(provider_request_id)
            )
        ),
    amount_minor INTEGER
        CHECK (amount_minor IS NULL OR amount_minor >= 0),
    card_bin_code TEXT COLLATE BINARY
        CHECK (
            card_bin_code IS NULL
            OR (
                length(card_bin_code) BETWEEN 1 AND 32
                AND card_bin_code = trim(card_bin_code)
            )
        ),
    per_transaction_limit_minor INTEGER
        CHECK (
            per_transaction_limit_minor IS NULL
            OR per_transaction_limit_minor >= 0
        ),
    daily_limit_minor INTEGER
        CHECK (daily_limit_minor IS NULL OR daily_limit_minor >= 0),
    monthly_limit_minor INTEGER
        CHECK (monthly_limit_minor IS NULL OR monthly_limit_minor >= 0),
    accepted_at TEXT
        CHECK (accepted_at IS NULL OR length(trim(accepted_at)) > 0),
    created_at TEXT NOT NULL
        CHECK (length(trim(created_at)) > 0),
    updated_at TEXT NOT NULL
        CHECK (length(trim(updated_at)) > 0),
    CHECK (status <> 'PENDING' OR provider_order_id IS NOT NULL),
    CHECK (
        operation_type <> 'OPEN_CARD'
        OR status <> 'SUCCEEDED'
        OR card_id IS NOT NULL
    ),
    CHECK (
        (operation_type = 'OPEN_CARD'
         AND card_bin_code IS NOT NULL
         AND per_transaction_limit_minor IS NULL
         AND daily_limit_minor IS NULL
         AND monthly_limit_minor IS NULL)
        OR
        (operation_type IN ('RECHARGE', 'REFUND')
         AND card_id IS NOT NULL
         AND amount_minor IS NOT NULL
         AND card_bin_code IS NULL
         AND per_transaction_limit_minor IS NULL
         AND daily_limit_minor IS NULL
         AND monthly_limit_minor IS NULL)
        OR
        (operation_type IN ('FREEZE', 'UNFREEZE')
         AND card_id IS NOT NULL
         AND amount_minor IS NULL
         AND card_bin_code IS NULL
         AND per_transaction_limit_minor IS NULL
         AND daily_limit_minor IS NULL
         AND monthly_limit_minor IS NULL)
        OR
        (operation_type = 'LIMIT_UPDATE'
         AND card_id IS NOT NULL
         AND amount_minor IS NULL
         AND card_bin_code IS NULL
         AND per_transaction_limit_minor IS NOT NULL
         AND daily_limit_minor IS NOT NULL
         AND monthly_limit_minor IS NOT NULL)
    )
);

CREATE UNIQUE INDEX ux_yika_card_operations_active_card
ON yika_card_operations(card_id)
WHERE card_id IS NOT NULL
  AND status IN ('UNCERTAIN', 'PENDING', 'MANUAL_REVIEW');

CREATE UNIQUE INDEX ux_yika_card_operations_provider_order
ON yika_card_operations(provider_order_id)
WHERE provider_order_id IS NOT NULL;

CREATE INDEX ix_yika_card_operations_poll
ON yika_card_operations(status, updated_at, operation_id);

PRAGMA user_version = 3;

COMMIT;
