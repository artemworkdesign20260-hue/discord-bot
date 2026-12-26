import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from order_lease_persistence import (
    OrderLeaseOwnershipLost,
    OrderLeasePersistenceUncertain,
)
from order_lease_worker import OrderLeaseWriter
from provider_operation_runtime import (
    ProviderOperationOutcomeUnknown,
    ProviderOperationRecoveryRequired,
    ProviderOperationRejectedNoEffect,
    execute_fenced_provider_operation,
)


class FakeWriter:
    def __init__(self, state="PLANNED", result=None, authorization=True):
        self.state = state
        self.result = result
        self.authorization = authorization
        self.calls = []

    async def plan_provider_operation(self, **kwargs):
        self.calls.append(("plan", kwargs))
        return SimpleNamespace(
            operation=SimpleNamespace(state=self.state, result=self.result)
        )

    async def authorize_provider_operation(self, **kwargs):
        self.calls.append(("authorize", kwargs))
        return object() if self.authorization else None

    async def observe_provider_operation(self, **kwargs):
        self.calls.append(("observe", kwargs))


class ProviderOperationRuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_terminal_finalize_waits_until_provider_submission_and_confirmation_finish(self):
        entered = asyncio.Event()
        release = asyncio.Event()

        class Context:
            order_id = 41
            save_active = AsyncMock()
            finalize = AsyncMock()
            plan_provider_operation = AsyncMock(
                return_value=SimpleNamespace(
                    operation=SimpleNamespace(state="PLANNED", result=None)
                )
            )
            authorize_provider_operation = AsyncMock(return_value=object())
            observe_provider_operation = AsyncMock()

        context = Context()
        writer = OrderLeaseWriter(context)

        async def submit():
            entered.set()
            await release.wait()
            return {"commit": "abc123"}

        operation_task = asyncio.create_task(
            execute_fenced_provider_operation(
                writer,
                order_id=41,
                operation_key="github_publish:project",
                provider="github",
                operation_kind="publish_repository",
                provider_identity={"repository": "owner/repo"},
                fingerprint_version="sha256-json-v1",
                request_fingerprint="sha256:request",
                submit=submit,
            )
        )
        await asyncio.wait_for(entered.wait(), timeout=2)
        terminal_task = asyncio.create_task(
            writer.save(type("Order", (), {"status": "COMPLETED"})())
        )
        await asyncio.sleep(0)
        context.finalize.assert_not_awaited()
        release.set()
        self.assertEqual(await asyncio.wait_for(operation_task, timeout=2), {"commit": "abc123"})
        await asyncio.wait_for(terminal_task, timeout=2)
        context.finalize.assert_awaited_once()

    async def test_fresh_operation_authorizes_once_and_records_confirmation(self):
        writer = FakeWriter()
        submit = AsyncMock(return_value={"commit": "abc123"})

        result = await execute_fenced_provider_operation(
            writer,
            order_id=41,
            operation_key="github_publish:project",
            provider="github",
            operation_kind="publish_repository",
            provider_identity={"repository": "owner/repo", "branch": "generated/order_41"},
            fingerprint_version="sha256-json-v1",
            request_fingerprint="sha256:request",
            submit=submit,
        )

        self.assertEqual(result, {"commit": "abc123"})
        submit.assert_awaited_once()
        self.assertEqual([call[0] for call in writer.calls], ["plan", "authorize", "observe"])
        self.assertEqual(writer.calls[-1][1]["observation_state"], "CONFIRMED")
        self.assertEqual(writer.calls[-1][1]["evidence"], {"commit": "abc123"})

    async def test_confirmed_operation_reuses_durable_evidence_without_provider_call(self):
        evidence = {"commit": "confirmed-sha"}
        writer = FakeWriter(state="CONFIRMED", result=evidence)
        submit = AsyncMock()

        result = await execute_fenced_provider_operation(
            writer,
            order_id=41,
            operation_key="github_publish:project",
            provider="github",
            operation_kind="publish_repository",
            provider_identity={"repository": "owner/repo", "branch": "generated/order_41"},
            fingerprint_version="sha256-json-v1",
            request_fingerprint="sha256:request",
            submit=submit,
        )

        self.assertEqual(result, evidence)
        submit.assert_not_awaited()
        self.assertEqual([call[0] for call in writer.calls], ["plan"])

    async def test_unknown_or_submitted_operation_never_retries(self):
        for state in ("SUBMISSION_POSSIBLE", "OUTCOME_UNKNOWN"):
            with self.subTest(state=state):
                writer = FakeWriter(state=state)
                submit = AsyncMock()
                with self.assertRaises(ProviderOperationRecoveryRequired):
                    await execute_fenced_provider_operation(
                        writer,
                        order_id=41,
                        operation_key="github_publish:project",
                        provider="github",
                        operation_kind="publish_repository",
                        provider_identity={"repository": "owner/repo", "branch": "generated/order_41"},
                        fingerprint_version="sha256-json-v1",
                        request_fingerprint="sha256:request",
                        submit=submit,
                    )
                submit.assert_not_awaited()
                self.assertEqual([call[0] for call in writer.calls], ["plan"])

    async def test_planned_operation_adopts_exact_legacy_resource_before_authorizing_submit(self):
        writer = FakeWriter(state="PLANNED")
        evidence = {"message_id": "987654321"}
        reconcile = AsyncMock(return_value=evidence)
        submit = AsyncMock()

        result = await execute_fenced_provider_operation(
            writer,
            order_id=41,
            operation_key="discord_completion_notice:123",
            provider="discord",
            operation_kind="send_completion_notice",
            provider_identity={"channel_id": "123"},
            fingerprint_version="sha256-json-v1",
            request_fingerprint="sha256:request",
            submit=submit,
            reconcile=reconcile,
            reconcile_planned=True,
        )

        self.assertEqual(result, evidence)
        reconcile.assert_awaited_once()
        submit.assert_not_awaited()
        self.assertEqual([call[0] for call in writer.calls], ["plan", "authorize", "observe"])
        self.assertEqual(writer.calls[-1][1]["expected_state"], "SUBMISSION_POSSIBLE")
        self.assertEqual(writer.calls[-1][1]["observation_state"], "CONFIRMED")

    async def test_planned_preflight_negative_lookup_authorizes_only_one_fresh_submit(self):
        writer = FakeWriter(state="PLANNED")
        reconcile = AsyncMock(return_value=None)
        submit = AsyncMock(return_value={"message_id": "987654321"})

        result = await execute_fenced_provider_operation(
            writer,
            order_id=41,
            operation_key="discord_completion_notice:123",
            provider="discord",
            operation_kind="send_completion_notice",
            provider_identity={"channel_id": "123"},
            fingerprint_version="sha256-json-v1",
            request_fingerprint="sha256:request",
            submit=submit,
            reconcile=reconcile,
            reconcile_planned=True,
        )

        self.assertEqual(result, {"message_id": "987654321"})
        reconcile.assert_awaited_once()
        submit.assert_awaited_once()
        self.assertEqual([call[0] for call in writer.calls], ["plan", "authorize", "observe"])

    async def test_unknown_operation_reconciles_exact_resource_before_resume(self):
        evidence = {"commit": "recovered-sha", "files": 2}
        writer = FakeWriter(state="OUTCOME_UNKNOWN")
        submit = AsyncMock()
        reconcile = AsyncMock(return_value=evidence)

        result = await execute_fenced_provider_operation(
            writer,
            order_id=41,
            operation_key="github_publish:project",
            provider="github",
            operation_kind="publish_repository",
            provider_identity={"repository": "owner/repo", "branch": "generated/order_41"},
            fingerprint_version="sha256-json-v1",
            request_fingerprint="sha256:request",
            submit=submit,
            reconcile=reconcile,
        )

        self.assertEqual(result, evidence)
        reconcile.assert_awaited_once()
        submit.assert_not_awaited()
        self.assertEqual([call[0] for call in writer.calls], ["plan", "observe"])
        self.assertEqual(writer.calls[-1][1]["expected_state"], "OUTCOME_UNKNOWN")
        self.assertEqual(writer.calls[-1][1]["observation_state"], "CONFIRMED")

    async def test_negative_reconciliation_keeps_operation_blocked(self):
        writer = FakeWriter(state="SUBMISSION_POSSIBLE")
        submit = AsyncMock()
        reconcile = AsyncMock(return_value=None)

        with self.assertRaises(ProviderOperationRecoveryRequired):
            await execute_fenced_provider_operation(
                writer,
                order_id=41,
                operation_key="github_publish:project",
                provider="github",
                operation_kind="publish_repository",
                provider_identity={"repository": "owner/repo", "branch": "generated/order_41"},
                fingerprint_version="sha256-json-v1",
                request_fingerprint="sha256:request",
                submit=submit,
                reconcile=reconcile,
            )

        reconcile.assert_awaited_once()
        submit.assert_not_awaited()
        self.assertEqual([call[0] for call in writer.calls], ["plan"])

    async def test_reconciliation_api_error_keeps_operation_blocked(self):
        writer = FakeWriter(state="OUTCOME_UNKNOWN")
        submit = AsyncMock()
        reconcile = AsyncMock(side_effect=TimeoutError("GitHub read failed"))

        with self.assertRaises(ProviderOperationRecoveryRequired):
            await execute_fenced_provider_operation(
                writer,
                order_id=41,
                operation_key="github_publish:project",
                provider="github",
                operation_kind="publish_repository",
                provider_identity={"repository": "owner/repo", "branch": "generated/order_41"},
                fingerprint_version="sha256-json-v1",
                request_fingerprint="sha256:request",
                submit=submit,
                reconcile=reconcile,
            )

        submit.assert_not_awaited()
        self.assertEqual([call[0] for call in writer.calls], ["plan"])

    async def test_worker_cancellation_after_authorization_recovers_without_resubmission(self):
        class DurableFakeWriter(FakeWriter):
            async def authorize_provider_operation(self, **kwargs):
                self.calls.append(("authorize", kwargs))
                if self.state != "PLANNED":
                    return None
                self.state = "SUBMISSION_POSSIBLE"
                return object()

            async def observe_provider_operation(self, **kwargs):
                self.calls.append(("observe", kwargs))
                self.state = kwargs["observation_state"]
                self.result = kwargs["evidence"]

        writer = DurableFakeWriter()
        interrupted_submit = AsyncMock(side_effect=asyncio.CancelledError())

        with self.assertRaises(asyncio.CancelledError):
            await execute_fenced_provider_operation(
                writer,
                order_id=41,
                operation_key="render_create:service",
                provider="render",
                operation_kind="create_service",
                provider_identity={"service_name": "grox-order-41-ab12cd"},
                fingerprint_version="sha256-json-v1",
                request_fingerprint="sha256:request",
                submit=interrupted_submit,
            )

        self.assertEqual(writer.state, "SUBMISSION_POSSIBLE")
        self.assertEqual([call[0] for call in writer.calls], ["plan", "authorize"])
        interrupted_submit.assert_awaited_once()

        recovered = {"id": "srv-123", "url": "https://service.onrender.com"}
        reconcile = AsyncMock(return_value=recovered)
        second_submit = AsyncMock()

        result = await execute_fenced_provider_operation(
            writer,
            order_id=41,
            operation_key="render_create:service",
            provider="render",
            operation_kind="create_service",
            provider_identity={"service_name": "grox-order-41-ab12cd"},
            fingerprint_version="sha256-json-v1",
            request_fingerprint="sha256:request",
            submit=second_submit,
            reconcile=reconcile,
        )

        self.assertEqual(result, recovered)
        self.assertEqual(writer.state, "CONFIRMED")
        reconcile.assert_awaited_once()
        second_submit.assert_not_awaited()
        self.assertEqual(
            [call[0] for call in writer.calls],
            ["plan", "authorize", "plan", "observe"],
        )
        self.assertEqual(writer.calls[-1][1]["expected_state"], "SUBMISSION_POSSIBLE")
        self.assertEqual(writer.calls[-1][1]["observation_state"], "CONFIRMED")

    async def test_provider_exception_is_persisted_as_unknown_and_not_retried(self):
        writer = FakeWriter()
        submit = AsyncMock(side_effect=TimeoutError("provider timeout"))

        with self.assertRaises(ProviderOperationOutcomeUnknown):
            await execute_fenced_provider_operation(
                writer,
                order_id=41,
                operation_key="github_publish:project",
                provider="github",
                operation_kind="publish_repository",
                provider_identity={"repository": "owner/repo", "branch": "generated/order_41"},
                fingerprint_version="sha256-json-v1",
                request_fingerprint="sha256:request",
                submit=submit,
            )

        self.assertEqual([call[0] for call in writer.calls], ["plan", "authorize", "observe"])
        self.assertEqual(writer.calls[-1][1]["observation_state"], "OUTCOME_UNKNOWN")
        self.assertEqual(writer.calls[-1][1]["evidence"], {"error_type": "TimeoutError"})

    async def test_definitive_no_effect_rejection_is_persisted_and_not_retried(self):
        writer = FakeWriter()
        submit = AsyncMock(side_effect=ValueError("invalid payload"))

        with self.assertRaises(ProviderOperationRejectedNoEffect):
            await execute_fenced_provider_operation(
                writer,
                order_id=41,
                operation_key="render_create:service",
                provider="render",
                operation_kind="create_service",
                provider_identity={"service_name": "grox-order-41-ab12cd"},
                fingerprint_version="sha256-json-v1",
                request_fingerprint="sha256:request",
                submit=submit,
                definitive_no_effect=lambda error: isinstance(error, ValueError),
            )

        self.assertEqual(writer.calls[-1][1]["observation_state"], "REJECTED_NO_EFFECT")
        self.assertEqual([call[0] for call in writer.calls], ["plan", "authorize", "observe"])

    async def test_existing_rejected_no_effect_operation_cannot_be_retried(self):
        writer = FakeWriter(state="REJECTED_NO_EFFECT")
        submit = AsyncMock()

        with self.assertRaises(ProviderOperationRejectedNoEffect):
            await execute_fenced_provider_operation(
                writer,
                order_id=41,
                operation_key="render_create:service",
                provider="render",
                operation_kind="create_service",
                provider_identity={"service_name": "grox-order-41-ab12cd"},
                fingerprint_version="sha256-json-v1",
                request_fingerprint="sha256:request",
                submit=submit,
            )

        submit.assert_not_awaited()
        self.assertEqual([call[0] for call in writer.calls], ["plan"])

    async def test_lost_lease_during_provider_call_is_not_rewritten_as_unknown(self):
        writer = FakeWriter()
        submit = AsyncMock(side_effect=OrderLeaseOwnershipLost("lease lost"))

        with self.assertRaises(OrderLeaseOwnershipLost):
            await execute_fenced_provider_operation(
                writer,
                order_id=41,
                operation_key="github_publish:project",
                provider="github",
                operation_kind="publish_repository",
                provider_identity={"repository": "owner/repo", "branch": "generated/order_41"},
                fingerprint_version="sha256-json-v1",
                request_fingerprint="sha256:request",
                submit=submit,
            )

        self.assertEqual([call[0] for call in writer.calls], ["plan", "authorize"])


    async def test_lease_loss_during_reconciliation_propagates_without_submit_or_confirmation(self):
        writer = FakeWriter(state="OUTCOME_UNKNOWN")
        submit = AsyncMock()
        reconcile = AsyncMock(
            side_effect=OrderLeaseOwnershipLost("lease expired during reconciliation")
        )

        with self.assertRaises(OrderLeaseOwnershipLost):
            await execute_fenced_provider_operation(
                writer,
                order_id=41,
                operation_key="sandbox_dispatch:" + "a" * 40,
                provider="github",
                operation_kind="workflow_dispatch",
                provider_identity={"commit_sha": "a" * 40},
                fingerprint_version="sha256-json-v1",
                request_fingerprint="sha256:request",
                submit=submit,
                reconcile=reconcile,
            )

        reconcile.assert_awaited_once()
        submit.assert_not_awaited()
        self.assertEqual([call[0] for call in writer.calls], ["plan"])

    async def test_lease_loss_persisting_confirmation_recovers_without_resubmission(self):
        class StatefulWriter(FakeWriter):
            def __init__(self):
                super().__init__()
                self.state = "PLANNED"
                self.fail_confirmation_once = True

            async def authorize_provider_operation(self, **kwargs):
                self.calls.append(("authorize", kwargs))
                if self.state != "PLANNED":
                    return None
                self.state = "SUBMISSION_POSSIBLE"
                return object()

            async def observe_provider_operation(self, **kwargs):
                self.calls.append(("observe", kwargs))
                if self.fail_confirmation_once:
                    self.fail_confirmation_once = False
                    raise OrderLeaseOwnershipLost("lease expired before confirmation save")
                self.state = kwargs["observation_state"]
                self.result = kwargs["evidence"]

        writer = StatefulWriter()
        submit = AsyncMock(return_value={"run_id": 123, "commit_sha": "a" * 40})
        with self.assertRaises(OrderLeaseOwnershipLost):
            await execute_fenced_provider_operation(
                writer,
                order_id=41,
                operation_key="sandbox_dispatch:" + "a" * 40,
                provider="github",
                operation_kind="workflow_dispatch",
                provider_identity={"commit_sha": "a" * 40},
                fingerprint_version="sha256-json-v1",
                request_fingerprint="sha256:request",
                submit=submit,
            )

        self.assertEqual(writer.state, "SUBMISSION_POSSIBLE")
        submit.assert_awaited_once()

        # A restarted worker must reconcile the exact accepted dispatch. It
        # must not POST again, even though confirmation persistence previously
        # failed because the lease was lost.
        recovered = {"run_id": 123, "commit_sha": "a" * 40}
        reconcile = AsyncMock(return_value=recovered)
        second_submit = AsyncMock()
        result = await execute_fenced_provider_operation(
            writer,
            order_id=41,
            operation_key="sandbox_dispatch:" + "a" * 40,
            provider="github",
            operation_kind="workflow_dispatch",
            provider_identity={"commit_sha": "a" * 40},
            fingerprint_version="sha256-json-v1",
            request_fingerprint="sha256:request",
            submit=second_submit,
            reconcile=reconcile,
        )

        self.assertEqual(result, recovered)
        reconcile.assert_awaited_once()
        second_submit.assert_not_awaited()
        self.assertEqual(writer.state, "CONFIRMED")


    async def test_confirmation_database_error_after_success_recovers_without_resubmission(self):
        class FailOnceWriter(FakeWriter):
            def __init__(self):
                super().__init__()
                self.state = "PLANNED"
                self.fail_observation_once = True

            async def authorize_provider_operation(self, **kwargs):
                self.calls.append(("authorize", kwargs))
                if self.state != "PLANNED":
                    return None
                self.state = "SUBMISSION_POSSIBLE"
                return object()

            async def observe_provider_operation(self, **kwargs):
                self.calls.append(("observe", kwargs))
                if self.fail_observation_once:
                    self.fail_observation_once = False
                    raise OrderLeasePersistenceUncertain("database acknowledgement lost")
                self.state = kwargs["observation_state"]
                self.result = kwargs["evidence"]

        writer = FailOnceWriter()
        evidence = {"message_id": "987654321", "channel_id": "123"}
        first_submit = AsyncMock(return_value=evidence)

        with self.assertRaises(ProviderOperationRecoveryRequired):
            await execute_fenced_provider_operation(
                writer,
                order_id=41,
                operation_key="discord_completion_notice:123",
                provider="discord",
                operation_kind="send_completion_notice",
                provider_identity={"channel_id": "123"},
                fingerprint_version="sha256-json-v1",
                request_fingerprint="sha256:request",
                submit=first_submit,
            )

        self.assertEqual(writer.state, "SUBMISSION_POSSIBLE")
        first_submit.assert_awaited_once()
        self.assertEqual([call[0] for call in writer.calls], ["plan", "authorize", "observe"])

        # The next worker performs only a read-only reconciliation. It must
        # not repeat the Discord POST whose success preceded the DB error.
        reconcile = AsyncMock(return_value=evidence)
        second_submit = AsyncMock()
        result = await execute_fenced_provider_operation(
            writer,
            order_id=41,
            operation_key="discord_completion_notice:123",
            provider="discord",
            operation_kind="send_completion_notice",
            provider_identity={"channel_id": "123"},
            fingerprint_version="sha256-json-v1",
            request_fingerprint="sha256:request",
            submit=second_submit,
            reconcile=reconcile,
        )

        self.assertEqual(result, evidence)
        self.assertEqual(writer.state, "CONFIRMED")
        reconcile.assert_awaited_once()
        second_submit.assert_not_awaited()
        self.assertEqual(
            [call[0] for call in writer.calls],
            ["plan", "authorize", "observe", "plan", "observe"],
        )

    async def test_reconciliation_confirmation_database_error_stays_recoverable(self):
        class FailOnceWriter(FakeWriter):
            def __init__(self):
                super().__init__(state="OUTCOME_UNKNOWN")
                self.fail_observation_once = True

            async def observe_provider_operation(self, **kwargs):
                self.calls.append(("observe", kwargs))
                if self.fail_observation_once:
                    self.fail_observation_once = False
                    raise OrderLeasePersistenceUncertain("confirmation write timed out")
                self.state = kwargs["observation_state"]
                self.result = kwargs["evidence"]

        writer = FailOnceWriter()
        evidence = {"run_id": 321, "commit_sha": "b" * 40}
        first_reconcile = AsyncMock(return_value=evidence)
        submit = AsyncMock()

        with self.assertRaises(ProviderOperationRecoveryRequired):
            await execute_fenced_provider_operation(
                writer,
                order_id=41,
                operation_key="sandbox_dispatch:" + "b" * 40,
                provider="github",
                operation_kind="workflow_dispatch",
                provider_identity={"commit_sha": "b" * 40},
                fingerprint_version="sha256-json-v1",
                request_fingerprint="sha256:request",
                submit=submit,
                reconcile=first_reconcile,
            )

        self.assertEqual(writer.state, "OUTCOME_UNKNOWN")
        first_reconcile.assert_awaited_once()
        submit.assert_not_awaited()

        second_reconcile = AsyncMock(return_value=evidence)
        result = await execute_fenced_provider_operation(
            writer,
            order_id=41,
            operation_key="sandbox_dispatch:" + "b" * 40,
            provider="github",
            operation_kind="workflow_dispatch",
            provider_identity={"commit_sha": "b" * 40},
            fingerprint_version="sha256-json-v1",
            request_fingerprint="sha256:request",
            submit=submit,
            reconcile=second_reconcile,
        )

        self.assertEqual(result, evidence)
        self.assertEqual(writer.state, "CONFIRMED")
        second_reconcile.assert_awaited_once()
        submit.assert_not_awaited()

    async def test_failure_to_persist_unknown_provider_outcome_requires_recovery(self):
        class FailOnceWriter(FakeWriter):
            def __init__(self):
                super().__init__()
                self.state = "PLANNED"
                self.fail_observation_once = True

            async def authorize_provider_operation(self, **kwargs):
                self.calls.append(("authorize", kwargs))
                if self.state != "PLANNED":
                    return None
                self.state = "SUBMISSION_POSSIBLE"
                return object()

            async def observe_provider_operation(self, **kwargs):
                self.calls.append(("observe", kwargs))
                if self.fail_observation_once:
                    self.fail_observation_once = False
                    raise OrderLeasePersistenceUncertain("could not persist unknown outcome")
                self.state = kwargs["observation_state"]
                self.result = kwargs["evidence"]

        writer = FailOnceWriter()
        first_submit = AsyncMock(side_effect=TimeoutError("provider timed out"))

        with self.assertRaises(ProviderOperationRecoveryRequired):
            await execute_fenced_provider_operation(
                writer,
                order_id=41,
                operation_key="render_create:service",
                provider="render",
                operation_kind="create_service",
                provider_identity={"service_name": "grox-order-41-ab12cd"},
                fingerprint_version="sha256-json-v1",
                request_fingerprint="sha256:request",
                submit=first_submit,
            )

        self.assertEqual(writer.state, "SUBMISSION_POSSIBLE")
        first_submit.assert_awaited_once()

        evidence = {"id": "srv-456", "url": "https://service.onrender.com"}
        reconcile = AsyncMock(return_value=evidence)
        second_submit = AsyncMock()
        result = await execute_fenced_provider_operation(
            writer,
            order_id=41,
            operation_key="render_create:service",
            provider="render",
            operation_kind="create_service",
            provider_identity={"service_name": "grox-order-41-ab12cd"},
            fingerprint_version="sha256-json-v1",
            request_fingerprint="sha256:request",
            submit=second_submit,
            reconcile=reconcile,
        )

        self.assertEqual(result, evidence)
        self.assertEqual(writer.state, "CONFIRMED")
        reconcile.assert_awaited_once()
        second_submit.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
