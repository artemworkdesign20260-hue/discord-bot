import json
import unittest

from sandbox_test_runner import TestDSLExecutionError, run_test_dsl


def valid_document():
    return {
        "schema_version": 1,
        "cases": [{
            "criterion_id": "AC-01",
            "steps": [
                {"step_id": "s1", "criterion_id": "AC-01", "op": "fixture.create_guild",
                 "args": {"guild_id": "guild-1", "owner_id": "owner-1"}},
                {"step_id": "s2", "criterion_id": "AC-01", "op": "fixture.create_member",
                 "args": {"guild_id": "guild-1", "member_id": "member-1",
                          "permissions": ["ban_members"]}},
                {"step_id": "s3", "criterion_id": "AC-01", "op": "fixture.create_interaction",
                 "args": {"guild_id": "guild-1", "user_id": "member-1", "command_name": "ban"}},
                {"step_id": "s4", "criterion_id": "AC-01", "op": "command.invoke",
                 "args": {"command_name": "ban"}},
                {"step_id": "s5", "criterion_id": "AC-01", "op": "assert.effect_count",
                 "args": {"effect": "ban", "equals": 1}},
                {"step_id": "s6", "criterion_id": "AC-01", "op": "assert.effect_target",
                 "args": {"effect": "ban", "target_id": "target-1"}},
                {"step_id": "s7", "criterion_id": "AC-01", "op": "assert.response",
                 "args": {"contains": "banned"}},
            ],
        }],
    }


class FakeAdapter:
    def __init__(self):
        self.calls = []
        self.effects = {"ban": 1}
        self.response = "member banned"
        self.target = "target-1"
        self.error = None
        self.expected_error_on_invoke = None
        self.fail_on = None

    def _call(self, name, *args):
        self.calls.append((name, args))
        if self.fail_on == name:
            raise RuntimeError("private secret must not appear in report")

    def reset_case(self, criterion_id):
        self._call("reset_case", criterion_id)

    def create_guild(self, guild_id, owner_id):
        self._call("create_guild", guild_id, owner_id)

    def create_member(self, guild_id, member_id, permissions):
        self._call("create_member", guild_id, member_id, permissions)

    def create_interaction(self, guild_id, user_id, command_name):
        self._call("create_interaction", guild_id, user_id, command_name)

    def invoke_command(self, command_name):
        self._call("invoke_command", command_name)
        self.error = self.expected_error_on_invoke

    def response_contains(self, expected):
        self._call("response_contains", expected)
        return expected in self.response

    def effect_count(self, effect):
        self._call("effect_count", effect)
        return self.effects.get(effect, 0)

    def effect_target(self, effect):
        self._call("effect_target", effect)
        return self.target

    def no_effect(self, effect):
        self._call("no_effect", effect)
        return self.effects.get(effect, 0) == 0

    def error_class(self):
        self._call("error_class")
        return self.error


class SandboxTestRunnerTests(unittest.TestCase):
    def run_plan(self, adapter=None, document=None):
        adapter = adapter or FakeAdapter()
        return run_test_dsl(
            json.dumps(valid_document() if document is None else document),
            expected_criterion_ids=["AC-01"],
            adapter=adapter,
        ), adapter

    def test_runs_fixed_fake_adapter_operations_and_passes(self):
        result, adapter = self.run_plan()
        self.assertEqual(result["status"], "PASS")
        self.assertEqual(result["criteria"][0]["status"], "PASS")
        self.assertEqual(result["step_counts"]["passed"], 7)
        self.assertEqual(adapter.calls[0][0], "reset_case")
        self.assertIn(("invoke_command", ("ban",)), adapter.calls)

    def test_adapter_is_reset_before_each_criterion_case(self):
        document = valid_document()
        second = json.loads(json.dumps(document["cases"][0]))
        second["criterion_id"] = "AC-02"
        for step in second["steps"]:
            step["criterion_id"] = "AC-02"
            step["step_id"] = "second-" + step["step_id"]
        document["cases"].append(second)
        adapter = FakeAdapter()
        result = run_test_dsl(
            json.dumps(document),
            expected_criterion_ids=["AC-01", "AC-02"],
            adapter=adapter,
        )
        self.assertEqual(result["status"], "PASS")
        resets = [call for call in adapter.calls if call[0] == "reset_case"]
        self.assertEqual(resets, [
            ("reset_case", ("AC-01",)),
            ("reset_case", ("AC-02",)),
        ])

    def test_assertion_mismatch_is_fail_not_pass(self):
        adapter = FakeAdapter()
        adapter.effects["ban"] = 0
        result, _ = self.run_plan(adapter)
        self.assertEqual(result["status"], "FAIL")
        self.assertEqual(result["step_counts"]["failed"], 1)

    def test_adapter_exception_is_cannot_verify_and_does_not_leak_message(self):
        adapter = FakeAdapter()
        adapter.fail_on = "invoke_command"
        result, _ = self.run_plan(adapter)
        rendered = json.dumps(result)
        self.assertEqual(result["status"], "CANNOT_VERIFY")
        self.assertNotIn("private secret", rendered)
        self.assertEqual(result["criteria"][0]["steps"][-1]["error_class"], "RuntimeError")

    def test_reset_failure_is_cannot_verify(self):
        adapter = FakeAdapter()
        adapter.fail_on = "reset_case"
        result, _ = self.run_plan(adapter)
        self.assertEqual(result["status"], "CANNOT_VERIFY")
        self.assertEqual(result["criteria"][0]["steps"][0]["step_id"], "adapter.reset_case")

    def test_boolean_is_not_accepted_as_effect_count(self):
        adapter = FakeAdapter()
        adapter.effect_count = lambda effect: True
        result, _ = self.run_plan(adapter)
        self.assertEqual(result["status"], "FAIL")

    def test_expected_command_error_can_be_asserted_without_becoming_infra_error(self):
        adapter = FakeAdapter()
        document = valid_document()
        steps = document["cases"][0]["steps"]
        steps[3]["op"] = "command.invoke"
        steps[3]["args"] = {"command_name": "ban"}
        steps[4] = {
            "step_id": "s5", "criterion_id": "AC-01", "op": "assert.error_class",
            "args": {"class_name": "MissingPermissions"},
        }
        steps[5:] = []
        adapter.expected_error_on_invoke = "MissingPermissions"
        result, _ = self.run_plan(adapter, document)
        self.assertEqual(result["status"], "PASS")

    def test_wrong_effect_target_fails(self):
        adapter = FakeAdapter()
        adapter.target = "attacker-controlled-target"
        result, _ = self.run_plan(adapter)
        self.assertEqual(result["status"], "FAIL")

    def test_invalid_flow_is_rejected_before_any_adapter_side_effect(self):
        adapter = FakeAdapter()
        document = valid_document()
        document["cases"][0]["steps"][2]["args"]["user_id"] = "missing-user"
        with self.assertRaises(TestDSLExecutionError):
            self.run_plan(adapter, document)
        self.assertEqual(adapter.calls, [])

    def test_invocation_must_match_interaction_command(self):
        adapter = FakeAdapter()
        document = valid_document()
        document["cases"][0]["steps"][3]["args"]["command_name"] = "kick"
        with self.assertRaises(TestDSLExecutionError):
            self.run_plan(adapter, document)
        self.assertEqual(adapter.calls, [])

    def test_fixtures_must_be_created_before_interactions(self):
        adapter = FakeAdapter()
        document = valid_document()
        document["cases"][0]["steps"].insert(3, {
            "step_id": "s-extra", "criterion_id": "AC-01",
            "op": "fixture.create_member",
            "args": {"guild_id": "guild-1", "member_id": "late-member",
                     "permissions": []},
        })
        with self.assertRaises(TestDSLExecutionError):
            self.run_plan(adapter, document)
        self.assertEqual(adapter.calls, [])

    def test_duplicate_guild_fixture_is_rejected_before_side_effects(self):
        adapter = FakeAdapter()
        document = valid_document()
        document["cases"][0]["steps"].insert(1, {
            "step_id": "s-extra", "criterion_id": "AC-01",
            "op": "fixture.create_guild",
            "args": {"guild_id": "guild-1", "owner_id": "owner-1"},
        })
        with self.assertRaises(TestDSLExecutionError):
            self.run_plan(adapter, document)
        self.assertEqual(adapter.calls, [])

    def test_assertions_must_follow_invocation(self):
        adapter = FakeAdapter()
        document = valid_document()
        document["cases"][0]["steps"][3], document["cases"][0]["steps"][4] = (
            document["cases"][0]["steps"][4], document["cases"][0]["steps"][3]
        )
        with self.assertRaises(TestDSLExecutionError):
            self.run_plan(adapter, document)
        self.assertEqual(adapter.calls, [])

    def test_unknown_criterion_coverage_is_rejected(self):
        adapter = FakeAdapter()
        with self.assertRaises(Exception):
            run_test_dsl(json.dumps(valid_document()),
                         expected_criterion_ids=["AC-02"], adapter=adapter)
        self.assertEqual(adapter.calls, [])

    def test_every_invocation_requires_its_own_assertion(self):
        adapter = FakeAdapter()
        document = valid_document()
        document["cases"][0]["steps"].extend([
            {"step_id": "s8", "criterion_id": "AC-01", "op": "fixture.create_interaction",
             "args": {"guild_id": "guild-1", "user_id": "member-1", "command_name": "ban"}},
            {"step_id": "s9", "criterion_id": "AC-01", "op": "command.invoke",
             "args": {"command_name": "ban"}},
        ])
        with self.assertRaises(TestDSLExecutionError):
            self.run_plan(adapter, document)
        self.assertEqual(adapter.calls, [])

    def test_no_adapter_is_rejected(self):
        with self.assertRaises(TestDSLExecutionError):
            run_test_dsl(json.dumps(valid_document()),
                         expected_criterion_ids=["AC-01"], adapter=None)

    def test_incomplete_adapter_is_rejected_before_any_side_effect(self):
        adapter = FakeAdapter()
        adapter.no_effect = None
        with self.assertRaises(TestDSLExecutionError):
            self.run_plan(adapter)
        self.assertEqual(adapter.calls, [])

    def test_non_callable_adapter_attribute_is_rejected_before_reset(self):
        adapter = FakeAdapter()
        adapter.invoke_command = "not-callable"
        with self.assertRaises(TestDSLExecutionError):
            self.run_plan(adapter)
        self.assertEqual(adapter.calls, [])

    def test_async_callable_adapter_object_is_rejected_before_side_effects(self):
        class AsyncCallable:
            async def __call__(self, *args):
                return None

        adapter = FakeAdapter()
        adapter.create_guild = AsyncCallable()
        with self.assertRaises(TestDSLExecutionError):
            self.run_plan(adapter)
        self.assertEqual(adapter.calls, [])

    def test_sync_adapter_method_returning_coroutine_is_cannot_verify(self):
        adapter = FakeAdapter()

        async def async_response(expected):
            return True

        adapter.response_contains = lambda expected: async_response(expected)
        result, _ = self.run_plan(adapter)
        self.assertEqual(result["status"], "CANNOT_VERIFY")
        self.assertEqual(result["criteria"][0]["steps"][-1]["status"], "CANNOT_VERIFY")

    def test_async_adapter_method_is_rejected_before_any_side_effect(self):
        adapter = FakeAdapter()

        async def async_create_guild(guild_id, owner_id):
            return None

        adapter.create_guild = async_create_guild
        with self.assertRaises(TestDSLExecutionError):
            self.run_plan(adapter)
        self.assertEqual(adapter.calls, [])


if __name__ == "__main__":
    unittest.main()
