"""Fail-closed policy for reconciling ambiguous provider create outcomes.

This module performs no provider I/O. Adapters map documented lookup
guarantees into the explicit inputs below.
"""
from dataclasses import dataclass
from enum import Enum


class ProviderLookupState(str, Enum):
    FOUND = "FOUND"
    CONFIRMED_ABSENT = "CONFIRMED_ABSENT"
    UNKNOWN = "UNKNOWN"


class ReconciliationAction(str, Enum):
    REGISTER_FOUND_RESOURCE = "REGISTER_FOUND_RESOURCE"
    CREATE_WITH_SAME_IDEMPOTENCY_KEY = "CREATE_WITH_SAME_IDEMPOTENCY_KEY"
    RETRY_LOOKUP = "RETRY_LOOKUP"
    STOP_CANCELLED = "STOP_CANCELLED"
    MANUAL_REVIEW = "MANUAL_REVIEW"


@dataclass(frozen=True)
class ReconciliationDecision:
    action: ReconciliationAction
    reason: str


def decide_create_reconciliation(
    *,
    lookup_state: ProviderLookupState,
    cancel_requested: bool,
    lookup_authoritative: bool,
    identity_matches_intent: bool,
    absence_is_authoritative: bool,
    consistency_window_elapsed: bool,
    idempotency_replay_safe: bool,
) -> ReconciliationDecision:
    """Choose a safe next step after an ambiguous create request.

    Absence guarantees, consistency-window status, and idempotency-key replay
    safety must come from the selected provider's documented contract. No
    provider-specific defaults are invented here.
    """
    if not isinstance(lookup_state, ProviderLookupState):
        raise ValueError("lookup_state must be a ProviderLookupState")
    for name, value in (
        ("cancel_requested", cancel_requested),
        ("lookup_authoritative", lookup_authoritative),
        ("identity_matches_intent", identity_matches_intent),
        ("absence_is_authoritative", absence_is_authoritative),
        ("consistency_window_elapsed", consistency_window_elapsed),
        ("idempotency_replay_safe", idempotency_replay_safe),
    ):
        if not isinstance(value, bool):
            raise ValueError(f"{name} must be a boolean")

    if lookup_state is ProviderLookupState.FOUND:
        if not lookup_authoritative:
            return ReconciliationDecision(
                ReconciliationAction.RETRY_LOOKUP,
                "found_result_is_not_authoritative",
            )
        if not identity_matches_intent:
            return ReconciliationDecision(
                ReconciliationAction.MANUAL_REVIEW,
                "provider_resource_identity_does_not_match_intent",
            )
        # Even after cancellation, register a resource that may already exist
        # so the cleanup supervisor can discover and terminate it.
        return ReconciliationDecision(
            ReconciliationAction.REGISTER_FOUND_RESOURCE,
            "exact_authoritative_resource_found",
        )

    if lookup_state is ProviderLookupState.UNKNOWN:
        return ReconciliationDecision(
            ReconciliationAction.RETRY_LOOKUP,
            "provider_outcome_remains_unknown",
        )

    # CONFIRMED_ABSENT alone is insufficient. The adapter must assert
    # documented authoritative absence after its consistency window.
    if not lookup_authoritative or not absence_is_authoritative:
        return ReconciliationDecision(
            ReconciliationAction.RETRY_LOOKUP,
            "absence_is_not_authoritatively_proven",
        )
    if not consistency_window_elapsed:
        return ReconciliationDecision(
            ReconciliationAction.RETRY_LOOKUP,
            "provider_consistency_window_has_not_elapsed",
        )
    if cancel_requested:
        return ReconciliationDecision(
            ReconciliationAction.STOP_CANCELLED,
            "cancelled_and_provider_confirms_no_resource",
        )
    if not idempotency_replay_safe:
        return ReconciliationDecision(
            ReconciliationAction.MANUAL_REVIEW,
            "provider_idempotency_replay_guarantee_not_confirmed",
        )
    return ReconciliationDecision(
        ReconciliationAction.CREATE_WITH_SAME_IDEMPOTENCY_KEY,
        "authoritative_absence_after_consistency_window",
    )
