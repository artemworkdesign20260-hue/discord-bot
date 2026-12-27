"""Input validation tests for provider-neutral operation ledger helpers."""
from __future__ import annotations

import unittest
import uuid

from order_operation_ledger import _identity_json, record_operation_observation


class OperationLedgerValidationTests(unittest.IsolatedAsyncioTestCase):
    def test_identity_rejects_non_string_top_level_object_keys(self):
        with self.assertRaisesRegex(ValueError, "JSON object keys must be strings"):
            _identity_json({1: "integer key"})

    def test_identity_rejects_non_string_nested_object_keys(self):
        with self.assertRaisesRegex(ValueError, "JSON object keys must be strings"):
            _identity_json({"metadata": [{"nested": {1: "integer key"}}]})

    def test_identity_rejects_circular_json_values_cleanly(self):
        value = {}
        value["self"] = value
        with self.assertRaisesRegex(ValueError, "finite JSON data"):
            _identity_json(value)

    def test_identity_accepts_nested_string_keys_and_json_values(self):
        encoded = _identity_json({"metadata": [{"branch": "main", "enabled": True}]})
        self.assertEqual(encoded, '{"metadata":[{"branch":"main","enabled":true}]}')

    async def test_observation_rejects_invalid_state_pairs_before_io(self):
        unsupported_states = ("PLANNED", "SUBMISSION_POSSIBLE")
        for observation_state in unsupported_states:
            with self.subTest(observation_state=observation_state):
                with self.assertRaisesRegex(ValueError, "unsupported observation state"):
                    await record_operation_observation(
                        None,
                        order_id=1,
                        operation_key="valid-key",
                        expected_state="SUBMISSION_POSSIBLE",
                        observation_state=observation_state,
                        evidence={"lookup": "not_found"},
                        owner_id=uuid.uuid4(),
                        generation=1,
                    )

        with self.assertRaisesRegex(ValueError, "invalid operation observation transition"):
            await record_operation_observation(
                None,
                order_id=1,
                operation_key="valid-key",
                expected_state="OUTCOME_UNKNOWN",
                observation_state="OUTCOME_UNKNOWN",
                evidence={"lookup": "not_found"},
                owner_id=uuid.uuid4(),
                generation=1,
            )

    async def test_observation_rejects_unhashable_state_values_cleanly(self):
        with self.assertRaisesRegex(ValueError, "expected_state"):
            await record_operation_observation(
                None,
                order_id=1,
                operation_key="valid-key",
                expected_state=[],
                observation_state="CONFIRMED",
                evidence={"provider": "github"},
                owner_id=uuid.uuid4(),
                generation=1,
            )

    async def test_observation_rejects_empty_or_non_string_operation_key_before_io(self):
        for key in ("", "   ", None, 123):
            with self.subTest(operation_key=key):
                with self.assertRaisesRegex(ValueError, "operation_key"):
                    await record_operation_observation(
                        None,
                        order_id=1,
                        operation_key=key,
                        expected_state="SUBMISSION_POSSIBLE",
                        observation_state="OUTCOME_UNKNOWN",
                        evidence={"lookup": "not_found"},
                        owner_id=uuid.uuid4(),
                        generation=1,
                    )


if __name__ == "__main__":
    unittest.main()
