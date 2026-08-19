# 01 CDK Domain API Contract

This contract describes a local, isolated Python/SQLite domain module. It does
not define HTTP routes, payment access, production connectivity, or customer
data handling.

## Fixed domain rules

- Categories are exactly `plus`, `pro_5x`, and `pro_20x`.
- Statuses are exactly `available`, `locked`, `issued`, `submitted`, `redeemed`,
  and `disabled`.
- A generated CDK starts as `available`. A legacy import starts and remains
  `disabled`.
- Code, case-folded uniqueness key, category, origin, and legacy reference are
  immutable. CDK rows cannot be deleted, so disabled and redeemed values remain
  reserved forever.
- Creation trims leading and trailing Unicode whitespace before storage.
- Exact code and Python `casefold()` are both globally unique. This rejects an
  exact duplicate and a new code that differs only by case.
- Submission trims leading and trailing Unicode whitespace, then performs a
  `COLLATE BINARY` lookup against the exact stored code. It never lowercases the
  submitted value.
- Store-order and processing-order references are separate opaque values. The
  domain accepts no account or customer identity.

## Transactions and idempotency

State-changing order methods use `BEGIN IMMEDIATE`, validate the current state,
write the state change and append an event in one transaction. SQLite uniqueness
constraints are the final concurrency guard.

Connections enable both foreign-key enforcement and recursive triggers. The
schema also rejects inserts that collide with immutable identities, so
`INSERT OR REPLACE` cannot bypass no-update, no-delete, terminal-state, or
global code-reservation rules even from a raw connection with recursive
triggers disabled.

Lock, issue, release, submit, redeem, and disable each have their own globally
unique idempotency key column. A retry with the same key and canonical input
returns the committed result. Reusing a key with different input raises
`IdempotencyConflict`.

`now` and `lock_deadline` accept either a timezone-aware `datetime` or Unix epoch
seconds. Stored timestamps are UTC ISO-8601 values.

Issue and release write immutable operation-result snapshots in the same
transaction as their state changes. Retries return those snapshots, including
after a later submit, disable, or reuse changes the live CDK state. Commit-time
SQLite failures and migration failures are rolled back before control returns
to the caller.

## Python interface

### `CdkDomain(db_path).initialize()`

Opens only the caller-provided SQLite path and applies `migration.sql`.
`initialize()` is idempotent. Before recording migration versions or committing,
it compares existing table/view/index/trigger definitions, columns, unique and
foreign-key constraints, fixed categories, and code normalization keys against
a canonical schema generated from the same migration. Unknown migration
versions or conflicting definitions raise `SchemaConflict`; no new migration
marker or partial schema change is committed. The module has no network or
browser code.

### `create_codes(category, codes, now=None)`

Atomically registers a non-empty iterable of newly generated codes in one fixed
category.

- Every input is trimmed before storage and must remain non-empty.
- Any exact or case-folded collision rolls back the entire call.
- Returns code-free `CdkListItem` values.
- It does not generate, log, or export production values by itself.

### `import_legacy_disabled(records, now=None)`

Imports caller-supplied `(legacy_ref, code, category)` tuples. The method does not
read another database or legacy table.

- Every new row has origin `legacy` and status `disabled`.
- Repeating the same legacy reference and canonical data is idempotent.
- A changed reference mapping, duplicate code, or case-only duplicate is rejected.
- Returns code-free `CdkListItem` values.

### `lock_for_store_order(store_order_ref, category, lock_deadline, idempotency_key, now=None)`

Atomically selects the oldest `available` CDK by internal ID in the requested
category, changes it to `locked`, and binds it to one store order.

- One store order can have only one lock.
- One CDK can have only one active lock or issue record.
- `lock_deadline` must be later than `now`.
- Returns `LockResult`; it never returns the code.

The caller owns the decision to invoke this operation. The domain does not read
payment state.

### `issue_for_paid_order(store_order_ref, idempotency_key, now=None)`

Consumes the caller's final-paid command and changes the same locked CDK to
`issued`. It does not select a replacement and does not inspect payment data.

This is the only method that returns plaintext, through `IssueResult.code`.
An issued CDK does not automatically expire, even after its former lock deadline.
An idempotent retry returns the immutable original `issued` result even if the
live CDK has subsequently been submitted, redeemed, or disabled.

### `release_for_unpaid_timeout(store_order_ref, idempotency_key, now=None)`

Consumes the caller's final-unpaid-timeout command.

- The CDK and store lock must still be `locked`.
- `now` must be at or after the stored deadline.
- The same CDK returns to `available` and can be locked by a later store order.
- An issued CDK cannot be released.
- An idempotent retry returns the immutable original `released`/`available`
  result even if that CDK has since been locked or issued for another order.

### `submit(raw_cdk, processing_order_ref, idempotency_key, now=None)`

Atomically validates and submits one issued CDK.

- Input is exactly the raw CDK, processing-order reference, idempotency key, and
  optional time.
- There is no `expected_category` parameter and no account parameter.
- The method trims the input, performs exact case-sensitive lookup, changes
  `issued` to `submitted`, and binds one CDK to one processing order.
- Output is `SubmissionResult`; its category comes only from the authoritative
  CDK row and the code is not echoed.

### `redeem(processing_order_ref, success_fact_ref, idempotency_key, now=None)`

Changes the bound CDK from `submitted` to `redeemed` after a trusted processing
success command. A success fact and CDK can each be used only once. The output is
code-free `RedemptionResult`.

### `disable(cdk_id, reason, idempotency_key, now=None)`

Permanently changes an `available`, `locked`, `issued`, or `submitted` CDK to
`disabled`. If it has an active store lock, the lock is also marked disabled.
`redeemed` and `disabled` are terminal. The output contains no code.

### `inventory(category=None)`

Returns `InventoryDTO` rows with counts for all six statuses and `total`.
Without a filter it always returns all three categories, including zero-count
categories, in the fixed order `plus`, `pro_5x`, `pro_20x`. No code or order
reference is returned.

### `category_page(category, status=None, limit=50, offset=0)`

Returns a server-side category-filtered `PageDTO`, ordered by internal ID.

### `all_page(category=None, status=None, limit=50, offset=0)`

Returns the same DTO across all categories with optional category and status
filters.

Both page methods expose only `id`, `category`, `status`, `origin`, `created_at`,
and `updated_at`. Their DTOs have no code field, masked or otherwise. Page items
and `total` are computed by one SQLite statement and therefore share one read
snapshot under concurrent state changes.

## Expected exceptions

- `InvalidCategory`, `InvalidStatus`, `InvalidCode`, `InvalidDeadline`
- `DuplicateCode`, `CdkNotFound`, `OrderNotFound`, `OutOfStock`
- `InvalidState`, `IdempotencyConflict`, `LockNotExpired`
- `SchemaConflict`

Exception messages do not include submitted or stored CDK values.
