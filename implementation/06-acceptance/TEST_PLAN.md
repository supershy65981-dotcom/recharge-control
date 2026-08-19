# 06 Synthetic Acceptance Test Plan

Status: 01/03/04 staged owner acceptance, the 03/04 strict JSON wire bridge,
and the separately authorized 07 HTTP-core technical gate pass. Independent
07 release assembly and production authorization remain pending.

## 1. Scope and execution boundary

06 consumes the isolated deliveries from 01, 03, and 04 without changing their
business implementation. The first executable acceptance pass must use only:

- Python: `C:\Users\27945\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe`
- Node: `C:\Users\27945\.cache\codex-runtimes\codex-primary-runtime\dependencies\node\bin\node.exe`
- temporary directories and newly-created SQLite databases containing synthetic
  fixtures from `specs/scenarios.json`;
- disabled or in-memory adapters for resource recovery, synthetic category
  balance input, and notification delivery;
- a frozen payment-final-state fixture. Payment implementation behavior is not a
  test subject.
- for `07_HTTP_CORE_TECHNICAL` only, a fixed file whitelist copied into 06
  `.work` and a numeric-loopback-only temporary HTTP port. DNS, external
  addresses, production services, and subprocesses remain blocked.

The runner must fail closed before importing a domain module if network blocking,
temporary-path validation, or sensitive-environment filtering cannot be installed.
It must never read an existing SQLite database, browser profile, customer/order/CDK
dataset, card dataset, payment path, Android path, or Nginx payment route.

## 2. Read-only delivery snapshot

The following real assets were visible during planning. They were still being
updated while this plan was prepared, so the runner must inventory and hash them
again after all owners declare delivery complete.

| Owner | Real asset | Observed role | Readiness |
| --- | --- | --- | --- |
| 01 | owner-root manifest, CDK source/contract/test/migration/repair sidecars | CDK owner delivery | `READY`; 24 staged tests and migration probe pass |
| 03 | owner-root manifest, queue source/contract/tests/migration repair | order/queue owner delivery | `READY`; 36 staged tests and migration probe pass |
| 04 | owner-root manifest, card domain/contracts/tests/migrations | card/Provider owner delivery | `READY`; 51 staged tests and migration probe pass |
| 07 | fixed recharge-app business-v2 and recharge-control HTTP/Provider whitelist | independent HTTP-core candidate | 28 staged tests pass; release assembly still pending |

`implementation/ARCHITECTURE.md` is the governing non-payment scope. In
particular, `super-store` is excluded and its target SHA-256 is
`7EC487E960422F7D9E480FCF703D05C81DEB078D6FBA3FADFC20998227B0A5E8`.
06 must not start, stop, rebuild, replace, or deploy it.

## 3. Current blockers that must not be hidden by adapters

1. **07 release assembly is pending.** The authorized HTTP-core PASS consumed no
   assembly manifest and does not prove final release composition or rollback
   packaging.
2. **External release gates remain open.** Payment-owner pre/post unchanged
   evidence for the fixed `super-store` hash, first real end-to-end sign-off,
   and architecture-window production authorization are absent.
3. **Future contracts remain excluded, not silently implemented.** Category
   recovery/result fanout tied to a future execution system and the replacement
   YIKA wire contract remain next-phase inputs.

Ordinary reserve remains exact four-key JSON and release remains its independent
five-key request with `reservation_ref`. Manual retirement is another exact
five-key request using `reason_code=MANUAL_REQUEUE` and forbidding
`reservation_ref`; its only success is the four-key `REQUEST_RETIRED` terminal
decision. The 06 bridge rejects every extra field, including
`idempotent_replay`, and is a test bridge, never a production adapter.

The legacy Chrome1 candidate and all old-browser execution paths are excluded
from this round and are not release objects. No new executor, worker integration,
remote dispatch, real notification, or order-execution entry may be added. The
external provider remains disabled; its replacement wire contract is explicitly
deferred to the next phase.

## 4. Unified synthetic fixtures

All acceptance cases use the values in `specs/scenarios.json`. They are visibly
synthetic and contain no customer identity or real resource data.

- Categories: `plus`, `pro_5x`, `pro_20x`; `public` is a 04 holding pool only.
- CDK examples: exact mixed case, padded exact value, wrong-case value, and a
  case-fold collision candidate.
- Store and processing references: opaque `syn-store-*` and `syn-processing-*`.
- Cards: opaque `syn-resource-*` references with integer minor-unit balances.
- Clock: fixed UTC instants around one lock deadline; no wall-clock waiting.
- Notifications: disabled or in-memory only; a network-capable adapter is an
  immediate failure.

Fixture creation must occur after the offline guard is active. Temporary database
paths must be descendants of the runner-owned temporary directory and must not
exist before the run.

## 5. Acceptance matrix

| ID | Domain | Required assertion |
| --- | --- | --- |
| `CDK-LOCK-001` | 01 | Two concurrent store orders competing for one available CDK yield one lock and one loser; no duplicate binding or event |
| `CDK-TIMEOUT-001` | 01 | Release before deadline is rejected; release at deadline returns inventory; replay is idempotent; issued CDK never auto-releases |
| `CDK-ISSUE-001` | 01/02 boundary | Replayed final-success fixture produces one issuance binding and the same issue result; 01 never reads payment |
| `CDK-CASE-001` | 01 | Submission trims Unicode edge whitespace, matches exact case only, rejects wrong case, and accepts no expected-category input |
| `CDK-UNIQUE-001` | 01 | Exact/casefold duplicates are globally rejected across categories; legacy rows remain disabled and unreusable |
| `ORDER-CLAIM-001` | 03 | Concurrent claims of one order have one winner and one claim audit transition |
| `ORDER-SKIP-001` | 03/04 | Resource-starved head keeps both sequence values and becomes waiting while a later eligible order is processed |
| `ORDER-RESTORE-001` | 03/04 | Recovery preserves current `dispatch_seq`, wins the next global scheduling opportunity, and does not preempt processing |
| `ORDER-REQUEUE-001` | 03/04 | Exact `MANUAL_REQUEUE` retire succeeds only for a never-reserved eligible waiting binding, then 03 writes one new tail sequence and request ID |
| `ORDER-RETIRED-REPLAY-001` | 03/04 | Old RETIRED ID always returns the strict `REQUEST_RETIRED` terminal decision and never enters ordinary retry |
| `ORDER-REQUEUE-REJECT-001` | 03/04 | Ever-reserved, uncertain, leased, occupied, or pending-result bindings reject ordinary manual requeue without allocating a new identity |
| `ORDER-REQUEUE-RACE-001` | 03/04 | Old replay and competing requeue races preserve permanent history and at most one CURRENT binding |
| `ORDER-SUPERSEDE-001` | 03/04 | Only confirmed compensation release plus no active lease/occupancy/pending result permits one atomic replacement ID |
| `ORDER-SUPERSEDED-REPLAY-001` | 03/04 | Old ID remains permanently `SUPERSEDED`; every replay fails with `REQUEST_SUPERSEDED`, including after reopen |
| `ORDER-SUPERSEDE-MANUAL-001` | 03/04 | Release failure, timeout, or uncertainty leaves 03 `manual_required`, retains old ID, and creates no replacement |
| `ORDER-SUPERSEDE-RACE-001` | 03/04 | Old/new and competing-new races leave at most one current request and one active resource binding |
| `CARD-RESERVE-001` | 04 | Concurrent requests cannot double-reserve one card; same request replays, changed payload conflicts, and categories never borrow |
| `CARD-MOVE-001` | 04 | Move succeeds only while idle, unoccupied, without active lease or pending result; counters and pause state survive |
| `CARD-THRESHOLD-001` | 04 | `balance_minor == minimum_balance_minor` is eligible; lower, missing, error, public, abnormal, paused, or at-limit cards are not |
| `CARD-COUNT-001` | 04 | One result increments exactly one permanent counter; identical replay does not increment; conflicting replay fails |
| `CARD-RECOVER-001` | 04 | Reaching either limit persists pause; raising a limit does not resume; explicit actor/reason recovery is required and counters never decrease |
| `CARD-NOTIFY-001` | 04 | Incidents and recovery events remain deduplicated after reopen; delivery uses disabled/mock only and exposes approved metadata only |
| `INT-01-03-001` | 01+03 | Accepted submission creates one processing order from authoritative category and opaque reference, never CDK plaintext |
| `INT-03-04-001` | 03+04 | Frozen adapter enforces separate exact reserve/release/retire JSON, both stale terminal decisions, compensation, permanent history, rejection semantics, and one-current-ID concurrency |
| `INT-RESULT-001` | future executor phase | Explicitly out of scope; no execution-result fanout is a current release gate |
| `MIGRATE-001` | 01+03+04 | Forward migrations apply only to empty synthetic DBs, are idempotent, preserve constraints, and record versions |
| `ROLLBACK-001` | 01+03+04 | Failure injected after each migration boundary restores the pre-run schema/logical snapshot or follows an owner-approved forward-fix plan |
| `BOUNDARY-001` | 01+03+04+06 | Static scan and runtime guard prove no production path, network, payment, browser, credential, or sensitive fixture access |

Detailed setup, actions, assertions, and readiness are machine-readable in
`specs/scenarios.json`.

## 6. Execution order

1. Inventory the declared delivery roots, reject symlinks/path escapes, and record
   hashes. Stop if any file changes during the run.
2. Activate offline/process guards and create the synthetic temporary workspace.
3. Run static boundary scans. Any payment-boundary or sensitive-pattern hit is a
   hard stop pending human classification; do not open an excluded file to inspect
   it.
4. Run each owner's isolated tests with the absolute Python runtime. Run the 07
   whitelist only through `http-core-technical`; do not treat it as assembly.
5. Run 01+03, then 03+04, then 01+03+04 contract scenarios only after the relevant
   contract status in `specs/contracts.json` is `ready`.
6. Run forward migration and rollback/forward-fix rehearsals on disposable copies.
7. Emit evidence and a release decision. A missing, skipped, flaky, or blocked P0
   scenario is a release failure, not a pass.

## 7. Release result semantics

- `PASS`: every P0 scenario passed against one stable, hashed delivery snapshot.
- `BLOCKED`: delivery or owner decision required; no production conclusion.
- `FAIL`: an executed assertion failed.
- `NOT_RUN`: skeleton exists but execution has not started.

Current result: **OWNER AND HTTP CORE READY / RELEASE ASSEMBLY PENDING**. The
01/03/04 owner gates, 03/04 wire bridge, and 07 HTTP-core technical gate have
formal staged evidence. No business artifact is approved for production, and
02 remains candidate-patch-only.

## 8. Preparation record

Executed with approved absolute runtimes: 34 framework tests, Python deny-all,
Python numeric-loopback-only and Node deny-all probes; staged 01/03/04 owner
suites and migration probes; the staged 03/04 strict JSON bridge; and 28 staged
07 HTTP-core tests using synthetic SQLite and one temporary loopback port.
Writes were limited to the approved 06 and 09 acceptance folders.

No payment, `super-store`, Android, Nginx payment route, real data, Profile,
Edge, Cookie, Token, current YIKA wire, old worker, executor, browser, deployment,
production service action, external interface, or real notification was read or
executed.
