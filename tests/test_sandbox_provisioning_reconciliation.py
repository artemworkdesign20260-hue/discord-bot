import unittest

from sandbox_provisioning_reconciliation import (
    ProviderLookupState,
    ReconciliationAction,
    decide_create_reconciliation,
)


class CreateReconciliationPolicyTests(unittest.TestCase):
    def decide(self, **overrides):
        values = {
            "lookup_state": ProviderLookupState.UNKNOWN,
            "cancel_requested": False,
            "lookup_authoritative": False,
            "identity_matches_intent": True,
            "absence_is_authoritative": False,
            "consistency_window_elapsed": False,
            "idempotency_replay_safe": False,
        }
        values.update(overrides)
        return decide_create_reconciliation(**values)

    def test_exact_authoritative_resource_is_registered(self):
        result = self.decide(lookup_state=ProviderLookupState.FOUND, lookup_authoritative=True)
        self.assertEqual(result.action, ReconciliationAction.REGISTER_FOUND_RESOURCE)

    def test_found_resource_is_registered_even_after_cancellation(self):
        result = self.decide(lookup_state=ProviderLookupState.FOUND, cancel_requested=True, lookup_authoritative=True)
        self.assertEqual(result.action, ReconciliationAction.REGISTER_FOUND_RESOURCE)

    def test_non_authoritative_found_result_retries_lookup(self):
        result = self.decide(lookup_state=ProviderLookupState.FOUND, lookup_authoritative=False)
        self.assertEqual(result.action, ReconciliationAction.RETRY_LOOKUP)

    def test_wrong_resource_identity_requires_manual_review(self):
        result = self.decide(lookup_state=ProviderLookupState.FOUND, lookup_authoritative=True, identity_matches_intent=False)
        self.assertEqual(result.action, ReconciliationAction.MANUAL_REVIEW)

    def test_unknown_never_authorizes_create(self):
        result = self.decide(lookup_state=ProviderLookupState.UNKNOWN, lookup_authoritative=True, absence_is_authoritative=True, consistency_window_elapsed=True)
        self.assertEqual(result.action, ReconciliationAction.RETRY_LOOKUP)

    def test_non_authoritative_absence_never_authorizes_create(self):
        result = self.decide(lookup_state=ProviderLookupState.CONFIRMED_ABSENT, lookup_authoritative=False, absence_is_authoritative=True, consistency_window_elapsed=True)
        self.assertEqual(result.action, ReconciliationAction.RETRY_LOOKUP)

    def test_provider_without_strong_absence_guarantee_never_authorizes_create(self):
        result = self.decide(lookup_state=ProviderLookupState.CONFIRMED_ABSENT, lookup_authoritative=True, absence_is_authoritative=False, consistency_window_elapsed=True)
        self.assertEqual(result.action, ReconciliationAction.RETRY_LOOKUP)

    def test_absence_before_consistency_window_never_authorizes_create(self):
        result = self.decide(lookup_state=ProviderLookupState.CONFIRMED_ABSENT, lookup_authoritative=True, absence_is_authoritative=True, consistency_window_elapsed=False)
        self.assertEqual(result.action, ReconciliationAction.RETRY_LOOKUP)

    def test_confirmed_absence_after_window_without_replay_guarantee_requires_review(self):
        result = self.decide(lookup_state=ProviderLookupState.CONFIRMED_ABSENT, lookup_authoritative=True, absence_is_authoritative=True, consistency_window_elapsed=True, idempotency_replay_safe=False)
        self.assertEqual(result.action, ReconciliationAction.MANUAL_REVIEW)

    def test_confirmed_absence_after_window_with_replay_guarantee_allows_same_key_create(self):
        result = self.decide(lookup_state=ProviderLookupState.CONFIRMED_ABSENT, lookup_authoritative=True, absence_is_authoritative=True, consistency_window_elapsed=True, idempotency_replay_safe=True)
        self.assertEqual(result.action, ReconciliationAction.CREATE_WITH_SAME_IDEMPOTENCY_KEY)

    def test_cancelled_and_confirmed_absent_stops_without_create(self):
        result = self.decide(lookup_state=ProviderLookupState.CONFIRMED_ABSENT, cancel_requested=True, lookup_authoritative=True, absence_is_authoritative=True, consistency_window_elapsed=True)
        self.assertEqual(result.action, ReconciliationAction.STOP_CANCELLED)

    def test_invalid_boolean_inputs_are_rejected(self):
        with self.assertRaises(ValueError):
            self.decide(cancel_requested=1)
        with self.assertRaises(ValueError):
            self.decide(idempotency_replay_safe=1)

    def test_invalid_lookup_state_is_rejected(self):
        with self.assertRaises(ValueError):
            self.decide(lookup_state="ABSENT")


if __name__ == "__main__":
    unittest.main()
