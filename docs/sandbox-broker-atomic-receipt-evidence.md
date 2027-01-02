# Atomic Worker and Provider receipt evidence

Dedicated broker database only. NEVER apply proposed receipt-evidence changes to Grox production Neon.

## Implemented boundary

`verify_worker_and_cleanup_receipts` validates the Worker and Provider Ed25519 signatures, validates their assignment claims and time windows, and constructs an immutable `VerifiedWorkerReceipt` retaining the exact canonical payload bytes and decoded signatures.

The Supervisor now obtains the authoritative current assignment snapshot from the broker database, parses bounded raw envelopes, invokes the verifier, and requires the production atomic-evidence adapter. The PostgreSQL adapter calls `sandbox_broker_persist_verified_receipt_pair`; it has no nonce-only fallback.

Migration R provides the Supervisor-only current-assignment lookup. Migration S provides an append-only evidence table and a SECURITY DEFINER persistence function. That function re-locks the live job row, compares the full assignment against both the current job and immutable assignment ledger, locks both active trusted keys against concurrent revocation, then inserts both replay nonce rows and the exact signed evidence pair in one transaction. A replay or uniqueness conflict rolls back the complete pair. The database computes SHA-256 digests over the exact stored bytes.

The SQL function does not verify Ed25519 signatures. Only the trusted Supervisor role may call it, and the Supervisor must complete cryptographic verification first. The evidence row records authenticated signed claims; it does not prove that a Provider resource was actually destroyed. The `VerifiedWorkerReceipt.provider_receipt_issued_at` field records only the Provider receipt's signed issuance time; it is deliberately not named or exposed as a cleanup-observation timestamp.

## Provider resource lifecycle: still blocked

`provider_resource_evidence.py` currently contains strict identity/receipt data models and shape/binding validators only. It deliberately does not authenticate Provider API responses. There is no concrete Provider lifecycle adapter yet, no authoritative per-attempt resource record created before execution, and no authenticated read-after-delete check wired into the Supervisor.

Before cleanup can become authoritative, a trusted Provider adapter must:
1. Persist the exact Provider account scope, resource type/ID, create-operation ID, job/tenant/attempt, and artifact digest before Worker execution begins.
2. Delete only that exact persisted resource under a narrowly scoped dedicated QA account; never infer a resource ID from a name or user-supplied receipt.
3. Query the Provider's authoritative API after deletion and verify that the same resource ID in the same account scope is absent. A timeout, permission error, eventual-consistency response, unknown resource, or mismatched identity must remain inconclusive and fail closed.
4. Produce a verification record bound to the exact resource identity, destroy operation, and observation time. A Worker or Provider-signed `DELETED` claim alone is not sufficient.
5. Persist that independent observation with the signed receipt pair and require it in the final outcome transaction.

The Provider must be selected and its dedicated QA account/resource lifecycle contract established before implementing a concrete adapter. The current Render deployment helpers are not a sandbox-resource deletion/absence verifier; do not treat them as one. Their pure observation classifier now requires the complete previously verified service identity record (including workspace ID) and the authenticated credential's workspace ID to match exactly; a boolean assertion alone cannot establish prior identity. This is a fail-closed classifier, not a database lookup or proof that a caller supplied authentic persisted data. A future integration must load that record from the dedicated broker database and derive credential scope from the authenticated Render client.


### Required resource-identity ledger boundary

The current atomic receipt-pair table stores only the Provider receipt's `resource_id` alongside the signed payload. It does not persist a separately authoritative resource identity containing all of: provider name, account/workspace scope, resource type, resource ID, create-operation ID, job ID, tenant ID, attempt number, and artifact digest. The Python `ProviderResourceIdentity` dataclass validates that complete tuple, but it is not yet durably recorded by the broker before a create request.

Do not infer the missing fields from a Worker/Provider receipt or from a caller-supplied object after the fact. A future provider integration must first persist a create-intent record under the current fenced assignment, then call the provider with a stable idempotency key where supported, then bind the authenticated create response to that intent. Deletion must use only that persisted tuple. A separate authenticated read-after-delete must verify the exact provider, account scope, resource type, and resource ID; ambiguous responses, account mismatch, or unavailable APIs remain UNKNOWN and require reconciliation.

This ledger and lifecycle are intentionally not implemented in this change: the provider and an isolated QA account/resource scope have not been selected. Render deployment-service observation is not a substitute for a sandbox runtime provider.

## Outcome and publication remain separate

The SQL outcome function still rejects `PASSED` unconditionally. Do not enable PASSED merely because the Worker receipt says PASSED or the Provider receipt says DELETED. A later outcome migration must require both the persisted signed evidence pair and the independent Provider absence proof, while re-checking the current assignment and execution lease in the same transaction that records the outcome candidate.

Until the Provider lifecycle and final outcome transaction are implemented and tested, the job remains non-publishable. Failure outcomes may be recorded only under the existing assignment/lease fencing. No deployment, production migration, or publication is authorized by this design.

## Validation

At commit `70aa3d13b4fa77a27ef53abb4ac766dafe8e345f`, generated-project validation passed **1,026 tests on Python 3.12 and 1,026 tests on Python 3.14**. Both syntax-check workflows also passed, including compilation of every Python module. The suite uses a dedicated ephemeral PostgreSQL 16 service and an explicit test DSN. PostgreSQL integration coverage includes atomic evidence insertion as the actual Supervisor role, exact byte/signature persistence, replay rollback, stale-assignment rejection, revoked-key rejection, append-only triggers, least-privilege ACLs, and a concurrent Provider-key revocation race. The race test holds the accepted receipt transaction after its key locks are acquired and confirms that a concurrent revocation waits until commit. Render observation adapter tests use mocked API responses; no live Render API operation was performed.

These CI results validate the code and migration against an isolated test database only. They do not establish that a dedicated production broker database exists or that the Provider lifecycle is deployed.

## Current assignment lookup (migration R)

Migration `20270102r_sandbox_broker_current_assignment_lookup.sql` adds a Supervisor-only SECURITY DEFINER lookup that returns the complete current assignment tuple from the immutable ledger: job, tenant, attempt, Worker, lease revision, artifact digest, platform, QA profile, runner image digest, assignment timestamp, and lease deadline. It joins that ledger row to the current RUNNING job tuple and requires a live execution lease/deadline. The function is owned by the existing read-only cleanup owner; the Supervisor receives EXECUTE only and no direct table access.

The Python `PostgresBrokerSupervisor.lookup_current_worker_assignment()` adapter validates the returned JSONB shape, identity, digest formats, platform/profile, and timezone-aware timestamps. The result is deliberately a read snapshot, not an authorization or proof of receipt validity. It can become stale immediately after lookup. Migration S closes that lookup-to-insert race by independently re-checking the entire assignment tuple and current job state while holding the job row lock in the same transaction that stores both signed receipts and consumes their nonce pair. This still does not enable PASSED.

## Atomic evidence persistence implementation (migration S)

Migration `20270102s_sandbox_broker_atomic_receipt_evidence.sql` now defines the append-only `sandbox_broker_verified_receipt_pairs` table and the Supervisor-only `sandbox_broker_persist_verified_receipt_pair` function.

The function accepts the full assignment snapshot plus the exact canonical Worker/Provider payload bytes and 64-byte Ed25519 signatures. It parses and validates the payload identity/shape/time windows, locks the current job row, compares every assignment field against both the live job and immutable assignment ledger, locks both active trusted key rows against concurrent revocation, and then inserts the two nonce rows and evidence row in one PostgreSQL function transaction. A replay or evidence uniqueness conflict rolls back the nonce inserts and returns false. SHA-256 digests are computed from the exact stored bytes with pgcrypto. The evidence table rejects UPDATE, DELETE, and TRUNCATE; only the cleanup owner can inspect it, and only the Supervisor can execute the persistence function.

The Python PostgreSQL adapter now has an atomic-only `persist_verified_pair` method. The receipt verifier prefers that method and refuses a nonce-only adapter marked as requiring production atomic evidence. Both Python verification and the SQL persistence function also constrain Worker/Provider receipt issuance to the authoritative assignment lifetime, allowing only the configured clock-skew tolerance. The legacy `consume_many` path remains only for isolated unit-test fakes. `WorkerAssignment` can carry the platform and timezone-aware assignment/deadline values; the production adapter refuses to persist unless both timestamps are present.

**Trust boundary:** PostgreSQL does not verify Ed25519 signatures. The function is deliberately callable only by the trusted Supervisor, which must verify both signatures first. SQL then binds the verified bytes to current assignment and trusted-key state. This is not a public receipt-verification endpoint. The Supervisor now exposes `ingest_worker_receipts()` to fetch the current authoritative assignment, parse bounded raw envelopes, verify both signatures, and require the atomic adapter. It returns a non-authoritative verified-evidence receipt and does not record an outcome, finalize cleanup, or publish artifacts.

The independent Provider resource lifecycle and authoritative read-after-delete/absence proof are still absent. A signed `DELETED` assertion is not proof of actual resource absence, so PASSED outcome and publication remain fail-closed.
