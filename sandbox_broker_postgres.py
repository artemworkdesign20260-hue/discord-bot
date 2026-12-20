"""PostgreSQL persistence adapter for sandbox broker jobs.

The adapter requires the migration in migrations/ to be applied explicitly.
It is not wired into the live Grox request path and does not apply migrations.
Nonce consumption and job creation share one database transaction.
"""
from __future__ import annotations

import hashlib
import json
import secrets
from datetime import datetime, timezone
from typing import Any, Callable, Mapping

from sandbox_broker_protocol import (
    ALLOWED_TRANSITIONS,
    REQUEST_FIELDS,
    TERMINAL_STATES,
    SandboxJobError,
    _canonical_json,
    create_job_record,
    transition_job,
    validate_job_request,
)


class BrokerPersistenceError(RuntimeError):
    """Base error for durable broker persistence."""


class BrokerIdempotencyConflict(BrokerPersistenceError):
    """An idempotency key was reused for a different request."""


class BrokerReplayError(BrokerPersistenceError):
    """A request nonce or job identity was already consumed."""


class BrokerJobNotFound(BrokerPersistenceError):
    """No job belonging to the requested tenant exists."""


class BrokerRevisionConflict(BrokerPersistenceError):
    """A concurrent state update won the revision compare-and-swap."""


class BrokerQuotaExceeded(BrokerPersistenceError):
    """The tenant has reached its configured active-job admission limit."""


class BrokerLeaseLost(BrokerPersistenceError):
    """A worker lease is absent, expired, or owned by another worker."""


class BrokerCancellationRequested(BrokerPersistenceError):
    """The broker job has a pending cancellation request."""


ACTIVE_JOB_STATES = ("QUEUED", "VALIDATING", "STARTING", "RUNNING", "COLLECTING")
QUOTA_ACTIVE_JOB_STATES = ACTIVE_JOB_STATES + ("CLEANUP_PENDING",)


def _validated_record(
    validated_request: Mapping[str, Any], *, now: datetime
) -> dict[str, Any]:
    try:
        if type(validated_request) is not dict:
            raise SandboxJobError("validated request must be an object")
        expected = REQUEST_FIELDS | {"request_fingerprint"}
        if set(validated_request) != expected:
            raise SandboxJobError("validated request fields are invalid")
        immutable = {
            key: validated_request[key]
            for key in sorted(REQUEST_FIELDS)
        }
        checked = validate_job_request(_canonical_json(immutable), now=now)
        if checked["request_fingerprint"] != validated_request["request_fingerprint"]:
            raise SandboxJobError("validated request fingerprint is invalid")
        return create_job_record(checked)
    except (SandboxJobError, TypeError, ValueError) as exc:
        raise BrokerPersistenceError("validated broker request is malformed") from exc


def _record_from_row(row: Any) -> dict[str, Any]:
    if row is None:
        raise BrokerJobNotFound("broker job does not exist")
    record = row["record"]
    if isinstance(record, str):
        try:
            record = json.loads(record)
        except (json.JSONDecodeError, TypeError) as exc:
            raise BrokerPersistenceError("persisted broker record is malformed") from exc
    if type(record) is not dict:
        raise BrokerPersistenceError("persisted broker record is malformed")
    required = REQUEST_FIELDS | {"request_fingerprint", "state", "revision"}
    if set(record) != required:
        raise BrokerPersistenceError("persisted broker record fields are invalid")
    try:
        create_job_record({
            **{key: record[key] for key in REQUEST_FIELDS},
            "request_fingerprint": record["request_fingerprint"],
        })
    except (SandboxJobError, TypeError, ValueError):
        raise BrokerPersistenceError("persisted broker record fingerprint is invalid") from None
    if type(record["state"]) is not str or (
        record["state"] not in ALLOWED_TRANSITIONS
        and record["state"] not in TERMINAL_STATES
    ):
        raise BrokerPersistenceError("persisted broker record state is invalid")
    if type(record["revision"]) is not int or record["revision"] < 0:
        raise BrokerPersistenceError("persisted broker record revision is invalid")
    return record


class PostgresBrokerStore:
    """Legacy privileged SQL adapter retained for integration tests.

    This class issues direct table SQL and is not a restricted runtime client.
    Never connect it with the API, worker, or supervisor service roles. Runtime
    code must use the role-specific procedure clients instead:
    PostgresBrokerAdmissionClient, PostgresBrokerWorkerClient, and
    PostgresBrokerTenantClient. The direct-SQL implementation remains here
    only while its behavior is covered by the PostgreSQL integration suite and
    the supervisor procedure/evidence path is not yet complete.
    """

    def __init__(
        self,
        pool: Any,
        *,
        clock: Callable[[], datetime] | None = None,
        max_active_jobs_per_tenant: int = 3,
        max_active_jobs_global: int = 1000,
        max_worker_attempts: int = 3,
        max_job_runtime_seconds: int = 3600,
        cancellation_grace_seconds: int = 120,
    ):
        if pool is None or not callable(getattr(pool, "acquire", None)):
            raise TypeError("an asyncpg-compatible pool is required")
        if clock is not None and not callable(clock):
            raise TypeError("clock must be callable")
        if type(max_active_jobs_per_tenant) is not int or not 1 <= max_active_jobs_per_tenant <= 100:
            raise ValueError("max_active_jobs_per_tenant must be between 1 and 100")
        if type(max_active_jobs_global) is not int or not 1 <= max_active_jobs_global <= 100000:
            raise ValueError("max_active_jobs_global must be between 1 and 100000")
        if type(max_worker_attempts) is not int or not 1 <= max_worker_attempts <= 10:
            raise ValueError("max_worker_attempts must be between 1 and 10")
        if type(max_job_runtime_seconds) is not int or not 60 <= max_job_runtime_seconds <= 86400:
            raise ValueError("max_job_runtime_seconds must be between 60 and 86400")
        if type(cancellation_grace_seconds) is not int or not 30 <= cancellation_grace_seconds <= 3600:
            raise ValueError("cancellation_grace_seconds must be between 30 and 3600")
        self._pool = pool
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._max_active_jobs_per_tenant = max_active_jobs_per_tenant
        self._max_active_jobs_global = max_active_jobs_global
        self._max_worker_attempts = max_worker_attempts
        self._max_job_runtime_seconds = max_job_runtime_seconds
        self._cancellation_grace_seconds = cancellation_grace_seconds

    async def accept_request(
        self, validated_request: Mapping[str, Any]
    ) -> tuple[dict[str, Any], bool]:
        """Atomically consume nonce and create job; same idempotent request replays safely.

        Returns (record, created). A retry with the same tenant/idempotency key
        and identical fingerprint returns the original job. Reuse with a
        different fingerprint is rejected. A nonce used by another job is
        rejected by the database's unique constraint.
        """
        record = _validated_record(validated_request, now=self._clock())
        tenant_id = record["tenant_id"]
        idempotency_key = record["idempotency_key"]
        try:
            async with self._pool.acquire() as connection:
                async with connection.transaction():
                    # All admissions acquire the global lock first, then the
                    # tenant lock. This fixed order prevents deadlocks and makes
                    # both global and tenant quotas race-safe across processes.
                    await connection.execute(
                        "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
                        "sandbox-broker-global-admission",
                    )
                    await connection.execute(
                        "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
                        tenant_id,
                    )
                    existing = await connection.fetchrow(
                        """
                        SELECT record FROM sandbox_broker_jobs
                        WHERE tenant_id = $1 AND idempotency_key = $2
                        FOR UPDATE
                        """,
                        tenant_id, idempotency_key,
                    )
                    if existing is not None:
                        existing_record = _record_from_row(existing)
                        if existing_record["request_fingerprint"] != record["request_fingerprint"]:
                            raise BrokerIdempotencyConflict(
                                "idempotency key belongs to a different request"
                            )
                        return existing_record, False

                    global_active_count = await connection.fetchval(
                        """
                        SELECT count(*) FROM sandbox_broker_jobs
                        WHERE state = ANY($1::text[])
                        """,
                        list(QUOTA_ACTIVE_JOB_STATES),
                    )
                    if global_active_count >= self._max_active_jobs_global:
                        raise BrokerQuotaExceeded(
                            "broker has reached its global active job limit"
                        )

                    active_count = await connection.fetchval(
                        """
                        SELECT count(*) FROM sandbox_broker_jobs
                        WHERE tenant_id = $1
                          AND state = ANY($2::text[])
                        """,
                        tenant_id, list(QUOTA_ACTIVE_JOB_STATES),
                    )
                    if active_count >= self._max_active_jobs_per_tenant:
                        raise BrokerQuotaExceeded(
                            "tenant has reached its active broker job limit"
                        )

                    inserted = await connection.fetchrow(
                        """
                        INSERT INTO sandbox_broker_jobs (
                            job_id, tenant_id, idempotency_key, request_nonce,
                            request_fingerprint, state, revision, record
                        ) VALUES ($1, $2, $3, $4, $5, 'QUEUED', 0, $6::jsonb)
                        RETURNING record
                        """,
                        record["job_id"], tenant_id, idempotency_key,
                        record["request_nonce"], record["request_fingerprint"],
                        json.dumps(record, sort_keys=True, separators=(",", ":")),
                    )
                    await connection.execute(
                        """
                        INSERT INTO sandbox_broker_tenant_scheduler (tenant_id)
                        VALUES ($1) ON CONFLICT (tenant_id) DO NOTHING
                        """,
                        tenant_id,
                    )
                    return _record_from_row(inserted), True
        except BrokerPersistenceError:
            raise
        except Exception as exc:
            if getattr(exc, "sqlstate", None) == "23505":
                raise BrokerReplayError(
                    "job ID or request nonce has already been consumed"
                ) from None
            raise


    async def claim_next(
        self, *, worker_id: str, lease_seconds: int = 60
    ) -> dict[str, Any] | None:
        """Lease an eligible job from the least-recently-served tenant.

        Expired active jobs are returned in their persisted state. Workers must
        resume that stage idempotently; this method never rewinds job state.
        Jobs at the configured attempt ceiling are left unclaimed for explicit
        cleanup/reconciliation and do not block later eligible jobs. Expired
        leases are never revived by heartbeat or worker transitions, even
        before another worker takes over. The plaintext lease token is returned
        once; only its SHA-256 hash is stored.
        """
        if type(worker_id) is not str or not worker_id or len(worker_id) > 128:
            raise ValueError("worker_id must be a non-empty bounded string")
        if type(lease_seconds) is not int or not 10 <= lease_seconds <= 900:
            raise ValueError("lease_seconds must be between 10 and 900")
        token = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(token.encode("ascii")).hexdigest()
        async with self._pool.acquire() as connection:
            async with connection.transaction():
                # Serialize only the short DB claim transaction so every
                # worker observes the latest tenant service timestamp. The
                # worker executes the leased job after this transaction commits.
                await connection.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
                    "sandbox-broker-global-dispatch",
                )
                row = await connection.fetchrow(
                    """
                    SELECT j.job_id, j.tenant_id, j.record,
                           j.cancel_requested, j.attempt_count
                    FROM sandbox_broker_tenant_scheduler AS s
                    JOIN sandbox_broker_jobs AS j ON j.tenant_id = s.tenant_id
                    WHERE j.state = ANY($1::text[])
                      AND j.attempt_count < $2
                      AND (j.lease_expires_at IS NULL OR j.lease_expires_at <= now())
                    ORDER BY s.last_claimed_at ASC NULLS FIRST,
                             s.tenant_id, j.created_at, j.job_id
                    FOR UPDATE OF j SKIP LOCKED
                    LIMIT 1
                    """,
                    list(ACTIVE_JOB_STATES), self._max_worker_attempts,
                )
                if row is None:
                    return None
                await connection.execute(
                    """
                    UPDATE sandbox_broker_tenant_scheduler
                    SET last_claimed_at = clock_timestamp(),
                        total_claims = total_claims + 1
                    WHERE tenant_id = $1
                    """,
                    row["tenant_id"],
                )
                status = await connection.execute(
                    """
                    UPDATE sandbox_broker_jobs
                    SET lease_owner = $1, lease_token_hash = $2,
                        lease_deadline_at = now() + ($4 * interval '1 second'),
                        lease_expires_at = LEAST(
                            now() + ($3 * interval '1 second'),
                            now() + ($4 * interval '1 second')
                        ),
                        heartbeat_at = now(), attempt_count = attempt_count + 1,
                        updated_at = now()
                    WHERE job_id = $5 AND tenant_id = $6
                    """,
                    worker_id, token_hash, lease_seconds, self._max_job_runtime_seconds,
                    row["job_id"], row["tenant_id"],
                )
                if status != "UPDATE 1":
                    raise BrokerLeaseLost("job lease changed while claiming")
                return {
                    "record": _record_from_row(row),
                    "worker_id": worker_id,
                    "lease_token": token,
                    "lease_seconds": lease_seconds,
                    "cancel_requested": row["cancel_requested"],
                    "attempt_count": row["attempt_count"] + 1,
                }

    async def heartbeat(
        self, *, job_id: str, worker_id: str, lease_token: str,
        lease_seconds: int = 60,
    ) -> dict[str, Any]:
        if type(lease_seconds) is not int or not 10 <= lease_seconds <= 900:
            raise ValueError("lease_seconds must be between 10 and 900")
        if type(lease_token) is not str or not lease_token:
            raise ValueError("lease token is required")
        token_hash = hashlib.sha256(lease_token.encode("utf-8")).hexdigest()
        async with self._pool.acquire() as connection:
            row = await connection.fetchrow(
                """
                UPDATE sandbox_broker_jobs
                SET lease_expires_at = LEAST(
                        now() + ($1 * interval '1 second'), lease_deadline_at
                    ),
                    heartbeat_at = now(), updated_at = now()
                WHERE job_id = $2 AND lease_owner = $3
                  AND lease_token_hash = $4 AND lease_expires_at > now()
                  AND lease_deadline_at > now()
                RETURNING lease_expires_at, lease_deadline_at, cancel_requested,
                          cancellation_deadline_at
                """,
                lease_seconds, job_id, worker_id, token_hash,
            )
        if row is None:
            raise BrokerLeaseLost("worker lease is no longer valid")
        return {
            "lease_expires_at": row["lease_expires_at"],
            "lease_deadline_at": row["lease_deadline_at"],
            "cancel_requested": row["cancel_requested"],
            "cancellation_deadline_at": row["cancellation_deadline_at"],
        }

    async def request_cancel(self, *, tenant_id: str, job_id: str) -> bool:
        """Request cancellation, completing it immediately only before claim."""
        async with self._pool.acquire() as connection:
            async with connection.transaction():
                row = await connection.fetchrow(
                    """
                    SELECT record, lease_owner, cancel_requested
                    FROM sandbox_broker_jobs
                    WHERE tenant_id = $1 AND job_id = $2
                    FOR UPDATE
                    """,
                    tenant_id, job_id,
                )
                if row is None:
                    return False
                current = _record_from_row(row)
                if current["state"] not in ACTIVE_JOB_STATES:
                    return False

                # A queued job with no lease has not been handed to a worker;
                # it is safe to cancel without waiting for a worker to claim it.
                # Any job that has entered a later stage must be acknowledged
                # by its current/replacement worker so external work can stop.
                if current["state"] == "QUEUED" and row["lease_owner"] is None:
                    try:
                        cancelled = transition_job(
                            current, "CANCELLED",
                            expected_revision=current["revision"],
                        )
                    except SandboxJobError:
                        raise BrokerPersistenceError(
                            "queued broker job could not be cancelled safely"
                        ) from None
                    status = await connection.execute(
                        """
                        UPDATE sandbox_broker_jobs
                        SET state = $1, revision = $2, record = $3::jsonb,
                            cancel_requested = TRUE,
                            cancel_requested_at = COALESCE(cancel_requested_at, now()),
                            cancellation_deadline_at = COALESCE(
                                cancellation_deadline_at,
                                now() + ($7 * interval '1 second')
                            ),
                            updated_at = now()
                        WHERE tenant_id = $4 AND job_id = $5
                          AND revision = $6 AND lease_owner IS NULL
                        """,
                        cancelled["state"], cancelled["revision"],
                        json.dumps(cancelled, sort_keys=True, separators=(",", ":")),
                        tenant_id, job_id, current["revision"],
                        self._cancellation_grace_seconds,
                    )
                    if status != "UPDATE 1":
                        raise BrokerRevisionConflict(
                            "queued broker job changed during cancellation"
                        )
                    return True

                await connection.execute(
                    """
                    UPDATE sandbox_broker_jobs
                    SET cancel_requested = TRUE,
                        cancel_requested_at = COALESCE(cancel_requested_at, now()),
                        cancellation_deadline_at = COALESCE(
                            cancellation_deadline_at,
                            now() + ($3 * interval '1 second')
                        ),
                        updated_at = now()
                    WHERE tenant_id = $1 AND job_id = $2
                    """,
                    tenant_id, job_id, self._cancellation_grace_seconds,
                )
                return True

    async def transition_with_lease(
        self, *, tenant_id: str, job_id: str, worker_id: str,
        lease_token: str, next_state: str, expected_revision: int,
        verified_report: bool = False, vm_cleanup_confirmed: bool = False,
        outcome_candidate: str | None = None,
    ) -> dict[str, Any]:
        """Persist worker progress; terminalization is reserved for cleanup supervisor."""
        if type(lease_token) is not str or not lease_token:
            raise ValueError("lease token is required")
        token_hash = hashlib.sha256(lease_token.encode("utf-8")).hexdigest()
        async with self._pool.acquire() as connection:
            async with connection.transaction():
                row = await connection.fetchrow(
                    """
                    SELECT record, cancel_requested, lease_token_hash,
                           lease_owner, lease_expires_at, lease_deadline_at
                    FROM sandbox_broker_jobs
                    WHERE tenant_id = $1 AND job_id = $2
                    FOR UPDATE
                    """,
                    tenant_id, job_id,
                )
                current = _record_from_row(row)
                if (row["lease_owner"] != worker_id
                    or row["lease_token_hash"] != token_hash
                    or row["lease_expires_at"] is None):
                    raise BrokerLeaseLost("worker lease is no longer valid")
                if type(verified_report) is not bool or type(vm_cleanup_confirmed) is not bool:
                    raise BrokerPersistenceError("worker evidence flags must be booleans")
                if next_state in TERMINAL_STATES:
                    raise BrokerPersistenceError(
                        "workers cannot finalize jobs; submit an outcome to CLEANUP_PENDING"
                    )
                if next_state == "CLEANUP_PENDING":
                    if type(outcome_candidate) is not str or outcome_candidate not in TERMINAL_STATES:
                        raise BrokerPersistenceError("a valid terminal outcome candidate is required")
                    if outcome_candidate == "PASS":
                        raise BrokerPersistenceError(
                            "PASS requires independently verified report evidence; that verifier is not integrated"
                        )
                    if verified_report:
                        raise BrokerPersistenceError(
                            "workers cannot attest report verification"
                        )
                    if vm_cleanup_confirmed:
                        raise BrokerPersistenceError(
                            "worker cleanup assertions are not accepted as provider proof"
                        )
                elif outcome_candidate is not None or verified_report or vm_cleanup_confirmed:
                    raise BrokerPersistenceError(
                        "cleanup outcome and evidence are only accepted when entering CLEANUP_PENDING"
                    )
                if row["cancel_requested"] and not (
                    next_state == "CLEANUP_PENDING" and outcome_candidate == "CANCELLED"
                ):
                    raise BrokerCancellationRequested(
                        "job cancellation must be acknowledged by entering cleanup pending"
                    )
                try:
                    updated = transition_job(
                        current, next_state,
                        expected_revision=expected_revision,
                    )
                except SandboxJobError as exc:
                    if "stale job revision" in str(exc):
                        raise BrokerRevisionConflict("broker job revision is stale") from None
                    raise BrokerPersistenceError(
                        "broker job transition violates protocol"
                    ) from None
                clear_worker_lease = updated["state"] == "CLEANUP_PENDING"
                status = await connection.execute(
                    """
                    UPDATE sandbox_broker_jobs
                    SET state = $1, revision = $2, record = $3::jsonb,
                        outcome_candidate = CASE WHEN $4 THEN $5 ELSE outcome_candidate END,
                        lease_owner = CASE WHEN $6 THEN NULL ELSE lease_owner END,
                        lease_token_hash = CASE WHEN $6 THEN NULL ELSE lease_token_hash END,
                        lease_expires_at = CASE WHEN $6 THEN NULL ELSE lease_expires_at END,
                        lease_deadline_at = CASE WHEN $6 THEN NULL ELSE lease_deadline_at END,
                        updated_at = now()
                    WHERE tenant_id = $7 AND job_id = $8 AND revision = $9
                      AND lease_token_hash = $10
                      AND lease_expires_at > now()
                      AND lease_deadline_at > now()
                    """,
                    updated["state"], updated["revision"],
                    json.dumps(updated, sort_keys=True, separators=(",", ":")),
                    clear_worker_lease, outcome_candidate, clear_worker_lease,
                    tenant_id, job_id, expected_revision, token_hash,
                )
                if status != "UPDATE 1":
                    raise BrokerLeaseLost("worker lease expired or was replaced during transition")
                return updated

    async def list_cleanup_pending_jobs(
        self, *, tenant_id: str, limit: int = 50
    ) -> list[dict[str, Any]]:
        """List jobs awaiting independent provider cleanup; never releases quota."""
        if type(tenant_id) is not str or not tenant_id or len(tenant_id) > 128:
            raise ValueError("tenant_id must be a non-empty bounded string")
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100")
        async with self._pool.acquire() as connection:
            rows = await connection.fetch(
                """
                SELECT record, outcome_candidate, updated_at
                FROM sandbox_broker_jobs
                WHERE tenant_id = $1 AND state = 'CLEANUP_PENDING'
                ORDER BY updated_at, job_id
                LIMIT $2
                """,
                tenant_id, limit,
            )
        return [
            {
                "record": _record_from_row(row),
                "outcome_candidate": row["outcome_candidate"],
                "updated_at": row["updated_at"],
            }
            for row in rows
        ]

    async def list_exhausted_jobs(
        self, *, tenant_id: str, limit: int = 50
    ) -> list[dict[str, Any]]:
        """List tenant-owned jobs quarantined after exhausting worker attempts.

        This is an inspection surface for an authenticated operator. It does
        not release quota, clear leases, or claim that external resources were
        cleaned up.
        """
        if type(tenant_id) is not str or not tenant_id or len(tenant_id) > 128:
            raise ValueError("tenant_id must be a non-empty bounded string")
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100")
        async with self._pool.acquire() as connection:
            rows = await connection.fetch(
                """
                SELECT record, attempt_count, updated_at, lease_expires_at
                FROM sandbox_broker_jobs
                WHERE tenant_id = $1
                  AND state = ANY($2::text[])
                  AND attempt_count >= $3
                  AND (lease_expires_at IS NULL OR lease_expires_at <= now())
                ORDER BY updated_at, job_id
                LIMIT $4
                """,
                tenant_id, list(ACTIVE_JOB_STATES),
                self._max_worker_attempts, limit,
            )
        return [
            {
                "record": _record_from_row(row),
                "attempt_count": row["attempt_count"],
                "updated_at": row["updated_at"],
                "lease_expires_at": row["lease_expires_at"],
            }
            for row in rows
        ]

    async def list_cancellation_overdue_jobs(
        self, *, tenant_id: str, limit: int = 50
    ) -> list[dict[str, Any]]:
        """List overdue cancellation requests without mutating job or lease state.

        This is a tenant-scoped supervisor/operator inspection surface. It never
        marks a job terminal, releases quota, or asserts that external resources
        have been cleaned up.
        """
        if type(tenant_id) is not str or not tenant_id or len(tenant_id) > 128:
            raise ValueError("tenant_id must be a non-empty bounded string")
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100")
        async with self._pool.acquire() as connection:
            rows = await connection.fetch(
                """
                SELECT record, attempt_count, lease_owner, lease_expires_at,
                       lease_deadline_at, cancel_requested_at,
                       cancellation_deadline_at, updated_at
                FROM sandbox_broker_jobs
                WHERE tenant_id = $1 AND state = ANY($2::text[])
                  AND cancel_requested = TRUE
                  AND cancellation_deadline_at <= now()
                ORDER BY cancellation_deadline_at, job_id
                LIMIT $3
                """,
                tenant_id, list(ACTIVE_JOB_STATES), limit,
            )
        return [
            {
                "record": _record_from_row(row),
                "attempt_count": row["attempt_count"],
                "lease_owner": row["lease_owner"],
                "lease_expires_at": row["lease_expires_at"],
                "lease_deadline_at": row["lease_deadline_at"],
                "cancel_requested_at": row["cancel_requested_at"],
                "cancellation_deadline_at": row["cancellation_deadline_at"],
                "updated_at": row["updated_at"],
            }
            for row in rows
        ]

    async def get_job(self, *, tenant_id: str, job_id: str) -> dict[str, Any]:
        async with self._pool.acquire() as connection:
            row = await connection.fetchrow(
                """
                SELECT record FROM sandbox_broker_jobs
                WHERE tenant_id = $1 AND job_id = $2
                """,
                tenant_id, job_id,
            )
        return _record_from_row(row)

    async def transition(
        self,
        *,
        tenant_id: str,
        job_id: str,
        next_state: str,
        expected_revision: int,
        verified_report: bool = False,
        vm_cleanup_confirmed: bool = False,
    ) -> dict[str, Any]:
        """Lock, validate, and persist a state transition in one transaction."""
        async with self._pool.acquire() as connection:
            async with connection.transaction():
                row = await connection.fetchrow(
                    """
                    SELECT record, lease_owner FROM sandbox_broker_jobs
                    WHERE tenant_id = $1 AND job_id = $2
                    FOR UPDATE
                    """,
                    tenant_id, job_id,
                )
                current = _record_from_row(row)
                # Claimed jobs may only be changed through transition_with_lease,
                # which verifies the current worker identity, token, expiry and
                # revision. A boolean cleanup assertion is not authorization.
                if row["lease_owner"] is not None:
                    raise BrokerLeaseLost(
                        "claimed jobs require a current worker lease for transitions"
                    )
                # The generic path is deliberately limited to cancelling a
                # never-claimed queued job. Advancing a job requires a worker
                # lease even when no lease row exists yet.
                if current["state"] != "QUEUED" or next_state != "CANCELLED":
                    raise BrokerLeaseLost(
                        "only an unclaimed queued job may be cancelled without a worker lease"
                    )
                try:
                    updated = transition_job(
                        current,
                        next_state,
                        expected_revision=expected_revision,
                        verified_report=verified_report,
                        vm_cleanup_confirmed=vm_cleanup_confirmed,
                    )
                except SandboxJobError as exc:
                    if "stale job revision" in str(exc):
                        raise BrokerRevisionConflict(
                            "broker job revision is stale"
                        ) from None
                    raise BrokerPersistenceError(
                        "broker job transition violates protocol"
                    ) from None
                terminal = updated["state"] in TERMINAL_STATES
                status = await connection.execute(
                    """
                    UPDATE sandbox_broker_jobs
                    SET state = $1, revision = $2, record = $3::jsonb,
                        lease_owner = CASE WHEN $7 THEN NULL ELSE lease_owner END,
                        lease_token_hash = CASE WHEN $7 THEN NULL ELSE lease_token_hash END,
                        lease_expires_at = CASE WHEN $7 THEN NULL ELSE lease_expires_at END,
                        lease_deadline_at = CASE WHEN $7 THEN NULL ELSE lease_deadline_at END,
                        updated_at = now()
                    WHERE tenant_id = $4 AND job_id = $5 AND revision = $6
                    """,
                    updated["state"], updated["revision"],
                    json.dumps(updated, sort_keys=True, separators=(",", ":")),
                    tenant_id, job_id, expected_revision, terminal,
                )
                if status != "UPDATE 1":
                    raise BrokerRevisionConflict(
                        "broker job changed during state transition"
                    )
                return updated
