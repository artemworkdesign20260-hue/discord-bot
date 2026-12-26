"""Fail-closed execution wrapper for fenced external provider operations."""
from __future__ import annotations

import asyncio

from collections.abc import Awaitable, Callable
from typing import Any

from order_lease_persistence import (
    OrderLeaseOwnershipLost,
    OrderLeasePersistenceUncertain,
)


class ProviderOperationRecoveryRequired(RuntimeError):
    """A prior attempt may have reached the provider and must be reconciled."""


class ProviderOperationOutcomeUnknown(RuntimeError):
    """The provider call failed after submission authorization; no retry is safe."""


class ProviderOperationRejectedNoEffect(RuntimeError):
    """The provider definitively rejected a request without creating a resource."""


async def execute_fenced_provider_operation(
    writer,
    *,
    order_id: int,
    operation_key: str,
    provider: str,
    operation_kind: str,
    provider_identity: dict[str, Any],
    fingerprint_version: str,
    request_fingerprint: str,
    submit: Callable[[], Awaitable[dict[str, Any]]],
    reconcile: Callable[[], Awaitable[dict[str, Any] | None]] | None = None,
    definitive_no_effect: Callable[[Exception], bool] | None = None,
    reconcile_planned: bool = False,
) -> dict[str, Any]:
    """Authorize once, persist outcome, and never resubmit an unresolved attempt.

    A confirmed ledger result is reusable after a worker restart. PLANNED may
    be authorized once. SUBMISSION_POSSIBLE/OUTCOME_UNKNOWN/REJECTED_NO_EFFECT
    require a separate provider-specific recovery policy and are never retried
    here. This database fence is not a remote provider fencing token.
    """
    guard = getattr(writer, "provider_operation_guard", None)
    if callable(guard) and getattr(writer, "_provider_operation_owner", None) is not asyncio.current_task():
        async with guard():
            return await execute_fenced_provider_operation(
                writer,
                order_id=order_id,
                operation_key=operation_key,
                provider=provider,
                operation_kind=operation_kind,
                provider_identity=provider_identity,
                fingerprint_version=fingerprint_version,
                request_fingerprint=request_fingerprint,
                submit=submit,
                reconcile=reconcile,
                definitive_no_effect=definitive_no_effect,
                reconcile_planned=reconcile_planned,
            )

    planned = await writer.plan_provider_operation(
        order_id=order_id,
        operation_key=operation_key,
        provider=provider,
        operation_kind=operation_kind,
        provider_identity=provider_identity,
        fingerprint_version=fingerprint_version,
        request_fingerprint=request_fingerprint,
    )
    operation = planned.operation

    async def persist_observation(
        *,
        expected_state: str,
        observation_state: str,
        evidence: dict[str, Any],
        failure_context: str,
    ) -> None:
        try:
            await writer.observe_provider_operation(
                order_id=order_id,
                operation_key=operation_key,
                expected_state=expected_state,
                observation_state=observation_state,
                evidence=evidence,
            )
        except OrderLeaseOwnershipLost:
            raise
        except OrderLeasePersistenceUncertain as error:
            # The provider may already have completed the side effect, and a
            # lost DB acknowledgement may hide a committed observation.
            raise ProviderOperationRecoveryRequired(
                f"{failure_context}; durable provider outcome is unresolved"
            ) from error
        except Exception as error:
            # Be conservative with unexpected writer failures too: never let
            # the caller terminalize an unresolved provider operation as ERROR.
            raise ProviderOperationRecoveryRequired(
                f"{failure_context}; durable provider outcome is unresolved"
            ) from error

    if operation.state == "CONFIRMED":
        if not isinstance(operation.result, dict):
            raise ProviderOperationRecoveryRequired(
                "confirmed provider operation has no usable stored evidence"
            )
        return operation.result

    if operation.state in {"SUBMISSION_POSSIBLE", "OUTCOME_UNKNOWN"}:
        if reconcile is None:
            raise ProviderOperationRecoveryRequired(
                f"provider operation is {operation.state}; reconcile its exact identity before retry"
            )
        try:
            recovered = await reconcile()
        except OrderLeaseOwnershipLost:
            raise
        except Exception as error:
            raise ProviderOperationRecoveryRequired(
                f"provider reconciliation failed while operation remained {operation.state}"
            ) from error
        if not isinstance(recovered, dict) or not recovered:
            # One negative lookup is not proof that a late sender has stopped.
            # Keep the durable state unchanged and never authorize a retry.
            raise ProviderOperationRecoveryRequired(
                f"provider operation remains {operation.state}; exact resource not yet visible"
            )
        await persist_observation(
            expected_state=operation.state,
            observation_state="CONFIRMED",
            evidence=recovered,
            failure_context="provider reconciliation was found but confirmation persistence failed",
        )
        return recovered

    if operation.state == "REJECTED_NO_EFFECT":
        raise ProviderOperationRejectedNoEffect(
            "provider previously confirmed that this operation had no effect; retry is disabled"
        )

    if operation.state != "PLANNED":
        raise ProviderOperationRecoveryRequired(
            f"provider operation is {operation.state}; reconcile its exact identity before retry"
        )

    # A planned operation has not been authorized for submission yet. A
    # provider-specific preflight lookup can therefore safely adopt an exact
    # legacy resource before granting the one submission authorization.
    if reconcile is not None and reconcile_planned:
        try:
            recovered = await reconcile()
        except OrderLeaseOwnershipLost:
            raise
        except Exception as error:
            raise ProviderOperationRecoveryRequired(
                "provider preflight reconciliation failed while operation remained PLANNED"
            ) from error
        if isinstance(recovered, dict) and recovered:
            # The ledger only permits observations after a durable submission
            # authorization. Consume that authorization, then immediately
            # confirm the exact pre-existing resource found by the read-only
            # lookup. If confirmation persistence fails, the next worker sees
            # SUBMISSION_POSSIBLE and repeats reconciliation without resending.
            authorization = await writer.authorize_provider_operation(
                order_id=order_id,
                operation_key=operation_key,
            )
            if authorization is None:
                raise ProviderOperationRecoveryRequired(
                    "planned operation was concurrently authorized; reconciliation is required"
                )
            await persist_observation(
                expected_state="SUBMISSION_POSSIBLE",
                observation_state="CONFIRMED",
                evidence=recovered,
                failure_context="preflight resource was found but confirmation persistence failed",
            )
            return recovered

    authorization = await writer.authorize_provider_operation(
        order_id=order_id,
        operation_key=operation_key,
    )
    if authorization is None:
        raise ProviderOperationRecoveryRequired(
            "provider submission was already authorized; reconciliation is required"
        )

    try:
        evidence = await submit()
        if not isinstance(evidence, dict) or not evidence:
            raise ValueError("provider submission returned no verifiable evidence")
    except OrderLeaseOwnershipLost:
        raise
    except Exception as error:
        no_effect = False
        if definitive_no_effect is not None:
            try:
                no_effect = definitive_no_effect(error) is True
            except Exception:
                no_effect = False
        observation_state = "REJECTED_NO_EFFECT" if no_effect else "OUTCOME_UNKNOWN"
        await persist_observation(
            expected_state="SUBMISSION_POSSIBLE",
            observation_state=observation_state,
            evidence={"error_type": type(error).__name__},
            failure_context="provider submission failed and its outcome could not be durably recorded",
        )
        if no_effect:
            raise ProviderOperationRejectedNoEffect(
                f"{provider} {operation_kind} was definitively rejected without effect"
            ) from error
        raise ProviderOperationOutcomeUnknown(
            f"{provider} {operation_kind} outcome is unknown; automatic retry is blocked"
        ) from error

    await persist_observation(
        expected_state="SUBMISSION_POSSIBLE",
        observation_state="CONFIRMED",
        evidence=evidence,
        failure_context="provider submission succeeded but confirmation persistence failed",
    )
    return evidence
