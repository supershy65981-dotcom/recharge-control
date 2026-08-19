# Public processing-order queue contract

## Scope

The queue stores only opaque processing-order references, authoritative CDK
categories, ordering metadata, state, and opaque resource references. It stores
no CDK plaintext, customer fields, card values, browser state, or payment data.

All three categories share one `processing_orders` table and one authoritative
sequence. Category pages are filtered projections, not separate queues.

## Ordering

- `original_global_seq` is assigned atomically at creation and never changes.
- `dispatch_seq` initially equals `original_global_seq`.
- Resource shortage changes `queued` to `waiting_resource` without changing
  either sequence. Later orders may be inspected without reordering the waiter.
- Resource restoration preserves both sequences.
- Only explicit manual requeue assigns a new `dispatch_seq`; it never changes
  `original_global_seq`.

## Resource request identity

Every scanned order has a persisted, unique `resource_request_id`. A normal
retry at the same `dispatch_seq` reuses that ID so the resource side can replay
idempotently.

The normal reserve request has exactly four keys and never carries
`reason_code`:

```json
{
  "processing_order_ref": "processing_synthetic_1",
  "category": "plus",
  "dispatch_seq": 1,
  "request_id": "rrq_synthetic_current"
}
```

There is one mandatory exception: if a resource was reserved, the local queue
transaction failed, and the resource bridge atomically supersedes the old
binding while explicitly confirming `RELEASED`
with `active_lease=false`, `active_occupancy=false`, and
`pending_result=false`, that request identity is atomically superseded. The
queue first commits the old `SUPERSEDED` and new `CURRENT` binding rows in one
local transaction, then updates the processing-order pointer. If that pointer
update is interrupted, migration or the next scheduling attempt repairs it
from the immutable binding link without another resource call. The next
reserve uses the new ID while preserving the same `processing_order_ref`,
category, and `dispatch_seq`.

`resource_request_bindings` permanently retains the old row as `SUPERSEDED`,
links it to the new `CURRENT` request, and exposes fixed replay rejection reason
`REQUEST_SUPERSEDED`. A partial unique index permits at most one `CURRENT`
request per processing order, including during concurrent old/new attempts.
Terminal binding rows cannot be updated or deleted, and the supersede link is
a deferred same-order/category/dispatch foreign key.

If compensation release fails, times out, returns invalid data, reports
`UNCERTAIN`, or reports any active lease/occupancy/pending result, the existing
ID stays `CURRENT`, the order becomes `manual_required`, and no new ID is
created. Such a hold cannot be manually requeued through the generic queue
command; a separately frozen resolution protocol is required.

The compensation request extends the original four-key request with the old
`reservation_ref` and a deterministic proposed `supersede_request_id`. The
resource side must atomically release the old reservation, mark the old request
superseded, and install that proposal as current before returning success.

The explicit successful response has exactly these fields:

```json
{
  "status": "RELEASED",
  "superseded_request_id": "rrq_old_synthetic",
  "current_request_id": "rrq_new_synthetic",
  "active_lease": false,
  "active_occupancy": false,
  "pending_result": false,
  "reason_code": "REQUEST_SUPERSEDED"
}
```

The normal reservation response remains the original strict four-key object.
Old request replays use these two terminal combinations:

```json
{"status":"WAITING_RESOURCE","reservation_ref":null,"resource_ref":null,"reason_code":"REQUEST_SUPERSEDED"}
{"status":"WAITING_RESOURCE","reservation_ref":null,"resource_ref":null,"reason_code":"REQUEST_RETIRED"}
```

The 01 candidate only consumes these 04 responses; it does not implement the
04 replay endpoint. Its decoder accepts both, moves the local order to
`manual_required`, and never treats either as an ordinary resource wait.

## Manual move to queue tail

Manual requeue is separate from compensation supersede. It is allowed only for
a `waiting_resource` order whose current binding records
`NO_ELIGIBLE_RESOURCE`. The resource side must atomically confirm that the old
request was never reserved and has no reservation, lease, occupancy, or pending
result, then mark it `RETIRED` with reason `MANUAL_REQUEUE`.
The local schema permits no other reason on a `RETIRED` binding.

The dedicated retire request has exactly five keys:

```json
{
  "processing_order_ref": "processing_synthetic_1",
  "category": "plus",
  "dispatch_seq": 1,
  "request_id": "rrq_synthetic_old",
  "reason_code": "MANUAL_REQUEUE"
}
```

It never contains `reservation_ref`. Success and an idempotent replay both
return exactly the normal four-key terminal response with
`reason_code=REQUEST_RETIRED` shown above. Rejection or timeout changes no
binding.

Only after that confirmation does 03 assign a new `dispatch_seq` and a new
current request ID in one local transaction. Old replays fail closed with
`REQUEST_RETIRED`. Any prior reservation, uncertainty, or activity rejects the
ordinary requeue and creates no replacement. This operation is not mounted in
the recharge-app HTTP router.

## Release boundary

`order_queue.py` contains the 03/04 resource-reservation protocol needed for
offline queue acceptance. The recharge-app `BusinessService` and HTTP router do
not expose `schedule_next`, `claim_order`, `restore_category`, or
`record_result`. No old worker or new executor is invoked.

The old Chrome1 architecture is excluded from this release and is not a future
compatibility target. A new execution system, if any, requires a separate later
design and deployment phase.
