import ast
from pathlib import Path
import unittest


class RenderReconciliationStartupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        source_path = Path(__file__).resolve().parents[1] / "main.py"
        cls.source = source_path.read_text(encoding="utf-8")
        cls.tree = ast.parse(cls.source)

    def function_source(self, name):
        node = next(
            item for item in self.tree.body
            if isinstance(item, ast.AsyncFunctionDef) and item.name == name
        )
        return ast.get_source_segment(self.source, node)

    def test_reconciliation_is_read_only_against_render(self):
        body = self.function_source("reconcile_render_creation_intents")
        self.assertIn('session.get(', body)
        self.assertNotIn('session.post(', body)
        self.assertNotIn('session.delete(', body)
        self.assertIn('find_matching_render_service(', body)

    def test_pending_order_scan_uses_keyset_pagination_without_starvation(self):
        body = self.function_source("reconcile_render_creation_intents")
        self.assertIn("for pending_page in range(100):", body)
        self.assertIn("WHERE order_id > $1", body)
        self.assertIn("last_order_id = batch[-1][\"order_id\"]", body)
        self.assertIn("LIMIT 100", body)
        self.assertIn("no orders changed.", body)

    def test_reconciliation_searches_every_paginated_render_owner(self):
        body = self.function_source("reconcile_render_creation_intents")
        self.assertIn('for owner_page_number in range(20):', body)
        self.assertIn('owner_params["cursor"] = owner_cursor', body)
        self.assertIn('last_owner.get("cursor")', body)
        self.assertIn("for owner_record in owners:", body)
        self.assertIn("owner_ids.append(owner_id)", body)
        self.assertIn("for owner_id in owner_ids:", body)
        self.assertNotIn("first_owner = owners[0]", body)

    def test_reconciliation_follows_render_cursor_pagination(self):
        body = self.function_source("reconcile_render_creation_intents")
        self.assertIn('for page_number in range(20):', body)
        self.assertIn('params["cursor"] = cursor', body)
        self.assertIn('last_item.get("cursor")', body)
        self.assertIn('next_cursor == cursor', body)
        self.assertIn('no orders changed.', body)

    def test_reconciliation_requires_all_persisted_project_identity_fields(self):
        body = self.function_source("reconcile_render_creation_intents")
        for field in ("render_service_name", "project_branch", "project_repo_path"):
            self.assertIn(field, body)
        self.assertIn("payload->>'render_creation_state' IN ('REQUESTED', 'UNCERTAIN')", body)
        self.assertIn("payload->>'render_service_name' = $4", body)
        self.assertIn("payload->>'project_branch' = $5", body)
        self.assertIn("payload->>'project_repo_path' = $6", body)
        self.assertIn("project_branch,\n                    root_dir,", body)

    def test_reconciliation_never_marks_order_completed(self):
        body = self.function_source("reconcile_render_creation_intents")
        self.assertNotIn("SET status", body)
        self.assertIn("Order status was not changed.", body)

    def test_database_initialization_invokes_time_bounded_reconciliation(self):
        body = self.function_source("initialize_database")
        self.assertIn("await asyncio.wait_for(", body)
        self.assertIn("reconcile_render_creation_intents(),", body)
        self.assertIn("timeout=45,", body)
        self.assertIn("except asyncio.TimeoutError:", body)
        self.assertIn("Grox startup continues", body)


    def test_completion_message_distinguishes_readiness_from_functional_qa(self):
        node = next(
            item for item in self.tree.body
            if isinstance(item, ast.FunctionDef) and item.name == "completed_message"
        )
        body = ast.get_source_segment(self.source, node)
        self.assertIn("Render підтвердив статус live", body)
        self.assertIn("підключення Discord Gateway", body)
        self.assertIn("не повний тест усіх команд", body)
        self.assertIn("Перевір команди бота вручну", body)

    def test_order_tracks_render_creation_intent(self):
        order = next(
            node for node in self.tree.body
            if isinstance(node, ast.ClassDef) and node.name == "Order"
        )
        fields = {
            target.id
            for node in order.body
            if isinstance(node, ast.AnnAssign)
            for target in [node.target]
            if isinstance(target, ast.Name)
        }
        self.assertIn("render_service_name", fields)
        self.assertIn("render_creation_state", fields)
        self.assertIn("github_publish_state", fields)
        self.assertIn("github_commit_sha", fields)
        self.assertIn("workflow_stage", fields)
        self.assertIn("thread_creation_state", fields)

    def test_github_publish_intent_is_saved_before_external_publish(self):
        body = self.function_source("build_and_deploy_software_bot")
        intent_pos = body.index('order.github_publish_state = "REQUESTED"')
        first_save_pos = body.index('await save_order_stage(order, "github_publish_requested")', intent_pos)
        publish_pos = body.index("publish_files_atomically(", intent_pos)
        self.assertLess(intent_pos, first_save_pos)
        self.assertLess(first_save_pos, publish_pos)
        self.assertIn('order.github_publish_state = "PUBLISHED"', body)
        self.assertIn('order.github_publish_state = "UNCERTAIN"', body)

    def test_github_commit_sha_is_saved_before_render_creation(self):
        body = self.function_source("build_and_deploy_software_bot")
        sha_pos = body.index("order.github_commit_sha = publish_result.get")
        render_pos = body.index('order.render_creation_state = "REQUESTED"')
        self.assertLess(sha_pos, render_pos)
        self.assertIn('re.fullmatch(r"[0-9a-f]{40}", order.github_commit_sha)', body)
        self.assertIn('raise RuntimeError("GitHub publish returned an invalid commit SHA; refusing Render creation.")', body)
        invalid_sha_pos = body.index("order.github_publish_state = \"UNCERTAIN\"", body.index("order.github_commit_sha = publish_result.get"))
        release_pos = body.index("await release_generated_discord_token(", invalid_sha_pos)
        self.assertLess(invalid_sha_pos, release_pos)

    def test_render_intent_is_persisted_before_non_idempotent_create(self):
        body = self.function_source("build_and_deploy_software_bot")
        intent_pos = body.index('order.render_creation_state = "REQUESTED"')
        save_pos = body.index('await save_order_stage(order, "render_create_requested")', intent_pos)
        post_pos = body.index("await deploy_project_to_render(", intent_pos)
        self.assertLess(intent_pos, save_pos)
        self.assertLess(save_pos, post_pos)

    def test_thread_creation_reuses_existing_message_thread_before_create(self):
        body = self.function_source("create_order_thread_with_retry")
        fetch_pos = body.index("await bot.fetch_channel(message.id)")
        create_pos = body.index("await message.create_thread(")
        self.assertLess(fetch_pos, create_pos)
        self.assertIn("except discord.NotFound", body)
        self.assertIn("existing_thread.id != message.id", body)
        self.assertIn("existing_thread.parent_id != message.channel.id", body)
        self.assertIn("existing_thread.name != expected_name", body)
        self.assertIn("return existing_thread", body)

    def test_thread_creation_intent_is_saved_before_discord_api_call(self):
        body = self.function_source("process_order")
        intent_pos = body.index('order.thread_creation_state = "REQUESTED"')
        save_pos = body.index('await save_order_stage(order, "thread_creation_requested")', intent_pos)
        create_pos = body.index("create_order_thread_with_retry(message, order)", intent_pos)
        self.assertLess(intent_pos, save_pos)
        self.assertLess(save_pos, create_pos)
        self.assertIn('order.thread_creation_state = "CREATED"', body)
        self.assertIn('order.thread_creation_state = "UNCERTAIN"', body)
        self.assertIn('order.thread_creation_state = "FAILED"', body)

    def test_workflow_stage_checkpoint_helper_persists_order_snapshot(self):
        helper = self.function_source("save_order_stage")
        self.assertIn("order.workflow_stage = stage", helper)
        self.assertIn("await save_order(order)", helper)
        self.assertIn("len(stage) > 80", helper)

    def test_process_order_persists_stages_before_waiting_and_execution(self):
        body = self.function_source("process_order")
        self.assertIn('await save_order_stage(order, "thread_created")', body)
        self.assertIn('await save_order_stage(order, current_stage)', body)
        self.assertIn('current_stage = "wait_initial_task"', body)
        self.assertIn('current_stage = "discover_requirements"', body)
        self.assertIn('await save_order_stage(order, "requirements_finalized")', body)
        self.assertIn('await save_order_stage(order, "execution_started")', body)

    def test_builder_persists_generation_and_deployment_stages(self):
        body = self.function_source("build_and_deploy_software_bot")
        for stage in (
            "generating_bot_project",
            "bot_project_generated",
            "github_publish_requested",
            "github_published",
            "render_create_requested",
            "render_service_created",
            "render_readiness_check",
            "deployment_ready",
        ):
            self.assertIn(f'"{stage}"', body)

    def test_ambiguous_render_outcome_is_persisted_as_uncertain(self):
        body = self.function_source("build_and_deploy_software_bot")
        self.assertIn('"UNCERTAIN" if error.creation_uncertain else "FAILED"', body)
        self.assertIn('order.render_creation_state = "UNCERTAIN"', body)
        self.assertIn('order.render_creation_state = "CREATED"', body)


if __name__ == "__main__":
    unittest.main()
