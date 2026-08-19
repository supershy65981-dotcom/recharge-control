PRAGMA foreign_keys = ON;

BEGIN IMMEDIATE;

CREATE TABLE yika_card_operations_v4 (
    operation_id TEXT PRIMARY KEY COLLATE BINARY
        CHECK (
            length(operation_id) BETWEEN 1 AND 128
            AND operation_id = trim(operation_id)
        ),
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
                'QUEUED', 'UNCERTAIN', 'PENDING',
                'SUCCEEDED', 'FAILED', 'MANUAL_REVIEW'
            )
        ),
    attempt_count INTEGER NOT NULL
        CHECK (
            (status = 'QUEUED' AND attempt_count = 0)
            OR (status <> 'QUEUED' AND attempt_count IN (1, 2))
        ),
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
    card_alias TEXT
        CHECK (
            card_alias IS NULL
            OR (
                length(card_alias) BETWEEN 1 AND 128
                AND card_alias = trim(card_alias)
            )
        ),
    cardholder_first_name TEXT
        CHECK (
            cardholder_first_name IS NULL
            OR length(cardholder_first_name) <= 128
        ),
    cardholder_last_name TEXT
        CHECK (
            cardholder_last_name IS NULL
            OR length(cardholder_last_name) <= 128
        ),
    queued_at TEXT
        CHECK (queued_at IS NULL OR length(trim(queued_at)) > 0),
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
    CHECK (
        status <> 'QUEUED'
        OR (
            operation_type = 'OPEN_CARD'
            AND card_id IS NULL
            AND provider_order_id IS NULL
            AND provider_request_id IS NULL
            AND accepted_at IS NULL
            AND queued_at IS NOT NULL
        )
    ),
    CHECK (queued_at IS NULL OR operation_type = 'OPEN_CARD'),
    CHECK (status <> 'PENDING' OR provider_order_id IS NOT NULL),
    CHECK (
        operation_type <> 'OPEN_CARD'
        OR status <> 'SUCCEEDED'
        OR card_id IS NOT NULL
    ),
    CHECK (
        (operation_type = 'OPEN_CARD'
         AND card_bin_code IS NOT NULL
         AND card_alias IS NOT NULL
         AND cardholder_first_name IS NOT NULL
         AND cardholder_last_name IS NOT NULL
         AND per_transaction_limit_minor IS NULL
         AND daily_limit_minor IS NULL
         AND monthly_limit_minor IS NULL)
        OR
        (operation_type IN ('RECHARGE', 'REFUND')
         AND card_id IS NOT NULL
         AND amount_minor IS NOT NULL
         AND card_bin_code IS NULL
         AND card_alias IS NULL
         AND cardholder_first_name IS NULL
         AND cardholder_last_name IS NULL
         AND per_transaction_limit_minor IS NULL
         AND daily_limit_minor IS NULL
         AND monthly_limit_minor IS NULL)
        OR
        (operation_type IN ('FREEZE', 'UNFREEZE')
         AND card_id IS NOT NULL
         AND amount_minor IS NULL
         AND card_bin_code IS NULL
         AND card_alias IS NULL
         AND cardholder_first_name IS NULL
         AND cardholder_last_name IS NULL
         AND per_transaction_limit_minor IS NULL
         AND daily_limit_minor IS NULL
         AND monthly_limit_minor IS NULL)
        OR
        (operation_type = 'LIMIT_UPDATE'
         AND card_id IS NOT NULL
         AND amount_minor IS NULL
         AND card_bin_code IS NULL
         AND card_alias IS NULL
         AND cardholder_first_name IS NULL
         AND cardholder_last_name IS NULL
         AND per_transaction_limit_minor IS NOT NULL
         AND daily_limit_minor IS NOT NULL
         AND monthly_limit_minor IS NOT NULL)
    )
);

INSERT INTO yika_card_operations_v4 (
    operation_id, idempotency_key, operation_type, card_id,
    status, attempt_count, provider_order_id, provider_request_id,
    amount_minor, card_bin_code, card_alias, cardholder_first_name,
    cardholder_last_name, queued_at, per_transaction_limit_minor,
    daily_limit_minor, monthly_limit_minor, accepted_at,
    created_at, updated_at
)
SELECT
    operation_id, idempotency_key, operation_type, card_id,
    status, attempt_count, provider_order_id, provider_request_id,
    amount_minor, card_bin_code,
    CASE WHEN operation_type = 'OPEN_CARD' THEN 'Managed card' ELSE NULL END,
    CASE WHEN operation_type = 'OPEN_CARD' THEN '' ELSE NULL END,
    CASE WHEN operation_type = 'OPEN_CARD' THEN '' ELSE NULL END,
    NULL,
    per_transaction_limit_minor, daily_limit_minor, monthly_limit_minor,
    accepted_at, created_at, updated_at
FROM yika_card_operations;

DROP TABLE yika_card_operations;
ALTER TABLE yika_card_operations_v4 RENAME TO yika_card_operations;

CREATE UNIQUE INDEX ux_yika_card_operations_active_card
ON yika_card_operations(card_id)
WHERE card_id IS NOT NULL
  AND status IN ('QUEUED', 'UNCERTAIN', 'PENDING', 'MANUAL_REVIEW');

CREATE UNIQUE INDEX ux_yika_card_operations_provider_order
ON yika_card_operations(provider_order_id)
WHERE provider_order_id IS NOT NULL;

CREATE INDEX ix_yika_card_operations_poll
ON yika_card_operations(status, updated_at, operation_id);

PRAGMA user_version = 4;

COMMIT;
