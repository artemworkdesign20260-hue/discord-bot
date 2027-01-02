# Worker receipt binding contract

Status: partial implementation with database-backed assignment, runner-image
admission, trusted receipt-key lookup, durable atomic replay protection, and
an outcome writer bound to immutable current assignment history. The outcome
writer rejects every PASSED claim until authenticated Worker receipt evidence
is durably verified and integrated. 
`sandbox_worker_receipts.py` provides bounded JSON parsing, Ed25519
verification for separate Worker and provider receipts, and exact assignment
binding. `sandbox_broker_receipt_postgres.py` and the dedicated-broker
migrations provide trusted key lookup and durable replay consumption. These
components are not yet wired into a complete runtime: provider API execution,
Worker/container launch, authoritative cleanup verification, persisted verified
receipt/outcome integration, and publication remain unimplemented. The isolated
QA entry point remains fail-closed until those pieces are deployed and
independently tested.

## Audit finding

The original broker job schema and claim API carry a job ID, tenant ID, artifact
digest, QA profile, attempt count, lease revision, and lease times. The
assignment slice adds `assigned_worker_id`, `assigned_attempt_count`,
`runner_image_digest`, and `worker_assigned_at`, plus a supervisor-only
`sandbox_broker_assign_worker` operation fenced by the live lease. The Python
adapter passes the expected attempt, tenant, and artifact digest; the database
independently compares them with the current job row along with supervisor,
token hash, revision, platform, QA profile, and live lease times.

The follow-on history slice adds `sandbox_broker_worker_assignments`, with one
immutable row per job/attempt and a globally unique worker ID. The assignment
function updates the current job row and inserts this history record in the
same transaction. Its SECURITY DEFINER owner receives INSERT only on the
history table, not UPDATE or DELETE. This is still metadata only: claiming a
job does not itself assign or launch a worker, and no supervisor lifecycle
currently launches a process from the recorded assignment. The follow-on
runner-image admission migration adds an operator-managed allowlist scoped to
platform, QA profile, and exact SHA-256 digest. A database
trigger rejects assignment of unknown or revoked images and rejects changes to
the assigned worker/image/platform/profile identity unless the new image is
approved. The trigger also rejects clearing an existing assignment and requires a different worker identity when the assigned attempt changes, preventing an old worker identity from being rebound to a later attempt. Any changed assignment must bind `assigned_attempt_count` to the job's current `attempt_count`. The trigger takes a row-level `FOR SHARE` lock on the approved allowlist entry while the assignment transaction is open, so concurrent revocation is serialized: revocation either commits first and blocks assignment, or waits until the already-approved assignment commits. This closes the assignment-time check/revoke race; it does not turn the later launch-authorization check into a provider-spanning permit. The allowlist has a separate NOLOGIN owner role; API, Worker, and
Supervisor runtime roles have no direct read or write access. Approval and
revocation remain operator-controlled database administration operations; no
runtime provisioning or image-pull path exists yet. The digest is an admission
identity, not proof that the image is safe or isolated. The Supervisor adapter
now exposes a launch-authorization gate that rechecks the exact assignment,
live lease, and current revocation state immediately before a future Worker
may start. This is still only an authorization check; no runtime launcher is
wired to invoke it yet. The check is a point-in-time database decision, not a reservation spanning an external provider call: an operator can revoke the image after the check returns and before a provider actually starts the Worker. A future launcher must define and test this time-of-check/time-of-use boundary (for example, with a short-lived launch-intent state and provider-side start fencing); it must not treat a prior `true` result as a durable permit. No such launch-intent or provider-side fencing exists yet.

The legacy terminal result still carries only job ID, status, artifact digest,
profile, and boolean claims. It is not accepted as authenticated evidence.
The new receipt verifier is a separate primitive and is not yet wired to the
legacy terminal-result path or a persisted database assignment lookup.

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

The implemented v1 primitive expects an exact, closed worker payload
schema (plus a detached Ed25519 signature envelope):

- `version`, `issuer`, `key_id`, and `receipt_id`;
- `job_id`, `tenant_id`, `attempt_count`, and `lease_revision`;
- `artifact_sha256`, `qa_profile`, and `runner_image_digest`;
- `issued_at` and `expires_at`, as integer Unix timestamps;
- `status`, `checks_passed`, `health_check_passed`, and `test_report_sha256`.

The current schema does not separately encode execution-start and
execution-finish timestamps, a distinct isolation-profile identifier, or
runtime isolation evidence. `issued_at`/`expires_at` bound receipt validity;
they must not be described as a complete execution timeline. Isolation is
currently asserted by the separately signed provider receipt through
`isolation_status` and `isolation_attestation_sha256`, but the attestation
format and provider-side verification remain unimplemented.

The verifier uses Ed25519 via the pinned `cryptography` dependency so the
Supervisor can verify with a trusted public key without giving the worker a
shared signing secret. The current key registry binds each key to a purpose,
issuer, key ID, validity window, and revocation state. It does not itself
enforce QA-profile or runner-image admission; the dedicated-broker image
allowlist and launch-authorization function enforce the current Discord QA
image policy separately. The dedicated-broker migration now defines
`sandbox_broker_receipt_keys` with purpose/issuer/key binding, validity
windows, and revocation, and `PostgresReceiptTrustAdapters` performs lookup
through a SECURITY DEFINER function. The migration deliberately provides no
runtime key-write path: provisioning and revocation are operator-controlled.
The verifier never trusts a public key supplied by a receipt.
A separate provider-signed receipt binds the job/tenant/attempt/lease,
artifact/profile/image fields and worker ID, asserts an isolation-attestation
digest, and records `cleanup_status=DELETED`. Its current schema contains a
provider issuer and resource ID, but it does not bind an expected provider
identity, provider account scope, resource type, or provider create-operation
ID from a persisted assignment. The persisted Worker assignment schema also
does not yet carry those provider lifecycle fields. Consequently, the current
receipt verifier cannot prove that the deleted resource is the exact resource
created for this attempt; a valid signature from any active trusted
`provider-cleanup` issuer is not sufficient to establish that missing
assignment-to-resource relationship. The separate `provider_resource_evidence.py` structural validator models
provider, account scope, normalized resource type, exact resource ID, create
operation, job, tenant, attempt, and artifact digest, and requires exact equality
between an expected identity and a destroy receipt. Resource types are
normalized adapter-defined slugs (for example, `service`); adapters must map
provider-native types to this stable vocabulary. This validator is not durable
storage and does not authenticate a provider response or prove that a provider
API was queried. The provider signature authenticates the provider's statement;
it does not independently prove that the attestation format is sound.

Canonicalization is deterministic JSON: UTF-8, sorted keys, compact separators,
no NaN/Infinity, exact field allowlists, and a 16 KiB parser limit. The bounded
parser rejects duplicate keys and invalid UTF-8. The verifier rejects unknown
or missing fields, malformed identifiers, stale or future timestamps, invalid
signatures, and mismatched assignment fields. Receipt times are integer Unix
seconds rather than timezone-naive datetime strings. After successful signature
and replay checks, `VerifiedWorkerReceipt` now retains the exact canonical JSON
bytes and decoded Ed25519 signature bytes for both receipts. This preserves the
signed material for a future durable audit write without treating the in-memory
dataclass as persisted evidence, an authoritative cleanup observation, or a
publication permit. The PostgreSQL nonce function still stores replay identities
only; no receipt-evidence persistence or atomic outcome binding is implemented.

## Supervisor acceptance rules

A receipt is eligible to become an outcome candidate only if all checks pass:

1. The signing key ID resolves through a trusted, active worker-key registry;
   the registry binds purpose, issuer, key ID, validity, and revocation. The
   receipt issuer must equal the assigned worker ID. The key registry does not
   enforce image policy; the separate database allowlist and launch gate do.
2. The signature verifies over the canonical receipt bytes.
3. Job, tenant, attempt, worker, lease revision, artifact digest, QA profile,
   and runner image digest exactly match the persisted assignment.
4. The Supervisor independently confirms that the persisted assignment still
   belongs to the current live lease and that receipt acceptance is before the
   job deadline. The receipt verifier itself does not query lease state; it
   checks bounded receipt timestamps and assignment fields only.
5. The receipt ID is consumed atomically and durably to prevent replay.
6. A PASS requires all mandatory checks and health checks to be true. Worker
   assertions alone do not prove provider cleanup or host isolation.
7. The Supervisor, not the worker, records the outcome using the existing
   lease-token and revision fencing. Migration
   `20270101p_sandbox_broker_outcome_assignment_binding.sql` additionally
   requires the job row to match its immutable current Worker assignment
   history. It rejects missing or stale assignments and preserves the live
   lease checks. It currently rejects all `PASSED` outcomes because the
   authenticated signed Worker receipt is not yet durably persisted and bound
   to the outcome transaction.

Any mismatch, missing key, expired/revoked key, replay, timeout, malformed
receipt, or verifier outage must fail closed and must not create a PASSED
candidate.

## Terminal-result schema is not an authenticated callback

`QATerminalResult` validates the shape and consistency of a terminal result.
Its booleans (`worker_isolation_confirmed`, `checks_passed`,
`health_check_passed`, and `cleanup_succeeded`) are still caller-supplied
claims. A structurally valid `PASSED` mapping is not a signed Worker receipt,
a provider cleanup receipt, or proof of isolation. It must not be used as a
publication permit.

The current `sandbox_broker_http.py` exposes only job submission
(`POST /v1/qa/jobs`); it has no authenticated Worker-result or provider-cleanup
callback route. The current PostgreSQL adapter enqueues jobs and handles API
credentials/nonces; it does not persist terminal results. Therefore there is
not yet an end-to-end broker path from job claim through authenticated result,
resource cleanup, final outcome, and publication. Keep the existing
`main.py` publication gate closed until that complete path exists and has
integration coverage.

## Current verifier boundary

`verify_worker_and_cleanup_receipts` is a cryptographic claim verifier, not a
provider lifecycle verifier. It checks the provider signature and the legacy
`cleanup_status=DELETED` assertion, but it does not query the provider API or
compare that receipt against a persisted per-attempt provider resource record.
Accordingly, `VerifiedWorkerReceipt.status == "PASSED"` means only that the
Worker signed a passing test claim; it is not a terminal broker outcome,
authoritative cleanup proof, or publication permit.

The current production bot path in `main.py` calls
`run_isolated_generated_project_qa` before token reservation and publication.
That function deliberately raises `IsolatedQAUnavailable`; the later
`verify_isolated_qa_result` also raises because authenticated receipt
verification is not wired. Neither `main.py` nor
`sandbox_broker_supervisor.py` calls
`verify_worker_and_cleanup_receipts`. Thus the current publication path is
fail-closed, and this standalone verifier must not be wired in as a shortcut
until the provider identity, resource lifecycle, authoritative absence check,
and broker outcome transaction are implemented together.

## Proposed durable provider-resource lifecycle (not implemented)

The provider evidence helper is currently a standalone structural validator.
It is not called by `verify_worker_and_cleanup_receipts`, is not backed by a
per-attempt resource table, and must not be interpreted as evidence that a
provider API request occurred. The following is the minimum contract for a
future adapter and persistence implementation; it is a design requirement,
not a deployed schema or runtime.

A durable resource record must be created before the external create request
and be uniquely associated with one `(job_id, attempt_count)`. It must bind
the complete immutable execution assignment: tenant, worker ID, lease revision,
artifact digest, QA profile, runner image digest, provider identifier, provider
account scope, normalized resource type, and a unique create-request identity.
Once the provider returns a resource, persist the exact provider resource ID and
provider create-operation ID. The identity fields must be immutable for that
attempt. A retry or new attempt must not silently adopt a resource created for
an earlier attempt. Keep the database's `attempt_count` terminology canonical;
map it explicitly to the helper's `attempt_number` field at a typed adapter
boundary rather than allowing ambiguous aliases in stored records.

The lifecycle should be monotonic and fail closed:

- `PROVISIONING`: intent is durable; the create request may not yet have a
  confirmed provider result.
- `ACTIVE`: the provider's authoritative response has been checked and the
  exact resource ID plus create-operation ID are durably bound.
- `DELETING`: cleanup has been requested for that exact identity.
- `ABSENT`: an authenticated adapter has queried the same provider account
  and resource identity after deletion and confirmed authoritative absence.
- `NEEDS_RECONCILIATION`: create/delete outcome is ambiguous, provider access
  is unavailable, identity differs, or authoritative absence cannot be proven.

Only the expected next transition may commit, using a row lock or compare-and-
set against the current lifecycle revision. Duplicate callbacks must be
idempotent; stale attempts, stale lease revisions, and substituted resource
identities must not advance the record. A timeout after sending create or
delete is an ambiguous outcome, not proof of failure or success. Reconcile
against the provider using the persisted request/operation identity; if the
provider cannot establish the exact resource state, retain
`NEEDS_RECONCILIATION` and do not release the job as clean.

The provider adapter contract must authenticate to a configured provider
account without exposing credentials to the Worker, map provider-native
resource types to the normalized slug, and return a bounded secret-free
evidence object. Its signed provider receipt must bind the full immutable
execution assignment and resource identity, including provider/account/type,
resource ID, create-request and create-operation IDs, worker ID, lease revision,
attempt, artifact digest, and the resource lifecycle revision being finalized.
The receipt must also carry a distinct destroy-operation ID and a bounded,
timezone-aware observation timestamp. For deletion, the adapter must verify
the provider's documented authoritative absence semantics in the same account
and region/project scope; a timeout, generic error, or unverified `404` must
not be translated to `ABSENT`. Persist the signed cleanup receipt and the
exact resource-record revision it verifies. Finalization must atomically require
that the resource record is `ABSENT`, the receipt matches its immutable
identity and revision, the execution assignment still matches the same attempt,
and the cleanup lease/fencing token is current. Otherwise quarantine.

No provider-specific adapter, durable resource table, lifecycle transition
function, or end-to-end cleanup finalizer is implemented by this PR. Do not
add a production migration until the actual provider, account-scope semantics,
idempotency behavior, authoritative read-after-delete behavior, and credential
boundary have been selected and independently reviewed.

## Cleanup is a separate trust domain

Worker completion and resource cleanup are separate events. The worker must
not self-attest successful deletion of its own runtime. The Supervisor must
request cleanup through a trusted provider adapter and verify authoritative
read-after-write absence for the exact provider, account scope, resource ID,
create operation, job, tenant, attempt, and artifact digest.

Persist a separately authenticated provider cleanup receipt. Before
accepting it, bind the expected provider identity, account scope, resource type,
exact resource ID, and create-operation ID to a durable per-attempt resource
record. The provider receipt must repeat those exact identifiers, and the
Supervisor must independently perform read-after-write absence checks against
that same provider account and resource lifecycle. The current receipt payload
and assignment record do not yet contain this complete binding, so the existing
receipt verifier must not be used to authorize cleanup finalization or PASS.
A boolean from the worker, Supervisor, database caller, or an unauthenticated
callback is not cleanup evidence. If provider state is unknown, the job remains
quarantined / NEEDS_RECONCILIATION and cannot become PASSED. Preserve the
existing fail-closed SQL behavior until this evidence path is implemented
end-to-end.

## Lifecycle concurrency test coverage and remaining gap

The ephemeral PostgreSQL integration suite now exercises live lifecycle
concurrency for duplicate outcome submission, cleanup claim behavior when a
heartbeat holds a row lock, duplicate cleanup finalization, cleanup heartbeat
versus finalization, and cleanup finalization after lease expiry while waiting
for a row lock. These tests use independent database connections and verify
committed state after the competing transactions settle. The cleanup-claim
test specifically verifies the intended `FOR UPDATE SKIP LOCKED` behavior:
the claim skips a currently locked live lease rather than waiting on it.

The execution-outcome versus expired-lease quarantine race is now covered
by `test_expired_execution_lease_quarantine_wins_over_concurrent_outcome`.
The test expires the lease and runs the claim/quarantine function in one
transaction while a second connection attempts to record an outcome. It
confirms the outcome waits on the row lock, then returns false after the
quarantine commits; the final job is `NEEDS_RECONCILIATION`, the execution
lease identity is cleared, the revision is incremented once, and no outcome
candidate is written. The PostgreSQL cleanup suite now applies migrations E, G, F, H, K, L, N, O,
and P in order. It exercises assignment admission/history, exact assignment
binding during outcome recording, least-privilege access, and cleanup lifecycle
functions. The outcome integration tests verify missing assignments, stale
attempts, mismatched tenant/Worker/artifact/runner-image/deadline/assignment-time
fields, and a concurrent attempt advance while an outcome call waits on the
job-row lock. A passing boolean-only claim is explicitly rejected without
mutating the job; signed Worker receipt persistence is still not implemented.

## Implementation gates

1. Assignment metadata, durable per-attempt history, and database-side
   runner-image admission are implemented by
   `20270101k_sandbox_broker_worker_assignment.sql`,
   `20270101l_sandbox_broker_worker_assignment_history.sql`,
   `20270101n_sandbox_broker_runner_image_allowlist.sql`,
   `20270101o_sandbox_broker_assignment_history_schema_guard.sql`, and the
   fenced `PostgresBrokerSupervisor.assign_worker` adapter. Migration
   `20270101p_sandbox_broker_outcome_assignment_binding.sql` binds outcome
   recording to that immutable current assignment and refuses boolean-only
   PASSED claims. PostgreSQL CI exercises
   assignment, history, unknown/revoked-image rejection, and runtime-role
   access boundaries. Still required: provision the separate broker database,
   define and securely operate the approved image inventory, and wire a
   supervisor lifecycle that binds assignment, launch authorization, runtime
   start, and cancellation into one fenced workflow. Never apply these
   migrations to Grox production Neon.
2. The v1 canonical Worker/provider receipt schema, bounded duplicate-safe JSON
   parser, Ed25519 signature checks, exact assignment binding, and atomic replay
   interface are implemented in `sandbox_worker_receipts.py`.
3. The dedicated-broker migration and async PostgreSQL adapters now implement
   trusted public-key lookup with validity/revocation checks and atomic
   consumption of both receipt IDs. The nonce transaction locks both active
   trust-key rows while consuming the pair, serializing acceptance against
   concurrent operator revocation. Unit tests cover cross-tenant/attempt/
   revision/artifact/image substitution, wrong Worker, provider cleanup/
   isolation mismatch, replay, invalid signatures, duplicate keys, invalid
   UTF-8, oversized input, and unavailable trust services. An ephemeral
   PostgreSQL integration test exercises key lookup, revocation, replay
   rollback, and supervisor-only access in CI. Migration
   `20270101q_sandbox_broker_receipt_key_immutability.sql` makes key identity
   and public-key bytes append-only, blocks row deletion and `TRUNCATE`,
   and permits only a one-way revocation transition. Rotation must add a new
   `key_id` and revoke the old identity; replacing key bytes under an existing
   identity is rejected. The guard trigger function is transferred to the
   dedicated `sandbox_broker_receipt_owner` role rather than being left owned
   by the migration executor. The migration preflights effective (`USAGE`)
   privileges inherited from that owner role (or execution by the owner role
   itself / a database superuser); mere membership that only permits `SET ROLE`
   is insufficient because the migration does not switch roles. It also
   independently requires `CREATE` on the `public` schema and `TRIGGER` on
   the receipt key table. Since the earlier registry migration revokes the
   owner's `CREATE` grant on `public`, the ordinary supported migration path
   is a database superuser; an owner-role/member executor would need those
   additional DDL privileges explicitly granted by an administrator. Runtime
   roles must never receive them. Still required: operator key
   provisioning/rotation procedures and independent review of the database
   migration. Never trust a key embedded in a receipt.
4. Persist the complete verified receipt and its exact assignment binding
   atomically through narrowly scoped SECURITY DEFINER functions. The current
   nonce function stores replay identities only; it does not persist the signed
   payload. Outcome recording now requires the immutable current Worker
   assignment, but deliberately rejects PASSED until this receipt-persistence
   and verification transaction exists.
5. The standalone receipt verifier now requires the caller to supply the configured `expected_provider_issuer`; a valid signature from some other registered provider is rejected before replay consumption. This narrows issuer substitution, but it does not establish provider account scope or bind the receipt to a persisted resource lifecycle record. Those remain separate, unimplemented requirements.

The verifier supports a separately provider-signed cleanup receipt
   bound to the job/tenant/attempt/lease, artifact/profile/image fields and
   Worker identity. This is not yet sufficient to authorize cleanup: the
   persisted assignment and signed receipt schema still need an expected provider
   identity, provider account scope, normalized resource type, exact resource ID, and
   provider create-operation ID. Persist those fields in a per-attempt resource
   lifecycle record, require exact equality in the provider receipt, implement
   the provider adapter, independently query resource state in that account,
   and persist the verified cleanup evidence.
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
