# Failure Hold and Recovery Rules

Status: NOT_EXECUTED

The default failure response is to hold at the current gate and escalate to the
total architecture control window. No failure authorizes reopening assignments,
restarting the US Chrome1 worker, restoring credentials, expanding data access,
publishing legacy scripts, designing a replacement executor, or retiring the
server.

## Before worker stop

Keep new-assignment eligibility frozen. Do not expand the action. Resolve
contradictions using only service-state metadata, aggregate counts, approved
release metadata, and non-sensitive evidence references.

## After worker stop and before credential revocation

Keep the worker and all recovery entries stopped. The rollback is to hold the
server in place, not to restart the legacy worker. Any future execution system
belongs to a separately opened design and deployment stage.

## After credential revocation

Do not restore an old credential. Any exceptional recovery requires a new
change, a new least-privilege credential issued by its owner, renewed gate
evidence, and a new observation window.

## Legacy-boundary failure

If a current service, release artifact, or configuration references the legacy
worker or local Chrome1 candidate, fail the release gate. Keep execution entries
closed and remove the reference only under the owning group's approved change.
Do not inspect, adapt, execute, publish, or delete the local candidate.

## Activity during observation

Fail the retirement gate and keep the server in place. Total control must locate
the missed entry using non-sensitive metadata, close it under separate
authorization, and restart the full observation window. The legacy worker must
not be restarted.

No failure may be investigated by reading real task or customer details, raw
logs, profiles, secrets, forbidden systems, or assets for another browser.
