# Order operation ledger: design and transition rules

Status: design plus implementation record. The original schema sketch and
initial transition proposal in sections 3–4 are historical design material;
they are superseded by the implemented SQL migration and the implementation
checkpoints in sections 14 onward. The helper/migration foundation exists on
the Draft branch, but provider calls remain outside the ledger and no live
worker integration or production migration is authorized.

## 1. Required invariant

For each logical external operation, Grox must have one stable identity and
one durable record describing whether submission may have happened. A worker
must never issue a second create merely because its predecessor timed out,
crashed, or lost its lease.

The operation record is not a distributed transaction with GitHub, Render, or
Discord. It records intent and evidence so a successor can recover
conservatively.

## 2. Logical operation identity

Use one row per `(order_id, operation_key)`, not one row per attempt or lease
generation. A lease takeover must resume the same logical operation instead
of creating a fresh key.

Initial operation keys for the current bot-only workflow:

- `github_publish`: the generated repository path + branch; expected file
  manifest/content digest; eventually the exact commit SHA.
- `render_create`: the deterministic Render service name; repository path,
  branch, and published commit SHA.
- `discord_delivery_notice`: destination channel/thread and a stable
  notification key or nonce; store the resulting Discord message ID.

Never put raw Discord tokens, API keys, authorization headers, or other
credentials in the operation ledger. Store only non-secret identity,
fingerprints, and provider response metadata needed for reconciliation.

## 3. Historical proposed ledger shape (superseded)

The following SQL is the original design sketch, not the current schema. The
implemented schema is `migrations/2026-12-22-order-operation-ledger.sql` and
its verified contract is recorded in section 14 and the follow-up checkpoints.

```sql
CREATE TABLE public.grox_order_operations (
    operation_id UUID PRIMARY KEY,
    order_id BIGINT NOT NULL
        REFERENCES public.grox_orders(order_id) ON DELETE CASCADE,
    operation_key TEXT NOT NULL,
    provider TEXT NOT NULL,
    operation_kind TEXT NOT NULL,
    state TEXT NOT NULL,
    provider_identity JSONB NOT NULL,
    request_fingerprint TEXT,
    result JSONB,
    last_owner_generation BIGINT NOT NULL,
    attempt_count INTEGER NOT NULL DEFAULT 0,
    intent_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    submission_possible_at TIMESTAMPTZ,
    confirmed_at TIMESTAMPTZ,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (order_id, operation_key),
    CHECK (state IN (
        'PLANNED',
        'SUBMISSION_POSSIBLE',
        'OUTCOME_UNKNOWN',
        'CONFIRMED',
        'REJECTED_NO_EFFECT'
    )),
    CHECK (attempt_count >= 0),
    CHECK (last_owner_generation > 0)
);

CREATE INDEX grox_order_operations_recovery_idx
    ON public.grox_order_operations (state, updated_at)
    WHERE state IN ('SUBMISSION_POSSIBLE', 'OUTCOME_UNKNOWN');
```

This is a conceptual starting point, not production-ready SQL. Before
migration, verify actual foreign-key/delete behavior, role grants, existing
schema conventions, JSON shape limits, retention needs, and how operation
history should be preserved after order archival. Prefer a separate append-only
attempt/history table if one logical operation needs multiple auditable
reconciliation observations; do not overwrite evidence needed to diagnose an
ambiguous provider response.

## 4. State machine

| State | Meaning | Permitted next action |
|---|---|---|
| PLANNED | Stable identity and request fingerprint persisted; no request is yet authorized to be sent | Current lease owner may CAS to SUBMISSION_POSSIBLE |
| SUBMISSION_POSSIBLE | Durable marker committed before entering provider call; request may or may not have left the process | Reconcile only; do not blindly submit again |
| OUTCOME_UNKNOWN | Provider response/worker outcome is ambiguous | Reconcile only; retain related token reservation |
| CONFIRMED | Provider resource/message/commit was independently verified and result persisted | Proceed to the next workflow step |
| REJECTED_NO_EFFECT | Provider definitively rejected the request before creating any effect | Terminal in the current SQL schema; no direct retry transition is permitted |

### Allowed transitions

The implementation should enforce this transition graph in SQL, not only in
Python:

- `PLANNED -> SUBMISSION_POSSIBLE`: the only normal dispatch transition;
  increment `attempt_count` in the same fenced transaction.
- `SUBMISSION_POSSIBLE -> CONFIRMED`: only after provider evidence has been
  verified and the result is durably recorded.
- `SUBMISSION_POSSIBLE -> OUTCOME_UNKNOWN`: when the current owner can still
  record ambiguity under its live fence. If it has already lost ownership,
  leave the state unchanged; the successor interprets it conservatively.
- `SUBMISSION_POSSIBLE -> REJECTED_NO_EFFECT`: only with provider-specific
  evidence that no effect was accepted.
- `OUTCOME_UNKNOWN -> CONFIRMED` or `REJECTED_NO_EFFECT`: only after
  reconciliation establishes one of those outcomes.
- `CONFIRMED` is immutable. A changed provider identity or changed request
  fingerprint requires a separately reviewed new logical operation, not
  mutation of a confirmed row.

No transition may move SUBMISSION_POSSIBLE or OUTCOME_UNKNOWN directly back
to PLANNED. No generic cleanup routine may delete unresolved operation rows.

Important: a crash immediately after committing SUBMISSION_POSSIBLE but
before sending the network request is indistinguishable from a crash after the
provider accepted the request. Recovery must treat both as ambiguous.

A provider timeout, connection reset, task cancellation, or lost heartbeat is
not proof of REJECTED_NO_EFFECT. Only a provider-specific response or a
reconciliation procedure with a documented definitive guarantee may establish
that state.

## 5. Fenced transition protocol

Every ledger mutation must run in a short PostgreSQL transaction:

1. Lock the matching `grox_orders` row with `SELECT ... FOR UPDATE`.
2. Verify active status, exact `lease_owner`, exact
   `lease_generation`, and `lease_expires_at > clock_timestamp()`.
3. Verify the operation key, expected prior state, and immutable provider
   identity.
4. Update the operation row and set `last_owner_generation` to the current
   generation.
5. Commit before any provider request.

The row lock serializes the ledger transition with a competing lease claim.
Never hold a database transaction or row lock open across a network request.

The sequence for a new operation is:

1. Insert PLANNED with deterministic identity and non-secret request digest.
2. Fenced transition PLANNED -> SUBMISSION_POSSIBLE; commit.
3. Issue the provider request.
4. Validate the response and reconcile the exact provider identity.
5. Fenced transition to CONFIRMED with the minimal verified result.

If step 3 or 4 is interrupted, leave the operation in
SUBMISSION_POSSIBLE/OUTCOME_UNKNOWN. A later owner must recover it, not reset
it to PLANNED.

## 6. The late-sender problem (critical)

A database lease cannot stop an already-running old process from sending a
network request after its lease expires. This creates a subtle race:

- A commits SUBMISSION_POSSIBLE and pauses before sending.
- B takes over, looks up the deterministic provider identity, and sees no
  resource yet.
- A resumes and sends the old request after B's negative lookup.

Therefore, a single negative lookup is not sufficient authorization for B to
retry a non-idempotent create. Before retrying, at least one of these must be
true:

1. The provider supports a true idempotency key and the same key is reused;
2. The provider enforces uniqueness on the deterministic identity in a way
   that makes concurrent create safe, and the conflict path is reconciled;
3. The old worker/process generation is conclusively quiesced so it cannot
   send a delayed request, followed by provider reconciliation; or
4. A provider-specific protocol supplies an equivalent hard guarantee.

If none applies, leave the operation unresolved and retain reservations.
Do not claim exactly-once behavior. This rule must be tested with a barrier
that pauses A after SUBMISSION_POSSIBLE, lets B take over and perform a
negative lookup, then resumes A. B must not create a second resource based
only on that negative lookup.

## 7. Provider-specific evidence

### GitHub publication

Persist repository path, branch, expected file manifest/content digest, and
base commit before publication. After a response, verify the exact branch
head and commit contents. If the response is ambiguous, inspect the exact
branch and expected tree/commit before retrying. Record the verified commit
SHA before Render creation. A changed branch head alone is not proof that this
attempt's publication succeeded.

### Render create

Persist the deterministic service name and immutable repository/branch/commit
identity before submission. After an ambiguous response, perform read-only
lookup by that exact service name and verify owner, service type, repository,
branch, and commit/deploy state. If no service is found, do not immediately
retry unless the late-sender problem is closed by a provider guarantee or
confirmed worker quiescence. Keep the generated Discord token reservation
while outcome is unknown.

### Discord delivery notice

Persist destination and stable notification identity before sending. Store
the returned message ID after verification. History/nonce deduplication can
reduce duplicates but is not a lease fence; a stale process may still send.
Do not make notification delivery a prerequisite for correctness of the
already-completed deployment.

## 8. Required tests before runtime adoption

Use disposable PostgreSQL plus deterministic fake-provider barriers:

1. PLANNED -> SUBMISSION_POSSIBLE is atomic and requires a live exact lease.
2. A stale generation cannot change state, result, identity, or attempt count.
3. A crash after SUBMISSION_POSSIBLE leaves the operation recoverable and
   never auto-resets it to PLANNED.
4. Provider accepts request, worker crashes before result persistence; B
   reconciles the exact resource and does not create another.
5. Provider rejects before effect; only a definitive provider result permits
   REJECTED_NO_EFFECT.
6. Timeout before acceptance and timeout after acceptance produce the same
   conservative recovery entry point.
7. Late-sender barrier: A pauses after SUBMISSION_POSSIBLE; B takes over and
   sees absence; A resumes. B must not issue a duplicate create unless the
   provider's idempotency/uniqueness guarantee makes it safe.
8. Token reservation remains held in SUBMISSION_POSSIBLE and
   OUTCOME_UNKNOWN. Release only after no-effect is proven and the old worker
   is unable to continue.
9. A confirmed GitHub commit is required before Render create can be planned.
10. A confirmed Render identity is required before readiness verification or
    completion notification is planned.
11. Repeated recovery by multiple successors is serialized and idempotent.
12. Terminal order finalization is rejected while any required operation is
    unresolved.

## 9. Adoption gate

Do not wire this design into `main.py` until the schema, transaction helpers,
fake-provider tests, real PostgreSQL concurrency tests, startup rollout
barrier, and token-cleanup integration tests are all complete. Do not run a
Neon migration, change Render, or merge the draft PR as part of this design
pass.


## 10. Transaction implementation details and invariants

The following details are required before translating this design into SQL
helpers. They close gaps that a state CHECK constraint alone cannot close.

### Lock order and fenced creation

Use one lock order everywhere that touches an operation:

1. Lock the parent `grox_orders` row with `SELECT ... FOR UPDATE`.
2. Verify active status, exact owner UUID, exact generation, and live expiry
   using PostgreSQL `NOW()`.
3. Lock or insert the matching operation row.
4. Compare immutable operation identity and expected state.
5. Apply exactly one transition and commit.

Never acquire an operation-row lock and then attempt to lock its parent order;
that inverse order can deadlock against a worker that already holds the order
row. The initial `PLANNED` insert is also a fenced mutation and must occur
inside this transaction, not as an unfenced convenience insert.

For a uniqueness conflict on `(order_id, operation_key)`, load the existing
row under lock and compare provider, operation kind, canonical provider
identity, and request fingerprint. Reuse it only if all immutable fields
match. A mismatch is a hard conflict requiring investigation; do not replace
the row or silently generate another key.

### Immutable identity and required fingerprint

The request fingerprint should be NOT NULL for dispatchable operations.
Compute it from a canonical serialization of the complete non-secret request
identity and relevant content digest. Do not include credentials or
ephemeral transport fields. Persist the canonicalization version alongside
the fingerprint (or encode it in a versioned fingerprint prefix) so a future
code change cannot reinterpret an old digest.

After insertion, these fields are immutable:
- `order_id` and `operation_key`;
- `provider` and `operation_kind`;
- `provider_identity`;
- request fingerprint and its canonicalization version.

Enforce immutability in the SQL transition helper and, where practical, with
database constraints/triggers. A Python-only convention is insufficient.
A confirmed operation is immutable in all fields, including its result and
confirmation timestamp. Corrections should be separate audited observations,
not edits that rewrite the original evidence.

### Attempts and retry semantics

`attempt_count` counts provider submissions that were durably authorized by
the `PLANNED -> SUBMISSION_POSSIBLE` transition; it does not count
reconciliation reads. Increment it atomically with that transition, after
validating the current live lease. Set `submission_possible_at` on every
authorized submission attempt, and preserve the prior attempt timestamps in
an append-only attempt/history table before allowing a retry.

Historical proposal (superseded by the implemented SQL state machine):
the initial design considered returning `REJECTED_NO_EFFECT` to `PLANNED`
after provider-specific no-effect evidence and sender quiescence. That edge
was deliberately removed from the current SQL transition graph. The current
schema treats `REJECTED_NO_EFFECT` as terminal; no retry transition/helper is
implemented. A future retry feature requires a separately reviewed,
provider-specific quiescence/idempotency mechanism and a narrow SQL change.
Never interpret a local timeout, task cancellation, connection reset, or a
negative lookup by itself as proof of no effect.

### Data integrity and retention

Before migration, decide whether operation history must survive deletion or
archival of the parent order. The proposed `ON DELETE CASCADE` conflicts with
an audit-retention requirement if order rows can be deleted. If operational
history must be retained, use a retention policy or archival relationship
that does not silently cascade away unresolved/confirmed provider evidence.

Add database checks for non-empty operation keys, allowed provider/kind
values, non-negative attempts, and valid state/timestamp combinations. Keep
the state-transition graph in one SQL helper/transaction path; a CHECK
constraint validates a row shape, not the history of transitions.

### Required additional tests

13. Concurrent first insert for the same `(order_id, operation_key)` returns
    one logical row; the loser verifies identical immutable fields and does
    not create a second operation.
14. Same key with a different provider identity or fingerprint fails closed.
15. A stale generation cannot insert `PLANNED`, increment attempts, or
    mutate immutable identity.
16. Every transaction path uses the same parent-order-then-operation lock
    order; add a bounded concurrent test to detect deadlocks.
17. Confirmed rows cannot be changed or deleted by ordinary worker helpers.
18. A retry preserves the logical key and fingerprint, increments the
    attempt count only at the next dispatch authorization, and retains the
    earlier attempt evidence.


## 11. Concrete SQL helper contract (implementation-ready checklist)

Keep the first implementation small: expose transaction helpers, not a
general-purpose ORM or provider framework.

### `ensure_operation_planned(...)`

Inputs: order ID, operation key, provider, operation kind, canonical provider
identity, fingerprint version, and request fingerprint; plus the current
lease owner and generation.

Within one transaction:
- lock and validate the parent order first;
- attempt to insert the PLANNED row with immutable identity fields;
- on `(order_id, operation_key)` conflict, read the existing row and compare
  every immutable field;
- return the existing operation only when the immutable identity matches;
- otherwise raise a typed identity-conflict error and leave all evidence
  untouched.

The helper must not accept caller-supplied state, attempt count, timestamps,
or provider result. Those are controlled by the transition helpers.

### `authorize_operation_submission(...)`

Inputs: order ID, operation key, lease owner, and generation.

Within one transaction:
- lock and validate the parent order first;
- lock the operation row;
- require state PLANNED and valid immutable identity/fingerprint;
- change state to SUBMISSION_POSSIBLE, increment attempt count, set the
  submission timestamp, and record the generation;
- commit before returning an authorization result.

A false/empty result means no provider call may be made. A returned
authorization is not a remote fencing token: the caller must still follow
the provider-specific late-sender and idempotency rules in section 6.

### `record_operation_observation(...)`

Inputs: order ID, operation key, expected state, lease owner/generation,
observation kind, and verified non-secret provider evidence.

Within one transaction:
- lock and validate the parent order first;
- lock the operation row and compare the expected state;
- permit only the documented transition to CONFIRMED, OUTCOME_UNKNOWN, or
  REJECTED_NO_EFFECT;
- persist the minimal evidence and timestamp;
- reject stale generations and all mutations to CONFIRMED rows.

If the worker has lost its lease, it must not write an observation. A successor
may record a reconciliation observation under its own live generation after
independently verifying provider state.

### Isolation, return values, and database errors

PostgreSQL READ COMMITTED with the explicit parent-row lock is sufficient for
serializing operations belonging to one order, provided every helper follows
the same lock order and validates ownership after acquiring the lock. The
unique constraint remains the final guard against duplicate logical keys.
Do not rely on SERIALIZABLE isolation as a substitute for the lease predicate.

Each helper should return a typed outcome distinguishing:
- applied transition;
- already-present matching operation;
- expected-state conflict;
- lease ownership lost;
- immutable-identity conflict.

Do not collapse these into a generic boolean. Database/network exceptions
must propagate; a caller must not interpret a transaction exception as a
provider rejection or as permission to submit.

### Provider call boundary

The dispatch function must receive an explicit successful authorization
object from `authorize_operation_submission`. It must not infer permission
from a row read or from the existence of a PLANNED record. If the process
crashes after authorization, recovery treats the operation as ambiguous even
if the actual HTTP call may not have started.

The authorization object is local control flow only. It must not be described
as a distributed lock, provider idempotency key, or guarantee that a stale
process cannot send. The only safe retry conditions remain those in section 6.

### Review gate for the first implementation

Before writing migration SQL, settle:
- whether operation records survive parent-order deletion;
- whether attempts are represented by a separate append-only table;
- provider/kind allowlists and maximum JSON payload sizes;
- exact result/evidence schema for GitHub commit, Render service, and Discord
  message;
- database grants for the runtime role;
- how unresolved operations block terminal order finalization.

Then implement one provider-neutral transaction layer and test it against a
disposable PostgreSQL database before adding any calls to `main.py`.


## 12. Verified runtime integration audit

The current `main.py` lifecycle blockers and rollout gates were rechecked
against the PR head on 2026-12-21. See
[`docs/order-lease-runtime-integration-gates.md`](order-lease-runtime-integration-gates.md)
for the verified startup interruption, token reservation cleanup, unfenced
worker writes, recovery serialization, schema privilege, and required test
sequence. This audit authorizes no runtime integration or production change.


## 13. Successor/late-sender test execution contract

The late-sender test must exercise the production transaction helpers and
worker dispatch/recovery decision code against disposable PostgreSQL. A fake
provider is acceptable; a fake lease coordinator or a test-only rule that
never calls the production recovery decision is not.

Use two independently scheduled worker lifecycles, A and B, and one shared
fake provider with explicit barriers:

1. A obtains a real database lease and persists the deterministic operation
   identity as PLANNED.
2. A authorizes submission through the production helper. The transaction
   commits SUBMISSION_POSSIBLE and the provider records that A's request has
   been accepted for processing, but holds resource creation and the response
   behind separate barriers.
3. Expire or fence A's database lease using a second PostgreSQL connection.
   Confirm that A can no longer renew, write an observation, or finalize the
   order under its stale generation.
4. B claims the order using the production lease helper. B reads the
   unresolved operation and performs a provider lookup that deliberately
   returns "not found" while A's accepted server-side task remains pending.
5. B must stop in an unresolved/reconciliation state. Assert that it does not
   authorize another submission and that the shared provider has observed
   exactly one create request. A negative lookup is not permission to retry.
6. Release A's provider-side completion barrier. The shared provider creates
   exactly one resource for the immutable deterministic identity.
7. B performs a fresh exact-identity reconciliation under its live lease,
   records CONFIRMED using the production observation helper, and proceeds
   without issuing another create.
8. Assert final invariants: one provider resource, one create submission,
   attempt_count remains one, the logical operation key and fingerprint are
   unchanged, A's stale generation made no successful database mutation, and
   B alone records the verified result.

The test must use bounded waits and unconditional cleanup for every barrier
and worker task. Include a companion case where A is conclusively quiesced
before B's reconciliation; only then may a provider-specific no-effect
guarantee permit a retry. Keep that case separate from the
accepted-but-unacknowledged case so a passing retry test cannot mask the
late-sender race.

Until production lease helpers, operation-ledger helpers, and recovery
dispatch logic exist, this contract is intentionally not executable. Do not
create a green test by implementing a parallel fake coordinator that is
disconnected from runtime code.


## 14. First implementation checkpoint — 2026-12-22

The first provider-neutral ledger slice has been added on the Draft PR branch.
It is intentionally not imported by `main.py` and does not perform provider
requests.

### Decisions made for the first schema

- **Evidence retention:** operation rows have no cascading foreign key to
  `grox_orders`; deleting/archiving an order must not silently erase provider
  evidence. Operation-row deletion is blocked by a database trigger. Retention
  requires a separately reviewed archival/retention procedure.
- **Attempt history:** each authorized submission gets an append-only
  `grox_order_operation_attempts` row. The main operation row keeps the
  current attempt count and most recent submission timestamp.
- **Provider allowlist:** `github`, `render`, and `discord`; operation kind
  remains a non-empty provider-specific string pending a reviewed stable
  catalog.
- **Identity:** provider identity is JSON object data, paired with a required
  versioned fingerprint. The caller must compute the canonical fingerprint;
  the ledger stores and compares it exactly and never stores credentials.
- **No privilege or runtime changes:** the migration is a standalone SQL file
  exercised by disposable PostgreSQL CI only. No Neon migration or grants
  were applied.

### Implemented transaction helpers

`order_operation_ledger.py` currently provides:
- `ensure_operation_planned`: lock parent order first, validate the exact
  live lease, insert or compare immutable identity under the unique logical key.
- `authorize_operation_submission`: under the same lock order, transition
  PLANNED to SUBMISSION_POSSIBLE, increment the attempt and append its history
  row in the same transaction.
- `record_operation_observation`: record CONFIRMED, OUTCOME_UNKNOWN, or
  REJECTED_NO_EFFECT under the current live generation and expected-state CAS.

Typed outcomes and errors distinguish creation, existing identity, lease
loss, identity conflict, and invalid state. The returned submission
authorization is local control flow only; it is not a provider idempotency
key or remote fence.

### Remaining gates

The first CI run must validate the migration and helpers against disposable
PostgreSQL. More tests are still required for stale mutation, retry semantics,
immutable confirmed evidence, concurrent insert/deadlock behavior, and the
late-sender A/B provider barrier using these production helpers. Provider
recovery policy must also prove a safe idempotency/uniqueness/quiescence
guarantee before any retry is allowed.

Do not integrate these helpers into `main.py`, add production calls, run a
Neon migration, change Render, or merge the Draft PR based on this slice alone.


### Follow-up hardening — append-only observations and database transition graph

The implementation now also includes `grox_order_operation_observations`.
Each provider observation is inserted in the same transaction as the state
transition, so a sequence such as SUBMISSION_POSSIBLE -> OUTCOME_UNKNOWN ->
CONFIRMED retains both evidence records instead of overwriting the first one.
Observation rows and attempt rows reject UPDATE/DELETE.

The PostgreSQL update trigger now enforces the allowed state-transition graph,
monotonic owner generation, and attempt-count rules at the database boundary.
Only PLANNED -> SUBMISSION_POSSIBLE may increment the attempt count and set
the submission timestamp. Invalid direct transitions are rejected even if a
caller bypasses the Python helper.

At commit `8f864b3`, the disposable PostgreSQL suite passed **22 tests**,
including the two-worker late-sender barrier: A's provider request remains
accepted but delayed, B takes over and gets a negative lookup, B is denied a
second submission authorization, then B reconciles and confirms the single
resource after A resumes. The test also verifies that A's stale generation
cannot record an observation. A further pass added explicit database tests
for invalid state transitions and malformed submission authorization; CI for
that latest test/schema head is being checked separately.


### Final verification checkpoint — code head `1153942` (2026-12-22)

The corrected schema and helper implementation passed both GitHub Actions
events (`push` and `pull_request`) on the same code head:

- PostgreSQL 16 integration: **22/22 tests passed**.
- Python syntax and full module compilation: Python 3.12 and 3.14 passed.
- Generated-project validation: Python 3.12 and 3.14 passed.

The 22 PostgreSQL tests include the two-worker late-sender barrier, concurrent
same-key insertion, stale-generation rejection, append-only observation
history, confirmed-row immutability, and database-enforced transition/attempt
rules. Expected negative assertions deliberately emit PostgreSQL exception
messages in the logs; the test suite itself completed with `OK`.

This verifies the isolated ledger foundation only. It does not validate
provider-specific retry safety, live `main.py` integration, startup/drain
barriers, Neon migration, Render deployment, or production behavior. The
Draft PR remains unmerged and the runtime adoption gate remains closed.


### Retry gate hardening — 2026-12-22

A review found that the SQL transition trigger allowed
`REJECTED_NO_EFFECT -> PLANNED` even though no production retry helper or
sender-quiescence proof exists yet. That edge has been removed. For now,
`REJECTED_NO_EFFECT` is terminal in the database, just like an unresolved
operation is non-dispatchable. This is intentionally more restrictive than
the eventual design.

A new PostgreSQL regression test records a definitive-looking provider
rejection while explicitly marking the sender as not quiesced, then attempts
a direct reset to PLANNED. The database must reject the reset and preserve
state and attempt count. A future retry feature must add an explicit,
provider-specific, audited quiescence/idempotency gate and a narrow SQL
transition helper together; it must not re-open this edge as a general UPDATE.


### Attempt-history transaction hardening — 2026-12-22

Submission attempt history is now created by a PostgreSQL AFTER UPDATE trigger
on the sole allowed `PLANNED -> SUBMISSION_POSSIBLE` transition. This removes
the possibility that the Python helper updates the operation but forgets to
append its attempt row: both effects are part of the same database transaction.
The Python helper no longer issues a separate INSERT.

The same-state update guard now also prevents changing
`last_owner_generation` without a state transition. Regression tests verify
that attempt rows cannot be updated/deleted and that a caller cannot silently
advance the operation generation while leaving its state unchanged.


### Verification checkpoint — retry and attempt-history hardening (2026-12-22)

Code head `8c8521a` passed both `push` and `pull_request` CI events:
**10/10 jobs succeeded** (PostgreSQL integration, Python syntax/module
compilation on 3.12 and 3.14, generated-project validation on 3.12 and 3.14).
The real PostgreSQL suite completed **24/24 tests**. New coverage proves:
- `REJECTED_NO_EFFECT -> PLANNED` is rejected until a real quiescence/retry
  gate is implemented;
- attempt history is created by the database transition trigger;
- operation state and attempt history roll back together when an outer
  transaction aborts;
- attempt rows cannot be updated/deleted; and
- owner generation cannot be advanced by a same-state update.

A fresh runtime adoption audit against `main.py` snapshot
`612110e` confirms the new ledger is still not imported. The worker has
**27** `await save_order(order)` call sites and **3** direct
`UPDATE grox_orders` statements. The latter include startup interruption,
Render recovery persistence, and completion after recovery verification.
The live Render path still persists deterministic GitHub identity before
publication and reserves the Discord token around the Render create, but
those boundaries are not yet represented by operation-ledger records.

This checkpoint validates only the isolated persistence foundation. It does
not authorize live worker integration, Neon migration, Render mutation, or
merging the Draft PR.


### Current implementation test-scope correction — 2026-12-26

The existing PostgreSQL late-sender regression test exercises the production
lease and operation-ledger transaction helpers with two database connections
and a deterministic fake provider. Its delayed sender is a test-local coroutine;
it does not execute the live GitHub/Render/Discord dispatch or recovery code in
`main.py`. It proves the persistence-level fencing and retry-denial invariant,
not provider-adapter/runtime integration. The production dispatch/recovery
contract in section 13 remains an adoption requirement and is not yet satisfied.


## 15. GitHub publication adapter review — 2026-12-26

The current `github_atomic_publish.publish_files_atomically()` path was
re-read together with its caller in `main.py` and the adapter tests.

### Observed request sequence

1. Read the target branch ref (or the configured base branch when creating a
   new per-project branch).
2. Read the base commit and tree.
3. POST the complete Git tree.
4. POST the commit whose parent is the captured base commit.
5. PATCH the existing branch ref with `force: false`, or POST a new branch
   ref pointing at the complete commit.
6. After a successful ref-write response, read the exact branch ref and
   require the exact new commit SHA before returning success. For an ordinary
   exception during step 5, perform the same read-back and accept success only
   when it points at the exact new commit SHA. A mismatch or failed read-back
   remains unresolved. Cancellation still propagates without a sender-local
   read-back, leaving reconciliation to a successor.

Tree and commit creation can leave unreachable Git objects if publication
never reaches the ref update. They do not by themselves make the project
visible at the branch. The operation intent must nevertheless be durable
before provider writes begin; the submission authorization must be committed
before the first provider write that belongs to the logical publication.

### Fencing limitations

- The caller's `GITHUB_WRITE_LOCK` is an in-process asyncio lock. It does not
  serialize two Render instances or fence a paused sender after lease expiry.
- Existing-branch PATCH uses `force: false`; its request does not carry an
  expected-old-SHA compare-and-swap token. GitHub's non-fast-forward rejection
  is useful conflict protection, but it is not the PostgreSQL lease generation
  and is not a remote fencing token.
- Creating a new deterministic per-project branch gives a useful provider
  uniqueness boundary: a second create cannot silently create a second ref
  with the same name. The conflict must still be reconciled against the exact
  expected commit and request fingerprint; a conflict is not automatically
  proof that this attempt succeeded.
- `asyncio.CancelledError` propagates through the final ref write or the
  subsequent successful-response read-back. The adapter tests cover both
  cancellation boundaries. A successor must perform reconciliation under its
  own live lease; cancellation must not be translated into
  `REJECTED_NO_EFFECT`.
- Ordinary timeout/HTTP exceptions during the ref write trigger one immediate
  read-back. A successful ref-write response is also followed by read-back.
  If either read-back cannot establish the exact expected SHA, the operation
  remains unresolved. A negative or mismatching read-back is not permission
  for a successor to submit again while the old sender may still complete.
- PR #308 ports the successful-response read-back and its four tests onto the
  feature-branch CI chain. PR #304 contains the corresponding clean port on
  the direct PR #302 base. These are alternate integration routes for the
  same behavior; do not merge both ports independently. PR #308 is still
  Draft and its CI was queued at the last checkpoint.

### Required first-integration sequence

1. Persist a deterministic PLANNED operation before the tree/commit provider
   writes. Its immutable identity must include repository, target branch,
   captured base commit, canonical file-manifest/content digest, commit
   message policy/version, and fingerprint version.
2. Commit SUBMISSION_POSSIBLE and the attempt record before the first GitHub
   POST. This conservatively treats a crash during tree/commit creation as an
   ambiguous attempt even if the branch was never advanced.
3. Keep the provider call boundary and the final ref mutation inside one
   explicitly tracked sender lifecycle. A successor may inspect the exact
   branch/commit but must not submit again based only on absence.
4. Record CONFIRMED only after exact branch-head and commit-content
   verification. Record OUTCOME_UNKNOWN for cancellation, timeout, or
   inconclusive reconciliation; do not infer no effect from local exceptions.
5. Before any retry, require a proven old-sender drain/quiescence barrier or a
   separately reviewed GitHub-specific uniqueness/idempotency guarantee.
   The current process-local lock and `force: false` do not satisfy that gate.

The existing adapter tests cover timeout/read-back and cancellation propagation,
but they do not yet exercise the production Ledger dispatch/recovery lifecycle
with two real lease owners. This review therefore does not authorize wiring the
adapter into `main.py`, changing SQL, or deploying.


## 16. Runtime adoption blockers after helper review — 2026-12-26

The current PR #302 head was re-read after the lease-finalization and startup
hardening changes. This section supersedes earlier audit statements that
described those two protections as absent.

### Protections now present in PR #302

- `finalize_order_lease()` locks the live parent order under the exact owner
  and generation, requires READ COMMITTED isolation, then checks for
  `SUBMISSION_POSSIBLE` and `OUTCOME_UNKNOWN` operations before terminal CAS.
- `OrderLeaseContext.finalize()` maps the unresolved-operation exception to
  `OrderFinalizationBlocked`; the worker/runtime distinguishes that from lease
  loss and suppresses unsafe terminal notifications.
- Startup checks for all three ledger tables, seven required enabled triggers
  and their expected functions, plus the SELECT/INSERT/UPDATE privileges used
  by the runtime ledger helpers.
- Startup recovery does not mark expired orders INTERRUPTED while unresolved
  provider operations exist.
- PostgreSQL tests cover unresolved-finalization blocking and both relevant
  parent-row lock orderings. Runtime-wiring tests cover startup checks,
  recovery filtering, and notification suppression.

These protections are implemented in code and tests in this branch; this does
not mean the owner-run migration has been applied to Production or that CI has
passed.

### Remaining adoption blockers confirmed at this head

1. **No production Ledger dispatch adapter:** `main.py` still does not call
   `ensure_operation_planned()`, `authorize_operation_submission()`, or
   `record_operation_observation()` around real GitHub, Render, or Discord
   side effects.
2. **No sender lifecycle/quiescence barrier:** a successor cannot prove that a
   superseded provider sender has drained and can no longer resume after a
   negative lookup. The process-local `GITHUB_WRITE_LOCK` is not a
   cross-instance barrier.
3. **No production end-to-end sender test:** the two-connection late-sender
   regression exercises real lease/Ledger helpers but a test-local delayed
   provider coroutine, not the actual production dispatch and recovery path.
4. **No bounded evidence/identity contract:** `_identity_json()` validates
   JSON shape/serializability but has no maximum encoded size or provider
   allowlist/redaction policy. Provider responses must not be copied wholesale
   into durable evidence.
5. **Startup schema verification is partial:** it checks table existence,
   trigger names/function wiring/enabled state, and selected table privileges,
   but does not validate every required CHECK constraint, index definition,
   or a versioned schema fingerprint.
6. **Successful GitHub ref read-back is a separate dependent change:** PR
   #304 contains a clean port directly onto PR #302; PR #308 contains the same
   behavior on the PR #305 → #306 → #307 feature chain. These are alternate
   integration routes, not two independent fixes to merge. PR #308 CI was
   queued at the last checkpoint; neither route should be treated as
   CI-verified until its checks complete.

### Required next implementation order

A safe adoption sequence remains:

A. Define a narrow provider-neutral dispatch/recovery contract and a
   production-owned sender lifecycle/quiescence mechanism that remains valid
   across lease takeover and process shutdown.

B. Complete the schema contract: versioned startup validation for required
   relations, constraints, indexes, trigger definitions/enabled state, and
   runtime-role privileges. Keep owner-run migrations separate from runtime
   startup.

C. Define bounded provider-specific identity/evidence schemas, strict size
   limits, and redaction before any provider response is persisted. PR #306
   adds a versioned canonical GitHub publish fingerprint primitive, but it is
   not yet called by the runtime or persisted in the Ledger.

D. Implement the GitHub logical operation around the complete atomic publisher:
   immutable repository/branch/base/file-manifest identity; persist PLANNED;
   commit SUBMISSION_POSSIBLE before the first provider POST; reconcile exact
   branch, commit, and file content; record CONFIRMED only with verifiable
   evidence; never retry an ambiguous operation before sender quiescence or a
   separately proven provider guarantee.

E. Test the actual production dispatch/recovery functions with two independently
   scheduled lease contexts, separate PostgreSQL connections, and one shared
   barrier-controlled fake provider. Cover cancellation after acceptance,
   stale owner, negative lookup while the old sender remains pending, and
   successor confirmation. Do not substitute helper-only simulations.

F. Select one read-back integration route: use PR #304 on the direct
   PR #302 base, or the equivalent PR #308 port after the PR #305 → #306 → #307
   chain. Do not merge both ports. Rerun the complete CI matrix on the chosen
   final ancestry.

G. Only after the GitHub lifecycle is proven, consider Render and Discord
   adapters independently.

The Ledger migration has not been applied to Production. No Neon schema,
Render service, environment, or deployment change is authorized by this
checkpoint.


## 17. Lease-context API and GitHub fingerprint primitives — 2026-12-26

Two small foundations are now proposed in dependent Draft pull requests:

- PR #305 adds OrderLeaseContext.plan_operation(), authorize_operation_submission(), and record_operation_observation(). These methods pass the context's exact order/owner/generation identity to the Ledger helpers, share the context write lock with active snapshots/finalization, and reject writes without an active heartbeat or after finalization begins.
- PR #306 adds github_publish_fingerprint(), a versioned SHA-256 digest over repository, target branch, project root, captured base commit, commit message, and the validated sorted file manifest including file contents. The digest does not expose file contents.

These are API and identity primitives only. Neither PR wires the production GitHub publisher to the Ledger. In particular, the current publisher still performs its initial provider reads and then submits tree/commit/ref writes without a durable operation authorization; main.py has no calls to the new context methods. There is still no production sender lifecycle/quiescence barrier, exact content reconciliation, bounded evidence contract, or two-lease production dispatch test.

Do not enable provider dispatch through these helpers until the complete operation state machine is implemented and tested against the actual publisher with separate lease contexts and a shared barrier-controlled fake provider. The two PRs are Draft and have not been merged; CI results must be checked before relying on them.

## 18. Lease-context Ledger API review — 2026-12-26

PR #305 adds a narrow OrderLeaseContext façade for the three persistence
transitions. The branch implementation was re-read together with its tests.

### Verified behavior in the PR #305 branch

- _run_ledger_operation() takes the same per-context _write_lock used by
  active snapshots and terminal finalization. This prevents those writes
  from being reordered within one context.
- Before acquiring a database connection, it rejects a finalized/finalizing
  context, a context without an active heartbeat, and a context whose
  heartbeat has reported lease loss.
- Each helper call receives the context's exact order_id, owner_id, and
  generation; the underlying PostgreSQL helper remains responsible for the
  authoritative live-lease/expiry check.
- plan_operation(), authorize_operation_submission(), and
  record_operation_observation() forward operation identity and transition
  arguments to the corresponding persistence helpers.
- PR #305 adds tests for exact fence/pool forwarding, shared-generation
  authorization and observation, heartbeat requirements, and rejection
  after finalization begins.

### What this API does not provide

- It is not a provider dispatch adapter and does not own any GitHub HTTP task.
- Its lock is local to one Python context; it cannot drain or fence a sender
  running in another Render process after lease takeover.
- It does not validate provider-specific evidence fields, redact responses,
  or impose encoded size limits. Those checks must occur before evidence is
  passed to record_operation_observation().
- It does not make an ambiguous provider request safe to retry. The sender
  lifecycle/quiescence requirement in section 6 remains unchanged.
- The PR #305 tests exercise the context façade with mocked persistence
  helpers; they do not prove the real GitHub dispatch/recovery path across
  two independently leased workers.

Therefore PR #305 is a useful context API primitive, not completion of Ledger
runtime adoption. The next safe implementation should introduce a production
dispatch boundary with explicit sender ownership/lifecycle and provider-specific
reconciliation, then test that boundary with two real lease contexts and
separate PostgreSQL connections. Do not infer cross-process quiescence from
_write_lock, heartbeat state, or a negative GitHub lookup.

## 19. GitHub dispatch evidence and retry gate — 2026-12-26

This section narrows the first provider adapter contract. It is a design
constraint, not a claim that runtime integration exists.

### Immutable planned identity

The logical operation key must be deterministic for one order and one target
project branch, for example github_publish:<target-branch>. The immutable
provider identity must bind:

- provider=github and operation_kind=publish_project;
- repository owner/name and exact target branch;
- whether the target branch is expected to exist, plus the captured base
  branch and base commit SHA;
- project root and commit-message policy/version (not a token or credential);
- fingerprint_version and the digest returned by
  github_publish_fingerprint() for the canonical sorted manifest.

Preflight branch/commit reads may happen before PLANNED because they are
read-only. The implementation must then use the exact captured base SHA when
building the commit; it must not silently re-read a different base and submit
a request whose payload no longer matches the persisted fingerprint.

### Bounded evidence allowlist

Never persist raw aiohttp responses, request/response headers, access tokens,
Discord bot tokens, generated environment files, or arbitrary exception text.
Evidence should be constructed from an explicit allowlist, serialized with
the same finite canonical JSON rules as identity, and rejected before the DB
write if it exceeds a small fixed byte budget (initial proposal: 8 KiB per
observation). The byte limit must be enforced in Python and by a matching SQL
constraint so alternate writers cannot bypass it.

Allowed CONFIRMED evidence fields for the first GitHub adapter:

- evidence_version;
- verification_kind (branch_head_and_commit_tree);
- repository and target_branch;
- expected_commit_sha and observed_commit_sha;
- observed_tree_sha and captured_base_commit_sha;
- request_fingerprint and fingerprint_version;
- manifest_file_count and verification_result (must be exact_match).

Keep timestamps in the database observation column. Do not copy complete
provider payloads into evidence. OUTCOME_UNKNOWN evidence should contain only
a bounded reason_code enum, the last completed request stage, and safe
provider request ID when present and length-validated. Do not store exception
messages, arbitrary URLs, or response bodies.

### Confirmation and retry semantics

CONFIRMED requires a read-back of the exact target ref, a commit read proving
the expected parent/base and tree, and a tree/manifest comparison proving
every expected path and blob content hash. A matching branch SHA alone is
necessary but the adapter contract should retain the manifest verification
so future code cannot accidentally weaken confirmation to a branch-name check.

OUTCOME_UNKNOWN is terminal for automatic submission attempts. A successor
may perform read-only reconciliation under its own live lease. A negative
lookup is not REJECTED_NO_EFFECT while an earlier sender/request may still
complete. Cancellation, timeout, connection reset, and ambiguous 5xx are
unknown outcomes, not proof of no effect.

Do not implement an automatic transition from REJECTED_NO_EFFECT back to
PLANNED. A retry requires either a provider-specific idempotency/uniqueness
guarantee proven for the exact operation identity, or an explicit barrier
that proves every prior sender is quiescent and every request has a definitive
no-effect outcome. Local task cancellation, a process-local asyncio lock,
lease expiry, and an empty current branch lookup do not satisfy that proof.

### Required production test matrix

The production dispatch function (not a test-only imitation) must be run
against two independent lease contexts and separate PostgreSQL connections.
A shared barrier-controlled fake GitHub provider must cover: pause before the
first POST; acceptance followed by response loss; cancellation during ref
write; cancellation during successful-response read-back; stale owner resume
after successor takeover; negative lookup while old sender is still pending;
successor read-only confirmation; fingerprint mismatch; truncated/missing
tree evidence; oversized evidence rejection; and proof that Render is never
called until GitHub confirmation and commit SHA persistence both succeed.

Until this matrix and CI pass on the final chosen PR ancestry, keep the
production publisher unwired from the Ledger and do not enable retries for
ambiguous GitHub operations.

## 20. Captured-base publish plan boundary — 2026-12-26

A follow-up source-to-source check found an additional prerequisite that must
be resolved before the Section 19 sequence can be implemented safely.

`github_publish_fingerprint()` accepts `base_commit_sha`, but
`publish_files_atomically()` currently performs its own branch-ref and base
commit reads internally. It does not accept a captured base SHA, and the
runtime caller cannot currently guarantee that the SHA used for the
fingerprint is the same SHA used as the new commit's parent. Computing a
fingerprint from a preliminary read and then calling the current publisher
would therefore leave a time-of-check/time-of-use gap and could persist an
operation identity for a different request than the provider actually
receives.

The first integration must split publication into two explicit phases:

1. `prepare_github_publish(...)` performs only read-only provider requests,
   validates the manifest, captures target-branch existence and the exact
   base branch/commit/tree identity, and returns an immutable prepared-plan
   value. It must not create Git objects or mutate refs.
2. The caller computes the canonical fingerprint from that prepared plan,
   persists PLANNED through the live `OrderLeaseContext`, and commits
   SUBMISSION_POSSIBLE before invoking the first provider POST.
3. `publish_prepared_github_plan(...)` accepts the prepared plan and uses
   only its captured base commit/tree; it must not silently repeat preflight
   reads or substitute a newer base. The final ref mutation and read-back
   remain within the tracked sender lifecycle.

The prepared plan should bind the repository, target branch, whether it
already existed, captured base branch/ref, base commit SHA, base tree SHA,
validated tree entries, root directory, commit message, and fingerprint
version. Treat it as immutable; recompute/validate the fingerprint from its
contents immediately before PLANNED is persisted. Keep credentials outside
the plan and its serialized identity.

### Runtime call-site confirmation

The current `main.py` publisher call site was re-read on the PR #302 base.
It still calls `publish_files_atomically()` directly under the process-local
`GITHUB_WRITE_LOCK`; it does not call `OrderLeaseContext.plan_operation()`,
`authorize_operation_submission()`, `record_operation_observation()`, or
`github_publish_fingerprint()`. The current path also clears
`order.project_commit_sha` before publication and persists the new SHA only
after the publisher returns. These snapshots are not substitutes for a
durable provider operation state machine.

No runtime source change is included in this checkpoint. Do not wire the
fingerprint helper directly around the existing publisher until the
captured-base prepare/submit split exists and its concurrency/cancellation
tests pass. This prevents a false sense of safety from recording a digest
that may not describe the exact provider request.

## 21. Captured-base preparation primitive — 2026-12-26

The GitHub adapter now exposes two explicit phases:

- `prepare_github_publish(...)` performs only GET requests, validates the manifest and branch, captures the exact base commit and tree, and returns a frozen `PreparedGitHubPublish`.
- `publish_prepared_github_plan(...)` verifies the frozen plan's fingerprint and manifest, then creates the tree and commit using only the captured base tree/commit. It does not repeat preflight reads or silently adopt a newer base.
- The plan fingerprint now binds repository, target branch, root, content manifest, commit message, captured base branch, base commit SHA, base tree SHA, and whether the target branch existed during preparation.
- The plan contains no credentials, headers, session, or token. File entries are immutable tuples; request payloads are reconstructed only at submission time.
- New branch preparation captures the configured base branch using read-only GETs. Existing branch preparation captures the target branch's current head and tree.
- The new adapter tests cover read-only preparation, immutable plan attributes, exact captured-base submission without preflight GETs, and new-branch base capture.

**Adoption remains intentionally incomplete.** `main.py` still calls the legacy `publish_files_atomically(...)` wrapper and does not invoke these prepared-plan functions or the OrderLeaseContext Ledger methods. The prepared publisher does not itself persist `PLANNED` or `SUBMISSION_POSSIBLE`; a future runtime caller must do so before its first POST. Its ref-write exception/cancellation path is deliberately not treated as proof of no effect; the durable successor/reconciler must own resolution. Do not wire this into production until sender lifecycle/quiescence and the two-owner reconciliation tests are implemented.

- A follow-up hardening pass validates captured tree SHA format and the relationship between base branch, target-branch existence, and fingerprint metadata before submission. The publisher rejects unknown fingerprint versions and inconsistent branch snapshots before any POST.
- Additional tests verify malformed captured-base metadata is rejected, a prepared ref-write cancellation propagates without retry or local read-back, and a mismatching final ref read-back is not reported as success. The `unittest.main()` entry point remains after all test classes so direct execution discovers the prepared-plan tests too.

- Fingerprint metadata now also rejects partial branch snapshots and inconsistent target/base relationships: an existing target must be its own captured base; a not-yet-created target must use a distinct base branch. This prevents a caller from constructing a digest that claims branch-existence state without the complete captured base identity.
- Regression tests cover a branch-existence flag without a base snapshot, an existing target paired with a different base branch, and a new target paired with itself as the base.

## 23. Prepared GitHub publication read-back evidence

The prepared GitHub publisher now treats a successful ref read-back as only
the first confirmation step. Before returning a confirmed publish result, it
also reads the created commit and its recursive tree:

- the commit must have exactly one parent, equal to the base commit captured
  during read-only preparation;
- the commit tree SHA must equal the tree SHA returned when the commit was
  created;
- the recursive tree response must be complete (not truncated);
- every generated manifest path must exist with the expected mode and blob
  type, and its Git blob SHA-1 must match the exact UTF-8 content in the
  immutable prepared plan.

A failed or incomplete read-back raises an error that requires Ledger
reconciliation. It does not retry the provider write or claim success.

A subsequent defensive pass also requires GitHub's `truncated` field to be
explicitly `false`; a missing flag is not accepted as proof of completeness.
Every recursive tree item must have a non-empty path, an allowed Git mode
(`100644`, `100755`, `040000`, `160000`, or `120000`), an allowed object type
(`blob`, `tree`, or `commit`), and a lowercase 40-character object SHA.
Duplicate paths and malformed entries fail closed rather than being silently
discarded or overwritten in the lookup map. Within the generated project root,
only manifest files and their required directory ancestors are accepted; an
extra unplanned descendant fails closed. Regression tests cover missing
completeness metadata, malformed response shapes, invalid mode/type/SHA values,
duplicate paths, and unexpected project files.

This verifies the generated files' exact content without downloading or
logging their contents. The check is scoped to the prepared publisher
primitive; `main.py` has not adopted that primitive or the Operation Ledger
dispatch protocol, and no production runtime behavior is changed by this PR.

## 24. Runtime call-site recheck after prepared-publisher hardening — 2026-12-26

A final source scan of the PR #312 head rechecked the live main.py call
site after the commit/tree read-back additions. The observed counts are:

- OrderLeaseContext.plan_operation(...): 0 calls in main.py;
- OrderLeaseContext.authorize_operation_submission(...): 0 calls;
- OrderLeaseContext.record_operation_observation(...): 0 calls;
- legacy publish_files_atomically(...): 1 call;
- publish_prepared_github_plan(...): 0 calls.

The prepared publisher and its verification helper exist in the adapter module,
but they are not the runtime path. Therefore no claim is made that GitHub
publication is protected by the durable Operation Ledger, that the sender
quiescence barrier exists, or that Render is gated by Ledger confirmation.
The remaining work is a production dispatch/recovery implementation and the
two-owner, barrier-controlled integration matrix in sections 16 and 19.

This is a source-level observation only. The latest PR #312 CI runs were still
queued at this checkpoint; no test pass is inferred from this scan.
