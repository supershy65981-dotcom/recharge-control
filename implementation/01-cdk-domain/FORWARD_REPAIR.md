# CDK domain forward-repair evidence

Status: offline release-candidate material only. This document does not
authorize or record a production migration.

The CDK schema is append-only and preserves immutable code, binding, operation
result, submission, disable, event, and migration history. An improvised
downgrade that drops those records is not an approved recovery method.

Before a release window, the owner must rehearse against a disposable restored
copy containing synthetic data only:

1. Verify the frozen `migration.sql` SHA-256 and the matching owner test suite.
2. Verify a restorable database backup before opening the rehearsal copy.
3. Run `initialize()` twice and confirm identical validated schema markers.
4. Inject migration execution and commit-time failures and confirm the open
   transaction is rolled back without writing a success marker.
5. Confirm incompatible tables or stale trigger definitions fail closed.

If a migration attempt fails, discard the disposable copy and restore again
from the verified backup. If a defect is found after a successful migration,
leave the source backup unchanged and prepare an append-only repair version
with its own checksum, tests, backup-restore rehearsal, and release-owner
approval. No repair may delete or rewrite permanent CDK history.
