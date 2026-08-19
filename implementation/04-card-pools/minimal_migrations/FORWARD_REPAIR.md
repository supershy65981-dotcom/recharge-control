# Minimal card-pool v3 forward repair

This procedure is offline-only. It does not authorize a production migration.

1. Read `PRAGMA user_version`, `PRAGMA table_info(card_pools)`, and
   `PRAGMA table_info(cards)` without reading card business rows. At v3,
   also read `PRAGMA table_info(yika_card_operations)`.
2. A complete v1 schema may apply `002_atomic_order_lock.sql` once.
3. A complete v2 schema may apply `003_yika_card_operations.sql` once.
4. A complete v3 schema needs no repair.
5. At v3, verify the named partial unique indexes for current/result order
   locks and active/provider YIKA operations, plus the automatic primary-key
   and idempotency-key unique indexes. A missing or changed index is not a
   complete v3 schema and must fail closed.
6. Any partial column set, unexpected table, or other version must stop for
   manual inspection. Do not drop tables, clear occupancy, or reset counters.

The v2 migration preserves all card metadata and both tables. Existing
occupied rows keep their occupancy and counters and receive short internal
legacy order/lock references. They are not released by migration. A later
explicit terminal decision uses the same idempotent outcome path as every
other order; only an explicit card failure increments failure counters.
The v3 migration is one SQLite transaction. A failed migration must leave the
database at complete v2 so the same official script can be applied forward.
It preserves existing card rows and counters, marks legacy YIKA status as
`UNKNOWN`, and leaves their authoritative available balance stale until a
successful provider refresh. It adds only `yika_card_operations`; the final
schema is exactly `card_pools`, `cards`, and `yika_card_operations`, with no
lease, outbox, webhook, extra history table, or notification state.
`OPEN_CARD.amount_minor` may be `NULL` because YIKA's `rechargeAmount` is
optional; recharge and refund amounts remain required. Runtime transaction
failures before commit are rolled back. An unprovable commit or rollback
poisons that connection and requires a fresh process-level recovery review.
