import unittest
from types import SimpleNamespace

from sandbox_repair_runtime import (
    SandboxRepairPreparationError,
    prepare_sandbox_repair_output,
    publish_sandbox_repair_overlay,
)


SOURCE_SHA = "a" * 40
REPOSITORY = "owner/repo"
BRANCH = "generated/order-7"
ROOT = "generated_projects/order_7_abcdef"
FILES = {
    "main.py": "print('failed')\n",
    "requirements.txt": "discord.py\n",
}
DIAGNOSTIC = {
    "artifact_id": 41,
    "source_commit_sha": SOURCE_SHA,
    "workflow_run_id": 42,
    "run_attempt": 1,
    "exit_code": 1,
    "truncated": False,
    "diagnostic_tail": "ModuleNotFoundError: example",
}


def make_operation(*, state="CONFIRMED", source_sha=SOURCE_SHA):
    return SimpleNamespace(
        provider="github",
        operation_kind="publish_repository",
        state=state,
        provider_identity={
            "repository": REPOSITORY,
            "branch": BRANCH,
            "root_dir": ROOT,
            "file_manifest": {
                f"{ROOT}/main.py": "1" * 40,
                f"{ROOT}/requirements.txt": "2" * 40,
                f"{ROOT}/README.md": "3" * 40,
            },
        },
        result={"commit": source_sha},
    )


def make_order():
    return SimpleNamespace(
        order_id=7,
        project_commit_sha=SOURCE_SHA,
        sandbox_repair_commit_sha=None,
        sandbox_repair_output_files_json=None,
        sandbox_repair_publish_fingerprint=None,
    )


class SandboxRepairRuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_restores_exact_source_generates_once_and_persists_output(self):
        order = make_order()
        events = []

        async def fetch_source(manifest, commit_sha, commit_message):
            events.append(("fetch", commit_sha, commit_message, set(manifest)))
            return {"commit": SOURCE_SHA, "files": {
                **FILES, "README.md": "# Existing project\n"
            }}

        async def generate(context):
            events.append(("generate", context["commit_sha"]))
            self.assertEqual(context["files"], FILES)
            self.assertEqual(context["diagnostic"], DIAGNOSTIC)
            return {
                "main.py": "print('repaired')\n",
                "requirements.txt": "discord.py\n",
                "README.md": "# New readme is deliberately ignored\n",
            }

        async def save():
            events.append(("save", order.sandbox_repair_publish_fingerprint))

        output = await prepare_sandbox_repair_output(
            order,
            repair_state={
                "attempt": 1,
                "source_commit_sha": SOURCE_SHA,
                "files": FILES,
                "diagnostic": DIAGNOSTIC,
                "output_files": None,
            },
            repository=REPOSITORY,
            branch=BRANCH,
            root_dir=ROOT,
            original_publish_operation=make_operation(),
            source_commit_message="Grox: publish complete project for order #7",
            fetch_source_files=fetch_source,
            generate_project=generate,
            save_order=save,
        )

        self.assertEqual(output, {
            "main.py": "print('repaired')\n",
            "requirements.txt": "discord.py\n",
        })
        self.assertIsInstance(order.sandbox_repair_output_files_json, str)
        self.assertRegex(order.sandbox_repair_publish_fingerprint, r"^sha256:[0-9a-f]{64}$")
        self.assertEqual([event[0] for event in events], ["fetch", "generate", "save"])

    async def test_existing_durable_output_is_reused_without_gemini(self):
        order = make_order()
        expected = {
            "main.py": "print('already repaired')\n",
            "requirements.txt": "discord.py\n",
        }
        generated = False

        async def fetch_source(_manifest, _commit, _message):
            return {"commit": SOURCE_SHA, "files": FILES}

        async def generate(_context):
            nonlocal generated
            generated = True
            raise AssertionError("Gemini must not run when exact output is already persisted")

        output = await prepare_sandbox_repair_output(
            order,
            repair_state={
                "attempt": 1,
                "source_commit_sha": SOURCE_SHA,
                "files": FILES,
                "diagnostic": DIAGNOSTIC,
                "output_files": expected,
            },
            repository=REPOSITORY,
            branch=BRANCH,
            root_dir=ROOT,
            original_publish_operation=make_operation(),
            source_commit_message="Grox: publish complete project for order #7",
            fetch_source_files=fetch_source,
            generate_project=generate,
            save_order=lambda: self.fail("persisted output must not be rewritten"),
        )
        self.assertEqual(output, expected)
        self.assertFalse(generated)

    async def test_rejects_source_snapshot_that_differs_from_immutable_commit(self):
        order = make_order()

        async def fetch_source(_manifest, _commit, _message):
            return {"commit": SOURCE_SHA, "files": {
                "main.py": "tampered source",
                "requirements.txt": FILES["requirements.txt"],
            }}

        async def generate(_context):
            self.fail("Gemini must not see an unverified source snapshot")

        with self.assertRaises(SandboxRepairPreparationError):
            await prepare_sandbox_repair_output(
                order,
                repair_state={
                    "attempt": 1,
                    "source_commit_sha": SOURCE_SHA,
                    "files": FILES,
                    "diagnostic": DIAGNOSTIC,
                    "output_files": None,
                },
                repository=REPOSITORY,
                branch=BRANCH,
                root_dir=ROOT,
                original_publish_operation=make_operation(),
                source_commit_message="Grox: publish complete project for order #7",
                fetch_source_files=fetch_source,
                generate_project=generate,
                save_order=lambda: self.fail("invalid source must not be persisted"),
            )

    async def test_rejects_unconfirmed_original_publish(self):
        order = make_order()

        async def unused(*_args):
            self.fail("provider reads and model calls must not happen")

        with self.assertRaises(SandboxRepairPreparationError):
            await prepare_sandbox_repair_output(
                order,
                repair_state={
                    "attempt": 1,
                    "source_commit_sha": SOURCE_SHA,
                    "files": FILES,
                    "diagnostic": DIAGNOSTIC,
                    "output_files": None,
                },
                repository=REPOSITORY,
                branch=BRANCH,
                root_dir=ROOT,
                original_publish_operation=make_operation(state="OUTCOME_UNKNOWN"),
                source_commit_message="Grox: publish complete project for order #7",
                fetch_source_files=unused,
                generate_project=unused,
                save_order=unused,
            )


if __name__ == "__main__":
    unittest.main()


class FakeOperationWriter:
    def __init__(self):
        self.operation = None

    async def plan_provider_operation(self, *, order_id, **values):
        if self.operation is None:
            self.operation = SimpleNamespace(
                order_id=order_id,
                operation_key=values["operation_key"],
                provider=values["provider"],
                operation_kind=values["operation_kind"],
                provider_identity=values["provider_identity"],
                fingerprint_version=values["fingerprint_version"],
                request_fingerprint=values["request_fingerprint"],
                state="PLANNED",
                result=None,
            )
        else:
            for name in (
                "operation_key", "provider", "operation_kind",
                "provider_identity", "fingerprint_version", "request_fingerprint",
            ):
                if getattr(self.operation, name) != values[name]:
                    raise AssertionError(f"provider operation identity changed: {name}")
        return SimpleNamespace(operation=self.operation)

    async def authorize_provider_operation(self, *, order_id, operation_key):
        if self.operation.state != "PLANNED":
            return None
        self.operation.state = "SUBMISSION_POSSIBLE"
        return object()

    async def observe_provider_operation(
        self, *, order_id, operation_key, expected_state,
        observation_state, evidence,
    ):
        if self.operation.state != expected_state:
            raise AssertionError("unexpected provider operation state")
        self.operation.state = observation_state
        if observation_state == "CONFIRMED":
            self.operation.result = evidence


class SandboxRepairPublishTests(unittest.IsolatedAsyncioTestCase):
    async def test_publish_is_fenced_exact_and_restart_reuses_confirmed_commit(self):
        order = SimpleNamespace(
            order_id=7,
            sandbox_repair_commit_sha=None,
            project_commit_sha=SOURCE_SHA,
            sandbox_status="FAILED",
            sandbox_run_id=10,
            sandbox_run_attempt=1,
            sandbox_commit_sha=SOURCE_SHA,
            container_image_ref="old",
            container_image_digest="old",
        )
        output = {
            "main.py": "print('fixed')\\n",
            "requirements.txt": "discord.py\\n",
        }
        full_project = {
            **FILES,
            **output,
            "README.md": "# Original project\\n",
        }
        fingerprint, normalized = __import__(
            "sandbox_repair"
        ).sandbox_repair_publish_fingerprint(
            repository=REPOSITORY,
            branch=BRANCH,
            root_dir=ROOT,
            attempt=1,
            source_commit_sha=SOURCE_SHA,
            files=output,
        )
        state = {
            "repository": REPOSITORY,
            "branch": BRANCH,
            "root_dir": ROOT,
            "attempt": 1,
            "source_commit_sha": SOURCE_SHA,
            "output_files": normalized,
            "publish_fingerprint": fingerprint,
        }
        writer = FakeOperationWriter()
        events = []
        repair_sha = "b" * 40

        async def submit(message, source):
            events.append(("submit", message, source))
            return {"commit": repair_sha, "tree": "c" * 40, "files": 2}

        async def reconcile(message):
            events.append(("reconcile", message))
            return None

        async def verify(message, commit):
            events.append(("verify", message, commit))
            return {
                "commit": commit,
                "parent": SOURCE_SHA,
                "tree": "c" * 40,
                "changed_files": 2,
            }

        async def save():
            events.append(("save", order.project_commit_sha))

        first = await publish_sandbox_repair_overlay(
            order,
            repair_state=state,
            complete_project_files=full_project,
            writer=writer,
            submit_publish=submit,
            reconcile_branch=reconcile,
            verify_commit=verify,
            save_order=save,
        )
        self.assertEqual(first["commit"], repair_sha)
        self.assertEqual(order.project_commit_sha, repair_sha)
        self.assertEqual(order.sandbox_repair_commit_sha, repair_sha)
        self.assertEqual(order.sandbox_status, "PENDING")
        self.assertIsNone(order.container_image_ref)
        self.assertEqual([event[0] for event in events], ["submit", "verify", "save"])

        # A worker restart sees CONFIRMED evidence: no second GitHub write.
        second = await publish_sandbox_repair_overlay(
            order,
            repair_state=state,
            complete_project_files=full_project,
            writer=writer,
            submit_publish=submit,
            reconcile_branch=reconcile,
            verify_commit=verify,
            save_order=save,
        )
        self.assertEqual(second["commit"], repair_sha)
        self.assertEqual([event[0] for event in events], [
            "submit", "verify", "save", "verify", "save"
        ])

    async def test_ambiguous_publish_reconciles_without_resubmitting(self):
        order = SimpleNamespace(order_id=7)
        output = {
            "main.py": "print('fixed')\\n",
            "requirements.txt": "discord.py\\n",
        }
        fingerprint, normalized = __import__(
            "sandbox_repair"
        ).sandbox_repair_publish_fingerprint(
            repository=REPOSITORY,
            branch=BRANCH,
            root_dir=ROOT,
            attempt=1,
            source_commit_sha=SOURCE_SHA,
            files=output,
        )
        state = {
            "repository": REPOSITORY, "branch": BRANCH, "root_dir": ROOT,
            "attempt": 1, "source_commit_sha": SOURCE_SHA,
            "output_files": normalized, "publish_fingerprint": fingerprint,
        }
        writer = FakeOperationWriter()
        writer.operation = SimpleNamespace(
            order_id=7,
            operation_key=f"github_publish:{ROOT}:{BRANCH}:repair:1",
            provider="github",
            operation_kind="publish_repository",
            provider_identity={
                "repository": REPOSITORY, "branch": BRANCH, "root_dir": ROOT,
                "attempt": 1, "source_commit_sha": SOURCE_SHA,
                "file_manifest": __import__(
                    "github_atomic_publish"
                ).build_github_file_manifest(ROOT, {**FILES, **output, "README.md": "# Existing\\n"}),
            },
            fingerprint_version="sha256-json-v1",
            request_fingerprint=fingerprint,
            state="OUTCOME_UNKNOWN",
            result=None,
        )
        events = []
        repair_sha = "d" * 40

        async def submit(_message, _source):
            events.append("submit")
            raise AssertionError("ambiguous operations must never be resubmitted")

        async def reconcile(message):
            events.append("reconcile")
            return {"commit": repair_sha, "tree": "e" * 40, "files": 2}

        async def verify(_message, commit):
            events.append("verify")
            return {"commit": commit, "parent": SOURCE_SHA}

        async def save():
            events.append("save")

        result = await publish_sandbox_repair_overlay(
            order,
            repair_state=state,
            complete_project_files={**FILES, **output, "README.md": "# Existing\\n"},
            writer=writer,
            submit_publish=submit,
            reconcile_branch=reconcile,
            verify_commit=verify,
            save_order=save,
        )
        self.assertEqual(result["commit"], repair_sha)
        self.assertEqual(events, ["reconcile", "verify", "save"])
        self.assertEqual(writer.operation.state, "CONFIRMED")

    async def test_publish_stops_when_immutable_commit_verification_fails(self):
        order = SimpleNamespace(order_id=7)
        output = {
            "main.py": "print('fixed')\\n",
            "requirements.txt": "discord.py\\n",
        }
        fingerprint, normalized = __import__(
            "sandbox_repair"
        ).sandbox_repair_publish_fingerprint(
            repository=REPOSITORY,
            branch=BRANCH,
            root_dir=ROOT,
            attempt=1,
            source_commit_sha=SOURCE_SHA,
            files=output,
        )
        writer = FakeOperationWriter()
        async def submit(_message, _source):
            return {"commit": "f" * 40}
        async def reconcile(_message):
            return None
        async def verify(_message, commit):
            return {"commit": commit, "parent": "0" * 40}
        async def save():
            self.fail("order must not advance after failed immutable verification")

        with self.assertRaises(SandboxRepairPreparationError):
            await publish_sandbox_repair_overlay(
                order,
                repair_state={
                    "repository": REPOSITORY, "branch": BRANCH, "root_dir": ROOT,
                    "attempt": 1, "source_commit_sha": SOURCE_SHA,
                    "output_files": normalized, "publish_fingerprint": fingerprint,
                },
                complete_project_files={**FILES, **output, "README.md": "# Existing\\n"},
                writer=writer,
                submit_publish=submit,
                reconcile_branch=reconcile,
                verify_commit=verify,
                save_order=save,
            )
        self.assertEqual(writer.operation.state, "CONFIRMED")
        self.assertFalse(hasattr(order, "project_commit_sha"))


class SandboxRepairRestartBoundaryTests(unittest.IsolatedAsyncioTestCase):
    def make_publish_case(self):
        output = {
            "main.py": "print('fixed')\\n",
            "requirements.txt": "discord.py\\n",
        }
        complete = {**FILES, **output, "README.md": "# Existing\\n"}
        fingerprint, normalized = __import__(
            "sandbox_repair"
        ).sandbox_repair_publish_fingerprint(
            repository=REPOSITORY,
            branch=BRANCH,
            root_dir=ROOT,
            attempt=1,
            source_commit_sha=SOURCE_SHA,
            files=output,
        )
        state = {
            "repository": REPOSITORY,
            "branch": BRANCH,
            "root_dir": ROOT,
            "attempt": 1,
            "source_commit_sha": SOURCE_SHA,
            "output_files": normalized,
            "publish_fingerprint": fingerprint,
        }
        return output, complete, state

    async def test_restart_after_confirmed_publish_before_order_save_does_not_resubmit(self):
        _, complete, state = self.make_publish_case()
        writer = FakeOperationWriter()
        repair_sha = "b" * 40
        submit_calls = []
        verify_calls = []
        save_calls = []

        async def submit(message, source):
            submit_calls.append((message, source))
            return {"commit": repair_sha, "tree": "c" * 40, "files": 2}

        async def reconcile(_message):
            self.fail("a successful first submission must not need ambiguous reconciliation")

        async def verify(message, commit):
            verify_calls.append((message, commit))
            return {
                "commit": commit,
                "parent": SOURCE_SHA,
                "tree": "c" * 40,
                "changed_files": 2,
            }

        async def fail_first_save():
            save_calls.append("crash-before-order-snapshot")
            raise RuntimeError("simulated worker crash after provider confirmation")

        first_order = SimpleNamespace(
            order_id=7,
            project_commit_sha=SOURCE_SHA,
            sandbox_status="FAILED",
            sandbox_run_id=17,
            sandbox_run_attempt=1,
            sandbox_commit_sha=SOURCE_SHA,
            container_image_ref="old",
            container_image_digest="old",
        )
        with self.assertRaises(RuntimeError):
            await publish_sandbox_repair_overlay(
                first_order,
                repair_state=state,
                complete_project_files=complete,
                writer=writer,
                submit_publish=submit,
                reconcile_branch=reconcile,
                verify_commit=verify,
                save_order=fail_first_save,
            )

        self.assertEqual(writer.operation.state, "CONFIRMED")
        self.assertEqual(first_order.project_commit_sha, repair_sha)

        # A new worker reloads the pre-publish order snapshot, while the
        # durable provider ledger still contains the confirmed GitHub result.
        resumed_order = SimpleNamespace(
            order_id=7,
            project_commit_sha=SOURCE_SHA,
            sandbox_status="FAILED",
            sandbox_run_id=17,
            sandbox_run_attempt=1,
            sandbox_commit_sha=SOURCE_SHA,
            container_image_ref="old",
            container_image_digest="old",
        )

        async def save_after_restart():
            save_calls.append("resumed-order-snapshot")

        result = await publish_sandbox_repair_overlay(
            resumed_order,
            repair_state=state,
            complete_project_files=complete,
            writer=writer,
            submit_publish=submit,
            reconcile_branch=reconcile,
            verify_commit=verify,
            save_order=save_after_restart,
        )

        self.assertEqual(result["commit"], repair_sha)
        self.assertEqual(resumed_order.project_commit_sha, repair_sha)
        self.assertEqual(resumed_order.sandbox_status, "PENDING")
        self.assertEqual(len(submit_calls), 1)
        self.assertEqual(len(verify_calls), 2)
        self.assertEqual(save_calls, [
            "crash-before-order-snapshot",
            "resumed-order-snapshot",
        ])

    async def test_lease_loss_during_publish_propagates_without_advancing_order(self):
        from order_lease_persistence import OrderLeaseOwnershipLost

        _, complete, state = self.make_publish_case()
        writer = FakeOperationWriter()
        order = SimpleNamespace(
            order_id=7,
            project_commit_sha=SOURCE_SHA,
            sandbox_status="FAILED",
        )
        submit_calls = []
        save_calls = []

        async def submit(_message, _source):
            submit_calls.append(True)
            raise OrderLeaseOwnershipLost("lease expired during GitHub call")

        async def reconcile(_message):
            self.fail("lease loss must propagate, not start provider reconciliation")

        async def verify(_message, _commit):
            self.fail("lease loss must stop before commit verification")

        async def save():
            save_calls.append(True)

        with self.assertRaises(OrderLeaseOwnershipLost):
            await publish_sandbox_repair_overlay(
                order,
                repair_state=state,
                complete_project_files=complete,
                writer=writer,
                submit_publish=submit,
                reconcile_branch=reconcile,
                verify_commit=verify,
                save_order=save,
            )

        self.assertEqual(len(submit_calls), 1)
        self.assertEqual(writer.operation.state, "SUBMISSION_POSSIBLE")
        self.assertEqual(order.project_commit_sha, SOURCE_SHA)
        self.assertEqual(order.sandbox_status, "FAILED")
        self.assertEqual(save_calls, [])
