# Minimal order migration

`MinimalOrderQueue.migrate()` and
`migrations/001_minimal_processing_orders.sql` are the only migration path in
the 2026-08-10 execution baseline. The older resource-request migrations are
retained as historical material only. They are not inputs to this release and
must not be run against the minimal order database.

## Owned schema

03 creates and owns only `processing_orders`. A shared application database may
also contain the four frozen tables owned by other groups: `cdks`,
`card_pools`, `cards`, and `yika_card_operations`. The 03 migrator neither
queries nor changes those tables. Any sixth/unknown business table fails
closed.

The current order row stores the immutable CDK/category/sequence identity, the
exact raw Session while automation is active, its SHA-256 digest, account name,
full email, canonical account plan, a safe result summary, and the existing CAT
state. New rows require canonical `free`. No proof, preview, history, lease,
outbox, or manual-CAT table is created.

`dispatch_seq` uses SQLite's `AUTOINCREMENT` row identity so physical deletion
cannot lower or reuse the global high-water mark. The resulting
`sqlite_sequence` entry is SQLite internal metadata, not a sixth business
table.

## Empty database creation

Migration runs in one `BEGIN IMMEDIATE` transaction. If `processing_orders`
does not exist, the authoritative migration creates it and then verifies the
complete normalized table, inline uniqueness, explicit index, and trigger SQL.
If it already exists, migration performs validation only and writes no DDL.

There is deliberately no legacy-row rebuild, constraint repair, sequence
transfer, or compatibility path. Any legacy or drifted table definition,
same-named but altered index/trigger, unknown schema object, or sixth business
table raises `SchemaError` and leaves the database unchanged. Release creates
a new empty order database after the whole old database has been backed up,
then 06 atomically switches the approved service to that new file.

## 01 atomic boundary

Final customer submission is not implemented as two database commits. The 01
owner/host adapter must open one SQLite transaction, atomically consume and
revalidate the CDK, then call
`MinimalOrderQueue.insert_order_in_transaction(...)` on the same connection.
That method never commits. Any 01 consume error, 03 insert error, or commit
error must roll back both changes. 03 does not implement or inspect 01 CDK SQL.

The reverse 01 flow is also caller-owned. Only after 01's second confirmation
and eligibility checks may the same transaction call
`delete_order_in_transaction(...)` for a Session-cleared order, then delete the
01 CDK. Direct SQL deletion remains denied by the 03 trigger, and neither 03
method commits.

## Release checks

Production migration and deployment remain owned by 06. Before any future
production run, stop all writers, identify the exact non-payment database,
and back up the database plus its `-wal` and `-shm` boundary consistently (or
checkpoint first under the approved procedure). On a copy, verify:

1. `PRAGMA integrity_check` and `PRAGMA foreign_key_check` pass.
2. Only the five frozen business-table names can exist.
3. `processing_orders` has the exact current columns, indexes, and triggers.
4. Empty-copy creation and exact current-schema revalidation are rerunnable.
5. Raw Session is null for `manual_review`, `succeeded`, and `failed`, while
   its digest and safe projections remain.
6. Restore rehearsal repeats all schema and Session-retention checks.

Clearing raw Session is intentionally irreversible in the live authority. A
rollback therefore switches back only through 06's complete pre-cutover
database/WAL backup procedure; there is no reverse SQL that reconstructs
cleared Session data.
