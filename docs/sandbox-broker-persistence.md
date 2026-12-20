# Sandbox broker persistence boundary

## What is included

- `sandbox_broker_auth.py` authenticates a bounded job request with Ed25519.
  The signature is domain-separated and binds the selected key ID.
- `sandbox_broker_protocol.py` validates request fields, time windows,
  fingerprints, and legal state transitions.
- `sandbox_broker_postgres.py` is an asyncpg-pool persistence adapter.
  It creates the job row, consumes its tenant-scoped nonce, and reserves the
  tenant-scoped idempotency key in one PostgreSQL transaction.
- `migrations/20261220_sandbox_broker_jobs.sql` defines the required table,
  uniqueness constraints, and record/column consistency checks.

## Acceptance semantics

1. Authenticate the signed envelope before calling the store.
2. Call `accept_request(validated_request)`.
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
database. The SQL file must be reviewed and applied manually to a dedicated
broker database only after explicit approval. Do not apply it to Grox's
production database as part of this PR.

The persistence unit tests use an in-memory fake asyncpg-compatible connection.
They verify adapter decisions and transaction-shaped control flow, but they do
not prove PostgreSQL locking, constraint behavior, crash recovery, or concurrent
transaction semantics. Before production use, add integration tests against a
disposable PostgreSQL instance covering simultaneous idempotency submissions,
nonce races, rollback on constraint violation, and revision compare-and-swap.

## Remaining production requirements

- provision a separate broker service and dedicated PostgreSQL database;
- provision and rotate signing keys through a secret manager;
- atomically enforce tenant authorization at the authenticated API boundary;
- add bounded queue admission, quotas, cancellation, worker leases, heartbeats,
  and crash recovery;
- apply and verify the migration in a disposable integration environment;
- implement the disposable microVM boundary and independently verify cleanup;
- retain nonce/idempotency records for a policy-defined period and prevent
  replay even after job-result archival;
- wire the broker to Grox only after independent security review and explicit
  approval.

No generated customer code is run by this adapter or by the current CI suite.
