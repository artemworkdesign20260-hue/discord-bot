"""PostgreSQL persistence adapter for sandbox broker jobs.

The adapter requires the migration in migrations/ to be applied explicitly.
It is not wired into the live Grox request path and does not apply migrations.
Nonce consumption and job creation share one database transaction.
"""
from __future__ import annotations

import json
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


ACTIVE_JOB_STATES = ("QUEUED", "VALIDATING", "STARTING", "RUNNING", "COLLECTING")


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
    """Small asyncpg-pool adapter; caller owns pool lifecycle and migrations."""

    def __init__(
        self,
        pool: Any,
        *,
        clock: Callable[[], datetime] | None = None,
        max_active_jobs_per_tenant: int = 3,
    ):
        if pool is None or not callable(getattr(pool, "acquire", None)):
            raise TypeError("an asyncpg-compatible pool is required")
        if clock is not None and not callable(clock):
            raise TypeError("clock must be callable")
        if type(max_active_jobs_per_tenant) is not int or not 1 <= max_active_jobs_per_tenant <= 100:
            raise ValueError("max_active_jobs_per_tenant must be between 1 and 100")
        self._pool = pool
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._max_active_jobs_per_tenant = max_active_jobs_per_tenant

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
                    # Serialize admission per tenant. A hash collision only
                    # causes harmless extra serialization, never quota bypass.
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

                    active_count = await connection.fetchval(
                        """
                        SELECT count(*) FROM sandbox_broker_jobs
                        WHERE tenant_id = $1
                          AND state = ANY($2::text[])
                        """,
                        tenant_id, list(ACTIVE_JOB_STATES),
                    )
                    if active_count >= self._max_active_jobs_per_tenant:
                        raise BrokerQuotaExceeded(
                            "tenant has reached its active broker job limit"
                        )

                    if inserted is not None:
                        return _record_from_row(inserted), True
                    existing = await connection.fetchrow(
                        """
                        SELECT record FROM sandbox_broker_jobs
                        WHERE tenant_id = $1 AND idempotency_key = $2
                        FOR UPDATE
                        """,
                        tenant_id, idempotency_key,
                    )
                    existing_record = _record_from_row(existing)
                    if existing_record.get("request_fingerprint") != record["request_fingerprint"]:
                        raise BrokerIdempotencyConflict(
                            "idempotency key belongs to a different request"
                        )
                    return existing_record, False
        except BrokerPersistenceError:
            raise
        except Exception as exc:
            if getattr(exc, "sqlstate", None) == "23505":
                raise BrokerReplayError(
                    "job ID or request nonce has already been consumed"
                ) from None
            raise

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
                    SELECT record FROM sandbox_broker_jobs
                    WHERE tenant_id = $1 AND job_id = $2
                    FOR UPDATE
                    """,
                    tenant_id, job_id,
                )
                current = _record_from_row(row)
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
                status = await connection.execute(
                    """
                    UPDATE sandbox_broker_jobs
                    SET state = $1, revision = $2, record = $3::jsonb,
                        updated_at = now()
                    WHERE tenant_id = $4 AND job_id = $5 AND revision = $6
                    """,
                    updated["state"], updated["revision"],
                    json.dumps(updated, sort_keys=True, separators=(",", ":")),
                    tenant_id, job_id, expected_revision,
                )
                if status != "UPDATE 1":
                    raise BrokerRevisionConflict(
                        "broker job changed during state transition"
                    )
                return updated
