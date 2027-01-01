# Worker receipt binding contract

Status: design specification only. This document does not implement a Worker,
signature verifier, key registry, broker migration, provider adapter, or runtime.
The isolated QA entry point must remain fail-closed until all prerequisites below
are implemented and independently tested.

## Audit finding

The original broker job schema and claim API carry a job ID, tenant ID, artifact
digest, QA profile, attempt count, lease revision, and lease times. The worker
assignment slice adds `assigned_worker_id`, `assigned_attempt_count`,
`runner_image_digest`, and `worker_assigned_at`, plus a supervisor-only
`sandbox_broker_assign_worker` operation fenced by the live lease. The
`PostgresBrokerSupervisor.assign_worker` adapter validates the assignment
inputs and calls that operation. This is a separate post-claim step: claiming a
job does not itself assign or launch a worker, and the caller must not launch
anything unless the assignment call returns true. The assignment columns record
the current attempt, not a durable history of every past attempt.

The current terminal result still carries only job ID, status, artifact digest,
profile, and boolean claims. It omits tenant, attempt, worker identity, lease
revision, runner image identity, and receipt freshness/replay identity; the
result envelope is not yet cryptographically bound to the persisted assignment.

Consequently, a structurally valid result is not proof that the assigned worker
ran the exact attempt. A boolean such as `worker_isolation_confirmed` or
`cleanup_succeeded` is a claim, not evidence. The existing
`verify_isolated_qa_result` digest check must not be treated as authentication.

## Required execution identity

Before a worker is launched, the trusted Supervisor must obtain and persist an
immutable assignment containing:

- `job_id`, `tenant_id`, and `attempt_count`;
- a generated `worker_id` unique to this execution attempt;
- `lease_revision` and the server-side lease deadline;
- `artifact_sha256` and immutable `artifact_ref`;
- `qa_profile` and immutable runner image digest;
- provider/account scope and exact provider resource identity once created.

The broker database must bind the assignment atomically to the currently
RUNNING job and its live lease. Reassignment must increment the attempt and
create a new worker identity. A prior worker receipt must never authorize a
later attempt, even if the artifact digest is unchanged.

The worker must receive only the scoped assignment and artifact. It must not
receive broker database credentials, Discord tokens, Render credentials, KMS
credentials, or authority to publish. The Supervisor remains the only component
allowed to record an outcome.

## Worker execution receipt

The worker result envelope should contain exactly the following identity and
evidence fields (plus a versioned signature envelope):

- protocol version and unique receipt ID;
- job, tenant, attempt, worker, and lease revision;
- artifact digest, QA profile, and runner image digest;
- terminal status and individual test/health outcomes;
- execution start and finish timestamps in UTC;
- isolation profile identifier and runtime-reported isolation evidence;
- signing key ID and detached signature over canonical bytes.

Use an asymmetric signature scheme (Ed25519 is the proposed baseline) so the
Supervisor can verify with a trusted public key without giving the worker a
shared signing secret. Do not implement ad-hoc cryptography or use a public key
supplied by the receipt itself.

Canonicalization must be versioned and deterministic: UTF-8 JSON, sorted keys,
no insignificant whitespace, no duplicate keys, no floats, no NaN/Infinity,
and exact field allowlists. Reject unknown or missing fields, invalid Unicode,
non-canonical encodings, oversized receipts, malformed identifiers, and
timezone-naive timestamps. Verify the signature before trusting any claim.

## Supervisor acceptance rules

A receipt is eligible to become an outcome candidate only if all checks pass:

1. The signing key ID resolves through a trusted, active worker-key registry;
   key ownership is bound to the assigned worker and permitted runner profile.
2. The signature verifies over the canonical receipt bytes.
3. Job, tenant, attempt, worker, lease revision, artifact digest, QA profile,
   and runner image digest exactly match the persisted assignment.
4. The receipt belongs to the current live lease and is received before the
   job deadline; timestamps are bounded and internally ordered.
5. The receipt ID is consumed atomically and durably to prevent replay.
6. A PASS requires all mandatory checks and health checks to be true. Worker
   assertions alone do not prove provider cleanup or host isolation.
7. The Supervisor, not the worker, records the outcome using the existing
   lease-token and revision fencing.

Any mismatch, missing key, expired/revoked key, replay, timeout, malformed
receipt, or verifier outage must fail closed and must not create a PASSED
candidate.

## Cleanup is a separate trust domain

Worker completion and resource cleanup are separate events. The worker must
not self-attest successful deletion of its own runtime. The Supervisor must
request cleanup through a trusted provider adapter and verify authoritative
read-after-write absence for the exact provider, account scope, resource ID,
create operation, job, tenant, attempt, and artifact digest.

Persist a separately authenticated provider cleanup receipt. A boolean from
the worker, Supervisor, database caller, or an unauthenticated callback is not
cleanup evidence. If provider state is unknown, the job remains quarantined /
NEEDS_RECONCILIATION and cannot become PASSED. Preserve the existing
fail-closed SQL behavior until this evidence path is implemented end-to-end.

## Implementation gates

1. The first worker-assignment slice is implemented by
   `20270101k_sandbox_broker_worker_assignment.sql` and the fenced
   `assign_worker` adapter. Before launch integration, add durable assignment
   history and wire the supervisor lifecycle to call this operation; do not
   apply migrations to Grox production Neon.
2. Define the canonical receipt schema and bounded parser with adversarial
   tests for cross-tenant, cross-attempt, stale revision, wrong worker, wrong
   image, replay, duplicate JSON keys, malformed timestamps, and oversized input.
3. Implement a vetted Ed25519 verifier and trusted key registry adapter. Add
   key rotation/revocation and outage tests. Never trust a key embedded in a
   receipt.
4. Persist the verified receipt and its exact assignment binding atomically
   through narrowly scoped SECURITY DEFINER functions.
5. Implement provider cleanup receipts separately and bind them to the same
   immutable attempt/resource identity.
6. Wire a real isolated worker lifecycle with resource limits, network policy,
   process supervision, logs, cancellation, timeout enforcement, and verified
   destruction.
7. Only then enable the isolated runner adapter and publication path after
   independent integration tests. Keep `run_isolated_generated_project_qa`
   fail-closed before that gate.

## Explicit non-goals

This design does not claim that a Worker exists, that isolation is proven, that
any signature is currently verified, that cleanup can be automatically
confirmed, or that generated projects can safely be published. Broker migrations
remain for a separately provisioned broker database only.
