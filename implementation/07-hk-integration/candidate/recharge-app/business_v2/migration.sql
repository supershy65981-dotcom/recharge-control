PRAGMA foreign_keys = ON;
PRAGMA recursive_triggers = ON;

BEGIN IMMEDIATE;

CREATE TABLE IF NOT EXISTS schema_migrations (
    version TEXT PRIMARY KEY COLLATE BINARY,
    applied_at TEXT NOT NULL
);

CREATE TRIGGER IF NOT EXISTS schema_migrations_insert_collision_guard
BEFORE INSERT ON schema_migrations
WHEN EXISTS (
    SELECT 1 FROM schema_migrations WHERE version = NEW.version COLLATE BINARY
)
BEGIN
    SELECT RAISE(ABORT, 'schema migration history cannot be replaced');
END;

CREATE TRIGGER IF NOT EXISTS schema_migrations_no_update
BEFORE UPDATE ON schema_migrations
BEGIN
    SELECT RAISE(ABORT, 'schema migration history is immutable');
END;

CREATE TRIGGER IF NOT EXISTS schema_migrations_no_delete
BEFORE DELETE ON schema_migrations
BEGIN
    SELECT RAISE(ABORT, 'schema migration history is immutable');
END;

CREATE TABLE IF NOT EXISTS cdk_categories (
    category TEXT PRIMARY KEY COLLATE BINARY,
    ordinal INTEGER NOT NULL UNIQUE,
    CHECK (
        (category = 'plus' AND ordinal = 1) OR
        (category = 'pro_5x' AND ordinal = 2) OR
        (category = 'pro_20x' AND ordinal = 3)
    )
);

INSERT INTO cdk_categories (category, ordinal)
SELECT 'plus', 1
WHERE NOT EXISTS (
    SELECT 1 FROM cdk_categories WHERE category = 'plus' COLLATE BINARY
);

INSERT INTO cdk_categories (category, ordinal)
SELECT 'pro_5x', 2
WHERE NOT EXISTS (
    SELECT 1 FROM cdk_categories WHERE category = 'pro_5x' COLLATE BINARY
);

INSERT INTO cdk_categories (category, ordinal)
SELECT 'pro_20x', 3
WHERE NOT EXISTS (
    SELECT 1 FROM cdk_categories WHERE category = 'pro_20x' COLLATE BINARY
);

CREATE TRIGGER IF NOT EXISTS cdk_categories_insert_collision_guard
BEFORE INSERT ON cdk_categories
WHEN EXISTS (
    SELECT 1 FROM cdk_categories
    WHERE category = NEW.category COLLATE BINARY OR ordinal = NEW.ordinal
)
BEGIN
    SELECT RAISE(ABORT, 'cdk categories cannot be replaced');
END;

CREATE TRIGGER IF NOT EXISTS cdk_categories_no_update
BEFORE UPDATE ON cdk_categories
BEGIN
    SELECT RAISE(ABORT, 'cdk categories are fixed');
END;

CREATE TRIGGER IF NOT EXISTS cdk_categories_no_delete
BEFORE DELETE ON cdk_categories
BEGIN
    SELECT RAISE(ABORT, 'cdk categories are fixed');
END;

CREATE TABLE IF NOT EXISTS cdk_codes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL COLLATE BINARY UNIQUE,
    code_casefold TEXT NOT NULL COLLATE BINARY UNIQUE,
    category TEXT NOT NULL COLLATE BINARY CHECK (
        category IN ('plus', 'pro_5x', 'pro_20x')
    ),
    status TEXT NOT NULL DEFAULT 'available' CHECK (
        status IN (
            'available',
            'locked',
            'issued',
            'submitted',
            'redeemed',
            'disabled'
        )
    ),
    origin TEXT NOT NULL DEFAULT 'generated' CHECK (
        origin IN ('generated', 'legacy')
    ),
    legacy_ref TEXT COLLATE BINARY UNIQUE,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 0 CHECK (version >= 0),
    FOREIGN KEY (category) REFERENCES cdk_categories(category),
    CHECK (length(code) > 0),
    CHECK (length(code_casefold) > 0),
    CHECK (
        (origin = 'generated' AND legacy_ref IS NULL) OR
        (origin = 'legacy' AND status = 'disabled' AND legacy_ref IS NOT NULL)
    )
);

CREATE INDEX IF NOT EXISTS ix_cdk_codes_category_status_id
ON cdk_codes(category, status, id);

CREATE INDEX IF NOT EXISTS ix_cdk_codes_status_id
ON cdk_codes(status, id);

CREATE TRIGGER IF NOT EXISTS cdk_codes_initial_status_guard
BEFORE INSERT ON cdk_codes
WHEN
    (NEW.origin = 'generated' AND NEW.status <> 'available') OR
    (NEW.origin = 'legacy' AND NEW.status <> 'disabled')
BEGIN
    SELECT RAISE(ABORT, 'invalid initial cdk status');
END;

CREATE TRIGGER IF NOT EXISTS cdk_codes_insert_collision_guard
BEFORE INSERT ON cdk_codes
WHEN EXISTS (
    SELECT 1
    FROM cdk_codes
    WHERE id = NEW.id
       OR code = NEW.code COLLATE BINARY
       OR code_casefold = NEW.code_casefold COLLATE BINARY
       OR (
           NEW.legacy_ref IS NOT NULL AND
           legacy_ref = NEW.legacy_ref COLLATE BINARY
       )
)
BEGIN
    SELECT RAISE(ABORT, 'cdk identity cannot be replaced');
END;

CREATE TRIGGER IF NOT EXISTS cdk_codes_immutable_identity
BEFORE UPDATE ON cdk_codes
WHEN
    NEW.code IS NOT OLD.code OR
    NEW.code_casefold IS NOT OLD.code_casefold OR
    NEW.category IS NOT OLD.category OR
    NEW.origin IS NOT OLD.origin OR
    NEW.legacy_ref IS NOT OLD.legacy_ref OR
    NEW.created_at IS NOT OLD.created_at
BEGIN
    SELECT RAISE(ABORT, 'cdk identity is immutable');
END;

CREATE TRIGGER IF NOT EXISTS cdk_codes_version_step
BEFORE UPDATE ON cdk_codes
WHEN NEW.version <> OLD.version + 1
BEGIN
    SELECT RAISE(ABORT, 'cdk version must increment by one');
END;

CREATE TRIGGER IF NOT EXISTS cdk_codes_legal_status_transition
BEFORE UPDATE OF status ON cdk_codes
WHEN NEW.status <> OLD.status AND NOT (
    (OLD.status = 'available' AND NEW.status IN ('locked', 'disabled')) OR
    (OLD.status = 'locked' AND NEW.status IN ('available', 'issued', 'disabled')) OR
    (OLD.status = 'issued' AND NEW.status IN ('submitted', 'disabled')) OR
    (OLD.status = 'submitted' AND NEW.status IN ('redeemed', 'disabled'))
)
BEGIN
    SELECT RAISE(ABORT, 'illegal cdk status transition');
END;

CREATE TRIGGER IF NOT EXISTS cdk_codes_no_delete
BEFORE DELETE ON cdk_codes
BEGIN
    SELECT RAISE(ABORT, 'cdk codes cannot be deleted');
END;

CREATE TABLE IF NOT EXISTS store_order_locks (
    store_order_ref TEXT PRIMARY KEY COLLATE BINARY,
    cdk_id INTEGER NOT NULL,
    category TEXT NOT NULL COLLATE BINARY CHECK (
        category IN ('plus', 'pro_5x', 'pro_20x')
    ),
    lock_state TEXT NOT NULL DEFAULT 'locked' CHECK (
        lock_state IN ('locked', 'issued', 'released', 'disabled')
    ),
    lock_deadline TEXT NOT NULL,
    lock_idempotency_key TEXT NOT NULL COLLATE BINARY UNIQUE,
    issue_idempotency_key TEXT COLLATE BINARY UNIQUE,
    release_idempotency_key TEXT COLLATE BINARY UNIQUE,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    issued_at TEXT,
    released_at TEXT,
    FOREIGN KEY (cdk_id) REFERENCES cdk_codes(id),
    FOREIGN KEY (category) REFERENCES cdk_categories(category),
    CHECK (
        lock_state <> 'issued' OR
        (issue_idempotency_key IS NOT NULL AND issued_at IS NOT NULL)
    ),
    CHECK (
        lock_state <> 'released' OR
        (release_idempotency_key IS NOT NULL AND released_at IS NOT NULL)
    )
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_store_order_locks_active_cdk
ON store_order_locks(cdk_id)
WHERE lock_state IN ('locked', 'issued');

CREATE TRIGGER IF NOT EXISTS store_order_locks_insert_collision_guard
BEFORE INSERT ON store_order_locks
WHEN EXISTS (
    SELECT 1
    FROM store_order_locks
    WHERE store_order_ref = NEW.store_order_ref COLLATE BINARY
       OR lock_idempotency_key = NEW.lock_idempotency_key COLLATE BINARY
       OR (
           cdk_id = NEW.cdk_id AND
           lock_state IN ('locked', 'issued') AND
           NEW.lock_state IN ('locked', 'issued')
       )
)
BEGIN
    SELECT RAISE(ABORT, 'store order lock cannot be replaced');
END;

CREATE TRIGGER IF NOT EXISTS store_order_locks_insert_guard
BEFORE INSERT ON store_order_locks
WHEN
    NEW.lock_state <> 'locked' OR
    NOT EXISTS (
        SELECT 1
        FROM cdk_codes
        WHERE id = NEW.cdk_id
          AND category = NEW.category COLLATE BINARY
          AND status = 'locked'
    )
BEGIN
    SELECT RAISE(ABORT, 'invalid initial store order lock');
END;

CREATE TRIGGER IF NOT EXISTS store_order_locks_immutable_identity
BEFORE UPDATE ON store_order_locks
WHEN
    NEW.store_order_ref IS NOT OLD.store_order_ref OR
    NEW.cdk_id IS NOT OLD.cdk_id OR
    NEW.category IS NOT OLD.category OR
    NEW.lock_deadline IS NOT OLD.lock_deadline OR
    NEW.lock_idempotency_key IS NOT OLD.lock_idempotency_key OR
    NEW.created_at IS NOT OLD.created_at OR
    (OLD.issue_idempotency_key IS NOT NULL AND
        NEW.issue_idempotency_key IS NOT OLD.issue_idempotency_key) OR
    (OLD.release_idempotency_key IS NOT NULL AND
        NEW.release_idempotency_key IS NOT OLD.release_idempotency_key) OR
    (OLD.issued_at IS NOT NULL AND NEW.issued_at IS NOT OLD.issued_at) OR
    (OLD.released_at IS NOT NULL AND NEW.released_at IS NOT OLD.released_at)
BEGIN
    SELECT RAISE(ABORT, 'store order lock identity is immutable');
END;

CREATE TRIGGER IF NOT EXISTS store_order_locks_legal_transition
BEFORE UPDATE OF lock_state ON store_order_locks
WHEN NEW.lock_state <> OLD.lock_state AND NOT (
    OLD.lock_state = 'locked' AND
    NEW.lock_state IN ('issued', 'released', 'disabled') OR
    OLD.lock_state = 'issued' AND NEW.lock_state = 'disabled'
)
BEGIN
    SELECT RAISE(ABORT, 'illegal store order lock transition');
END;

CREATE TRIGGER IF NOT EXISTS store_order_locks_state_guard
BEFORE UPDATE OF lock_state ON store_order_locks
WHEN NOT EXISTS (
    SELECT 1
    FROM cdk_codes
    WHERE id = NEW.cdk_id
      AND (
          (NEW.lock_state = 'locked' AND status = 'locked') OR
          (NEW.lock_state = 'issued' AND status = 'issued') OR
          (NEW.lock_state = 'released' AND status = 'available') OR
          (NEW.lock_state = 'disabled' AND status = 'disabled')
      )
)
BEGIN
    SELECT RAISE(ABORT, 'store lock and cdk states disagree');
END;

CREATE TRIGGER IF NOT EXISTS store_order_locks_no_delete
BEFORE DELETE ON store_order_locks
BEGIN
    SELECT RAISE(ABORT, 'store order locks cannot be deleted');
END;

CREATE TABLE IF NOT EXISTS store_order_operation_results (
    operation TEXT NOT NULL COLLATE BINARY CHECK (
        operation IN ('issue', 'release')
    ),
    store_order_ref TEXT NOT NULL COLLATE BINARY,
    idempotency_key TEXT NOT NULL COLLATE BINARY,
    cdk_id INTEGER NOT NULL,
    category TEXT NOT NULL COLLATE BINARY CHECK (
        category IN ('plus', 'pro_5x', 'pro_20x')
    ),
    lock_state TEXT NOT NULL CHECK (
        lock_state IN ('issued', 'released')
    ),
    cdk_status TEXT NOT NULL CHECK (
        cdk_status IN ('issued', 'available')
    ),
    lock_deadline TEXT NOT NULL,
    code TEXT COLLATE BINARY,
    completed_at TEXT NOT NULL,
    PRIMARY KEY (operation, store_order_ref),
    UNIQUE (operation, idempotency_key),
    FOREIGN KEY (store_order_ref) REFERENCES store_order_locks(store_order_ref),
    FOREIGN KEY (cdk_id) REFERENCES cdk_codes(id),
    FOREIGN KEY (category) REFERENCES cdk_categories(category),
    CHECK (
        (
            operation = 'issue' AND
            lock_state = 'issued' AND
            cdk_status = 'issued' AND
            code IS NOT NULL AND
            length(code) > 0
        ) OR (
            operation = 'release' AND
            lock_state = 'released' AND
            cdk_status = 'available' AND
            code IS NULL
        )
    )
);

CREATE TRIGGER IF NOT EXISTS store_order_operation_results_insert_collision_guard
BEFORE INSERT ON store_order_operation_results
WHEN EXISTS (
    SELECT 1
    FROM store_order_operation_results
    WHERE operation = NEW.operation COLLATE BINARY
      AND (
          store_order_ref = NEW.store_order_ref COLLATE BINARY OR
          idempotency_key = NEW.idempotency_key COLLATE BINARY
      )
)
BEGIN
    SELECT RAISE(ABORT, 'store order operation result cannot be replaced');
END;

CREATE TRIGGER IF NOT EXISTS store_order_operation_results_source_guard
BEFORE INSERT ON store_order_operation_results
WHEN NOT EXISTS (
    SELECT 1
    FROM store_order_locks AS lock
    JOIN cdk_codes AS code ON code.id = lock.cdk_id
    WHERE lock.store_order_ref = NEW.store_order_ref COLLATE BINARY
      AND lock.cdk_id = NEW.cdk_id
      AND lock.category = NEW.category COLLATE BINARY
      AND (
          (
              NEW.operation = 'issue' AND
              lock.issue_idempotency_key = NEW.idempotency_key COLLATE BINARY AND
              lock.issued_at = NEW.completed_at AND
              code.code = NEW.code COLLATE BINARY
          ) OR (
              NEW.operation = 'release' AND
              lock.release_idempotency_key = NEW.idempotency_key COLLATE BINARY AND
              lock.released_at = NEW.completed_at AND
              NEW.code IS NULL
          )
      )
)
BEGIN
    SELECT RAISE(ABORT, 'operation result does not match its store order');
END;

CREATE TRIGGER IF NOT EXISTS store_order_operation_results_no_update
BEFORE UPDATE ON store_order_operation_results
BEGIN
    SELECT RAISE(ABORT, 'store order operation results are immutable');
END;

CREATE TRIGGER IF NOT EXISTS store_order_operation_results_no_delete
BEFORE DELETE ON store_order_operation_results
BEGIN
    SELECT RAISE(ABORT, 'store order operation results cannot be deleted');
END;

CREATE TABLE IF NOT EXISTS processing_submissions (
    processing_order_ref TEXT PRIMARY KEY COLLATE BINARY,
    cdk_id INTEGER NOT NULL UNIQUE,
    submit_idempotency_key TEXT NOT NULL COLLATE BINARY UNIQUE,
    submitted_at TEXT NOT NULL,
    success_fact_ref TEXT COLLATE BINARY UNIQUE,
    redeem_idempotency_key TEXT COLLATE BINARY UNIQUE,
    redeemed_at TEXT,
    FOREIGN KEY (cdk_id) REFERENCES cdk_codes(id),
    CHECK (
        (success_fact_ref IS NULL AND redeem_idempotency_key IS NULL AND redeemed_at IS NULL) OR
        (success_fact_ref IS NOT NULL AND redeem_idempotency_key IS NOT NULL AND redeemed_at IS NOT NULL)
    )
);

CREATE TRIGGER IF NOT EXISTS processing_submissions_insert_collision_guard
BEFORE INSERT ON processing_submissions
WHEN EXISTS (
    SELECT 1
    FROM processing_submissions
    WHERE processing_order_ref = NEW.processing_order_ref COLLATE BINARY
       OR cdk_id = NEW.cdk_id
       OR submit_idempotency_key = NEW.submit_idempotency_key COLLATE BINARY
       OR (
           NEW.success_fact_ref IS NOT NULL AND
           success_fact_ref = NEW.success_fact_ref COLLATE BINARY
       )
       OR (
           NEW.redeem_idempotency_key IS NOT NULL AND
           redeem_idempotency_key = NEW.redeem_idempotency_key COLLATE BINARY
       )
)
BEGIN
    SELECT RAISE(ABORT, 'processing submission cannot be replaced');
END;

CREATE TRIGGER IF NOT EXISTS processing_submissions_insert_guard
BEFORE INSERT ON processing_submissions
WHEN NOT EXISTS (
    SELECT 1 FROM cdk_codes
    WHERE id = NEW.cdk_id AND status = 'issued'
)
BEGIN
    SELECT RAISE(ABORT, 'only an issued cdk can be submitted');
END;

CREATE TRIGGER IF NOT EXISTS processing_submissions_immutable_identity
BEFORE UPDATE ON processing_submissions
WHEN
    NEW.processing_order_ref IS NOT OLD.processing_order_ref OR
    NEW.cdk_id IS NOT OLD.cdk_id OR
    NEW.submit_idempotency_key IS NOT OLD.submit_idempotency_key OR
    NEW.submitted_at IS NOT OLD.submitted_at OR
    (OLD.success_fact_ref IS NOT NULL AND NEW.success_fact_ref IS NOT OLD.success_fact_ref) OR
    (OLD.redeem_idempotency_key IS NOT NULL AND NEW.redeem_idempotency_key IS NOT OLD.redeem_idempotency_key) OR
    (OLD.redeemed_at IS NOT NULL AND NEW.redeemed_at IS NOT OLD.redeemed_at)
BEGIN
    SELECT RAISE(ABORT, 'processing submission identity is immutable');
END;

CREATE TRIGGER IF NOT EXISTS processing_submissions_no_delete
BEFORE DELETE ON processing_submissions
BEGIN
    SELECT RAISE(ABORT, 'processing submissions cannot be deleted');
END;

CREATE TABLE IF NOT EXISTS cdk_disables (
    cdk_id INTEGER PRIMARY KEY,
    reason TEXT NOT NULL COLLATE BINARY,
    idempotency_key TEXT NOT NULL COLLATE BINARY UNIQUE,
    disabled_at TEXT NOT NULL,
    FOREIGN KEY (cdk_id) REFERENCES cdk_codes(id),
    CHECK (length(reason) > 0)
);

CREATE TRIGGER IF NOT EXISTS cdk_disables_insert_collision_guard
BEFORE INSERT ON cdk_disables
WHEN EXISTS (
    SELECT 1
    FROM cdk_disables
    WHERE cdk_id = NEW.cdk_id
       OR idempotency_key = NEW.idempotency_key COLLATE BINARY
)
BEGIN
    SELECT RAISE(ABORT, 'cdk disable record cannot be replaced');
END;

CREATE TRIGGER IF NOT EXISTS cdk_disables_insert_guard
BEFORE INSERT ON cdk_disables
WHEN NOT EXISTS (
    SELECT 1 FROM cdk_codes
    WHERE id = NEW.cdk_id
      AND status IN ('available', 'locked', 'issued', 'submitted')
)
BEGIN
    SELECT RAISE(ABORT, 'cdk cannot be disabled from its current state');
END;

CREATE TRIGGER IF NOT EXISTS cdk_disables_no_update
BEFORE UPDATE ON cdk_disables
BEGIN
    SELECT RAISE(ABORT, 'cdk disable records are immutable');
END;

CREATE TRIGGER IF NOT EXISTS cdk_disables_no_delete
BEFORE DELETE ON cdk_disables
BEGIN
    SELECT RAISE(ABORT, 'cdk disable records cannot be deleted');
END;

CREATE TABLE IF NOT EXISTS cdk_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cdk_id INTEGER NOT NULL,
    event_type TEXT NOT NULL CHECK (
        event_type IN (
            'created',
            'legacy_import',
            'locked',
            'released',
            'issued',
            'submitted',
            'redeemed',
            'disabled'
        )
    ),
    from_status TEXT CHECK (
        from_status IS NULL OR
        from_status IN ('available', 'locked', 'issued', 'submitted', 'redeemed', 'disabled')
    ),
    to_status TEXT NOT NULL CHECK (
        to_status IN ('available', 'locked', 'issued', 'submitted', 'redeemed', 'disabled')
    ),
    store_order_ref TEXT COLLATE BINARY,
    processing_order_ref TEXT COLLATE BINARY,
    reference TEXT COLLATE BINARY,
    created_at TEXT NOT NULL,
    FOREIGN KEY (cdk_id) REFERENCES cdk_codes(id),
    CHECK (
        (event_type = 'created' AND from_status IS NULL AND to_status = 'available') OR
        (event_type = 'legacy_import' AND from_status IS NULL AND to_status = 'disabled') OR
        (event_type = 'locked' AND from_status = 'available' AND to_status = 'locked') OR
        (event_type = 'released' AND from_status = 'locked' AND to_status = 'available') OR
        (event_type = 'issued' AND from_status = 'locked' AND to_status = 'issued') OR
        (event_type = 'submitted' AND from_status = 'issued' AND to_status = 'submitted') OR
        (event_type = 'redeemed' AND from_status = 'submitted' AND to_status = 'redeemed') OR
        (event_type = 'disabled' AND from_status IN ('available', 'locked', 'issued', 'submitted') AND to_status = 'disabled')
    )
);

CREATE TRIGGER IF NOT EXISTS cdk_events_insert_collision_guard
BEFORE INSERT ON cdk_events
WHEN EXISTS (
    SELECT 1 FROM cdk_events WHERE id = NEW.id
)
BEGIN
    SELECT RAISE(ABORT, 'cdk event cannot be replaced');
END;

CREATE INDEX IF NOT EXISTS ix_cdk_events_cdk_id_id
ON cdk_events(cdk_id, id);

CREATE TRIGGER IF NOT EXISTS cdk_events_no_update
BEFORE UPDATE ON cdk_events
BEGIN
    SELECT RAISE(ABORT, 'cdk events are append-only');
END;

CREATE TRIGGER IF NOT EXISTS cdk_events_no_delete
BEFORE DELETE ON cdk_events
BEGIN
    SELECT RAISE(ABORT, 'cdk events are append-only');
END;

CREATE VIEW IF NOT EXISTS cdk_inventory AS
SELECT
    category.category AS category,
    SUM(CASE WHEN code.status = 'available' THEN 1 ELSE 0 END) AS available,
    SUM(CASE WHEN code.status = 'locked' THEN 1 ELSE 0 END) AS locked,
    SUM(CASE WHEN code.status = 'issued' THEN 1 ELSE 0 END) AS issued,
    SUM(CASE WHEN code.status = 'submitted' THEN 1 ELSE 0 END) AS submitted,
    SUM(CASE WHEN code.status = 'redeemed' THEN 1 ELSE 0 END) AS redeemed,
    SUM(CASE WHEN code.status = 'disabled' THEN 1 ELSE 0 END) AS disabled,
    COUNT(code.id) AS total
FROM cdk_categories AS category
LEFT JOIN cdk_codes AS code
    ON code.category = category.category COLLATE BINARY
GROUP BY category.category, category.ordinal;

-- initialize() validates the resulting schema, records migration versions, and
-- commits this transaction. Any validation or execution failure is rolled back.
