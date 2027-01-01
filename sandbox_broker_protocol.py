"""Strict, secret-free wire contract for the dedicated QA broker.

This module validates broker messages only. It does not create containers,
execute generated code, or claim that an isolated runner is deployed.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Mapping

_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{15,127}$")
_SAFE_JOB_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{2,127}$")
_ALLOWED_SUBMISSION_FIELDS = {
    "idempotency_key", "artifact_ref", "artifact_sha256", "platform",
    "qa_profile", "deadline_seconds", "max_attempts",
}
_ALLOWED_TERMINAL_FIELDS = {
    "job_id", "status", "artifact_sha256", "qa_profile",
    "worker_isolation_confirmed", "checks_passed",
    "health_check_passed", "cleanup_succeeded",
}
TERMINAL_STATES = frozenset({
    "PASSED", "FAILED", "TIMED_OUT", "UNSUPPORTED_DEPENDENCY", "INFRA_ERROR",
})


def _validate_submission(value: Mapping) -> None:
    if not isinstance(value, Mapping):
        raise ValueError("QA submission must be an object.")
    if set(value) != _ALLOWED_SUBMISSION_FIELDS:
        raise ValueError("QA submission contains missing or unsupported fields.")
    digest = value["artifact_sha256"]
    if not isinstance(digest, str) or not _SHA256.fullmatch(digest):
        raise ValueError("QA artifact digest must be a lowercase SHA-256 value.")
    artifact_ref = value["artifact_ref"]
    if not isinstance(artifact_ref, str) or artifact_ref != f"sha256:{digest}":
        raise ValueError("QA artifact reference must be the immutable digest reference.")
    if not isinstance(value["idempotency_key"], str) or not _SAFE_ID.fullmatch(value["idempotency_key"]):
        raise ValueError("QA idempotency key is invalid.")
    if (
        not isinstance(value["platform"], str)
        or not isinstance(value["qa_profile"], str)
        or value["platform"] != "Discord"
        or value["qa_profile"] != "discord-offline-v1"
    ):
        raise ValueError("Unsupported QA platform or profile.")
    deadline = value["deadline_seconds"]
    attempts = value["max_attempts"]
    if type(deadline) is not int or not 30 <= deadline <= 900:
        raise ValueError("QA deadline must be between 30 and 900 seconds.")
    if type(attempts) is not int or not 1 <= attempts <= 3:
        raise ValueError("QA max attempts must be between 1 and 3.")


@dataclass(frozen=True, slots=True)
class QAJobSubmission:
    idempotency_key: str
    artifact_ref: str
    artifact_sha256: str
    platform: str
    qa_profile: str
    deadline_seconds: int = 300
    max_attempts: int = 2

    def __post_init__(self) -> None:
        # Direct dataclass construction must obey the same contract as wire input.
        _validate_submission({
            "idempotency_key": self.idempotency_key,
            "artifact_ref": self.artifact_ref,
            "artifact_sha256": self.artifact_sha256,
            "platform": self.platform,
            "qa_profile": self.qa_profile,
            "deadline_seconds": self.deadline_seconds,
            "max_attempts": self.max_attempts,
        })

    @classmethod
    def from_mapping(cls, value: Mapping) -> "QAJobSubmission":
        _validate_submission(value)
        return cls(**dict(value))

    def to_mapping(self) -> dict:
        return {
            "idempotency_key": self.idempotency_key,
            "artifact_ref": self.artifact_ref,
            "artifact_sha256": self.artifact_sha256,
            "platform": self.platform,
            "qa_profile": self.qa_profile,
            "deadline_seconds": self.deadline_seconds,
            "max_attempts": self.max_attempts,
        }


def _validate_terminal_result(value: Mapping) -> None:
    if not isinstance(value, Mapping):
        raise ValueError("QA terminal result must be an object.")
    if set(value) != _ALLOWED_TERMINAL_FIELDS:
        raise ValueError("QA terminal result contains missing or unsupported fields.")
    if not isinstance(value["job_id"], str) or not _SAFE_JOB_ID.fullmatch(value["job_id"]):
        raise ValueError("QA job identity is invalid.")
    if not isinstance(value["status"], str) or value["status"] not in TERMINAL_STATES:
        raise ValueError("QA result is not in an allowed terminal state.")
    if not isinstance(value["artifact_sha256"], str) or not _SHA256.fullmatch(value["artifact_sha256"]):
        raise ValueError("QA result artifact digest is invalid.")
    if (
        not isinstance(value["qa_profile"], str)
        or value["qa_profile"] != "discord-offline-v1"
    ):
        raise ValueError("QA result profile is unsupported.")
    for field in (
        "worker_isolation_confirmed", "checks_passed",
        "health_check_passed", "cleanup_succeeded",
    ):
        if type(value[field]) is not bool:
            raise ValueError(f"QA result field must be boolean: {field}.")
    if value["status"] == "PASSED":
        for field in (
            "worker_isolation_confirmed", "checks_passed",
            "health_check_passed", "cleanup_succeeded",
        ):
            if value[field] is not True:
                raise ValueError(f"PASSED requires {field}.")
    # Failure results remain reportable when cleanup itself fails. Only PASSED
    # is eligible for publication and requires positive cleanup proof.


@dataclass(frozen=True, slots=True)
class QATerminalResult:
    """Schema-validated terminal claim; not authenticated execution evidence.

    The boolean fields are caller-supplied data. Constructing this object or
    passing status == "PASSED" does not verify a Worker/provider signature,
    prove isolation or cleanup, or authorize publication. Authentication and
    exact assignment/resource binding must happen in a trusted broker verifier.
    """
    job_id: str
    status: str
    artifact_sha256: str
    qa_profile: str
    worker_isolation_confirmed: bool
    checks_passed: bool
    health_check_passed: bool
    cleanup_succeeded: bool

    def __post_init__(self) -> None:
        # Dataclass constructors are public too; never let a direct instance
        # bypass the same schema checks applied to wire mappings.
        _validate_terminal_result({
            "job_id": self.job_id,
            "status": self.status,
            "artifact_sha256": self.artifact_sha256,
            "qa_profile": self.qa_profile,
            "worker_isolation_confirmed": self.worker_isolation_confirmed,
            "checks_passed": self.checks_passed,
            "health_check_passed": self.health_check_passed,
            "cleanup_succeeded": self.cleanup_succeeded,
        })

    @classmethod
    def from_mapping(cls, value: Mapping) -> "QATerminalResult":
        _validate_terminal_result(value)
        return cls(**dict(value))

    def to_mapping(self) -> dict:
        return {
            "job_id": self.job_id,
            "status": self.status,
            "artifact_sha256": self.artifact_sha256,
            "qa_profile": self.qa_profile,
            "worker_isolation_confirmed": self.worker_isolation_confirmed,
            "checks_passed": self.checks_passed,
            "health_check_passed": self.health_check_passed,
            "cleanup_succeeded": self.cleanup_succeeded,
        }
