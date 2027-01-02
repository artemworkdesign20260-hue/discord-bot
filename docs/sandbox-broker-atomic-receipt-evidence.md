# Atomic Worker and Provider receipt evidence

Dedicated broker database only. NEVER apply proposed receipt-evidence changes to Grox production Neon.

## Current boundary

`verify_worker_and_cleanup_receipts` validates the Worker and Provider Ed25519 signatures, validates their assignment claims, and atomically consumes both replay identities through `sandbox_broker_consume_receipt_nonces`. The returned immutable `VerifiedWorkerReceipt` retains the exact canonical payload bytes and decoded signatures.

That is still not durable evidence. The nonce function stores only replay identities. The verifier and the nonce store are separate application calls, and no evidence row is currently committed with the nonce rows. The Supervisor outcome flow does not yet invoke the verifier. PASSED must remain rejected.

## Required atomic persistence contract

The next database migration should add a dedicated append-only table, provisionally named `sandbox_broker_verified_receipt_pairs`, owned by `sandbox_broker_receipt_owner`. One row represents one Worker/Provider pair and contains:

- the exact immutable assignment identity: job, tenant, attempt, Worker, lease revision, artifact digest, platform, QA profile, runner image digest, assignment timestamp, and lease deadline;
- Worker and Provider purpose, issuer, key ID, and receipt ID;
- exact canonical UTF-8 JSON payload bytes for each receipt;
- exact 64-byte Ed25519 signature bytes for each receipt;
- SHA-256 digests of the canonical payload bytes;
- verified-at timestamp and bounded receipt expiry.

The table must be append-only (UPDATE, DELETE, and TRUNCATE rejected), uniquely bind one evidence pair to a job attempt and assignment revision, and have no direct runtime table grants. The cleanup/outcome function owner may receive SELECT only after the table shape and trust boundary are validated.

## Single database operation

Add a narrowly scoped SECURITY DEFINER function for the Supervisor to persist one verified pair. It must, in one PostgreSQL transaction:

1. Validate argument types, exact receipt pair cardinality, size limits, identifiers, digest formats, and expiry bounds.
2. Parse the supplied canonical payload bytes as JSON and check that receipt identities, issuer/key IDs, job, tenant, attempt, Worker, lease revision, artifact, QA profile, and runner image agree with the supplied assignment tuple.
3. Lock both active trusted-key rows in deterministic order and fail if either key is missing, expired, or revoked. Migration Q makes key identity and public-key bytes immutable, preventing same-ID key replacement.
4. Verify that the assignment tuple matches the immutable `sandbox_broker_worker_assignments` ledger.
5. Insert both replay nonce rows and the evidence pair row atomically. Any replay conflict or evidence uniqueness conflict must roll back both nonce inserts and the evidence insert; return a fail-closed result.
6. Retain the exact bytes supplied by the verifier. Never reconstruct signed bytes from JSONB, because JSONB serialization is not the signed canonical byte sequence.

The SQL function cannot independently verify Ed25519 with the current database design. Its caller is therefore the trusted Supervisor process, which must invoke it only after successful cryptographic verification. This limitation must be explicit in function comments and tests; the function is not a public receipt-verification endpoint. Runtime roles other than the Supervisor must not be able to execute it.

## Application integration

Add a dedicated adapter method that accepts only a `VerifiedWorkerReceipt` plus its two replay identities and calls the single database function. Update the verifier's production adapter path to use this atomic method; preserve the generic replay-store protocol only for isolated unit-test fakes if needed. The production adapter must not fall back to nonce-only consumption if evidence persistence is unavailable.

The Supervisor must obtain the exact current assignment and configured Provider issuer, parse bounded receipt envelopes, verify both signatures, then persist the pair. Any missing receipt, trust-registry outage, replay, assignment mismatch, or evidence-store failure must leave the job non-publishable and fail closed.

## Outcome and publication remain separate

Do not enable PASSED merely because a Worker receipt says PASSED or because a Provider receipt says DELETED. A later outcome migration must require the persisted evidence pair and the current assignment in the same transaction that records the outcome candidate. A further Provider lifecycle implementation must establish a resource identity before execution and independently verify absence/read-after-delete before cleanup can be authoritative. Signed assertions alone are not proof that the resource is actually gone.

Until those later steps are implemented and tested, the existing unconditional PASSED rejection and publication gate remain in place.

## Required tests before enabling the migration

- exact byte-for-byte payload and signature persistence for both issuers;
- malformed/noncanonical/oversized payload rejection;
- assignment tuple mismatch for every ledger field;
- missing, revoked, expired, or rotated key rejection;
- concurrent replay calls: exactly one evidence pair and exactly two nonce rows;
- duplicate pair insert rolls back nonce insertion;
- concurrent key revocation waits for the evidence transaction;
- append-only UPDATE/DELETE/TRUNCATE protection;
- Supervisor can execute the function but cannot read or mutate evidence tables directly;
- API and Worker cannot execute the function or access the evidence table;
- cleanup/outcome owner receives SELECT only, not write privileges;
- failure injection proves no partial nonce/evidence state;
- no test or migration touches production Neon.

This document is a design contract, not a claim that the table, function, or Supervisor integration already exists.

## Implementation prerequisite: complete assignment snapshot

The current Python `WorkerAssignment` value contains job ID, tenant ID, attempt count, Worker ID, lease revision, artifact digest, QA profile, and runner-image digest. It does **not** contain the assignment ledger's `platform`, `assigned_at`, or `lease_deadline_at` values. The immutable PostgreSQL ledger does contain all three. Therefore the proposed evidence function must not treat the current dataclass as a complete authoritative assignment snapshot, and it must not accept caller-supplied timestamps as proof of the ledger values.

Before implementing the persistence function, add a Supervisor-side authoritative assignment lookup that returns the complete ledger tuple from `sandbox_broker_worker_assignments` (or extend the trusted assignment object with those values from that lookup). The SQL persistence function must compare the complete tuple against the immutable ledger inside its own transaction, including platform, assigned timestamp, and lease deadline. It must also lock the current job row and confirm that the assignment is still the current attempt/Worker/revision before accepting evidence. A lookup performed only in Python before the persistence call is insufficient because assignment state could change between lookup and insert.

The Worker and Provider signed payloads do not currently include `assigned_at` or `lease_deadline_at`. That is acceptable only if the database function binds the receipt's existing identity fields to the complete authoritative ledger row and stores the complete ledger tuple alongside the exact signed bytes. Do not silently add unsigned envelope metadata to the evidence record as if it were signed.

## Integration ordering and failure semantics

The verifier currently accepts a generic replay-store protocol and calls `consume_many`. Production must be changed to require a persistence-capable adapter for this receipt path; it must not silently fall back to nonce-only consumption when the adapter lacks the atomic evidence method. Unit-test fakes may implement the same persistence contract. The verified pair should be constructed only after both signatures and all structural/time/binding checks pass, then submitted once to the database function. A false result or database exception must fail closed. No nonce row may survive unless the corresponding evidence pair was committed in the same SQL function transaction.

The Supervisor currently exposes claim, assignment, launch authorization, and heartbeat primitives only. It has no receipt-ingestion method. The eventual method must take bounded raw Worker and Provider envelopes, obtain the authoritative assignment snapshot and configured Provider issuer, invoke the verifier with the production trust adapter, and return a non-authoritative verified-evidence receipt. It must not call the outcome function or publish artifacts as a side effect. A separate outcome transaction must consume the persisted evidence pair while confirming that the assignment remains current.

## Current assignment lookup (migration R)

Migration `20270102r_sandbox_broker_current_assignment_lookup.sql` adds a Supervisor-only SECURITY DEFINER lookup that returns the complete current assignment tuple from the immutable ledger: job, tenant, attempt, Worker, lease revision, artifact digest, platform, QA profile, runner image digest, assignment timestamp, and lease deadline. It joins that ledger row to the current RUNNING job tuple and requires a live execution lease/deadline. The function is owned by the existing read-only cleanup owner; the Supervisor receives EXECUTE only and no direct table access.

The Python `PostgresBrokerSupervisor.lookup_current_worker_assignment()` adapter validates the returned JSONB shape, identity, digest formats, platform/profile, and timezone-aware timestamps. The result is deliberately a read snapshot, not an authorization or proof of receipt validity. It can become stale immediately after lookup. The future evidence-persistence function must independently re-check the entire assignment tuple and current job state inside the same transaction that stores both signed receipts and consumes their nonce pair. This lookup alone does not close that race and does not enable PASSED.

## Atomic evidence persistence implementation (migration S)

Migration `20270102s_sandbox_broker_atomic_receipt_evidence.sql` now defines the append-only `sandbox_broker_verified_receipt_pairs` table and the Supervisor-only `sandbox_broker_persist_verified_receipt_pair` function.

The function accepts the full assignment snapshot plus the exact canonical Worker/Provider payload bytes and 64-byte Ed25519 signatures. It parses and validates the payload identity/shape/time windows, locks the current job row, compares every assignment field against both the live job and immutable assignment ledger, locks both active trusted key rows against concurrent revocation, and then inserts the two nonce rows and evidence row in one PostgreSQL function transaction. A replay or evidence uniqueness conflict rolls back the nonce inserts and returns false. SHA-256 digests are computed from the exact stored bytes with pgcrypto. The evidence table rejects UPDATE, DELETE, and TRUNCATE; only the cleanup owner can inspect it, and only the Supervisor can execute the persistence function.

The Python PostgreSQL adapter now has an atomic-only `persist_verified_pair` method. The receipt verifier prefers that method and refuses a nonce-only adapter marked as requiring production atomic evidence. Both Python verification and the SQL persistence function also constrain Worker/Provider receipt issuance to the authoritative assignment lifetime, allowing only the configured clock-skew tolerance. The legacy `consume_many` path remains only for isolated unit-test fakes. `WorkerAssignment` can carry the platform and timezone-aware assignment/deadline values; the production adapter refuses to persist unless both timestamps are present.

**Trust boundary:** PostgreSQL does not verify Ed25519 signatures. The function is deliberately callable only by the trusted Supervisor, which must verify both signatures first. SQL then binds the verified bytes to current assignment and trusted-key state. This is not a public receipt-verification endpoint. The Supervisor now exposes `ingest_worker_receipts()` to fetch the current authoritative assignment, parse bounded raw envelopes, verify both signatures, and require the atomic adapter. It returns a non-authoritative verified-evidence receipt and does not record an outcome, finalize cleanup, or publish artifacts.

The independent Provider resource lifecycle and authoritative read-after-delete/absence proof are still absent. A signed `DELETED` assertion is not proof of actual resource absence, so PASSED outcome and publication remain fail-closed.
