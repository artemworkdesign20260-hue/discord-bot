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
        def __init__(self, total=None):
            self.total = total

    def ClientSession(self, timeout=None):
        return FakeSession()


class FakeCreationError(Exception):
    def __init__(self, message, creation_uncertain=False):
        super().__init__(message)
        self.creation_uncertain = creation_uncertain


def load_build_function(state, *, readiness=True, generation_error=None, qa_error=None, publish_error=None,
                        render_error=None, persist_error_on_call=None, qa_verifier=None,
                        generated_groq_key=None, request_token_value=("separate-discord-token", "123456789012345678")):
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
                                order.render_service_name,
                                order.render_service_id))
        if state["save_calls"] == persist_error_on_call:
            raise RuntimeError("Neon persistence unavailable")

    async def generate(_task):
        state["events"].append(("generate",))
        if generation_error:
            raise generation_error
        return {"main.py": "print('bot')", "requirements.txt": "discord.py\n"}

    async def run_qa(files, *, platform):
        from isolated_generated_project_qa import artifact_sha256
        state["events"].append(("isolated_qa", platform))
        if qa_error:
            raise qa_error
        return {
            "status": "PASSED",
            "job_id": "qa-job-test",
            "qa_profile": "discord-offline-v1",
            "artifact_sha256": artifact_sha256(files),
            "worker_isolation_confirmed": True,
            "checks_passed": True,
            "health_check_passed": True,
            "cleanup_succeeded": True,
        }

    from isolated_generated_project_qa import verify_isolated_qa_result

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
        return {"files": 2}

    async def deploy(*args, **kwargs):
        state["render_env"] = kwargs.get("extra_env", {})
        state["events"].append(("deploy",))
        if render_error:
            raise render_error
        return {"id": "srv-generated-test", "url": "https://generated.example"}

    async def wait_ready(*args, **kwargs):
        state["events"].append(("readiness", kwargs))
        return readiness

    namespace = {
        "uuid": __import__("uuid"),
        "os": __import__("os"),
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
        "save_order": save_order,
        "generate_software_project": generate,
        "run_isolated_generated_project_qa": run_qa,
        "verify_isolated_qa_result": qa_verifier if qa_verifier is not None else (lambda _files, _result: None),
        "request_generated_discord_token": request_token,
        "reserve_generated_discord_token": reserve,
        "release_generated_discord_token": release,
        "publish_files_atomically": publish,
        "deploy_project_to_render": deploy,
        "wait_for_generated_service_ready": wait_ready,
        "requires_groq_api_key": lambda _files: False,
        "validate_github_repo": lambda _repo: "owner/projects",
        "generated_project_branch": lambda _root, _prefix: "generated-projects/order_test",
        "is_bot2_project": lambda _task: False,
        "detect_bot_platform": lambda _task: "Discord",
        "validate_bot2_storage": lambda *_args: None,
        "infer_invite_permissions": lambda _files: 68608,
    }
    exec(compile(module, str(source_path), "exec"), namespace)
    return namespace["build_and_deploy_software_bot"]


class GeneratedBotDeploymentOrchestrationTests(unittest.IsolatedAsyncioTestCase):
    def test_generated_project_publication_has_one_generation_gate(self):
        root = Path(__file__).resolve().parents[1]
        source_files = list(root.glob("*.py"))
        publication_calls = []
        for path in source_files:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if (isinstance(node, ast.Call)
                        and isinstance(node.func, ast.Name)
                        and node.func.id == "publish_files_atomically"):
                    publication_calls.append((path.name, node.lineno))

        self.assertEqual(len(publication_calls), 1)
        self.assertEqual(publication_calls[0][0], "main.py")

        main_tree = ast.parse(
            (root / "main.py").read_text(encoding="utf-8"), filename="main.py"
        )
        build = next(
            node for node in main_tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "build_and_deploy_software_bot"
        )
        calls = [
            node for node in ast.walk(build)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            and node.func.id in {"generate_software_project", "publish_files_atomically"}
        ]
        generate_lines = [node.lineno for node in calls
                          if node.func.id == "generate_software_project"]
        publish_lines = [node.lineno for node in calls
                         if node.func.id == "publish_files_atomically"]
        self.assertEqual(len(generate_lines), 1)
        self.assertEqual(len(publish_lines), 1)
        self.assertLess(generate_lines[0], publish_lines[0])

    def make_order(self):
        return SimpleNamespace(
            order_id=2001,
            client_id=999,
            task="Create a Discord bot with /ping",
            project_repo_path=None,
            project_branch=None,
            render_service_name=None,
            render_service_id=None,
            deployment_url=None,
            error_type=None,
            error_stage=None,
        )

    async def run_build(self, **kwargs):
        state = {"events": [], "notifications": []}
        # Downstream orchestration tests model a separately authenticated QA
        # adapter. The production verifier remains fail-closed and is exercised
        # explicitly by test_unauthenticated_qa_result_stops_before_publication.
        kwargs.setdefault("qa_verifier", lambda _files, _result: None)
        function = load_build_function(state, **kwargs)
        result = await function(self.make_order(), FakeThread())
        return result, state

    async def test_happy_path_orders_generation_publish_persist_deploy_and_readiness(self):
        result, state = await self.run_build()

        self.assertTrue(result)
        names = [event[0] for event in state["events"]]
        self.assertEqual(
            names,
            ["generate", "isolated_qa", "request_token", "reserve_token", "publish", "save", "deploy", "save", "readiness"],
        )
        self.assertEqual(state["events"][-1][1]["require_discord_ready"], True)
        self.assertEqual(state["render_env"]["DISCORD_TOKEN"], "separate-discord-token")
        self.assertNotIn("DISCORD_TOKEN", state["events"][0])
        self.assertNotIn("separate-discord-token", repr(state["events"]))

    async def test_generation_or_review_failure_stops_before_token_or_publication(self):
        state = {"events": [], "notifications": []}
        function = load_build_function(
            state, generation_error=RuntimeError("independent review rejected project")
        )

        with self.assertRaisesRegex(RuntimeError, "independent review rejected"):
            await function(self.make_order(), FakeThread())

        names = [event[0] for event in state["events"]]
        self.assertEqual(names, ["generate"])
        self.assertNotIn("request_token", names)
        self.assertNotIn("reserve_token", names)
        self.assertNotIn("publish", names)
        self.assertNotIn("deploy", names)

    async def test_unauthenticated_qa_result_stops_before_publication(self):
        from isolated_generated_project_qa import verify_isolated_qa_result

        state = {"events": [], "notifications": []}
        function = load_build_function(state, qa_verifier=verify_isolated_qa_result)

        result = await function(self.make_order(), FakeThread())

        self.assertFalse(result)
        names = [event[0] for event in state["events"]]
        self.assertEqual(names, ["generate", "isolated_qa"])
        self.assertNotIn("request_token", names)
        self.assertNotIn("reserve_token", names)
        self.assertNotIn("publish", names)
        self.assertNotIn("deploy", names)

    async def test_isolated_qa_failure_stops_before_token_publication_and_render(self):
        state = {"events": [], "notifications": []}
        function = load_build_function(
            state,
            qa_error=RuntimeError("isolated runner unavailable"),
        )
        result = await function(self.make_order(), FakeThread())
        self.assertFalse(result)
        names = [event[0] for event in state["events"]]
        self.assertEqual(names, ["generate", "isolated_qa"])
        self.assertNotIn("request_token", names)
        self.assertNotIn("reserve_token", names)
        self.assertNotIn("publish", names)
        self.assertNotIn("deploy", names)

    async def test_missing_token_stops_before_reservation_publish_and_render(self):
        result, state = await self.run_build(request_token_value=None)

        self.assertFalse(result)
        names = [event[0] for event in state["events"]]
        self.assertEqual(names, ["generate", "isolated_qa", "request_token"])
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
        self.assertIn("release_token", names)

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
        self.assertIn("publish", names)
        self.assertNotIn("deploy", names)
        self.assertIn("release_token", names)
        self.assertNotIn("readiness", names)

    async def test_neon_failure_after_render_preserves_token_and_skips_readiness(self):
        state = {"events": [], "notifications": []}
        function = load_build_function(state, persist_error_on_call=2)

        with self.assertRaisesRegex(RuntimeError, "Neon persistence unavailable"):
            await function(self.make_order(), FakeThread())

        names = [event[0] for event in state["events"]]
        self.assertIn("deploy", names)
        self.assertNotIn("readiness", names)
        self.assertNotIn("release_token", names)
        self.assertEqual(names.count("save"), 2)

    async def test_ambiguous_render_create_failure_retains_token_reservation(self):
        state = {"events": [], "notifications": []}
        function = load_build_function(
            state, render_error=FakeCreationError("timeout", creation_uncertain=True)
        )

        with self.assertRaises(FakeCreationError):
            await function(self.make_order(), FakeThread())

        names = [event[0] for event in state["events"]]
        self.assertNotIn("release_token", names)

    async def test_definitive_render_create_failure_releases_token_reservation(self):
        state = {"events": [], "notifications": []}
        function = load_build_function(
            state, render_error=FakeCreationError("rejected", creation_uncertain=False)
        )

        with self.assertRaises(FakeCreationError):
            await function(self.make_order(), FakeThread())

        names = [event[0] for event in state["events"]]
        self.assertIn("release_token", names)


if __name__ == "__main__":
    unittest.main()
