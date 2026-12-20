import json
import unittest

from sandbox_test_dsl import TestDSLValidationError, validate_test_dsl


CRITERIA = ["AC-01"]


def document():
    return {
        "schema_version": 1,
        "cases": [{
            "criterion_id": "AC-01",
            "steps": [
                {"step_id": "s1", "criterion_id": "AC-01", "op": "fixture.create_guild",
                 "args": {"guild_id": "guild-1", "owner_id": "user-1"}},
                {"step_id": "s2", "criterion_id": "AC-01", "op": "fixture.create_member",
                 "args": {"guild_id": "guild-1", "member_id": "user-2",
                          "permissions": ["ban_members"]}},
                {"step_id": "s3", "criterion_id": "AC-01", "op": "fixture.create_interaction",
                 "args": {"guild_id": "guild-1", "user_id": "user-2", "command_name": "ban"}},
                {"step_id": "s4", "criterion_id": "AC-01", "op": "command.invoke",
                 "args": {"command_name": "ban"}},
                {"step_id": "s5", "criterion_id": "AC-01", "op": "assert.effect_count",
                 "args": {"effect": "ban", "equals": 1}},
                {"step_id": "s6", "criterion_id": "AC-01", "op": "assert.effect_target",
                 "args": {"effect": "ban", "target_id": "user-3"}},
                {"step_id": "s7", "criterion_id": "AC-01", "op": "assert.response",
                 "args": {"contains": "banned"}},
            ],
        }],
    }


class DeclarativeTestDSLTests(unittest.TestCase):
    def validate(self, value=None, expected=CRITERIA):
        return validate_test_dsl(json.dumps(document() if value is None else value),
                                 expected_criterion_ids=expected)

    def test_valid_dsl_is_normalized_without_execution(self):
        result = self.validate()
        self.assertEqual(result["step_count"], 7)
        self.assertEqual(result["cases"][0]["criterion_id"], "AC-01")

    def test_unknown_operation_is_rejected(self):
        value = document()
        value["cases"][0]["steps"][0]["op"] = "python.exec"
        with self.assertRaises(TestDSLValidationError):
            self.validate(value)

    def test_extra_or_missing_fields_are_rejected(self):
        value = document()
        value["cases"][0]["steps"][0]["args"]["shell"] = "echo unsafe"
        with self.assertRaises(TestDSLValidationError):
            self.validate(value)
        value = document()
        del value["cases"][0]["steps"][0]["args"]["owner_id"]
        with self.assertRaises(TestDSLValidationError):
            self.validate(value)

    def test_duplicate_step_ids_are_rejected(self):
        value = document()
        value["cases"][0]["steps"][1]["step_id"] = "s1"
        with self.assertRaises(TestDSLValidationError):
            self.validate(value)

    def test_step_cannot_reference_another_criterion(self):
        value = document()
        value["cases"][0]["steps"][0]["criterion_id"] = "AC-02"
        with self.assertRaises(TestDSLValidationError):
            self.validate(value)

    def test_missing_extra_or_reordered_criteria_are_rejected(self):
        value = document()
        value["cases"].append({"criterion_id": "AC-02", "steps": [
            {"step_id": "s8", "criterion_id": "AC-02", "op": "assert.no_effect",
             "args": {"effect": "ban"}}
        ]})
        with self.assertRaises(TestDSLValidationError):
            self.validate(value)
        with self.assertRaises(TestDSLValidationError):
            self.validate(document(), expected=["AC-02"])

    def test_bool_schema_version_is_rejected(self):
        value = document()
        value["schema_version"] = True
        with self.assertRaises(TestDSLValidationError):
            self.validate(value)

    def test_boolean_assertion_count_is_rejected(self):
        value = document()
        value["cases"][0]["steps"][4]["args"]["equals"] = True
        with self.assertRaises(TestDSLValidationError):
            self.validate(value)

    def test_unapproved_permission_and_effect_are_rejected(self):
        value = document()
        value["cases"][0]["steps"][1]["args"]["permissions"] = ["administrator-ish"]
        with self.assertRaises(TestDSLValidationError):
            self.validate(value)
        value = document()
        value["cases"][0]["steps"][4]["args"]["effect"] = "shell"
        with self.assertRaises(TestDSLValidationError):
            self.validate(value)

    def test_unhashable_effect_and_error_class_are_rejected_cleanly(self):
        value = document()
        value["cases"][0]["steps"][4]["args"]["effect"] = []
        with self.assertRaises(TestDSLValidationError):
            self.validate(value)
        value = document()
        value["cases"][0]["steps"][0] = {
            "step_id": "s1", "criterion_id": "AC-01", "op": "assert.error_class",
            "args": {"class_name": []},
        }
        with self.assertRaises(TestDSLValidationError):
            self.validate(value)

    def test_duplicate_json_object_keys_are_rejected(self):
        raw = '{"schema_version":1,"schema_version":1,"cases":[]}'
        with self.assertRaises(TestDSLValidationError):
            validate_test_dsl(raw, expected_criterion_ids=CRITERIA)

    def test_oversized_or_invalid_json_is_rejected(self):
        with self.assertRaises(TestDSLValidationError):
            validate_test_dsl(" " * 65537, expected_criterion_ids=CRITERIA)
        with self.assertRaises(TestDSLValidationError):
            validate_test_dsl("{", expected_criterion_ids=CRITERIA)

    def test_empty_cases_and_too_many_steps_are_rejected(self):
        value = document()
        value["cases"][0]["steps"] = []
        with self.assertRaises(TestDSLValidationError):
            self.validate(value)
        value = document()
        value["cases"][0]["steps"] = value["cases"][0]["steps"] * 15
        with self.assertRaises(TestDSLValidationError):
            self.validate(value)


if __name__ == "__main__":
    unittest.main()
