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
