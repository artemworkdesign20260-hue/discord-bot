import asyncio
import unittest
from datetime import datetime, timedelta, timezone

from sandbox_provider_cleanup import (
    CleanupStatus,
    ProviderObservation,
    ProviderResource,
    cleanup_retry_at_utc,
    cleanup_retry_delay_seconds,
    request_and_verify_cleanup,
)


RESOURCE = ProviderResource(
    job_id="job-123",
    provider="provider-x",
    account_scope="account-prod-1",
    resource_id="vm-456",
    idempotency_key="cleanup-job-123",
)
NOW = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)


class FakeProvider:
    def __init__(self, observation=None, error=None, terminate_error=None):
        self.observation = observation
        self.error = error
        self.terminate_error = terminate_error
        self.terminate_calls = []
        self.status_calls = []

    async def terminate(self, resource):
        self.terminate_calls.append(resource)
        if self.terminate_error:
            raise self.terminate_error

    async def get_status(self, resource):
        self.status_calls.append(resource)
        if self.error:
            raise self.error
        return self.observation


def observation(status, **overrides):
    fields = {
        "job_id": RESOURCE.job_id,
        "provider": RESOURCE.provider,
        "account_scope": RESOURCE.account_scope,
        "resource_id": RESOURCE.resource_id,
        "status": status,
        "observed_at": NOW,
        "authoritative": True,
    }
    fields.update(overrides)
    return ProviderObservation(**fields)



class CleanupRetryPolicyTests(unittest.TestCase):
    def test_retry_at_utc_returns_persistable_due_time(self):
        now = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
        due = cleanup_retry_at_utc(
            now, 3, base_delay_seconds=10, max_delay_seconds=100,
            jitter_ratio=0, jitter_sample=0.5,
        )
        self.assertEqual(due, now + timedelta(seconds=40))

    def test_retry_at_rejects_naive_or_non_utc_time(self):
        for now in (
            datetime(2026, 12, 20, 12, 0),
            datetime(2026, 12, 20, 12, 0, tzinfo=timezone(timedelta(hours=2))),
        ):
            with self.subTest(now=now):
                with self.assertRaises(ValueError):
                    cleanup_retry_at_utc(now, 1)

    def test_exponential_backoff_grows_until_cap(self):
        delays = [
            cleanup_retry_delay_seconds(attempt, jitter_ratio=0)
            for attempt in range(1, 10)
        ]
        self.assertEqual(delays[:5], [5, 10, 20, 40, 80])
        self.assertEqual(delays[-1], 900)

    def test_jitter_bounds_are_deterministic(self):
        low = cleanup_retry_delay_seconds(
            3, base_delay_seconds=10, max_delay_seconds=100,
            jitter_ratio=0.2, jitter_sample=0,
        )
        high = cleanup_retry_delay_seconds(
            3, base_delay_seconds=10, max_delay_seconds=100,
            jitter_ratio=0.2, jitter_sample=1,
        )
        self.assertAlmostEqual(low, 32)
        self.assertAlmostEqual(high, 48)

    def test_jitter_never_exceeds_maximum_delay(self):
        delay = cleanup_retry_delay_seconds(
            20, max_delay_seconds=60, jitter_ratio=0.5, jitter_sample=1,
        )
        self.assertEqual(delay, 60)

    def test_invalid_retry_policy_values_are_rejected(self):
        invalid = [
            (0, {}),
            (True, {}),
            (1, {"base_delay_seconds": 0}),
            (1, {"base_delay_seconds": True}),
            (1, {"max_delay_seconds": 4}),
            (1, {"max_delay_seconds": 86401}),
            (1, {"jitter_ratio": -0.1}),
            (1, {"jitter_ratio": 0.6}),
            (1, {"jitter_ratio": True}),
            (1, {"jitter_sample": -0.1}),
            (1, {"jitter_sample": 1.1}),
            (1, {"jitter_sample": False}),
        ]
        for attempt, options in invalid:
            with self.subTest(attempt=attempt, options=options):
                with self.assertRaises(ValueError):
                    cleanup_retry_delay_seconds(attempt, **options)


class ProviderCleanupContractTests(unittest.IsolatedAsyncioTestCase):
    async def test_terminated_status_confirms_exact_resource(self):
        adapter = FakeProvider(observation(CleanupStatus.TERMINATED))
        result = await request_and_verify_cleanup(adapter, RESOURCE, now=NOW)
        self.assertTrue(result.confirmed)
        self.assertEqual(result.reason, "provider_confirmed")
        self.assertEqual(adapter.terminate_calls, [RESOURCE])

    async def test_authoritative_absence_confirms_exact_resource(self):
        adapter = FakeProvider(observation(CleanupStatus.ABSENT))
        result = await request_and_verify_cleanup(adapter, RESOURCE, now=NOW)
        self.assertTrue(result.confirmed)

    async def test_successful_terminate_request_is_not_enough(self):
        for status in (
            CleanupStatus.STOPPING,
            CleanupStatus.RUNNING,
            CleanupStatus.UNKNOWN,
            CleanupStatus.ERROR,
        ):
            with self.subTest(status=status):
                result = await request_and_verify_cleanup(
                    FakeProvider(observation(status)), RESOURCE, now=NOW
                )
                self.assertFalse(result.confirmed)

    async def test_wrong_account_scope_never_confirms_cleanup(self):
        result = await request_and_verify_cleanup(
            FakeProvider(observation(
                CleanupStatus.ABSENT, account_scope="account-other"
            )),
            RESOURCE, now=NOW,
        )
        self.assertFalse(result.confirmed)
        self.assertEqual(result.reason, "resource_identity_mismatch")

    async def test_wrong_resource_id_never_confirms_cleanup(self):
        result = await request_and_verify_cleanup(
            FakeProvider(observation(
                CleanupStatus.TERMINATED, resource_id="vm-someone-else"
            )),
            RESOURCE, now=NOW,
        )
        self.assertFalse(result.confirmed)

    async def test_provider_error_fails_closed(self):
        result = await request_and_verify_cleanup(
            FakeProvider(error=TimeoutError()), RESOURCE, now=NOW
        )
        self.assertFalse(result.confirmed)
        self.assertEqual(result.reason, "provider_error")

    async def test_termination_error_does_not_query_or_confirm(self):
        adapter = FakeProvider(
            observation(CleanupStatus.TERMINATED),
            terminate_error=TimeoutError(),
        )
        result = await request_and_verify_cleanup(adapter, RESOURCE, now=NOW)
        self.assertFalse(result.confirmed)
        self.assertEqual(result.reason, "provider_error")
        self.assertEqual(adapter.status_calls, [])

    async def test_provider_termination_timeout_fails_closed(self):
        class HangingProvider(FakeProvider):
            async def terminate(self, resource):
                self.terminate_calls.append(resource)
                await asyncio.sleep(0.1)

        adapter = HangingProvider(observation(CleanupStatus.TERMINATED))
        result = await request_and_verify_cleanup(
            adapter, RESOURCE, now=NOW, provider_call_timeout_seconds=0.01
        )
        self.assertFalse(result.confirmed)
        self.assertEqual(result.reason, "provider_error")
        self.assertEqual(adapter.status_calls, [])

    async def test_provider_status_timeout_fails_closed(self):
        class HangingProvider(FakeProvider):
            async def get_status(self, resource):
                self.status_calls.append(resource)
                await asyncio.sleep(0.1)

        adapter = HangingProvider()
        result = await request_and_verify_cleanup(
            adapter, RESOURCE, now=NOW, provider_call_timeout_seconds=0.01
        )
        self.assertFalse(result.confirmed)
        self.assertEqual(result.reason, "provider_error")

    async def test_invalid_provider_timeout_is_rejected(self):
        adapter = FakeProvider(observation(CleanupStatus.TERMINATED))
        for timeout in (0, -1, 301, True, None, "1"):
            with self.subTest(timeout=timeout):
                with self.assertRaises(ValueError):
                    await request_and_verify_cleanup(
                        adapter, RESOURCE, now=NOW,
                        provider_call_timeout_seconds=timeout,
                    )
        self.assertEqual(adapter.terminate_calls, [])

    async def test_invalid_freshness_policy_is_rejected(self):
        with self.assertRaises(ValueError):
            await request_and_verify_cleanup(
                FakeProvider(observation(CleanupStatus.TERMINATED)),
                RESOURCE, now=NOW, max_observation_age_seconds=0,
            )

    async def test_non_utc_clock_is_rejected(self):
        from datetime import timedelta
        with self.assertRaises(ValueError):
            await request_and_verify_cleanup(
                FakeProvider(observation(CleanupStatus.TERMINATED)),
                RESOURCE,
                now=datetime(2026, 12, 20, 13, 0, tzinfo=timezone(timedelta(hours=1))),
            )

    async def test_malformed_observation_fails_closed(self):
        result = await request_and_verify_cleanup(FakeProvider(object()), RESOURCE, now=NOW)
        self.assertFalse(result.confirmed)
        self.assertEqual(result.reason, "invalid_observation")

    async def test_omitted_authoritative_flag_defaults_to_fail_closed(self):
        item = observation(CleanupStatus.ABSENT)
        fields = {
            "job_id": item.job_id,
            "provider": item.provider,
            "account_scope": item.account_scope,
            "resource_id": item.resource_id,
            "status": item.status,
            "observed_at": item.observed_at,
        }
        adapter = FakeProvider(ProviderObservation(**fields))
        result = await request_and_verify_cleanup(adapter, RESOURCE, now=NOW)
        self.assertFalse(result.confirmed)
        self.assertEqual(result.reason, "non_authoritative_observation")

    async def test_non_authoritative_terminal_observations_never_confirm_cleanup(self):
        for status in (CleanupStatus.TERMINATED, CleanupStatus.ABSENT):
            with self.subTest(status=status):
                adapter = FakeProvider(observation(status, authoritative=False))
                result = await request_and_verify_cleanup(adapter, RESOURCE, now=NOW)
                self.assertFalse(result.confirmed)
                self.assertEqual(result.reason, "non_authoritative_observation")

    def test_authoritative_flag_must_be_a_real_boolean(self):
        with self.assertRaises(ValueError):
            observation(CleanupStatus.ABSENT, authoritative=1)

    async def test_stale_terminal_observation_fails_closed(self):
        stale = observation(
            CleanupStatus.TERMINATED,
            observed_at=datetime(2026, 12, 20, 11, 58, tzinfo=timezone.utc),
        )
        result = await request_and_verify_cleanup(
            FakeProvider(stale), RESOURCE, now=NOW,
        )
        self.assertFalse(result.confirmed)
        self.assertEqual(result.reason, "stale_observation")

    async def test_future_terminal_observation_fails_closed(self):
        future = observation(
            CleanupStatus.TERMINATED,
            observed_at=datetime(2026, 12, 20, 12, 1, tzinfo=timezone.utc),
        )
        result = await request_and_verify_cleanup(
            FakeProvider(future), RESOURCE, now=NOW,
        )
        self.assertFalse(result.confirmed)
        self.assertEqual(result.reason, "observation_from_future")

    def test_resource_identity_requires_account_scope(self):
        with self.assertRaises(ValueError):
            ProviderResource(
                job_id="job-1", provider="provider-x", account_scope="",
                resource_id="vm-1", idempotency_key="cleanup-1",
            )

    def test_observation_requires_utc_timestamp(self):
        with self.assertRaises(ValueError):
            observation(
                CleanupStatus.TERMINATED,
                observed_at=datetime(2026, 12, 20, 12, 0),
            )


if __name__ == "__main__":
    unittest.main()
