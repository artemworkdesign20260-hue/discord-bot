# Sandbox broker persistence boundary

## What is included

- `sandbox_broker_auth.py` authenticates a bounded job request with Ed25519.
  The signature is domain-separated and binds the selected key ID.
- `sandbox_broker_protocol.py` validates request fields, time windows,
  fingerprints, and legal state transitions.
- `sandbox_broker_postgres.py` is an asyncpg-pool persistence adapter.
  It creates the job row, consumes its tenant-scoped nonce, and reserves the
  tenant-scoped idempotency key in one PostgreSQL transaction.
- `sandbox_broker_service.py` composes signature verification and durable
  acceptance. It requires an authenticated tenant identity from the caller,
  checks that the signing key is registered to that tenant and that the signed
  payload names that same tenant, then persists it.
- `migrations/20261220_sandbox_broker_jobs.sql` defines the required table,
  uniqueness constraints, and record/column consistency checks.

## Acceptance semantics

1. Authenticate the transport principal and derive its tenant ID outside the
   request body (for example, from a verified mTLS client identity).
2. Call `accept_signed_request(..., authenticated_tenant_id=...)`.
3. The service verifies the Ed25519 envelope, binds its tenant to the
   authenticated principal, then calls `accept_request(validated_request)`.
3. A new request returns `(record, True)`.
4. A retry with the same tenant, idempotency key, and fingerprint returns the
   original record with `created=False`; it does not enqueue a second job.
5. Reusing an idempotency key with a different fingerprint raises
   `BrokerIdempotencyConflict`.
6. Reusing a tenant-scoped nonce for another job, or colliding with an existing
   job ID, raises `BrokerReplayError`.
7. State transitions lock the row, validate the pure state machine, and update
   only the expected revision. A stale revision raises
   `BrokerRevisionConflict`.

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
nonce races, row-locked revision transitions, tenant scoping, and database
record constraints. Its results must be green on both supported Python versions
before this adapter is considered verified. These tests still do not prove
production deployment safety, crash recovery across a broker fleet, or
operational failover.

The request fingerprint is an unkeyed consistency check, not a cryptographic
defense against an attacker who can rewrite the database; the database remains
a trusted component and signed request authentication is performed before
persistence.

## Remaining production requirements

- provision a separate broker service and dedicated PostgreSQL database;
- provision and rotate signing keys through a secret manager;
- atomically enforce tenant authorization at the authenticated API boundary;
- add a global bounded queue, cancellation, worker leases, heartbeats, and
  crash recovery; the current per-tenant active-job cap is admission control,
  not a complete global queue or worker scheduler;
- apply and verify the migration in a disposable integration environment;
- implement the disposable microVM boundary and independently verify cleanup;
- retain nonce/idempotency records for a policy-defined period and prevent
  replay even after job-result archival;
- wire the broker to Grox only after independent security review and explicit
  approval.

No generated customer code is run by this adapter or by the current CI suite.
