# Fenced order lease rollout runbook (proposal)

## Status and hard boundary

This remains a proposed operational sequence, not an executable runbook.
The branch now contains a partially integrated lease-aware Discord order
worker and shutdown safeguards, but it does not provide a verified multi-instance
rollout/drain procedure or a durable provider-operation protocol. Do not apply
the lease migration, deploy this branch, or allow production takeover based on
this document alone.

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

The current lease-aware shutdown coordinator cancels and awaits tasks in
`order_tasks`, then waits for process-wide detached heartbeat renewals before
closing Neon. If the drain is cancelled or fails, or detached renewals do not
finish within the bounded grace period, the database pool is deliberately left
open for process termination. Regression tests cover a cancellation-resistant
worker, cancellation of the cleanup coordinator, repeated cancellation, and
the detached-renewal barrier. This is a fail-closed resource-safety guard; it
does not prove that every Render instance is drained or that an old mixed-version
worker cannot continue an external provider request.

## Phase 0 — prerequisites (must be implemented and tested first)

- The branch-only maintenance/admission gate is implemented, with parser tests
  and a handler-level regression test for command processing, fail-closed
  configuration, and pre-reservation return. Before rollout, add full lifecycle
  tests and verify the setting is present on every instance. The gate alone
  does not drain existing workers.
- Keep the implemented lease-aware shutdown barrier and its regression tests;
  additionally verify the complete multi-instance drain procedure before rollout.
- Audit every active snapshot, terminal transition, and recovery mutation,
  including Render recovery and startup recovery, for lease-aware or separately
  guarded semantics.
- Extend lifecycle tests to cover the full Discord workflow against disposable
  PostgreSQL and controlled provider fakes, not only isolated lease primitives.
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
2. Apply the owner-run migration adding `lease_owner`,
   `lease_generation`, and `lease_expires_at` exactly once.
3. Verify the three columns, types, nullability/defaults, and runtime role
   privileges using read-only catalog queries.
4. Do not manually clear leases or alter generations to make rows claimable.
5. Classify pre-existing `WAITING_TZ`/`IN_PROGRESS` rows using the recorded
   drain evidence and provider reconciliation. Unknown/ambiguous rows remain
   paused for manual review; do not blindly mark them interrupted or claim
   them.

No migration should be run by application startup.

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

## Current repository status

The branch now wires `OrderLeaseContext` and `OrderLeaseWriter` into the Discord
`process_order()` lifecycle, uses fenced active snapshots and terminal CAS,
checks lease schema at startup, and restricts startup interruption to expired
owned leases. Shutdown also waits for tracked workers and detached DB renewals
before closing the pool. The maintenance/admission gate remains branch-only and
is not enabled in live Render. The operation ledger is still isolated from
GitHub/Render/Discord submission boundaries, token-reservation cleanup still
needs a lease-fenced lifecycle review, and no verified multi-instance drain
procedure exists. Production remains **NO-GO**; this document does not authorize
a Neon migration, Render deployment, or PR merge.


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
