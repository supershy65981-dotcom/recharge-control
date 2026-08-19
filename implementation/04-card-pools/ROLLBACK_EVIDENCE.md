# Group 04 rollback and forward-repair evidence

Status: OWNER_APPROVED

Scope: the offline `recharge-control` card-pool release candidate only.

- Migrations `001` through `005` are append-only owner artifacts and remain unchanged.
- `migrations/FORWARD_REPAIR_DRILL.md` is the owner procedure for disposable migration rehearsal and forward repair.
- Before production authorization, a failed rehearsal is handled by discarding only the disposable synthetic database and correcting the candidate with a new numbered forward migration.
- After any future authorized deployment, failure must close promotion, preserve the database and permanent binding/counter history, and use a separately reviewed forward repair. Destructive downgrade or history deletion is not approved.
- This file is release-control evidence. It is not executable migration SQL and does not authorize deployment, service operations, provider calls, notifications, or access to real data.

