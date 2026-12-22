# Lease runtime integration audit — verified blockers

Status: runtime lease integration is now partially implemented on the lease branch (2026-12-22). Earlier sections are historical audit findings; the latest implementation and remaining rollout gates are recorded at the end of this document.

This document tracks the remaining safety gates for the PostgreSQL lease
runtime. It does not authorize a Neon migration, Render change, production
rollout, or PR merge.

## Verified CI at the reviewed head

- Python syntax/unit workflows: Python 3.12 and 3.14 passed.
- Generated-project validation: Python 3.12 and 3.14 passed.
- PostgreSQL 16 integration workflow passed.
- The PostgreSQL job log for head `a302d6b` explicitly reports **13 tests run, OK**. It uses
  the disposable GitHub Actions PostgreSQL service configured by
  `.github/workflows/postgres-order-leases.yml`, not Neon.

The heartbeat/context unit suite also verifies that a worker which catches
`CancelledError` and keeps running still cannot write through a context whose
heartbeat has lost ownership. This demonstrates a database-write fence, not a
hard barrier against an already-running external provider request.

The tests cover lease claim contention, live-owner blocking, expiry takeover,
stale owner renewal/save/finalization fencing, expired-owner release fencing,
malformed lease state, terminal-order rejection, finalization/takeover race,
Render recovery identity CAS, migration idempotency/schema metadata, and the
rule that a disconnected worker's lease remains blocking until expiry, and a
paused worker with an open connection cannot save or finalize after a successor
takes over generation 2. They do not prove the full Grox worker lifecycle is
safe under a mixed-version or multi-process rollout.

## Current runtime facts

### 1. Startup can interrupt a live legacy worker

In `main.py:422-590`, `initialize_database()` opens the database pool,
validates existing non-lease schema, then unconditionally changes every
`WAITING_TZ` and `IN_PROGRESS` row to `INTERRUPTED` (`main.py:507-512`).
It then runs orphan-token cleanup before Discord Gateway startup.

This startup path does not check lease owner, generation, expiry, process
identity, or a rollout/drain epoch. A second process can therefore change
the row while a first legacy process is still executing. The cleanup can
then release the first process's Discord-token reservation.

**Gate:** do not simply remove the interruption query or add a lease claim.
First establish a deployment barrier that prevents any old worker from
continuing external work, then make recovery and cleanup lease-aware and
fail-closed. Test orderly shutdown and abrupt process loss separately.

### 2. Token cleanup is not tied to worker ownership

`release_orphaned_generated_discord_tokens()` (`main.py:1096-1117`)
deletes reservations for `INTERRUPTED`/`ERROR` orders when persisted
Render service name and ID are empty. There is no lease-generation predicate
or proof that the old worker has stopped.

The current bot workflow reserves a generated Discord token before the
GitHub publication sequence. It persists repository identity, publishes,
persists the exact commit SHA, then persists the deterministic Render service
name before submitting Render create. Therefore, the no-Render-name predicate
also covers the earlier GitHub publication window.

**Safety change on 2026-12-21:** the automatic orphan cleanup helper now
fails closed without issuing DELETE. Startup still attempts the helper, but
catches the explicit refusal and logs that reservations are retained. The
previous predicate (terminal-ish status plus missing Render identity) was not
sufficient to prove the old worker had stopped; it could delete a reservation
while that worker was still publishing to GitHub. This intentionally trades
temporary token-reservation leakage for preventing duplicate use of a live bot
identity. The per-order release path for failures before Render create remains
separate and is not changed by this patch.

**Gate:** do not re-enable bulk cleanup until it requires conclusive worker
fencing and provider-specific proof that no Render create could have been
accepted. Ambiguous Render submission must retain the reservation. Add a
two-connection test that pauses a worker after token reservation and before
service-name persistence while another process attempts cleanup, and verify
the reservation remains until the worker is fenced.

### 3. The worker lifecycle still uses unfenced writes

`process_order()` creates/inserts an order, then uses legacy `save_order()`
throughout the workflow. `create_order()` inserts the row before any lease
claim. `save_order()` uses an UPSERT that has no owner/generation/expiry
predicate and does not check affected-row count.

The `finally` block in `process_order()` always attempts `save_order(order)`.
When the task is cancelling and the order is active, it first changes the
in-memory status to `INTERRUPTED`, then still performs that unfenced save.
This is incompatible with a heartbeat that cancels a worker after ownership
becomes uncertain: the stale worker must not be allowed to write afterward.

The generic `except Exception` path also sets in-memory ERROR state, while
several early-return paths write terminal states directly. Runtime migration
must make all terminal transitions explicit fenced compare-and-set operations,
not merely replace active snapshot saves.

**Gate:** inventory and migrate every active write, direct status mutation,
early return, exception path, and cancellation/finally path as one lifecycle
change. A partial replacement of `save_order()` is unsafe.

### 4. External side effects require their own durable protocol

The current `build_and_deploy_software_bot()` sequence persists:
1. deterministic GitHub repository identity before publication;
2. exact published commit SHA before Render;
3. deterministic Render service name before Render create;
4. returned Render service ID and URL after create.

These checkpoints are useful, but they are ordinary `save_order()` calls,
not fenced operation-ledger transitions. PostgreSQL fencing cannot retract a
GitHub, Render, or Discord request already accepted by a provider.

**Gate:** implement and test the operation ledger design separately, including
the late-sender barrier. A negative provider lookup alone is not permission
to retry a non-idempotent create. Preserve deterministic identities and token
reservations when outcomes are ambiguous. Do not claim exactly-once provider
delivery.

### 5. Recovery paths are only partially serialized

- `recover_unlinked_render_services()` performs read-only Render lookup and
  uses a conditional identity/status UPDATE to link an existing service.
  That CAS protects the specific row update but is not a lease-generation
  fence and does not establish worker ownership.
- `verify_recovered_render_orders()` uses a PostgreSQL session advisory lock
  to serialize verifier instances. It checks status, performs Discord history
  lookup, may send the completion notice, and only then performs a status CAS.
  Ordinary order workers do not participate in this advisory-lock protocol.
  A status CAS after sending cannot retract a stale Discord notice.

The three direct SQL status mutations in `main.py` are:
- startup active-to-INTERRUPTED (`main.py:507`);
- INTERRUPTED-to-DEPLOYMENT_RECOVERED (`main.py:682`);
- DEPLOYMENT_RECOVERED-to-COMPLETED (`main.py:936`).

**Gate:** give recovery its own explicit claim/authority bound to the exact
service, repository, branch, commit and reserved bot identity. Revalidate
authority immediately before external notification. Advisory locking remains
coordination, not a remote fencing token.

### 6. Schema and privilege readiness are not established

The lease migration adds `lease_owner`, `lease_generation`, and
`lease_expires_at`, but intentionally grants no privileges. The runtime
startup code currently does not validate these lease columns or verify the
runtime role's required column privileges. A previous migration comment
asserting existing grants was removed because repository code did not prove
that assumption.

**Gate:** before any owner-run migration, inspect the actual production
schema and runtime-role grants using an authorized, read-only check. Document
the result. Do not run the migration as part of this audit.

## Required rollout and test sequence

1. Stop admission of new orders to legacy workers.
2. Drain and verify termination of every legacy process; a global lock cannot
   fence code versions that never acquire it.
3. Validate lease schema and runtime-role privileges; refuse startup if the
   required schema or rollout mode is absent. No silent legacy fallback.
4. Deploy the lease-aware lifecycle only after the drain barrier.
5. Claim after successful idempotent order insertion and before thread creation
   or any processing side effect.
6. Supervise each worker with heartbeat cancellation; after ownership loss,
   perform no active snapshot, terminal, or cleanup write from the stale task.
   Cancellation is cooperative: a coroutine can catch `CancelledError` and
   continue. The heartbeat signal and database write fence prevent stale
   snapshots, but they do not prove that no external request can still be sent.
   Every provider call therefore needs a separate late-sender/idempotency
   protocol; never treat `Task.cancel()` as a remote side-effect barrier.
7. Migrate every active save and terminal path to exact owner/generation/live
   expiry compare-and-set semantics.
8. Make token cleanup conditional on a proven fenced worker and provider
   no-effect outcome.
9. Add fake-provider barriers for GitHub, Render, and Discord, including the
   late-sender case and notification-after-ownership-loss case.
10. Run multi-process PostgreSQL tests for startup overlap, orderly shutdown,
    abrupt crash, token reservation cleanup, concurrent recovery, and terminal
    finalization with unresolved operations.
11. Only after all tests pass, prepare a separately reviewed rollout plan.
    Neon migration, Render deployment, and PR merge remain separate approvals.

## Decision

**No safe isolated runtime patch is approved by this audit.** The lease SQL
primitives are test-verified building blocks, not a complete runtime ownership
protocol. Keep them out of `main.py` until the gates above are closed.

No Neon, Render, production, secret, or deployment changes were made while
producing this audit.


## Provider-call audit — concrete cancellation windows

The current provider adapters were re-read on the PR head after the generic
late-sender rule above was added. These observations are about the legacy
runtime; none of these calls currently uses `OrderLeaseContext`.

### GitHub publication

`github_atomic_publish.publish_files_atomically()` builds a complete Git tree
and commit, then exposes it by creating or compare-and-swap updating the
project branch ref. If the final ref write raises an ordinary exception, the
adapter reads the ref back and checks for the exact expected commit SHA. This
is useful reconciliation for a lost HTTP response. However, asyncio
`CancelledError` is not caught by its `except Exception` handler. Cancellation
while the final POST/PATCH is in flight therefore skips that read-back even
though GitHub may still accept the request. The caller must not interpret task
cancellation as proof that publication had no effect.

Required fake-provider test: pause the final ref POST/PATCH after the fake
provider has accepted it but before the client receives the response; cancel
the worker; let a successor reconcile the exact branch and expected commit;
then release the old sender. Assert that the successor does not publish a
second logical operation based only on an earlier negative read.

### Render service creation

`deploy_project_to_render()` persists a deterministic service name before
calling Render's service-create POST. For timeouts and ambiguous HTTP
responses it performs read-only reconciliation by exact service name and
validates owner, service type, repository, branch, and root directory. It
explicitly re-raises `CancelledError` from the create/reconciliation path.
Thus cancellation can leave the create outcome unknown without running the
read-only reconciliation. The persisted service name and retained token
reservation are important recovery evidence, but they do not prove that the
old sender is quiescent or make a later POST safe.

Required fake-provider test: pause after Render accepts POST but before the
response; cancel the worker; let a successor observe no service yet; resume the
old sender. The successor must not issue another create unless a documented
Render idempotency/uniqueness guarantee or verified old-worker quiescence
closes the late-sender window. Keep the token reservation while outcome is
unknown.

### Discord notifications

Progress and completion notices are sent through retry helpers outside any
lease context. Recovered-order verification uses a session advisory lock and
history/nonce deduplication, but its final status CAS happens after the send.
That reduces duplicate notices; it does not prevent an ordinary worker or a
stale process from sending after losing authority. Notification must be treated
as a separately recorded, recoverable operation, not as proof of deployment
state.

Required fake-provider test: pause a Discord send after acceptance, invalidate
the worker's lease, and resume the sender while a successor is reconciling.
Assert that the successor does not infer send ownership from the advisory lock
or database status check alone, and that duplicate-notice handling is explicit.

### Consequence

These are not isolated adapter bugs that can be fixed by adding a heartbeat
check immediately before each HTTP call: the lease can expire after that check
and before provider acceptance. The operation ledger needs durable submission
intent plus provider-specific idempotency/uniqueness or a proven sender-drain
barrier. Until those guarantees and fake-provider barrier tests exist, do not
wire the lease context into `main.py` or retry an ambiguous create.


### GitHub adapter cancellation regression test

`tests/test_github_atomic_publish.py::test_cancellation_during_ref_write_propagates_without_readback`
now verifies that cancellation at the final branch-ref request propagates and
does not enter the ordinary-exception read-back path. This is a narrow adapter
regression test: its fake request raises cancellation at the request boundary;
it does **not** simulate a provider accepting the request and a delayed response.
The accepted-but-unacknowledged late-sender barrier scenario remains a required
higher-level test with a controllable fake provider and successor worker.


### Render create cancellation regression test

`tests/test_render_create_recovery.py::test_cancellation_during_create_propagates_without_reconciliation_or_retry`
now verifies that `CancelledError` at the Render create request boundary
propagates, does not trigger a second create, and does not misclassify the
outcome as a definitive no-effect response. The durable deterministic service
name and token reservation remain the recovery evidence for the successor.
As with the GitHub adapter test, this is a narrow cancellation-path regression,
not proof of the provider-accepted/delayed-response race. A controllable fake
provider plus successor/late-sender orchestration test is still required.


### Render accepted-but-unacknowledged adapter test

`tests/test_render_create_recovery.py::test_cancellation_after_fake_provider_acceptance_keeps_outcome_unknown`
adds a stronger adapter-boundary case: the fake provider records
acceptance, then withholds the HTTP response while its independent server-side
task remains alive. The client task is cancelled; the test then releases the
provider-side gate and verifies that the accepted resource appears after the
client has gone away. It also confirms that this adapter invocation performs
neither read-back nor a second POST. This models the essential late remote
side-effect, rather than merely setting an acceptance flag.

It still does not test a successor worker. There is currently no runtime
recovery claim or submission ledger coordinating the old sender with a
successor, so a successor-level assertion would otherwise test only a test
harness rather than production ownership logic. Required follow-up remains a
shared fake provider plus two worker lifecycles: successor must be held from
resubmitting while the old sender may still complete, unless provider
idempotency/uniqueness or a verified sender-drain barrier makes the retry safe.


### Heartbeat timeout does not prove a pending database renewal had no effect

The heartbeat timeout is a supervision deadline, not a PostgreSQL transaction
rollback guarantee. `OrderLeaseHeartbeat` marks ownership lost, requests
cancellation of the renewal task, detaches a cancellation-resistant task, and
cancels the worker. `OrderLeaseContext` keeps the lost state sticky, so a
late renewal result cannot restore permission to save or finalize through that
context.

The current `main.py` pool sets `command_timeout=30`, while the
heartbeat's renewal deadline is 10 seconds. A cancellation delivered while
`pool.acquire()` is waiting should normally abort that await; there is no
evidence in this code that a cancelled acquire later resumes and submits SQL.
Therefore pool-acquire delay alone must not be described as a late renewal.

The unresolved boundary is an in-flight `connection.execute()`: cancellation
can race with PostgreSQL completing the guarded UPDATE. The server may have
committed the renewal before the client observes cancellation, even though the
heartbeat has already marked the context lost and cancelled the worker. The
sticky local lost flag prevents that context from regaining permission to save
or finalize, but a committed renewal could still extend the lease and delay a
successor. The 30-second driver command timeout is also longer than the
10-second heartbeat deadline, so it is not itself a proof that the database
operation has stopped by the time the heartbeat gives up.

**Required test before runtime integration:** on disposable PostgreSQL, pause
the renewal inside the database statement (using a controlled lock/barrier),
allow the heartbeat's 10-second deadline to expire, then release the database
barrier around the cancellation boundary. Verify both possible outcomes:
(1) the guarded UPDATE is cancelled/rejected and expiry is unchanged; (2) the
UPDATE commits before cancellation is observed and expiry advances, while the
old context remains permanently lost and cannot save or finalize. In both
cases verify a successor can claim only according to the actual database
expiry and generation. Separately test pool-acquire cancellation and prove no
SQL is submitted after the cancelled acquire. Record the acquire/command
timeout policy and ensure detached renewal tasks have a bounded lifetime.
Do not treat client-task cancellation alone as proof that an in-flight SQL
statement had no effect.

**Observed disposable-PostgreSQL result (2026-12-21):** the controlled-lock
test released the blocker after heartbeat timeout and observed the lease
expiry advance by roughly 30 ms before the cancelled asyncpg call returned its
connection. This is direct evidence that the late-commit branch is reachable
in the current driver/server setup. The test now treats this as an allowed
database outcome, then asserts the context remains sticky-lost and refuses
both active save and terminal finalization; it also checks the order snapshot
itself remains unchanged. This is a takeover-delay/availability risk, not a
permission-restoration path. A separate bounded-lifetime/DB-side cancellation
policy is still required before runtime integration.


## Follow-up audit — active write inventory and explicit-stop boundary (2026-12-21)

A fresh static scan of the current branch's `main.py` found 27 call sites of
legacy `save_order(order)` (covering post-insert snapshots, intermediate
checkpoints, terminal writes, and the `process_order()` cancellation/finally
path). The implementation remains a whole-snapshot UPSERT without
`lease_owner`, `lease_generation`, or `lease_expires_at` predicates and does
not inspect the affected-row count. This confirms that the lease primitives
must not be connected by changing only the worker's entry point: every one of
these persistence paths must be migrated or explicitly proven to be outside
lease ownership before runtime adoption.

The same scan reconfirmed that `initialize_database()` still blanket-updates
all `WAITING_TZ` and `IN_PROGRESS` rows to `INTERRUPTED` before Discord
Gateway startup. This behavior is unchanged and remains a hard rollout block.

### Additional heartbeat stop/finalization availability gap

`OrderLeaseHeartbeat.stop()` cancels the supervisor and awaits it. If the
supervisor is currently awaiting a renewal coroutine that suppresses
cancellation, the supervisor's `finally` block awaits that renewal with
`gather()` without a deadline. The timeout path in `_run()` detaches a
cancellation-resistant renewal, but the explicit-stop path does not use that
bounded path. Consequently, `OrderLeaseContext.finalize()` can wait
indefinitely in `stop_heartbeat()` before issuing its terminal compare-and-set;
a shutdown path can likewise remain blocked while awaiting heartbeat cleanup.

Existing tests verify that explicit stop cancels and awaits an ordinary
in-flight renewal, and that cancellation of the caller propagates. They do not
prove bounded completion when the renewal suppresses cancellation indefinitely.
This is an availability/lifecycle gap in the isolated primitive, not evidence
that a stale owner can write through the SQL fence. Do not paper over it by
closing the pool underneath a possibly live renewal. Before runtime integration,
add a bounded-stop policy and tests for cancellation-resistant renewal during
explicit finalization and process shutdown, while preserving the database
late-commit fencing behavior documented above.

No runtime code, Neon schema, Render service, secret, or deployment was changed
by this follow-up audit.


### Resolution attempt — cancellation-resistant renewal no longer blocks stop

**PR-only change (2026-12-21):** `OrderLeaseHeartbeat._run()` now cancels and
detaches an in-flight renewal during explicit shutdown instead of awaiting its
cancellation cleanup without a deadline. The detached task remains strongly
referenced until its done callback consumes the result. The terminal
compare-and-set still runs with the same owner/generation/live-expiry predicate;
therefore a late renewal and terminal transition are serialized by PostgreSQL,
and a late renewal cannot restore the stopped context or write an order
snapshot. The context disables active writes once finalization begins.

Regression coverage was updated in `tests/test_order_lease_heartbeat.py` and
`tests/test_order_lease_context.py` to assert that explicit stop and terminal
finalization complete while a renewal coroutine temporarily suppresses
cancellation, then verify the detached coroutine can finish and be collected.

**Not yet proven:** this bounds the caller's wait, not the detached task's total
lifetime. The real database driver's command timeout and pool shutdown behavior
must be verified under a deliberately stalled PostgreSQL operation. A
cancellation-resistant coroutine can otherwise remain detached; do not treat
this patch as proof of a universal task-lifetime bound or as authorization for
runtime integration. CI for the updated code must pass before this change is
considered verified.


### Follow-up correction — cancelled stop cannot leave writes enabled

A second race was found while reviewing the shutdown patch: if the caller of
`OrderLeaseContext.stop_heartbeat()` is itself cancelled while awaiting the
heartbeat, the previous assignment after the await would not run. The context
could retain its local `_heartbeat_active=True` flag even though shutdown had
started. The method now clears that flag in a `finally` block, and a regression
test asserts that active snapshot writes are rejected after caller cancellation.
This is a local fail-closed state correction; it does not change lease SQL or
runtime wiring.

## Revalidation at PR head 452a190 (2026-12-21)

The draft PR was rechecked after the documentation call-site count correction.
At that exact head, all six GitHub Actions runs completed successfully:
- Push: Python syntax/dependency checks (3.12 and 3.14), generated-project
  validation (3.12 and 3.14), and PostgreSQL order-lease integration.
- Pull request: the same three workflows, with both Python versions completing
  successfully in the generated-project and syntax jobs.

A fresh static scan of `main.py` at this head confirms:
- 27 legacy `await save_order(order)` call sites remain.
- Three direct SQL updates target `grox_orders`, at lines 510, 687, 941:
  startup active-to-INTERRUPTED, INTERRUPTED-to-DEPLOYMENT_RECOVERED, and
  DEPLOYMENT_RECOVERED-to-COMPLETED.
- The startup blanket interruption predicate still matches every
  `WAITING_TZ` and `IN_PROGRESS` row without lease ownership checks.
- No `OrderLeaseContext`, `claim_order_lease`, or
  `OrderLeaseHeartbeat` reference is wired into `main.py`.

This revalidation does not close any runtime integration gate. The successful
CI validates the isolated primitives, regression tests, and generated-project
checks; it does not validate a lease-aware live order lifecycle. No runtime
code, database schema, Render service, secret, deployment, or production
resource was changed by this revalidation.

## Detailed legacy-save inventory — current main.py scan (2026-12-21)

The 27 `await save_order(order)` call sites were grouped by top-level
function to make a later migration reviewable. This is an inventory only; no
runtime code was changed.

| Top-level function | Lines | Count | Classification |
| --- | --- | ---: | --- |
| `discover_requirements()` | 2134, 2183, 2195, 2248 | 4 | Active conversation snapshots plus EXPIRED/CANCELLED terminal transitions |
| `revise_and_test_website()` | 2562 | 1 | Active snapshot after provider deployment and QA |
| `post_delivery_conversation()` | 2720 | 1 | Post-delivery follow-up snapshot; ownership/status semantics need review |
| `generate_test_and_fix_website()` | 3331 | 1 | Active snapshot after provider deployment and QA |
| `build_and_deploy_software_bot()` | 6641, 6727, 6746, 6809 | 4 | External GitHub/Render identity checkpoints; must be coordinated with durable operation intents, not blindly replaced by active-save |
| `process_order()` | 6933, 6954, 6972, 6976, 7028, 7040, 7051, 7070, 7082, 7086, 7111, 7136, 7202, 7210, 7233, 7315 | 16 | Initial insert snapshot, thread/task checkpoints, active transition, terminal outcomes, and cancellation/finally persistence |

### Migration implications

1. The 4 `build_and_deploy_software_bot()` writes cannot be migrated as ordinary
   active snapshots in isolation: the adjacent GitHub and Render calls have
   ambiguous accepted-but-unacknowledged outcomes. They need operation-ledger
   intent/result semantics and provider reconciliation.
2. The 16 `process_order()` writes mix the first persistence after
   `create_order()`, active snapshots, terminal transitions, and cancellation
   cleanup. A single wrapper substitution would be incorrect: first insert and
   lease claim ordering must be designed explicitly, terminal states must use
   finalization CAS, and stale/cancelled workers must not write in `finally`.
3. The 4 `discover_requirements()` writes include both active conversation
   updates and terminal EXPIRED/CANCELLED paths. The 3 website/follow-up
   writes are also not homogeneous; deployment and QA side effects precede
   persistence.
4. `save_order()` itself remains a whole-snapshot UPSERT. Its terminal-status
   WHERE guard does not prove active lease ownership, does not fence a stale
   active writer against a successor generation, and does not check the
   affected-row count.

### Direct status mutation line refresh

The three direct SQL updates in the current `main.py` snapshot are at lines
510, 687, and 941:
- line 510: startup blanket transition of every WAITING_TZ/IN_PROGRESS row;
- line 687: recovery transition INTERRUPTED -> DEPLOYMENT_RECOVERED;
- line 941: recovery transition DEPLOYMENT_RECOVERED -> COMPLETED.

The startup mutation remains the highest-priority rollout blocker because it
can alter rows belonging to a still-running process. Recovery mutations need
a distinct recovery-authority protocol; they must not be forced through the
ordinary worker lease without a deliberate design.

**Review decision:** do not change any of these 27 call sites until the
worker-admission/claim sequence, terminal finalization, provider operation
ledger, and recovery authority are specified together. This inventory narrows
the work but does not authorize runtime integration.


## Focused legacy persistence semantics audit — 2026-12-21

A fresh source scan of `main.py` on this branch confirms 27
`await save_order(order)` call sites (excluding the function definition).
The existing call-site inventory above remains accurate by function and
count. This pass inspected the implementation and the surrounding control
flow rather than only counting references.

### Verified zero-row success ambiguity

The legacy `save_order()` executes an `INSERT ... ON CONFLICT (order_id)
DO UPDATE ... WHERE grox_orders.status NOT IN (...terminal statuses...)`
statement, but discards the command tag returned by asyncpg and returns
normally after any non-exceptional execution.

When the conflicting database row is already terminal, the `WHERE`
predicate rejects the update and PostgreSQL changes zero rows. The caller
still receives normal success from `save_order()`. Therefore the function
does not distinguish:
- a snapshot actually inserted or updated;
- a deliberate terminal-row guard rejection;
- a stale worker attempting to write after a recovery/finalization transition.

This is a verified observability/correctness gap. The terminal guard prevents
some overwrites, but the caller cannot know that its requested snapshot was
not persisted. It is not itself proof of lease ownership and does not protect
against stale writes while the stored row remains active.

The inspected test tree contains dedicated coverage for
`OrderLeaseContext`, `persist_active_order_snapshot()`, and PostgreSQL lease
primitives, but no dedicated legacy `save_order()` regression suite. The
existing lease-persistence tests prove that the *new fenced helper* raises on
a false fence result; they do not exercise the legacy UPSERT command tag or
its zero-row branch.

### Call-site semantic groups

The current 27 call sites break down as follows:

| Group | Count | Required write contract |
| --- | ---: | --- |
| Initial order snapshot after idempotent insert | 1 | Verify the insert already created the row; avoid treating a redundant snapshot as lease acquisition. |
| `process_order()` thread-creation and validation/error terminal branches | 7 | Persist the intended terminal outcome through explicit finalization; do not treat these as ordinary active snapshots. |
| `process_order()` thread identity, final task and IN_PROGRESS checkpoints | 3 | Active snapshot writes must require the current live owner/generation. |
| `process_order()` unsupported/completed outcomes | 4 | Use explicit terminal finalization CAS; do not rely on a terminal snapshot UPSERT. |
| `process_order()` exception/cancellation `finally` | 1 | A stale or ownership-lost task must not persist ERROR/INTERRUPTED or perform cleanup writes. |
| Requirement conversation snapshots and EXPIRED/CANCELLED outcomes | 4 | Split active conversation updates from terminal finalization. |
| Website revision / QA snapshots | 2 | These are currently after provider side effects; they require operation-result reconciliation before recording a snapshot. |
| Post-delivery follow-up snapshot | 1 | Define whether the completed order remains mutable and which authority owns follow-up state. |
| GitHub/Render identity checkpoints | 4 | Replace with durable operation intent/result transitions coordinated with provider reconciliation, not ordinary active snapshots. |

The groups total 27. The exact source-line inventory remains in the table
above; the grouping is a planning aid, not authorization to migrate one group
independently.

### Required narrow regression before changing the helper

Before changing legacy `save_order()`, add a disposable-PostgreSQL test
covering the actual legacy SQL and asyncpg command tag for:
1. a new insert;
2. a successful active-row conflict update;
3. a conflict rejected because the stored row is terminal;
4. an active snapshot attempted after a successor has finalized the row;
5. a missing row / unexpected insert path, if deletion is possible under the
   supported schema and runtime role.

Then define explicit caller behavior for each result. A false/zero-row result
must not be silently treated as a successful write, but blindly raising from
the helper is also unsafe until all 27 callers distinguish active snapshot,
terminal finalization, and intentionally ignored stale-worker outcomes.

**Decision for this cycle:** no runtime patch. The zero-row ambiguity is now
documented as a concrete issue with a reproducible SQL-level test plan. The
next implementation step must be a focused legacy-helper test, followed by
an explicit result type/error contract and call-site handling design. Do not
wire lease primitives into `main.py` as part of this isolated helper change.


### Verification result for the legacy UPSERT characterization

Commit `671d5a39641e90995be0cd8cabf8130f9667c9f6` adds
`test_legacy_save_order_upsert_reports_zero_row_guard_rejection` to the
disposable PostgreSQL integration suite.

Observed in GitHub Actions against PostgreSQL 16:
- `INSERT 0 1` for the first insert — passed;
- `INSERT 0 1` for the active-row conflict update — passed;
- `INSERT 0 0` for the terminal-row conflict rejection — passed;
- row state and payload remained unchanged after the rejected update — passed.

The complete PostgreSQL lease suite ran **17 tests, all passed** on both
push and pull-request workflow runs. The generated-project validation matrix
passed on Python 3.12 and 3.14; the Python syntax matrix also passed on both
versions. No workflow failure was observed for this commit.

### Exact source-line map for the 27 legacy call sites

The current `main.py` scan at this commit found exactly 27
`await save_order(order)` calls:

| Semantic group | Source lines | Count |
| --- | --- | ---: |
| Requirement conversation lifecycle (including expiry/cancel) | 2134, 2183, 2195, 2248 | 4 |
| Website revision / QA persistence (legacy paths) | 2562, 2720, 3331 | 3 |
| GitHub / Render identity checkpoints | 6641, 6727, 6746, 6809 | 4 |
| Initial order snapshot after idempotent insert | 6933 | 1 |
| Thread/validation/requirements terminal branches | 6954, 6972, 7028, 7040, 7051, 7070, 7082 | 7 |
| Active thread/task/IN_PROGRESS snapshots | 6976, 7086, 7111 | 3 |
| Unsupported/completed outcomes | 7136, 7202, 7210, 7233 | 4 |
| Cancellation/finally persistence | 7315 | 1 |

The line map is a source snapshot and must be regenerated if earlier code
changes shift line numbers. It confirms the semantic group counts total 27.

**Decision remains unchanged:** do not change legacy `save_order()` or its
callers in this isolated cycle. The test proves the command-tag distinction,
but safe caller handling still requires separate active-snapshot versus
terminal-finalization semantics and a runtime lease-owner/generation contract.


## Startup recovery predicate characterization — 2026-12-21

Commit `151fffe909ef8e970b4e0994d3e72422ae3173b1` adds a disposable
PostgreSQL test for the fail-closed predicate proposed for a future
lease-aware startup recovery path.

The test confirms that the candidate transition changes only a structurally
valid, explicitly-owned, expired active lease. It leaves all of the following
untouched:
- an active row with a live lease;
- an unowned active row (legacy/unclassified);
- an owned row with a missing expiry;
- an unowned row with a non-null expiry.

Observed CI result on PostgreSQL 16: **18 integration tests passed**. The
Python syntax and generated-project validation matrices also passed on Python
3.12 and 3.14.

This is deliberately a contract/SQL characterization test, not a production
startup fix. In particular, unowned active rows are not automatically
interrupted: rollout must first establish a legacy-worker drain barrier and
classify/backfill legacy rows. Malformed lease tuples remain fail-closed for
separate integrity investigation. The current `initialize_database()`
blanket update remains unchanged and remains a hard runtime rollout blocker.


### Startup recovery contract test — generation-zero rejection

The startup recovery contract test was tightened on 2026-12-21 after
re-audit found that its candidate predicate accepted `lease_generation = 0`.
Generation zero is the migration default for legacy/unclaimed rows; it is not
proof that a worker successfully claimed a lease. The test now includes a
row with an owner, an expired timestamp, and generation zero, and asserts
that it remains active. The candidate predicate requires
`lease_generation >= 1` in addition to non-null owner/expiry and expiry at or
before PostgreSQL `NOW()`.

Verified at head `05ce91917433267b8ca67a2007c3b6d59b9f9ede`:
- PostgreSQL 16 integration workflow: passed; 18 tests run, including the
  tightened startup recovery contract test.
- Python syntax checks: Python 3.12 and 3.14 passed.
- Generated-project validation: Python 3.12 and 3.14 passed.

This remains a contract test only. The production startup UPDATE in
`main.py` remains unchanged and still has no safe mixed-version rollout
barrier. No runtime, Neon, Render, secret, or deployment change was made.


### Heartbeat/context double-control review — 2026-12-21

A focused re-read of `order_lease_heartbeat.py`, `order_lease_context.py`,
and their async regression suites found no isolated safe runtime patch to make.

Verified protections already present in the branch:
- Renewal must return the literal boolean `True`; false, truthy non-boolean,
  exceptions, and timeouts all mark ownership lost.
- A stalled or cancellation-resistant renewal is detached after the configured
  timeout so it cannot hold the supervisor hostage; the worker is cancelled.
- Context writes recheck supervision/ownership state and the SQL write itself
  remains fenced by owner, generation, live expiry, and active status.
- A cancellation-resistant worker cannot use the context to save or finalize
  after the heartbeat reports ownership loss.
- Finalization is single-attempt, stops heartbeat supervision before terminal
  CAS, and serializes active snapshots against terminal finalization.

Boundary still not closed: cancellation and database fencing do not retract an
external GitHub/Render/Discord request already accepted or still in flight.
The provider late-sender barrier/operation ledger remains a hard prerequisite
before connecting this context to `main.py`. Therefore no runtime code was
changed in this review.

CI evidence for head `05ce91917433267b8ca67a2007c3b6d59b9f9ede`:
- PostgreSQL 16: 18 tests passed.
- Python 3.12 and 3.14: 569 tests passed on each; compileall passed.
- Generated-project validation: 569 tests passed on each Python version.

The subsequent documentation-only commit records this review; it does not
change the above test evidence or runtime behavior.


## External-operation ledger — design boundary and retry rules (2026-12-21)

A source-tree inventory confirms there is currently no provider-operation ledger
module or migration on this branch. The existing lease primitives protect
PostgreSQL order rows; they do not grant remote fencing authority. Do not
interpret a lease generation as a GitHub, Render, or Discord idempotency key.

### Required durable record (design only; not migrated)

Before implementing provider orchestration, define one durable operation
record with at least:
- stable `operation_id` and `order_id`;
- `provider` and a deterministic per-order `operation_key` (unique together);
- operation kind and immutable request fingerprint;
- state: `PREPARED`, `SUBMISSION_UNKNOWN`, `CONFIRMED`, or
  `DEFINITIVE_FAILURE`;
- attempt owner UUID and lease generation for audit/fencing of database
  transitions;
- provider resource identity / resulting commit or message identity, when
  known;
- timestamps for intent creation, submission start, reconciliation, and
  confirmation; plus a bounded diagnostic for ambiguous outcomes.

The record must be committed before the provider call. State transitions and
resource-identity writes must be compare-and-set operations bound to the exact
operation key, request fingerprint, owner, and generation. A different
request fingerprint under an existing key is a hard conflict, not an update.

### Non-negotiable retry rule

A persisted intent or a lease takeover is not permission to submit again.
After a sender may have started, the operation becomes
`SUBMISSION_UNKNOWN` until one of these independently established conditions
holds:

1. provider-documented idempotency for the exact request and key, with the
   guarantee's scope and retention window covering the retry; or
2. provider-documented uniqueness/CAS semantics that make repeating this
   exact operation safe; or
3. an independently verified sender-drain barrier proves every process/task
   capable of issuing the old request has terminated.

A negative read-only lookup is not sufficient: an accepted request may not
yet be visible. A database lease check immediately before an HTTP call is
also insufficient because the lease may expire between the check and provider
acceptance. Never hold a PostgreSQL transaction open across a provider network
request as a substitute for remote fencing.

### Provider-specific status — evidence required before enabling retries

- **GitHub:** deterministic branch/ref plus exact expected commit can support
  reconciliation and compare-and-swap reasoning. Still require a test proving
  the chosen API operation's retry semantics for the exact ref update and
  branch-creation path. A cancelled client request is not a negative result.
- **Render:** deterministic service name and persisted repository/branch/root
  identity support read-back. Do not infer create idempotency or uniqueness
  from the name alone. Obtain provider documentation or a controlled test
  proving duplicate create behavior before authorizing a second POST.
- **Discord:** message history/nonce checks can help deduplicate notices but
  do not fence a sender that already passed a local check. Establish the exact
  nonce/idempotency guarantees and retention scope; otherwise keep the send
  unknown and reconcile before any retry.

### Required transition and concurrency tests

Use one shared fake provider whose server-side acceptance is independent of
the client task, and two worker lifecycles sharing the same disposable
PostgreSQL database. For each provider, test:
1. persist intent, pause sender immediately before acceptance;
2. expire/take over the order lease and let the successor reconcile;
3. return a negative lookup while the old sender remains paused;
4. prove successor does not submit a duplicate;
5. allow old provider-side acceptance to complete after client cancellation;
6. reconcile the exact provider resource and confirm one logical operation;
7. separately test definitive rejection, idempotent replay (only if
   documented), request-fingerprint conflict, and process-drain authorization.

The test must fail if it relies only on an in-memory flag or a mocked database
status check. Provider-side acceptance must be represented by independent
state, and the successor must query/act through the same provider fixture.

### Current decision

This is a specification gate, not an implementation approval. The source
inventory found no existing operation ledger to extend, and the provider
retry guarantees have not yet been established in this repository. Therefore
no ledger schema, provider retry, runtime integration, or external call
behavior was changed in this cycle. Next safe step is to verify the provider
contracts independently and then turn one provider's proven guarantee into
one isolated fake-provider test before implementing a shared ledger.



## Provider side-effect protocol re-audit — 2026-12-21 (head a4c492d)

This review inspected the current branch implementations in
`github_atomic_publish.py`, `render_deploy.py`, and the corresponding
`main.py` call paths and focused tests. It did not contact live provider
accounts or submit external requests.

### Current behavior observed

- **GitHub publication:** files are assembled into one tree and one commit;
  the target branch is changed only after the commit exists. Existing branch
  updates use a non-forced ref update. On ordinary write errors/timeouts, the
  helper reads the ref back and reports success only if it points to the exact
  expected commit. New-branch creation follows the same exact-SHA read-back
  rule. Cancellation propagates without a read-back, correctly leaving the
  result unresolved. A retry may create unreachable tree/commit objects before
  ref publication; this is not equivalent to publishing a second project.
- **Render creation:** the worker sends one `POST /services`. Ambiguous HTTP
  outcomes and malformed successful responses trigger exact service
  reconciliation using the persisted service name plus owner, repository,
  branch, and root directory. An unresolved lookup does not trigger a second
  create POST. Cancellation propagates; it is not interpreted as rejection.
  The deterministic service name is persisted before the create request.
- **Discord:** `retry_discord_request()` retries only explicit HTTP 429 or
  Cloudflare 1015 responses. It does not retry generic 5xx, network errors,
  or cancellation. Order-thread creation separately retries only 429. This
  is conservative with respect to ambiguous sends, but no provider-side
  acceptance fixture currently proves the complete old-sender/successor
  interleaving for Discord.
- **Cross-provider boundary:** none of these local mechanisms remotely fences
  a request already accepted by a provider. The PostgreSQL lease cannot be
  treated as an idempotency key for any of the three APIs.

### Test evidence at exact current head

At `a4c492db6cc53dfea1f360578f84222eae7bcab7`, both the `push` and
`pull_request` event runs completed successfully for all three workflows:
Python syntax check, generated-project validation tests, and PostgreSQL 16
order-lease integration tests. Both PostgreSQL jobs completed successfully.
This evidence is for this exact head, not the predecessor commits described
in older PR-body notes.

### Decision

No isolated safe runtime change was justified by this pass. In particular,
do not add generic retries around GitHub ref writes, Render service creation,
Discord thread creation, or Discord sends. Keep unresolved outcomes
fail-closed until a provider-side acceptance test and a verified sender-drain
or provider idempotency guarantee exist. The remaining gap is not solved by
the local retry code: it is durable operation intent plus cross-instance
sender fencing and recovery orchestration.

No production code, Neon, Render, secrets, or live Discord resources were
changed. PR #264 remains draft and unmerged.



## Provider contract verification — 2026-12-21

This pass checked the public provider API contracts against the adapters in
this branch. It did not send requests to live GitHub, Render, or Discord
accounts.

### GitHub refs

The GitHub Git References API documents two relevant constraints:
- creating a ref returns `409 Conflict` when the ref cannot be created;
- updating a ref with `force: false` requires a fast-forward update and
  returns `409 Conflict` for conflicts.

The current adapter uses `force: false` for an existing branch and creates
new project refs only after the complete commit exists. This gives useful
ref-level conflict protection: concurrent sibling commits cannot both
advance the same branch as fast-forward updates, and a branch name cannot be
created twice. It is not a general idempotency key for the whole publication
workflow. The exact expected SHA read-back remains necessary after an
ambiguous response; cancellation still leaves the result unresolved.

References:
- https://docs.github.com/en/rest/git/refs
- https://docs.github.com/en/rest/guides/using-the-rest-api-to-interact-with-your-git-database

### Render service creation

The current Render API reference marks service `name` as required and
states that it must be unique within the workspace. This is a provider-side
uniqueness constraint for the service identity, but the create endpoint does
not document a general idempotency-key parameter or a replay contract for
concurrent duplicate POSTs.

Therefore a duplicate create must not be treated as a successful retry merely
because the name is deterministic. A conflict or ambiguous response must
continue through exact read-only reconciliation of service name, workspace
owner, service type, repository, branch, and root directory. If reconciliation
cannot establish the exact resource, keep the operation outcome unknown and
retain its token reservation; do not issue another POST.

Reference:
- https://api-docs.render.com/reference/create-service

### Discord message creation

The Discord Create Message API supports `nonce` and `enforce_nonce`.
When enforcement is enabled, Discord checks nonce uniqueness only over the
past few minutes and returns the existing message instead of creating another
message for the same author and nonce. This is a short-window duplicate
reduction mechanism, not a durable operation ledger or a long-term sender
fence. The current recovery-completion path already passes the stable
order ID as the Discord nonce. The pinned `discord.py==2.7.1` implementation
serializes a supplied nonce and sets `enforce_nonce: true` automatically.
This is useful short-window deduplication for that notification path; the
ordinary progress-notification helper does not supply a nonce, and the order
ID nonce is not a durable operation record containing the confirmed message
ID and submission state.

Do not rely on message history or this short nonce window as proof that an
older sender cannot still deliver later. Keep the existing nonce as an
additional guard for the recovery-completion notice, but still require the
durable intent, unknown-outcome state, and reconciliation rules described
above.

Reference:
- https://discord.com/developers/docs/resources/message#create-message

### Result and implementation decision

The provider documentation sharpens the available guarantees but does not
close the cross-provider late-sender problem:
- GitHub has ref-level fast-forward/conflict semantics, not whole-workflow
  idempotency.
- Render documents workspace-unique service names, but no create idempotency
  key/replay guarantee in the service-create endpoint.
- Discord nonce enforcement is explicitly short-lived and cannot replace
  durable notification state.

No runtime code, retry behavior, migration, production database, Render
service, secret, or live Discord resource was changed. Do not connect
`OrderLeaseContext` to `main.py` on the strength of these provider contracts
alone. The next implementation gate remains a shared fake-provider test with
two worker lifecycles and a durable operation-intent/result state machine.


## Runtime call-site audit — 2026-12-21

A direct source review of the current `main.py` order lifecycle confirms the
following integration gap:

- `process_order(message)` creates and persists an order, changes it to
  `IN_PROGRESS`, then calls `build_and_deploy_software_bot(order, thread)`.
- The reviewed `process_order` path does not claim an `OrderLeaseContext`,
  renew a lease, check ownership before provider calls, or finalize through
  the fenced lease API.
- Progress notifications call `notify_order_progress`, which delegates to
  `retry_discord_request(channel.send, message)`; this send path carries no
  durable per-operation intent/result identity.
- Other direct `retry_discord_request(thread.send, ...)` calls also exist
  throughout requirement discovery, order lifecycle, and delivery.
- A cancellation handler marks a nonterminal order `INTERRUPTED` in the
  `finally` block, but this is not a cross-process fence. A process can be
  paused or disconnected without executing its cancellation/finally path.

### Decision

This is a confirmed integration blocker, not a safe one-line patch. Adding a
lease claim only around `build_and_deploy_software_bot` would leave earlier
order creation, requirement discovery, progress sends, and terminal writes
outside the ownership protocol. It could also create a mixed legacy/new
worker population in which old tasks continue to mutate the same order.

No runtime change was made in this pass. The existing PostgreSQL tests prove
that fenced database writes reject a stale owner, but they do not prove that
the production `process_order` worker checks ownership before every external
side effect.

### Required narrow implementation sequence

1. Introduce a worker lifecycle boundary that owns the order lease from
   admission/recovery through terminal state, with explicit legacy-worker
   drain/barrier before enabling it.
2. Route all order snapshot writes and terminal transitions through fenced
   persistence; treat a rejected write as ownership loss and stop the worker.
3. Add a durable operation-intent/result record for provider side effects.
   Record intent before the request; record confirmed provider identity after
   success; retain an explicit unknown-outcome state after timeout or
   cancellation.
4. Add a common preflight guard for every external side effect, plus
   provider-specific reconciliation and idempotency where supported.
5. Test two worker lifecycles against fake providers: pause worker A after
   intent, expire/take over with worker B, then resume A. Assert A cannot
   start new effects, cannot overwrite B's result, and any already-submitted
   effect is reconciled rather than blindly repeated.
6. Only after these tests pass, plan a controlled rollout with a drain/barrier.
   Do not run a mixed un-fenced/fenced production fleet.

Until those gates are implemented and verified, the lease primitives remain
useful tested building blocks, not active production worker protection.

## Exact-head revalidation — 2026-12-21 (head 6045c935)

The current PR head was rechecked after the runtime call-site audit. The
branch still contains exactly 27 `await save_order(order)` call sites in
`main.py`, three direct `UPDATE grox_orders` statements (startup interruption
and the two recovery transitions), and the legacy whole-snapshot UPSERT at
`save_order()`. The call-site grouping and source-line map above remain
consistent with this source snapshot.

The lease modules expose claim/renew/save/finalize primitives and heartbeat
supervision, but there is no production worker-lifecycle coordinator that
wraps `process_order()`. Existing tests exercise those primitives and
supervision independently; they do not execute the real order lifecycle with
two lease-owning workers and shared fake providers. Adding a test-only wrapper
would not establish production integration, so no speculative lifecycle seam
or runtime patch was introduced.

Exact-head CI for `6045c935eb3166031d2d4a99dde5959465454f1f` completed
successfully for both `push` and `pull_request` events:
- Python syntax/dependency/generated-project validation: Python 3.12 and
  3.14 passed; each generated-project validation job ran 573 tests (18 skipped).
- PostgreSQL 16 lease integration: 18 tests passed.

These are branch tests on GitHub Actions' disposable PostgreSQL service, not
Neon or live Render/Discord verification. The successful CI does not close the
worker-lifecycle or provider late-sender gates. PR #264 remains open, draft,
and unmerged. No production code, database, service, secret, or deployment was
changed.

## Legacy snapshot write semantics — 2026-12-21 (head 38db961)

Re-reviewed `main.py:1158-1215` and every legacy `save_order(order)` call.
The helper discards the PostgreSQL command tag returned by `connection.execute()`
and returns `None` after any successful SQL execution, including an
`INSERT 0 0` conflict update rejected by its status guard. The separate
`order_lease_persistence.persist_active_order_snapshot()` helper correctly
treats a false fenced-write result as `OrderLeaseOwnershipLost`, but it is not
used by the legacy `process_order()` lifecycle.

This is a real observability/ownership gap, but a generic 'zero rows means
raise' patch is not safe in isolation: the UPSERT deliberately excludes
terminal states, and `process_order()` currently attempts a second snapshot
after marking an order `COMPLETED` (the first completion snapshot is earlier
in the same path). A blanket exception would turn that existing no-op into an
error path. A zero-row result can also mean a terminal row has already won a
race, which must not be overwritten. Callers currently do not consume a
structured save outcome, and there is no dedicated test suite for the legacy
`save_order()` result semantics.

Safe resolution requires an explicit persistence result contract and a
call-site migration: distinguish inserted/updated, protected terminal state,
missing row, and ownership-lost; define which lifecycle branches should stop
or continue for each result; then cover the actual `process_order()` lifecycle
and terminal duplicate-save behavior. Do not silently add an exception or
change the UPSERT predicate before that migration.

Three direct `UPDATE grox_orders` paths were also rechecked: startup blanket
interruption, recovered Render-service linking, and recovered completion.
The latter two have status/identity compare-and-set conditions, which reduce
stale identity overwrites, but none of these writes carries the lease owner
and generation fence. They therefore remain outside the lease ownership
protocol. Startup interruption remains especially unsafe to activate in a
mixed legacy/lease-aware worker fleet.

No runtime patch was made: the smallest apparently local change has
unresolved caller semantics and cannot be verified without a lifecycle-level
test seam. The required next test is a real `process_order()`-boundary
simulation covering a terminal transition racing a stale snapshot writer,
plus two worker generations and fake external providers.

Exact-head CI for `38db96140fffb110d178d3e672de45ba8ba60184` completed
successfully for both push and pull-request events: Python syntax check,
generated-project validation, and PostgreSQL order-lease integration (all
three workflows passed in each event). This commit changes documentation
only. The tests use GitHub Actions runners and disposable PostgreSQL, not
live Neon, Render, or Discord. PR #264 remains open, draft, and unmerged.


## Legacy save outcome call-site review — 2026-12-21 (head ebf64cfa)

A second pass inspected the surrounding control flow for all 27
`await save_order(order)` call sites in `main.py`. The no-op behavior cannot
be repaired by merely raising whenever PostgreSQL returns `INSERT 0 0`:

- The requirements helper persists `EXPIRED` or `CANCELLED` before returning;
  the parent `process_order()` then persists the same terminal snapshot again.
- The successful completion path persists `COMPLETED` before delivery
  notification and later attempts another `COMPLETED` snapshot. The current
  terminal-state predicate intentionally rejects that second UPSERT.
- The finalizer also attempts a snapshot after cancellation, but suppresses
  persistence exceptions to preserve slot cleanup. A future ownership-loss
  signal must not be swallowed as an ordinary database error if it is used to
  stop a stale worker.
- Several pre-Render identity snapshots are deliberately treated as hard
  gates: failure prevents the next provider action. Those paths already catch
  and annotate persistence errors before re-raising.
- Other ordinary progress snapshots in requirement discovery and task
  admission have no local structured handling; their failure propagates to
  the enclosing order lifecycle.

Therefore a result contract must distinguish at least: inserted/updated,
already-terminal/no-op, missing row, and lease ownership lost. The lifecycle
must explicitly allow harmless duplicate terminal confirmation only when the
stored terminal state and identity match; it must stop on a conflicting
terminal state, missing order, or lost lease. The finalizer must never convert
ownership loss into permission to write an unfenced interruption snapshot.

No runtime patch was made. Existing code has no legacy save-result test seam
and no real `process_order()` lifecycle test that exercises these duplicate
terminal writes. Implementing a return type or exception without first
migrating the callers would either break valid duplicate terminal paths or
continue hiding stale-writer outcomes.

Exact-head CI for `ebf64cfa48565c160f0eb20f11708733e7afe76e` was rechecked:
all three workflows passed for both `push` and `pull_request` events. Python
syntax jobs passed on 3.12 and 3.14; generated-project validation jobs passed
on both versions; PostgreSQL 16 lease integration passed. No live Neon,
Render, Discord, secret, or deployment was accessed or changed. PR #264 remains
open, draft, and unmerged.


## Test-seam clarification — 2026-12-21 (head 7fa72f9)

The existing PostgreSQL suite already contains
`test_legacy_save_order_upsert_reports_zero_row_guard_rejection`. It
characterizes the SQL command tags (`INSERT 0 1` and `INSERT 0 0`) and
proves that a terminal row's payload is preserved. This is useful database
evidence, but the test embeds a copy of the UPSERT statement rather than
calling the production `save_order()` function. It therefore cannot catch
drift between the copied SQL and `main.py`, nor verify how the 27 production
callers handle a structured result.

The safe next increment is not another copied-SQL assertion. It is to extract
the legacy persistence operation behind a small injectable database adapter
(or equivalent seam), then test the exact production helper against a fake
connection returning command tags and against PostgreSQL. That extraction
must preserve the current retry/cancellation behavior and must not silently
change caller semantics. Only after the helper contract is tested should
callers be migrated in bounded groups, with explicit policy for duplicate
matching terminal snapshots versus conflicting terminal state or missing row.

No runtime change is authorized by this audit result alone. PR #264 remains
open, draft, and unmerged.


## Exact-head revalidation — 2026-12-21 (head 2b46dd5)

The current source was re-read after the legacy snapshot command-tag
exception was added.

### Confirmed change

- `order_snapshot_persistence.persist_legacy_order_snapshot()` now raises
  the dedicated `UnexpectedOrderSnapshotCommandTag` for an unrecognized
  PostgreSQL command tag.
- `save_order()` propagates that exception immediately rather than retrying
  an outcome whose write effect is unknown.
- `tests/test_order_snapshot_persistence.py::test_save_order_does_not_retry_unknown_command_tag`
  verifies the production `save_order()` function makes exactly one adapter
  call for this anomaly.
- The focused regression passed on Python 3.12 and 3.14.

### Lifecycle recheck

The current `process_order()` source still performs its finalizer write
through legacy `save_order(order)`. If cancellation marks a nonterminal
snapshot `INTERRUPTED`, that write is not fenced by owner/generation/expiry.
The broad exception handler and several early terminal returns also remain
outside `OrderLeaseContext`.

This recheck confirms the existing lifecycle gate remains valid. It does not
justify wiring the context only into the finalizer: doing so would leave
creation, requirement discovery, provider calls, terminal transitions, and
other snapshots unfenced. A stale worker could still issue an external effect
or write a terminal state outside the lease protocol.

### Exact-head CI

At `2b46dd563dfb0ff28e4e42b20ef4e629bfe54ffc`, all three workflows passed
for both `push` and `pull_request` events:
- Python syntax checks on 3.12 and 3.14 passed.
- Generated-project validation on 3.12 and 3.14 passed; each ran 583 tests
  with 18 skips. The skipped tests require `GROX_TEST_DATABASE_URL` and
  `asyncpg` in that generated-project job.
- The separate PostgreSQL 16 lease integration workflow passed 18 tests.

The PostgreSQL integration result is from the disposable GitHub Actions
PostgreSQL service, not Neon. No live provider account, production database,
Render service, secret, or deployment was accessed or changed.

### Decision

No runtime lifecycle patch was made. Keep the lease primitives outside
`main.py` until the complete lifecycle and provider late-sender gates are
implemented and tested together. PR #264 remains open, draft, and unmerged.



## Exact-head source and CI revalidation — 2026-12-21 (head 714c186)

The current branch head was re-read after the lifecycle documentation update.
PR #264 remains open, draft, and unmerged.

### Worker-entry and finalizer observations

- `process_order()` calls `create_order(message)`, then immediately calls
  legacy `save_order(order)`; it does not claim an `OrderLeaseContext`
  before creating the thread or sending the greeting.
- Thread creation, requirement discovery, active-state writes, unsupported
  terminal writes, provider orchestration, completion writes, and the final
  `finally` write all remain in the legacy lifecycle.
- The cancellation finalizer can set an active order to `INTERRUPTED`, then
  unconditionally attempts `save_order(order)`. Its broad exception handler
  logs persistence errors but does not distinguish a future typed lease-loss
  signal from an ordinary database error.
- The `except Exception` handler can set `ERROR`; the finalizer then persists
  that state using the same unfenced save path. Provider orchestration errors
  may also return after changing in-memory status, relying on the finalizer
  for persistence.
- `discover_requirements()` can persist `EXPIRED` or `CANCELLED` and return
  no final task. The parent then attempts another snapshot save. Successful
  deployment similarly persists `COMPLETED` before delivery and then writes
  `COMPLETED` again after the optional preview. These duplicate writes mean
  the persistence contract must distinguish a matching terminal no-op from
  conflicting terminal state; a blanket exception on every zero-row UPSERT
  is not safe.

### Startup and recovery observations

- Startup still updates all `WAITING_TZ` and `IN_PROGRESS` orders to
  `INTERRUPTED` without owner, generation, expiry, or drain-epoch checks.
- Automatic orphan-token cleanup now fails closed and retains reservations;
  this avoids deleting a reservation while an old worker may still be
  publishing. It intentionally favors safety over availability.
- Render recovery's status/identity compare-and-set protects the particular
  row update, but it is not a lease-generation fence.
- Recovered-order verification uses a PostgreSQL session advisory lock to
  serialize verifier instances. It sends/checks the Discord completion notice
  before the final status CAS. The lock does not fence ordinary workers or a
  remote Discord send already in flight.

### Exact-head CI

At `714c18637e693f18fb7a9d38ffbb0e83d853ed39`, all three workflows passed
for both `push` and `pull_request` events:
- Python syntax checks on 3.12 and 3.14 passed.
- Generated-project validation on 3.12 and 3.14 passed.
- PostgreSQL 16 order-lease integration tests passed.

The PostgreSQL workflow uses its disposable GitHub Actions database, not
Neon. No production database, Render service, Discord provider action, secret,
or deployment was accessed or changed during this revalidation.

### Decision

No isolated runtime change is safe: the lease must be introduced across
worker admission, every snapshot and terminal transition, provider-operation
authorization/reconciliation, recovery, cancellation, and startup drain as
one tested lifecycle protocol. Do not connect only the finalizer or only the
build/deploy function. Keep the PR open and draft; do not merge or deploy.



## Recovery verifier concurrency boundary — 2026-12-21 (head 0954d8d)

The recovered-Render verifier was re-read through its full pagination and
notification path.

### Confirmed protections

- The verifier uses a process-local asyncio lock to prevent overlapping
  passes in one process.
- It uses a PostgreSQL session advisory lock keyed by order ID to serialize
  other verifier instances.
- It re-reads the order status after acquiring that lock and skips the
  notification if the row is no longer `DEPLOYMENT_RECOVERED`.
- It searches recent Discord thread history for the exact completion notice
  before sending, then conditionally changes `DEPLOYMENT_RECOVERED` to
  `COMPLETED`.
- The advisory lock is released in a `finally` block, including early
  `continue` paths.

### Remaining concurrency boundary

The advisory lock is cooperative: ordinary `process_order()` workers,
startup recovery, and legacy `save_order()` do not acquire it. Therefore it
serializes verifier instances, not every actor that can affect the order.
The status re-read and final compare-and-set reduce stale updates, but cannot
fence an ordinary worker's external Discord/Render action already in flight.
The completion notice is an external effect performed before the final
status compare-and-set; its history check is reconciliation, not a
transactional exactly-once guarantee.

This is not safe to fix by adding the same advisory lock only to the verifier
or only to `process_order()`: all order actors and provider effects must
share one ownership protocol, and the late-sender operation-ledger contract
must govern ambiguous external submissions.

### CI confirmation

For head `0954d8dd4783a00984566e76d8f2a08384c08be3`, all three Push workflows
passed: generated-project validation on Python 3.12 and 3.14, Python syntax
checks on Python 3.12 and 3.14, and PostgreSQL 16 lease integration. The
Pull Request event did not produce a separate workflow run for this
documentation-only commit. The commit remains the open Draft PR head.

No runtime patch was made. No production database, Render service, Discord
account, secret, or deployment was accessed or changed.



## Recovery and shutdown test-boundary review — 2026-12-21 (head 032d1ff)

A second review compared the recovery and shutdown implementations with
their focused regression tests.

### Existing evidence

- `tests/test_render_startup_recovery_status.py` checks recovery query
  predicates, monotonic pagination, guarded status transitions, Render
  identity comparisons, and that completion notification is attempted before
  the final `DEPLOYMENT_RECOVERED` → `COMPLETED` compare-and-set.
- `tests/test_order_task_shutdown.py` exercises task cancellation/awaiting,
  cancellation-resistant workers, the shutdown admission barrier, and cleanup
  ordering before the database pool closes.
- `docs/order-lease-rollout-runbook.md` correctly marks rollout NO-GO:
  the maintenance gate is branch-only, there is no verified multi-instance
  drain, and the lease context is not integrated into `main.py`.

### Coverage gaps that remain

- Recovery tests mostly inspect extracted source/SQL structure; they do not
  run two real PostgreSQL-backed actors racing a normal worker against the
  recovered-order verifier.
- The verifier's advisory lock is session-scoped and cooperative. A future
  integration test must prove unlock/connection return behavior on send
  exception, task cancellation, status change, and connection failure.
- The Discord-history check followed by send is a read-then-act window. A
  second verifier is serialized, but a normal worker or an external sender
  does not participate in that lock. Test reconciliation of a late/ambiguous
  send before any automatic retry policy is widened.
- Shutdown tests prove tracked tasks are awaited, including a task that
  suppresses cancellation temporarily. They do not prove a future lease
  heartbeat is registered, stopped, and awaited on every worker exit path;
  the runbook correctly lists this as a prerequisite.

### Required next tests (before runtime integration)

1. Use PostgreSQL plus fake Discord provider to race a verifier and a normal
   worker on the same recovered order. Assert only the documented owner may
   mutate the row, and neither actor can downgrade a terminal state.
2. Hold the advisory-lock connection through each exit path and verify it is
   returned/unlocked; simulate a lost DB connection and confirm no duplicate
   provider action is blindly attempted.
3. Simulate Discord accepting the completion notice while the client times
   out, then verify history reconciliation before retry.
4. Add lifecycle tests that bind heartbeat supervision to the actual tracked
   worker task and assert heartbeat shutdown completes before pool closure.
5. Keep a separate two-worker lease-takeover test proving the stale worker
   cannot begin a new provider operation or persist after generation changes.

No runtime behavior was changed in this review. These are explicit adoption
gates, not permission to apply the migration, deploy, or enable maintenance
mode in production.



## Worker exception/finalizer boundary — 2026-12-21 (source recheck)

A focused re-read of the current `process_order()` body confirms an important
integration hazard that must be covered before the lease context is wired in:

- The broad `except Exception` handler treats every ordinary exception as a
  generic order failure, attempts a Discord notification, and then falls
  through to `finally`.
- The current `finally` block unconditionally attempts legacy
  `save_order(order)` whenever an order object exists. On task cancellation
  it first changes a nonterminal in-memory status to `INTERRUPTED`.
- Once fenced persistence is introduced, an `OrderLeaseOwnershipLost`
  exception must not enter this generic recovery path. Doing so could let a
  stale worker send a new Discord message and then issue an unfenced legacy
  snapshot write from `finally`.
- Likewise, cancellation after lease uncertainty must not turn into a legacy
  `INTERRUPTED` write. A stale worker's cleanup may release only local
  admission bookkeeping; it must not mutate the shared order row or start
  another provider operation.

Required implementation contract:

1. Add a dedicated ownership-loss branch before the generic exception handler.
   It must stop processing immediately, avoid Discord/GitHub/Render calls, and
   preserve the original ownership-loss reason for safe diagnostics.
2. Make finalization state-aware: only the current, still-valid lease owner may
   issue one terminal CAS. Never call legacy `save_order()` from the
   lease-aware worker's `finally`.
3. If cancellation occurs while ownership remains provably held, the worker may
   attempt the one fenced `INTERRUPTED` terminal CAS under an explicitly
   tested cancellation-shield policy. If ownership is lost or uncertain, do
   not write a terminal status.
4. Ensure the finalizer cannot mask the primary ownership-loss or cancellation
   exception with a second persistence failure; report both safely without
   retrying an ambiguous terminal CAS.
5. Add lifecycle tests for ownership loss at every await boundary, including
   after a provider call returns but before its result is persisted, and assert
   no generic error notification or legacy save occurs afterward.

This is a source-backed integration requirement, not a runtime patch. The
existing lease modules are not yet imported by `main.py`; no behavior or
deployment was changed.



## Shutdown cancellation and database-close boundary — 2026-12-21

A direct source/test comparison found a second shutdown integration blocker:

- `cancel_order_tasks()` cancels tracked tasks and awaits
  `asyncio.gather(..., return_exceptions=True)`. Under ordinary operation this
  waits for cancellation-resistant workers to finish before returning.
- `cleanup_runtime_resources()` wraps that await in `try/finally`, and its
  nested finalizers always proceed to close the Discord client, health runner,
  and database pool even if the order-task drain raises or is itself cancelled.
- `tests/test_order_task_shutdown.py::test_cleanup_attempts_later_stages_when_an_earlier_stage_fails`
  explicitly expects database closure even when the order-task cleanup stage
  raises. That is a valid best-effort cleanup policy for independent resources,
  but it is not safe once lease-aware workers may still need the pool to stop
  heartbeats, persist a fenced terminal state, or unwind provider reconciliation.
- The separate test for a cancellation-resistant worker proves the normal
  drain waits for that worker. It does not prove that cancellation of the
  drain itself cannot fall through to pool closure while the worker remains
  alive.

Required lease-aware shutdown contract:

1. Distinguish a completed worker drain from a failed/interrupted drain.
2. Do not close the Neon pool while any tracked lease-aware worker or heartbeat
   may still be using it. A drain failure must leave the process in a clearly
   failed shutdown state rather than pretending cleanup completed.
3. Ensure repeated cancellation cannot bypass the drain barrier. If the
   platform imposes a hard termination deadline, document that the process may
   be killed with the lease left to expire; do not close shared resources
   underneath a still-running coroutine.
4. Add tests that cancel `cleanup_runtime_resources()` while a worker suppresses
   cancellation, assert that the pool remains open until the worker exits, and
   verify heartbeat stop/await ordering before pool closure.
5. Keep independent cleanup errors observable without allowing a database
   close to race active worker tasks.

No runtime change was made. This is a lease-integration/shutdown prerequisite;
the current PR remains documentation and independently tested lease primitives,
not production-ready lease integration.



## Nested deployment exception boundary — 2026-12-21

A further line-by-line pass over `process_order()` found that the ownership
loss hazard is not limited to its outer `except Exception` handler.

Inside the `is_software_bot_project()` branch, the call to
`build_and_deploy_software_bot()` is wrapped in its own broad
`except Exception`. That handler sends a failure message to the order thread,
sets the order status to `ERROR`, and returns. The outer `finally` then
attempts legacy `save_order(order)`.

Consequently, merely adding an `OrderLeaseOwnershipLost` branch to the outer
handler would still be insufficient: a loss raised anywhere inside the
deployment helper would be swallowed by this inner handler first. The worker
could send a Discord message after losing ownership and then attempt an
unfenced terminal write.

The integration contract must therefore cover every exception boundary:

1. Re-raise `OrderLeaseOwnershipLost` explicitly from the deployment helper's
   inner handler before logging, sending a Discord message, changing status,
   or returning.
2. Audit all nested broad exception handlers inside
   `build_and_deploy_software_bot()` and its provider helpers. Ownership loss
   must propagate through each one without being converted to an ordinary
   build/deploy failure.
3. At every provider await boundary, distinguish an ordinary provider error
   from ownership loss. Do not retry, notify, or continue to the next provider
   after the latter.
4. The worker-level finalizer must recognize the propagated ownership-loss
   state and skip legacy persistence and all further external effects.
5. Add a regression test that injects ownership loss from inside the deployment
   helper and asserts zero Discord notifications, zero legacy saves, and no
   later provider calls. Add separate cases for loss immediately before and
   immediately after a provider returns.

This finding is source-backed. No runtime code was changed.



## Deployment helper cleanup side effects after ownership loss — 2026-12-21

The complete `build_and_deploy_software_bot()` body was re-read after the
nested-handler finding. Several local recovery handlers perform additional
database or Discord actions before re-raising or returning:

- The GitHub publication `except Exception` attempts to release the generated
  Discord-token reservation and then sends a Discord failure notice.
- The snapshot-persistence handlers for project identity and published commit
  also attempt reservation release after any persistence exception.
- The handler around the persisted Render service identity likewise attempts
  reservation release before propagating the error.
- The outer `process_order()` deployment handler then catches ordinary
  exceptions and sends another Discord failure notice.

After lease adoption, a fenced persistence helper may raise ownership loss
inside these handlers. Treating that as an ordinary failure would allow a
stale worker to delete shared reservation state or send messages after losing
its lease. The reservation-release helper currently checks order/token
identity, not lease owner/generation; it is therefore not safe as a
lease-loss cleanup action.

Required contract:

1. Catch and immediately re-raise the typed ownership-loss exception before
   any reservation release, Discord notification, status mutation, or retry.
2. Make token reservation release a separately authorized state transition,
   fenced by the live lease generation and provider-outcome evidence. Do not
   let a stale worker release it from a generic exception handler.
3. Keep local-only cleanup (zeroing references to the raw token, closing
   sessions, releasing in-process capacity) separate from shared database
   cleanup.
4. Test ownership loss at each of these boundaries: before/after GitHub
   publication, before/after the commit snapshot, before/after Render identity
   persistence, and before/after Render creation. Assert that stale workers
   neither release the reservation nor send notifications; the successor
   reconciles the deterministic provider identity.
5. The finalizer must not convert a cleanup exception into permission for a
   second database write or another provider request.

No runtime behavior or live reservation was changed.



## Repeated cancellation during shutdown drain — 2026-12-21

A deeper shutdown test-design review confirms a distinct failure mode beyond an
ordinary task exception.

`cancel_order_tasks()` awaits `asyncio.gather(*pending,
return_exceptions=True)`. The existing test proves that a worker which
suppresses its first `CancelledError` keeps the drain pending until it exits.
It does not cover cancellation of the cleanup coordinator itself while that
worker is still running.

If `cleanup_runtime_resources()` is cancelled during that gather, its
unconditional nested `finally` blocks still proceed to
`close_database()`. Cancellation of the gather propagates cancellation to
children, but a cancellation-resistant child may continue executing its
cleanup/fenced persistence path while the coordinator has already advanced to
pool closure. A second cancellation during later cleanup awaits is another
path that can interrupt orderly shutdown.

Task inventory review found the currently scheduled database-capable
background tasks are registered in `order_tasks`:
- per-order `process_order()` tasks;
- bounded startup Render reconciliation;
- recovered Render-order verification.

Each uses `create_task()`, is added to `order_tasks`, and has a done callback
that discards it. The SIGTERM-created `bot.close()` task is separately awaited
by the cleanup coordinator. No additional untracked `create_task()` call was
found in `main.py` during this pass.

Required lease-aware shutdown contract:

1. Treat successful drain completion as an explicit prerequisite for closing
   Neon; a raised or interrupted drain is not success.
2. If the cleanup coordinator is cancelled while workers remain, do not close
   the pool underneath them. Preserve the failed/incomplete shutdown state and
   let the platform's hard process termination leave leases to expire.
3. Repeated cancellation must not advance resource closure past the drain
   barrier. Any shielded drain must itself be awaited to completion or be
   reported incomplete; do not silently detach it.
4. Close/await heartbeat supervisors before closing the pool, and test that no
   worker or heartbeat can still use the pool at the instant it is closed.
5. Add a regression test with a cancellation-resistant worker: cancel the
   cleanup coordinator during drain, assert the database pool remains open
   while the worker is alive, then allow the worker to exit and assert the
   pool closes only after a confirmed drain. Add a repeated-cancellation case.
6. Keep bot/health cleanup errors observable without allowing them to override
   the drain result or trigger premature database closure.

No runtime patch was made: the correct barrier belongs with the complete
lease-aware worker lifecycle and heartbeat shutdown, not as an isolated
best-effort cleanup tweak.


## Verification refresh — predecessor head 5caeff75402c78fc5cfeefa4ea90063c8c76aa8c (2026-12-22)

The following CI evidence applies to the predecessor code head `5caeff75402c78fc5cfeefa4ea90063c8c76aa8c`, before this documentation-only refresh. It supersedes the earlier CI snapshot above (head a302d6b / 13 PostgreSQL tests). That code head was the PR head at the time these runs completed.

GitHub Actions runs for that exact code head completed successfully for both `pull_request` and `push` events:

- PostgreSQL 16 lease integration: **18 tests passed** (`Ran 18 tests ... OK`). This uses the disposable Actions PostgreSQL service, not Neon.
- Generated-project/unit validation on Python 3.12: **583 tests passed**.
- Generated-project/unit validation on Python 3.14: **583 tests passed**.
- Python syntax/dependency consistency checks passed on Python 3.12 and 3.14 in both event runs.

All six workflow runs (three per event) and every job/step were reported successful. A subsequent documentation-only commit records this evidence; fresh CI for that new PR head must still complete before the updated head is considered verified. These results do not authorize PR merge, Neon migration, Render deployment, production changes, or lease integration into the live order-worker lifecycle. The documented rollout and provider-side-effect gates below remain in force.


## Runtime integration checkpoint — 2026-12-22 (PR #264)

The Discord order worker now uses the lease primitives on the feature branch.
This supersedes earlier audit statements that `main.py` had no lease runtime
integration; those statements remain as historical snapshots.

Implemented on the current branch:
- `process_order()` inserts the order, claims a PostgreSQL lease before
  thread creation or client interaction, and starts heartbeat supervision.
- `OrderLeaseWriter` routes active snapshots to the exact owner/generation
  fence and terminal states to the one-shot terminal CAS.
- All 16 persistence calls in `process_order()`, four in
  `discover_requirements()`, and four in
  `build_and_deploy_software_bot()` now use the same writer.
- Repeated persistence of the same terminal state is a no-op; a different
  terminal state or a second ambiguous finalization attempt is rejected.
- Startup verifies the three lease columns exist before enabling the bot.
  Startup marks only active rows with no live lease as `INTERRUPTED`, and
  leaves another process's live lease untouched.
- Typed lease-ownership loss bypasses deployment token-release handlers and
  Discord failure notifications. The process finalizer also skips stale
  writes when ownership has been lost.
- Legacy `save_order()` calls remain only in website-specific code paths,
  which are not part of the current Discord-only order flow.

Remaining gates before production rollout:
1. The operation-intent ledger is not yet integrated with GitHub/Render
   submission boundaries. A lease cannot revoke a request already accepted
   by an external provider; late-sender and provider reconciliation must be
   enforced through the durable operation protocol.
2. Review and test token reservation release as a lease-fenced state
   transition, including ownership loss at every GitHub/Render boundary.
3. Revisit shutdown coordinator cancellation: Neon must not close while a
   cancellation-resistant worker or detached heartbeat renewal can still use
   the pool.
4. Test mixed-version deployment and prove the old worker is drained before
   enabling the lease-aware runtime. Startup schema checks are fail-closed,
   but do not by themselves establish a rollout barrier.
5. Exercise the full Discord lifecycle against disposable PostgreSQL and
   controlled Discord/GitHub/Render fakes, including cancellation, process
   restart, lease expiry, and uncertain provider outcomes.

Verification for code head
`460ac46378ac84a7ee618c3edfd4fd236d112076` completed successfully for both
`push` and `pull_request` events:
- Generated-project/unit validation: **607 tests passed** on Python 3.12 and
  **607 tests passed** on Python 3.14 per event.
- Disposable PostgreSQL 16 lease/operation-ledger integration: **24 tests
  passed** per event.
- Python syntax/dependency checks passed on Python 3.12 and 3.14 per event.
All 10 jobs across the two events succeeded. These checks do not prove live
Discord/GitHub/Render end-to-end behavior. The migration remains an owner-run
SQL file and has not been applied to Neon. No Render deployment, production
mutation, or PR merge was performed.


## Lease-fenced pre-Render token reservation release — 2026-12-22

PR #266 replaces the former order/token-only DELETE with a lease-authorized
release path:

- The worker must still have an active heartbeat and the exact owner UUID and
  generation.
- PostgreSQL locks the active order row with `FOR UPDATE`, checks that the
  lease is live using database time, then deletes only the matching order and
  token fingerprint in the same transaction.
- If the lease cannot be proven, the reservation is retained and the failure
  is converted to typed ownership uncertainty. The worker must not send a
  follow-up notification or start another provider action.
- All release call sites in the Discord deployment helper pass the same
  `OrderLeaseWriter`. They are limited to paths before Render submission or
  a Render error explicitly classified as certain no-effect. Uncertain Render
  creation continues to retain the reservation.

Disposable PostgreSQL tests cover release by the live owner, rejection of an
expired owner, and rejection of an old generation after successor takeover.
Unit tests cover the context/writer delegation and fail-closed behavior on
database errors.

This narrows the shared-token cleanup risk but does not complete the external
provider operation protocol. GitHub/Render submission intent, late-sender
reconciliation, and mixed-version rollout barriers remain separate gates.
No Neon migration, Render mutation, production change, or PR merge was
performed.
