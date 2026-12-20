"""Strict, non-executable JSON DSL for generated Discord bot acceptance tests.

The DSL describes only a small allowlist of fake-Discord operations and
assertions. It is data, never Python, shell, a template, or an expression.
"""
from __future__ import annotations

import json
import re
from typing import Any


MAX_DSL_BYTES = 64 * 1024
MAX_CASES = 10
MAX_STEPS_PER_CASE = 100
MAX_TOTAL_STEPS = 300
MAX_TEXT = 256
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")
COMMAND_RE = re.compile(r"^[a-z0-9_-]{1,32}$")
PERMISSIONS = {
    "administrator", "ban_members", "kick_members", "manage_messages",
    "manage_roles", "read_message_history", "send_messages", "view_channel",
}
ERROR_CLASSES = {
    "CheckFailure", "MissingPermissions", "Forbidden", "NotFound",
    "HTTPException", "CommandInvokeError",
}
EFFECTS = {"ban", "kick", "send_message", "add_role", "remove_role", "delete_message"}
TOP_FIELDS = {"schema_version", "cases"}
CASE_FIELDS = {"criterion_id", "steps"}
STEP_FIELDS = {"step_id", "criterion_id", "op", "args"}

# Each operation has an exact argument schema: required keys and their types.
OP_FIELDS = {
    "fixture.create_guild": {"guild_id": str, "owner_id": str},
    "fixture.create_member": {"guild_id": str, "member_id": str, "permissions": list},
    "fixture.create_interaction": {"guild_id": str, "user_id": str, "command_name": str},
    "command.invoke": {"command_name": str},
    "assert.response": {"contains": str},
    "assert.effect_count": {"effect": str, "equals": int},
    "assert.effect_target": {"effect": str, "target_id": str},
    "assert.no_effect": {"effect": str},
    "assert.error_class": {"class_name": str},
}
FIXTURE_OPS = {
    "fixture.create_guild", "fixture.create_member", "fixture.create_interaction"
}
ASSERT_OPS = {
    "assert.response", "assert.effect_count", "assert.effect_target",
    "assert.no_effect", "assert.error_class"
}


class TestDSLValidationError(ValueError):
    """Raised when a declarative test bundle is ambiguous or unsafe."""


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise TestDSLValidationError("duplicate JSON object key")
        result[key] = value
    return result


def _identifier(value: Any, field: str) -> str:
    if type(value) is not str or not ID_RE.fullmatch(value):
        raise TestDSLValidationError(f"{field} must be a bounded identifier")
    return value


def _text(value: Any, field: str) -> str:
    if type(value) is not str or not value.strip() or len(value) > MAX_TEXT:
        raise TestDSLValidationError(f"{field} must be non-empty bounded text")
    return value


def validate_test_dsl(
    raw: str | bytes,
    *,
    expected_criterion_ids: list[str],
) -> dict[str, Any]:
    """Parse and validate a DSL document without executing any operation."""
    if type(raw) not in (str, bytes):
        raise TestDSLValidationError("DSL must be UTF-8 text or bytes")
    try:
        encoded = raw.encode("utf-8") if type(raw) is str else raw
    except UnicodeEncodeError as exc:
        raise TestDSLValidationError("DSL is not valid UTF-8") from exc
    if not encoded or len(encoded) > MAX_DSL_BYTES:
        raise TestDSLValidationError("DSL is empty or exceeds size limit")
    if type(expected_criterion_ids) is not list or not 1 <= len(expected_criterion_ids) <= MAX_CASES:
        raise TestDSLValidationError("expected criterion IDs must contain 1–10 items")
    if any(type(item) is not str or not ID_RE.fullmatch(item) for item in expected_criterion_ids):
        raise TestDSLValidationError("expected criterion ID is invalid")
    if len(set(expected_criterion_ids)) != len(expected_criterion_ids):
        raise TestDSLValidationError("expected criterion IDs are not unique")

    try:
        document = json.loads(encoded.decode("utf-8"), object_pairs_hook=_unique_object)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise TestDSLValidationError("DSL is not valid JSON") from exc
    if type(document) is not dict or set(document) != TOP_FIELDS:
        raise TestDSLValidationError("DSL document fields do not match schema")
    if type(document["schema_version"]) is not int or document["schema_version"] != 1:
        raise TestDSLValidationError("unsupported DSL schema version")
    cases = document["cases"]
    if type(cases) is not list or len(cases) != len(expected_criterion_ids):
        raise TestDSLValidationError("DSL must contain exactly one case per criterion")

    seen_criteria: list[str] = []
    seen_steps: set[str] = set()
    total_steps = 0
    normalized_cases = []
    for case_index, case in enumerate(cases):
        if type(case) is not dict or set(case) != CASE_FIELDS:
            raise TestDSLValidationError(f"case {case_index} has invalid fields")
        criterion_id = _identifier(case["criterion_id"], "criterion_id")
        if criterion_id in seen_criteria:
            raise TestDSLValidationError("duplicate criterion case")
        seen_criteria.append(criterion_id)
        steps = case["steps"]
        if type(steps) is not list or not 1 <= len(steps) <= MAX_STEPS_PER_CASE:
            raise TestDSLValidationError("each case must contain 1–100 steps")
        normalized_steps = []
        for step in steps:
            total_steps += 1
            if total_steps > MAX_TOTAL_STEPS:
                raise TestDSLValidationError("DSL contains too many total steps")
            if type(step) is not dict or set(step) != STEP_FIELDS:
                raise TestDSLValidationError("step fields do not match schema")
            step_id = _identifier(step["step_id"], "step_id")
            if step_id in seen_steps:
                raise TestDSLValidationError("step IDs must be globally unique")
            seen_steps.add(step_id)
            if step["criterion_id"] != criterion_id:
                raise TestDSLValidationError("step criterion does not match its case")
            op = step["op"]
            if type(op) is not str or op not in OP_FIELDS:
                raise TestDSLValidationError("operation is not in the supported allowlist")
            args = step["args"]
            required = OP_FIELDS[op]
            if type(args) is not dict or set(args) != set(required):
                raise TestDSLValidationError(f"invalid arguments for {op}")
            for name, expected_type in required.items():
                value = args[name]
                if expected_type is int:
                    if type(value) is not int or value < 0 or value > 100:
                        raise TestDSLValidationError(f"{name} must be an integer from 0 to 100")
                elif expected_type is list:
                    if type(value) is not list or len(value) > len(PERMISSIONS):
                        raise TestDSLValidationError("permissions must be a bounded list")
                    if any(type(p) is not str or p not in PERMISSIONS for p in value):
                        raise TestDSLValidationError("permission is not supported")
                    if len(set(value)) != len(value):
                        raise TestDSLValidationError("permissions must be unique")
                else:
                    _text(value, name)
            if op == "fixture.create_guild":
                _identifier(args["guild_id"], "guild_id")
                _identifier(args["owner_id"], "owner_id")
            elif op == "fixture.create_member":
                _identifier(args["guild_id"], "guild_id")
                _identifier(args["member_id"], "member_id")
            elif op == "fixture.create_interaction":
                _identifier(args["guild_id"], "guild_id")
                _identifier(args["user_id"], "user_id")
                if not COMMAND_RE.fullmatch(args["command_name"]):
                    raise TestDSLValidationError("command_name is invalid")
            elif op == "command.invoke":
                if not COMMAND_RE.fullmatch(args["command_name"]):
                    raise TestDSLValidationError("command_name is invalid")
            elif op in {"assert.effect_count", "assert.effect_target", "assert.no_effect"}:
                if args["effect"] not in EFFECTS:
                    raise TestDSLValidationError("effect is not supported")
                if op == "assert.effect_target":
                    _identifier(args["target_id"], "target_id")
            elif op == "assert.error_class" and args["class_name"] not in ERROR_CLASSES:
                raise TestDSLValidationError("error class is not supported")
            normalized_steps.append({
                "step_id": step_id, "criterion_id": criterion_id,
                "op": op, "args": dict(args),
            })
        normalized_cases.append({"criterion_id": criterion_id, "steps": normalized_steps})

    if seen_criteria != expected_criterion_ids:
        raise TestDSLValidationError("DSL criteria must exactly match expected order and IDs")
    return {"schema_version": 1, "cases": normalized_cases, "step_count": total_steps}
