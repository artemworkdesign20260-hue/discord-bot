# Active order ownership and crash recovery

## Status

Design proposal only. This document does not change runtime behavior or the live Neon schema.

## Problem

The current startup recovery in `initialize_database()` changes every row in
`WAITING_TZ` or `IN_PROGRESS` to `INTERRUPTED`. It cannot distinguish an
abandoned order from an order still being processed by another Grox instance.
Separately, `save_order()` writes a whole JSON snapshot and protects several
terminal/recovery states, but does not fence stale writers while an order is
still active.

A process-wide `asyncio.Lock` is insufficient because it does not coordinate
separate Render instances. A short PostgreSQL advisory lock around startup
cleanup is also insufficient: it does not prove that an individual worker
still owns an order while it performs long external work.

## Proposed database ownership record

Add nullable columns to `grox_orders` through an owner-run, versioned migration:

- `lease_owner`: opaque UUID identifying one worker incarnation.
- `lease_generation`: monotonically increasing BIGINT fencing token.
- `lease_expires_at`: timestamp after which another worker may attempt takeover.

The owner UUID must be newly generated per worker incarnation (not just per
order) and must never be treated as an authentication secret. The generation
is the fencing value; every claim/takeover increments it atomically.

## Claim protocol

1. A worker attempts one atomic UPDATE for a specific order.
2. Claim succeeds only for an eligible active row whose lease is absent or
   expired, and whose status is still eligible.
3. The UPDATE sets owner, expiry, and increments generation, returning the
   new generation.
4. A worker that did not receive a returned row owns nothing and must not
   process the order.
5. The startup path must stop blanket-updating active statuses. It should
   inspect expired/unowned leases and make only a guarded transition for rows
   whose ownership has actually expired.

A malformed row with a non-null owner but a null expiry is not claimable;
treat it as an integrity fault and investigate rather than assuming it is
abandoned.

A lease claim and its status transition must happen in the same SQL statement
or transaction. A read followed by a separate write is not safe.

## Renewal and fencing

- Renew periodically, well before expiry, using a conditional UPDATE matching
  `order_id + lease_owner + lease_generation`.
- If renewal affects zero rows, ownership is lost. The worker must cancel its
  order task and must not persist further state or begin new external side
  effects.
- Every order write must include the same owner and generation predicates.
  Whole-snapshot writes must not be allowed to overwrite a row owned by a
  newer generation.
- Release is conditional on the same owner and generation; it must not clear a
  lease acquired by a successor.
- Lease expiry checks and deadline calculations use PostgreSQL `clock_timestamp()`, not transaction-start `NOW()` or worker clocks. This matters when a statement waits on a row lock: transaction-start time can be stale by the time PostgreSQL rechecks the row.

## External side effects

A database lease cannot make a Discord, GitHub, or Render request atomic with
a Neon write. A worker can lose its lease after checking it but before an
external service accepts a request.

Therefore:
- Persist deterministic request identity before a side effect where possible.
- Reconcile ambiguous outcomes with read-only provider queries before retrying.
- Keep existing exact Render identity/commit verification.
- Use Discord nonce/history reconciliation as best-effort duplicate reduction,
  not as an exactly-once guarantee.
- Do not claim exactly-once delivery unless the external provider offers and
  enforces a durable idempotency key for that operation.

## Required tests before runtime adoption

### PostgreSQL concurrency tests

1. Two connections race to claim one unleased order: exactly one receives a
   lease.
2. A second connection cannot claim an unexpired lease.
3. An expired lease can be taken over and its generation increases.
4. The old owner cannot renew, release, or save after takeover.
5. The new owner can renew and save using the new generation.
6. A stale startup recovery cannot interrupt an unexpired active lease.
7. A crash simulation (connection close) followed by expiry permits takeover.
8. Concurrent claim and terminal transition cannot resurrect or downgrade a
   terminal order.

### Worker lifecycle tests

1. Renewal task starts before external work and is cancelled on every exit path.
2. Renewal failure/lost fencing token cancels the worker.
3. Cancellation does not let a stale `finally` block overwrite the successor.
4. Shutdown waits for worker cancellation without releasing another worker's
   lease.
5. Pool exhaustion or temporary Neon errors fail closed: no unowned processing.

### Rollout requirements

1. Add columns and narrowly scoped runtime grants in a separate owner-run
   migration; do not rely on runtime `ALTER TABLE`.
2. Deploy code that can read both legacy rows and lease-aware rows.
3. Stop blanket startup interruption only when lease claim/renew/fencing is
   active and tested.
4. Backfill or safely classify legacy active rows before enabling automatic
   takeover.
5. Observe claim conflicts, renew failures, expirations, and stale-write
   rejections before considering the rollout complete.

## Explicit non-goals

- No live Neon migration or production SQL.
- No Render service, environment, secret, or deployment changes.
- No automatic lease takeover based only on process-local state.
- No assumption that lease ownership alone makes external API calls exactly
  once.
