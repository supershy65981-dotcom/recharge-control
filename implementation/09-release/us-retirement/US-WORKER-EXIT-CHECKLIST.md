# US Chrome1 Worker Exit Checklist

Status: NOT_EXECUTED

This checklist is for the total architecture control window or its explicitly
authorized executor. It contains no service command, production identifier,
credential value, task detail, or customer data.

## Scope

Only the US Chrome1 worker exit boundary is in scope: new-assignment eligibility,
the primary consumer, internal polling, result retry, manual start, automatic
start or recovery, aggregate activity evidence, credential revocation,
observation, and later server retirement.

Hong Kong store orders are not migration or drain objects for this checklist.
No payment system, store implementation, mobile client, payment route, other
browser, or real business record may be inspected or changed.

The legacy Chrome1 local candidate is excluded from the 2026-08-08 release. It
must not be processed further, executed, published, used as a restore package,
or referenced by a current service. This group does not design a replacement
executor. Automatic execution, remote dispatch, real notification, and new
order-execution entry points remain closed.

The current YIKA API is not a release or retirement gate. No endpoint, field,
authentication method, or response shape may be inspected or fixed here. The
existing provider remains disabled; the replacement provider contract is
pending injection in the next phase.

## Required role proofs

1. Runtime dependency owner:
   `mandatory_us_relay_runtime_dependency_count=0`, proved only through
   non-sensitive service/dependency metadata and without a YIKA API call.
2. Group 03: `us_chrome1_new_assignment_frozen=true` with an approved freeze
   timestamp.
3. Group 03: aggregate post-freeze counts are supplied without task identifiers
   or business details.
4. Group 05: the legacy Chrome1 candidate is marked outside the current release,
   with zero current-service references and zero publication entries.
5. Total control: execution window, executor, exception owner, and evidence
   retention location are approved.

## Ordered gates

1. Verify that no running chain has a mandatory dependency on the US relay.
   This is a dependency-absence check, not a YIKA business, connectivity, or
   authentication test.
2. Have Group 03 freeze US Chrome1 new-assignment eligibility.
3. Record aggregate evidence at or after the freeze timestamp.
4. Require `new_assignments_after_freeze=0`, `active_leases=0`,
   `executing_tasks=0`, `pending_result_confirmations=0`, and
   `unresolved_exceptions=0`, unless every exception has a separately approved
   non-sensitive reference.
5. Under a later execution authorization, stop the primary Chrome1 consumer and
   close polling, result retry, manual start, and automatic start/recovery
   entries. This document does not perform those actions.
6. Verify from service-state metadata and control-plane aggregates that every
   entry is stopped and cannot recover automatically.
7. Verify that the current release contains no legacy Chrome1 script, restore
   instruction, deployment entry, service call, remote dispatch, automatic
   execution, real-notification entry, or replacement-executor design.
8. Obtain a separate approval for US business-credential revocation. Never read
   or record credential values.
9. Observe aggregate activity for the total-control-approved duration. Require
   zero new assignments, leases, executions, pending results, polling,
   heartbeat, result delivery, retry, and entry-point recovery.
10. Mark `ready_for_separately_authorized_retirement=true` only after every
    prior gate is signed. Server deletion or retirement still requires a
    separate user authorization.

## Immediate stop conditions

- A required role proof is missing, stale, or contradictory.
- A running chain still requires the US relay.
- Any new assignment appears after the freeze timestamp.
- Aggregate activity cannot reach zero and no approved exception exists.
- Service-state metadata conflicts with control-plane aggregates.
- An unlisted consumer, retry, manual, or automatic recovery entry is found.
- A current service or release artifact references the legacy worker or local
  Chrome1 candidate.
- An automatic execution, remote dispatch, real-notification, or new
  order-execution entry is open.
- Any proof would require real task details, logs, secrets, profiles, forbidden
  systems, another browser, or a current YIKA interface detail or call.

Passing this checklist prepares a retirement decision; it does not execute one.
