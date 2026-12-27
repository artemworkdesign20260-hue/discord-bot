"""Fenced, provider-neutral durable operation ledger helpers.

These helpers persist intent and evidence only. They do not call GitHub,
Render, or Discord and are not wired into the live worker lifecycle.
"""
from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from enum import Enum
from typing import Any
from uuid import UUID


class OperationLedgerError(RuntimeError):
    """Base class for fail-closed operation ledger errors."""


class OperationLeaseLost(OperationLedgerError):
    """The caller no longer owns the exact live order lease."""


class OperationIdentityConflict(OperationLedgerError):
    """A logical operation key was reused with different immutable identity."""


class OperationStateConflict(OperationLedgerError):
    """The operation is not in the expected state for this transition."""


class OperationOutcome(str, Enum):
    CREATED = "created"
    ALREADY_EXISTS = "already_exists"
    SUBMISSION_AUTHORIZED = "submission_authorized"
    OBSERVATION_RECORDED = "observation_recorded"


@dataclass(frozen=True)
class OperationRecord:
    operation_id: UUID
    order_id: int
    operation_key: str
    provider: str
    operation_kind: str
    state: str
    provider_identity: dict[str, Any]
    fingerprint_version: str
    request_fingerprint: str
    attempt_count: int
    last_owner_generation: int


@dataclass(frozen=True)
class OperationResult:
    outcome: OperationOutcome
    operation: OperationRecord


@dataclass(frozen=True)
class SubmissionAuthorization:
    """Local control-flow permission, never a remote fencing/idempotency token."""
    operation_id: UUID
    order_id: int
    operation_key: str
    attempt_number: int
    owner_generation: int


_PROVIDERS = frozenset({"github", "render", "discord"})
_OBSERVATIONS = frozenset({"CONFIRMED", "OUTCOME_UNKNOWN", "REJECTED_NO_EFFECT"})
_MAX_LEDGER_JSON_BYTES = 8 * 1024


def _positive_int(value: int, name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer")


def _identity_json(value: dict[str, Any]) -> str:
    if not isinstance(value, dict) or not value:
        raise ValueError("provider_identity must be a non-empty object")

    pending = [value]
    visited_containers: set[int] = set()
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            marker = id(item)
            if marker in visited_containers:
                continue
            visited_containers.add(marker)
            for key, nested in item.items():
                if not isinstance(key, str):
                    raise ValueError("JSON object keys must be strings")
                pending.append(nested)
        elif isinstance(item, (list, tuple)):
            marker = id(item)
            if marker in visited_containers:
                continue
            visited_containers.add(marker)
            pending.extend(item)

    try:
        encoded = json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
        encoded_size = len(encoded.encode("utf-8"))
    except (TypeError, ValueError, RecursionError, UnicodeEncodeError) as error:
        raise ValueError("provider_identity must be finite JSON data") from error

    if encoded_size > _MAX_LEDGER_JSON_BYTES:
        raise ValueError(
            f"ledger JSON object exceeds {_MAX_LEDGER_JSON_BYTES} UTF-8 bytes"
        )
    return encoded


def _record(row) -> OperationRecord:
    identity = row["provider_identity"]
    if isinstance(identity, str):
        identity = json.loads(identity)
    return OperationRecord(
        operation_id=row["operation_id"],
        order_id=row["order_id"],
        operation_key=row["operation_key"],
        provider=row["provider"],
        operation_kind=row["operation_kind"],
        state=row["state"],
        provider_identity=identity,
        fingerprint_version=row["fingerprint_version"],
        request_fingerprint=row["request_fingerprint"],
        attempt_count=row["attempt_count"],
        last_owner_generation=row["last_owner_generation"],
    )


async def _lock_live_order(connection, *, order_id: int, owner_id: UUID, generation: int):
    _positive_int(order_id, "order_id")
    _positive_int(generation, "generation")
    if not isinstance(owner_id, UUID):
        raise TypeError("owner_id must be a uuid.UUID")

    # Acquire the parent-row lock without a time-sensitive predicate. A
    # SELECT ... FOR UPDATE can wait behind another transaction; checking
    # clock_timestamp() in that same statement risks evaluating the lease
    # predicate before the wait has completed. Recheck ownership and expiry
    # in a fresh READ COMMITTED statement after the lock is held.
    row = await connection.fetchrow(
        """
        SELECT order_id
        FROM public.grox_orders
        WHERE order_id = $1
        FOR UPDATE
        """,
        order_id,
    )
    if row is None:
        raise OperationLeaseLost(f"order #{order_id} lease row is missing")

    live = await connection.fetchval(
        """
        SELECT 1
        FROM public.grox_orders
        WHERE order_id = $1
          AND status IN ('WAITING_TZ', 'IN_PROGRESS')
          AND lease_owner = $2
          AND lease_generation = $3
          AND lease_expires_at > clock_timestamp()
        """,
        order_id, owner_id, generation,
    )
    if live is None:
        raise OperationLeaseLost(f"order #{order_id} lease is not owned by this generation")


async def ensure_operation_planned(
    connection,
    *,
    order_id: int,
    operation_key: str,
    provider: str,
    operation_kind: str,
    provider_identity: dict[str, Any],
    fingerprint_version: str,
    request_fingerprint: str,
    owner_id: UUID,
    generation: int,
) -> OperationResult:
    """Create PLANNED under a live fence, or return an identical existing row."""
    _positive_int(order_id, "order_id")
    _positive_int(generation, "generation")
    if not isinstance(owner_id, UUID):
        raise TypeError("owner_id must be a uuid.UUID")
    if not isinstance(operation_key, str) or not operation_key.strip():
        raise ValueError("operation_key must be non-empty")
    if not isinstance(provider, str) or provider not in _PROVIDERS:
        raise ValueError("unsupported operation provider")
    if not isinstance(operation_kind, str) or not operation_kind.strip():
        raise ValueError("operation_kind must be non-empty")
    identity = _identity_json(provider_identity)
    if not isinstance(fingerprint_version, str) or not fingerprint_version.strip():
        raise ValueError("fingerprint_version must be non-empty")
    if not isinstance(request_fingerprint, str) or not request_fingerprint.strip():
        raise ValueError("request_fingerprint must be non-empty")

    async with connection.transaction():
        await _lock_live_order(
            connection, order_id=order_id, owner_id=owner_id, generation=generation
        )
        operation_id = uuid.uuid4()
        row = await connection.fetchrow(
            """
            INSERT INTO public.grox_order_operations (
                operation_id, order_id, operation_key, provider, operation_kind,
                state, provider_identity, fingerprint_version, request_fingerprint,
                last_owner_generation
            )
            VALUES ($1, $2, $3, $4, $5, 'PLANNED', $6::jsonb, $7, $8, $9)
            ON CONFLICT (order_id, operation_key) DO NOTHING
            RETURNING *
            """,
            operation_id, order_id, operation_key, provider, operation_kind,
            identity, fingerprint_version, request_fingerprint, generation,
        )
        if row is not None:
            return OperationResult(OperationOutcome.CREATED, _record(row))

        row = await connection.fetchrow(
            """
            SELECT * FROM public.grox_order_operations
            WHERE order_id = $1 AND operation_key = $2
            FOR UPDATE
            """,
            order_id, operation_key,
        )
        if row is None:
            raise OperationLedgerError("operation uniqueness conflict disappeared")
        expected = (
            provider, operation_kind, json.loads(identity), fingerprint_version,
            request_fingerprint,
        )
        actual_identity = row["provider_identity"]
        if isinstance(actual_identity, str):
            actual_identity = json.loads(actual_identity)
        actual = (
            row["provider"], row["operation_kind"], actual_identity,
            row["fingerprint_version"], row["request_fingerprint"],
        )
        if actual != expected:
            raise OperationIdentityConflict(
                f"operation key {operation_key!r} already has a different immutable identity"
            )
        return OperationResult(OperationOutcome.ALREADY_EXISTS, _record(row))


async def authorize_operation_submission(
    connection,
    *,
    order_id: int,
    operation_key: str,
    owner_id: UUID,
    generation: int,
) -> tuple[OperationResult, SubmissionAuthorization] | None:
    """Commit SUBMISSION_POSSIBLE and its append-only attempt before provider I/O."""
    _positive_int(order_id, "order_id")
    _positive_int(generation, "generation")
    if not isinstance(owner_id, UUID):
        raise TypeError("owner_id must be a uuid.UUID")
    if not isinstance(operation_key, str) or not operation_key.strip():
        raise ValueError("operation_key must be non-empty")

    async with connection.transaction():
        await _lock_live_order(
            connection, order_id=order_id, owner_id=owner_id, generation=generation
        )
        row = await connection.fetchrow(
            """
            SELECT * FROM public.grox_order_operations
            WHERE order_id = $1 AND operation_key = $2
            FOR UPDATE
            """,
            order_id, operation_key,
        )
        if row is None:
            raise OperationLedgerError("operation must be planned before submission")
        if row["state"] != "PLANNED":
            return None
        attempt = row["attempt_count"] + 1
        updated = await connection.fetchrow(
            """
            UPDATE public.grox_order_operations
            SET state = 'SUBMISSION_POSSIBLE',
                attempt_count = $2,
                submission_possible_at = clock_timestamp(),
                last_owner_generation = $3,
                updated_at = clock_timestamp()
            WHERE operation_id = $1 AND state = 'PLANNED'
            RETURNING *
            """,
            row["operation_id"], attempt, generation,
        )
        if updated is None:
            raise OperationStateConflict("operation changed before submission authorization")
        # PostgreSQL records the append-only attempt row from the
        # PLANNED -> SUBMISSION_POSSIBLE transition trigger in this transaction.
        record = _record(updated)
        authorization = SubmissionAuthorization(
            operation_id=record.operation_id,
            order_id=order_id,
            operation_key=operation_key,
            attempt_number=attempt,
            owner_generation=generation,
        )
        return (
            OperationResult(OperationOutcome.SUBMISSION_AUTHORIZED, record),
            authorization,
        )


async def record_operation_observation(
    connection,
    *,
    order_id: int,
    operation_key: str,
    expected_state: str,
    observation_state: str,
    evidence: dict[str, Any],
    owner_id: UUID,
    generation: int,
) -> OperationResult:
    """Record verified provider evidence under the successor's/current live fence."""
    _positive_int(order_id, "order_id")
    _positive_int(generation, "generation")
    if not isinstance(owner_id, UUID):
        raise TypeError("owner_id must be a uuid.UUID")
    if not isinstance(operation_key, str) or not operation_key.strip():
        raise ValueError("operation_key must be non-empty")
    if not isinstance(expected_state, str) or expected_state not in {"SUBMISSION_POSSIBLE", "OUTCOME_UNKNOWN"}:
        raise ValueError("expected_state is not observable")
    if not isinstance(observation_state, str) or observation_state not in _OBSERVATIONS:
        raise ValueError("unsupported observation state")
    allowed_observations = {
        "SUBMISSION_POSSIBLE": {"OUTCOME_UNKNOWN", "CONFIRMED", "REJECTED_NO_EFFECT"},
        "OUTCOME_UNKNOWN": {"CONFIRMED", "REJECTED_NO_EFFECT"},
    }
    if observation_state not in allowed_observations[expected_state]:
        raise ValueError(
            f"invalid operation observation transition: {expected_state} -> {observation_state}"
        )
    evidence_json = _identity_json(evidence)

    async with connection.transaction():
        await _lock_live_order(
            connection, order_id=order_id, owner_id=owner_id, generation=generation
        )
        row = await connection.fetchrow(
            """
            SELECT * FROM public.grox_order_operations
            WHERE order_id = $1 AND operation_key = $2
            FOR UPDATE
            """,
            order_id, operation_key,
        )
        if row is None:
            raise OperationLedgerError("operation does not exist")
        if row["state"] != expected_state:
            raise OperationStateConflict(
                f"expected {expected_state}, found {row['state']}"
            )
        await connection.execute(
            """
            INSERT INTO public.grox_order_operation_observations (
                observation_id, operation_id, from_state, to_state,
                evidence, owner_generation
            )
            VALUES ($1, $2, $3, $4, $5::jsonb, $6)
            """,
            uuid.uuid4(), row["operation_id"], expected_state,
            observation_state, evidence_json, generation,
        )
        updated = await connection.fetchrow(
            """
            UPDATE public.grox_order_operations
            SET state = $3,
                result = $4::jsonb,
                confirmed_at = CASE WHEN $3 = 'CONFIRMED' THEN clock_timestamp() ELSE NULL END,
                last_owner_generation = $5,
                updated_at = clock_timestamp()
            WHERE operation_id = $1 AND state = $2
            RETURNING *
            """,
            row["operation_id"], expected_state, observation_state,
            evidence_json, generation,
        )
        if updated is None:
            raise OperationStateConflict("operation changed while recording observation")
        return OperationResult(OperationOutcome.OBSERVATION_RECORDED, _record(updated))
