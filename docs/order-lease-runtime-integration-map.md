# Runtime integration map for fenced order leases

## Audit scope and status

Audited `main.py` on the `fix/fenced-order-leases-core` branch after the
PostgreSQL lease primitives passed their dedicated CI job.

This is an implementation map. The original 27-call inventory below is
a historical baseline; the latest runtime integration checkpoint at the end
records which calls have moved to lease-fenced persistence. No production
behavior, Neon schema, Render service, or deployment is changed by this work.

The original source snapshot contained 27 calls to `save_order(order)`.

## Current persistence behavior

`save_order()` serializes the complete in-memory `Order` and performs an
`INSERT ... ON CONFLICT (order_id) DO UPDATE`. Its update predicate blocks
writes only when the persisted row is already in a terminal/recovery status.
It does not check lease owner, lease generation, or expiry. It also does not
inspect the command tag returned by asyncpg, so a blocked terminal-row update
can look like a successful save to the caller.

Consequences:
- A stale process can overwrite a newer active snapshot while the row remains
  active.
- A lease-aware writer cannot safely be introduced by changing only the SQL
  in `save_order()`: initial insert, active saves, terminal transitions, and
  post-delivery metadata have different ownership semantics.
- Every terminal transition must become an explicit compare-and-set (CAS)
  operation matching the current owner and generation, and must clear the
  lease atomically.
- Post-delivery conversation runs after the order is `COMPLETED`; it must not
  reacquire an active-order lease or rewrite terminal status.

## Inventory of all 27 save call sites

| Function | Current source lines | Calls | Required treatment |
|---|---:|---:|---|
| `discover_requirements` | 2110, 2159, 2171, 2224 | 4 | Fenced active snapshots for initial task and replies; expiry/cancel must use terminal CAS. |
| `revise_and_test_website` | 2538 | 1 | Legacy website helper. If retained, active save must use the same lease context; do not bypass fencing. |
| `post_delivery_conversation` | 2696 | 1 | Runs after completion; separate non-status metadata policy or remove the redundant save. Never use an active lease. |
| `generate_test_and_fix_website` | 3307 | 1 | Legacy website helper; same fenced active-save rule if retained. |
| `build_and_deploy_software_bot` | 6616, 6702, 6721, 6784 | 4 | Fenced active snapshots around deterministic GitHub/Render identities and provider results; recheck ownership before each external side effect. |
| `process_order` | 6908, 6929, 6947, 6951, 7003, 7015, 7026, 7045, 7057, 7061, 7086, 7111, 7177, 7185, 7208, 7290 | 16 | Initial insert is separate; all active saves use lease fencing; ERROR/EXPIRED/CANCELLED/UNSUPPORTED/COMPLETED/INTERRUPTED transitions use terminal CAS. The finalizer must never overwrite a successor. |

The initial row is inserted in `create_order()` through
`insert_order_if_new()`, before the first `save_order()` call in
`process_order()`. Claiming must therefore occur after successful insert but before the first
`save_order()` call, thread creation, or any other order processing. If claim fails,
the worker must stop without processing.

The lease module now also provides `finalize_order_lease()`: one atomic
owner/generation/live-expiry CAS that writes a supported terminal snapshot and
clears the lease. Its SQL contract and PostgreSQL behavior are tested, but no
`main.py` caller uses it yet. Recovery-only `DEPLOYMENT_RECOVERED` remains
outside this active-worker terminal helper.

## Direct SQL status mutations outside the 27 save calls

The audit also found three direct `UPDATE grox_orders` statements in
`main.py`; they are not included in the 27-call inventory above:

| Source line | Operation | Required treatment |
|---:|---|---|
| 506 | Startup changes all `WAITING_TZ` / `IN_PROGRESS` rows to `INTERRUPTED`. | Must be replaced only as part of the coordinated lease-aware startup/recovery rollout; never run concurrently with legacy workers. |
| 681 | Render recovery changes a matching `INTERRUPTED` row to `DEPLOYMENT_RECOVERED`. | Preserve its exact service-identity guard and affected-row check; define how it coordinates with lease-aware workers before changing it. |
| 929 | Verified Render recovery changes `DEPLOYMENT_RECOVERED` to `COMPLETED`. | Preserve the advisory-lock/history reconciliation behavior and exact status CAS; do not route this through an active-order save helper. |

These recovery transitions operate on recovery/terminal states rather than the
normal active worker path. They still need explicit review during integration
because they mutate the same order record and can race with startup or
recovery. The lease migration must not weaken their current identity checks.

## Worker lifecycle requirements

A safe integration needs one worker-incarnation UUID (not a user ID and not
a secret) and a per-order fencing generation returned by PostgreSQL.

1. Insert the new order once, then atomically claim it before any processing.
2. Start the heartbeat before waiting for client input or performing external
   work. The initial clarification wait can be long enough to outlive a lease.
3. Renew well before expiry using the exact owner and generation.
4. If renewal fails or the database cannot establish ownership, cancel the
   order task and prohibit further writes and new external side effects.
5. Await heartbeat cancellation on every exit path. Do not release a lease
   from a stale `finally` block.
6. Fence every active snapshot write with order ID, owner, generation, live
   expiry, and active status.
7. Make each terminal transition a single CAS write matching order ID,
   owner, generation, and active status; update payload/status and clear
   owner/expiry atomically.
8. Treat zero affected rows as lost ownership or a state conflict, not as a
   successful save.
9. Keep post-completion follow-up separate from active-order processing.
10. On shutdown, cancel and await workers before closing the database pool.

## External side-effect boundary

A PostgreSQL lease cannot atomically fence Discord, GitHub, or Render requests.
A worker can lose its lease after checking it and before a provider accepts
the request. Existing deterministic GitHub/Render identities and read-only
reconciliation must remain in place. Add an ownership check immediately
before each new external side effect, but do not describe that check as
exactly-once delivery.

## Startup and rollout hazards

`initialize_database()` currently changes every `WAITING_TZ` and
`IN_PROGRESS` row to `INTERRUPTED` during startup. This behavior must not
simply be deleted or replaced with "claim every unowned row":

- A rolling deployment could overlap an old worker that does not understand
  leases with a new lease-aware worker.
- Existing active rows have no reliable owner-generation history.
- A legacy process may continue external work even after another process
  changes the database status.
- Expired-lease takeover is safe only after all processing workers obey the
  lease protocol.

Before enabling automatic takeover, define a coordinated rollout that drains
old workers, classifies legacy active rows, and prevents mixed-version
processing. The owner-run migration must be applied before runtime code
expects the columns. The repository's initial migration grants table-level
UPDATE to `grox_runtime`, but live Neon grants have not been inspected.

## Required tests before runtime adoption

### Persistence and state machine
- Initial insert followed by exactly one successful claim.
- Every active save path rejects wrong owner, wrong generation, expired lease,
  and terminal status.
- Each terminal CAS succeeds once, clears the lease, and cannot be replayed by
  a stale owner.
- Concurrent claim versus terminal transition never resurrects or downgrades a
  terminal row.
- A zero-row write is surfaced as a hard ownership conflict.
- Post-delivery updates cannot reopen or rewrite terminal order state.

### Worker lifecycle
- Heartbeat starts before the first long wait/external operation.
- Heartbeat renews repeatedly and is cancelled/awaited on success, error,
  timeout, cancellation, and shutdown.
- Renewal failure cancels the worker before another side effect or save.
- Cancellation and stale `finally` paths cannot overwrite a successor.
- Pool exhaustion and Neon/network errors fail closed.
- Two independent worker processes cannot both process the same order.

### Recovery and external effects
- Crash/connection-close followed by expiry allows one successor to claim.
- Startup recovery never interrupts a live lease.
- Mixed-version rollout is blocked or explicitly drained.
- Ambiguous GitHub/Render outcomes are reconciled without duplicate create
  requests.
- Provider operations remain described as at-least-once/best-effort unless the
  provider itself enforces a durable idempotency key.

## Recommended implementation sequence

1. Add and test a small persistence API: initial insert, claim, fenced active
   save, terminal CAS, and post-delivery metadata policy. Keep old
   `save_order()` unchanged until callers are migrated.
2. Add a worker lease context that owns heartbeat creation, lease-loss
   cancellation, and awaited cleanup; test it independently.
3. Migrate `process_order` and `discover_requirements` first, including all
   early returns and the finalizer.
4. Migrate the four GitHub/Render persistence points with pre-side-effect
   ownership checks and existing reconciliation.
5. Resolve or explicitly retire the legacy website helpers and the
   post-delivery save path.
6. Add lifecycle/concurrency tests, then prepare a separately reviewed
   rollout plan for startup recovery. Do not enable automatic takeover until
   old workers are drained and all runtime paths are fenced.

## Explicit non-goals

- No live Neon migration or SQL execution.
- No Render settings, environment, secret, or deployment changes.
- No removal of startup interruption behavior in this design-only step.
- No claim that a passing lease SQL test proves worker-lifecycle safety.


## Heartbeat supervisor prototype (not wired into runtime)

A standalone `order_lease_heartbeat.py` supervisor now renews through an
injected async callback at a caller-selected interval. A renewal result other
than the literal `True`, or any ordinary renewal exception, marks ownership
as lost and cancels the supervised worker. The original exception is retained
for safe caller-side classification. `stop()` cancels and awaits the heartbeat
task; the supervisor is single-use and rejects non-finite/non-positive
intervals.

Focused tests cover repeated successful renewals, false renewal, database
failure, awaited cleanup, single-use startup, and invalid intervals. This is
still only a lifecycle primitive: no production worker calls it, and it does
not itself prevent external side effects. Integration still requires the
ownership checks and fenced writes described above.


The heartbeat prototype also exits its renewal loop when the supervised worker
finishes normally, preventing an orphan heartbeat from continuing to extend a
lease after the worker has returned. Tests assert this and verify that a
truthy non-boolean renewal response is rejected fail-closed. The focused local
suite currently contains 9 passing tests; repository CI for the latest commit
has not yet been observed.


## Exact process_order insertion and shutdown boundaries

The current `process_order()` creates/inserts the order through
`create_order()`, then immediately calls the legacy `save_order(order)` at
its first persistence point, before Discord thread creation. Therefore the
lease claim must be placed after `create_order()` returns a newly inserted
order and before that first `save_order()` call. Claiming later (for example,
after the thread is created) leaves a window where two workers can perform
side effects before ownership is established.

The runtime already tracks processing tasks in `order_tasks`. Its shutdown
path calls `cancel_order_tasks()` and awaits all tracked tasks before closing
the Discord client, cleaning up the health server, and closing the database
pool. A lease-aware worker must preserve this ordering and ensure its own
heartbeat is stopped/awaited as part of the task's cleanup. The pool must not
be closed while heartbeat callbacks can still be acquiring connections.

No runtime call sites were changed in this cycle. The legacy startup update
still marks all active rows `INTERRUPTED`; this remains a hard rollout blocker
for automatic lease takeover until old workers are drained and startup logic
is redesigned under a separate reviewed change.

The heartbeat unit suite now covers 11 cases, including worker completion,
strict boolean renewal results, and shutdown while a renewal callback is
in-flight. All 11 passed in the local focused test run. Repository CI for the
latest commit has not yet been observed.


## Bounded heartbeat renewal

A renewal callback is now bounded by `renew_timeout_seconds` (default 10s).
If the database call stalls past that deadline, the supervisor records the
`TimeoutError`, marks ownership uncertain, and cancels the worker. This
prevents a hung connection/query from silently allowing the lease to expire
while the worker continues. The timeout must remain comfortably below the
lease TTL; the caller must configure both values coherently. The prototype
still does not enforce that relationship because it does not own the lease
configuration and is not wired into runtime.

Input validation also rejects non-finite, non-positive, and excessively large
interval values cleanly. Added focused tests cover a stalled renewal, timeout
validation, and huge integer intervals. These changes remain a prototype and
must pass the latest full repository CI before runtime integration.


## Strict Order snapshot adapter (not yet wired into runtime)

`order_lease_persistence.persist_active_order_snapshot(connection, order,
owner_id, generation)` is a narrow adapter for the existing dataclass
`Order`. It serializes the complete dataclass snapshot (including Unicode),
then delegates to the existing PostgreSQL fenced UPDATE primitive.

Safety properties:
- requires a dataclass instance and a UUID owner plus positive generation;
- rejects snapshots that cannot be represented as strict JSON (NaN/Infinity
  and non-JSON values are not silently emitted);
- passes the four persisted identity/state fields plus the complete payload
  to the SQL primitive;
- raises `OrderLeaseOwnershipLost` when the conditional UPDATE affects no row;
- never falls back to legacy `save_order()` after a rejected fence;
- terminal statuses are rejected by the lower-level active-only SQL primitive.

The adapter intentionally accepts an already-acquired connection rather than
owning the pool. This keeps transaction/connection lifetime explicit at each
call site and avoids hiding retries or swallowing lease conflicts.

Tests use a fake connection boundary and a patched SQL primitive; the separate
PostgreSQL integration suite continues to verify the real SQL fencing. The
adapter is not imported by `main.py` and no production call site is migrated
in this change. Before wiring, every active and terminal `save_order()`
call site must be assigned the correct lease context and terminal CAS path.


## Second-pass call-site classification (source inspection)

A second pass inspected the surrounding control flow, not only function names.
It confirms that the 27-call inventory is not 27 interchangeable active
snapshot writes:

### `discover_requirements` (4 calls)
- First task snapshot and each accepted clarification (2 call sites): active
  fenced snapshots.
- Timeout (`EXPIRED`) and explicit `!cancel` (`CANCELLED`) (2 call sites):
  terminal CAS. The helper must receive the lease context explicitly; do not
  use a module-global "current order" to smuggle it into this nested workflow.

### Legacy website helpers (2 calls)
- `revise_and_test_website` is called only from
  `post_delivery_conversation` in the inspected source. That conversation
  runs after `process_order` marks the order `COMPLETED`. Its save therefore
  cannot be treated as an active lease write. The existing legacy UPSERT
  blocks terminal rows, but ignores the affected-row result, so the caller can
  continue as if the snapshot was saved. Before migration, decide whether
  website revision remains supported; if it does, it needs a separate,
  explicitly authorized post-completion revision state machine.
- `generate_test_and_fix_website` has no call site in the inspected
  `main.py`; its save is currently dormant. Do not spend runtime migration
  effort on it until the function is either retired or called again.

### Post-delivery conversation (1 call)
The save occurs after mutating `order.task` during a website revision request,
while the persisted order is already terminal. It is not a valid active
snapshot. A metadata-only post-delivery API would need a narrowly allowlisted
column/payload update and must not reopen or overwrite terminal status. If
website revisions are retired, removing this redundant persistence path is
safer than creating that API.

### GitHub/Render builder (4 calls)
All four saves are active snapshots, but they sit on critical side-effect
boundaries:
1. persist deterministic GitHub identity before GitHub publication;
2. persist the exact published commit SHA before Render is contacted;
3. persist deterministic Render service name before Render create;
4. persist returned Render service ID/URL after the create outcome.
Each needs both the fenced save and a fresh ownership check immediately before
the corresponding external request. The fourth save must handle an ambiguous
provider result without issuing a second create.

### `process_order` (16 calls)
- Active snapshots (4 call sites): first snapshot after insert/claim, thread
  ID after thread creation, finalized task, and transition to `IN_PROGRESS`.
- Explicit terminal CAS (10 call sites): thread-creation error paths (2),
  initial-task timeout, invalid/oversized initial task (2), requirements
  failure/expiry/cancellation, oversized final task, unsupported project
  types (2), and successful completion (1). Some paths currently share a
  single call site but choose a terminal status dynamically.
- The second `COMPLETED` save after the first completion save is redundant;
  remove it only within the reviewed runtime migration, not as an isolated
  cleanup that might alter payload timing.
- The `finally` save is conditional and currently attempts to persist
  `INTERRUPTED` on cancellation, otherwise writes the current snapshot.
  It cannot remain a generic unconditional save under leases: cancellation
  must use terminal CAS only while the same live lease is still held; stale
  finally blocks must never overwrite a successor. A failed CAS must be
  surfaced as ownership loss, not logged as an ordinary retryable save.

The classification above is a source-level review, not a runtime change.
The helper signatures still do not accept lease context, and none of these
call sites has been migrated. The earlier rough group labels should not be
read as proof that all saves in a function are active writes.


## Pool-backed lease context prototype (not wired into main.py)

`order_lease_context.OrderLeaseContext` composes claim, renewal, heartbeat,
active-snapshot persistence, and terminal CAS into one explicit per-order
context. It validates local configuration before claiming, requires heartbeat
supervision before active saves/finalization, uses short-lived pool
connections per database operation, checks order identity, and stops/awaits
heartbeat before terminal CAS. A rejected CAS raises ownership loss. Cleanup
never generically releases an active lease.

The caller must start supervision with the current worker task before its
first long wait or side effect, use `save_active()` for active snapshots,
use `finalize()` for terminal transitions, and await
`stop_heartbeat()` on every exit path. If a worker exits without terminal
finalization, the lease is deliberately left to expire rather than being
released while a stale worker might still run.

This prototype is not imported by `main.py`. Startup interruption behavior
and legacy workers are unchanged. The context does not make
Discord/GitHub/Render side effects exactly-once and does not solve the
coordinated mixed-version rollout.


## Deployment gate and finalization-path findings (second control pass)

The startup path in `initialize_database()` currently performs a blanket update
of every `WAITING_TZ` and `IN_PROGRESS` row to `INTERRUPTED` (current
`main.py` lines 504-511). This runs before any worker can claim an order.
It is incompatible with lease adoption: it would terminalize eligible rows
before `claim_order_lease()` can see them. It must not simply be deleted in
isolation. During a rolling deployment, an old process that does not honor
leases could continue working while a new process claims the same row.

The schema migration adds nullable `lease_owner`, monotonic
`lease_generation`, and `lease_expires_at`; existing rows begin with
generation zero and no owner. The safe rollout therefore needs a separately
controlled drain/maintenance boundary: stop admission of new orders, stop and
await all old workers, verify no legacy process remains, then enable lease-aware
workers and only then change startup recovery. No such drain/maintenance
mechanism has been implemented here. Do not apply the schema migration or
deploy this branch as a partial rolling update.

### Claim point and status transitions

`create_order()` inserts a new `WAITING_TZ` row before returning. The only
safe first claim point in the current flow is immediately after a successful
insert/return from `create_order()`, before the first snapshot, Discord thread
creation, or other work. A duplicate insert returns `None` and must not claim.

The source review confirms 27 `save_order(order)` call sites:
- 10 active snapshots: two in `discover_requirements()`, four in
  `build_and_deploy_software_bot()`, and four in `process_order()`.
- 13 terminal writes: two in `discover_requirements()` and eleven in
  `process_order()`; some `process_order()` paths choose status dynamically.
- 2 post-completion website-revision writes: one in
  `revise_and_test_website()`, one in `post_delivery_conversation()`.
  These are not lease-active snapshots. Website revision is currently outside
  the supported Discord-bot-only product path and needs a separate decision.
- 1 dormant write in `generate_test_and_fix_website()`, which has no caller
  in the inspected `main.py`.
- 1 conditional `finally` write, which currently saves the current snapshot
  or changes a cancelling worker to `INTERRUPTED`.

Two duplicate terminal-write paths need explicit removal/guarding in the
runtime migration:
1. `discover_requirements()` already persists `EXPIRED` or `CANCELLED`
   before returning `None`; `process_order()` then reaches its
   `not final_task` branch and attempts another save. The second terminal
   write must not become a second CAS.
2. Successful completion writes `COMPLETED` twice. One terminal CAS is
   sufficient; the second write must be removed in the same reviewed migration.

The catch/finally lifecycle also needs a deliberate structure. Ordinary
exceptions should set a terminal error state and attempt one fenced terminal
CAS. Cancellation must not be swallowed by `except Exception`; after
heartbeat cancellation, a stale worker must not attempt a generic active save.
A cancelled worker may only finalize `INTERRUPTED` if its exact lease is still
live and held. If that CAS fails, record ownership loss and do not write again.

This review changed documentation only. No `main.py` call site, startup
sweeper, migration, Neon database, Render service, or deployment was changed.

## Finalization/heartbeat shutdown race review

A second-pass review found an orderly-shutdown edge case in the context
prototype: `finalize()` sets `_finalization_started` before stopping the
heartbeat, while `renew()` previously returned `False` during that window.
The heartbeat supervisor correctly interprets any non-`True` renewal as
ownership loss and cancels its worker. That could therefore cancel the worker
performing a normal terminal transition.

The context now treats renewal callbacks arriving after finalization has
started as neutral (`True`) while the heartbeat is being stopped. No database
renewal is issued in this window; `finalize()` immediately awaits heartbeat
shutdown before attempting the terminal CAS. A focused regression test asserts
that this path does not acquire a connection or call the SQL renewal helper.

This is a prototype-level race fix, not proof of end-to-end worker safety.
The latest commit must pass repository CI, and runtime integration still
requires migrating all active/terminal writes and the startup/drain protocol.

## Focused second-pass: process_order terminal and cancellation paths

The current `process_order()` control flow was re-read against the lease
context's one-shot terminal CAS contract. This is a source audit only; runtime
code remains unchanged.

### Observed legacy behavior

- `create_order()` inserts the initial row before the worker's first legacy
  `save_order()`. A lease claim must be inserted between those operations.
- Thread creation failures set `ERROR`, save, and return. The `finally`
  block then attempts another save; the legacy terminal-row predicate makes
  that second write a no-op, but the caller does not learn that it affected
  zero rows.
- Initial-task timeout, empty task, oversized task, unsupported project types,
  and normal completion each set terminal state and save before returning or
  continuing. The unconditional `finally` attempts another save afterward.
- `discover_requirements()` itself persists `EXPIRED` and `CANCELLED`
  before returning `None`. Its caller then calls `save_order()` again even
  when the state is already terminal. This is a second duplicate terminal
  path, separate from the finalizer.
- A successful bot build sets `COMPLETED` and saves, then the later
  `COMPLETED` section saves the same terminal status again. The finalizer
  attempts a third save. The legacy SQL predicate prevents overwriting the
  terminal row, but affected-row counts are ignored.
- The builder's `success=False` branches set `ERROR` or `UNSUPPORTED`
  and return without an explicit save. The `finally` block currently
  supplies that persistence. A lease migration must preserve the outcome
  while routing it through exactly one terminal CAS.
- Ordinary exceptions are caught by `except Exception`, classified as
  `ERROR` unless the order is already terminal, and persisted only by the
  `finally` save. `asyncio.CancelledError` is not caught by this handler on
  supported Python versions; it reaches `finally`, which marks a nonterminal
  order `INTERRUPTED` and attempts a legacy save.

### Required lease-aware outcome table

| Exit path | Required terminal outcome | Single terminal writer |
|---|---|---|
| Thread creation error | ERROR | process_order coordinator |
| Initial task timeout | EXPIRED | process_order coordinator |
| Invalid initial/final task | ERROR | process_order coordinator |
| Requirements timeout / !cancel | EXPIRED / CANCELLED | process_order coordinator, not nested helper |
| Unsupported platform/type | UNSUPPORTED | process_order coordinator |
| Builder returns false | ERROR or UNSUPPORTED | process_order coordinator |
| Ordinary processing exception | ERROR | process_order coordinator |
| Successful verified bot delivery | COMPLETED | process_order coordinator |
| Worker cancellation while ownership remains live | INTERRUPTED | cancellation coordinator, one CAS only |
| Heartbeat loss / ownership uncertain | no terminal write by stale worker | successor/recovery protocol only |

Nested helpers should return a typed outcome (or raise a typed exception)
rather than independently committing terminal status. In particular,
`discover_requirements()` should return the selected terminal reason to
`process_order()`; the coordinator then performs the sole terminal CAS.
The active snapshot path and terminal CAS must be distinct APIs.

### Cancellation ordering and ambiguity

A lease-aware wrapper must keep the heartbeat alive through all active
processing, then stop and await it before terminal CAS. If the heartbeat
reported loss, the old worker must not attempt `INTERRUPTED`, `ERROR`, or
any other write in `finally`. If cancellation arrives while a terminal CAS
is in flight and its outcome is ambiguous, do not retry the CAS blindly:
re-read the row through a separate recovery/reconciliation path after
ownership is re-established. The context intentionally consumes its
one-terminal-attempt right before awaiting the CAS.

### Tests required before integration

- Parameterized worker tests for every row in the outcome table: exactly one
  terminal CAS and no active snapshot after terminalization.
- Requirements helper returns EXPIRED/CANCELLED outcomes without writing
  terminal state itself.
- Builder false / unsupported outcomes are persisted once even though the
  function returns normally.
- Ordinary exception becomes ERROR exactly once; already-terminal status is
  not downgraded.
- Cancellation with a live lease becomes INTERRUPTED exactly once.
- Heartbeat loss cancels the worker and proves no further active or terminal
  DB write and no subsequent external side effect.
- Cancellation during an ambiguous terminal database call does not trigger a
  second terminal attempt.
- Post-delivery conversation starts only after COMPLETED and cannot mutate
  terminal order status.

### Decision

Do not wire `OrderLeaseContext` into `process_order()` as a small patch.
The safe unit of change is a coordinated worker-state-machine migration:
typed outcomes, one terminal coordinator, fenced active saves, pre-side-effect
ownership checks, and explicit shutdown/recovery semantics. Keep the existing
runtime behavior intact until those changes and their integration tests are
reviewed together.

## Focused second-pass: GitHub and Render side-effect boundaries

The bot-builder path was inspected from credential reservation through GitHub
publication, Render creation, and readiness verification. This is a static
source audit; no provider API was called and no runtime code was changed.

### Existing safeguards worth preserving

- Generated Discord token fingerprints are reserved before publication.
- A deterministic GitHub repository/root/branch identity is persisted before
  GitHub publication, allowing an interrupted attempt to reuse the identity.
- The published Git commit SHA is validated and persisted before Render is
  contacted.
- The deterministic Render service name is persisted immediately before the
  create request.
- Ambiguous Render create outcomes trigger read-only reconciliation by exact
  service identity; the reconciliation path does not create a second service.
- A returned Render service ID and URL are persisted before readiness checks.
- Readiness verification checks the expected commit SHA, not merely an HTTP
  response or service record.

### Lease integration gaps

These safeguards currently use legacy `save_order()`, not
`OrderLeaseContext.save_active()`. The lease context is not connected to the
builder. Consequently, none of these writes proves that the worker still owns
the current generation.

The current sequence has the following ownership gaps:

1. Token reservation and project generation can occur before any lease-aware
   worker ownership check.
2. The GitHub identity snapshot is saved before publication, but there is no
   fresh lease check immediately before the GitHub publish request.
3. The published commit SHA is saved after publication, but a worker whose
   lease expired during the provider request could still attempt this legacy
   save.
4. The Render service name is saved before create, but no lease check is
   performed immediately before the Render create request.
5. The Render service ID/URL snapshot is saved after the create response. If
   ownership was lost while the request was in flight, the stale worker still
   attempts the legacy save.
6. Readiness polling and the final success notification can continue after
   ownership changes unless the worker supervisor cancels the task. The
   prototype heartbeat can cancel its worker, but no builder currently starts
   that heartbeat or checks ownership at these boundaries.

### Required side-effect protocol

For each provider mutation, the integrated worker should:

1. Persist the deterministic identity with a fenced active snapshot.
2. Verify the heartbeat is still healthy immediately before the request.
3. Issue the provider request once.
4. If the response is definitive, persist its returned identity with another
   fenced active snapshot.
5. If the response is ambiguous, do not repeat the mutation. Stop new side
   effects and run a read-only reconciliation path under a recovery policy
   that does not let the stale worker write active state.
6. If ownership is lost while the request is in flight, preserve the
   deterministic identity and let a successor/recovery coordinator reconcile
   the provider state. The old worker must not retry, create again, or write
   snapshots.
7. Only a worker that still owns the lease may proceed to the next provider
   mutation or readiness stage.

A database check immediately before an external request narrows the race but
cannot eliminate it: lease loss can occur after the check and before provider
acceptance. Deterministic identity plus read-only reconciliation is therefore
still required. The protocol is at-least-once recovery with duplicate
suppression, not an exactly-once guarantee.

### Recovery ownership must be explicit

The existing Render reconciliation helper is read-only, but the caller's
ability to update the order after reconciliation must be separately fenced.
Do not allow a stale worker to adopt a discovered service ID into the order
snapshot. A successor with a new generation (or a dedicated recovery
coordinator with its own audited authority) must perform that persistence.

GitHub publication has a similar boundary: a stale worker must not blindly
repeat a multi-file publish. The next worker should inspect the persisted
repository identity and provider state, verify the expected commit/tree, and
only then decide whether a publish is needed. A commit SHA that was not
persisted because the worker lost ownership is an ambiguous outcome and must
be reconciled read-only before another write.

### Integration test matrix

- Lease loss before GitHub publication: no GitHub mutation is issued.
- Lease loss during GitHub publication: no second publish; successor performs
  read-only reconciliation before any retry.
- GitHub publish succeeds but fenced SHA snapshot is rejected: stale worker
  stops; recovery identifies the published commit without overwriting state.
- Lease loss before Render create: no create request is issued.
- Render create response is lost: exactly one create attempt; reconciliation
  finds the exact matching service or leaves the outcome unresolved.
- Lease loss during Render create: stale worker does not persist service ID,
  retry create, or proceed to readiness; successor reconciles.
- Reconciliation finds a service but stale generation cannot adopt it.
- Readiness polling stops on heartbeat loss and cannot emit a success
  terminal status.
- Token reservation is retained or released only by an explicit, safe
  recovery decision; generic stale-worker cleanup must not release a token
  that a successfully created service may already use.

### Decision

Do not add isolated heartbeat checks around only the GitHub and Render calls.
The safe integration unit includes the worker lifecycle, fenced snapshots,
provider-side-effect boundaries, ambiguous-outcome reconciliation, and
single terminal coordinator. Preserve the current deterministic identity and
readiness checks, but keep the lease prototype disconnected from production
until this complete path is covered by deterministic integration tests.

### GitHub atomic publisher: narrower mutation boundary

A follow-up inspection of `github_atomic_publish.py` refined the GitHub risk
assessment:

- It creates a complete tree and commit first; these objects are not visible
  through the target branch until the final ref mutation.
- Existing branches are advanced with a non-forced PATCH; new project branches
  are created only after the commit exists.
- If the final ref write throws or returns an error, the helper reads the ref
  back and accepts success only when it points to the exact new commit.
- If the read-back is unavailable or points elsewhere, it fails closed and
  tells the caller to inspect rather than blindly retry.
- Failures during tree/commit creation occur before the branch ref mutation;
  they can leave unreachable Git objects, but do not publish a partial project
  branch.

This narrows the critical lease boundary: the most important ownership check
must occur inside `publish_files_atomically()` immediately before its final
PATCH/POST ref mutation, not merely before the outer function starts. The
current helper has no callback or lease-context parameter, so the caller
cannot place a fresh check at that exact point. A future integration should
add an explicit async pre-publication guard (or split prepare from publish),
and test that a lost lease prevents the ref mutation even after tree and
commit creation. The guard reduces the race window but cannot make the
provider mutation atomic with PostgreSQL; ambiguous ref outcomes still require
the existing read-back reconciliation.

## Focused second-pass: Render startup recovery concurrency

The startup recovery path `recover_unlinked_render_services()` was inspected
alongside the Render identity matcher and recovery payload helper.

### Confirmed safeguards

- Recovery selects only `INTERRUPTED` orders with a persisted service name,
  repository root, and branch.
- It performs read-only Render lookup by exact service name, then fetches the
  candidate by ID and validates name, owner, service type, repository, branch,
  and root directory before accepting it.
- It never calls the Render create endpoint.
- Its database update is conditional on the order still being
  `INTERRUPTED` and the persisted service ID being empty or equal to the
  recovered ID. A conflicting non-empty service ID is not overwritten.
- The recovery payload helper validates and normalizes the service ID and
  optional URL.

### Remaining race to close before lease rollout

The recovery SELECT and UPDATE are separate operations. Between them, the
order payload could change. The UPDATE currently rechecks status and service
ID, but does not compare the service name, repository root, and branch against
the exact identity used for the Render lookup. It also has no lease-generation
condition. Therefore this recovery coordinator must not be treated as
lease-fenced, and a concurrent order mutation could make the earlier
read-only lookup stale before its result is linked.

Before lease integration, make the recovery UPDATE a compare-and-swap over
the full persisted identity (service name, repo root, branch, and expected
service ID) and define who owns recovery when a live lease exists. Prefer a
separate recovery authority that can only link a fully verified existing
service; it must not permit the interrupted worker to regain write authority.
Add tests that mutate each identity field between SELECT and UPDATE and prove
the recovery write affects zero rows. Also test a concurrent lease claim and
confirm recovery does not overwrite a newer generation.

### Decision

No runtime patch was made in this pass. The identity matcher itself is
strict, but the database write-back is not yet a full identity compare-and-swap.
Keep startup recovery read-only with respect to service creation and do not
enable lease rollout until the DB-side race is covered.

## Focused third pass: startup interruption and recovered-order verification

The current runtime was re-read after the Render identity-CAS test landed.

### Render recovery identity CAS: now covered

The recovery UPDATE in `recover_unlinked_render_services()` now compares all
persisted lookup identity fields (service name, repository root, branch) and
the expected service ID, in addition to requiring `INTERRUPTED`. The
PostgreSQL integration test now uses two independent connections: one reads
the recovery snapshot, the second changes each identity field, and the first
then attempts the CAS. Each stale write must affect zero rows. The runtime
query is separately checked by the AST-level test for the matching predicates.
This closes the previously documented payload-identity race for this specific
write-back; it does not add lease-generation fencing or prove end-to-end
recovery ownership.

### Startup blanket interruption remains a rollout blocker

`initialize_database()` still changes every `WAITING_TZ` and
`IN_PROGRESS` row to `INTERRUPTED` without checking `lease_owner`,
`lease_generation`, or `lease_expires_at`. If leases are introduced while
this statement remains unchanged, startup can interrupt an order whose lease
is still live in another process. It also runs before Discord startup and
before any lease-aware recovery coordinator could make an ownership decision.

Do not simply remove this statement as an isolated patch: existing legacy
workers may still be active, and the runtime does not yet claim or supervise
leases. The rollout needs a coordinated transition: stop/drain legacy workers,
then make startup recovery conditional on lease expiry and exact generation,
and test two instances starting concurrently while one holds a live lease.
No migration or runtime change is authorized by this audit.

### Recovered-order verification has an external-side-effect race

`verify_recovered_render_orders()` takes a PostgreSQL session advisory lock
per order, reads the current status, then performs Discord history lookup and
may send the completion notice. Only after that external send does it update
the row with `WHERE status = 'DEPLOYMENT_RECOVERED'`. The advisory lock
serializes this verifier against another verifier, but it does not fence
ordinary order workers or other code paths that can mutate the row.

Consequently, a concurrent status/payload change after the status read can
still allow a stale Discord completion notice before the final status UPDATE
returns zero rows. The final UPDATE prevents an incorrect database completion,
but cannot retract the already-sent message. The current verification path also
does not compare the service ID, deployment URL, published commit SHA, or
reserved bot ID again immediately before notification.

Before enabling lease-aware runtime recovery, introduce a recovery authority
or fenced recovery claim that binds the exact verified service/commit/bot
identity to one recovery generation. The notifier must prove that claim is
still current immediately before sending. Keep Discord nonce/history
deduplication as a secondary safeguard; it is not a substitute for ownership
fencing. Add deterministic tests for a competing order mutation between
preflight and notification, and for ownership loss while readiness/history
checks are in progress.

### Decision

The Render identity-CAS improvement is now implemented and covered by the
two-connection PostgreSQL test plus the runtime-query AST check. The startup
blanket interruption and recovered-order notification race remain unresolved
rollout blockers. No runtime code, Neon schema, Render service, or production
data was changed in this pass.

### Token-reservation cleanup shares the startup ownership hazard

A further pass traced the exact startup sequence in `initialize_database()`:
the blanket UPDATE first converts all `WAITING_TZ`/`IN_PROGRESS` orders to
`INTERRUPTED`; immediately afterward,
`release_orphaned_generated_discord_tokens()` deletes token reservations for
`INTERRUPTED` or `ERROR` orders whose persisted Render service name and ID
are both empty.

The cleanup predicate is reasonable only after the old worker is known to be
stopped or fenced. In a multi-instance deployment, another Grox process may
still be actively preparing an order and may not yet have persisted its
deterministic Render service name. A newly starting instance can therefore
mark that live order interrupted and delete its token reservation while the
original worker is still running. The original worker may subsequently
continue toward Render creation with a reservation that has already been
released, allowing the same Discord application token to be reserved for a
different order.

This is not fixed by the existing Render identity CAS: the cleanup DELETE
does not compare lease owner/generation, a recovery claim, or a startup-drain
epoch. Do not run this cleanup concurrently with legacy workers. During the
coordinated lease rollout, make reservation release a fenced recovery
operation that proves the relevant worker generation is no longer authorized
and that no Render create can still be in flight. Add a two-connection test
that pauses an order before service-name persistence, starts recovery cleanup
on the second connection, and proves the reservation is retained while the
first worker remains authorized. Also test that cleanup can release it after
the worker is safely fenced and the order is conclusively pre-Render.

No runtime change was made: changing the DELETE predicate alone would be
unsafe until the startup interruption and worker ownership protocol are
migrated together.

#### Exact vulnerable interval in the deployment flow

The reservation is created in `reserve_generated_discord_token()` before
`save_order()` persists the GitHub project identity. The same flow then
publishes the project to GitHub, validates and persists the published commit
SHA, and only later persists `render_service_name` immediately before the
Render create request. The startup cleanup's "no service name and no service
ID" predicate therefore covers a wider interval than "worker never started
external work": it also covers a worker that has reserved the token and is
currently publishing to GitHub or persisting the commit identity.

This makes the race concrete: instance A can hold the token reservation and
be inside GitHub publication; instance B can run startup interruption plus
orphan cleanup, delete A's reservation because the Render name is not yet
persisted, and then accept the same token for order B. If A continues after
the GitHub operation, both attempts can reach the Render boundary with the
same bot token. The fact that A has not yet sent a Render create request does
not make its reservation safe to release.

The required concurrency test must pause A after the token reservation
succeeds but before `render_service_name` is persisted (ideally while the
GitHub publish call is blocked). B then runs the actual cleanup SQL. Assert
that A's reservation remains unavailable to a second order while A's worker
generation is still authorized. In a separate case, fence A, prove it cannot
resume toward Render, then permit cleanup and prove a new reservation can be
created. This test should exercise the startup status transition and cleanup
together, not only the DELETE statement in isolation.

## Focused fourth pass: startup/shutdown ordering and lease rollout barrier

The startup and shutdown entry points were traced end to end.

### Observed lifecycle

1. `main()` starts the health server and retries `initialize_database()` before
   opening the Discord Gateway connection.
2. `initialize_database()` validates the existing schema, then unconditionally
   marks every `WAITING_TZ` and `IN_PROGRESS` row as `INTERRUPTED`.
3. It next calls `release_orphaned_generated_discord_tokens()`, then schedules
   read-only Render reconciliation.
4. Only after database initialization succeeds does `main()` call
   `bot.start()`.
5. On orderly shutdown, `main()` cancels and awaits this process's tracked
   `order_tasks`, closes the Discord client, then closes the database pool.

The in-process shutdown order is sensible, but it does not prove that a
separate old process has stopped. A hard crash, forced termination, or
overlapping deployment can leave another process executing an order while a
new process performs steps 2 and 3. The current startup transition therefore
cannot be made safe merely by adding lease columns or changing the cleanup
DELETE.

### Required rollout barrier

Lease adoption must be a coordinated, fail-closed deployment transition:

- First stop routing new order work to legacy workers.
- Drain or explicitly terminate every legacy worker and verify that no
  legacy process can continue external work. A database lease cannot fence a
  process that does not know about leases.
- Only after that barrier, deploy the lease-aware worker and enable claims.
- Make startup recovery and token cleanup conditional on the lease/recovery
  authority protocol; do not blanket-interrupt rows with a live lease.
- Keep the runtime unable to process orders if the required lease schema or
  rollout mode is missing. Do not silently fall back to legacy writes.
- Do not allow old and new worker versions to process the same order during
  the transition.

A global advisory lock alone is not a substitute for draining legacy workers:
old code does not acquire it, and therefore cannot be excluded by it.

### Required verification matrix

Use disposable PostgreSQL and deterministic barriers, not Neon or production:

1. Worker A claims an order and pauses before persisting the Render service
   name. Startup worker B must not interrupt A or delete A's token reservation.
2. Worker A pauses during GitHub publication after token reservation. B must
   not make the same token available to another order while A remains
   authorized.
3. Expire/fence A's lease, then prove A cannot renew, save an active snapshot,
   finalize, or pass the worker's pre-side-effect ownership check.
4. Only after A is fenced and the order is conclusively pre-Render may cleanup
   release the token. If Render creation may have been submitted, retain the
   reservation and reconcile the deterministic service identity first.
5. Start two lease-aware instances concurrently. Exactly one may claim each
   active order; neither may interrupt a live lease.
6. Simulate orderly cancellation and abrupt process loss separately. A clean
   shutdown is not evidence that crash recovery is safe.

External provider calls remain a separate boundary: PostgreSQL fencing cannot
cancel or retract a GitHub/Render/Discord request already accepted by that
provider. Persist deterministic intent before each side effect, retain
reservations on ambiguous outcomes, and reconcile by exact provider identity
before retrying. Do not claim exactly-once provider delivery.

### Decision

No runtime code, database schema, Neon data, or Render service was changed.
The startup lifecycle confirms that lease rollout requires a legacy-worker
drain barrier before any new startup recovery behavior is enabled. The
existing lease primitives are useful building blocks, but are not yet a
complete worker lifecycle or deployment protocol.

## Focused fifth pass: external side-effect authorization boundary

The lease context and the live deployment path were compared directly.

### Confirmed gap

`OrderLeaseContext` currently fences PostgreSQL active snapshots and terminal
finalization. It has no public `assert_owned()` or provider-operation protocol,
and `build_and_deploy_software_bot()` does not import or use the context.
The deployment path still uses legacy `save_order()` around GitHub publication
and Render creation.

Adding a simple ownership SELECT immediately before a provider call would
reduce the stale-worker window but would not close it: the lease can expire
after the SELECT and before the remote service accepts the request. PostgreSQL
cannot revoke a request already in flight, nor can a database generation
number force GitHub or Render to reject a stale caller.

### Side-effect protocol required for runtime integration

Treat every external operation as a durable intent/result pair:

1. Under the live lease, persist an operation intent containing order ID,
   lease generation, operation kind, and deterministic provider identity.
   The write must be fenced and committed before the provider request.
2. Perform the provider request using the deterministic identity. Never
   invent a new repository, branch, or Render service name on retry.
3. Persist the observed provider result with a fenced compare-and-set against
   the same generation and operation intent.
4. If the response is ambiguous or the lease is lost, do not blindly repeat
   a create request. Reconcile the exact provider identity read-only.
5. A successor may continue only after it has established the provider
   outcome. If the outcome cannot be established, retain the token
   reservation and leave the order in a recoverable, non-terminal state.
6. Before a later side effect, the current worker must still hold its lease
   and the prior operation must have a durable, reconciled result. This check
   is necessary but not a remote fencing guarantee; deterministic provider
   identity and reconciliation remain mandatory.

The intent/result record should be a dedicated operation ledger or an
equivalent structured, generation-fenced payload. Do not overload a single
`render_service_name` field to represent both "create not yet submitted",
"request may be in flight", and "service confirmed". Those states have
different safe recovery actions.

### Per-provider recovery rules

- GitHub publication: persist repository path and branch before publication;
  on timeout, inspect the exact repository/branch and commit state before
  retrying. Record the exact published commit SHA before allowing Render
  creation.
- Render creation: persist deterministic service name and a
  `CREATE_SUBMITTED/OUTCOME_UNKNOWN` intent before the request. After a
  timeout or worker loss, look up only that exact service identity and
  validate owner, repository, branch, and service type. Do not issue another
  create while the first outcome is unknown.
- Discord completion notice: use a durable notification intent and
  history/nonce deduplication, but do not treat deduplication as a lease fence.
  A stale sender can still deliver a message after losing database ownership.

### Required deterministic tests

- Pause worker A after its fenced intent commit but before the provider call;
  expire its lease and let B claim. Verify A's later database result write is
  rejected, and B reconciles the deterministic provider identity before any
  retry.
- Pause A after the provider accepts a create but before A persists the
  response. Let B recover. Verify B discovers the existing resource and does
  not create a duplicate.
- Simulate timeout both before provider acceptance and after provider
  acceptance. The recovery path must not assume either outcome from the
  exception type alone.
- Lose A's lease between the preflight check and the provider call. Confirm
  the test does not falsely claim that PostgreSQL fencing prevented the
  already-authorized network request; instead verify deterministic
  reconciliation prevents a duplicate and stale DB writes are rejected.
- Verify that the token reservation remains held for every
  `OUTCOME_UNKNOWN` Render create, and is released only after the provider
  outcome proves no service was created and the old worker is fenced.

### Decision

Do not add a standalone `assert_owned()` and call that sufficient protection:
it cannot make a remote provider participate in PostgreSQL fencing. The
current prototype is a sound DB compare-and-set foundation, not a complete
external-side-effect coordinator. Runtime integration remains blocked until
the operation-intent/result state machine and its two-worker recovery tests
are implemented. No runtime code, Neon schema/data, or Render service was
changed in this pass.


## Verification checkpoint — 2026-12-22 (PR #264)

The current source was re-read after the latest CI completed. This checkpoint is an audit record, not a runtime integration:

- PR #264 remains open as Draft; the current branch head at this checkpoint is `2485aca2e402ae41ce53234f36750f1d80696cef`.
- Both `push` and `pull_request` workflows completed successfully: 12/12 jobs across the two events.
- The generated-project validation job ran **583 tests** on Python 3.12 and **583 tests** on Python 3.14 for each event.
- The disposable PostgreSQL 16 integration job ran **18 tests** for each event, including competing claims, stale-owner fencing, expiry/takeover, finalization CAS, and cancellation behavior.
- Syntax/dependency consistency checks and full Python module compilation passed on Python 3.12 and 3.14.

A direct source inspection confirms the rollout blocker remains unchanged: `main.py` does not import or call `OrderLeaseContext`, `OrderLeaseHeartbeat`, `persist_active_order_snapshot`, or `finalize_order_lease`. The active worker still calls legacy `save_order(order)`, including its finalizer. The runtime lease primitives and their tests therefore do not yet protect live Grox order processing. The existing inventory of 27 active/terminal save call sites and three direct status updates remains the migration scope.

The Render timeout tests currently cover an ambiguous response followed by reconciliation of an existing deterministic service, and orchestration tests cover retaining token reservations on uncertain creation. They do not yet prove the cross-worker late-sender barrier: worker A pauses after durable submission intent, worker B takes over and sees no service, then A resumes. The operation-ledger design explicitly requires that test and forbids retry based only on one negative lookup.

Next safe implementation sequence: (1) finish operation-ledger schema and fenced transition helpers in disposable PostgreSQL; (2) add deterministic two-worker provider barriers, including the late-sender race; (3) integrate the complete worker lifecycle and all 27 persistence sites in an isolated branch with startup/shutdown rollout barriers; (4) only then plan a reviewed migration/deployment. No Neon migration, Render mutation, production change, or PR merge was performed.


## Runtime integration checkpoint — 2026-12-22 (PR #264)

The Discord worker lifecycle is now wired to PostgreSQL leases on the feature
branch:
- Claim occurs immediately after the unique order insert and before thread
  creation, client input, or provider activity.
- Heartbeat supervision starts before the first active snapshot save.
- `OrderLeaseWriter` fences 16 process-order writes, four requirement
  discovery writes, and four GitHub/Render deployment identity writes.
- Terminal status and payload are committed through one fenced CAS; repeated
  saves of the same terminal status are idempotent in the worker adapter.
- Startup requires `lease_owner`, `lease_generation`, and
  `lease_expires_at`; only active rows without a live lease are marked
  `INTERRUPTED`.
- Lease ownership loss stops the stale worker's shared cleanup and Discord
  notification paths.

The three remaining legacy `save_order(order)` calls belong to website-only
helpers/follow-up code. Website generation is disabled in the active Discord
order route, but these paths must stay out of any future enabled workflow until
they receive an explicit persistence policy.

The operation ledger is not yet wired around external GitHub/Render calls.
The current database fence protects subsequent writes, not an already-sent
provider request. Provider intent/result reconciliation, lease-fenced token
reservation cleanup, repeated-cancellation shutdown tests, and mixed-version
rollout barriers remain required.

Latest verified head at this checkpoint:
`460ac46378ac84a7ee618c3edfd4fd236d112076`. Both `push` and
`pull_request` workflows passed: 607 unit/generated-project tests on each
Python version (3.12 and 3.14), 24 disposable PostgreSQL 16 integration tests,
and syntax/dependency checks on both Python versions. All 10 jobs succeeded.
These checks do not prove live Discord/GitHub/Render end-to-end behavior. No
Neon migration, Render deployment, production change, or PR merge was
performed.


## GitHub provider-operation runtime integration — 2026-12-22 (Draft PR #267)

The first external provider is now routed through the durable operation ledger:

- Before publication, the active `OrderLeaseWriter` stores an immutable
  operation identity for the exact repository, generated branch, project root,
  base branch, and a SHA-256 request fingerprint built from the sorted file
  paths and content digests. Raw source contents and credentials are not stored
  in the ledger.
- The writer commits `SUBMISSION_POSSIBLE` and an append-only attempt record
  under the exact live order owner/generation before the GitHub publisher runs.
- A successful publisher result is stored as `CONFIRMED` evidence. A later
  worker may reuse that confirmed commit/tree evidence without publishing a
  second commit.
- A publisher exception is recorded as `OUTCOME_UNKNOWN`; the Discord token
  reservation is retained and Render is not contacted.
- Existing `SUBMISSION_POSSIBLE`, `OUTCOME_UNKNOWN`, or
  `REJECTED_NO_EFFECT` states block another GitHub submission. They require
  a provider-specific read-only reconciliation policy before a retry can be
  considered.
- If the lease is lost while writing evidence, the stale worker stops and
  does not send the failure notice or continue to Render.

Focused runtime tests cover first submission, confirmed-result reuse, unknown
outcome blocking, and lease loss during observation. The PostgreSQL operation
ledger suite continues to exercise append-only attempts/observations,
immutable identity, takeover fencing, and the late-sender barrier.

This is intentionally not an exactly-once claim: a request already authorized
by PostgreSQL can still be sent late by a process that has lost its lease.
The ledger prevents a successor from blindly issuing a duplicate; it does not
remotely fence GitHub. Deterministic branch identity and exact GitHub
reconciliation are the next required step before allowing automated recovery
from `OUTCOME_UNKNOWN`.

Render creation and Discord completion notices are not yet wired to this
runtime helper. No live Neon migration, production deployment, secret change,
Render mutation, or PR merge was performed.


## Exact GitHub reconciliation — 2026-12-22 (Draft follow-up)

The GitHub recovery callback now performs read-only verification against the
persisted repository, generated branch, project root, and immutable request
fingerprint context:

- Read the exact branch ref and its current commit.
- Require the expected commit message.
- Read the commit tree recursively and fail closed if GitHub marks it truncated.
- Compute canonical Git blob SHA-1 values for every expected generated file and
  compare the complete set of blobs under the unique project root. Extra,
  missing, or mismatched files do not count as a match.
- Only a fully matching tree is recorded as CONFIRMED evidence under the
  successor's current live order fence.
- A missing branch or negative/mismatched lookup leaves the operation in its
  unresolved state. It is not permission to publish again: the previous worker
  may still be a late sender. A later attempt can reconcile again after the
  provider has had time to expose the accepted commit.
- Read errors, invalid JSON, invalid SHAs, or truncated trees are treated as
  recovery-required, never as proof of absence.

The recovery callback is read-only and runs while the local GitHub publisher
lock is held. It does not create branches, commits, or refs. Render creation
is still not connected to the operation ledger, and production rollout remains
blocked on the owner-reviewed Neon migration and coordinated worker-version
drain.


## Render service creation runtime integration — 2026-12-22 (Draft follow-up)

Render creation now uses the same durable provider-operation wrapper:

- The immutable operation identity includes the deterministic service name,
  repository, generated branch, project root, published Git commit, service
  type/runtime/plan/region, and health-check path.
- The request fingerprint includes SHA-256 digests of each Render environment
  value. Raw Discord tokens, API keys, and database URLs are not written to the
  operation ledger.
- The exact live order lease authorizes the one Render submission before the
  provider call. The provider result is recorded as CONFIRMED before the order
  snapshot stores the returned service ID/URL.
- If the provider explicitly classifies the request as certain no-effect,
  the ledger records REJECTED_NO_EFFECT and the token reservation may be
  released under the same live order fence. This state is terminal for
  automatic retry.
- Ambiguous errors become OUTCOME_UNKNOWN and retain the Discord token
  reservation. A successor performs read-only owner/service lookup and
  validates the complete deterministic service identity before recording
  CONFIRMED.
- A negative or failed lookup does not authorize another POST. The old worker
  may still be a late sender; a later reconciliation can confirm the service
  once it becomes visible.
- A confirmed Render result is reused after restart without another service
  creation. If evidence cannot be written because the lease was lost, the stale
  worker stops before further order writes or readiness checks.

The owner lookup used by recovery is read-only. The existing
`deploy_project_to_render` helper still performs its own bounded
reconciliation after ambiguous responses; the outer operation ledger now
covers crashes before submission, lost responses, and successor recovery.

Discord completion notices are not yet operation-ledger-backed. The owner-run
Neon migration remains unapplied, and no Render or production mutation was
performed. A coordinated mixed-version drain is still required before
runtime rollout.


## Interrupted-order recovery handoff — 2026-12-22

Provider exceptions classified as `OUTCOME_UNKNOWN` or
`ProviderOperationRecoveryRequired` now leave the order in terminal
`INTERRUPTED`, rather than falsely reporting a definitive `ERROR`.
The lease is finalized and released, preserving the deterministic provider
identity in the order payload.

For Render operations, the existing startup `recover_unlinked_render_services`
path performs read-only owner/service reconciliation for interrupted orders
that already have a persisted Render service name, repository path, and branch.
A matching service is linked as `DEPLOYMENT_RECOVERED` and passed to the
existing bounded readiness/Discord-token verification flow. A negative lookup
does not create another service.

This handoff is intentionally limited: an interrupted GitHub publication that
has not yet reached the Render-name persistence stage is retained safely but
does not yet have a fully automated end-to-end resume path. Its exact GitHub
reconciliation helper is available when the operation is resumed, but startup
does not yet regenerate the lost in-memory Discord token or automatically
continue from GitHub to Render. That recovery path remains an explicit
pre-production gate; no duplicate provider request is made to compensate.


## Discord completion notice runtime integration — 2026-12-22 (Draft follow-up)

The final order-completed notice is now sent while the order is still
`IN_PROGRESS`. Only after the operation ledger records CONFIRMED evidence does
the worker persist the terminal `COMPLETED` status and release the order lease.

- The operation identity binds order ID, Discord thread/channel ID, bot user
  ID, notice kind, exact content SHA-256, and a stable 25-character nonce.
  Message contents are not copied into the ledger.
- The send path uses discord.py's own rate-limit-aware HTTP client and the
  Discord Create Message REST field `enforce_nonce=true`. The library's
  high-level `Messageable.send` API does not expose that field in the pinned
  discord.py version.
- If the send response is lost, the successor searches recent thread history
  for the exact bot-authored completion content. A match is recorded as
  CONFIRMED; a negative or failed lookup blocks another send.
- Discord's enforced nonce window is short, so it is only an additional guard
  for rapid retries, not the durable correctness mechanism. The operation
  ledger and exact history reconciliation remain authoritative.
- The recovered-Render finalizer uses the same deterministic nonce and an
  expanded history scan before sending. It remains protected by the existing
  PostgreSQL advisory lock across Grox instances.

This closes the normal crash window between Discord accepting the completion
message and Grox saving `COMPLETED`. The recovered-Render finalizer is still a
separate recovery path; its durable operation-ledger state reconciliation and
the broader interrupted-GitHub resume workflow remain rollout gates.

No production Discord message was sent by this change. No Neon migration,
Render mutation/deployment, secret change, or PR merge was performed.


The recovered-Render finalizer also checks the durable completion-notice
operation state while holding its PostgreSQL advisory lock. It now routes the
notice through `send_order_completion_notice()` with `reconcile_planned=True`,
using the same lease-fenced operation protocol as the normal worker. An exact
bot-authored history match is recorded as durable `CONFIRMED` evidence: a
`PLANNED` operation first consumes its single submission authorization, while
`SUBMISSION_POSSIBLE` or `OUTCOME_UNKNOWN` advances directly through the
observation API. If history has no exact match, or history cannot be read, the
operation remains unresolved and no second Discord send is authorized. The
recovered order is finalized only after the operation is confirmed.


## Interrupted GitHub project restoration — 2026-12-22 (Draft follow-up)

The GitHub operation identity now stores a content-free Git blob manifest:
full project paths mapped to canonical Git blob SHA-1 values. It does not store
source contents or credentials.

When a worker resumes an order with a persisted repository path and branch, it
reads the existing GitHub operation under the current live lease before calling
Gemini:

- CONFIRMED, SUBMISSION_POSSIBLE, and OUTCOME_UNKNOWN operations require the
  stored manifest. The exact branch ref, commit message, recursive tree, and
  complete blob map are checked read-only.
- A matching branch is fetched blob-by-blob; every decoded file is re-hashed
  against its Git blob SHA before being returned to the build pipeline.
- An unresolved operation is recorded CONFIRMED under the current lease only
  after the exact manifest is proven.
- If the branch is absent, truncated, mismatched, or unreadable, the order
  remains INTERRUPTED. The worker does not regenerate different code, publish
  a second commit, request another token, or start Render.
- A confirmed operation also requires the fetched branch commit SHA to equal
  the stored confirmed commit.

This avoids Gemini producing a different file set on a retry and colliding
with the immutable operation fingerprint. It restores the exact source files
needed to continue toward Render after GitHub publication was accepted.

A remaining credential limitation is explicit: the raw Discord bot token is
held only in memory and is not recoverable after process loss. The user must
re-enter the same token through the private token form before Render can be
created or resumed. The Render operation fingerprint will reject a changed
token for an existing uncertain Render operation; no secret is persisted to
work around that constraint.


The private Discord token form may be used again for the same interrupted order
only when the submitted token fingerprint and Discord application ID exactly
match that order's existing reservation. The database uniqueness constraints
still reject reuse by another order or replacement with a different token.
This permits a resumed deployment to re-enter the same credential without
storing the raw token or weakening cross-order identity isolation.


An owner-only `/resume-order <order_id>` command now provides an explicit
recovery entry point. It accepts only INTERRUPTED/lease-free IN_PROGRESS
orders with durable PLANNED, SUBMISSION_POSSIBLE, OUTCOME_UNKNOWN, or
CONFIRMED provider operations, validates the saved thread,
reserves the local client slot, and transitions the row back to IN_PROGRESS
only when no live lease exists. The resumed worker then claims a fresh
PostgreSQL generation before it reads operation state, restores the exact
GitHub file manifest, requests the same Discord token again, and continues
through the fenced Render and completion-notice paths. A second Grox instance
cannot claim the same order concurrently.


The explicit resume command also accepts `DEPLOYMENT_RECOVERED` orders when a
Discord completion-notice operation remains unresolved. It reclaims the order
under a fresh lease and repeats only read-only provider reconciliation; if
Discord history still cannot prove delivery, the operation remains blocked
rather than issuing a duplicate message.

## Initial Discord thread creation recovery gap — 2026-12-24

A focused audit of the current `main.py` worker and recovery paths found an
uncovered crash window before the first durable provider operation:

1. `process_order()` inserts the order and claims its lease.
2. It calls `create_order_thread_with_retry()`, which issues Discord
   `message.create_thread()`.
3. Only after Discord returns does the worker persist `order.thread_id`.

If Discord accepts the thread creation but the process exits before step 3,
the order remains interrupted with no persisted thread ID. The current
owner-only `/resume-order` command reconstructs the order from its payload
but rejects any order whose `thread_id` is not positive, then requires a
fetched `discord.Thread`. Its eligibility check also requires a durable
provider operation (except the narrow same-token re-entry case). The startup
recovery query is specifically for confirmed Render service operations and
does not discover initial Discord threads.

Consequently, this initial-thread crash window has no complete automatic or
owner-command recovery path today. This is distinct from the already
ledger-protected final completion notice and must not be described as covered
by that protocol.

### Safe remediation requirements (not implemented here)

- Persist an explicit pre-thread stage/intent under the active order lease
  before calling Discord.
- On recovery, retrieve the original source message using its persisted
  channel/message identity and reconcile the thread using Discord's
  authoritative thread identity; verify the exact parent channel and starter
  message before attaching it to the order.
- If reconciliation proves an existing thread, persist its ID under the
  current lease before resuming.
- If the provider lookup is unavailable or identity is ambiguous, leave the
  order interrupted. Do not create another thread based only on a negative,
  incomplete, or failed lookup.
- If no thread exists and a create is considered, define a durable submission
  fence and an explicit policy for ambiguous create responses before allowing
  another POST. A PostgreSQL lease alone cannot prevent a late Discord request
  from an old worker.
- Extend `/resume-order` eligibility narrowly for this pre-provider stage;
  do not weaken the existing requirement for unresolved durable operations
  on GitHub/Render/Discord deployment work.

Required regression tests include: crash after Discord accepts thread but
before the order snapshot save; exact existing-thread recovery; wrong-parent
and wrong-starter rejection; unavailable lookup fail-closed; create timeout
with later exact reconciliation; two-worker takeover/late-sender barrier; and
proof that no second thread-create request is issued when the outcome is
ambiguous.

This is a source-inspection finding, not a live Discord API test. No runtime
code, production Discord state, Neon schema, Render service, or deployment was
changed by this audit.

### discord.py 2.7.1 identity semantics verified against upstream source

The pinned dependency is `discord.py==2.7.1`. Its upstream implementation
confirms the following facts:

- `Message.thread` is only a guild-cache lookup by the source message ID.
  It does not retrieve archived threads; a cache miss is not proof that no
  thread exists.
- `Message.fetch_thread()` performs an API fetch for the public thread attached
  to that exact source message. The library documents `NotFound` when no
  thread is attached, and separately documents `Forbidden` and
  `HTTPException` for inaccessible or failed lookups.
- `Thread.id` is explicitly documented as the same ID as the thread starter
  message ID. `Thread.parent_id` identifies the parent channel, and
  `Thread.owner_id` identifies its creator.

This gives recovery a much stronger identity proof than searching by thread
name: fetch the original source message from its persisted parent channel,
call `fetch_thread()`, and require the returned thread ID to equal the
persisted source message ID and its parent ID to equal the persisted channel
ID. The exact starter-message identity is therefore inherent in the API
lookup; the parent check is still required.

The current `Order` dataclass and `create_order()` now persist
`source_channel_id` for newly created orders. This closes the missing-identity
prerequisite for new payloads, but it does not yet implement reconciliation:
`/resume-order` still requires `thread_id > 0` and does not use
`source_channel_id` to fetch the original source message or call
`Message.fetch_thread()`. Older payloads without `source_channel_id` must remain
fail-closed; the recovery code must not infer a parent channel from a thread
name or scan unrelated channels.

A successful `fetch_thread()` can reconcile a thread that already exists,
including one no longer in the local cache. A `NotFound` response is the only
documented negative result suitable for considering the thread absent;
Forbidden, other HTTP failures, timeouts, or malformed identity remain
unresolved. Even after NotFound, automatic creation must not be enabled until
a durable submission fence and late-worker exclusion protocol are designed.
The initial intake stage also needs its own resume path: the existing
deployment-resume worker cannot safely replace the greeting and initial-TZ
collection stage.

The current generic exception handler around initial thread creation also marks
the order `ERROR` after an HTTP timeout or other caught exception. Since the
owner resume command does not accept `ERROR`, a lost create response can strand
the order even when the process remains alive long enough to record the error.
This reinforces the requirement to classify ambiguous create outcomes as
`INTERRUPTED` only after a durable pre-create intent is added; simply changing
the status today would still be unsafe because there is no thread reconciliation
path or persisted source channel identity.

No runtime change is made by this clarification. Upstream source reviewed:
`Rapptz/discord.py` tag `v2.7.1`, `discord/message.py` and
`discord/threads.py`.

### Read-only exact Discord thread lookup helper

The branch now contains `discord_thread_recovery.fetch_existing_order_thread()`.
It is intentionally a read-only primitive: it resolves the persisted parent
channel, fetches only the exact persisted starter message, calls that message's
`fetch_thread()`, and validates the fetched parent-channel object ID, the
starter-message ID, and the returned thread's parent channel ID. It returns `found`, `absent`, or `unresolved`; only
`Message.fetch_thread()` returning `discord.NotFound` is classified as
`absent`. A missing source message, inaccessible channel, Forbidden, HTTP
failure, timeout, malformed identity, or unexpected response remains
`unresolved`.

The helper never calls `create_thread()`, never changes order state, and is
not yet wired into `/resume-order`. This is deliberate: an existing thread
can be safely discovered with exact identity, but the initial-intake recovery
worker, durable create-intent/late-worker barrier, greeting idempotency, and
production schema rollout are still prerequisites before recovery can mutate
the order or resume intake. Focused mocked tests cover exact match, uncached
parent fetch, missing starter message, NotFound, Forbidden/HTTP failures,
wrong starter, wrong parent-channel object, inaccessible/non-messageable channels,
unexpected response types, and invalid IDs. These tests do not claim a live
Discord integration test.

### Durable fence for initial Discord thread creation — branch-only

The thread recovery module now has a second layer,
`create_or_recover_order_thread()`, built on
`execute_fenced_provider_operation()`. Its logical operation key is derived
from the exact source message ID; immutable provider identity includes the
source channel ID, source message ID, deterministic thread name, and archive
duration. A canonical SHA-256 request fingerprint is stored without secrets.

The behavior is deliberately asymmetric:
- For `PLANNED`, the worker first checks the exact starter message. If its
  thread already exists, it adopts that thread under the durable authorization
  transition and records the exact identity. If it is absent, only the worker
  that wins the fenced authorization may call Discord create.
- For `SUBMISSION_POSSIBLE` or `OUTCOME_UNKNOWN`, a successor performs only
  exact reconciliation. A found thread is confirmed; a negative lookup remains
  unresolved and never authorizes a second create.
- An inaccessible channel, missing starter message, wrong parent, unexpected
  response, or transport failure is not treated as absence.
- The caller may retry explicit Discord 429 responses inside the same
  authorized submission callback. Timeouts and other ambiguous errors must
  propagate into the durable unknown-outcome path.

A deterministic barrier test pauses worker A after its durable submission
authorization, lets worker B take over and observe a negative exact lookup,
then resumes A. B is required not to submit; A may finish its already-authorized
request and confirm the exact thread. This is the late-sender case that a
database lease alone cannot prevent.

This is a tested branch-only primitive, not a live runtime integration. It is
not yet called from `process_order()` or `/resume-order`. The production Neon
schema still lacks the operation ledger and lease columns, so wiring this into
the running bot would break order processing. Do not deploy, migrate, or enable
this path until the owner-run schema migration, runtime grants, multi-instance
drain, initial-intake resume worker, and greeting idempotency are complete.

### Initial client-message recovery — read-only branch primitive

`discord_intake_recovery.py` adds `find_first_client_task()` and
`find_next_client_message()`. Both scan the exact thread's complete history
in chronological order and accept only messages authored by the exact client,
not bots, in that exact thread, with a snowflake greater than the persisted
cursor. The helper validates the thread ID and parent channel ID before
reading history.

The result is tri-state:
- `found`: an exact client message is available after the cursor;
- `absent`: the complete history scan succeeded and no matching message
  exists after the cursor;
- `unresolved`: identity is invalid, history is unavailable, or the history
  scan failed. This must never be treated as an empty conversation.

The initial cursor is the persisted source-message ID. After a client message
is accepted, its message ID and the updated conversation must be saved in the
same lease-fenced order snapshot. A successor can then scan after that cursor
to recover a message received just before a process crash without appending it
twice. `wait_for_next_client_message()` closes the event race: it registers
`bot.wait_for()` first, then scans history, so a client message arriving
during the scan is not lost. It cancels the listener when history already
contains the message and distinguishes a live wait timeout from an exhaustive
history result. The helpers do not send a greeting or mutate the order.

The current `discover_requirements()` still keeps its pending question and
conversation loop in local variables and uses `bot.wait_for()`. Therefore
this helper is not yet a complete intake-resume worker and is not wired into
`process_order()` or `/resume-order`. Before that integration, persist the
intake phase, pending question, round number, last accepted message ID, and
stable greeting/question message evidence. Every bot message must have a
durable idempotency key and exact history reconciliation; a negative history
lookup after an authorized send must not trigger a second send.

### Durable intake conversation state — branch-only transition model

`discord_intake_state.py` adds pure transitions for the initial task and
follow-up questions. The snapshot contains a version, phase, exact source
message ID, monotonic client-message cursor, first-task message ID, ordered
client conversation, question round, deterministic pending-question key,
confirmed Discord question-message ID, and final task.

The transition rules are intentionally strict:
- A client message is accepted only while waiting for initial input or a
  confirmed question answer. Replayed IDs at or behind the durable cursor are
  idempotent duplicates; new IDs must be strictly increasing.
- A prepared question gets a deterministic SHA-256 identity from the source
  message, round, and exact question text. Retrying the same unresolved intent
  returns the same key; trying to replace it is rejected.
- A question becomes answerable only after its exact Discord message ID is
  confirmed. A client answer must follow that message in Discord snowflake
  order.
- The final task can be committed only from the processing phase and must be
  non-empty. Corrupt phases, cursors, first-task identity, and conversation
  ordering fail closed.

The module is deliberately pure: it does not persist data, call Discord, or
send/re-send questions. The caller must save each returned snapshot using the
active lease-fenced order writer. If a send outcome is ambiguous, the pending
question key remains unresolved; a successor must reconcile the exact
outbound message before it may confirm the message ID. It must not issue a
second send merely because a lookup is temporarily empty.

This state model is not yet integrated into `discover_requirements()` or
`process_order()`. The existing worker still keeps the conversation and
pending question in local variables. Production integration remains blocked
on durable schema rollout, owner-approved migration, outbound-message
reconciliation, and a recovery worker that can resume the same intake phase.


## 2026-12-24 intake runtime integration checkpoint

This checkpoint supersedes any earlier statement in this document that
`create_or_recover_order_thread()` is not called by the normal worker. The
current `main.py` `process_order()` path now calls it with the active
`OrderLeaseWriter` and a narrowly scoped thread-create callback. After it
returns, the worker persists the exact `thread_id` through that writer.
This is the initial-thread creation fence; it is distinct from intake
conversation recovery.

### Confirmed current call path

1. `process_order()` inserts the order, claims and supervises the active
   lease, and creates or recovers the exact starter thread through
   `create_or_recover_order_thread()`.
2. The worker persists `thread_id` under the active order writer.
3. The greeting is still sent with `retry_discord_request(thread.send, ...)`.
   It has no durable intake-specific idempotency key or exact outbound
   message evidence.
4. The first client task is still collected with a direct
   `bot.wait_for("message", ...)`. The message's content is passed to
   `discover_requirements()`, but its Discord message ID is not included in
   a durable intake snapshot.
5. `discover_requirements()` persists the growing conversation as
   `order.task`, but keeps the current round, exact pending question,
   pending question message ID, and local conversation state in local
   variables. Clarification questions are sent through `send_chunks()`,
   which does not return durable message identity to this workflow.
6. `/resume-order` is a deployment-resume entry point. Its
   `project_type == "IT-проєкт"` and non-empty task guard intentionally
   rejects intake-only orders before reserving a slot or starting the
   deployment worker. There is no separate intake-resume command/worker yet.

### Intake recovery status

The pure `discord_intake_state.py` transitions and read-only
`discord_intake_recovery.py` history/listener helpers are implemented and
have focused unit tests. They are not yet wired into the production order
dataclass, `process_order()`, or `discover_requirements()`. Passing those
module tests does not establish end-to-end intake recovery.

The remaining integration must persist the state snapshot inside the
lease-fenced order payload and include the exact source/client/question
message IDs. Greeting and clarification-question sends need deterministic
idempotency keys plus exact outbound history reconciliation. The worker must
persist a client reply and the updated cursor/conversation in one fenced
snapshot before continuing model analysis. A dedicated intake-resume worker
must claim a fresh lease and resume the persisted phase; it must never call
the deployment-resume worker for an intake-only order.

### Required crash and fencing tests before enabling intake resume

- Initial client message found after restart from the exact starter-thread
  cursor and accepted once.
- Crash after durable greeting intent but before Discord send.
- Crash after greeting accepted by Discord but before its message ID is saved;
  exact history reconciliation must adopt it without sending another greeting.
- Crash after question intent but before send.
- Crash after question accepted but before its message ID is saved; an
  incomplete/negative history lookup must not authorize a duplicate question.
- Crash after client reply but before the updated snapshot is saved; history
  reconciliation must recover the reply exactly once.
- History scan failure and unavailable thread identity remain unresolved,
  never equivalent to absence.
- A stale worker paused before/after a Discord send cannot persist state or
  start another send after a successor takes the lease.
- The intake-resume claim is status-fenced and uses a separate worker; the
  deployment worker remains unreachable for intake phases.

This is a source-verified implementation checkpoint and design record, not a
runtime integration. No production Neon migration, Render deployment,
Discord API action, or PR merge was performed.

## 2026-12-25 current runtime integration checkpoint — supersedes older prototype notes

The earlier sections above are historical audit snapshots. Their statements
that the lease context, intake state, and provider ledger are not wired into
`main.py` describe earlier commits and must not be read as the current branch
state. Source inspection at the current feature head confirms the following:

### Active Discord order worker

- `process_order()` inserts the order, claims `OrderLeaseContext` before
  follow-up processing, starts heartbeat supervision, and creates an
  `OrderLeaseWriter`. It does not call legacy `save_order()` for its active
  lifecycle.
- `discover_requirements()` persists the intake cursor, accepted client
  messages, pending question identity, confirmed question message ID, and
  final ready task through the fenced writer.
- Clarification questions use the durable provider-operation wrapper and
  exact Discord history reconciliation. A negative lookup does not authorize
  another send.
- `/resume-order` distinguishes intake recovery from deployment recovery.
  Intake recovery uses a status-fenced resumable lease and a dedicated
  `resume_interrupted_intake()` worker; incomplete intake state is not handed
  to the deployment worker.
- `build_and_deploy_software_bot()` receives the same writer. GitHub
  publication and Render service creation use durable provider-operation
  records; token reservations are fenced; Render readiness checks verify the
  expected immutable image digest or published commit identity.
- Discord completion notices use the durable operation ledger and exact
  history reconciliation before terminal completion.
- `OrderLeaseWriter` serializes active snapshots, provider operations, and a
  single terminal compare-and-set. The worker stops heartbeat supervision
  before optional post-delivery conversation.

### Remaining rollout and proof boundaries

- Startup still marks eligible legacy `WAITING_TZ`/`IN_PROGRESS` rows
  `INTERRUPTED` when they have no lease or an expired lease. Do not remove
  this behavior or enable automatic takeover independently of the coordinated
  legacy-worker drain and recovery plan.
- The production Neon branch still lacks the lease columns, the reservation
  unique index by order, and all provider-operation ledger tables. Startup
  intentionally fails closed until owner-run migrations and privilege checks
  are complete.
- The maintenance gate is implemented in the branch but is not enabled in the
  live Render environment. A complete multi-instance drain has not been
  evidenced.
- The current CI run for the latest source/doc head is pending/queued; no
  passing result for the latest `clock_timestamp()` regression tests is
  claimed here.
- There is still no verified practical E2E run that creates a new Discord bot,
  connects it to the Discord Gateway, synchronizes commands, and passes its
  real readiness check.

This checkpoint is source inspection only. No production Neon schema/data,
Render configuration or deployment, Discord API, PR merge, or branch
promotion was changed.
