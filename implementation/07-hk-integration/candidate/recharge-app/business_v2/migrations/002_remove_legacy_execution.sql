-- The Python migration runner first rebuilds a detected pre-release saga table.
-- This marker is written only after the active schema has no legacy-order field.
INSERT INTO business_v2_schema_migrations(version, name, applied_at)
SELECT 2, 'remove_legacy_execution', strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
WHERE NOT EXISTS (
    SELECT 1 FROM business_v2_schema_migrations WHERE version = 2
);
