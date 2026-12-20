"""Deterministic interpreter for the trusted sandbox acceptance-test DSL.

This module never imports or evaluates generated project code. A narrow adapter
must be supplied by the isolated guest harness; production use requires that
adapter and the generated bot to live inside the disposable sandbox VM.
"""
from __future__ import annotations

import inspect
from typing import Any, Protocol

from sandbox_test_dsl import validate_test_dsl


class FakeDiscordAdapter(Protocol):
    """Trusted harness boundary; implementations must expose fake objects only.

    Expected command/application exceptions must be captured by invoke_command
    and exposed through error_class(); only harness/infrastructure faults should
    escape as exceptions and become CANNOT_VERIFY. reset_case must clear all
    prior response, effect, and captured-error state.
    """

    def reset_case(self, criterion_id: str) -> None: ...
    def create_guild(self, guild_id: str, owner_id: str) -> None: ...
    def create_member(self, guild_id: str, member_id: str, permissions: list[str]) -> None: ...
    def create_interaction(self, guild_id: str, user_id: str, command_name: str) -> None: ...
    def invoke_command(self, command_name: str) -> None: ...
    def response_contains(self, expected: str) -> bool: ...
    def effect_count(self, effect: str) -> int: ...
    def effect_target(self, effect: str) -> str | None: ...
    def no_effect(self, effect: str) -> bool: ...
    def error_class(self) -> str | None: ...


class TestDSLExecutionError(ValueError):
    """Raised for a structurally valid DSL with an impossible execution flow."""


_REQUIRED_ADAPTER_METHODS = (
    "reset_case",
    "create_guild",
    "create_member",
    "create_interaction",
    "invoke_command",
    "response_contains",
    "effect_count",
    "effect_target",
    "no_effect",
    "error_class",
)


def _validate_adapter(adapter: Any) -> None:
    """Reject incomplete adapters before parsing can lead to any side effects."""
    if adapter is None:
        raise TestDSLExecutionError("adapter does not implement the complete trusted interface")
    try:
        methods = [getattr(adapter, method, None) for method in _REQUIRED_ADAPTER_METHODS]
        async_methods = [
            inspect.iscoroutinefunction(method)
            or inspect.iscoroutinefunction(getattr(type(method), "__call__", None))
            for method in methods if callable(method)
        ]
    except Exception:
        raise TestDSLExecutionError("adapter interface inspection failed") from None
    if (
        any(not callable(method) for method in methods)
        or any(async_methods)
    ):
        raise TestDSLExecutionError("adapter does not implement the complete synchronous interface")


def _call_adapter(adapter: FakeDiscordAdapter, method_name: str, *args: Any) -> Any:
    """Call one trusted adapter method and reject awaitables rather than ignoring them."""
    result = getattr(adapter, method_name)(*args)
    if inspect.isawaitable(result):
        close = getattr(result, "close", None)
        if callable(close):
            close()
        raise RuntimeError("synchronous adapter method returned an awaitable")
    return result


def _preflight_case(case: dict[str, Any]) -> None:
    """Check all references and ordering before allowing adapter side effects."""
    guilds: set[str] = set()
    members: set[tuple[str, str]] = set()
    active_interaction: tuple[str, str, str] | None = None
    interaction_phase_started = False
    invoked = False
    active_assertion_count = 0

    for step in case["steps"]:
        op, args = step["op"], step["args"]
        if op in {"fixture.create_guild", "fixture.create_member"} and interaction_phase_started:
            raise TestDSLExecutionError("all guild/member fixtures must precede interactions")
        if op == "fixture.create_guild":
            if args["guild_id"] in guilds:
                raise TestDSLExecutionError("duplicate guild fixture")
            guilds.add(args["guild_id"])
        elif op == "fixture.create_member":
            key = (args["guild_id"], args["member_id"])
            if args["guild_id"] not in guilds or key in members:
                raise TestDSLExecutionError("member fixture references unknown or duplicate guild/member")
            members.add(key)
        elif op == "fixture.create_interaction":
            interaction_phase_started = True
            key = (args["guild_id"], args["user_id"])
            if args["guild_id"] not in guilds or key not in members:
                raise TestDSLExecutionError("interaction references an unknown guild or member")
            if active_interaction is not None and (not invoked or active_assertion_count == 0):
                raise TestDSLExecutionError("previous interaction was not fully asserted")
            active_interaction = (args["guild_id"], args["user_id"], args["command_name"])
            invoked = False
            active_assertion_count = 0
        elif op == "command.invoke":
            if active_interaction is None or invoked:
                raise TestDSLExecutionError("command invocation has no unique active interaction")
            if args["command_name"] != active_interaction[2]:
                raise TestDSLExecutionError("invoked command differs from interaction command")
            invoked = True
        else:
            if not invoked:
                raise TestDSLExecutionError("assertion must follow command invocation")
            active_assertion_count += 1

    if not invoked or active_assertion_count == 0:
        raise TestDSLExecutionError("case must invoke a command and assert its outcome")


def _adapter_assertion(adapter: FakeDiscordAdapter, op: str, args: dict[str, Any]) -> bool:
    if op == "assert.response":
        result = _call_adapter(adapter, "response_contains", args["contains"])
        return result if type(result) is bool else False
    if op == "assert.effect_count":
        result = _call_adapter(adapter, "effect_count", args["effect"])
        return type(result) is int and result == args["equals"]
    if op == "assert.effect_target":
        result = _call_adapter(adapter, "effect_target", args["effect"])
        return type(result) is str and result == args["target_id"]
    if op == "assert.no_effect":
        result = _call_adapter(adapter, "no_effect", args["effect"])
        return result if type(result) is bool else False
    if op == "assert.error_class":
        result = _call_adapter(adapter, "error_class")
        return type(result) is str and result == args["class_name"]
    raise TestDSLExecutionError("unsupported assertion operation")


def run_test_dsl(
    raw: str | bytes,
    *,
    expected_criterion_ids: list[str],
    adapter: FakeDiscordAdapter,
) -> dict[str, Any]:
    """Run validated steps against a trusted fake-Discord adapter.

    Adapter exceptions fail closed as CANNOT_VERIFY. Assertion mismatches are
    FAIL. The adapter must be hosted inside the disposable sandbox VM; this
    function is not itself a security boundary or VM launcher.
    """
    _validate_adapter(adapter)
    plan = validate_test_dsl(raw, expected_criterion_ids=expected_criterion_ids)
    for case in plan["cases"]:
        _preflight_case(case)

    criterion_results = []
    total_passed = 0
    total_failed = 0
    total_unverified = 0

    for case in plan["cases"]:
        criterion_id = case["criterion_id"]
        step_results = []
        criterion_status = "PASS"
        active_step_id = "adapter.reset_case"
        try:
            _call_adapter(adapter, "reset_case", criterion_id)
            for step in case["steps"]:
                active_step_id = step["step_id"]
                op, args = step["op"], step["args"]
                if op == "fixture.create_guild":
                    _call_adapter(adapter, "create_guild", args["guild_id"], args["owner_id"])
                    passed = True
                elif op == "fixture.create_member":
                    _call_adapter(adapter, "create_member", args["guild_id"], args["member_id"], list(args["permissions"]))
                    passed = True
                elif op == "fixture.create_interaction":
                    _call_adapter(adapter, "create_interaction", args["guild_id"], args["user_id"], args["command_name"])
                    passed = True
                elif op == "command.invoke":
                    _call_adapter(adapter, "invoke_command", args["command_name"])
                    passed = True
                else:
                    passed = _adapter_assertion(adapter, op, args)

                status = "PASS" if passed else "FAIL"
                step_results.append({"step_id": step["step_id"], "status": status})
                if not passed:
                    criterion_status = "FAIL"
                    total_failed += 1
                    break
                total_passed += 1
        except Exception as exc:
            # Do not copy exception messages or tracebacks into the report.
            criterion_status = "CANNOT_VERIFY"
            total_unverified += 1
            step_results.append({
                "step_id": active_step_id,
                "status": "CANNOT_VERIFY",
                "error_class": type(exc).__name__[:80],
            })

        criterion_results.append({
            "criterion_id": criterion_id,
            "status": criterion_status,
            "steps": step_results,
        })

    statuses = {item["status"] for item in criterion_results}
    overall = "CANNOT_VERIFY" if "CANNOT_VERIFY" in statuses else (
        "FAIL" if "FAIL" in statuses else "PASS"
    )
    return {
        "schema_version": 1,
        "status": overall,
        "criteria": criterion_results,
        "step_counts": {
            "passed": total_passed,
            "failed": total_failed,
            "cannot_verify": total_unverified,
        },
    }
