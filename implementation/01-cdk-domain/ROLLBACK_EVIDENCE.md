# Group 01 rollback and forward-repair evidence

Status: OWNER_APPROVED

Scope: the offline `recharge-app` CDK-domain release candidate only.

## Irreversible domain boundary

- Stored CDK value, case-folded uniqueness key, category, origin, legacy reference, bindings, operation results, events, and migration history are permanent.
- Issued, submitted, redeemed, disabled, and historical-disabled facts must not be erased or rewritten to make a CDK reusable.
- Redeemed and disabled are terminal. A historical or disabled CDK remains globally reserved forever.

## Safe recovery boundary

- `FORWARD_REPAIR.md` applies only to a disposable restored copy containing synthetic data, or to a separately authorized append-only repair after a verified backup and failed promotion.
- Before any production authorization, a failed rehearsal is handled by closing promotion, discarding only the disposable synthetic database, and restoring a verified synthetic copy.
- After any future authorized deployment, recovery must preserve the database and immutable history and use a separately reviewed, numbered, append-only forward repair.

## Failure triggers

- Stop promotion on a source or migration hash mismatch, incompatible schema, stale index or trigger definition, missing migration marker, transaction or commit failure, or any failed invariant/test gate.
- Keep the last verified backup unchanged until the repair rehearsal, hash verification, synthetic tests, owner approval, and architecture authorization all succeed.

## Prohibited rollback

- Do not drop or truncate CDK tables, delete history, reuse a CDK, mutate category or immutable identity, reverse terminal status, rewrite migration markers, or apply an improvised destructive down migration.
- Do not repair a production database, start or stop services, access payment assets, invoke a worker/executor, or read real data under this evidence.

This file is non-executable release-control evidence and does not authorize deployment or production operations.
