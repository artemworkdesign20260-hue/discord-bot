# Isolated generated-project QA runner — design contract

Status: runner design only; the publication gate is now enforced in the Grox orchestrator, but no isolated execution service exists or is configured. The current gate therefore fails closed and blocks token requests, GitHub publication, and Render deployment for generated projects. This document does not claim that generated code is currently executed in isolation.

## Security boundary

Generated project files are untrusted input. The Grox Discord process must never import, execute, or launch generated Python files. Static AST validation and AI review are preflight checks, not a sandbox.

The QA worker must run on a separate disposable execution host or managed container service. It must not share the Grox process, filesystem, network namespace, service account, environment, or production database credentials.

## Broker API authentication boundary

The SQL enqueue function accepts a tenant identifier as an argument; PostgreSQL cannot infer that identifier from an untrusted caller. Therefore the sandbox_broker_api database role is a private service credential, not an end-user credential: it must never be exposed to clients, generated projects, or the worker. A future broker HTTP API must authenticate the caller first (for example, verify a signed identity token), derive the tenant identifier exclusively from the verified identity, and ignore/reject any tenant identifier supplied in the request body. Only that trusted API process may hold the database credential and invoke the enqueue function. Until that authenticated adapter and its cross-tenant negative tests exist, the enqueue SQL is groundwork only and must not be exposed or deployed. A caller-supplied tenant ID is not authentication.

## Broker request authentication primitives (implemented, not wired)

`sandbox_broker_auth.py` provides a standard-library HMAC-SHA256 request-authentication primitive for a future private broker HTTP adapter. The signature binds the HTTP method, exact request path, timestamp, one-time nonce, and SHA-256 digest of the raw request body. It rejects stale timestamps, malformed paths/nonces/signatures, oversized bodies, unknown credentials, and invalid signatures. Tenant identity is returned only from the server-side credential lookup; a tenant field in the request body cannot select or override the authenticated tenant.

Replay protection is deliberately delegated to an injected `consume_nonce` operation. A production adapter must implement this as a durable atomic insert with a uniqueness constraint on (key_id, nonce), in the dedicated broker database, and fail closed on database errors. The callback must also receive the exact credential version returned by lookup and reject nonce consumption if that version is no longer current. An in-memory set, process-local cache, or non-atomic read-then-write is not sufficient across replicas or restarts. Credential lookup must use a server-side key registry, store high-entropy secrets outside source control, support rotation/revocation, and return a tenant mapping only after the key is verified. Secrets must never be logged.

A dedicated-database migration, `20270101i_sandbox_broker_auth_registry.sql`, now defines the storage contract for this adapter: a credential registry containing only encrypted secret material plus a KMS key reference/version, revocation metadata, and a durable nonce table with a unique (key_id, nonce) key. Narrow SECURITY DEFINER functions expose active credential ciphertext to the API role and atomically consume a nonce; direct table access is revoked from runtime roles. The API adapter must decrypt the secret through the external KMS boundary, never log it, and map database/KMS failures to a generic authentication-dependency error without exposing internal exception text; the authentication primitive now sanitizes credential-lookup and nonce-store exceptions and fails closed. Credential enrollment, KMS integration, and key rotation workflows are not implemented by this migration. The nonce-consumption function now locks the active credential row with `FOR SHARE` and checks that exactly one row was locked before inserting the nonce. This serializes request acceptance against credential revocation: if revocation commits first, nonce consumption fails; if nonce acceptance obtains the lock first, revocation waits for that transaction to commit. This is database-level ordering, not a complete credential rotation/enrollment workflow, and it has not yet been validated against a live dedicated broker database. It also requires the exact `credential_version` returned by credential lookup. The version is carried through signature verification into nonce consumption, and the locked row must still have that version before the nonce is accepted. Therefore, if rotation commits after lookup but before nonce consumption, the request signed with the old secret is rejected; if nonce consumption locks the old version first, rotation waits for that transaction. This closes the lookup-to-consumption rotation race only when an operator atomically updates `encrypted_secret`, `encryption_key_ref` as needed, and increments `credential_version` in the same database transaction. A rotation must never overwrite secret material without incrementing the version. This closes the race, but does not implement credential enrollment or a rotation operator/workflow.

These are authentication primitives and unit tests only. The new SQL migration defines a credential-registry and durable-nonce schema contract for a dedicated broker database, but it has not been applied or configured anywhere. No live HTTP service, KMS-backed credential lifecycle, provisioned broker database, or runtime service is deployed by this change; the in-process HTTP app factory remains an un-deployed adapter. Do not expose the SQL functions or treat this module alone as a deployable API. Before deployment, add an HTTP adapter that verifies the raw body before parsing, enforces TLS and request limits, binds the canonical path consistently, uses durable atomic nonce consumption, and has cross-tenant, key-rotation, revocation, concurrency, and failure-injection integration tests.

## PostgreSQL/KMS authentication adapters (implemented, not wired to live services)

The same adapter now provides the enqueue callback: it accepts the authenticated tenant as a separate trusted argument, validates it and the strict `QAJobSubmission`, and calls only `sandbox_broker_enqueue_job` with parameterized arguments. It checks the returned JSONB shape, allowed state, and exact artifact digest before returning it to the HTTP adapter. The request body cannot choose the tenant. Unit tests cover the trusted tenant binding, invalid tenant rejection before database access, and mismatched digest rejection.

`sandbox_broker_postgres.py` now supplies the database/KMS callbacks expected by the HTTP app factory. Credential lookup calls only the SECURITY DEFINER registry function, validates the returned tenant/ciphertext/key reference/version, and decrypts through an injected KMS interface. The decrypt call includes an authenticated encryption context binding purpose, key ID, tenant ID, and credential version; the KMS implementation must cryptographically enforce that context. Durable nonce consumption calls the atomic SECURITY DEFINER function and requires a strict boolean result. Database and KMS errors propagate only to the authentication primitive, which maps dependency failures to a generic fail-closed response.

Unit tests use fake database and KMS implementations. No live asyncpg pool, KMS key, encryption implementation, credential enrollment, rotation/revocation workflow, or broker deployment is configured. The adapter does not prove that a KMS provider enforces encryption context; that requires provider-specific integration tests and a reviewed key policy. The database pool must connect only to the separately provisioned broker database.

## Private HTTP adapter (implemented, not deployed)
The adapter's enqueue callback follows the dedicated database function contract: `{job_id, state, artifact_sha256}`. A newly inserted job returns `state=QUEUED` with HTTP 202; an idempotency replay returns `state=EXISTING` with HTTP 200. Job IDs and artifact digests are validated before a response is emitted. Duplicate authentication headers and duplicate JSON object keys are rejected to avoid ambiguous request interpretation.


`sandbox_broker_http.py` now provides an aiohttp application factory with injected credential lookup, durable nonce consumption, and enqueue callbacks. It accepts only `POST /v1/qa/jobs`, requires JSON, verifies the signature against the exact raw request target and raw body before parsing, rejects query-string variants, validates the strict submission schema, and passes the tenant only from the authenticated registry principal to the enqueue callback. Client responses do not include internal exception details. The app factory does not bind a network listener, create a database pool, decrypt KMS material, or configure TLS; those remain deployment responsibilities. It is not connected to Grox or a live broker database, and must not be exposed publicly.

The HTTP adapter tests exercise authenticated enqueue, signature rejection, query-target rejection, caller-supplied tenant rejection, and sanitized enqueue failures. They are unit/in-process HTTP tests, not a substitute for deployment integration tests covering TLS termination, proxy path preservation, PostgreSQL concurrency, KMS rotation/revocation, rate limiting, and cross-tenant authorization.

## PostgreSQL supervisor lease adapter (implemented, not deployed)

`sandbox_broker_supervisor.py` now wraps the dedicated broker's SECURITY DEFINER claim and heartbeat functions. It creates a fresh high-entropy lease token per claim, sends only its SHA-256 hash to PostgreSQL, validates the exact claim response schema and immutable artifact identity, and retains the raw token only in a process-local lease object. The token is excluded from the dataclass representation. Heartbeats are fenced by job ID, supervisor identity, token hash, and the claim revision; a false heartbeat result means the lease is lost and the supervisor must stop acting on that job.

The adapter does not poll continuously, download or verify artifacts, launch a container, supervise a worker process, enforce runtime limits, collect logs, destroy resources, or finalize a job. It also does not renew a lease in a background task; the caller must schedule heartbeats safely and treat any missed/false heartbeat as loss of authority. Unit tests use a fake PostgreSQL pool and do not establish SQL migration correctness or real concurrency behavior. The SQL claim function quarantines expired RUNNING leases rather than automatically requeueing them, because expiry alone cannot prove the previous worker stopped.

## Components

1. **Grox orchestrator** — generates files, runs static validation and independent review, computes a SHA-256 manifest, then submits only the immutable artifact reference, digest, platform, and bounded QA profile to the broker. It never submits Discord tokens, GitHub credentials, Render credentials, Groq/Gemini keys, or production database URLs.
2. **Dedicated QA broker** — separate database and credentials from production Neon. Stores job state, artifact digest, lease owner/expiry, attempt count, deadline, and bounded result metadata. It does not execute project code.
3. **Supervisor** — claims one job atomically, downloads and verifies the artifact digest, creates a disposable worker, monitors its deadline, captures bounded logs, destroys the worker, and records the result. Broker credentials exist only in the supervisor, never in the worker.
4. **Disposable worker** — receives a read-only source tree and a minimal synthetic QA environment. It has no production secrets, no Docker socket, no host mounts, no privileged mode, and no persistent writable storage.

## Worker isolation requirements

- Run as a non-root UID/GID; root filesystem read-only.
- Drop all Linux capabilities; no privileged mode, host PID/network/IPC namespaces, host devices, or host filesystem mounts.
- Apply a restrictive seccomp profile and AppArmor/SELinux policy where supported.
- Set hard CPU, memory, process-count, file-size, disk, and wall-clock limits.
- Use a fresh temporary workspace and destroy it after every attempt.
- Deny outbound network access during execution, including cloud metadata and private/link-local ranges. Do not rely only on DNS filtering.
- No environment inheritance from Grox or supervisor. Pass only an explicit allowlist of non-secret QA variables.
- Never mount the Docker/container runtime socket or broker credentials into the worker.
- Bound stdout/stderr and redact known synthetic markers before storing logs.

If the execution platform cannot enforce these controls, QA must fail closed and publication must not proceed.

## Dependency policy

Do not run arbitrary `pip install -r requirements.txt` from untrusted generated projects on a privileged or network-connected host.

The first release should use a curated wheel cache and a locked, hash-verified dependency set. Dependency resolution/building must happen in a separate disposable build stage with no credentials and tightly restricted egress. If a requested package/version is not in the approved cache, return `UNSUPPORTED_DEPENDENCY`; do not silently weaken isolation or fetch arbitrary packages from the worker.

## QA contract for generated Discord projects

A generated Discord project must expose a deterministic offline QA entry point (for example, `python -m grox_qa`) that:
- imports the project modules;
- runs project-authored tests and Grox-provided contract tests;
- starts the health endpoint in QA mode without logging into Discord or contacting Discord APIs;
- verifies the expected health response;
- shuts down cleanly and exits non-zero on any failure.

The QA mode must use synthetic credentials only and must not make a live Discord login attempt. Passing this check does not prove that the real Discord token is valid or that live gateway connectivity works; those are separate post-deployment checks.

## Job protocol

Allowed terminal states: `PASSED`, `FAILED`, `TIMED_OUT`, `UNSUPPORTED_DEPENDENCY`, `INFRA_ERROR`.

Every job must have:
- immutable artifact SHA-256;
- unique job ID and idempotency key;
- bounded attempts and absolute deadline;
- lease owner and lease expiry;
- bounded structured result and bounded logs;
- cleanup result recorded independently from QA result.

A job may be marked `PASSED` only if the digest matches, worker isolation is confirmed, all required checks exit zero, health check passes, and cleanup succeeds. Missing/ambiguous results, lease loss, digest mismatch, or cleanup failure must never be treated as success. A terminal failure report must still be recordable when cleanup fails (`cleanup_succeeded: false`); that evidence is operationally important for quarantine and manual reconciliation. The wire contract therefore permits a false cleanup flag on failure states but requires it to be true for `PASSED`.

## Publication gate

Required order:

1. Generate files.
2. Static validation and independent code review.
3. Create immutable artifact and digest.
4. Submit and await isolated QA.
5. Re-verify the artifact digest.
6. Only for `PASSED`, request the separate bot token and reserve it.
7. Publish the exact verified artifact to GitHub.
8. Deploy to Render and perform a separate live health check.

Any failure before step 7 must stop publication and deployment. The exact artifact that passed QA must be the artifact published; do not regenerate or mutate files between QA and publication.

## Required tests before implementation is accepted

- Worker receives no Grox/Render/GitHub/LLM/Discord secrets or production DB URLs.
- Network is denied from inside the worker, including metadata/private address ranges.
- CPU, memory, PID, disk, log, and wall-clock limits are enforced.
- Digest mismatch, expired lease, duplicate claim, supervisor crash, and ambiguous result all fail closed.
- Worker is destroyed after pass, failure, timeout, and supervisor cancellation.
- A malicious fixture cannot access host files, runtime socket, broker DB, or other jobs.
- A failed or unavailable QA service never calls token reservation, GitHub publication, or Render deployment.
- A successful QA job publishes byte-for-byte the artifact whose digest was tested.

## Broker base schema (implemented, not deployed)

The repository now includes `migrations/20261220e_sandbox_broker_base.sql` as the base schema for a separate QA broker database. It creates durable job identity, immutable artifact digest/reference, bounded attempt/deadline fields, supervisor lease/fencing metadata, terminal proof fields, and indexes for queued claims, expired leases, and deadlines. Cleanup candidate metadata is limited to an object of at most 8 KiB; the base schema has no free-form result/log payload column, and non-running jobs cannot retain an execution lease. Its preflight requires the three broker service roles to be provisioned out-of-band and rejects elevated attributes or role memberships. It grants no direct table access to API, worker, or supervisor roles; a later migration must expose narrowly scoped broker functions. The worker is explicitly not a database client.

This base migration is schema groundwork only. The subsequent `20261220g_sandbox_broker_job_api.sql` migration adds narrowly scoped enqueue, claim, and heartbeat SQL functions, but does not provide completion/failure/finalization APIs, a trusted authenticated HTTP adapter, a supervisor process, artifact storage, container creation, network isolation, or an executable worker. The enqueue function accepts a tenant ID argument and is safe to invoke only through the private API database role held by a trusted adapter that derives tenant identity from verified authentication; that adapter does not exist yet. The enqueue API also persists the requested `deadline_seconds` separately from the absolute `deadline_at` timestamp and includes it in both the normal and concurrent idempotency-conflict checks. This avoids comparing a duration against a moving timestamp or silently accepting a retry that changes the job's execution budget. The API migration adds this column only when the base table is empty if upgrading an earlier schema; it fails closed rather than inventing deadline policy for existing jobs.

The SQL functions are not a deployable broker service. These migrations are not deployed and must not be applied to the production Grox Neon project. The cleanup-claim migration can validate against the base table shape when both are applied in order to a dedicated broker database with the required roles.



## Missing immutable artifact retrieval contract
A PostgreSQL-backed implementation of the object-backend protocol now exists in `sandbox_artifact_store_postgres.py`. It accepts an injected asyncpg-compatible pool and invokes only the narrowly granted `sandbox_broker_put_artifact` / `sandbox_broker_get_artifact` SECURITY DEFINER functions. The matching staged migration, `20270101j_sandbox_broker_artifact_storage.sql`, creates a bounded immutable manifest table in the dedicated broker database, with atomic insert-if-absent semantics and no direct table grants to runtime roles. The application layer still verifies the exact manifest bytes and canonical digest; the database adapter never trusts client-selected URLs or unvalidated keys.

This is durable PostgreSQL-backed manifest storage when installed in the separately provisioned broker database; it is not a cloud object store. The migration has not been applied anywhere. It must follow the broker base and auth-registry migrations on a dedicated broker database only, never on Grox production Neon. No storage bucket, KMS key, credential, service, or paid resource was created. Operational backups, quotas, retention/deletion policy, monitoring, and an integration test against a real dedicated broker database remain required before deployment.

A tenant-scoped storage adapter contract now exists in `sandbox_artifact_store.py`. It derives opaque versioned object keys with HMAC-SHA256 over the authenticated tenant ID and canonical artifact digest; neither tenant ID nor digest appears in the key. The caller cannot supply an arbitrary URL or choose a storage key. Reads recompute the expected key for the authenticated tenant, return a non-enumerating not-found result for cross-tenant access, and decode the exact manifest while verifying its canonical SHA-256. Writes require atomic backend `put_if_absent`; an existing key is accepted only when its bytes exactly match the newly encoded immutable manifest.

The backend is dependency-injected through a narrow protocol (`put_if_absent`, `get`). The included tests use an in-memory fake only; this is not durable storage and is not suitable for deployment. No cloud bucket, credentials, lifecycle policy, DB object-key binding, HTTP upload/download endpoint, or supervisor integration has been created. The HMAC key secret must be provisioned outside the worker, stored in a KMS-backed service configuration, and rotated with an explicit versioned migration plan before production use.

A deterministic byte-level manifest format is now implemented in `sandbox_artifact_manifest.py`. It uses a versioned magic header, a bounded file count, sorted UTF-8 paths, and length-prefixed UTF-8 contents. Decoding rejects malformed/truncated/trailing data, unsorted or duplicate paths, over-limit fields, invalid UTF-8, and any mismatch against the existing canonical project SHA-256. The encoded-size ceiling is derived from the existing 8 MiB content-plus-path budget and per-entry framing overhead. Tests cover deterministic ordering, round-trip fidelity, tampering, truncation, trailing bytes, invalid headers, and path validation.

This closes the ambiguity in how a future object store must serialize the exact manifest before hashing/verification, but it does **not** create an object store or make `artifact_ref` retrievable. There is still no tenant-scoped opaque object key, storage adapter, upload/download API, retention policy, or supervisor integration. Keep the broker unavailable until those components and cross-tenant storage tests exist.


The current enqueue SQL stores `artifact_ref` as the literal `sha256:<digest>`; it is not an object-storage key, signed download reference, or retrievable artifact location. The schema contains no artifact bucket/object locator, and no artifact upload/download adapter or storage lifecycle is implemented. Therefore a supervisor cannot currently retrieve the source files from a job row, even though the design requires it to download and verify the digest. Also, `artifact_sha256()` hashes a canonical sorted sequence of UTF-8 file paths and file contents with length prefixes; it does not hash a ZIP/TAR archive. The manifest validator now rejects more than 500 files, paths longer than 1 KiB, individual files larger than 1 MiB, and total path-plus-content bytes above 8 MiB. It also rejects Unicode control and format characters in paths to reduce cross-platform path spoofing. These are preflight bounds, not a substitute for provider-side upload/download quotas. A future storage adapter must preserve and verify that exact manifest representation, or introduce a separately versioned canonical archive format and update every producer, consumer, and test together. Do not interpret the digest marker as an artifact location, and do not add arbitrary user-controlled URLs as a workaround: that would create an SSRF and cross-tenant access boundary. Before a broker can run, implement a private immutable artifact store and a tenant-scoped opaque object key, with the trusted authenticated API binding that key to the verified tenant and digest. The supervisor must fetch only through that private storage interface, verify the bytes against SHA-256, and never follow arbitrary URLs supplied by a job. Add cross-tenant and malicious-reference negative tests before enabling the path.

## Incomplete broker job lifecycle

The current SQL API migration exposes enqueue, claim, and heartbeat; the follow-up outcome migration adds fenced outcome recording and cleanup finalization. It does not expose cancellation or a recovery operation that coordinates disposable-worker destruction with provider-side reconciliation before any retry. The claim function detects an expired execution lease on the next claim call, clears its database lease identity, increments the fencing revision, and moves the job to `NEEDS_RECONCILIATION` before selecting any new queued job. It never requeues the expired execution. This is quarantine bookkeeping only: it does not stop or destroy the old process/container, so the exact provider resource must still be positively destroyed or reconciled before any retry. Coordinated recovery, cancellation, and supervisor-crash integration tests remain acceptance blockers for a real broker.

### Tenant identity is an adapter responsibility

The SQL enqueue function accepts `p_tenant_id` as an input value and checks it for shape and idempotency consistency; it does **not** authenticate the caller or prove that the caller owns that tenant. A valid-looking tenant ID supplied by an untrusted request body is not an authorization decision. Before any broker API is exposed, a private trusted adapter must authenticate the caller, derive the tenant identity from a server-side session/account mapping, ignore or reject caller-supplied tenant identifiers, and invoke the SQL function with the derived value. Only that adapter may hold the `sandbox_broker_api` database credential. Never expose the database role or SECURITY DEFINER function directly to generated workers, browser clients, or user-controlled code. Add cross-tenant authorization tests at the adapter boundary; SQL idempotency checks alone do not provide tenant isolation. The adapter and its authenticated identity mapping are not implemented yet, so the current SQL functions are not a public or production-ready API.

The separate `CLEANUP_PENDING` lease functions have the same external-side-effect limitation: a database fencing revision prevents an expired supervisor from updating the row, but it cannot stop that supervisor from continuing an already-issued provider API request. The cleanup-claim SQL now quarantines any expired, previously held cleanup lease as `NEEDS_RECONCILIATION` and does not automatically issue another cleanup attempt. This is intentionally conservative: only jobs with no outstanding cleanup lease can be newly claimed. The quarantine is not proof that the provider resource still exists or was destroyed; an operator or future reconciliation adapter must inspect the exact persisted provider-resource identity and obtain a provider-backed destroy/read-after-write receipt before safely scheduling another attempt or finalizing cleanup. The current schema still lacks that resource identity and receipt, and the SQL does not implement a provider adapter or prove provider-side idempotency. Its lease is coordination metadata, not a kill switch for an in-flight network request. Add crash/timeout tests around provider calls before enabling automated reconciliation or cleanup retries.

## Current implementation boundary

The isolated runner itself remains unimplemented. The Grox orchestrator now calls a fail-closed QA contract before requesting a Discord token and verifies the returned proof against a deterministic SHA-256 digest again immediately before GitHub publication. The contract accepts only a PASSED result for the exact artifact with explicit worker-isolation, required-checks, and cleanup confirmations. Because no remote runner adapter is configured, the current implementation intentionally blocks generated-project publication and deployment. Existing sandbox-broker SQL migration files alone do not prove that an isolated execution service, worker image, runtime policy, or publication integration exists. The cleanup-claim migration requires a separately provisioned `public.sandbox_broker_jobs` base table and the `sandbox_broker_api`, `sandbox_broker_worker`, and `sandbox_broker_supervisor` roles; those prerequisites are not created by the current repository migrations. Its preflight now fails before schema mutation if they are absent. Do not apply it to the production Grox database, and do not enable a production publication gate until the broker base schema, worker, and controls have been independently tested.


## Fenced outcome and cleanup finalization SQL

The follow-up migration `20261231h_sandbox_broker_outcome_finalize.sql` adds two supervisor-only functions. `sandbox_broker_record_outcome` accepts a candidate only against the current RUNNING lease token, fencing revision, unexpired lease, and exact stored artifact SHA-256; it moves the job to `CLEANUP_PENDING`, stores a bounded structured candidate, and clears the execution lease. A candidate marked PASSED must already carry positive isolation, test, and health proof. This function does not mark a job terminal or publishable.

`sandbox_broker_finish_cleanup` requires the live cleanup lease token and revision, but its success path is deliberately disabled: even `p_cleanup_succeeded = TRUE` is rejected before the row is read because a supervisor-supplied boolean is not authenticated provider evidence. The only reachable finalization path moves the job to `NEEDS_RECONCILIATION`, records `cleanup_succeeded = false`, requires manual review, and preserves the original candidate. Consequently, this migration cannot currently produce a terminal `PASSED` job. Re-enabling success requires a durable provider receipt authenticated by a trusted adapter and bound to the exact provider account, resource, create/destroy operation, job, tenant, attempt, and artifact digest; structural JSON validation or a supervisor assertion is insufficient. The SQL does not itself destroy a container or prove provider-side deletion. No migration has been applied to production, and no broker runtime or authenticated HTTP adapter exists yet.


## Expired execution lease recovery: fail closed

An expired `RUNNING` lease is not proof that its generated-code process or container has stopped. The broker must not simply move that job back to `QUEUED`, increment an attempt, or allow another worker to execute the same artifact: the old process may still be alive and may still hold filesystem, process, or network resources.

The current durable job schema does not yet store a provider-scoped runtime resource identity or a verified destroy receipt. Therefore an expired execution lease cannot currently be reconciled automatically. It must remain unavailable for another claim and be surfaced for manual reconciliation; no retry is safe until the supervisor can identify the exact runtime resource, positively confirm its destruction (or quarantine it under an explicit incident procedure), and persist that evidence against the job and fencing revision.

Before implementing automatic recovery, add a narrowly scoped durable runtime record with provider, immutable resource identity, creation operation identity, and destroy/reconciliation evidence. Bind it to the job ID, tenant, artifact digest, and execution attempt. A stale worker's heartbeat and outcome calls must remain fenced out after lease expiry. A new attempt may be queued only after the previous runtime is positively reconciled; timeout alone is never a cleanup proof.


## Provider-resource identity and reconciliation contract (required before retries)

The current broker schema stores job and lease identity, but it does not persist the identity of the external worker/container resource or a provider-backed destroy receipt. A cleanup lease and its fencing revision protect database writes only; they do not cancel an in-flight provider request. Therefore an expired lease, timeout, lost response, or supervisor crash is an ambiguous external side effect, not evidence that deletion failed or succeeded.

Before implementing automated cleanup retry or reconciliation, persist the following fields (or an equivalently reviewed normalized record) in the dedicated broker database:

- provider_name and provider_account_scope: fixed allowlisted provider and non-secret account/region scope; never credentials.
- provider_resource_id: exact opaque resource identifier returned by the provider, bound immutably to one broker job and one attempt. Do not accept a caller-supplied arbitrary URL or infer identity from a display name.
- provider_create_operation_id: provider operation/request identifier for the create call, where supported; record it before treating creation as complete.
- resource_attempt_number and artifact_sha256: bind the resource to the exact attempt and immutable artifact digest.
- destroy_operation_id, destroy_requested_at, and destroy_deadline_at: durable identity and bounds for the one destroy operation.
- reconciliation_state and a bounded reconciliation_revision: explicit states such as NOT_REQUIRED, DESTROY_REQUESTED, DESTROY_UNKNOWN, ABSENCE_CONFIRMED, and MANUAL_REVIEW.
- A bounded provider receipt containing provider name/account scope, exact resource ID, operation ID, observed state, observation time, and adapter verification metadata. Store no bearer token, secret, arbitrary response body, or unbounded logs.

The trusted provider adapter—not the worker and not an untrusted request body—must obtain and validate the resource ID and receipt. It must bind each receipt to the broker job, tenant, attempt, and artifact digest; reject cross-account or cross-job resource IDs; and perform read-after-write reconciliation against the provider's authoritative resource API. A plain boolean such as destroy_succeeded=true supplied by a supervisor is not sufficient evidence.

Required state transitions:

1. Persist the exact resource identity and create-operation identity before starting cleanup.
2. Persist DESTROY_REQUESTED and a unique destroy-operation identity before making the provider delete call.
3. If the provider gives an authoritative absence/deleted response, persist a verified receipt and move to ABSENCE_CONFIRMED.
4. If the call times out, the supervisor crashes, the response is malformed, or provider state cannot be read, move to DESTROY_UNKNOWN / MANUAL_REVIEW; do not issue another delete or create a replacement worker.
5. A later reconciliation process may query only the stored provider/account/resource identity. It may mark absence confirmed only with a fresh authenticated provider observation bound to that exact identity.
6. A new cleanup attempt is permitted only after reconciliation proves the prior operation is no longer in flight and the exact resource still exists in a state for which another delete is safe, or proves the resource absent. If the provider cannot establish those facts, remain quarantined for manual review.
7. Final QA success requires the verified absence receipt for the exact resource created for that attempt. Database lease expiry or a supervisor assertion alone can never satisfy cleanup proof.

### Current retry API limitation

sandbox_broker_schedule_cleanup_retry is currently fail-closed: it validates the request shape and then raises an explicit disabled error before mutating the job row. It does not accept provider-resource identity, a provider operation ID, or an authenticated reconciliation receipt, so it cannot safely schedule a retry. Keep this function disabled until the durable evidence contract above is implemented and the function requires an authenticated, exact-resource reconciliation receipt bound to the job, tenant, attempt, and artifact digest. Add negative tests for timeout, lost response, stale supervisor, cross-tenant resource ID, mismatched attempt/digest, and a still-running provider operation.


## Provider evidence validator boundary

The `provider_resource_evidence.py` module defines strict, secret-free schemas for immutable resource identity and provider destroy receipts. It rejects mismatches in provider, account scope, resource ID, create operation, job, tenant, attempt, and artifact digest; it also rejects unknown fields and timezone-naive observations. This is structural validation only: it does not authenticate a provider, prove a receipt was issued by a provider, or make the broker runtime safe to enable. Only a trusted provider adapter may populate the receipt after authenticated authoritative read-after-write verification. The broker SQL lifecycle is not yet wired to these records, and no automated cleanup retry may rely on this module alone.
