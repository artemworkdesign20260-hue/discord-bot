# Supervisor cleanup lease and retry persistence design

Status: design proposal only. This document adds no executable code, schema,
credentials, provider integration, or production behavior.

## Current verified boundary

The current supervisor client calls only
`sandbox_broker_list_cleanup_pending`. It returns bounded metadata using a
keyset cursor and does not claim work. Two supervisors can therefore receive
the same job concurrently. The provider cleanup adapter is a pure contract;
its timeout and backoff helpers do not persist attempts or schedule work.
There is no durable provider resource identity or independent provider
observation registry. Jobs in `CLEANUP_PENDING` remain quota-active.

## Why a separate cleanup lease is required

The worker lease is deliberately cleared during the transition to
`CLEANUP_PENDING`. Reusing worker lease columns would blur two trust
boundaries and could allow an execution worker to regain ownership of cleanup.
Add a distinct supervisor lease with its own owner, token hash, expiry, attempt
counter, next-attempt timestamp, and last-attempt metadata. The supervisor
lease coordinates cleanup attempts; it is not evidence that a provider
resource has stopped.

## Proposed durable scheduling fields

On the job or a dedicated cleanup-task row, persist:

- `cleanup_attempt_count`: nonnegative count incremented atomically on claim;
- `cleanup_next_attempt_at`: absolute UTC due time, indexed for due work;
- `cleanup_lease_owner`: bounded supervisor instance identifier;
- `cleanup_lease_token_hash`: SHA-256 of a random one-time lease token;
- `cleanup_lease_expires_at`: bounded lease expiry;
- `cleanup_last_attempt_at`: database timestamp;
- `cleanup_last_error_code`: allow-listed, non-secret category only;
- `cleanup_revision`: monotonic compare-and-swap revision.

The lease shape constraint must require all lease fields to be null together
or all to be present together. Never store plaintext lease tokens, provider
credentials, raw provider responses, or arbitrary exception messages.

## Atomic claim procedure

A restricted procedure should claim one due job in a short transaction:

1. Select `CLEANUP_PENDING` rows whose next-attempt time is due and whose
   supervisor lease is absent or expired.
2. Use `FOR UPDATE SKIP LOCKED` with deterministic ordering by
   `cleanup_next_attempt_at, job_id`.
3. Generate or receive a cryptographically random token at the trusted
   supervisor boundary; persist only its hash.
4. Set owner, expiry, last-attempt time, increment attempt count and cleanup
   revision in the same transaction.
5. Return the plaintext token exactly once with the exact job revision and
   outcome candidate. The worker/API roles must have no execute permission.

A claim is coordination only. If the process crashes after claim, expiry makes
the job claimable again. The provider operation must be idempotent and must
reconcile by exact persisted resource identity before retrying.

## Retry scheduling

Use the existing pure bounded exponential backoff helper, but persist its
result as an absolute UTC `cleanup_next_attempt_at` timestamp. The trusted
supervisor supplies jitter from a cryptographically strong random source.
Attempt count and due time must be committed atomically with releasing the
cleanup lease after an unconfirmed attempt.

Timeout, rate limit, authentication failure, malformed provider response,
identity mismatch, stale observation, and unknown state all remain
unconfirmed. They must not terminalize the job or release quota. An attempt
ceiling may move a task to an alert/manual-reconciliation state, but it must
not imply termination or release quota.

## Keyset pagination correction

The existing read-only queue orders by `updated_at, job_id`. That is adequate
for a static listing, but it is not a durable scheduler cursor once retries
mutate timestamps. A row can move past a saved cursor and be skipped. The
scheduler must claim by due-time ordering under row locks, not rely on a
long-lived client cursor. If a read-only diagnostic listing remains, make its
snapshot semantics explicit and restart pagination after concurrent changes.

## Database privilege and trigger model

Do not grant direct table UPDATE to a login-capable supervisor role merely to
support a SECURITY DEFINER function. Use a dedicated NOLOGIN owner role for
narrow cleanup procedures, grant it only required column/table privileges,
and grant EXECUTE only to the supervisor service role. No service login should
be a member of the procedure-owner role.

The current trigger compares `current_user` with
`sandbox_broker_supervisor`. Inside SECURITY DEFINER code, `current_user`
becomes the function owner, not the caller. Before adding a finalizer, update
the trigger authorization model deliberately: allow only the dedicated
NOLOGIN procedure-owner identity for the exact permitted transitions, while
keeping ordinary supervisor sessions unable to issue direct table writes.
Do not weaken the trigger to accept a caller-controlled role name, GUC, or
payload flag. Add integration tests for direct UPDATE denial, function EXECUTE
authorization, and trigger behavior under the actual SECURITY DEFINER owner.

## Required tests before implementation is accepted

- two concurrent supervisors cannot claim the same unexpired lease;
- an expired lease can be reclaimed with a new token and higher revision;
- stale token, owner, or revision cannot update retry state;
- attempt count increments exactly once per successful claim;
- retries persist absolute UTC due time and are not claimed early;
- malformed jitter/time inputs fail before database mutation;
- provider timeout or uncertain status retains quota and pending state;
- supervisor restart resumes from durable task/resource records;
- a provider resource identity mismatch cannot create cleanup evidence;
- ordinary API/worker/supervisor logins cannot write evidence or finalize;
- only the dedicated procedure owner can execute the narrowly scoped
  finalizer, and duplicate finalization cannot release quota twice.

## Implementation gate

Do not implement provider-specific calls until the provider and dedicated
sandbox account are selected. Do not apply migrations, alter live Neon, connect
Render services, or deploy a supervisor without explicit approval. A lease
scheduler alone does not provide an isolated runtime or prove that generated
bot code can safely execute.
