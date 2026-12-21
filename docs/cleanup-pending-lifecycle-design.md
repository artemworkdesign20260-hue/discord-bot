# Cleanup-pending lifecycle design and implementation status

## Purpose

The broker previously accepted a worker-supplied
`vm_cleanup_confirmed=True` flag as sufficient evidence for terminalization.
That unsafe path has been closed: workers can no longer write terminal states
or claim that provider cleanup has been independently verified.

The current implementation moves claimed jobs into nonterminal
`CLEANUP_PENDING`, retains their quota, and records an outcome candidate.
This is only a partial safety boundary. Draft migrations provide a durable
provider-resource registry, append-only provider observations, supervisor
cleanup leases, termination intent, and role-restricted procedures. A
restricted Provisioner database client and durable provisioning
intent/lease/retry procedures also exist on unmerged feature branches. These
are database foundations, not running provider or supervisor services. There
is still no supervisor finalization procedure, so this document is both a
design and an implementation-status record—not a deployment claim.

## State model

The nonterminal `CLEANUP_PENDING` state is implemented in the broker protocol
and draft migration. It counts as active for tenant and global admission
quotas and is not claimable by ordinary execution workers.

The worker submits an immutable non-PASS outcome candidate when execution
ends: `FAIL`, `CANNOT_VERIFY`, `INFRA_ERROR`, `TIMEOUT`, or
`CANCELLED`. The current worker transition explicitly rejects `PASS` as a
cleanup candidate; a successful PASS lifecycle is not implemented by this
handoff path and must not be implied by this design.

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

Do not deploy the current broker cancellation/cleanup path. The worker-facing
protocol now rejects terminal transitions from execution workers, and the
draft migration denies direct table privileges to the shared worker and
supervisor group roles. However, the feature branches do not yet contain a privileged, narrowly
scoped supervisor finalization API. The durable provider evidence schema and
supervisor-only procedures exist as unmerged database foundations, but there
is no provider adapter or running cleanup supervisor. The current broker
therefore cannot safely complete the cleanup lifecycle. This remains a
deployment blocker. The provider-neutral contract in
`sandbox_provider_cleanup.py` is only a starting interface; no real provider
adapter, scheduler, or supervisor process exists yet.

## Current implementation security gap: tenant isolation is not yet enforced

The current draft migration creates shared `NOLOGIN` worker and supervisor
group roles, but now revokes all direct table privileges from both roles.
This is intentionally fail-closed: neither role can currently operate the
broker directly. The migration includes one narrowly scoped SECURITY DEFINER
read procedure that derives tenant identity from session_user; it is a proof
of the trust boundary, not a complete broker API. The Python store still uses
direct table queries and there are no scoped create, list, claim, heartbeat,
or transition procedures, so assigning the worker group role to an application
login would still make the service unusable. Do not restore broad table grants
as a workaround.

Do not describe the current worker role as tenant-isolated and do not grant
application worker credentials membership in this role in a multi-tenant
deployment.

A safe implementation requires a trusted identity-to-tenant binding at the
database boundary. A candidate design is distinct database login principals
mapped to immutable tenant IDs, combined with narrowly scoped
`SECURITY DEFINER` procedures that derive tenant identity from
`session_user` and do not accept a caller-selected tenant as authority.
A freely settable custom PostgreSQL GUC is not sufficient: a role with
arbitrary SQL access can set it to another tenant. RLS policies must derive
tenant identity from a trusted principal. Procedure ownership, fixed
`search_path`, execute grants, and prevention of role escalation must be
tested before use.

Required verification before enabling multi-tenant worker access:
- worker principal A cannot SELECT, INSERT, UPDATE, or DELETE tenant B rows;
- changing query parameters or session settings cannot change the bound
  tenant;
- connection-pool reuse cannot leak a prior tenant context;
- supervisor access is separately authenticated and narrowly scoped;
- tests run using the actual least-privilege roles, not the migration owner.

This remains an explicit deployment blocker. The principal-bound read
prototype is not a complete implementation of the trusted principal model;
no speculative RLS policy is added.

## Partial tenant-principal API prototype (not production-ready)

The migration now includes a first, deliberately narrow proof of the trust
boundary:

- `sandbox_broker_tenant_principals` maps an authenticated PostgreSQL login
  role name to one immutable tenant ID. Only the database administrator may
  provision this mapping.
- `sandbox_broker_get_own_job(job_id)` accepts no tenant ID. It derives the
  tenant from PostgreSQL `session_user`, then returns only a matching row.
- Both `sandbox_broker_get_own_job(job_id)` and
  `sandbox_broker_accept_own_job(record)` are `SECURITY DEFINER` procedures
  owned by a dedicated `NOLOGIN` `sandbox_broker_api_owner` role. That owner
  has only the SELECT/INSERT table privileges needed for these procedures.
  Their search paths are restricted, object references are schema qualified,
  and public execution is revoked.
- The worker group receives EXECUTE only on the tenant-scoped read
  function. A separate `sandbox_broker_api` NOLOGIN group receives EXECUTE
  only on the admission function; execution workers cannot submit arbitrary
  records. Neither group receives direct broker table privileges. The
  supervisor group has no direct table access and no finalization API yet.
  The admission function enforces principal-to-tenant binding, idempotency,
  nonce uniqueness through the database constraint, and the configured
  global/tenant active-job quotas.

The PostgreSQL integration tests provision login principals mapped to
different tenants. They check that a worker principal can read its own job
but gets no row for another tenant's job, while an admission principal can
create idempotently only for its mapped tenant. They also change a
caller-settable `app.tenant_id` value and verify that the read result remains
bound to `session_user`; verify that worker and admission roles cannot
directly access broker tables; verify that workers cannot execute the
admission procedure; and verify the fixed-search-path SECURITY DEFINER
ownership and grants.

Important limitations:
- These are still narrow SQL prototypes; they do not yet replace the direct
  SQL statements in `PostgresBrokerStore`. The Python store is not compatible
  with these restricted application permissions yet.
- There is no tenant-scoped list, claim, heartbeat, cancellation, or
  transition procedure. Cross-tenant dispatch needs a separate tightly
  constrained dispatcher identity and API.
- Request signature verification and full protocol validation still happen
  before the admission procedure in the broker service. The SQL function
  checks record shape, tenant binding, allowed versions/profile, bounded
  identifiers/digests, and quotas; it is not a replacement for the signed
  request verifier.
- Provisioning and rotation of per-tenant PostgreSQL login credentials,
  pool isolation, and connection lifecycle are not implemented.
- The test and migration must pass CI before this primitive is considered
  verified. Even after CI passes, it is not sufficient for production use.

## Atomic supervisor finalization contract (design only; not implemented)

The finalizer is a security-critical database transaction, not a convenience
method on the supervisor client. It must be implemented only after the
provider adapter contract, freshness policy, and outcome-candidate provenance
are fixed. No procedure, migration, quota release, or production behavior is
introduced by this design section.

### Preconditions and authority

1. The caller must be authenticated as the dedicated cleanup-supervisor
   database principal. A SECURITY DEFINER owner role is not itself proof of
   caller authority: the procedure must validate the original
   `session_user` membership in the supervisor role, as the existing
   supervisor evidence procedures do.
2. Require the exact `job_id`, `resource_key`, supervisor ID, one-time
   lease-token hash, expected cleanup revision, and expected resource
   revision. Never accept provider/account/resource identity from the caller
   as authoritative; load it from the durable resource registry.
3. Reject unless the job is still `CLEANUP_PENDING`, has a non-null
   allowlisted `outcome_candidate`, and the cleanup lease owner/token/revision
   match and both lease expiry and fixed deadline are later than
   `clock_timestamp()`.
4. The candidate must be immutable after handoff. The final state is copied
   from the database candidate, never supplied by the supervisor request.
   The current schema constrains non-null `outcome_candidate` to jobs whose
   state is `CLEANUP_PENDING`; therefore finalization cannot preserve that
   column unchanged after moving the job to a terminal state. Before coding,
   add a separately constrained immutable terminal-outcome/audit field or
   append-only finalization record, copy the candidate there atomically, and
   clear `outcome_candidate` in the same transaction. Do not silently drop
   the candidate or weaken the existing constraint.
5. The resource must belong to that exact job and still be in
   `TERMINATION_REQUESTED`; a merely registered `ACTIVE` or `UNKNOWN`
   resource is not eligible for finalization. Lock rows in one global order:
   job first, then resource. Observation recording, termination intent, and
   resource lookup must preserve this order to avoid deadlocks.

### Evidence selection and validation

1. Read the latest observation for the exact resource identity, ordered by
   `received_at DESC, observation_id DESC`. The observation table is
   append-only; the stable ID tie-break avoids ambiguous ordering when two
   observations share a timestamp.
2. Require `authoritative = TRUE`, status exactly `TERMINATED` or
   `ABSENT`, exact provider/account/resource identity through the resource
   foreign-key binding, and the expected adapter and verification-policy
   versions.
3. Enforce a documented maximum age using database receive time and a
   documented provider clock-skew bound using `observed_at`. Reject future
   timestamps outside the skew bound. Do not invent a universal duration:
   freshness and skew limits must be versioned, provider-specific policy
   inputs selected by trusted server configuration, not caller arguments.
4. The selected row must be the newest observation, not merely the newest
   terminal observation. A newer `RUNNING`, `STOPPING`, `UNKNOWN`, or
   `ERROR` observation invalidates an older terminal observation.
5. The current observation procedure accepts `p_authoritative`,
   `response_digest`, adapter version, and policy version as caller arguments.
   Its supervisor-role check proves which database principal may append an
   observation; it does not prove that the provider response was authentic or
   that the Boolean is true. Therefore the supervisor runtime must call a
   separately reviewed adapter verifier which authenticates the provider
   response, binds it to the exact provider/account/resource, validates the
   provider request/response relationship, and enforces the versioned
   verification policy before it may submit `authoritative = TRUE`. The
   adapter must document its consistency model. Persisted adapter/policy
   versions and response digest aid audit but do not alone authenticate
   provider evidence.
6. If any check fails, return a non-final result or raise a controlled
   error; do not alter job state, resource terminal state, lease, or quota.
   Unknown, stale, contradictory, mismatched, or unverifiable evidence fails
   closed and leaves `CLEANUP_PENDING`.

### Atomic commit

After all preconditions pass, within the same transaction and while holding
the job and resource row locks:

1. Recheck the live supervisor lease and expected revisions with
   `clock_timestamp()` immediately before writes.
2. Change the resource lifecycle to `TERMINATED_CONFIRMED` for a terminal
   `TERMINATED` observation or `ABSENT_CONFIRMED` for an authoritative
   `ABSENT` observation; increment its revision and set verification time
   from database time. Do not overwrite a newer revision.
3. Change the job state to the stored outcome candidate, increment the job
   revision, and update the mirrored `record` JSON fields in the same
   statement. The existing row constraint requires `record.state` and
   `record.revision` to match their columns.
4. Copy the candidate into the new immutable terminal-outcome/audit field
   introduced by the prerequisite schema change, then clear
   `outcome_candidate` to satisfy the existing CHECK constraint. Clear
   cleanup lease owner, token hash, expiry, and deadline in the same update.
5. Rely on the existing admission accounting, which counts
   `CLEANUP_PENDING` as active and terminal states as inactive, so moving the
   job out of pending releases the quota exactly once. Do not decrement a
   separate counter unless a separately locked, reconciled counter design is
   introduced and tested.
6. Commit all resource, job, lease, and quota-visible changes together. Any
   exception rolls back all of them. A repeated call must not change an
   already-terminal job; terminal-state immutability remains enforced.

### Concurrency and recovery tests required before implementation

- Two supervisors race to finalize the same job: exactly one succeeds; the
  other sees stale lease/revision or terminal state and cannot release quota
  twice.
- A supervisor lease expires while waiting on row locks: the final clock
  check rejects the write.
- A newer nonterminal observation arrives before the finalizer locks the job:
  it is selected and blocks finalization. If it arrives after the finalizer
  obtains the job lock, observation recording waits and is ordered after the
  atomic commit; a subsequent contradictory observation must trigger
  reconciliation/incident handling, not silently rewrite terminal state.
- Resource revision changes, provider identity mismatches, missing evidence,
  non-authoritative observations, stale/future timestamps, invalid policy
  versions, and all nonterminal statuses fail closed with no quota release.
- Crash before commit rolls back every database mutation. Crash after commit
  is safe to retry and returns already-finalized without a second release.
- Worker, API, and Provisioner principals cannot execute the finalizer or
  mutate evidence/resource/job tables directly. Only the authenticated
  supervisor procedure can perform the transition.
- Tenant/global admission tests prove a pending job consumes quota and a
  successfully finalized job stops consuming it, including concurrent
  admission races.
- Tests use real disposable PostgreSQL and actual least-privilege login
  principals, not only mocked pools or the migration owner.

### Explicit implementation blockers

- No production provider adapter or authenticated provider observation
  verifier is selected or running. The current SQL procedure accepts the
  authoritative flag and digest as supervisor-supplied values; it does not
  independently authenticate provider evidence.
- No supervisor runtime invokes the existing cleanup lease/evidence APIs.
- The current worker transition accepts only non-PASS cleanup candidates;
  there is no verified successful-PASS terminal path in this handoff.
- The current CHECK constraint permits a non-null `outcome_candidate` only
  while state is `CLEANUP_PENDING`; a dedicated immutable terminal outcome
  or finalization-audit schema must be added before implementation.
- The broker job's candidate provenance and mirrored JSON update contract
  need to be exercised end-to-end before a finalizer can be safely written.
- The current worker runtime and direct-SQL store are not yet replaced by the
  restricted role-specific database clients; the broader tenant isolation
  gap documented above remains.
- Therefore this contract is a reviewable design, not proof of completed
  cleanup, safe quota release, or production readiness.
