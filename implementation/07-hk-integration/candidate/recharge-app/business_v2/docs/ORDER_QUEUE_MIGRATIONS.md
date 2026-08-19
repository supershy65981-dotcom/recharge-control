# Order queue migrations and forward repair

`OrderQueue.migrate()` applies versions 1 through 4 in one `BEGIN IMMEDIATE`
transaction and validates tables, columns, indexes, views, triggers, active
request identities, and the authoritative sequence before commit.

Version 3 adds nullable `processing_orders.resource_request_id`, restores the
latest usable per-order request identity for active synthetic history, and adds
the partial unique index `uq_processing_orders_resource_request`. An active
`waiting_resource` or `processing` row without a recoverable identity fails
closed.

Version 4 creates immutable `resource_request_bindings` history, a partial
unique index allowing at most one `CURRENT` request per processing order, and a
trigger requiring `processing_orders.resource_request_id` and `dispatch_seq`
to reference that current binding. Existing non-null v3 request IDs are
backfilled as `CURRENT`; v3 `waiting_resource` rows deterministically recover
`NO_ELIGIBLE_RESOURCE`. `RETIRED` accepts only `MANUAL_REQUEUE`; terminal rows
cannot be updated or deleted; and a deferred composite foreign key binds each
`SUPERSEDED` row to a replacement with the same order, category, and sequence.

The controlled SQL evidence is:

- `migrations/003_add_resource_request_id.forward-repair.sql`
- `migrations/003_add_resource_request_id.rollback.sql`
- `migrations/004_resource_request_supersede.forward-repair.sql`

Do not run those scripts concurrently with `OrderQueue.migrate()`.

After an explicitly confirmed safe compensation release, the queue marks the
old binding `SUPERSEDED` and inserts the replacement as `CURRENT` in one
transaction. It then updates the order pointer and appends audit evidence. If
that second transaction is interrupted, `migrate()` or the next scheduling
attempt forward-repairs the pointer from the durable supersede link. This
migration is forward-only because superseded and retired request history must
remain permanent.

This material is offline release evidence only. It does not authorize a
production migration, scheduler, worker, executor, remote dispatch, or service
operation.
