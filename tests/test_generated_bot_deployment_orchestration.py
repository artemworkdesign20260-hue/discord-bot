import ast
from pathlib import Path
from types import SimpleNamespace
import unittest


class AsyncLock:
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class FakeThread:
    async def send(self, message):
        return None


class FakeSession:
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class FakeAiohttp:
    class ClientTimeout:
        def __init__(self, total=None, connect=None, sock_read=None):
            self.total = total
            self.connect = connect
            self.sock_read = sock_read

    def ClientSession(self, timeout=None):
        return FakeSession()


class FakeCreationError(Exception):
    def __init__(self, message, creation_uncertain=False):
        super().__init__(message)
        self.creation_uncertain = creation_uncertain


def load_build_function(state, *, readiness=True, publish_error=None,
                        render_error=None, persist_error_on_call=None, notify_cancel=False,
                        generated_groq_key=None, request_token_value=("separate-discord-token", "123456789012345678"),
                        bot2=False, sandbox_result=None, database_required=False):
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
        if "Створюю окремий Render-сервіс..." in message:
            state["events"].append(("notify_render_start",))
            if notify_cancel:
                raise __import__("asyncio").CancelledError()
        state.setdefault("progress_at_save", []).append(
            list(state.get("snapshots", []))
        )

    async def retry_send(target, message):
        state["notifications"].append(message)

    async def save_order(order):
        state["save_calls"] = state.get("save_calls", 0) + 1
        state.setdefault("progress_messages_at_save", []).append(
            list(state["notifications"])
        )
        state.setdefault("snapshots", []).append({
            "project_repo_path": order.project_repo_path,
            "project_branch": order.project_branch,
            "project_commit_sha": order.project_commit_sha,
            "error_stage": order.error_stage,
        })
        state["events"].append(("save", order.project_repo_path,
                                order.render_service_name,
                                order.render_service_id))
        if state["save_calls"] == persist_error_on_call:
            raise RuntimeError("Neon persistence unavailable")

    async def generate(_task):
        state["events"].append(("generate",))
        return {"main.py": "print('bot')", "requirements.txt": "discord.py\n"}

    async def reserve(_order_id, _token, _bot_id):
        state["events"].append(("reserve_token",))
        return True, "fingerprint"

    async def request_token(_order, _thread):
        state["events"].append(("request_token",))
        return request_token_value

    async def release(_order_id, _token):
        state["events"].append(("release_token",))

    async def publish(*args, **kwargs):
        state["events"].append(("publish",))
        if publish_error:
            raise publish_error
        return {"files": 2, "commit": "a" * 40}

    async def sandbox(*args, **kwargs):
        state["events"].append(("sandbox", args, kwargs))
        return sandbox_result or {"success": True, "run_id": 321}

    async def deploy(*args, **kwargs):
        state["render_env"] = kwargs.get("extra_env", {})
        state["events"].append(("deploy",))
        if render_error:
            raise render_error
        return {"id": "srv-generated-test", "url": "https://generated.example"}

    async def trigger_commit(service_id, commit_sha):
        state["events"].append(("trigger_commit", service_id, commit_sha))
        return {"status": "created", "commit": {"id": commit_sha}}

    async def wait_ready(*args, **kwargs):
        state["events"].append(("readiness", kwargs))
        return readiness

    async def persist_readiness_retry(order):
        order.status = "DEPLOYMENT_RECOVERED"
        order.error_type = "RenderReadinessFailed"
        order.error_stage = "render_readiness"
        await save_order(order)
        state["events"].append(("schedule_retry",))

    namespace = {
        "uuid": __import__("uuid"),
        "os": __import__("os"),
        "aiohttp": FakeAiohttp(),
        "GITHUB_TOKEN": "test-github-token",
        "GITHUB_REPO": "owner/projects",
        "GITHUB_BRANCH": "main",
        "GROX_PROJECTS_BRANCH": "generated-projects",
        "GITHUB_API_URL": "https://api.github.com",
        "re": __import__("re"),
        "GITHUB_WRITE_LOCK": AsyncLock(),
        "RENDER_API_KEY": "test-render-key",
        "GROX_OWNER_ID": 999,
        "bot": SimpleNamespace(user=SimpleNamespace(id=888)),
        "BOT2_DATABASE_URL": None,
        "BOT2_MIN_GUILD_MEMBERS": 500,
        "DISCORD_TOKEN": "grox-token",
        "GROX_BUILDER_GROQ_API_KEY": generated_groq_key,
        "RenderServiceCreationError": FakeCreationError,
        "GitHubPublicationOutcomeUncertain": __import__("github_atomic_publish").GitHubPublicationOutcomeUncertain,
        "notify_order_progress": notify,
        "retry_discord_request": retry_send,
        "save_order": save_order,
        "persist_render_readiness_retry": persist_readiness_retry,
        "generate_software_project": generate,
        "request_generated_discord_token": request_token,
        "reserve_generated_discord_token": reserve,
        "release_generated_discord_token": release,
        "publish_files_atomically": publish,
        "run_generated_project_self_test": sandbox,
        "deploy_project_to_render": deploy,
        "trigger_render_commit_deploy": trigger_commit,
        "wait_for_generated_service_ready": wait_ready,
        "requires_groq_api_key": lambda _files: False,
        "requires_database_url": lambda _files: database_required,
        "validate_github_repo": lambda _repo: "owner/projects",
        "generated_project_branch": lambda _root, _prefix: "generated-projects/order_test",
        "is_bot2_project": lambda _task: bot2,
        "detect_bot_platform": lambda _task: "Discord",
        "validate_bot2_storage": lambda *_args: None,
        "infer_invite_permissions": lambda _files: 68608,
    }
    exec(compile(module, str(source_path), "exec"), namespace)
    return namespace["build_and_deploy_software_bot"]


class GeneratedBotDeploymentOrchestrationTests(unittest.IsolatedAsyncioTestCase):
    def make_order(self):
        return SimpleNamespace(
            order_id=2001,
            client_id=999,
            task="Create a Discord bot with /ping",
            project_repo_path=None,
            project_branch=None,
            project_commit_sha=None,
            render_service_name=None,
            render_service_id=None,
            deployment_url=None,
            error_type=None,
            error_stage=None,
        )

    async def run_build(self, **kwargs):
        state = {"events": [], "notifications": []}
        function = load_build_function(state, **kwargs)
        result = await function(self.make_order(), FakeThread())
        return result, state

    async def test_happy_path_orders_generation_publish_persist_deploy_and_readiness(self):
        result, state = await self.run_build()

        self.assertTrue(result)
        names = [event[0] for event in state["events"]]
        self.assertEqual(
            names,
            [
                "generate", "request_token", "reserve_token", "save", "publish",
                "save", "save", "sandbox", "save", "notify_render_start",
                "save", "deploy", "save", "trigger_commit", "readiness",
            ],
        )
        self.assertEqual(state["events"][-1][1]["require_discord_ready"], True)
        self.assertEqual(state["events"][-1][1]["expected_commit_sha"], "a" * 40)
        self.assertEqual(state["events"][-2][2], "a" * 40)
        self.assertEqual(state["render_env"]["DISCORD_TOKEN"], "separate-discord-token")
        self.assertNotIn("DISCORD_TOKEN", state["events"][0])
        self.assertNotIn("separate-discord-token", repr(state["events"]))

    async def test_render_progress_notification_precedes_identity_checkpoint(self):
        result, state = await self.run_build()

        self.assertTrue(result)
        names = [event[0] for event in state["events"]]
        notify_index = names.index("notify_render_start")
        render_checkpoint_index = next(
            index for index, event in enumerate(state["events"])
            if event[0] == "save" and event[2] is not None
        )
        self.assertLess(notify_index, render_checkpoint_index)
        self.assertLess(render_checkpoint_index, names.index("deploy"))

    async def test_cancellation_during_render_progress_notification_does_not_checkpoint_uncreated_service(self):
        state = {"events": [], "notifications": []}
        function = load_build_function(state, notify_cancel=True)
        order = self.make_order()

        with self.assertRaises(__import__("asyncio").CancelledError):
            await function(order, FakeThread())

        self.assertIsNone(order.render_service_name)
        self.assertFalse(any(
            event[0] == "save" and event[2] is not None
            for event in state["events"]
        ))
        self.assertNotIn("deploy", [event[0] for event in state["events"]])

    async def test_bot2_sandbox_passes_before_render_deployment(self):
        result, state = await self.run_build(bot2=True)

        self.assertTrue(result)
        names = [event[0] for event in state["events"]]
        self.assertLess(names.index("sandbox"), names.index("deploy"))
        self.assertEqual(state["events"][names.index("sandbox")][1][6], "a" * 40)

    async def test_bot2_sandbox_failure_releases_token_and_blocks_render(self):
        state = {"events": [], "notifications": []}
        function = load_build_function(
            state, bot2=True, sandbox_result={"success": False, "conclusion": "failure"}
        )
        order = self.make_order()
        result = await function(order, FakeThread())

        self.assertFalse(result)
        self.assertEqual(order.status, "ERROR")
        self.assertEqual(order.error_stage, "sandbox_self_test")
        names = [event[0] for event in state["events"]]
        self.assertIn("sandbox", names)
        self.assertIn("release_token", names)
        self.assertNotIn("deploy", names)

    async def test_regular_discord_bot_sandbox_failure_blocks_render(self):
        state = {"events": [], "notifications": []}
        function = load_build_function(
            state, bot2=False, sandbox_result={"success": False, "conclusion": "failure"}
        )
        order = self.make_order()
        result = await function(order, FakeThread())

        self.assertFalse(result)
        self.assertEqual(order.status, "ERROR")
        self.assertEqual(order.error_stage, "sandbox_self_test")
        names = [event[0] for event in state["events"]]
        self.assertIn("sandbox", names)
        self.assertIn("release_token", names)
        self.assertNotIn("deploy", names)

    async def test_regular_bot_requiring_database_stops_before_token_or_publish(self):
        state = {"events": [], "notifications": []}
        function = load_build_function(state, database_required=True)
        result = await function(self.make_order(), FakeThread())
        self.assertFalse(result)
        self.assertEqual(state["events"], [("generate",)])
        self.assertTrue(any("DATABASE_URL" in message for message in state["notifications"]))

    async def test_missing_token_stops_before_reservation_publish_and_render(self):
        result, state = await self.run_build(request_token_value=None)

        self.assertFalse(result)
        names = [event[0] for event in state["events"]]
        self.assertEqual(names, ["generate", "request_token"])
        self.assertNotIn("deploy", names)
        self.assertNotIn("publish", names)
        self.assertNotIn("reserve_token", names)

    async def test_existing_publication_identity_blocks_replay_before_generation(self):
        state = {"events": [], "notifications": []}
        function = load_build_function(state)
        order = self.make_order()
        order.project_repo_path = "generated_projects/order_12_ab12cd"
        order.project_branch = "generated-projects/order_12_ab12cd"

        result = await function(order, FakeThread())

        self.assertFalse(result)
        self.assertEqual(order.error_type, "ExistingPublicationIdentity")
        self.assertEqual(
            order.error_stage, "publication_recovery_manual_review"
        )
        names = [event[0] for event in state["events"]]
        self.assertNotIn("generate", names)
        self.assertNotIn("request_token", names)
        self.assertNotIn("reserve_token", names)
        self.assertNotIn("publish", names)
        self.assertNotIn("sandbox", names)
        self.assertNotIn("deploy", names)

    async def test_github_publish_failure_never_creates_render_service(self):
        result, state = await self.run_build(
            publish_error=RuntimeError("GitHub unavailable")
        )

        self.assertFalse(result)
        names = [event[0] for event in state["events"]]
        self.assertNotIn("deploy", names)
        self.assertIn("release_token", names)

    async def test_neon_failure_after_github_commit_retains_token_reservation(self):
        state = {"events": [], "notifications": []}
        function = load_build_function(state, persist_error_on_call=2)
        order = self.make_order()

        with self.assertRaisesRegex(RuntimeError, "Neon persistence unavailable"):
            await function(order, FakeThread())

        names = [event[0] for event in state["events"]]
        self.assertIn("publish", names)
        self.assertEqual(names.count("save"), 2)
        self.assertNotIn("release_token", names)
        self.assertNotIn("sandbox", names)
        self.assertNotIn("deploy", names)
        self.assertEqual(order.project_commit_sha, "a" * 40)
        self.assertEqual(order.error_stage, "persist_project_identity")

    async def test_cancellation_during_github_publish_keeps_intent_checkpoint(self):
        state = {"events": [], "notifications": []}
        function = load_build_function(
            state,
            publish_error=__import__("asyncio").CancelledError(),
        )

        with self.assertRaises(__import__("asyncio").CancelledError):
            await function(self.make_order(), FakeThread())

        self.assertGreaterEqual(len(state["snapshots"]), 1)
        publish_notice = "📦 **Публікую перевірені файли в GitHub...**"
        self.assertIn(publish_notice, state["progress_messages_at_save"][0])
        checkpoint = state["snapshots"][0]
        self.assertTrue(checkpoint["project_repo_path"])
        self.assertTrue(checkpoint["project_branch"])
        self.assertIsNone(checkpoint["project_commit_sha"])
        self.assertEqual(checkpoint["error_stage"], "github_publish")
        names = [event[0] for event in state["events"]]
        self.assertLess(names.index("save"), names.index("publish"))
        self.assertNotIn("deploy", names)

    async def test_uncertain_github_publish_preserves_checkpoint_and_blocks_sandbox_and_render(self):
        state = {"events": [], "notifications": []}
        function = load_build_function(
            state,
            publish_error=__import__("github_atomic_publish").GitHubPublicationOutcomeUncertain(
                "GitHub ref update outcome is uncertain; branch needs inspection"
            ),
        )
        order = self.make_order()

        result = await function(order, FakeThread())

        self.assertFalse(result)
        self.assertTrue(order.project_repo_path)
        self.assertTrue(order.project_branch)
        self.assertIsNone(order.project_commit_sha)
        self.assertEqual(order.error_stage, "github_publish")
        names = [event[0] for event in state["events"]]
        self.assertIn("save", names)
        self.assertIn("publish", names)
        self.assertNotIn("release_token", names)
        self.assertNotIn("sandbox", names)
        self.assertNotIn("deploy", names)
        checkpoint = state["snapshots"][0]
        self.assertEqual(checkpoint["project_repo_path"], order.project_repo_path)
        self.assertEqual(checkpoint["project_branch"], order.project_branch)
        self.assertIsNone(checkpoint["project_commit_sha"])

    async def test_uncertain_github_publish_persists_exact_expected_commit_sha(self):
        state = {"events": [], "notifications": []}
        function = load_build_function(
            state,
            publish_error=__import__("github_atomic_publish").GitHubPublicationOutcomeUncertain(
                "GitHub ref update outcome is uncertain",
                expected_commit_sha="b" * 40,
                branch="generated-projects/order_4_ab12cd",
            ),
        )
        order = self.make_order()

        result = await function(order, FakeThread())

        self.assertFalse(result)
        self.assertEqual(order.project_commit_sha, "b" * 40)
        self.assertEqual(order.error_stage, "github_publish")
        self.assertEqual(state["save_calls"], 2)
        self.assertEqual(state["snapshots"][-1]["project_commit_sha"], "b" * 40)
        names = [event[0] for event in state["events"]]
        self.assertNotIn("release_token", names)
        self.assertNotIn("sandbox", names)
        self.assertNotIn("deploy", names)

    async def test_readiness_failure_is_not_reported_as_success(self):
        result, state = await self.run_build(readiness=False)

        self.assertFalse(result)
        names = [event[0] for event in state["events"]]
        self.assertIn("readiness", names)
        self.assertIn("save", names[names.index("readiness") + 1:])
        self.assertIn("schedule_retry", names)

    async def test_neon_failure_before_render_never_creates_service_and_releases_token(self):
        state = {"events": [], "notifications": []}
        function = load_build_function(state, persist_error_on_call=1)

        with self.assertRaisesRegex(RuntimeError, "Neon persistence unavailable"):
            await function(self.make_order(), FakeThread())

        names = [event[0] for event in state["events"]]
        self.assertNotIn("publish", names)
        self.assertNotIn("deploy", names)
        self.assertIn("release_token", names)
        self.assertNotIn("readiness", names)

    async def test_neon_failure_after_render_preserves_token_and_skips_readiness(self):
        state = {"events": [], "notifications": []}
        function = load_build_function(state, persist_error_on_call=6)

        with self.assertRaisesRegex(RuntimeError, "Neon persistence unavailable"):
            await function(self.make_order(), FakeThread())

        names = [event[0] for event in state["events"]]
        self.assertIn("deploy", names)
        self.assertNotIn("readiness", names)
        self.assertNotIn("release_token", names)
        self.assertEqual(names.count("save"), 6)

    async def test_ambiguous_render_create_failure_retains_token_reservation(self):
        state = {"events": [], "notifications": []}
        function = load_build_function(
            state, render_error=FakeCreationError("timeout", creation_uncertain=True)
        )

        with self.assertRaises(FakeCreationError):
            await function(self.make_order(), FakeThread())

        names = [event[0] for event in state["events"]]
        self.assertNotIn("release_token", names)

    async def test_ambiguous_render_create_failure_marks_order_for_recovery(self):
        state = {"events": [], "notifications": []}
        function = load_build_function(
            state, render_error=FakeCreationError("timeout", creation_uncertain=True)
        )
        order = self.make_order()

        with self.assertRaises(FakeCreationError):
            await function(order, FakeThread())

        self.assertEqual(order.status, "INTERRUPTED")
        self.assertEqual(order.error_stage, "render_create")
        self.assertEqual(order.error_type, "FakeCreationError")
        self.assertIsNotNone(order.render_service_name)
        self.assertNotIn("release_token", [event[0] for event in state["events"]])

    async def test_definitive_render_create_failure_releases_token_reservation(self):
        state = {"events": [], "notifications": []}
        function = load_build_function(
            state, render_error=FakeCreationError("rejected", creation_uncertain=False)
        )

        with self.assertRaises(FakeCreationError):
            await function(self.make_order(), object())

        names = [event[0] for event in state["events"]]
        self.assertIn("release_token", names)


if __name__ == "__main__":
    unittest.main()
