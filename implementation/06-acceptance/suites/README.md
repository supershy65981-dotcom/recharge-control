# Cross-group suites

This directory is intentionally limited to contract declarations until the
corrected 01 delivery and matching stable 03/04 `ReservationDecision` lifecycle
deliveries arrive. The required lifecycle includes confirmed-release atomic
supersede, permanent `REQUEST_SUPERSEDED` replay failure, `manual_required` on
failed/timed-out/uncertain release, and at most one current request under
old/new concurrency. It separately includes the exact five-key
`MANUAL_REQUEUE` retire command, strict `REQUEST_RETIRED` success/replay
decision, rejection without mutation, and permanent RETIRED history. Group 06
does not implement compatibility for old shapes or old binding behavior.

The acceptance runner will not discover this suite while any contract status is
blocked or any owner manifest is missing. After the new contract artifacts and
hashes are re-discovered, 06 must add tests against that frozen version before
changing the corresponding specification statuses to ready.
