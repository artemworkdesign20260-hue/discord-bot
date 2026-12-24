"""Regression tests for deterministic sandbox-repair restart decisions."""
import unittest

from sandbox_repair_recovery import decide_sandbox_repair_recovery


class SandboxRepairRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.source_sha = "a" * 40
        self.repair_sha = "b" * 40
        self.state = {
            "phase": "prepared",
            "attempt": 1,
            "source_commit_sha": self.source_sha,
            "operation_key": "github_publish:repair:1",
            "request_fingerprint": "sha256:" + "c" * 64,
            "publish_fingerprint": "sha256:" + "e" * 64,
            "diagnostic": {
                "artifact_id": 17,
                "source_commit_sha": self.source_sha,
                "workflow_run_id": 23,
                "run_attempt": 1,
                "exit_code": 1,
                "truncated": False,
                "diagnostic_tail": "ModuleNotFoundError: discord",
            },
        }

    def decide(self, **overrides):
        args = {
            "repair_state": self.state,
            "publish_operation_state": None,
            "publish_operation_key": None,
            "publish_operation_fingerprint": None,
            "publish_operation_result": None,
            "output_files_persisted": False,
            "project_commit_sha": self.source_sha,
            "sandbox_status": "FAILED",
            "sandbox_commit_sha": self.source_sha,
        }
        args.update(overrides)
        if args["repair_state"] is self.state and not args["output_files_persisted"]:
            args["repair_state"] = {**self.state, "publish_fingerprint": None}
        if args["publish_operation_state"] is not None:
            if args["publish_operation_key"] is None:
                args["publish_operation_key"] = self.state["operation_key"]
            if args["publish_operation_fingerprint"] is None:
                args["publish_operation_fingerprint"] = self.state["publish_fingerprint"]
        return decide_sandbox_repair_recovery(**args).action

    def test_pristine_order_has_no_repair(self):
        self.assertEqual(
            decide_sandbox_repair_recovery(
                repair_state=None,
                publish_operation_state=None,
                publish_operation_key=None,
                publish_operation_fingerprint=None,
                publish_operation_result=None,
                output_files_persisted=False,
                project_commit_sha=None,
                sandbox_status=None,
                sandbox_commit_sha=None,
            ).action,
            "no_repair",
        )

    def test_prepared_snapshot_without_provider_write_resumes_generation(self):
        self.assertEqual(self.decide(), "generate_repair")

    def test_repair_generation_requires_exact_untruncated_diagnostics(self):
        invalid_diagnostics = (
            None,
            {**self.state["diagnostic"], "source_commit_sha": self.repair_sha},
            {**self.state["diagnostic"], "truncated": True},
            {**self.state["diagnostic"], "diagnostic_tail": ""},
            {**self.state["diagnostic"], "exit_code": 0},
            {**self.state["diagnostic"], "diagnostic_tail": "bad\x00log"},
            {**self.state["diagnostic"], "diagnostic_tail": "bad\x01log"},
            {**self.state["diagnostic"], "artifact_id": True},
            {**self.state["diagnostic"], "artifact_id": 0},
            {**self.state["diagnostic"], "workflow_run_id": False},
            {**self.state["diagnostic"], "workflow_run_id": 0},
            {**self.state["diagnostic"], "run_attempt": 0},
            {**self.state["diagnostic"], "run_attempt": True},
            {**self.state["diagnostic"], "exit_code": True},
            {**self.state["diagnostic"], "diagnostic_tail": "x" * 8001},
        )
        for diagnostic in invalid_diagnostics:
            with self.subTest(diagnostic=diagnostic):
                repair_state = {
                    **self.state,
                    "publish_fingerprint": None,
                    "diagnostic": diagnostic,
                }
                self.assertEqual(self.decide(repair_state=repair_state), "stop")

    def test_durable_repaired_output_without_publish_intent_plans_without_regeneration(self):
        self.assertEqual(self.decide(output_files_persisted=True), "plan_publish")

    def test_planned_publish_requires_durable_repaired_files(self):
        self.assertEqual(self.decide(publish_operation_state="PLANNED"), "stop")
        self.assertEqual(
            self.decide(
                publish_operation_state="PLANNED",
                output_files_persisted=True,
            ),
            "publish_repair",
        )

    def test_uncertain_publish_is_reconciled_never_resubmitted(self):
        for state in ("SUBMISSION_POSSIBLE", "OUTCOME_UNKNOWN"):
            with self.subTest(state=state):
                self.assertEqual(
                    self.decide(
                        publish_operation_state=state,
                        output_files_persisted=True,
                    ),
                    "reconcile_publish",
                )

    def test_rejected_or_unknown_operation_states_fail_closed(self):
        self.assertEqual(self.decide(publish_operation_state="REJECTED_NO_EFFECT"), "stop")
        self.assertEqual(self.decide(publish_operation_state="UNRECOGNIZED"), "stop")

    def test_prepared_snapshot_rejects_stale_order_commit(self):
        self.assertEqual(self.decide(project_commit_sha=self.repair_sha), "stop")

    def test_provider_operation_must_match_exact_repair_identity(self):
        self.assertEqual(
            self.decide(
                publish_operation_state="PLANNED",
                output_files_persisted=True,
                publish_operation_key="github_publish:other-order",
            ),
            "stop",
        )
        self.assertEqual(
            self.decide(
                publish_operation_state="PLANNED",
                output_files_persisted=True,
                publish_operation_fingerprint="sha256:" + "d" * 64,
            ),
            "stop",
        )

    def test_output_snapshot_and_publish_fingerprint_must_exist_together(self):
        self.assertEqual(
            self.decide(
                publish_operation_state=None,
                output_files_persisted=False,
            ),
            "generate_repair",
        )
        self.assertEqual(
            self.decide(
                publish_operation_state=None,
                output_files_persisted=True,
            ),
            "plan_publish",
        )
        inconsistent = {**self.state, "publish_fingerprint": None}
        self.assertEqual(
            decide_sandbox_repair_recovery(
                repair_state=inconsistent,
                publish_operation_state=None,
                publish_operation_key=None,
                publish_operation_fingerprint=None,
                publish_operation_result=None,
                output_files_persisted=False,
                project_commit_sha=self.source_sha,
                sandbox_status="FAILED",
                sandbox_commit_sha=self.source_sha,
            ).action,
            "generate_repair",
        )
        self.assertEqual(
            decide_sandbox_repair_recovery(
                repair_state=self.state,
                publish_operation_state=None,
                publish_operation_key=None,
                publish_operation_fingerprint=None,
                publish_operation_result=None,
                output_files_persisted=True,
                project_commit_sha=self.source_sha,
                sandbox_status="FAILED",
                sandbox_commit_sha=self.source_sha,
            ).action,
            "plan_publish",
        )

    def test_publish_must_match_exact_output_fingerprint_not_source_fingerprint(self):
        self.assertEqual(
            self.decide(
                publish_operation_state="PLANNED",
                output_files_persisted=True,
                publish_operation_fingerprint=self.state["request_fingerprint"],
            ),
            "stop",
        )
        self.assertEqual(
            self.decide(
                publish_operation_state="PLANNED",
                output_files_persisted=True,
                publish_operation_fingerprint=self.state["publish_fingerprint"],
            ),
            "publish_repair",
        )

    def test_confirmed_publish_with_stale_prepared_phase_requires_reconciliation(self):
        # A crash can happen after the provider ledger confirms GitHub but
        # before the order snapshot advances from prepared to published.
        # Recovery must reconcile exact branch evidence, never resubmit or dead-end.
        self.assertEqual(
            self.decide(
                publish_operation_state="CONFIRMED",
                output_files_persisted=True,
            ),
            "reconcile_publish",
        )

    def test_published_repair_requires_confirmed_exact_provider_evidence(self):
        published = {**self.state, "phase": "published", "commit_sha": self.repair_sha}
        base = {
            "repair_state": published,
            "publish_operation_state": "CONFIRMED",
            "publish_operation_key": self.state["operation_key"],
            "publish_operation_fingerprint": self.state["publish_fingerprint"],
            "publish_operation_result": {"commit": self.repair_sha},
            "output_files_persisted": True,
            "project_commit_sha": self.repair_sha,
            "sandbox_status": "PENDING",
            "sandbox_commit_sha": self.source_sha,
        }
        self.assertEqual(decide_sandbox_repair_recovery(**base).action, "run_sandbox")
        self.assertEqual(
            decide_sandbox_repair_recovery(
                **{**base, "sandbox_status": "PASSED", "sandbox_commit_sha": self.repair_sha}
            ).action,
            "complete",
        )
        self.assertEqual(
            decide_sandbox_repair_recovery(
                **{**base, "publish_operation_result": {"commit": self.source_sha}}
            ).action,
            "stop",
        )

    def test_published_repair_with_unresolved_operation_requires_reconciliation(self):
        published = {**self.state, "phase": "published", "commit_sha": self.repair_sha}
        self.assertEqual(
            decide_sandbox_repair_recovery(
                repair_state=published,
                publish_operation_state="OUTCOME_UNKNOWN",
                publish_operation_key=self.state["operation_key"],
                publish_operation_fingerprint=self.state["publish_fingerprint"],
                publish_operation_result=None,
                output_files_persisted=True,
                project_commit_sha=self.repair_sha,
                sandbox_status="PENDING",
                sandbox_commit_sha=self.source_sha,
            ).action,
            "reconcile_publish",
        )

    def test_published_repair_rejects_missing_or_mismatched_sha(self):
        published = {**self.state, "phase": "published", "commit_sha": self.repair_sha}
        for project_sha in (self.source_sha, None, "invalid"):
            with self.subTest(project_sha=project_sha):
                self.assertEqual(
                    decide_sandbox_repair_recovery(
                        repair_state=published,
                        publish_operation_state="CONFIRMED",
                        publish_operation_key=self.state["operation_key"],
                        publish_operation_fingerprint=self.state["publish_fingerprint"],
                        publish_operation_result={"commit": self.repair_sha},
                        output_files_persisted=True,
                        project_commit_sha=project_sha,
                        sandbox_status="PASSED",
                        sandbox_commit_sha=self.repair_sha,
                    ).action,
                    "stop",
                )


if __name__ == "__main__":
    unittest.main()
