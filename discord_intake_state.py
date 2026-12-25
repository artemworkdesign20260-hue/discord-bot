"""Pure, lease-agnostic state transitions for durable Discord order intake.

The caller must persist each returned snapshot with the active order lease.
This module performs no Discord or database I/O.
"""
from __future__ import annotations

import hashlib
import json
from copy import deepcopy


class IntakeStateError(ValueError):
    """The persisted intake snapshot or requested transition is invalid."""


def is_intake_resume_candidate(order_status: object, payload: object) -> bool:
    """Return whether an order snapshot belongs to the durable intake worker."""
    if (
        not isinstance(order_status, str)
        or order_status not in {"INTERRUPTED", "IN_PROGRESS", "DEPLOYMENT_RECOVERED"}
        or not isinstance(payload, dict)
    ):
        return False
    snapshot = payload.get("intake_state")
    if not isinstance(snapshot, dict):
        return False
    phase = snapshot.get("phase")
    if (
        not isinstance(phase, str)
        or phase not in {
            "AWAITING_INITIAL", "PROCESSING", "QUESTION_PENDING",
            "AWAITING_ANSWER", "READY"
        }
    ):
        return False
    if phase == "AWAITING_INITIAL":
        # This phase is used for recovery across the thread-creation crash
        # window. Require a fully valid empty cursor, not merely a matching
        # phase label in a malformed legacy payload.
        try:
            initial_snapshot = validate_intake_state(snapshot)
        except (TypeError, ValueError):
            return False
        task = payload.get("task")
        return (
            not initial_snapshot["conversation"]
            and (not isinstance(task, str) or not task.strip())
            and payload.get("project_type") != "IT-проєкт"
        )
    if phase == "READY":
        # The validated snapshot's final_task is authoritative. Route a
        # mismatched or malformed handoff back through intake validation;
        # never let unrelated nonempty payload.task bypass that check.
        return not is_ready_deployment_handoff(order_status, payload)
    # A non-READY intake snapshot may still contain the original transcript
    # in payload.task. But once project_type and a concrete task indicate the
    # deployment handoff has happened, it must never be routed back to intake.
    task = payload.get("task")
    return (
        payload.get("project_type") != "IT-проєкт"
        or not isinstance(task, str)
        or not task.strip()
    )


def is_ready_deployment_handoff(order_status: object, payload: object) -> bool:
    """Return whether READY intake has already handed a concrete task to deploy."""
    if (
        not isinstance(order_status, str)
        or order_status not in {"INTERRUPTED", "IN_PROGRESS", "DEPLOYMENT_RECOVERED"}
        or not isinstance(payload, dict)
    ):
        return False
    snapshot = payload.get("intake_state")
    task = payload.get("task")
    if not isinstance(snapshot, dict) or not isinstance(task, str) or not task.strip():
        return False
    try:
        validated_snapshot = validate_intake_state(snapshot)
    except (TypeError, ValueError):
        return False
    return (
        validated_snapshot["phase"] == "READY"
        and validated_snapshot["final_task"] == task.strip()
        and payload.get("project_type") == "IT-проєкт"
    )


def _snowflake(value: object, field: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise IntakeStateError(f"invalid_{field}")
    return value


def new_intake_state(source_message_id: int) -> dict:
    source_id = _snowflake(source_message_id, "source_message_id")
    return {
        "version": 1,
        "phase": "AWAITING_INITIAL",
        "source_message_id": source_id,
        "last_message_id": source_id,
        "last_seen_message_id": source_id,
        "first_task_message_id": 0,
        "conversation": [],
        "round": 0,
        "pending_question": None,
        "pending_question_key": None,
        "pending_question_message_id": 0,
        "final_task": None,
    }


def validate_intake_state(state: object) -> dict:
    if (
        not isinstance(state, dict)
        or isinstance(state.get("version"), bool)
        or state.get("version") != 1
    ):
        raise IntakeStateError("unsupported_intake_state")
    phase = state.get("phase")
    if not isinstance(phase, str) or phase not in {"AWAITING_INITIAL", "PROCESSING", "QUESTION_PENDING", "AWAITING_ANSWER", "READY"}:
        raise IntakeStateError("invalid_intake_phase")
    source_id = _snowflake(state.get("source_message_id"), "source_message_id")
    last_id = _snowflake(state.get("last_message_id"), "last_message_id")
    if last_id < source_id:
        raise IntakeStateError("intake_cursor_precedes_source")
    last_seen_id = state.get("last_seen_message_id", last_id)
    last_seen_id = _snowflake(last_seen_id, "last_seen_message_id")
    if last_seen_id < last_id:
        raise IntakeStateError("seen_cursor_precedes_accepted_cursor")
    state = deepcopy(state)
    state["last_seen_message_id"] = last_seen_id
    round_number = state.get("round")
    if not isinstance(round_number, int) or isinstance(round_number, bool) or round_number < 0:
        raise IntakeStateError("invalid_intake_round")
    conversation = state.get("conversation")
    if not isinstance(conversation, list):
        raise IntakeStateError("invalid_intake_conversation")
    previous_id = source_id
    for item in conversation:
        if not isinstance(item, dict):
            raise IntakeStateError("invalid_intake_message")
        message_id = _snowflake(item.get("message_id"), "conversation_message_id")
        if message_id <= previous_id or message_id > last_id:
            raise IntakeStateError("non_monotonic_intake_messages")
        if not isinstance(item.get("content"), str) or not item["content"].strip():
            raise IntakeStateError("invalid_intake_message_content")
        previous_id = message_id
    if conversation and conversation[-1]["message_id"] != last_id:
        raise IntakeStateError("intake_cursor_does_not_match_conversation")
    if not conversation and last_id != source_id:
        raise IntakeStateError("intake_cursor_missing_conversation")
    first_task_id = state.get("first_task_message_id")
    if conversation:
        _snowflake(first_task_id, "first_task_message_id")
        if first_task_id != conversation[0]["message_id"]:
            raise IntakeStateError("first_task_identity_mismatch")
    elif (
        not isinstance(first_task_id, int)
        or isinstance(first_task_id, bool)
        or first_task_id != 0
    ):
        raise IntakeStateError("first_task_without_client_message")
    if phase == "AWAITING_INITIAL" and (conversation or round_number != 0):
        raise IntakeStateError("invalid_initial_wait_state")
    if phase in {"PROCESSING", "QUESTION_PENDING", "AWAITING_ANSWER", "READY"} and not conversation:
        raise IntakeStateError("active_intake_without_client_message")
    if round_number > len(conversation):
        raise IntakeStateError("intake_round_exceeds_answer_count")
    if phase != "AWAITING_ANSWER" and last_seen_id != last_id:
        raise IntakeStateError("seen_cursor_ahead_without_pending_answer")
    if phase == "READY":
        if not isinstance(state.get("final_task"), str) or not state["final_task"].strip():
            raise IntakeStateError("ready_state_missing_final_task")
    elif state.get("final_task") is not None:
        raise IntakeStateError("final_task_before_ready")
    if phase in {"QUESTION_PENDING", "AWAITING_ANSWER"}:
        if not conversation or round_number < 1:
            raise IntakeStateError("question_without_client_context")
        if not isinstance(state.get("pending_question"), str) or not state["pending_question"].strip():
            raise IntakeStateError("missing_pending_question")
        key = state.get("pending_question_key")
        if not isinstance(key, str) or len(key) != 64:
            raise IntakeStateError("missing_pending_question_key")
        identity = json.dumps(
            [source_id, round_number, state["pending_question"].strip()],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        expected_key = hashlib.sha256(identity.encode("utf-8")).hexdigest()
        if key != expected_key:
            raise IntakeStateError("pending_question_key_mismatch")
        question_message_id = state.get("pending_question_message_id")
        if phase == "QUESTION_PENDING" and (
            not isinstance(question_message_id, int)
            or isinstance(question_message_id, bool)
            or question_message_id != 0
        ):
            raise IntakeStateError("unconfirmed_question_has_message_id")
        if phase == "AWAITING_ANSWER":
            sent_question_id = _snowflake(question_message_id, "pending_question_message_id")
            if sent_question_id <= last_id:
                raise IntakeStateError("question_precedes_client_cursor")
    else:
        if state.get("pending_question") is not None:
            raise IntakeStateError("unexpected_pending_question")
        if state.get("pending_question_key") is not None:
            raise IntakeStateError("unexpected_pending_question_key")
        question_message_id = state.get("pending_question_message_id")
        if (
            not isinstance(question_message_id, int)
            or isinstance(question_message_id, bool)
            or question_message_id != 0
        ):
            raise IntakeStateError("unexpected_pending_question_message_id")
    return deepcopy(state)


def record_client_message(
    state: object,
    *,
    message_id: int,
    content: str,
    max_length: int,
) -> tuple[dict, str]:
    current = validate_intake_state(state)
    incoming_id = _snowflake(message_id, "message_id")
    if not isinstance(content, str) or not content.strip():
        raise IntakeStateError("empty_client_message")
    if not isinstance(max_length, int) or isinstance(max_length, bool) or max_length <= 0:
        raise IntakeStateError("invalid_max_length")
    normalized = content.strip()
    if len(normalized) > max_length:
        raise IntakeStateError("client_message_too_long")
    if incoming_id <= current["last_message_id"]:
        recorded = next(
            (
                item for item in current["conversation"]
                if item["message_id"] == incoming_id
            ),
            None,
        )
        if recorded is not None and recorded["content"] != normalized:
            raise IntakeStateError("client_message_identity_conflict")
        return current, "duplicate"
    if current["phase"] not in {"AWAITING_INITIAL", "AWAITING_ANSWER"}:
        raise IntakeStateError("intake_not_waiting_for_client")
    minimum_cursor = max(
        current["last_seen_message_id"],
        current["pending_question_message_id"],
    )
    if incoming_id <= minimum_cursor:
        raise IntakeStateError("client_message_precedes_seen_cursor")
    current["last_message_id"] = incoming_id
    current["last_seen_message_id"] = incoming_id
    current["conversation"].append({"message_id": incoming_id, "content": normalized})
    if current["phase"] == "AWAITING_INITIAL":
        current["first_task_message_id"] = incoming_id
    current["phase"] = "PROCESSING"
    current["pending_question"] = None
    current["pending_question_key"] = None
    current["pending_question_message_id"] = 0
    return validate_intake_state(current), "accepted"


def advance_intake_seen_cursor(state: object, *, message_id: int) -> dict:
    """Persist an ignored client message so recovery can advance past it safely."""
    current = validate_intake_state(state)
    if current["phase"] != "AWAITING_ANSWER":
        raise IntakeStateError("intake_not_waiting_for_client")
    incoming_id = _snowflake(message_id, "message_id")
    minimum_cursor = max(
        current["last_seen_message_id"],
        current["pending_question_message_id"],
    )
    if incoming_id <= minimum_cursor:
        raise IntakeStateError("ignored_message_precedes_seen_cursor")
    current["last_seen_message_id"] = incoming_id
    return validate_intake_state(current)


def prepare_question(state: object, question: str) -> tuple[dict, str]:
    current = validate_intake_state(state)
    if current["phase"] == "QUESTION_PENDING":
        if question != current["pending_question"]:
            raise IntakeStateError("different_question_while_send_unresolved")
        return current, current["pending_question_key"]
    if current["phase"] != "PROCESSING":
        raise IntakeStateError("intake_not_processing")
    if not isinstance(question, str) or not question.strip():
        raise IntakeStateError("empty_intake_question")
    normalized = question.strip()
    next_round = current["round"] + 1
    identity = json.dumps(
        [current["source_message_id"], next_round, normalized],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    key = hashlib.sha256(identity.encode("utf-8")).hexdigest()
    current["round"] = next_round
    current["pending_question"] = normalized
    current["pending_question_key"] = key
    current["pending_question_message_id"] = 0
    current["phase"] = "QUESTION_PENDING"
    return validate_intake_state(current), key


def confirm_question_sent(state: object, *, question_key: str, message_id: int) -> dict:
    current = validate_intake_state(state)
    sent_id = _snowflake(message_id, "question_message_id")
    if question_key != current.get("pending_question_key"):
        raise IntakeStateError("question_identity_mismatch")
    if current["phase"] == "AWAITING_ANSWER":
        if current["pending_question_message_id"] != sent_id:
            raise IntakeStateError("conflicting_question_message_identity")
        return current
    if current["phase"] != "QUESTION_PENDING":
        raise IntakeStateError("question_not_pending")
    if sent_id <= current["last_message_id"]:
        raise IntakeStateError("question_message_not_after_client_cursor")
    current["pending_question_message_id"] = sent_id
    current["phase"] = "AWAITING_ANSWER"
    return validate_intake_state(current)


def mark_intake_ready(state: object, *, final_task: str) -> dict:
    current = validate_intake_state(state)
    if current["phase"] != "PROCESSING":
        raise IntakeStateError("intake_not_processing")
    if not isinstance(final_task, str) or not final_task.strip():
        raise IntakeStateError("empty_final_task")
    current["final_task"] = final_task.strip()
    current["phase"] = "READY"
    current["pending_question"] = None
    current["pending_question_key"] = None
    current["pending_question_message_id"] = 0
    return validate_intake_state(current)
