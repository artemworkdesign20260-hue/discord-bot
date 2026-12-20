# Sandbox broker persistence boundary

## What is included

- `sandbox_broker_auth.py` authenticates a bounded job request with Ed25519.
  The signature is domain-separated and binds the selected key ID.
- `sandbox_broker_protocol.py` validates request fields, time windows,
  fingerprints, and legal state transitions.
- `sandbox_broker_postgres.py` is an asyncpg-pool persistence adapter.
  It creates the job row, consumes its tenant-scoped nonce, and reserves the
  tenant-scoped idempotency key in one PostgreSQL transaction. It enforces
  a per-tenant active cap (default 3) and a global active cap (default 1000)
  under a fixed-order global-then-tenant advisory lock. Identical retries are
  resolved before quota checks and do not consume additional slots.
- `sandbox_broker_service.py` composes signature verification and durable
  acceptance. It requires an authenticated tenant identity from the caller,
  checks that the signing key is registered to that tenant and that the signed
  payload names that same tenant, then passes the validated request to
  `PostgresBrokerAdmissionClient` in `sandbox_broker_api.py`. That adapter calls
  only `sandbox_broker_accept_own_job`; the database derives tenant authority
  from `session_user`. The older `PostgresBrokerStore` remains a privileged
  direct-SQL test/development adapter and must not be used with restricted API
  or worker logins.
- Worker coordination in `sandbox_broker_postgres.py` atomically claims the
  oldest queued or expired active job with `FOR UPDATE SKIP LOCKED`, issues a
  random lease token (stores only its SHA-256 hash), tracks attempt count,
  supports heartbeats, and fences stale workers from state transitions.
  A configurable retry ceiling (default 3, bounded 1–10) prevents exhausted
  jobs from being claimed again, allowing later jobs to progress. Exhausted
  jobs remain active and visible through a tenant-scoped operator listing for
  explicit cleanup/reconciliation; the broker does not falsely mark them
  terminal while an orphan worker or VM may still exist. Their tenant quota
  remains occupied until reconciled.
  Expired active jobs retain their state and are offered for stage-specific
  idempotent recovery; the adapter never silently rewinds them.
- Cancellation is a durable request. An unclaimed `QUEUED` job is moved
  directly to `CANCELLED` under a row lock because no worker has received it.
  Once a worker has claimed a job, the broker sets the cancellation flag. The
  worker must stop or avoid starting execution and hand the job to
  `CLEANUP_PENDING`; this includes a claimed job that is still in `QUEUED`.
  Only a trusted supervisor may later record a terminal state after cleanup
  has been independently verified.
- `migrations/20261220_sandbox_broker_jobs.sql` defines the required table,
  uniqueness constraints, and record/column consistency checks.

## Acceptance semantics

1. Authenticate the transport principal and derive its tenant ID outside the
   request body (for example, from a verified mTLS client identity).
2. Construct `PostgresBrokerAdmissionClient` with a pool authenticated as the
   tenant's dedicated database login; map that login to exactly one tenant in
   `sandbox_broker_tenant_principals`.
3. Call `accept_signed_request(..., authenticated_tenant_id=...,
   store=admission_client)`.
4. The service verifies the Ed25519 envelope, checks the key-to-tenant
   registry, binds the payload tenant to the authenticated principal, then
   calls the restricted admission procedure. The database independently checks
   that the signed record's tenant matches `session_user`.
4. A new request returns `(record, True)`.
5. A retry with the same tenant, idempotency key, and fingerprint returns the
   original record with `created=False`; it does not enqueue a second job.
6. Reusing an idempotency key with a different fingerprint raises
   `BrokerIdempotencyConflict`.
7. Reusing a tenant-scoped nonce for another job, or colliding with an existing
   job ID, raises `BrokerReplayError`.
8. State transitions lock the row, validate the pure state machine, and update
   only the expected revision. A stale revision raises
   `BrokerRevisionConflict`.
9. Workers claim jobs using a short-lived lease; heartbeat extends it only
   while the token is current and unexpired, and never beyond the fixed
   per-attempt `lease_deadline_at` (default maximum runtime 3,600 seconds,
   configurable from 60 to 86,400). A replacement claim receives a new bounded
   deadline; an individual worker cannot keep one attempt alive indefinitely.
   The initial lease expiry is clamped to this deadline even when a caller asks
   for a longer heartbeat interval.
   Every worker transition checks
   tenant, worker, lease token, expiry, and revision. Reclaimed leases fence
   stale workers. The generic persistence transition API refuses to mutate any
   claimed job, including non-terminal transitions and calls carrying a
   caller-supplied cleanup boolean. It can only cancel a never-claimed queued
   job; every forward transition, and every transition on a claimed job, must
   use the lease-verified worker transition path.
10. Cancellation requests set a durable flag; workers observe it on heartbeat
   and must acknowledge it with a legal `CANCELLED` transition. Every terminal
   outcome (`PASS`, `FAIL`, `CANNOT_VERIFY`, `INFRA_ERROR`, `TIMEOUT`, or a
   post-claim `CANCELLED`) requires cleanup confirmation before the lease is
   cleared and active-job quota is released. Only an unclaimed `QUEUED` job
   can be cancelled immediately without cleanup evidence. This confirmation
   is currently a worker attestation, not independent provider-side proof.

## Deliberate deployment boundary

This code is not connected to the live Grox request path. It does not create a
connection pool, select credentials, run migrations, or modify any Neon
database. The service helper is not an HTTP server or authentication provider;
a future API must authenticate the caller before passing the tenant identity
to it. The caller must not derive this identity from an untrusted JSON field. The
trusted key registry must also be provisioned from a protected source and map
each active key ID to exactly one tenant. Key registration, revocation, and
rotation are not yet implemented; no key registry is currently provisioned. The SQL file must be reviewed and applied manually to a dedicated
broker database only after explicit approval. Do not apply it to Grox's
production database as part of this PR.

The persistence unit tests use an in-memory fake asyncpg-compatible connection.
A separate GitHub Actions workflow also runs
`tests/test_sandbox_broker_postgres_integration.py` against an ephemeral
PostgreSQL 16 service container. It covers concurrent idempotency submissions,
nonce races, row-locked revision transitions, tenant scoping, worker claim
races, lease expiry/fencing, cancellation acknowledgement, overdue-cancellation
supervisor visibility, and database record constraints. The integration suite
also checks that repeated heartbeat requests cannot extend a lease beyond its
fixed per-attempt deadline. Its results must be green on both supported Python versions
before this adapter is considered verified. These tests still do not prove
production deployment safety, crash recovery across a broker fleet, or
operational failover.

The request fingerprint is an unkeyed consistency check, not a cryptographic
defense against an attacker who can rewrite the database; the database remains
a trusted component and signed request authentication is performed before
persistence.

**Cleanup status and deployment boundary:** claimed workers can no longer
write terminal states through `transition_with_lease` or use
`vm_cleanup_confirmed` as cleanup proof. They must submit a terminal outcome
candidate into `CLEANUP_PENDING`. This state is included in tenant/global
active quota counts and excluded from execution-worker claims. Its outcome
candidate is stored separately from the immutable request record. Pending jobs
can be inspected through a tenant-scoped listing. The supervisor/provider
finalization path is not yet implemented; therefore pending jobs deliberately
remain quarantined and quota is not released. This is safer than accepting a
worker assertion, but it can consume quota indefinitely until a trusted
supervisor/reconciliation workflow exists. Do not deploy this broker as a
complete sandbox lifecycle yet.

## Remaining production requirements

- provision a separate broker service and dedicated PostgreSQL database;
- provision and rotate signing keys through a secret manager;
- atomically enforce tenant authorization at the authenticated API boundary;
- add an active supervisor loop that polls overdue cancellations and exhausted jobs;
- implement a provider adapter with an explicit provider/account scope and an
  idempotent termination operation keyed by the broker job ID;
- persist resource identity and a cleanup-pending state before releasing a job's
  active quota. A worker's boolean cleanup attestation is not provider proof;
- let only the authenticated supervisor/provider adapter record a cleanup
  observation. Treat provider states such as stopping, unknown, timeout, rate
  limit, and authentication failure as not-clean and keep the job quarantined;
- confirm cleanup only after an authoritative provider read reports the exact
  resource terminated or absent in the expected account scope. A successful
  terminate request by itself is not sufficient;
- reconcile resources after worker or supervisor crashes by looking up the
  deterministic provider idempotency key before creating another resource or
  retrying termination. Duplicate terminate requests must be safe;
- add cancellation escalation/alert delivery and a recovery policy for jobs
  whose external side effects may have completed before a worker died. Current
  leases provide fencing and reclaim, not exactly-once execution;
- add weighted service classes or explicit tenant priorities only if product
  policy requires them; current baseline is round-robin by least-recently-served
  tenant, with short claim transactions and parallel execution after lease commit;
- apply and verify the migration in a disposable integration environment;
- implement the disposable microVM boundary and independently verify cleanup;
- retain nonce/idempotency records for a policy-defined period and prevent
  replay even after job-result archival;
- wire the broker to Grox only after independent security review and explicit
  approval.

No generated customer code is run by this adapter or by the current CI suite.


## Cleanup-pending implementation status

Claimed jobs enter `CLEANUP_PENDING` with a stored terminal outcome candidate.
The worker lease is cleared, but the job remains active for quota purposes and
cannot be claimed by an execution worker. A never-claimed `QUEUED` job can be
cancelled immediately because no worker could have started a provider resource.

A restricted, read-only supervisor queue now lists bounded metadata for
`CLEANUP_PENDING` jobs. It does not claim work, persist provider resource
identity, call a provider, verify termination, finalize a job, or release quota.
There is still no automated path that releases quota from `CLEANUP_PENDING`;
this is intentionally fail-closed until independently verifiable provider
cleanup evidence and a lease/revision-fenced supervisor finalization procedure
are implemented.


## PostgreSQL terminal-state guard

The migration creates NOLOGIN roles for `sandbox_broker_worker`,
`sandbox_broker_supervisor`, `sandbox_broker_api`, and the separate
`sandbox_broker_api_owner` SECURITY DEFINER owner. Worker and supervisor
group roles have no direct privileges on broker tables. Apply
`migrations/20261220a_sandbox_broker_worker_procedures.sql` after the base
migration to add the worker claim and heartbeat procedures, then apply
`migrations/20261220b_sandbox_broker_worker_transition.sql` to add the
lease-fenced worker transition API, followed by
`migrations/20261220c_sandbox_broker_tenant_cancel.sql` for tenant-bound
cancellation, then `migrations/20261220d_sandbox_broker_worker_read_validation.sql`
for database-side validation of worker read identifiers, then
`migrations/20261220e_sandbox_broker_supervisor_cleanup_queue.sql` for the
supervisor-only bounded cleanup queue. The worker role can execute the
tenant-scoped read, claim, heartbeat, and transition procedures; the API role can execute tenant cancellation and
admission procedures but cannot execute the worker read API. The supervisor
role cannot execute the worker read API either. Claiming is performed under a fixed database policy of three
attempts and a one-hour hard runtime ceiling; the worker may request a bounded
lease duration but cannot raise those ceilings through procedure arguments.
The claim procedure stores only the supplied lease-token hash, updates fair
tenant scheduling, and returns no plaintext token. Heartbeats require the
matching worker ID, lease-token hash, and an unexpired lease and cannot extend
past the fixed attempt deadline. Worker transitions use the same lease
identity, enforce compare-and-swap revisions and the protocol's state graph,
and hand jobs to `CLEANUP_PENDING` while releasing the worker lease. The
procedure rejects `PASS` and other terminal outcomes; it cannot release
active-job quota by itself. The API cancellation procedure derives the tenant
from the authenticated database principal. It immediately cancels only an
unclaimed `QUEUED` job; an already claimed job receives a durable cancellation
request and must be acknowledged by its worker through the cleanup handoff.
Repeated requests on still-active jobs preserve the original 300-second cancellation deadline; terminal jobs return false. This fixed SQL-procedure deadline is distinct from the legacy privileged `PostgresBrokerStore` test adapter, whose constructor default is 120 seconds and whose value is configurable. Do not treat the legacy adapter's setting as the restricted API's production policy. Only
`sandbox_broker_api` can execute `sandbox_broker_accept_own_job`, which
derives the tenant from `session_user`, validates the record shape and policy
fields, applies idempotency and quota checks, and inserts the job.

The admission procedure assumes the trusted API service has already verified
the signed request envelope before calling it. This SQL boundary does not
itself verify Ed25519 signatures. Keep API login credentials exclusively in
that trusted admission service; do not grant `sandbox_broker_api` to execution
workers. Deployment must map each distinct database login principal to one
immutable tenant ID through the protected principal table. Do not use a shared
login for multiple tenants or a caller-controlled tenant GUC. Service
connections must use the intended login identity; `SET ROLE` does not change
`session_user`.

The supervisor role is allowed by the trigger to finalize
`CLEANUP_PENDING`, but it has no direct table privileges. A new read-only
`sandbox_broker_list_cleanup_pending(limit)` SECURITY DEFINER procedure lets
the supervisor enumerate a bounded batch of pending jobs without exposing the
full job record or provider credentials. Only the supervisor role can execute
it; API and worker roles are explicitly denied. The procedure returns job ID,
tenant ID, outcome candidate, revision, and update timestamp only. It does not
claim or finalize jobs, persist provider identity, verify cleanup, or release
quota. A separate `PostgresBrokerWorkerClient` in
`sandbox_broker_worker.py` now calls the claim, heartbeat, and worker
transition procedures only; it does not issue direct table SQL. Its unit
tests verify token hashing, one-time token return, protocol-matched revisions,
cleanup handoff validation, malformed responses, and lease-loss handling. The
older `PostgresBrokerStore` methods still contain direct SQL and have not
been replaced or wired to the new worker client. The class docstring now
explicitly labels it a legacy privileged adapter retained for integration
tests; this warning does not remove its direct-SQL implementation. The new tenant cancellation
procedure is exposed through `PostgresBrokerTenantClient` in
`sandbox_broker_tenant.py`; its pool must authenticate as a database login
mapped to one tenant, and the method accepts no caller-supplied tenant ID.
Supervisor finalization and provider-evidence verification remain missing. The
restricted-role workflow is therefore not yet a deployable end-to-end
service configuration. The current migrations are a security design/test boundary, not a
deployable end-to-end service configuration. Table owners and database
superusers remain trusted administrators and can bypass normal role
protections.


The worker transition API also rejects a `PASS` candidate for now. The
current broker path does not yet integrate the signed-report verifier into
the worker-to-broker transition, so a worker-provided `verified_report=True`
flag is not accepted as proof. Successful terminalization remains unavailable
until the supervisor can validate and persist independently verified report
evidence alongside provider cleanup evidence.


## Restricted worker read client

`PostgresBrokerWorkerClient.get_own_job(job_id=...)` calls only
`sandbox_broker_get_own_job`. It does not accept a tenant identifier; the
SECURITY DEFINER procedure derives tenant scope from the authenticated database
login's `session_user`. The client validates the returned record and rejects a
record whose job ID differs from the requested ID. A missing job and a job
outside the login's tenant both return `None`, avoiding cross-tenant existence
leakage. Unit tests cover the procedure-only call, missing/other-tenant result,
ID mismatch, and invalid identifiers. PostgreSQL integration tests separately
exercise the database procedure under tenant-bound session authorization and
verify that a forged tenant GUC cannot change the principal's scope.


The final worker-read validation migration repeats the bounded job-ID check
inside PostgreSQL, before resolving the authenticated tenant. This is
intentional defense in depth: the Python client rejects malformed identifiers
before making a database call, and the SECURITY DEFINER function independently
rejects empty, overlong, or unsafe identifiers with SQLSTATE `22023`. The
integration suite exercises these invalid values against the actual procedure.


## Restricted supervisor cleanup queue

`PostgresBrokerSupervisorClient` in `sandbox_broker_supervisor.py` calls only
`sandbox_broker_list_cleanup_pending`. The client validates the batch limit,
exact response fields, safe identifiers, non-PASS outcome candidate, nonnegative
revision, timezone-aware timestamp, and duplicate job IDs. Its optional cursor
requires both the last timestamp and job ID and rejects partial or malformed
cursor values before querying PostgreSQL. The database
procedure independently enforces a 1–100 row limit, uses a stable
`(updated_at, job_id)` keyset cursor, backed by a partial global index on
those columns for `CLEANUP_PENDING`, and returns metadata only; this allows
supervisors to progress beyond the first 100 rows without changing job state.
It does not return the full broker record or mutate job state. Reads are not
exclusive claims: multiple supervisors can observe the same pending job, so a
future provider cleanup adapter must make termination idempotent by broker job
ID and must independently re-read provider state before recording evidence.
PostgreSQL integration tests verify supervisor-only EXECUTE privileges, no
direct table read/write, deterministic bounded ordering, cursor validation,
limit rejection, and that listing leaves all pending jobs pending. This is a
read-only reconciliation foundation, not an automated cleanup or finalization
implementation.
