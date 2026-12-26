import ast
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
import unittest

from order_snapshot_persistence import LegacySnapshotWriteResult
from order_lease_persistence import OrderLeaseOwnershipLost
from provider_operation_runtime import ProviderOperationRecoveryRequired


def render_request_fingerprint_for_test(identity, token_fingerprint="f" * 64):
    payload = {
        "identity": identity,
        "environment_sha256": {"DISCORD_TOKEN": token_fingerprint},
        "build_command": "pip install -r requirements.txt",
        "start_command": "python main.py",
    }
    return "sha256:" + hashlib.sha256(
        json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    ).hexdigest()


class AsyncLock:
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class FakeThread:
    async def send(self, message):
        return None


class FakeOwnersResponse:
    status = 200

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def json(self):
        return {"ownerId": "owner-id"}


class FakeSession:
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def get(self, *args, **kwargs):
        return FakeOwnersResponse()


class FakeAiohttp:
    class ClientTimeout:
        def __init__(self, total=None):
            self.total = total

    def ClientSession(self, timeout=None):
        return FakeSession()


class FakeCreationError(Exception):
    def __init__(self, message, creation_uncertain=False):
        super().__init__(message)
        self.creation_uncertain = creation_uncertain


def load_build_function(state, *, readiness=True, publish_error=None,
                        render_error=None, persist_error_on_call=None,
                        generated_groq_key=None, request_token_value=("separate-discord-token", "123456789012345678"),
                        persist_result=LegacySnapshotWriteResult.INSERTED_OR_UPDATED,
                        release_error=None, github_operation_state="PLANNED",
                        github_operation_result=None, github_operation_identity=None,
                        github_reconcile_result=None, github_reconcile_error=None,
                        recovered_project_files=None,
                        render_operation_state="PLANNED",
                        render_operation_result=None,
                        render_operation_identity=None,
                        render_operation_request_fingerprint=None,
                        render_reconcile_result=None,
                        render_reconcile_error=None,
                        sandbox_error=None,
                        sandbox_result=None,
                        generated_files=None):
    source_path = Path(__file__).resolve().parents[1] / "main.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "build_and_deploy_software_bot"
    )
    module = ast.Module(
        body=[
            ast.ImportFrom(
                module="__future__",
                names=[ast.alias(name="annotations")],
                level=0,
            ),
            function,
        ],
        type_ignores=[],
    )
    module = ast.fix_missing_locations(module)

    async def notify(_thread, message):
        state["notifications"].append(message)

    async def retry_send(target, message):
        state["notifications"].append(message)

    async def save_order(order):
        state["save_calls"] = state.get("save_calls", 0) + 1
        state["events"].append(("save", order.project_repo_path,
                                order.project_branch, order.render_service_name,
                                order.render_service_id,
                                getattr(order, "project_commit_sha", None),
                                getattr(order, "render_environment_fingerprints", None)))
        state.setdefault("saved_repair_files_json", []).append(
            getattr(order, "sandbox_repair_files_json", None)
        )
        state.setdefault("saved_sandbox_diagnostics", []).append({
            "artifact_id": getattr(order, "sandbox_diagnostic_artifact_id", None),
            "exit_code": getattr(order, "sandbox_diagnostic_exit_code", None),
            "tail": getattr(order, "sandbox_diagnostic_tail", None),
            "truncated": getattr(order, "sandbox_diagnostic_truncated", False),
            "failed_run_id": getattr(order, "sandbox_run_id", None),
            "failed_run_attempt": getattr(order, "sandbox_run_attempt", None),
            "source_commit_sha": getattr(order, "sandbox_diagnostic_source_commit_sha", None),
            "diagnostic_run_id": getattr(order, "sandbox_diagnostic_workflow_run_id", None),
            "diagnostic_run_attempt": getattr(order, "sandbox_diagnostic_run_attempt", None),
        })
        if state["save_calls"] == persist_error_on_call:
            raise RuntimeError("Neon persistence unavailable")
        if persist_result is LegacySnapshotWriteResult.TERMINAL_GUARD_REJECTED:
            raise OrderLeaseOwnershipLost("order lease fence rejected the snapshot")
        return None

    state.setdefault("github_operation_state", github_operation_state)
    state.setdefault("github_operation_result", github_operation_result)
    state.setdefault("github_operation_identity", github_operation_identity or {})
    state.setdefault("recovered_project_files", recovered_project_files or {"main.py": "print('recovered')"})
    state.setdefault("render_operation_state", render_operation_state)
    state.setdefault("render_operation_result", render_operation_result)
    state.setdefault("render_operation_identity", render_operation_identity or {})
    state.setdefault("render_operation_request_fingerprint", render_operation_request_fingerprint)

    def operation_state(operation_key):
        if operation_key.startswith("github_publish:"):
            return state["github_operation_state"], state["github_operation_result"]
        if operation_key.startswith("render_create:"):
            return state["render_operation_state"], state["render_operation_result"]
        raise AssertionError(f"Unexpected provider operation key: {operation_key}")

    def set_operation_state(operation_key, new_state, result):
        if operation_key.startswith("github_publish:"):
            state["github_operation_state"] = new_state
            state["github_operation_result"] = result
        elif operation_key.startswith("render_create:"):
            state["render_operation_state"] = new_state
            state["render_operation_result"] = result
        else:
            raise AssertionError(f"Unexpected provider operation key: {operation_key}")

    class FakeOrderWriter:
        async def save(self, order):
            return await save_order(order)

        async def get_provider_operation(self, *, order_id, operation_key):
            state["events"].append(("get_provider_operation", operation_key))
            current_state, result = operation_state(operation_key)
            return SimpleNamespace(
                state=current_state,
                result=result,
                provider_identity=(
                    state.get("render_operation_identity", state["github_operation_identity"])
                    if operation_key.startswith("render_create:")
                    else state["github_operation_identity"]
                ),
                provider="render" if operation_key.startswith("render_create:") else "github",
                operation_kind="create_service" if operation_key.startswith("render_create:") else "publish_repository",
                fingerprint_version="sha256-json-v1",
                request_fingerprint=(
                    state.get("render_operation_request_fingerprint")
                    if operation_key.startswith("render_create:")
                    else "github-test-fingerprint"
                ),
            )

        async def plan_provider_operation(self, **kwargs):
            key = kwargs["operation_key"]
            state["events"].append(("plan_provider_operation", key))
            current_state, result = operation_state(key)
            return SimpleNamespace(operation=SimpleNamespace(
                state=current_state,
                result=result,
            ))

        async def authorize_provider_operation(self, **kwargs):
            key = kwargs["operation_key"]
            state["events"].append(("authorize_provider_operation", key))
            current_state, _result = operation_state(key)
            if current_state != "PLANNED":
                return None
            set_operation_state(key, "SUBMISSION_POSSIBLE", None)
            return object()

        async def observe_provider_operation(self, **kwargs):
            key = kwargs["operation_key"]
            state["events"].append(("observe_provider_operation", kwargs["observation_state"]))
            if release_error:
                raise release_error
            set_operation_state(key, kwargs["observation_state"], kwargs["evidence"])
            return None

        async def release_pre_render_token_reservation(self, *, order_id, token_fingerprint):
            state["events"].append(("release_token",))
            if release_error:
                raise release_error
            return True

    async def generate(_task):
        state["events"].append(("generate",))
        return generated_files or {"main.py": "print('bot')", "requirements.txt": "discord.py\n"}

    async def reserve(_order_id, _token, _bot_id, _order_writer):
        state["events"].append(("reserve_token",))
        return True, "fingerprint"

    async def request_token(_order, _thread):
        state["events"].append(("request_token",))
        return request_token_value

    async def get_token_reservation(_order_id):
        state["events"].append(("get_token_reservation",))
        return ("f" * 64, "123456789012345678")

    async def release(_order_id, _token, writer):
        return await writer.release_pre_render_token_reservation(
            order_id=_order_id, token_fingerprint="f" * 64
        )

    async def fetch_recovered_project(*args, **kwargs):
        state["events"].append(("fetch_recovered_project",))
        if github_reconcile_error:
            raise github_reconcile_error
        recovery_evidence = github_reconcile_result or github_operation_result
        if recovery_evidence is None:
            return None
        return {
            "files": state["recovered_project_files"],
            "commit": recovery_evidence["commit"],
            "tree": recovery_evidence["tree"],
            "branch": kwargs.get("branch", "generated-projects/order_2001_abcdef"),
        }

    async def reconcile_github(*args, **kwargs):
        state["events"].append(("reconcile_github",))
        if github_reconcile_error:
            raise github_reconcile_error
        return github_reconcile_result

    async def reconcile_render(*args, **kwargs):
        state["events"].append(("reconcile_render",))
        if render_reconcile_error:
            raise render_reconcile_error
        return render_reconcile_result

    async def publish(*args, **kwargs):
        state["events"].append(("publish",))
        if publish_error:
            raise publish_error
        return {"files": 2, "commit": "a" * 40}

    async def deploy(*args, **kwargs):
        state["render_env"] = kwargs.get("extra_env", {})
        state["events"].append(("deploy",))
        if render_error:
            raise render_error
        return {"id": "srv-generated-test", "url": "https://generated.example"}

    async def wait_ready(*args, **kwargs):
        state["events"].append(("readiness", kwargs))
        return readiness

    async def get_render_credential():
        state["events"].append(("render_credential",))
        return "credential-123"

    async def wait_sandbox(*args, **kwargs):
        state["sandbox_calls"] = state.get("sandbox_calls", 0) + 1
        state["events"].append(("sandbox",))
        if sandbox_error:
            raise sandbox_error
        return sandbox_result or {
            "run_id": 123,
            "run_attempt": 1,
            "commit_sha": "a" * 40,
            "conclusion": "success",
            "image_ref": "ghcr.io/owner/grox-generated-projects@sha256:" + "b" * 64,
            "image_digest": "sha256:" + "b" * 64,
        }

    namespace = {
        "uuid": __import__("uuid"),
        "os": __import__("os"),
        "re": __import__("re"),
        "hashlib": __import__("hashlib"),
        "json": __import__("json"),
        "asdict": lambda order: vars(order),
        "render_environment_fingerprints_from_order": __import__("render_deploy").render_environment_fingerprints_from_order,
        "ProviderOperationOutcomeUnknown": __import__("provider_operation_runtime").ProviderOperationOutcomeUnknown,
        "ProviderOperationRecoveryRequired": __import__("provider_operation_runtime").ProviderOperationRecoveryRequired,
        "ProviderOperationRejectedNoEffect": __import__("provider_operation_runtime").ProviderOperationRejectedNoEffect,
        "execute_fenced_provider_operation": __import__("provider_operation_runtime").execute_fenced_provider_operation,
        "reconcile_published_project": reconcile_github,
        "fetch_published_project_files": fetch_recovered_project,
        "build_github_file_manifest": __import__("github_atomic_publish").build_github_file_manifest,
        "reconcile_render_service": reconcile_render,
        "render_owner_id_from_response": lambda _data: "owner-id",
        "get_render_ghcr_credential_id": get_render_credential,
        "aiohttp": FakeAiohttp(),
        "GITHUB_TOKEN": "test-github-token",
        "GITHUB_REPO": "owner/projects",
        "GITHUB_BRANCH": "main",
        "GROX_PROJECTS_BRANCH": "generated-projects",
        "GITHUB_API_URL": "https://api.github.com",
        "GITHUB_WRITE_LOCK": AsyncLock(),
        "RENDER_API_KEY": "test-render-key",
        "GROX_OWNER_ID": 999,
        "bot": SimpleNamespace(user=SimpleNamespace(id=888)),
        "BOT2_DATABASE_URL": None,
        "BOT2_MIN_GUILD_MEMBERS": 500,
        "DISCORD_TOKEN": "grox-token",
        "GROX_BUILDER_GROQ_API_KEY": generated_groq_key,
        "RenderServiceCreationError": FakeCreationError,
        "notify_order_progress": notify,
        "retry_discord_request": retry_send,
        "OrderLeaseOwnershipLost": OrderLeaseOwnershipLost,
        "generate_software_project": generate,
        "request_generated_discord_token": request_token,
        "get_generated_discord_token_reservation": get_token_reservation,
        "reserve_generated_discord_token": reserve,
        "release_generated_discord_token": release,
        "publish_files_atomically": publish,
        "deploy_project_to_render": deploy,
        "wait_for_generated_service_ready": wait_ready,
        "wait_for_generated_project_sandbox": wait_sandbox,
        "SANDBOX_WORKFLOW_REPOSITORY": "artemworkdesign20260-hue/discord-bot",
        "SandboxRunFailed": __import__("generated_project_sandbox").SandboxRunFailed,
        "SandboxBranchMoved": __import__("generated_project_sandbox").SandboxBranchMoved,
        "SandboxGateError": __import__("generated_project_sandbox").SandboxGateError,
        "requires_groq_api_key": lambda _files: False,
        "validate_github_repo": lambda _repo: "owner/projects",
        "generated_project_branch": lambda root, prefix: f"{prefix}/{root.rsplit('/', 1)[-1]}",
        "is_bot2_project": lambda _task: False,
        "detect_bot_platform": lambda _task: "Discord",
        "validate_bot2_storage": lambda *_args: None,
        "infer_invite_permissions": lambda _files: 68608,
        "validate_sandbox_repair_order_state": __import__("sandbox_repair").validate_sandbox_repair_order_state,
        "sanitize_sandbox_diagnostic_tail": __import__("sandbox_repair").sanitize_sandbox_diagnostic_tail,
        "prepare_sandbox_repair_order_state": __import__("sandbox_repair").prepare_sandbox_repair_order_state,
    }
    exec(compile(module, str(source_path), "exec"), namespace)

    async def invoke(order, thread):
        return await namespace["build_and_deploy_software_bot"](
            order, thread, FakeOrderWriter()
        )

    return invoke


class GeneratedBotDeploymentOrchestrationTests(unittest.IsolatedAsyncioTestCase):
    def make_order(self):
        return SimpleNamespace(
            order_id=2001,
            client_id=999,
            task="Create a Discord bot with /ping",
            project_repo_path=None,
            project_branch=None,
            render_service_name=None,
            render_service_id=None,
            container_image_ref=None,
            container_image_digest=None,
            render_registry_credential_id=None,
            sandbox_status=None,
            sandbox_run_id=None,
            sandbox_run_attempt=None,
            sandbox_commit_sha=None,
            sandbox_diagnostic_artifact_id=None,
            sandbox_diagnostic_exit_code=None,
            sandbox_diagnostic_tail=None,
            sandbox_diagnostic_truncated=False,
            sandbox_repair_attempt=0,
            sandbox_repair_operation_key=None,
            sandbox_repair_files_json=None,
            sandbox_repair_source_commit_sha=None,
            sandbox_repair_commit_sha=None,
            sandbox_repair_request_fingerprint=None,
            deployment_url=None,
            error_type=None,
            error_stage=None,
        )

    async def run_build(self, **kwargs):
        state = {"events": [], "notifications": []}
        function = load_build_function(state, **kwargs)
        result = await function(self.make_order(), FakeThread())
        return result, state

    async def test_partial_or_unintegrated_repair_state_fails_closed_before_generation(self):
        for repair_fields in (
            {"sandbox_repair_attempt": 1},
            {"sandbox_repair_attempt": 0, "sandbox_repair_files_json": '{"schema_version":1}'},
            {"sandbox_repair_attempt": 1, "sandbox_repair_operation_key": "wrong-key"},
            {"sandbox_repair_attempt": 3},
            {"sandbox_repair_attempt": True},
        ):
            with self.subTest(repair_fields=repair_fields):
                state = {"events": [], "notifications": []}
                build = load_build_function(state)
                order = self.make_order()
                for name, value in repair_fields.items():
                    setattr(order, name, value)
                with self.assertRaises(ProviderOperationRecoveryRequired):
                    await build(order, FakeThread())
                event_names = [event[0] for event in state["events"]]
                self.assertNotIn("generate", event_names)
                self.assertNotIn("publish", event_names)
                self.assertNotIn("sandbox", event_names)
                self.assertNotIn("deploy", event_names)

    async def test_failed_sandbox_stops_before_render_and_releases_token(self):
        state = {"events": [], "notifications": []}
        build = load_build_function(
            state,
            sandbox_error=__import__("generated_project_sandbox").SandboxRunFailed(
                "sandbox concluded failure"
            ),
        )
        result = await build(self.make_order(), FakeThread())
        self.assertFalse(result)
        event_names = [event[0] for event in state["events"]]
        self.assertIn("sandbox", event_names)
        self.assertNotIn("deploy", event_names)
        self.assertIn("release_token", event_names)

    async def test_failed_sandbox_persists_exact_bounded_diagnostic_metadata(self):
        state = {"events": [], "notifications": []}
        diagnostics = {
            "artifact_id": 789,
            "exit_code": 1,
            "diagnostic_tail": "ModuleNotFoundError: example",
            "truncated": False,
            "source_commit_sha": "a" * 40,
            "workflow_run_id": 123,
            "run_attempt": 2,
        }
        error = __import__("generated_project_sandbox").SandboxRunFailed(
            "sandbox concluded failure",
            diagnostics=diagnostics,
            run_id=123,
            run_attempt=2,
        )
        build = load_build_function(
            state,
            sandbox_error=error,
            generated_files={
                "main.py": "print('bot')",
                "requirements.txt": "discord.py\n",
                "README.md": "# Bot\n",
                ".gitignore": ".env\n",
            },
        )
        result = await build(self.make_order(), FakeThread())
        self.assertFalse(result)
        repair_snapshot = json.loads(state["saved_repair_files_json"][-1])
        self.assertEqual(set(repair_snapshot["files"]), {"main.py", "requirements.txt"})
        self.assertEqual(state["saved_sandbox_diagnostics"][-1], {
            "artifact_id": 789,
            "exit_code": 1,
            "tail": "ModuleNotFoundError: example",
            "truncated": False,
            "failed_run_id": 123,
            "failed_run_attempt": 2,
            "source_commit_sha": "a" * 40,
            "diagnostic_run_id": 123,
            "diagnostic_run_attempt": 2,
        })
        event_names = [event[0] for event in state["events"]]
        last_save_index = max(
            index for index, name in enumerate(event_names) if name == "save"
        )
        self.assertLess(last_save_index, event_names.index("release_token"))
        self.assertNotIn("deploy", event_names)

    async def test_failed_sandbox_redacts_credentials_before_order_snapshot_is_saved(self):
        state = {"events": [], "notifications": []}
        discord_token = "A" * 24 + "." + "B" * 6 + "." + "C" * 27
        mfa_token = "mfa." + "D" * 84
        slack_token = "xoxb-" + "E" * 30
        groq_key = "gsk_" + "G" * 40
        gemini_key = "AIza" + "H" * 35
        render_key = "rnd_" + "I" * 35
        aws_key = "AKIA" + "F" * 16
        raw_tail = " ".join((
            "Authorization: Bearer bearersecret",
            "token=plainsecret",
            "https://user:pass@example.com",
            discord_token, mfa_token, slack_token, groq_key, gemini_key, render_key, aws_key,
        ))
        error = __import__("generated_project_sandbox").SandboxRunFailed(
            "sandbox concluded failure",
            diagnostics={
                "artifact_id": 789,
                "exit_code": 1,
                "diagnostic_tail": raw_tail,
                "truncated": False,
                "source_commit_sha": "a" * 40,
                "workflow_run_id": 123,
                "run_attempt": 2,
            },
            run_id=123,
            run_attempt=2,
        )
        build = load_build_function(state, sandbox_error=error)
        result = await build(self.make_order(), FakeThread())
        self.assertFalse(result)
        saved_tail = state["saved_sandbox_diagnostics"][-1]["tail"]
        for secret in (
            "bearersecret", "plainsecret", "user:pass",
            discord_token, mfa_token, slack_token, groq_key, gemini_key, render_key, aws_key,
        ):
            self.assertNotIn(secret, saved_tail)
        self.assertIn("[REDACTED_DISCORD_TOKEN]", saved_tail)
        self.assertIn("[REDACTED_AWS_KEY]", saved_tail)
        self.assertNotIn("deploy", [event[0] for event in state["events"]])

    async def test_failed_sandbox_rejects_diagnostics_for_another_commit(self):
        state = {"events": [], "notifications": []}
        diagnostics = {
            "artifact_id": 789,
            "exit_code": 1,
            "diagnostic_tail": "ModuleNotFoundError: example",
            "truncated": False,
            "source_commit_sha": "b" * 40,
            "workflow_run_id": 123,
            "run_attempt": 2,
        }
        error = __import__("generated_project_sandbox").SandboxRunFailed(
            "sandbox concluded failure",
            diagnostics=diagnostics,
            run_id=123,
            run_attempt=2,
        )
        build = load_build_function(state, sandbox_error=error)
        result = await build(self.make_order(), FakeThread())
        self.assertFalse(result)
        saved = state["saved_sandbox_diagnostics"][-1]
        self.assertIsNone(saved["artifact_id"])
        self.assertIsNone(saved["source_commit_sha"])
        self.assertEqual(saved["failed_run_id"], 123)
        self.assertNotIn("deploy", [event[0] for event in state["events"]])

    async def test_failed_sandbox_rejects_diagnostics_for_another_run_identity(self):
        for diagnostic_run_id, diagnostic_attempt in ((124, 2), (123, 3)):
            with self.subTest(
                diagnostic_run_id=diagnostic_run_id,
                diagnostic_attempt=diagnostic_attempt,
            ):
                state = {"events": [], "notifications": []}
                diagnostics = {
                    "artifact_id": 789,
                    "exit_code": 1,
                    "diagnostic_tail": "ModuleNotFoundError: example",
                    "truncated": False,
                    "source_commit_sha": "a" * 40,
                    "workflow_run_id": diagnostic_run_id,
                    "run_attempt": diagnostic_attempt,
                }
                error = __import__("generated_project_sandbox").SandboxRunFailed(
                    "sandbox concluded failure",
                    diagnostics=diagnostics,
                    run_id=123,
                    run_attempt=2,
                )
                build = load_build_function(state, sandbox_error=error)
                result = await build(self.make_order(), FakeThread())
                self.assertFalse(result)
                saved = state["saved_sandbox_diagnostics"][-1]
                self.assertIsNone(saved["artifact_id"])
                self.assertIsNone(saved["diagnostic_run_id"])
                self.assertEqual(saved["failed_run_id"], 123)
                self.assertEqual(saved["failed_run_attempt"], 2)

    async def test_sandbox_pass_is_persisted_before_render_create(self):
        state = {"events": [], "notifications": []}
        build = load_build_function(state)
        result = await build(self.make_order(), FakeThread())
        self.assertTrue(result)
        event_names = [event[0] for event in state["events"]]
        self.assertLess(event_names.index("sandbox"), event_names.index("deploy"))
        self.assertEqual(state["sandbox_calls"], 1)

    async def test_invalid_immutable_image_evidence_blocks_render_before_credential_lookup(self):
        valid_image = "ghcr.io/owner/grox-generated-projects@sha256:" + "b" * 64
        invalid_results = (
            {"image_ref": "ghcr.io/owner/grox-generated-projects:latest", "image_digest": "sha256:" + "b" * 64},
            {"image_ref": "ghcr.io/attacker/grox-generated-projects@sha256:" + "b" * 64, "image_digest": "sha256:" + "b" * 64},
            {"image_ref": valid_image, "image_digest": "sha256:" + "c" * 64},
            {"image_ref": valid_image, "image_digest": None},
        )
        for invalid_evidence in invalid_results:
            state = {"events": [], "notifications": []}
            sandbox_result = {
                "run_id": 123,
                "run_attempt": 1,
                "commit_sha": "a" * 40,
                "conclusion": "success",
                "image_ref": valid_image,
                "image_digest": "sha256:" + "b" * 64,
                **invalid_evidence,
            }
            build = load_build_function(state, sandbox_result=sandbox_result)
            with self.subTest(evidence=invalid_evidence):
                result = await build(self.make_order(), FakeThread())
                self.assertFalse(result)
                event_names = [event[0] for event in state["events"]]
                self.assertIn("sandbox", event_names)
                self.assertNotIn("render_credential", event_names)
                self.assertNotIn("deploy", event_names)
                self.assertNotIn("readiness", event_names)

    async def test_unavailable_sandbox_keeps_order_pending_and_blocks_render(self):
        state = {"events": [], "notifications": []}
        build = load_build_function(
            state,
            sandbox_error=__import__("generated_project_sandbox").SandboxGateError(
                "workflow is not available"
            ),
        )
        result = await build(self.make_order(), FakeThread())
        self.assertFalse(result)
        event_names = [event[0] for event in state["events"]]
        self.assertIn("sandbox", event_names)
        self.assertNotIn("deploy", event_names)
        self.assertNotIn("release_token", event_names)

    async def test_rejected_required_snapshot_stops_before_github_publish(self):
        state = {"events": [], "notifications": []}
        build = load_build_function(
            state,
            persist_result=LegacySnapshotWriteResult.TERMINAL_GUARD_REJECTED,
        )
        with self.assertRaises(OrderLeaseOwnershipLost):
            await build(self.make_order(), FakeThread())
        event_names = [event[0] for event in state["events"]]
        self.assertIn("save", event_names)
        self.assertNotIn("publish", event_names)
        self.assertNotIn("deploy", event_names)
        self.assertNotIn("release_token", event_names)

    async def test_confirmed_github_operation_restores_exact_files_without_regeneration(self):
        state = {"events": [], "notifications": []}
        order = self.make_order()
        root = "generated_projects/order_2001_abcdef"
        branch = "generated-projects/order_2001_abcdef"
        recovered_files = {"main.py": "print('recovered')"}
        manifest = __import__("github_atomic_publish").build_github_file_manifest(
            root, recovered_files
        )
        evidence = {
            "commit": "a" * 40,
            "tree": "b" * 40,
            "files": 1,
            "branch": branch,
            "branch_created": False,
        }
        order.project_repo_path = root
        order.project_branch = branch
        function = load_build_function(
            state,
            github_operation_state="CONFIRMED",
            github_operation_result=evidence,
            github_operation_identity={"file_manifest": manifest},
            recovered_project_files=recovered_files,
        )

        result = await function(order, FakeThread())

        self.assertTrue(result)
        names = [event[0] for event in state["events"]]
        self.assertIn("get_provider_operation", names)
        self.assertIn("fetch_recovered_project", names)
        self.assertNotIn("generate", names)
        self.assertNotIn("publish", names)
        self.assertIn("deploy", names)
        self.assertEqual(order.project_commit_sha, "a" * 40)

    async def test_unknown_github_operation_recovers_manifest_before_requesting_token(self):
        state = {"events": [], "notifications": []}
        order = self.make_order()
        root = "generated_projects/order_2001_abcdef"
        branch = "generated-projects/order_2001_abcdef"
        recovered_files = {"main.py": "print('recovered')"}
        manifest = __import__("github_atomic_publish").build_github_file_manifest(
            root, recovered_files
        )
        evidence = {
            "commit": "a" * 40,
            "tree": "b" * 40,
            "files": 1,
            "branch": branch,
            "branch_created": False,
            "reconciled": True,
        }
        order.project_repo_path = root
        order.project_branch = branch
        function = load_build_function(
            state,
            github_operation_state="OUTCOME_UNKNOWN",
            github_operation_identity={"file_manifest": manifest},
            github_reconcile_result=evidence,
            recovered_project_files=recovered_files,
        )

        result = await function(order, FakeThread())

        self.assertTrue(result)
        names = [event[0] for event in state["events"]]
        self.assertIn("observe_provider_operation", names)
        self.assertNotIn("generate", names)
        self.assertNotIn("publish", names)
        self.assertIn("request_token", names)
        self.assertEqual(state["github_operation_state"], "CONFIRMED")

    async def test_unknown_github_operation_without_exact_branch_stays_interrupted(self):
        state = {"events": [], "notifications": []}
        order = self.make_order()
        order.project_repo_path = "generated_projects/order_2001_abcdef"
        order.project_branch = "generated-projects/order_2001_abcdef"
        function = load_build_function(
            state,
            github_operation_state="OUTCOME_UNKNOWN",
            github_operation_identity={"file_manifest": {"generated_projects/order_2001_abcdef/main.py": "c" * 40}},
            github_reconcile_result=None,
        )

        with self.assertRaises(ProviderOperationRecoveryRequired):
            await function(order, FakeThread())

        names = [event[0] for event in state["events"]]
        self.assertIn("get_provider_operation", names)
        self.assertIn("fetch_recovered_project", names)
        self.assertNotIn("generate", names)
        self.assertNotIn("request_token", names)
        self.assertNotIn("publish", names)

    async def test_happy_path_orders_generation_publish_persist_deploy_and_readiness(self):
        result, state = await self.run_build()

        self.assertTrue(result)
        names = [event[0] for event in state["events"]]
        self.assertLess(names.index("generate"), names.index("publish"))
        self.assertLess(names.index("publish"), names.index("sandbox"))
        self.assertLess(names.index("sandbox"), names.index("render_credential"))
        self.assertLess(names.index("render_credential"), names.index("deploy"))
        self.assertLess(names.index("deploy"), names.index("readiness"))
        self.assertEqual(names[-1], "readiness")
        self.assertEqual(state["events"][-1][1]["require_discord_ready"], True)
        self.assertEqual(
            state["events"][-1][1]["expected_image_ref"],
            "ghcr.io/owner/grox-generated-projects@sha256:" + "b" * 64,
        )
        self.assertEqual(
            state["events"][-1][1]["expected_image_digest"],
            "sha256:" + "b" * 64,
        )
        first_save = next(event for event in state["events"] if event[0] == "save")
        self.assertTrue(first_save[1].startswith("generated_projects/order_2001_"))
        self.assertTrue(first_save[2].startswith("generated-projects/order_2001_"))
        self.assertIsNone(first_save[3])
        commit_save = [event for event in state["events"] if event[0] == "save"][1]
        self.assertEqual(commit_save[5], "a" * 40)
        render_identity_save = next(
            event for event in state["events"]
            if event[0] == "save" and event[3] is not None
        )
        self.assertTrue(render_identity_save[3].startswith("grox-order-2001-"))
        self.assertEqual(
            render_identity_save[6]["DISCORD_TOKEN"],
            hashlib.sha256(b"separate-discord-token").hexdigest(),
        )
        self.assertEqual(state["render_env"]["DISCORD_TOKEN"], "separate-discord-token")
        self.assertNotIn("DISCORD_TOKEN", state["events"][0])
        self.assertNotIn("separate-discord-token", repr(state["events"]))

    async def test_missing_token_stops_before_reservation_publish_and_render(self):
        result, state = await self.run_build(request_token_value=None)

        self.assertFalse(result)
        names = [event[0] for event in state["events"]]
        self.assertEqual(names, ["generate", "request_token"])
        self.assertNotIn("deploy", names)
        self.assertNotIn("publish", names)
        self.assertNotIn("reserve_token", names)

    async def test_github_publish_failure_never_creates_render_service(self):
        result, state = await self.run_build(
            publish_error=RuntimeError("GitHub unavailable")
        )

        self.assertFalse(result)
        names = [event[0] for event in state["events"]]
        self.assertNotIn("deploy", names)
        self.assertNotIn("release_token", names)
        self.assertIn("observe_provider_operation", names)
        self.assertEqual(state["github_operation_state"], "OUTCOME_UNKNOWN")

    async def test_unknown_github_operation_blocks_a_second_publish_and_render(self):
        result, state = await self.run_build(
            github_operation_state="OUTCOME_UNKNOWN"
        )

        self.assertFalse(result)
        names = [event[0] for event in state["events"]]
        self.assertIn("plan_provider_operation", names)
        self.assertNotIn("authorize_provider_operation", names)
        self.assertNotIn("publish", names)
        self.assertNotIn("deploy", names)
        self.assertNotIn("release_token", names)
        self.assertIn("reconcile_github", names)

    async def test_confirmed_github_operation_reuses_commit_without_second_publish(self):
        result, state = await self.run_build(
            github_operation_state="CONFIRMED",
            github_operation_result={
                "commit": "a" * 40,
                "tree": "b" * 40,
                "files": 2,
                "branch": "generated-projects/order_2001_abcdef",
                "branch_created": True,
            },
        )

        self.assertTrue(result)
        names = [event[0] for event in state["events"]]
        self.assertIn("deploy", names)
        self.assertFalse(any(
            event[0] == "authorize_provider_operation"
            and event[1].startswith("github_publish:")
            for event in state["events"]
        ))
        self.assertNotIn("publish", names)
        self.assertEqual(
            state["events"][-1][1]["expected_image_ref"],
            "ghcr.io/owner/grox-generated-projects@sha256:" + "b" * 64,
        )
        self.assertEqual(
            state["events"][-1][1]["expected_image_digest"],
            "sha256:" + "b" * 64,
        )

    async def test_unknown_github_operation_reconciles_exact_commit_before_render(self):
        result, state = await self.run_build(
            github_operation_state="OUTCOME_UNKNOWN",
            github_reconcile_result={
                "commit": "a" * 40,
                "tree": "b" * 40,
                "files": 2,
                "branch": "generated-projects/order_2001_abcdef",
                "branch_created": False,
                "reconciled": True,
            },
        )

        self.assertTrue(result)
        names = [event[0] for event in state["events"]]
        self.assertIn("reconcile_github", names)
        self.assertIn("observe_provider_operation", names)
        self.assertFalse(any(
            event[0] == "authorize_provider_operation"
            and event[1].startswith("github_publish:")
            for event in state["events"]
        ))
        self.assertNotIn("publish", names)
        self.assertIn("deploy", names)
        self.assertEqual(
            state["events"][-1][1]["expected_image_ref"],
            "ghcr.io/owner/grox-generated-projects@sha256:" + "b" * 64,
        )
        self.assertEqual(
            state["events"][-1][1]["expected_image_digest"],
            "sha256:" + "b" * 64,
        )

    async def test_readiness_failure_is_not_reported_as_success(self):
        result, state = await self.run_build(readiness=False)

        self.assertFalse(result)
        self.assertEqual(state["events"][-1][0], "readiness")
        self.assertTrue(any("save" == event[0] for event in state["events"]))

    async def test_neon_failure_before_render_never_creates_service_and_releases_token(self):
        state = {"events": [], "notifications": []}
        function = load_build_function(state, persist_error_on_call=1)

        with self.assertRaisesRegex(RuntimeError, "Neon persistence unavailable"):
            await function(self.make_order(), FakeThread())

        names = [event[0] for event in state["events"]]
        self.assertNotIn("publish", names)
        self.assertNotIn("deploy", names)
        self.assertIn("release_token", names)
        self.assertEqual(names.count("save"), 1)
        self.assertNotIn("readiness", names)

    async def test_neon_failure_after_github_publish_keeps_persisted_retry_identity(self):
        state = {"events": [], "notifications": []}
        function = load_build_function(state, persist_error_on_call=2)

        with self.assertRaisesRegex(RuntimeError, "Neon persistence unavailable"):
            await function(self.make_order(), FakeThread())

        names = [event[0] for event in state["events"]]
        self.assertEqual(names[:7], ["generate", "request_token", "reserve_token", "save", "plan_provider_operation", "authorize_provider_operation", "publish"])
        self.assertNotIn("deploy", names)
        self.assertIn("release_token", names)
        first_save = next(event for event in state["events"] if event[0] == "save")
        self.assertTrue(first_save[1].startswith("generated_projects/order_2001_"))
        self.assertIsNone(first_save[5])

    async def test_confirmed_render_operation_resumes_without_raw_token_or_second_create(self):
        state = {"events": [], "notifications": []}
        order = self.make_order()
        root = "generated_projects/order_2001_abcdef"
        branch = "generated-projects/order_2001_abcdef"
        recovered_files = {"main.py": "print('recovered')"}
        manifest = __import__("github_atomic_publish").build_github_file_manifest(
            root, recovered_files
        )
        order.project_repo_path = root
        order.project_branch = branch
        order.render_service_name = "grox-order-2001-abcdef"
        render_identity = {
            "service_name": "grox-order-2001-abcdef",
            "repository": "owner/projects",
            "branch": branch,
            "root_dir": root,
            "project_commit_sha": "a" * 40,
            "service_type": "web_service",
            "runtime": "python",
            "plan": "free",
            "region": "frankfurt",
            "health_check_path": "/",
        }
        function = load_build_function(
            state,
            github_operation_state="CONFIRMED",
            github_operation_result={
                "commit": "a" * 40,
                "tree": "b" * 40,
                "files": 1,
                "branch": branch,
                "branch_created": False,
            },
            github_operation_identity={"file_manifest": manifest},
            recovered_project_files=recovered_files,
            render_operation_state="CONFIRMED",
            render_operation_result={
                "id": "srv-confirmed",
                "url": "https://confirmed.example",
            },
            render_operation_identity=render_identity,
            # Confirmed provider evidence is reusable even if unrelated current
            # environment settings have changed since the original create.
            render_operation_request_fingerprint="sha256:" + "0" * 64,
        )

        result = await function(order, FakeThread())

        self.assertTrue(result)
        names = [event[0] for event in state["events"]]
        self.assertIn("get_token_reservation", names)
        self.assertNotIn("request_token", names)
        self.assertNotIn("reserve_token", names)
        self.assertNotIn("deploy", names)
        self.assertIn("readiness", names)
        self.assertEqual(order.render_service_id, "srv-confirmed")
        self.assertEqual(order.deployment_url, "https://confirmed.example")
        readiness = next(event[1] for event in state["events"] if event[0] == "readiness")
        self.assertEqual(readiness["expected_bot_id"], "123456789012345678")

    async def test_confirmed_image_render_operation_reconciles_live_service_before_readiness(self):
        state = {"events": [], "notifications": []}
        order = self.make_order()
        root = "generated_projects/order_2001_abcdef"
        branch = "generated-projects/order_2001_abcdef"
        digest = "sha256:" + "b" * 64
        image_ref = "ghcr.io/owner/grox-generated-projects@" + digest
        order.project_repo_path = root
        order.project_branch = branch
        order.render_service_name = "grox-order-2001-abcdef"
        order.container_image_ref = image_ref
        order.container_image_digest = digest
        order.render_registry_credential_id = "credential-123"
        order.render_environment_fingerprints = {"DISCORD_TOKEN": "f" * 64}
        recovered_files = {"main.py": "print('recovered')"}
        manifest = __import__("github_atomic_publish").build_github_file_manifest(
            root, recovered_files
        )
        render_identity = {
            "service_name": "grox-order-2001-abcdef",
            "repository": "owner/projects",
            "branch": branch,
            "root_dir": root,
            "project_commit_sha": "a" * 40,
            "service_type": "web_service",
            "runtime": "image",
            "plan": "free",
            "region": "frankfurt",
            "health_check_path": "/",
            "image_ref": image_ref,
            "image_digest": digest,
            "registry_credential_id": "credential-123",
        }
        function = load_build_function(
            state,
            github_operation_state="CONFIRMED",
            github_operation_result={
                "commit": "a" * 40,
                "tree": "b" * 40,
                "files": 1,
                "branch": branch,
                "branch_created": False,
            },
            github_operation_identity={"file_manifest": manifest},
            recovered_project_files=recovered_files,
            render_operation_state="CONFIRMED",
            render_operation_result={
                "id": "srv-confirmed",
                "url": "https://confirmed.example",
            },
            render_operation_identity=render_identity,
            render_operation_request_fingerprint="sha256:" + "0" * 64,
            render_reconcile_result={
                "id": "srv-confirmed",
                "url": "https://confirmed.example",
                "name": "grox-order-2001-abcdef",
            },
        )

        result = await function(order, FakeThread())

        self.assertTrue(result)
        names = [event[0] for event in state["events"]]
        self.assertIn("reconcile_render", names)
        self.assertNotIn("deploy", names)
        self.assertIn("readiness", names)
        readiness = next(event[1] for event in state["events"] if event[0] == "readiness")
        self.assertEqual(readiness["service_id"], "srv-confirmed")

    async def test_confirmed_image_render_operation_rejects_replaced_service_id(self):
        state = {"events": [], "notifications": []}
        order = self.make_order()
        root = "generated_projects/order_2001_abcdef"
        branch = "generated-projects/order_2001_abcdef"
        digest = "sha256:" + "b" * 64
        image_ref = "ghcr.io/owner/grox-generated-projects@" + digest
        order.project_repo_path = root
        order.project_branch = branch
        order.render_service_name = "grox-order-2001-abcdef"
        order.container_image_ref = image_ref
        order.container_image_digest = digest
        order.render_registry_credential_id = "credential-123"
        order.render_environment_fingerprints = {"DISCORD_TOKEN": "f" * 64}
        recovered_files = {"main.py": "print('recovered')"}
        manifest = __import__("github_atomic_publish").build_github_file_manifest(
            root, recovered_files
        )
        render_identity = {
            "service_name": "grox-order-2001-abcdef",
            "repository": "owner/projects",
            "branch": branch,
            "root_dir": root,
            "project_commit_sha": "a" * 40,
            "service_type": "web_service",
            "runtime": "image",
            "plan": "free",
            "region": "frankfurt",
            "health_check_path": "/",
            "image_ref": image_ref,
            "image_digest": digest,
            "registry_credential_id": "credential-123",
        }
        function = load_build_function(
            state,
            github_operation_state="CONFIRMED",
            github_operation_result={
                "commit": "a" * 40,
                "tree": "b" * 40,
                "files": 1,
                "branch": branch,
                "branch_created": False,
            },
            github_operation_identity={"file_manifest": manifest},
            recovered_project_files=recovered_files,
            render_operation_state="CONFIRMED",
            render_operation_result={
                "id": "srv-confirmed",
                "url": "https://confirmed.example",
            },
            render_operation_identity=render_identity,
            render_operation_request_fingerprint="sha256:" + "0" * 64,
            render_reconcile_result={
                "id": "srv-replaced",
                "url": "https://replaced.example",
                "name": "grox-order-2001-abcdef",
            },
        )

        with self.assertRaisesRegex(
            __import__("provider_operation_runtime").ProviderOperationRecoveryRequired,
            "service ID differs",
        ):
            await function(order, FakeThread())

        names = [event[0] for event in state["events"]]
        self.assertIn("reconcile_render", names)
        self.assertNotIn("deploy", names)
        self.assertNotIn("readiness", names)

    async def test_unknown_render_operation_reconciles_without_token_reentry(self):
        state = {"events": [], "notifications": []}
        order = self.make_order()
        root = "generated_projects/order_2001_abcdef"
        branch = "generated-projects/order_2001_abcdef"
        recovered_files = {"main.py": "print('recovered')"}
        manifest = __import__("github_atomic_publish").build_github_file_manifest(
            root, recovered_files
        )
        order.project_repo_path = root
        order.project_branch = branch
        order.render_service_name = "grox-order-2001-abcdef"
        render_identity = {
            "service_name": "grox-order-2001-abcdef",
            "repository": "owner/projects",
            "branch": branch,
            "root_dir": root,
            "project_commit_sha": "a" * 40,
            "service_type": "web_service",
            "runtime": "python",
            "plan": "free",
            "region": "frankfurt",
            "health_check_path": "/",
        }
        function = load_build_function(
            state,
            github_operation_state="CONFIRMED",
            github_operation_result={
                "commit": "a" * 40,
                "tree": "b" * 40,
                "files": 1,
                "branch": branch,
                "branch_created": False,
            },
            github_operation_identity={"file_manifest": manifest},
            recovered_project_files=recovered_files,
            render_operation_state="OUTCOME_UNKNOWN",
            render_reconcile_result={
                "id": "srv-reconciled",
                "url": "https://reconciled.example",
                "name": "grox-order-2001-abcdef",
            },
            render_operation_identity=render_identity,
            render_operation_request_fingerprint=render_request_fingerprint_for_test(render_identity),
        )

        result = await function(order, FakeThread())

        self.assertTrue(result)
        names = [event[0] for event in state["events"]]
        self.assertIn("get_token_reservation", names)
        self.assertIn("reconcile_render", names)
        self.assertIn("observe_provider_operation", names)
        self.assertNotIn("request_token", names)
        self.assertNotIn("reserve_token", names)
        self.assertNotIn("deploy", names)
        self.assertIn("readiness", names)
        self.assertEqual(state["render_operation_state"], "CONFIRMED")
        readiness = next(event[1] for event in state["events"] if event[0] == "readiness")
        self.assertEqual(readiness["service_id"], "srv-reconciled")
        self.assertEqual(readiness["expected_bot_id"], "123456789012345678")

    async def test_render_recovery_rejects_mismatched_request_fingerprint_before_reconcile(self):
        state = {"events": [], "notifications": []}
        order = self.make_order()
        root = "generated_projects/order_2001_abcdef"
        branch = "generated-projects/order_2001_abcdef"
        recovered_files = {"main.py": "print('recovered')"}
        manifest = __import__("github_atomic_publish").build_github_file_manifest(
            root, recovered_files
        )
        order.project_repo_path = root
        order.project_branch = branch
        order.render_service_name = "grox-order-2001-abcdef"
        render_identity = {
            "service_name": "grox-order-2001-abcdef",
            "repository": "owner/projects",
            "branch": branch,
            "root_dir": root,
            "project_commit_sha": "a" * 40,
            "service_type": "web_service",
            "runtime": "python",
            "plan": "free",
            "region": "frankfurt",
            "health_check_path": "/",
        }
        function = load_build_function(
            state,
            github_operation_state="CONFIRMED",
            github_operation_result={
                "commit": "a" * 40,
                "tree": "b" * 40,
                "files": 1,
                "branch": branch,
                "branch_created": False,
            },
            github_operation_identity={"file_manifest": manifest},
            recovered_project_files=recovered_files,
            render_operation_state="OUTCOME_UNKNOWN",
            render_operation_identity=render_identity,
            render_operation_request_fingerprint="sha256:" + "0" * 64,
        )

        with self.assertRaisesRegex(
            ProviderOperationRecoveryRequired, "request fingerprint"
        ):
            await function(order, FakeThread())

        names = [event[0] for event in state["events"]]
        self.assertNotIn("reconcile_render", names)
        self.assertNotIn("deploy", names)
        self.assertNotIn("readiness", names)

    async def test_retry_reuses_persisted_project_identity(self):
        state = {"events": [], "notifications": []}
        function = load_build_function(state)
        order = self.make_order()
        order.project_repo_path = "generated_projects/order_2001_abcdef"
        order.project_branch = "generated-projects/order_2001_abcdef"
        order.render_service_name = "grox-order-2001-abcdef"

        result = await function(order, FakeThread())

        self.assertTrue(result)
        first_save = next(event for event in state["events"] if event[0] == "save")
        self.assertEqual(first_save[1:4], (
            "generated_projects/order_2001_abcdef",
            "generated-projects/order_2001_abcdef",
            "grox-order-2001-abcdef",
        ))

    async def test_neon_failure_after_render_preserves_token_and_skips_readiness(self):
        state = {"events": [], "notifications": []}
        function = load_build_function(state, persist_error_on_call=7)

        with self.assertRaisesRegex(RuntimeError, "Neon persistence unavailable"):
            await function(self.make_order(), FakeThread())

        names = [event[0] for event in state["events"]]
        self.assertIn("deploy", names)
        self.assertNotIn("readiness", names)
        self.assertNotIn("release_token", names)
        self.assertEqual(names.count("save"), 7)

    async def test_neon_failure_persisting_sandbox_pending_keeps_token_and_skips_render(self):
        state = {"events": [], "notifications": []}
        function = load_build_function(state, persist_error_on_call=3)

        with self.assertRaisesRegex(RuntimeError, "Neon persistence unavailable"):
            await function(self.make_order(), FakeThread())

        names = [event[0] for event in state["events"]]
        self.assertEqual(names.count("save"), 3)
        self.assertNotIn("sandbox", names)
        self.assertNotIn("deploy", names)
        self.assertNotIn("release_token", names)
        self.assertNotIn("readiness", names)

    async def test_ambiguous_render_create_failure_retains_token_reservation(self):
        state = {"events": [], "notifications": []}
        function = load_build_function(
            state, render_error=FakeCreationError("timeout", creation_uncertain=True)
        )

        from provider_operation_runtime import ProviderOperationOutcomeUnknown
        with self.assertRaises(ProviderOperationOutcomeUnknown):
            await function(self.make_order(), FakeThread())

        names = [event[0] for event in state["events"]]
        self.assertNotIn("release_token", names)
        self.assertEqual(state["render_operation_state"], "OUTCOME_UNKNOWN")

    async def test_operation_observation_ownership_loss_suppresses_failure_notification(self):
        state = {"events": [], "notifications": []}
        function = load_build_function(
            state,
            publish_error=RuntimeError("ambiguous GitHub response"),
            release_error=OrderLeaseOwnershipLost("successor owns the order"),
        )

        with self.assertRaises(OrderLeaseOwnershipLost):
            await function(self.make_order(), FakeThread())

        self.assertIn("observe_provider_operation", [event[0] for event in state["events"]])
        self.assertNotIn("release_token", [event[0] for event in state["events"]])
        self.assertFalse(any(
            "GitHub не підтвердив результат публікації" in message
            or "Не вдалося безпечно підтвердити дозвіл" in message
            for message in state["notifications"]
        ))

    async def test_unknown_render_operation_reconciles_exact_service_before_readiness(self):
        state = {"events": [], "notifications": []}
        function = load_build_function(
            state,
            render_operation_state="OUTCOME_UNKNOWN",
            render_reconcile_result={
                "id": "srv-recovered-test",
                "url": "https://recovered.example",
                "name": "grox-order-2001-abcdef",
            },
        )

        result = await function(self.make_order(), FakeThread())

        self.assertTrue(result)
        names = [event[0] for event in state["events"]]
        self.assertIn("reconcile_render", names)
        self.assertIn("observe_provider_operation", names)
        self.assertNotIn("deploy", names)
        self.assertNotIn("authorize_provider_operation", names[-5:])
        self.assertEqual(state["render_operation_state"], "CONFIRMED")
        self.assertEqual(state["events"][-1][1]["service_id"] if state["events"][-1][0] == "readiness" else None, "srv-recovered-test")

    async def test_negative_render_reconciliation_blocks_second_create(self):
        state = {"events": [], "notifications": []}
        function = load_build_function(
            state,
            render_operation_state="SUBMISSION_POSSIBLE",
            render_reconcile_result=None,
        )

        from provider_operation_runtime import ProviderOperationRecoveryRequired
        with self.assertRaises(ProviderOperationRecoveryRequired):
            await function(self.make_order(), FakeThread())

        names = [event[0] for event in state["events"]]
        self.assertIn("reconcile_render", names)
        self.assertNotIn("deploy", names)
        self.assertNotIn("release_token", names)
        self.assertEqual(state["render_operation_state"], "SUBMISSION_POSSIBLE")

    async def test_definitive_render_create_failure_releases_token_reservation(self):
        state = {"events": [], "notifications": []}
        function = load_build_function(
            state, render_error=FakeCreationError("rejected", creation_uncertain=False)
        )

        from provider_operation_runtime import ProviderOperationRejectedNoEffect
        with self.assertRaises(ProviderOperationRejectedNoEffect):
            await function(self.make_order(), FakeThread())

        names = [event[0] for event in state["events"]]
        self.assertIn("release_token", names)
        self.assertEqual(state["render_operation_state"], "REJECTED_NO_EFFECT")


if __name__ == "__main__":
    unittest.main()
