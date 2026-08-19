# Non-Payment Business Candidate

## Frozen scope

- Categories: `plus`, `pro_5x`, `pro_20x`.
- Hong Kong remains authoritative for CDKs, processing orders, card-resource metadata, and control state.
- The US host is not a future worker target. Only a sanitized Chrome1 source archive is retained locally.
- Browser execution after the US worker is retired is outside the current implementation.

## Verified production baselines

- `/opt/recharge-app/app.py`: SHA-256 `F0EB53613A8A03230E959B026FF47D088154C2E9E11783AD97A998D6972CAA08`.
- `/opt/recharge-control/local_admin_console/app.py`: SHA-256 `1C46F78D9B9C3B001AEFCD7B765E5B23FDD696B6012C0A1E0D6E0BFB6AC039F9`.
- `/opt/super-store/app/super-store`: SHA-256 `7EC487E960422F7D9E480FCF703D05C81DEB078D6FBA3FADFC20998227B0A5E8`.

## Ownership

- `01-cdk-domain`: CDK lifecycle, immutable category, locking, issuance, submission, redemption, and inventory projections.
- `03-order-queue`: processing-order state, global sequencing, category views, resource waiting, claims, and requeue audit.
- `04-card-pools`: pool metadata, eligibility, reservation, counters, limits, movement, and notification events.
- `02-store-contract`: candidate-only commerce integration contract. It is not independently deployable.
- `05-chrome1-archive`: sanitized local archive candidate. No browser profile, secrets, runtime state, or Edge-only assets.
- `06-acceptance`: synthetic integration tests, boundary checks, package verification, and release gates.

## Cross-domain contracts

- CDK submission returns the authoritative immutable category. Callers do not submit an expected category.
- Order-to-resource requests contain only `processing_order_ref`, `category`, `dispatch_seq`, and `request_id`.
- Card reservations return opaque resource and reservation references. They never return card details.
- Resource recovery keeps the current `dispatch_seq`. Manual requeue assigns a new tail `dispatch_seq`.
- The future browser adapter reports idempotent results separately to the order and card domains.

## Production gates

- `recharge-app` and `recharge-control` may be released only after isolated tests, migration rollback rehearsal, and baseline-hash checks pass.
- `super-store` must not be replaced, restarted, or deployed by this project. Store changes require the payment owner to merge the candidate patch.
- Payment code, payment database/configuration, Android, and payment Nginx routes remain excluded.
- No production test may use real customer data, CDKs, cards, browser profiles, tokens, or payment events.
- No full-server backup is created. Local source/artifact hashes and reversible schema steps are the minimum rollback material.
