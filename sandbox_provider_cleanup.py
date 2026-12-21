"""Provider-neutral, fail-closed contract for sandbox resource cleanup.

This module defines an adapter boundary only. It does not call a cloud API,
authenticate a provider account, persist resource identity, or release broker
quota. Production use requires a concrete provider adapter whose status lookup
is authoritative and scoped to the expected account.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
import re
from typing import Protocol


_SAFE_REFERENCE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$")


def cleanup_retry_delay_seconds(
    attempt: int,
    *,
    base_delay_seconds: float = 5,
    max_delay_seconds: float = 900,
    jitter_ratio: float = 0.2,
    jitter_sample: float = 0.5,
) -> float:
    """Return bounded exponential retry delay with caller-supplied jitter.

    Attempt numbering is one-based. The caller supplies jitter_sample from a
    trusted random source in [0, 1], making this policy deterministic and easy
    to test without coupling this module to a scheduler or global RNG.
    """
    if type(attempt) is not int or attempt < 1:
        raise ValueError("attempt must be a positive integer")
    if (
        type(base_delay_seconds) not in (int, float)
        or isinstance(base_delay_seconds, bool)
        or not 0 < base_delay_seconds <= 3600
    ):
        raise ValueError("base_delay_seconds must be greater than 0 and at most 3600")
    if (
        type(max_delay_seconds) not in (int, float)
        or isinstance(max_delay_seconds, bool)
        or not base_delay_seconds <= max_delay_seconds <= 86400
    ):
        raise ValueError("max_delay_seconds must be at least the base and at most 86400")
    if (
        type(jitter_ratio) not in (int, float)
        or isinstance(jitter_ratio, bool)
        or not 0 <= jitter_ratio <= 0.5
    ):
        raise ValueError("jitter_ratio must be between 0 and 0.5")
    if (
        type(jitter_sample) not in (int, float)
        or isinstance(jitter_sample, bool)
        or not 0 <= jitter_sample <= 1
    ):
        raise ValueError("jitter_sample must be between 0 and 1")

    exponent = min(attempt - 1, 32)
    exponential = min(float(max_delay_seconds), float(base_delay_seconds) * (2 ** exponent))
    multiplier = 1 - float(jitter_ratio) + 2 * float(jitter_ratio) * float(jitter_sample)
    return min(float(max_delay_seconds), exponential * multiplier)


def cleanup_retry_at_utc(
    now: datetime,
    attempt: int,
    *,
    base_delay_seconds: float = 5,
    max_delay_seconds: float = 900,
    jitter_ratio: float = 0.2,
    jitter_sample: float = 0.5,
) -> datetime:
    """Return the UTC instant when a persisted cleanup retry may next run."""
    if (
        not isinstance(now, datetime)
        or now.tzinfo is None
        or now.utcoffset() != timedelta(0)
    ):
        raise ValueError("now must be timezone-aware UTC")
    delay = cleanup_retry_delay_seconds(
        attempt,
        base_delay_seconds=base_delay_seconds,
        max_delay_seconds=max_delay_seconds,
        jitter_ratio=jitter_ratio,
        jitter_sample=jitter_sample,
    )
    return now + timedelta(seconds=delay)


class CleanupStatus(str, Enum):
    TERMINATED = "TERMINATED"
    ABSENT = "ABSENT"
    STOPPING = "STOPPING"
    RUNNING = "RUNNING"
    UNKNOWN = "UNKNOWN"
    ERROR = "ERROR"


@dataclass(frozen=True, slots=True)
class ProviderResource:
    """Exact provider resource identity; account scope is mandatory."""

    job_id: str
    provider: str
    account_scope: str
    resource_id: str
    idempotency_key: str

    def __post_init__(self) -> None:
        for name in ("job_id", "provider", "account_scope", "resource_id", "idempotency_key"):
            value = getattr(self, name)
            if type(value) is not str or not _SAFE_REFERENCE.fullmatch(value):
                raise ValueError(f"{name} must be a bounded safe reference")


@dataclass(frozen=True, slots=True)
class ProviderObservation:
    """A provider's status observation for one exact resource identity."""

    job_id: str
    provider: str
    account_scope: str
    resource_id: str
    status: CleanupStatus
    observed_at: datetime
    authoritative: bool

    def __post_init__(self) -> None:
        for name in ("job_id", "provider", "account_scope", "resource_id"):
            value = getattr(self, name)
            if type(value) is not str or not _SAFE_REFERENCE.fullmatch(value):
                raise ValueError(f"{name} must be a bounded safe reference")
        if type(self.status) is not CleanupStatus:
            raise ValueError("status must be a CleanupStatus")
        if type(self.authoritative) is not bool:
            raise ValueError("authoritative must be a boolean")
        if (
            not isinstance(self.observed_at, datetime)
            or self.observed_at.tzinfo is None
            or self.observed_at.utcoffset() != timezone.utc.utcoffset(self.observed_at)
        ):
            raise ValueError("observed_at must be timezone-aware UTC")


class ProviderCleanupAdapter(Protocol):
    """Trusted adapter for one provider/account integration.

    terminate() must be idempotent for the supplied resource identity and
    idempotency key. get_status() must perform an authoritative lookup in the
    same account_scope; cached or unscoped absence is not sufficient.
    """

    async def terminate(self, resource: ProviderResource) -> None:
        ...

    async def get_status(self, resource: ProviderResource) -> ProviderObservation:
        ...


@dataclass(frozen=True, slots=True)
class CleanupVerification:
    confirmed: bool
    reason: str
    observation: ProviderObservation | None = None


def _matches(resource: ProviderResource, observation: ProviderObservation) -> bool:
    return (
        observation.job_id == resource.job_id
        and observation.provider == resource.provider
        and observation.account_scope == resource.account_scope
        and observation.resource_id == resource.resource_id
    )


async def request_and_verify_cleanup(
    adapter: ProviderCleanupAdapter,
    resource: ProviderResource,
    *,
    now: datetime | None = None,
    max_observation_age_seconds: int = 30,
    provider_call_timeout_seconds: float = 30,
) -> CleanupVerification:
    """Request idempotent termination, then independently read provider state.

    Only an exact-identity TERMINATED or authoritative ABSENT observation
    confirms cleanup. A successful terminate request, exceptions, unknown
    status, mismatched scope, or eventual-consistency states never confirm it.
    The caller must retain the job's quota/resource record unless confirmed.
    """
    current = now or datetime.now(timezone.utc)
    if (
        not isinstance(current, datetime)
        or current.tzinfo is None
        or current.utcoffset() != timedelta(0)
    ):
        raise ValueError("now must be timezone-aware UTC")
    if type(max_observation_age_seconds) is not int or not 1 <= max_observation_age_seconds <= 300:
        raise ValueError("max_observation_age_seconds must be between 1 and 300")
    if (
        type(provider_call_timeout_seconds) not in (int, float)
        or isinstance(provider_call_timeout_seconds, bool)
        or not 0 < provider_call_timeout_seconds <= 300
    ):
        raise ValueError("provider_call_timeout_seconds must be greater than 0 and at most 300")

    try:
        await asyncio.wait_for(
            adapter.terminate(resource), timeout=provider_call_timeout_seconds
        )
        observation = await asyncio.wait_for(
            adapter.get_status(resource), timeout=provider_call_timeout_seconds
        )
    except Exception:
        return CleanupVerification(False, "provider_error")

    if not isinstance(observation, ProviderObservation):
        return CleanupVerification(False, "invalid_observation")
    if not _matches(resource, observation):
        return CleanupVerification(False, "resource_identity_mismatch", observation)
    if observation.observed_at > current + timedelta(seconds=5):
        return CleanupVerification(False, "observation_from_future", observation)
    if observation.observed_at < current - timedelta(seconds=max_observation_age_seconds):
        return CleanupVerification(False, "stale_observation", observation)
    if observation.status in (CleanupStatus.TERMINATED, CleanupStatus.ABSENT):
        if not observation.authoritative:
            return CleanupVerification(
                False, "non_authoritative_observation", observation
            )
        return CleanupVerification(True, "provider_confirmed", observation)
    return CleanupVerification(False, observation.status.value.lower(), observation)
