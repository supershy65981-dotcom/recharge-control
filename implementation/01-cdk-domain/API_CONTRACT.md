# 01 Minimal CDK Domain Contract

This contract is frozen against `EXECUTION_BASELINE_20260810.md` (SHA-256
`5A28DA04A001F05610731062332275168A94F3E92F966478CD780931A0E57028`).
It covers only the standard-library Python/SQLite CDK owner module. It defines
no HTTP routes, payment logic, Session storage, processing-order table, card
logic, network call, or production deployment action.

## Schema and fixed values

- The migration creates exactly one owner table: `cdks`.
- Categories are exactly `plus`, `pro_5x`, and `pro_20x`.
- Processing statuses are exactly `unused`, `submitted`, `processing`,
  `manual_required`, `success`, and `failed`.
- Registration is represented by `issued_at`, `issued_to`, `issue_note`,
  `issue_source`, `issue_batch_ref`, and `issue_item_no`. Managed store
  issuance also records `store_generation`, `store_issue_event_id`, and
  `store_issue_finalized_at`. Registration is not a status.
- A five-minute store reservation is represented by `store_order_ref`,
  `store_order_item_no`, `reserved_at`, and `reserved_until`. The managed 02
  port also binds `store_batch_ref` and `store_generation`. A reservation is
  not a status.
- A code is inventory only when it is `unused`, unregistered, and has no valid
  reservation. An expired reservation becomes inventory and is cleared as a
  whole batch before a new batch is selected.
- Stored codes are trimmed and globally unique among current rows with
  `COLLATE BINARY`. Lookup trims the submitted value and remains
  case-sensitive. The default generator remains the existing 24-character
URL-safe `token_urlsafe(18)` format. A confirmed physical delete removes the
row and its uniqueness evidence. A `failed` row remains consumed and cannot
be reused while present; deleting it follows the same second-confirmation and
control-order cascade as a successful row.
- The module does not import or infer old CDKs. `initialize()` accepts an empty
  CDK schema or the exact current schema; an older/conflicting `cdks` shape is a
  `SchemaConflict`.

## Migration boundary

`minimal_cdk_migration.sql` is the authoritative empty-database initializer
for this model. It creates only `cdks`; running `initialize()` twice is
idempotent because the second run verifies the exact table, index, trigger,
CHECK, and default-value fingerprint. It inserts no CDK row.

The initializer is not an online `ALTER` plan. A non-empty database with the
pre-batch `cdks` shape, missing batch columns, or a different trigger/index
fingerprint must remain stopped and fail with `SchemaConflict`. Such a database
needs a separately reviewed 01 forward-repair with backup/rehearsal evidence;
this batch neither imports old CDKs nor silently synthesizes store history.

## Secret-return boundary

The only secret-bearing owner results are:

- `ManualIssueBatch.codes: tuple[SecretCdk, ...]`
- `StoreDeliveryBatch.codes: tuple[SecretCdk, ...]`
- `RevealedBatch.cdks: tuple[ProtectedCdk, ...]`

The first two legacy owner results contain `SecretCdk.code` fields whose
containing tuples have `repr=False`. The managed batch mutation receipts never
contain a code. `ProtectedCdk` keeps its payload private and always renders
`[REDACTED-CDK]`; only an authorized Host customer-delivery adapter may call
`reveal_for_customer()`. The 02 domain objects, console, logs, notices, query
strings, URLs, redirects, and headers must never receive a plaintext string.
An HTTP adapter, if added by its owner, must expose a revealed value only in an
authenticated POST success body with `Cache-Control: no-store`.
All list, inventory, reservation, lookup, state, delete, and error values are
code-free. Caller-supplied references, notes, and failure reasons that contain
an existing CDK are rejected; generation also rejects a new code contained in
stored metadata. Any failing batch returns no partial secret result.

## Owner methods

### Generation and manual acquisition

```python
generate_codes(category, count, *, code_factory=None, now=None) -> tuple[CdkItem, ...]

acquire_manual_batch(
    batch_ref, category, count, issued_to, issue_note=None, *, now=None
) -> ManualIssueBatch
```

`generate_codes` creates unregistered `unused` rows and returns no plaintext.
`acquire_manual_batch` uses `BEGIN IMMEDIATE`, takes exactly `count` inventory
rows in ID order, registers all of them, then returns the ordered plaintext
batch. Shortage or any conflict rolls back the whole batch. While at least one
batch member has not been physically deleted, the same `batch_ref` plus
identical inputs replays the same ordered batch or fails closed if members are
missing; changed inputs fail closed.

### Store consumer boundary

```python
reserve_store_batch(
    store_order_ref, category, quantity, *, now=None
) -> StoreReservationBatch

deliver_store_batch(store_order_ref, *, now=None) -> StoreDeliveryBatch

release_store_reservation(store_order_ref, *, now=None) -> StoreReleaseResult
```

`reserve_store_batch` atomically selects an ordered group from one category and
computes one server-side deadline at exactly `now + 300 seconds`. A matching
retry while the reservation is valid returns the same code-free batch. A
category or quantity mismatch fails. The domain accepts no caller-supplied
deadline.

`deliver_store_batch` accepts only the authoritative store-order reference. It
does not accept or interpret payment data. It registers exactly the reserved
group with `issued_to=store_order_ref`, `issue_source='store'`, and
`issue_note='商城自动发货'`, clears the temporary reservation fields, and returns
that same ordered plaintext group. First delivery requires
`reserved_until > now`; at or after the deadline it fails with
`ReservationExpired`. A successful delivery retry returns the original group.
Delivery and timeout release serialize on the database write lock, so only one
whole-batch outcome commits.

`release_store_reservation` succeeds only when the entire still-unregistered
group has reached its stored deadline. It clears the entire group in one
transaction and never releases a delivered code.

### Managed 02 batch ports

The Host adapter maps the current 02 Go contract to these Python methods. It
must construct the frozen request dataclasses without adding payment fields:

```python
reserve_batch(request: ReserveBatchRequest) -> LockReceipt
issue_reserved_batch(request: IssueReservedBatchRequest) -> IssueReceipt
acquire_and_issue_batch(request: AcquireAndIssueBatchRequest) -> IssueReceipt
release_batch(request: ReleaseBatchRequest) -> ReleaseReceipt
reveal_issued_batch(request: RevealIssuedBatchRequest) -> RevealedBatch
```

The request and response fields are exactly:

```text
ReserveBatchRequest:
  order_id, category, source_id, quantity, expires_at
LockReceipt:
  order_id, batch_ref, generation, cdk_refs, category, source_id,
  quantity, expires_at

IssueReservedBatchRequest:
  order_id, event_id, batch_ref, generation, expected_cdk_refs,
  registration_note, finalized_at
AcquireAndIssueBatchRequest:
  order_id, event_id, category, source_id, quantity,
  registration_note, finalized_at
IssueReceipt:
  order_id, batch_ref, generation, cdk_refs, category, source_id,
  quantity, registration_note

ReleaseBatchRequest:
  order_id, event_id, batch_ref, generation, expected_cdk_refs, finalized_at
ReleaseReceipt:
  order_id, batch_ref, generation, cdk_refs

RevealIssuedBatchRequest:
  order_id, batch_ref, generation, cdk_refs
RevealedBatch:
  order_id, batch_ref, generation, cdk_refs, cdks[ProtectedCdk]
```

`source_id` must equal the authoritative category. `ReserveBatch` derives the
reservation start as `expires_at - 300 seconds`; the Host must pass the exact
02 order deadline. It atomically returns generation 1 with a complete ordered
group, or changes no row. A `cdk_ref` is the code-free opaque form
`cdk-ref-{generation}-{id}`. `batch_ref` is a SHA-256 binding of `order_id`,
`generation`, and the complete ordered reference tuple. An identical active
request returns the same receipt; a changed fingerprint is
`IdempotencyConflict`.

`IssueReservedBatch` accepts only generation 1 and the exact original batch.
It registers every row with `issued_to=order_id`, `issue_source='store'`, and
the exact UTF-8 `registration_note='商城自动发货'`, then returns a code-free
receipt. `ReleaseBatch` accepts only generation 1, rejects a fact before the
stored deadline, and clears the whole reservation. Its Python receipt is
audit-safe; the Go adapter may discard it because the 02 port returns only an
error.

After 02 has durably established the released order fact, or after
`IssueReservedBatch` reports `ReservationReleased`, the trusted Host may call
`AcquireAndIssueBatch`. It takes a new whole group from current stock and
atomically registers it as generation 2. Inventory shortage changes no row and
may be retried with the identical success request; after success, replay is
fixed to the same receipt.

01 keeps only a bounded per-CDK recent-release marker. Reuse by later store
orders may replace some or all of that marker, so durable negative-inventory
and released-order idempotency remain owned by 02 as frozen. When the marker is
complete, 01 validates the release event strictly. When it has been replaced,
the trusted Host may replay the self-validating generation-1 release or drive
generation-2 acquisition only from 02's persisted order/final-event facts.
No public adapter may invoke that fallback from caller input alone. This is the
single-table boundary; 01 adds no event table or generic idempotency ledger.

`RevealIssuedBatch` is read-only and requires the exact issued order,
generation, batch reference, and ordered CDK references. Its ordinary DTO and
`repr` remain redacted. Only the authorized Host customer-delivery path may
unwrap each `ProtectedCdk`; 02 control-plane responses receive only opaque
references.

The Host error mapping is fixed as follows:

```text
InvalidCategory or input ValueError -> ErrInvalidInput / ErrMappingMismatch
OutOfStock from ReserveBatch        -> ErrNoInventory (02 owns replay fact)
OutOfStock from AcquireAndIssueBatch -> ErrNoInventory
ReservationNotExpired               -> ErrPrematureRelease
ReservationReleased                 -> ErrReservationReleased
IdempotencyConflict                 -> ErrIdempotencyConflict
CdkNotIssued                        -> ErrCDKNotIssued
InvalidState or OrderNotFound       -> ErrStateConflict
```

### Customer precheck and atomic final submit

```python
resolve_customer_code(raw_code) -> CustomerCdkLookup

consume_for_processing_order_in_transaction(
    raw_code, processing_order_ref, *, now=None
) -> CustomerCdkLookup
```

`resolve_customer_code` is a read-only precheck. It trims, matches with
`COLLATE BINARY`, returns only authoritative `category`,
`processing_order_ref`, and `is_consumed`, and never changes the CDK.
Unregistered codes are not customer-visible.

The final console submit must use the shared transaction port:

```python
connection = open_shared_sqlite_connection()
domain = MinimalCdkDomain.from_connection(connection)
order_repository = OrderRepository.from_connection(connection)
with domain.integration_transaction():
    cdk = domain.consume_for_processing_order_in_transaction(
        raw_code, processing_order_ref
    )
    order_repository.create_in_transaction(
        processing_order_ref, cdk.category, ...
    )
```

The processing-order insert and `unused -> submitted` update therefore commit
or roll back together on the same SQLite connection. The category comes only
from the CDK row; there is no expected-category input. Same-code/same-order
replay is idempotent, a different order is rejected, and Session/API preview
errors before final submit do not consume. The standalone
`consume_for_processing_order(...)` wrapper exists for isolated domain use but
must not be used by the final 01+03 integration path.

### Processing facts

```python
mark_processing(processing_order_ref, *, now=None) -> CdkItem
mark_manual_required(processing_order_ref, *, now=None) -> CdkItem
mark_success(processing_order_ref, *, now=None) -> CdkItem
mark_failed(processing_order_ref, failure_reason, *, now=None) -> CdkItem
```

Allowed transitions are:

```text
unused -> submitted
submitted -> processing | manual_required | failed
processing -> manual_required | success | failed
manual_required -> processing | success | failed
success, failed -> terminal
```

A failed submitted CDK remains consumed. It cannot be replaced, returned to
inventory, or regenerated while the row exists. An administrator may delete
it only through the terminal used-CDK flow described below.

### Inventory and code-free pages

```python
inventory(*, now=None) -> tuple[InventoryRow, ...]

list_codes(
    *, category=None, status=None, issued=None, reserved=None,
    limit=50, offset=0, now=None
) -> CdkPage
```

Inventory always returns all three categories in fixed order. `stock` is the
business inventory predicate, not merely the count of `status='unused'`.
`reserved` counts only unexpired store reservations. Registration and status
counters are independent. `CdkItem`, `InventoryRow`, and `CdkPage` have no
plaintext field.

### Confirmed physical deletion

```python
prepare_delete(cdk_id, *, now=None) -> DeletePlan

delete_code(
    cdk_id, *, expected_updated_at, confirm, confirm_used=False,
    deleted_processing_order_ref=None, now=None
) -> DeleteResult

delete_code_in_transaction(
    cdk_id, *, expected_updated_at, confirm, confirm_used=False,
    deleted_processing_order_ref=None, now=None
) -> DeleteResult
```

- `unused`, whether unregistered or registered, requires normal confirmation.
- `submitted`, `processing`, `manual_required`, and any active store
  reservation cannot be deleted.
- `failed` and `success` require the second confirmation. The integration
  owner must first physically delete the exact linked `processing_orders` row,
  then pass that exact reference as `deleted_processing_order_ref`.
- The final delete is a version-checked physical `DELETE`. It never changes or
  deletes a store/payment order. Database triggers reject raw deletion without
  the connection-local domain authorization.

`delete_code(...)` owns its immediate transaction for isolated domain use.
`delete_code_in_transaction(...)` requires an already-active transaction on the
caller-owned connection returned through `from_connection(...)`; it never
begins, commits, or rolls back that transaction. The integration Host uses this
port after deleting the linked 03 processing-order row on the same connection,
so both physical deletes follow the caller's single commit or rollback.

Because this baseline forbids a CDK tombstone/history table, a physically
deleted row cannot itself hold an idempotent deletion receipt. The integration
layer must persist/recognize the 03 deletion receipt and retry the 01
version-checked delete after the safe order-first sequence. After all members
of a manual or store batch are deleted, 01 also has no persistent evidence of
that former batch reference. The integration layer must therefore reject later
manual acquisition, store reservation, or store fulfilment replays for a
physically deleted batch/order; 01 cannot provide that historical gate without
an explicitly forbidden extra table.

## Expected fixed failures

- `InvalidCategory`, `InvalidCode`, `DuplicateCode`, `OutOfStock`
- `CdkNotFound`, `OrderNotFound`, `InvalidState`
- `ReservationExpired`, `ReservationNotExpired`
- `IdempotencyConflict`, `ReservationReleased`, `CdkNotIssued`
- `ConfirmationRequired`, `VersionConflict`, `SchemaConflict`

Exception text never includes submitted or stored CDK plaintext.
