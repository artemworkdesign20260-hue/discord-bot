import hashlib
import json
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone


NOW = datetime.now(timezone.utc)
DEADLINE = NOW + timedelta(minutes=10)
EXPIRY = NOW + timedelta(minutes=1)

from sandbox_broker_supervisor import (
    AuthoritativeWorkerAssignment,
    BrokerLease,
    PostgresBrokerSupervisor,
)


class FakeSupervisorPool:
    def __init__(self):
        self.result = None
        self.calls = []

    async def fetchval(self, query, *args):
        self.calls.append((query, args))
        return self.result


class PostgresBrokerSupervisorTests(unittest.IsolatedAsyncioTestCase):
    async def test_claim_returns_valid_lease_and_only_hashes_token_in_db(self):
        pool = FakeSupervisorPool()
        token = "T" * 48
        supervisor = PostgresBrokerSupervisor(
            pool=pool, supervisor_id="supervisor-a", token_factory=lambda n: token
        )
        pool.result = {
            "job_id": "job-broker-001",
            "tenant_id": "tenant-alpha-01",
            "artifact_ref": "sha256:" + "a" * 64,
            "artifact_sha256": "a" * 64,
            "platform": "Discord",
            "qa_profile": "discord-offline-v1",
            "attempt_count": 1,
            "revision": 7,
            "deadline_at": DEADLINE,
            "lease_expires_at": EXPIRY,
        }
        lease = await supervisor.claim_one()
        self.assertEqual(lease.job_id, "job-broker-001")
        self.assertEqual(lease.supervisor_id, "supervisor-a")
        self.assertEqual(lease._lease_token, token)
        self.assertNotIn(token, repr(lease))
        query, args = pool.calls[-1]
        self.assertIn("sandbox_broker_claim_job", query)
        self.assertEqual(args[0], "supervisor-a")
        self.assertEqual(args[1], hashlib.sha256(token.encode()).hexdigest())
        self.assertNotIn(token, repr(args))

    async def test_claim_empty_queue_returns_none(self):
        pool = FakeSupervisorPool()
        supervisor = PostgresBrokerSupervisor(pool=pool, supervisor_id="supervisor-a")
        self.assertIsNone(await supervisor.claim_one())

    async def test_claim_rejects_malformed_db_record(self):
        pool = FakeSupervisorPool()
        supervisor = PostgresBrokerSupervisor(pool=pool, supervisor_id="supervisor-a")
        pool.result = {"job_id": "bad"}
        with self.assertRaises(RuntimeError):
            await supervisor.claim_one()

    async def test_heartbeat_uses_same_fencing_identity_and_revision(self):
        pool = FakeSupervisorPool()
        token = "T" * 48
        supervisor = PostgresBrokerSupervisor(
            pool=pool, supervisor_id="supervisor-a", token_factory=lambda n: token
        )
        pool.result = {
            "job_id": "job-broker-001",
            "tenant_id": "tenant-alpha-01",
            "artifact_ref": "sha256:" + "a" * 64,
            "artifact_sha256": "a" * 64,
            "platform": "Discord",
            "qa_profile": "discord-offline-v1",
            "attempt_count": 1,
            "revision": 7,
            "deadline_at": DEADLINE,
            "lease_expires_at": EXPIRY,
        }
        lease = await supervisor.claim_one()
        pool.result = True
        self.assertTrue(await supervisor.heartbeat(lease))
        query, args = pool.calls[-1]
        self.assertIn("sandbox_broker_heartbeat_job", query)
        self.assertEqual(args, (
            "job-broker-001", "supervisor-a",
            hashlib.sha256(token.encode()).hexdigest(), 7, 60
        ))

    async def test_heartbeat_false_means_lease_lost(self):
        pool = FakeSupervisorPool()
        token = "T" * 48
        supervisor = PostgresBrokerSupervisor(
            pool=pool, supervisor_id="supervisor-a", token_factory=lambda n: token
        )
        pool.result = {
            "job_id": "job-broker-001",
            "tenant_id": "tenant-alpha-01",
            "artifact_ref": "sha256:" + "a" * 64,
            "artifact_sha256": "a" * 64,
            "platform": "Discord",
            "qa_profile": "discord-offline-v1",
            "attempt_count": 1,
            "revision": 7,
            "deadline_at": DEADLINE,
            "lease_expires_at": EXPIRY,
        }
        lease = await supervisor.claim_one()
        pool.result = False
        self.assertFalse(await supervisor.heartbeat(lease))

    async def test_invalid_heartbeat_result_fails_closed(self):
        pool = FakeSupervisorPool()
        supervisor = PostgresBrokerSupervisor(pool=pool, supervisor_id="supervisor-a")
        pool.result = 1
        lease = BrokerLease(
            supervisor_id="supervisor-a",
            job_id="job-broker-001",
            tenant_id="tenant-alpha-01",
            artifact_ref="sha256:" + "a" * 64,
            artifact_sha256="a" * 64,
            platform="Discord",
            qa_profile="discord-offline-v1",
            attempt_count=1,
            revision=1,
            deadline_at=DEADLINE,
            lease_expires_at=EXPIRY,
            _lease_token="T" * 48,
        )
        with self.assertRaises(RuntimeError):
            await supervisor.heartbeat(lease)

    async def test_lease_from_another_supervisor_is_rejected_before_database(self):
        pool = FakeSupervisorPool()
        supervisor = PostgresBrokerSupervisor(pool=pool, supervisor_id="supervisor-b")
        lease = BrokerLease(
            supervisor_id="supervisor-a",
            job_id="job-broker-001",
            tenant_id="tenant-alpha-01",
            artifact_ref="sha256:" + "a" * 64,
            artifact_sha256="a" * 64,
            platform="Discord",
            qa_profile="discord-offline-v1",
            attempt_count=1,
            revision=1,
            deadline_at=DEADLINE,
            lease_expires_at=EXPIRY,
            _lease_token="T" * 48,
        )
        with self.assertRaises(ValueError):
            await supervisor.heartbeat(lease)
        self.assertEqual(pool.calls, [])

    async def test_non_ascii_token_generator_fails_closed_before_database(self):
        pool = FakeSupervisorPool()
        supervisor = PostgresBrokerSupervisor(
            pool=pool, supervisor_id="supervisor-a",
            token_factory=lambda n: "é" * 40,
        )
        with self.assertRaises(RuntimeError):
            await supervisor.claim_one()
        self.assertEqual(pool.calls, [])

    async def test_malformed_lease_token_fails_closed_before_database(self):
        pool = FakeSupervisorPool()
        supervisor = PostgresBrokerSupervisor(pool=pool, supervisor_id="supervisor-a")
        lease = BrokerLease(
            supervisor_id="supervisor-a",
            job_id="job-broker-001",
            tenant_id="tenant-alpha-01",
            artifact_ref="sha256:" + "a" * 64,
            artifact_sha256="a" * 64,
            platform="Discord",
            qa_profile="discord-offline-v1",
            attempt_count=1,
            revision=1,
            deadline_at=DEADLINE,
            lease_expires_at=EXPIRY,
            _lease_token="é" * 40,
        )
        with self.assertRaises(ValueError):
            await supervisor.heartbeat(lease)
        self.assertEqual(pool.calls, [])

    async def test_heartbeat_rejects_forged_lease_fields_before_database(self):
        pool = FakeSupervisorPool()
        supervisor = PostgresBrokerSupervisor(pool=pool, supervisor_id="supervisor-a")
        lease = BrokerLease(
            supervisor_id="supervisor-a",
            job_id="job-broker-001",
            tenant_id="tenant-alpha-01",
            artifact_ref="sha256:" + "b" * 64,
            artifact_sha256="a" * 64,
            platform="Discord",
            qa_profile="discord-offline-v1",
            attempt_count=1,
            revision=1,
            deadline_at=DEADLINE,
            lease_expires_at=EXPIRY,
            _lease_token="T" * 48,
        )
        with self.assertRaises(ValueError):
            await supervisor.heartbeat(lease)
        self.assertEqual(pool.calls, [])

    async def test_heartbeat_rejects_boolean_revision_before_database(self):
        pool = FakeSupervisorPool()
        supervisor = PostgresBrokerSupervisor(pool=pool, supervisor_id="supervisor-a")
        lease = BrokerLease(
            supervisor_id="supervisor-a",
            job_id="job-broker-001",
            tenant_id="tenant-alpha-01",
            artifact_ref="sha256:" + "a" * 64,
            artifact_sha256="a" * 64,
            platform="Discord",
            qa_profile="discord-offline-v1",
            attempt_count=1,
            revision=True,
            deadline_at=DEADLINE,
            lease_expires_at=EXPIRY,
            _lease_token="T" * 48,
        )
        with self.assertRaises(ValueError):
            await supervisor.heartbeat(lease)
        self.assertEqual(pool.calls, [])

    async def test_invalid_supervisor_identity_rejected(self):
        with self.assertRaises(ValueError):
            PostgresBrokerSupervisor(pool=FakeSupervisorPool(), supervisor_id="../bad")

    async def test_invalid_lease_duration_rejected(self):
        with self.assertRaises(ValueError):
            PostgresBrokerSupervisor(
                pool=FakeSupervisorPool(), supervisor_id="supervisor-a", lease_seconds=5
            )


    async def test_claim_rejects_naive_or_inverted_lease_timestamps(self):
        for deadline, expiry in (
            (DEADLINE.replace(tzinfo=None), EXPIRY),
            (DEADLINE, DEADLINE + timedelta(seconds=1)),
            ("not-a-timestamp", EXPIRY),
        ):
            pool = FakeSupervisorPool()
            supervisor = PostgresBrokerSupervisor(
                pool=pool, supervisor_id="supervisor-a",
                token_factory=lambda n: "T" * 48,
            )
            pool.result = {
                "job_id": "job-broker-001",
                "tenant_id": "tenant-alpha-01",
                "artifact_ref": "sha256:" + "a" * 64,
                "artifact_sha256": "a" * 64,
                "platform": "Discord",
                "qa_profile": "discord-offline-v1",
                "attempt_count": 1,
                "revision": 7,
                "deadline_at": deadline,
                "lease_expires_at": expiry,
            }
            with self.assertRaises(RuntimeError):
                await supervisor.claim_one()

    async def test_heartbeat_rejects_inverted_lease_timestamps_before_database(self):
        pool = FakeSupervisorPool()
        supervisor = PostgresBrokerSupervisor(pool=pool, supervisor_id="supervisor-a")
        lease = BrokerLease(
            supervisor_id="supervisor-a",
            job_id="job-broker-001",
            tenant_id="tenant-alpha-01",
            artifact_ref="sha256:" + "a" * 64,
            artifact_sha256="a" * 64,
            platform="Discord",
            qa_profile="discord-offline-v1",
            attempt_count=1,
            revision=1,
            deadline_at=EXPIRY,
            lease_expires_at=DEADLINE,
            _lease_token="T" * 48,
        )
        with self.assertRaises(ValueError):
            await supervisor.heartbeat(lease)
        self.assertEqual(pool.calls, [])


    async def test_worker_assignment_is_fenced_to_current_lease_and_image_digest(self):
        pool = FakeSupervisorPool()
        token = "T" * 48
        supervisor = PostgresBrokerSupervisor(
            pool=pool, supervisor_id="supervisor-a", token_factory=lambda n: token
        )
        lease = BrokerLease(
            supervisor_id="supervisor-a",
            job_id="job-broker-001",
            tenant_id="tenant-alpha-01",
            artifact_ref="sha256:" + "a" * 64,
            artifact_sha256="a" * 64,
            platform="Discord",
            qa_profile="discord-offline-v1",
            attempt_count=2,
            revision=9,
            deadline_at=DEADLINE,
            lease_expires_at=EXPIRY,
            _lease_token=token,
        )
        pool.result = True

        self.assertTrue(await supervisor.assign_worker(
            lease, worker_id="worker-attempt-0002",
            runner_image_digest="b" * 64,
        ))
        query, args = pool.calls[-1]
        self.assertIn("sandbox_broker_assign_worker", query)
        self.assertEqual(args, (
            "job-broker-001", "supervisor-a",
            hashlib.sha256(token.encode()).hexdigest(), 9, 2,
            "tenant-alpha-01", "a" * 64,
            "worker-attempt-0002", "b" * 64,
        ))
        self.assertNotIn(token, repr(args))

    async def test_worker_assignment_false_means_no_new_assignment(self):
        pool = FakeSupervisorPool()
        supervisor = PostgresBrokerSupervisor(pool=pool, supervisor_id="supervisor-a")
        lease = BrokerLease(
            supervisor_id="supervisor-a",
            job_id="job-broker-001",
            tenant_id="tenant-alpha-01",
            artifact_ref="sha256:" + "a" * 64,
            artifact_sha256="a" * 64,
            platform="Discord",
            qa_profile="discord-offline-v1",
            attempt_count=1,
            revision=1,
            deadline_at=DEADLINE,
            lease_expires_at=EXPIRY,
            _lease_token="T" * 48,
        )
        pool.result = False
        self.assertFalse(await supervisor.assign_worker(
            lease, worker_id="worker-attempt-0001",
            runner_image_digest="c" * 64,
        ))

    async def test_worker_assignment_rejects_forged_lease_identity_before_database(self):
        pool = FakeSupervisorPool()
        supervisor = PostgresBrokerSupervisor(pool=pool, supervisor_id="supervisor-a")
        lease = BrokerLease(
            supervisor_id="supervisor-a",
            job_id="job-broker-001",
            tenant_id="tenant-alpha-01",
            artifact_ref="sha256:" + "a" * 64,
            artifact_sha256="a" * 64,
            platform="Discord",
            qa_profile="discord-offline-v1",
            attempt_count=2,
            revision=9,
            deadline_at=DEADLINE,
            lease_expires_at=EXPIRY,
            _lease_token="T" * 48,
        )
        forged_leases = (
            replace(lease, supervisor_id="supervisor-b"),
            replace(lease, tenant_id="../other-tenant"),
            replace(lease, artifact_sha256="b" * 64),
            replace(lease, attempt_count=True),
            replace(lease, revision=True),
            replace(lease, _lease_token="é" * 48),
        )
        for forged in forged_leases:
            with self.subTest(lease=forged):
                with self.assertRaises(ValueError):
                    await supervisor.assign_worker(
                        forged,
                        worker_id="worker-attempt-0002",
                        runner_image_digest="c" * 64,
                    )
        self.assertEqual(pool.calls, [])

    async def test_invalid_worker_assignment_is_rejected_before_database(self):
        pool = FakeSupervisorPool()
        supervisor = PostgresBrokerSupervisor(pool=pool, supervisor_id="supervisor-a")
        lease = BrokerLease(
            supervisor_id="supervisor-a",
            job_id="job-broker-001",
            tenant_id="tenant-alpha-01",
            artifact_ref="sha256:" + "a" * 64,
            artifact_sha256="a" * 64,
            platform="Discord",
            qa_profile="discord-offline-v1",
            attempt_count=1,
            revision=1,
            deadline_at=DEADLINE,
            lease_expires_at=EXPIRY,
            _lease_token="T" * 48,
        )
        with self.assertRaises(ValueError):
            await supervisor.assign_worker(
                lease, worker_id="../worker",
                runner_image_digest="not-a-digest",
            )
        self.assertEqual(pool.calls, [])

    async def test_launch_authorization_rechecks_live_assignment_and_current_image_approval(self):
        pool = FakeSupervisorPool()
        token = "T" * 48
        supervisor = PostgresBrokerSupervisor(
            pool=pool, supervisor_id="supervisor-a", token_factory=lambda n: token
        )
        lease = BrokerLease(
            supervisor_id="supervisor-a",
            job_id="job-broker-001",
            tenant_id="tenant-alpha-01",
            artifact_ref="sha256:" + "a" * 64,
            artifact_sha256="a" * 64,
            platform="Discord",
            qa_profile="discord-offline-v1",
            attempt_count=2,
            revision=9,
            deadline_at=DEADLINE,
            lease_expires_at=EXPIRY,
            _lease_token=token,
        )
        pool.result = True
        self.assertTrue(await supervisor.authorize_worker_launch(
            lease, worker_id="worker-attempt-0002",
            runner_image_digest="b" * 64,
        ))
        query, args = pool.calls[-1]
        self.assertIn("sandbox_broker_worker_launch_is_authorized", query)
        self.assertEqual(args, (
            "job-broker-001", "supervisor-a",
            hashlib.sha256(token.encode()).hexdigest(), 9, 2,
            "tenant-alpha-01", "a" * 64,
            "worker-attempt-0002", "b" * 64,
        ))
        self.assertNotIn(token, repr(args))

    async def test_launch_authorization_false_means_do_not_start_worker(self):
        pool = FakeSupervisorPool()
        supervisor = PostgresBrokerSupervisor(pool=pool, supervisor_id="supervisor-a")
        lease = BrokerLease(
            supervisor_id="supervisor-a",
            job_id="job-broker-001",
            tenant_id="tenant-alpha-01",
            artifact_ref="sha256:" + "a" * 64,
            artifact_sha256="a" * 64,
            platform="Discord",
            qa_profile="discord-offline-v1",
            attempt_count=1,
            revision=1,
            deadline_at=DEADLINE,
            lease_expires_at=EXPIRY,
            _lease_token="T" * 48,
        )
        pool.result = False
        self.assertFalse(await supervisor.authorize_worker_launch(
            lease, worker_id="worker-attempt-0001",
            runner_image_digest="b" * 64,
        ))

    async def test_launch_authorization_rejects_invalid_identity_before_database(self):
        pool = FakeSupervisorPool()
        supervisor = PostgresBrokerSupervisor(pool=pool, supervisor_id="supervisor-a")
        lease = BrokerLease(
            supervisor_id="supervisor-a",
            job_id="job-broker-001",
            tenant_id="tenant-alpha-01",
            artifact_ref="sha256:" + "a" * 64,
            artifact_sha256="a" * 64,
            platform="Discord",
            qa_profile="discord-offline-v1",
            attempt_count=1,
            revision=1,
            deadline_at=DEADLINE,
            lease_expires_at=EXPIRY,
            _lease_token="T" * 48,
        )
        with self.assertRaises(ValueError):
            await supervisor.authorize_worker_launch(
                lease, worker_id="../bad-worker",
                runner_image_digest="not-a-digest",
            )
        self.assertEqual(pool.calls, [])


    async def test_current_assignment_lookup_returns_complete_validated_snapshot(self):
        pool = FakeSupervisorPool()
        supervisor = PostgresBrokerSupervisor(pool=pool, supervisor_id="supervisor-a")
        pool.result = json.dumps({
            "job_id": "job-broker-001",
            "tenant_id": "tenant-alpha-01",
            "attempt_count": 2,
            "worker_id": "worker-attempt-0002",
            "lease_revision": 9,
            "artifact_sha256": "a" * 64,
            "platform": "Discord",
            "qa_profile": "discord-offline-v1",
            "runner_image_digest": "b" * 64,
            "assigned_at": NOW.isoformat(),
            "lease_deadline_at": DEADLINE.isoformat(),
        })

        assignment = await supervisor.lookup_current_worker_assignment(
            job_id="job-broker-001",
            attempt_count=2,
            worker_id="worker-attempt-0002",
            lease_revision=9,
        )

        self.assertIsInstance(assignment, AuthoritativeWorkerAssignment)
        self.assertEqual(assignment.assigned_at, NOW)
        self.assertEqual(assignment.lease_deadline_at, DEADLINE)
        self.assertEqual(assignment.platform, "Discord")
        query, args = pool.calls[-1]
        self.assertIn("sandbox_broker_lookup_current_worker_assignment", query)
        self.assertEqual(args, ("job-broker-001", 2, "worker-attempt-0002", 9))

    async def test_current_assignment_lookup_returns_none_when_assignment_is_not_current(self):
        pool = FakeSupervisorPool()
        supervisor = PostgresBrokerSupervisor(pool=pool, supervisor_id="supervisor-a")
        pool.result = None
        self.assertIsNone(await supervisor.lookup_current_worker_assignment(
            job_id="job-broker-001",
            attempt_count=2,
            worker_id="worker-attempt-0002",
            lease_revision=9,
        ))

    async def test_current_assignment_lookup_rejects_malformed_database_snapshot(self):
        pool = FakeSupervisorPool()
        supervisor = PostgresBrokerSupervisor(pool=pool, supervisor_id="supervisor-a")
        pool.result = {
            "job_id": "job-broker-001",
            "tenant_id": "tenant-alpha-01",
            "attempt_count": 2,
            "worker_id": "worker-attempt-0002",
            "lease_revision": 9,
            "artifact_sha256": "a" * 64,
            "platform": "Discord",
            "qa_profile": "discord-offline-v1",
            "runner_image_digest": "b" * 64,
            "assigned_at": NOW.replace(tzinfo=None),
            "lease_deadline_at": DEADLINE,
        }
        with self.assertRaises(RuntimeError):
            await supervisor.lookup_current_worker_assignment(
                job_id="job-broker-001",
                attempt_count=2,
                worker_id="worker-attempt-0002",
                lease_revision=9,
            )

    async def test_current_assignment_lookup_rejects_zero_length_lease_window(self):
        pool = FakeSupervisorPool()
        supervisor = PostgresBrokerSupervisor(pool=pool, supervisor_id="supervisor-a")
        pool.result = {
            "job_id": "job-broker-001",
            "tenant_id": "tenant-alpha-01",
            "attempt_count": 2,
            "worker_id": "worker-attempt-0002",
            "lease_revision": 9,
            "artifact_sha256": "a" * 64,
            "platform": "Discord",
            "qa_profile": "discord-offline-v1",
            "runner_image_digest": "b" * 64,
            "assigned_at": NOW,
            "lease_deadline_at": NOW,
        }
        with self.assertRaisesRegex(RuntimeError, "invalid record"):
            await supervisor.lookup_current_worker_assignment(
                job_id="job-broker-001",
                attempt_count=2,
                worker_id="worker-attempt-0002",
                lease_revision=9,
            )

    async def test_current_assignment_lookup_rejects_invalid_identity_before_database(self):
        pool = FakeSupervisorPool()
        supervisor = PostgresBrokerSupervisor(pool=pool, supervisor_id="supervisor-a")
        for kwargs in (
            {"job_id": "../bad", "attempt_count": 1, "worker_id": "worker-attempt-0001", "lease_revision": 1},
            {"job_id": "job-broker-001", "attempt_count": True, "worker_id": "worker-attempt-0001", "lease_revision": 1},
            {"job_id": "job-broker-001", "attempt_count": 1, "worker_id": "../bad", "lease_revision": 1},
            {"job_id": "job-broker-001", "attempt_count": 1, "worker_id": "worker-attempt-0001", "lease_revision": True},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValueError):
                    await supervisor.lookup_current_worker_assignment(**kwargs)
        self.assertEqual(pool.calls, [])


if __name__ == "__main__":
    unittest.main()
