# Provider cleanup adapter contract

This is a provider-neutral interface contract, not a deployed cleanup service.
No provider SDK, credentials, account lookup, resource provisioning, persistent
resource registry, supervisor, or broker quota-release integration is included.

## Required identity

Every resource reference must carry all of:
- broker job ID;
- provider identifier;
- exact provider account/project scope;
- exact provider resource ID;
- deterministic idempotency key derived from the broker job/resource lifecycle.

The provider adapter must never perform an unscoped lookup or terminate a
resource based only on a user-supplied resource ID. The supervisor may read the
registered resource identity only while holding the matching live cleanup
lease; the lookup is fenced by supervisor ID, one-time token hash, and cleanup
revision, and checks the lease again after acquiring the resource lock.

## Required operation order

1. Request termination using the stable idempotency key. Repeated calls must
   be safe and target the same resource.
2. Independently query provider state in the exact account scope.
3. Accept cleanup only for an exact match of job, provider, account scope, and
   resource ID.
4. The pure helper may classify a fresh `TERMINATED` or `ABSENT` observation
   as confirmed only when its `authoritative` field is true. This is an
   adapter-supplied assertion for control-flow purposes only; it is not
   independently authenticated evidence and must never authorize quota
   release or terminal finalization. The current pure contract limits
   observation age to 30 seconds by default and rejects timestamps more than
   five seconds in the future.
5. Keep cleanup unconfirmed for `STOPPING`, `RUNNING`, `UNKNOWN`, `ERROR`,
   malformed data, identity mismatch, stale/future observations, provider
   exceptions, or timeouts. Retry/reconcile later; do not release quota.

Retry scheduling should use bounded exponential backoff with jitter. The pure
`cleanup_retry_delay_seconds` helper supplies a deterministic delay calculation
when the caller provides a jitter sample; it does not schedule work, persist
attempt counts, or replace a durable supervisor lease. The scheduler must
persist attempt state and use a trusted random source. The companion
`cleanup_retry_at_utc` helper converts the delay into an absolute UTC due time;
that timestamp is a scheduling hint, not proof that cleanup has completed.

A successful terminate API response is not proof of termination. A
TERMINATED or ABSENT result must come from a fresh provider read scoped to the
expected account. However, the current Python dataclass and helper cannot
prove that the adapter actually contacted the provider: any in-process caller
can construct `ProviderObservation(authoritative=True)`. Therefore
`request_and_verify_cleanup()` is a pure policy helper, not a security
boundary. Its `confirmed` result must not be treated as proof for quota release
or finalization. Cached or eventually consistent state must not be represented
as authoritative.

## Trust boundary and integration gate

The adapter is intended to run inside a separately authenticated verifier
service, with credentials restricted to the dedicated sandbox account and
minimum required operations. Merely running adapter code inside the
Supervisor process does not establish an independent trust boundary. The
current Supervisor-writable observation path accepts caller-supplied authority
metadata, so it is not safe evidence for finalization. A dedicated verifier
login and verifier-only database write function are required; see
`docs/provider-observation-verifier-boundary.md`.

The pure `sandbox_provider_cleanup.py` module defines and tests this contract.
Each provider operation (`terminate` and `get_status`) has its own bounded timeout
(default 30 seconds, configurable up to 300 seconds). A timeout is treated as an
unconfirmed provider error; the status lookup is not attempted after a termination
timeout. This bounds one cleanup attempt but does not replace durable retry and
reconciliation scheduling.
It is not currently connected to `PostgresBrokerStore`; therefore it does not
change terminal-state transitions or quota accounting. The existing worker
attestation limitation remains. Do not deploy the broker or claim independent
cleanup protection until persistent resource identity, supervisor-only
verification, a cleanup-pending lifecycle, and atomic quota release after
provider confirmation are implemented and integration-tested.

## Required provider-specific tests

A concrete adapter must test idempotent duplicate termination, wrong-account
scope, wrong resource ID, provider timeouts/rate limits/auth failures, stale
status, eventual consistency, resource already absent, ambiguous terminate
response, supervisor crash/restart, and reconciliation without duplicate
resource creation.


## Durable retry exhaustion policy

The supervisor cleanup-claim migration defaults each job to at most 10 cleanup
claims (the database allows an explicitly configured limit from 1 through 50).
A failed final permitted attempt releases its lease but marks
`cleanup_manual_review_required`. The job remains `CLEANUP_PENDING`, is no
longer eligible for automatic claims, and continues to occupy quota. If the
supervisor crashes during the final permitted attempt, the next claim call
marks the job for manual review after that lease expires, clears the expired
lease, and records `ATTEMPTS_EXHAUSTED` when no more specific error exists. This is
a quarantine for operator reconciliation, not a terminal state and not proof
that the provider resource has stopped. A manual-review action must be a
separately authorized, audited workflow; no manual override is implemented by
this policy.

## Cleanup lease heartbeats

A supervisor claim begins with a short renewable lease and a fixed 10-minute
per-attempt deadline. The supervisor may heartbeat only with the exact job,
supervisor ID, one-time token hash, and cleanup revision. Each heartbeat
extends the lease by at most 10–300 seconds and never beyond the fixed
deadline. It cannot revive an expired lease, change the fencing revision,
schedule a retry, or finalize a job. A crashed supervisor therefore becomes
reclaimable after the current lease expires, while a live attempt has bounded
time to complete provider reconciliation. The heartbeat is coordination only,
not evidence that a provider resource has terminated.

## Atomic finalization contract (implementation gate)

The broker schema currently counts `CLEANUP_PENDING` as active work in both
per-tenant and global admission limits. There is no separate quota-reservation
row to decrement: capacity becomes available only when the job leaves the
active-state set. Therefore provider confirmation and the job's terminal state
must be committed in one database transaction; a retry, lease release, or
resource-state update alone must never free capacity.

A future supervisor-only finalizer must perform one fenced transaction in this
order:

1. Lock the job row, then the exact registered resource row, using the same
   job-before-resource lock order as termination intent and observation writes.
2. Require `CLEANUP_PENDING`, a non-null allowed `outcome_candidate`, exact
   supervisor ID, one-time lease-token hash, cleanup revision, unexpired lease,
   and unexpired per-attempt deadline. Recheck wall-clock lease/deadline after
   waiting for the resource lock.
3. Require the registered resource identity to match the job, provider,
   account scope, and resource ID. Require the resource lifecycle to be
   `TERMINATION_REQUESTED` and its expected revision to match.
4. Select the most recently received observation for that exact identity
   (stable tie-break by observation ID). The newest observation itself must
   be authoritative, have status `TERMINATED` or `ABSENT`, and have an
   `observed_at` within the allowed freshness window and no more than five
   seconds in the future. A newer RUNNING, STOPPING, UNKNOWN, ERROR, or
   non-authoritative observation must block finalization; do not fall back to
   an older terminal observation.
5. In that same transaction, compare-and-swap the resource to
   `TERMINATED_CONFIRMED` or `ABSENT_CONFIRMED`, increment its revision, and
   update the job from `CLEANUP_PENDING` to exactly its recorded
   `outcome_candidate`. Clear `outcome_candidate` and cleanup lease fields;
   increment the job revision and update the matching `record.state` and
   `record.revision` JSON fields so the existing row consistency constraint
   remains satisfied.
6. Return success only if both row updates succeeded. A duplicate call,
   stale resource/job revision, expired lease, mismatched identity, or missing
   fresh evidence must make no state or quota change. The active-job count then
   decreases naturally because the job is terminal; no independent quota
   decrement is permitted.

The existing cleanup guard only recognizes the supervisor trust boundary; it
is not an evidence validator. The finalizer itself must enforce every check
above. Its SECURITY DEFINER owner, EXECUTE grants, fixed search path, trigger
identity check, and role-membership rules must be tested together. API and
worker principals must be unable to invoke it, update resource lifecycle state,
write observations, or make a job terminal. Tests must cover duplicate calls,
concurrent finalizers, stale leases/revisions, a newer contradictory
observation, malformed or stale timestamps, exact account/resource mismatch,
and quota occupancy before confirmation and release only after the atomic
terminal transition.

This section is a contract only. No finalizer, provider adapter, quota
release, migration application, or production behavior is added by this
specification.
