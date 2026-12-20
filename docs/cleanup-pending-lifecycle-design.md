# Cleanup-pending lifecycle design (not yet implemented)

## Purpose

The broker currently treats a worker-supplied `vm_cleanup_confirmed=True`
flag as sufficient evidence for a claimed job to enter a terminal state. Since
terminal states are excluded from active-job quota counts, that worker
attestation currently releases quota. This is not independent proof that the
provider-side VM/resource is gone.

This document specifies the required next lifecycle. It is a design boundary,
not an implementation or deployment claim.

## State model

Add a nonterminal `CLEANUP_PENDING` state. It must count as active for both
tenant and global admission quotas and must never be claimable by ordinary
execution workers.

The worker submits an immutable outcome candidate when execution ends:
- `PASS` candidate only after the signed report has passed verification;
- `FAIL`, `CANNOT_VERIFY`, `INFRA_ERROR`, `TIMEOUT`, or `CANCELLED`
  candidates according to the observed execution result.

The candidate is not the final job state. It is stored with the durable
provider resource identity and a revision/CAS check while the job moves to
`CLEANUP_PENDING`. A worker boolean is not cleanup evidence.

A separate cleanup supervisor claims pending cleanup with its own lease. It
calls the configured provider adapter using the exact provider, account
scope, resource ID, and stable idempotency key. The supervisor must request
termination and independently query provider state. Provider errors,
timeouts, stale observations, mismatched identity, `STOPPING`, `RUNNING`,
or `UNKNOWN` leave the job in `CLEANUP_PENDING`; the quota remains occupied.

Only an authorized supervisor path may finalize the job after a fresh,
authoritative provider observation confirms the exact resource is
`TERMINATED` or authoritatively `ABSENT`. The final state is the stored
outcome candidate. Finalization, cleanup-evidence persistence, lease clearing,
and quota release must occur atomically in one database transaction.

## Trust boundaries

- Execution workers may create an outcome candidate and request cleanup; they
  may not write terminal state or provider-cleanup evidence.
- Cleanup supervisor credentials must be distinct from worker credentials.
- Database permissions must enforce this separation, not merely Python method
  names or a boolean argument. Prefer a narrowly scoped stored procedure or
  dedicated DB role that can finalize only a cleanup-pending row after
  validating a provider-observation record.
- Provider credentials must be scoped to a dedicated sandbox account/project.
- Provider observations must be bound to the exact job, provider, account
  scope, resource ID, status, and observation time.
- The supervisor must reject stale/future observations and must not interpret
  an ambiguous API response as proof.
- No provider secrets or raw credentials belong in job records or logs.

## Resource lifecycle and crash recovery

Before an external resource can be created, persist a provisioning intent with
a stable idempotency key. If the create call times out, reconcile that same
intent with the provider before retrying; never blindly create a second VM.
Persist the provider resource identity as soon as it is known and before
untrusted execution begins.

If a worker crashes or exhausts attempts, the job remains active. A supervisor
must reconcile the durable provisioning intent/resource identity, request
cleanup if a resource exists, and verify provider state. If identity cannot be
resolved safely, quarantine the job and retain quota for operator action.

Supervisor retries must be idempotent. A supervisor crash after provider
termination but before DB finalization must be recoverable by querying provider
state again and then atomically finalizing. Duplicate confirmations must not
change an already-finalized job.

## Required invariants and tests

1. A claimed worker cannot write any terminal state, including `PASS`.
2. Moving to `CLEANUP_PENDING` does not release tenant or global quota.
3. `CLEANUP_PENDING` cannot be claimed by execution workers.
4. Only the cleanup-supervisor DB identity can finalize a pending job.
5. Provider failure, unknown status, stale status, future status, or wrong
   account/resource identity never releases quota.
6. A valid provider confirmation finalizes the stored candidate and releases
   quota exactly once in the same transaction.
7. A stale worker lease cannot change a pending job or its outcome candidate.
8. Cancellation before any claim/resource intent can still finish immediately.
9. Cancellation after claim becomes a pending cleanup candidate, not terminal.
10. Crashes before create, during ambiguous create, during termination, and
    after termination but before DB finalization all reconcile without leaking
    or duplicating resources.
11. Tenant/global quota admission races remain safe while cleanup is pending.
12. The migration must backfill or quarantine existing claimed jobs; it must
    not silently mark their cleanup as confirmed.

## Implementation gate

Do not deploy the current broker cancellation/cleanup path. The current
prototype still accepts worker attestation for terminal transitions and
releases quota on that basis. This design must be implemented with DB-level
authorization and PostgreSQL integration tests before that path is considered
safe. The provider-neutral contract in `sandbox_provider_cleanup.py` is only
a starting interface; no real provider adapter or supervisor exists yet.
