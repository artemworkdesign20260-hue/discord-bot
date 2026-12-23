import unittest
from types import SimpleNamespace

from sandbox_repair_runtime import (
    SandboxRepairPreparationError,
    prepare_sandbox_repair_output,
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
