# Hong Kong non-payment integration

## Release units

- `candidate/recharge-app`: CDK lifecycle, customer submission classification,
  processing-order queue, and store-facing inventory/reservation API.
- `candidate/recharge-control`: category administration, card-pool metadata,
  YIKA balance-to-pool synchronization, and notification outbox management.
- `super-store` is not a release unit. The store contract remains a handoff to
  the payment owner and this project never builds, replaces, or restarts it.

## Data ownership

- Existing `recharge.db` remains the compatibility store for the current public
  query UI and account payload. New code must not copy account payloads into the
  domain database.
- `/opt/recharge-app/business_v2.sqlite3` owns new CDKs, immutable categories,
  store locks, submission bindings, processing-order state, dispatch order, and
  idempotency records.
- Existing `local_console.db` continues to own the real card records and YIKA
  provider settings. The migration never opens or copies card-number columns.
- `/opt/recharge-control/local_admin_console/card_pool_v2.sqlite3` owns only
  non-secret pool metadata, opaque legacy-card bindings, balance eligibility,
  counters, limits, reservations, audit, and notification events.

The card-pool migration is never applied to `local_console.db`: both schemas use
the table name `cards` with incompatible meanings.

## Cross-process contract

`recharge-app` and `recharge-control` communicate only with strict JSON objects.
The resource reservation request has exactly four keys:

```text
processing_order_ref, category, dispatch_seq, request_id
```

The response always has exactly four keys:

```text
status, reservation_ref, resource_ref, reason_code
```

The scheduler command id is distinct from the per-order resource request id.
A waiting order reuses its resource request id while its dispatch sequence is
unchanged. A manual requeue assigns a new dispatch sequence and a new resource
request id. The card side may supersede an older request only when it never
reserved a card; replay of a superseded request cannot reserve anything.

## Compatibility and activation

1. Install code and create only the new domain databases with submissions and
   old remote dispatch closed.
2. Run synthetic migration and HTTP tests against disposable database paths.
3. Verify the current production source hashes still match the frozen baseline.
4. Publish `recharge-app`, verify health, then publish `recharge-control` and
   verify health. A failure restores the frozen local source copy and uses the
   forward-repair or rollback SQL for only the new domain databases.
5. Enable the new classification path only after both services report the same
   contract version. The US worker remains unable to claim new-v2 orders.
6. Store reservation and issuance remain unavailable until the payment owner
   merges and signs off the store consumer. No payment code is read here.

## Privacy boundary

Tests use generated CDKs, opaque order references, synthetic card identifiers,
fake balances, disabled notification delivery, and temporary SQLite files. They
must not open production databases, environment files, browser profiles, logs,
payment files, Android files, or Nginx payment routes.
