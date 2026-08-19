# Card-pool migration forward-repair drill

This is an offline rehearsal and approval artifact. It does not record or
authorize a production migration.

## Scope

The drill covers the ordered `001 -> 002 -> 003 -> 004 -> 005` schema change. Version `002`
introduced compatibility counters and the resource-request binding lifecycle;
version `003` repairs the counter meaning so successful-use count excludes failures;
version `004` preserves reservation history while permitting only compensated
request rotation after an explicit release; version `005` adds terminal manual
retirement, immutable requeue history, and current-binding uniqueness.
It does not read or modify payment data, browser profiles, customer data, or
any external service.

## Preconditions and approval gate

1. Freeze writes to the offline rehearsal copy.
2. Record the source database size, SQLite version, applied migration rows,
   `PRAGMA integrity_check`, and `PRAGMA foreign_key_check` results.
3. Create and verify a byte-for-byte restorable backup before opening the copy
   with the new code.
4. Obtain the designated release owner's approval for the exact migration
   checksums. A changed script requires a new rehearsal and approval.

## Rehearsal

1. Restore the backup into an isolated disposable location.
2. Open that copy with the migration runner. The runner must discover a
   continuous `001` through `005` sequence, reject unknown versions or checksum
   mismatches, and apply each unapplied file in its own transaction.
3. Verify every legacy card has
   `use_count = success_count` and `max_use = max_success`; failure history remains unchanged.
4. Verify every legacy result has
   `use_count_after = success_count_after`; `failure_count_after` remains unchanged.
5. Verify bindings with an existing reservation remain `reserved`; the remaining
   legacy bindings are `active_waiting` with a persisted `NO_ELIGIBLE_RESOURCE`
   decision; no binding is silently superseded or retired.
6. Verify at most one `active_waiting`, `reserved`, or `released` binding exists
   per `processing_order_ref`; superseded and retired history can coexist, while
   historical reservations authorize only the released-only compensation path.
7. Verify manual retirement accepts only never-reserved `active_waiting` requests,
   records `MANUAL_REQUEUE`, links exactly one successor with a different
   `dispatch_seq`, and preserves all terminal history.
8. Re-run integrity, foreign-key, idempotent-open, reservation, result-replay,
   terminal-replay, and both concurrent requeue paths against the migrated copy.

## Failure and forward repair

No reverse SQL is approved for `002` through `005`: SQLite table rebuilds and permanent
history fields make an improvised downgrade unsafe. If the transaction fails,
discard the isolated copy and restore again from the verified backup. If a
defect is found after a successful rehearsal, leave the source untouched and
prepare a new, append-only `006` repair migration with its own review,
checksum, backup-restore rehearsal, and release-owner approval.

Production use remains blocked until the rehearsal evidence, checksums,
backup restoration test, maintenance window, and forward-repair owner are all
explicitly approved.
