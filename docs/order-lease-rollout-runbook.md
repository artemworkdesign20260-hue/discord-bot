# Fenced order lease rollout runbook (proposal)

## Status and hard boundary

This is a proposed operational sequence, not an executable runbook yet.
The current feature branch now contains lease-aware Discord order-worker
integration and a durable provider-operation ledger for GitHub publication,
Render service creation, and Discord completion notices. Those are branch
changes with unit and disposable-PostgreSQL coverage; they are not evidence
that the live production database or Render workers have been migrated.

A fresh read-only verification on 2026-12-25 reconfirmed the production
schema and clarified the existing runtime-role boundary:
- `grox_orders` contains only the six legacy columns; all three lease
  columns are absent.
- None of `grox_order_operations`, `grox_order_operation_attempts`, or
  `grox_order_operation_observations` exists.
- `grox_discord_token_reservations` has no unique index on `order_id`.
- The `grox_runtime` role exists, can log in, is not a superuser, and has no
  CREATEDB or CREATEROLE privilege. Its current table grants are confirmed:
  `grox_orders` has SELECT/INSERT/UPDATE/DELETE, while the reservation
  table has SELECT/INSERT/DELETE.
- The reservation table contains one row, with zero duplicate order IDs and
  zero orphan rows.

This was catalog/schema inspection plus aggregate SELECT queries only. No
production rows, schema, grants, or Render settings were changed. The ledger
migration's future grants remain unverified in Production because its tables
do not yet exist.

A further read-only production data preflight on 2026-12-25 found:
- `grox_orders.order_id` has a maximum of 1049 and the backing sequence is
  also at 1049 with `is_called = true`; there are no non-positive order IDs.
- There are 49 order rows across `COMPLETED` (3), `ERROR` (43),
  `INTERRUPTED` (1), and `QA_FAILED` (2). There are zero
  `WAITING_TZ`/`IN_PROGRESS` rows at the time of this check.
- Every inspected order has a positive Discord message/client identity,
  object-shaped JSON payload, and a payload status matching its row status.
- The single token reservation belongs to completed order 1049; the linked
  order has a Render service ID and the reservation has a Discord `bot_id`.
  It is not an orphan reservation and must not be cleaned up as stale state.

These are aggregate/read-only SELECT checks. The production sequence, order
rows, and token reservation were not modified.

A second read-only catalog query on 2026-12-25 refined the token-reservation
preflight:
- The `bot_id` column and its partial unique index are present; the earlier
  application-identity migration is already reflected in Production.
- The named unique index `grox_discord_token_reservations_order_id_key` is absent.
  A grouped read-only check still finds zero duplicate `order_id` values, so
  the owner-run uniqueness migration's data precondition currently passes.
- The runtime role has `USAGE` and `CREATE` on schema `public`. The
  existing base migration explicitly grants both because startup executes
  `CREATE TABLE IF NOT EXISTS` for the two legacy tables. This broader schema
  privilege is an existing design choice to review; it was not changed.
- `grox_runtime` has the required current table DML grants on both legacy
  tables. Lease columns and operation-ledger objects are still absent, so
  their effective production privileges cannot yet be verified.

A read-only audit of the live Neon production branch on 2026-12-24 found:
- Only `grox_orders` and `grox_discord_token_reservations` exist.
- `grox_orders` does not yet contain `lease_owner`, `lease_generation`, or
  `lease_expires_at`.
- The three provider-operation ledger tables do not exist.
- The unique reservation-by-order index does not exist.
- There is one token reservation, no duplicate reservation order IDs, and no
  orphaned reservation rows.
- The `grox_runtime` role exists and is login-capable. Read-only catalog checks
  confirm table-level `SELECT`, `INSERT`, `UPDATE`, and `DELETE` on
  `grox_orders`, plus `SELECT`, `INSERT`, and `DELETE` on
  `grox_discord_token_reservations`. Because the order-table grants are
  table-level (not limited to individual columns), the three new lease columns
  will inherit those existing privileges when added.
- The provider-operation ledger tables do not exist yet, so their effective
  runtime grants cannot be checked in Production. The owner-run ledger
  migration explicitly grants `SELECT/INSERT/UPDATE` on
  `grox_order_operations` and `INSERT` on the append-only attempts and
  observations tables. Disposable-PostgreSQL CI executes this migration with
  a `grox_runtime` role present; startup also checks the actual connection
  role's required ledger privileges before enabling the bot. After any future
  migration, verify the Render connection's actual database role and its
  effective privileges before opening admission.

The owner-run SQL migrations exist in the feature branch but have not been
applied. The feature branch's startup schema check is fail-closed, so deploying
it before the required schema migration would prevent the bot from starting.
Do not apply migrations, remove startup interruption, deploy lease code, or
allow automatic takeover based on this document alone.

The goal is to prevent any interval in which a legacy worker and a lease-aware
worker can both process the same order.

## Admission-gate placement in the current Discord handler

The branch implements the maintenance gate in `on_message()`. The handler
calls `bot.process_commands(message)` before checking the configured client
channel and `is_order_message()`; the gate then runs after order detection and
before duplicate suppression, `reserve_order_slot()`, or
`asyncio.create_task(process_order(...))`.

This preserves owner operator/application commands while preventing new order
work from entering the queue. The gate returns before reserving an active-client
slot or adding a recent-prompt entry. If maintenance is active, it attempts to
send one clear maintenance response and does not create a database order row.
The pure parser has focused unit tests for enabled/disabled states and malformed
configuration. A handler-level regression test now executes the actual
`on_message()` AST with controlled Discord stubs and verifies command
processing, maintenance reply, fail-closed malformed configuration, and return
before order-slot reservation. This is not a full Discord Gateway, database, or
multi-instance lifecycle test; those remain rollout gates. An invalid or
unreadable maintenance setting must fail closed (block new orders), not silently
reopen admission.

The existing shutdown helper cancels and awaits tasks in `order_tasks`, and
the application shutdown path invokes it before closing the database pool.
A focused handler-extraction regression test now verifies that all tracked
tasks receive cancellation and are awaited, including a task that temporarily
suppresses cancellation before exiting. This confirms the helper does not
close the pool while a tracked task is still unwinding. It also exposes the
availability tradeoff: there is no shutdown deadline, so a task that never
finishes cancellation can hold shutdown indefinitely until the platform kills
the process. Do not add a timeout that closes the pool underneath live tasks.
Lease integration must additionally prove that every heartbeat is stopped and
awaited before pool closure, and exercise worker success, exception,
cancellation, and shutdown.

## Phase 0 — prerequisites (must be implemented and tested first)

- The branch-only maintenance/admission gate is implemented, with parser tests
  and a handler-level regression test for command processing, fail-closed
  configuration, and pre-reservation return. Before rollout, add full lifecycle
  tests and verify the setting is present on every instance. The gate alone
  does not drain existing workers.
- Make shutdown stop admission, cancel and await every tracked order worker,
  stop/await heartbeats, and only then close the Neon pool.
- Ensure all normal active snapshots, terminal transitions, and recovery
  mutations have defined lease-aware or separately guarded semantics.
- Add lifecycle tests for claim failure, heartbeat loss, worker cancellation,
  graceful shutdown, and stale-finally behavior.
- Define how to observe every running Render instance/version and prove that
  no legacy instance remains. A single successful deployment response is not
  proof that all old processes have stopped.
- Validate the owner-run migration and runtime database grants in a disposable
  PostgreSQL environment before any live database action.

If any prerequisite is missing, stop here.

## Phase 1 — close admission and drain legacy workers

1. Enable the future maintenance gate so no new orders are acknowledged or
   scheduled. Keep operator health/diagnostic commands available.
2. Wait for in-flight work to finish where practical. For remaining workers,
   use the tested graceful shutdown path; do not kill a process while it may
   still be performing a GitHub or Render side effect unless that interruption
   is an intentional incident response.
3. Confirm each old process has stopped and its tracked workers have been
   awaited. Inspect Render's full instance/deployment state; do not infer this
   from one instance or a health endpoint alone.
4. Keep admission closed until the complete lease-aware version is deployed.
5. Record the active order IDs and reconcile any ambiguous external side
   effects (GitHub repository/commit, Render service identity/readiness) before
   classifying legacy active rows.

A drain timeout or an instance that cannot be accounted for is a hard stop.
Do not start a new worker generation while a legacy process may still run.

## Phase 2 — database preparation

1. With admission still closed and all legacy workers confirmed stopped, take
   the normal database backup/snapshot required by the operator's policy.
2. Verify the already-applied base schema and Discord application-identity
   migration: `grox_orders`, `grox_discord_token_reservations`, the
   `bot_id` column, and its partial unique index must exist. Do not assume
   that a migration filename in Git means it has been applied.
3. Apply the owner-run migration
   `migrations/2026-12-21-token-reservation-order-uniqueness.sql`. Its
   duplicate-order preflight must pass; it aborts rather than deleting
   conflicting rows. The latest read-only preflight found zero duplicate
   order IDs, but re-run that check immediately before the owner applies it.
4. Apply `migrations/2026-12-21-active-order-leases.sql` as the database
   owner to add `lease_owner`, `lease_generation`, and
   `lease_expires_at`.
5. Apply `migrations/2026-12-22-order-operation-ledger.sql` as the database
   owner. It creates the durable operation, attempt, and observation tables,
   their constraints/triggers, and the explicit runtime grants.
6. Verify all columns, types, nullability/defaults, named unique indexes,
   ledger constraints/triggers, and effective privileges for the exact
   database role used by Render. In particular, verify SELECT/INSERT/UPDATE
   on the operation table and INSERT-only access to attempt/observation rows.
7. Do not manually clear leases or alter generations to make rows claimable.
8. Classify pre-existing `WAITING_TZ`/`IN_PROGRESS` rows using the recorded
   drain evidence and provider reconciliation. Unknown/ambiguous rows remain
   paused for manual review; do not blindly mark them interrupted or claim
   them.

The migration files are tested in disposable PostgreSQL CI, but that is not
authorization to apply them to Production. No migration should be run by
application startup.

## Phase 3 — deploy lease-aware runtime while still closed

1. Deploy one complete version containing the lease context integration,
   fenced writes for every active path, terminal CAS, heartbeat supervision,
   guarded recovery, and tested shutdown behavior.
2. Keep the maintenance gate closed throughout rollout. Verify every Render
   instance is on the intended commit and no legacy process remains.
3. Run read-only readiness checks and a controlled test order only after all
   instances are confirmed lease-aware.
4. Confirm logs/metrics can distinguish claim conflict, heartbeat renewal
   failure, lease expiry/takeover, ownership-loss cancellation, and terminal
   CAS rejection without logging secrets.
5. Reconcile test order side effects and confirm exactly one terminal row
   transition.

## Phase 4 — reopen gradually

1. Reopen admission only after all checks above pass.
2. Initially monitor every order and lease transition closely.
3. Alert on repeated renew failures, unexpectedly expired leases, ownership
   conflicts, stale-write rejection, duplicate provider resources, or any
   worker processing without a confirmed claim.
4. Keep automatic takeover disabled or tightly constrained until real
   production observations show stable heartbeat timing and recovery behavior.
5. Expand traffic only after an explicit review of the observed evidence.

## Rollback rules

- Never roll back directly to a legacy worker while lease-aware workers may
  still be processing orders.
- First close admission, drain and await all lease-aware workers, verify every
  instance stopped, and reconcile in-flight external side effects.
- Only then may an operator consider a code rollback. Keep the new schema
  columns; older code may ignore them, but it must not overlap with active
  lease-aware work.
- Do not reset `lease_generation`, manually clear a live owner, or force a
  terminal status to unblock processing.
- If ownership state is uncertain, keep admission closed and investigate.

## Go/no-go checklist

A rollout is **NO-GO** unless every item is evidenced:

- [ ] Admission gate exists and has tests.
- [ ] Every legacy process and worker is stopped and accounted for.
- [ ] All external side effects from legacy in-flight orders are reconciled.
- [ ] Migration is tested and applied by an authorized database owner.
- [ ] Runtime role can perform only the required lease operations.
- [ ] All runtime active writes and terminal paths are fenced/CAS-protected.
- [ ] Heartbeat loss cancels work before further writes or new side effects.
- [ ] Recovery SQL cannot overwrite a live lease or terminal state.
- [ ] All deployed instances run the same lease-aware commit.
- [ ] Controlled order passes end-to-end verification with one terminal CAS.

## Current repository status — refreshed 2026-12-25

The current feature branch now wires the lease context into the Discord order
worker: it claims a lease before follow-up work, starts heartbeat supervision,
and routes active snapshots and terminal transitions through
`OrderLeaseWriter`. The provider-operation wrapper is used for GitHub
publication and Render service creation; the Discord completion-notice runtime
also uses the same durable operation protocol. Ambiguous provider outcomes
are reconciled by exact identity and are not automatically resubmitted.

These are feature-branch capabilities, not live-production capabilities.
The live Neon production branch still lacks all three lease columns and all
three provider-operation ledger tables. The `bot_id` column and its partial
unique index are present, but the unique token-reservation-by-order index is
absent. A read-only preflight found one reservation, zero duplicate order IDs,
and zero orphan reservations; this makes the unique-index migration's data
precondition currently pass, but does not apply or authorize the migration.
The existing `grox_runtime` role and its current grants on the two legacy
tables were re-verified read-only on 2026-12-25. The ledger grants remain
unverified until the owner-run migration creates those tables.

The branch-only maintenance/admission gate has focused parser and handler
tests, but the live Render maintenance setting and a complete multi-instance
drain have not been evidenced. The required SQL migrations remain owner-run;
no startup migration is performed. The live rollout is therefore **NO-GO**:
do not deploy the lease-aware branch or allow automatic takeover until the
database schema, runtime grants, multi-instance drain, provider reconciliation,
and rollback barriers are all verified.


## Implemented maintenance admission gate (branch-only)

The current branch now includes a small gate in `on_message()`, after
`is_order_message()` and before duplicate suppression, reservation, and task
creation. `bot.process_commands()` still runs first, so owner commands remain
available while new order prompts are blocked.

Configuration is read from `GROX_MAINTENANCE_MODE` for each candidate order:
- Unset: preserve existing admission behavior (open).
- `1`, `true`, `yes`, `on`, `enabled`: block new orders.
- `0`, `false`, `no`, `off`, `disabled`: allow new orders.
- Empty or any other value: fail closed and block new orders.

The pure parser is in `order_admission.py`; focused tests are in
`tests/test_order_admission.py`. This gate is only a local admission control:
it does not drain existing workers, prove all Render instances stopped, or
make startup recovery lease-aware. It is not enabled in the live Render
environment by this code change and must not be treated as a completed
maintenance/drain procedure.

## Discord token reservation fencing — branch-only verification (2026-12-24)

The current feature branch now requires an `OrderLeaseWriter` for every new
Discord token reservation. The raw token is hashed with SHA-256 before the
database boundary; the token-related reservation fields are its fingerprint,
order ID, and Discord application ID (the row also has a reservation timestamp). The writer rejects a mismatched order or a finalized worker. The
lease context additionally requires an active heartbeat and serializes the
operation with its write lock. PostgreSQL then locks the exact order row and
checks the active status, owner UUID, lease generation, and unexpired lease
inside the same transaction that inserts the reservation.

The reservation table's uniqueness constraints prevent reuse of a token
fingerprint, Discord application ID, or order slot by another reservation.
An exact repeat by the same order (same fingerprint and application ID) is
idempotently accepted; a changed identity or a conflict owned by another order
is rejected. The owner-run migrations are:
- `2026-12-17-discord-application-identity.sql` — adds `bot_id` and its
  partial unique index.
- `2026-12-21-token-reservation-order-uniqueness.sql` — checks for duplicate
  order IDs and aborts without deleting legacy rows before creating the
  unique order index.

Reservation release uses the same active lease fence. Runtime call sites only
release before Render submission or after a provider response that proves
there was no effect. Unknown GitHub/Render outcomes retain the reservation;
automatic orphan cleanup remains disabled.

Disposable-PostgreSQL integration now exercises concurrent inserts for
same-token, same-order, and same-application conflicts, exact same-order reuse,
and a stale worker attempting to reserve after a successor takes over. The
latest exact branch head `7f85851935b4e434496d8318bf541f7eab95298d` passed:
- Generated-project validation: **1,033 tests** on Python 3.12 and
  **1,033 tests** on Python 3.14.
- PostgreSQL lease/operation-ledger integration: **39 tests**.
- Python syntax/dependency consistency and compile-all checks on Python 3.12
  and Python 3.14.
- BuildKit validation, synthetic restricted sandbox self-test, and actual
  `order_1049` Bot 1 offline self-test.

This is branch CI evidence only. Production Neon was not changed and none of
the owner-run migrations was applied. Production still lacks the lease and
operation-ledger schema described above; the live rollout remains **NO-GO**.
