-- Deliberately non-reversible: rollback must not restore a legacy execution
-- column or writer. Use the full isolated integration rollback only after the
-- release window explicitly approves removal of local saga metadata.
SELECT CASE
    WHEN EXISTS (
        SELECT 1 FROM business_v2_schema_migrations
        WHERE version = 2 AND name = 'remove_legacy_execution'
    )
    THEN RAISE(ABORT, 'migration 2 is forward-only')
END;
