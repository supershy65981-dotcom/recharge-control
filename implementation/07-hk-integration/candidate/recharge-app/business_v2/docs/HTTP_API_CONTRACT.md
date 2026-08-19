# recharge-app business-v2 HTTP contract

The isolated prefix is `/api/business-v2`. `GET /health` is public. Every other
route requires the host application's authorization callback and strict
`application/json`; unknown, missing, duplicate, or incorrectly typed fields
are rejected.

The FastAPI adapter is optional at import time. `install_business_v2()` only
calls `include_router()`: it does not initialize a database, start a scheduler,
call a worker, send a notification, or connect to another service.

## CDK administration

- `POST /admin/cdks/generate`: `{category, count}`. Returns category, count,
  internal CDK IDs, and creation time. It never returns generated plaintext.
- `POST /admin/cdks/{plus|pro_5x|pro_20x}/page`:
  optional `{status, limit, offset}`. These are the three fixed inventory pages.
- `POST /admin/cdks/all/page`: optional
  `{category, status, limit, offset}`. This is the all-CDK query page.
- `POST /admin/cdks/inventory`: optional `{category}`. Without a filter, rows
  are always ordered `plus`, `pro_5x`, `pro_20x` and include zero balances.
- `POST /admin/cdks/disable`: `{cdk_id, reason, idempotency_key}`.

Page, inventory, disable, error, saga, and queue responses contain no CDK
plaintext or masked derivative.

## Store consumer commands

- `POST /store/lock`:
  `{store_order_ref, category, lock_deadline, idempotency_key}`.
- `POST /store/issue`: `{store_order_ref, idempotency_key}`.
- `POST /store/release`: `{store_order_ref, idempotency_key}`.

Only a successful `/store/issue` response contains `issue.code`. Locking and
releasing never return plaintext. The caller owns the final payment-state and
timeout decisions; this module does not read payment state or payment data.

## Processing submission and redemption

- `POST /processing/submit`:
  `{raw_cdk, processing_order_ref, idempotency_key}`.
- `POST /processing/saga`: `{processing_order_ref}`.
- `POST /processing/redeem`:
  `{processing_order_ref, success_fact_ref, idempotency_key}`.

Submission has no category input. Leading and trailing whitespace is removed by
the CDK authority, matching remains case-sensitive, and the response category
comes only from the stored CDK. Retrying the same submission repairs the local
`cdk_submitted -> queue_created -> complete` saga. Complete means only that the
CDK submission and public queue metadata exist; it does not mean execution ran.

## Public order-queue metadata

- `POST /queue/orders`: optional `{category, status, limit, offset}`.
- `POST /queue/pending`: optional `{category, limit}`; read-only priority view.
- `POST /queue/order`: `{processing_order_ref}`; minimal public projection.
- `POST /queue/pause`, `/queue/cancel`:
  `{processing_order_ref, request_id}`; explicit manual administration only.

There is no HTTP route for scheduling, claiming, resource restoration, result
recording, browser work, remote dispatch, automatic execution, or notification.
The former `/queue/dispatch` route is intentionally absent. Manual move-to-tail
also remains outside HTTP because it requires an atomic 03/04 retirement
confirmation; it is available only in the offline queue-domain contract.

## Excluded systems

Payment implementation, payment storage/configuration, super-store, Android,
Nginx payment routes, browser profiles, Edge, old Chrome1 workers, and any new
order executor are outside this delivery. Old Chrome1 local candidates are not
processed, mounted, called, or published by this package.
