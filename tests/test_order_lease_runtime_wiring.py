import ast
from pathlib import Path
import unittest


SOURCE = Path(__file__).resolve().parents[1] / "main.py"


class DiscordOrderLeaseRuntimeWiringTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = SOURCE.read_text(encoding="utf-8")
        cls.tree = ast.parse(cls.source)
        cls.functions = {
            node.name: node
            for node in cls.tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }

    def test_process_order_persists_initial_intake_snapshot_before_discovery(self):
        node = self.functions["process_order"]
        calls = [
            child for child in ast.walk(node)
            if isinstance(child, ast.Call)
        ]
        names = {
            child.func.id if isinstance(child.func, ast.Name)
            else child.func.attr if isinstance(child.func, ast.Attribute)
            else None
            for child in calls
        }
        self.assertIn("new_intake_state", names)
        self.assertIn("record_client_message", names)
        self.assertIn("validate_intake_state", names)
        source = ast.get_source_segment(self.source, node)
        self.assertLess(
            source.index("order.intake_state = new_intake_state(message.id)"),
            source.index("await order_writer.save(order)", source.index("order.intake_state = new_intake_state(message.id)")),
        )
        accepted_at = source.index("order.intake_state, intake_result = record_client_message(")
        persisted_at = source.index("await order_writer.save(order)", accepted_at)
        discovery_at = source.index("final_task = await discover_requirements(")
        self.assertLess(accepted_at, persisted_at)
        self.assertLess(persisted_at, discovery_at)

    def test_process_order_registers_listener_before_initial_history_recovery(self):
        node = self.functions["process_order"]
        calls = [
            child for child in ast.walk(node)
            if isinstance(child, ast.Call)
        ]
        names = {
            child.func.id if isinstance(child.func, ast.Name)
            else child.func.attr if isinstance(child.func, ast.Attribute)
            else None
            for child in calls
        }
        self.assertIn("wait_for_next_client_message", names)
        source = ast.get_source_segment(self.source, node)
        lookup_at = source.index("intake_lookup = await wait_for_next_client_message(")
        self.assertLess(
            source.index("await retry_discord_request(thread.send", source.index("# GREETING")),
            lookup_at,
        )
        self.assertIn('after_message_id=order.intake_state["last_message_id"]', source)
        self.assertIn("expected_parent_channel_id=order.source_channel_id", source)
        self.assertIn('if intake_lookup.status == "unresolved":', source)
        self.assertIn('if intake_lookup.status == "timeout":', source)
        self.assertNotIn('await bot.wait_for(\n                "message"', source)

    def test_order_model_has_optional_legacy_compatible_intake_snapshot(self):
        order_class = next(
            node for node in self.tree.body
            if isinstance(node, ast.ClassDef) and node.name == "Order"
        )
        field = next(
            node for node in order_class.body
            if isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == "intake_state"
        )
        self.assertIsInstance(field.value, ast.Constant)
        self.assertIsNone(field.value.value)
        self.assertIsInstance(field.annotation, ast.BinOp)
        self.assertIsInstance(field.annotation.op, ast.BitOr)

    def test_startup_validates_exact_order_lease_column_schema(self):
        node = self.functions["initialize_database"]
        source = ast.get_source_segment(self.source, node)
        for required in (
            "lease_schema_valid",
            "data_type = 'uuid'",
            "data_type = 'bigint'",
            "data_type = 'timestamp with time zone'",
            "is_nullable = 'NO'",
            "column_default IS NOT NULL",
            "2026-12-21-active-order-leases.sql",
        ):
            with self.subTest(required=required):
                self.assertIn(required, source)

    def test_startup_requires_complete_provider_operation_ledger_schema(self):
        node = self.functions["initialize_database"]
        source = ast.get_source_segment(self.source, node)
        for required in (
            "has_order_reservation_unique_index",
            "2026-12-21-token-reservation-order-uniqueness.sql",
            "required_ledger_columns",
            "grox_order_operations",
            "grox_order_operation_attempts",
            "grox_order_operation_observations",
            "grox_order_operations_record_attempt",
            "grox_order_operations_immutable_update",
            "grox_order_operations_no_delete",
            "grox_order_operation_observations_no_update",
            "grox_order_operation_attempts_no_update",
            "2026-12-22-order-operation-ledger.sql",
            "UNIQUE (order_id, operation_key)",
            "grox_order_operations_state_attempt_consistency",
            "attempt_count = 0",
            "submission_possible_at IS NULL",
            "PLANNED-state",
            "tgenabled IN ('O', 'A')",
            "has_ledger_runtime_privileges",
            "has_table_privilege(current_user",
            "lacks the required provider-operation ledger ",
            "permissions. Re-run",
            "before deploying this runtime",
        ):
            with self.subTest(required=required):
                self.assertIn(required, source)

    def test_create_order_inserts_and_claims_lease_in_one_transaction(self):
        node = self.functions["create_order"]
        source = ast.get_source_segment(self.source, node)
        self.assertIn("async with connection.transaction():", source)
        insert_at = source.index("insert_order_if_new(")
        claim_at = source.index("OrderLeaseContext.claim_in_transaction(")
        self.assertLess(insert_at, claim_at)
        self.assertIn("order_id = await allocate_order_id(connection)", source)
        process_source = ast.get_source_segment(self.source, self.functions["process_order"])
        self.assertIn("order, lease_context = created_order", process_source)
        self.assertNotIn("OrderLeaseContext.claim(", process_source)

    def test_process_order_starts_heartbeat_for_transactionally_claimed_lease(self):
        node = self.functions["process_order"]
        calls = [
            child for child in ast.walk(node)
            if isinstance(child, ast.Call)
        ]
        call_names = {
            child.func.id if isinstance(child.func, ast.Name)
            else child.func.attr if isinstance(child.func, ast.Attribute)
            else None
            for child in calls
        }
        self.assertIn("create_order", call_names)
        self.assertIn("start_heartbeat", call_names)
        self.assertIn("save", call_names)
        self.assertIn("OrderLeaseWriter", call_names)
        self.assertNotIn("save_order", call_names)
        self.assertNotIn("claim", call_names)

    def test_thread_creation_preserves_ambiguous_provider_outcomes_for_resume(self):
        node = self.functions["process_order"]
        candidates = [
            child for child in ast.walk(node)
            if isinstance(child, ast.Try)
            and any(
                isinstance(call, ast.Call)
                and isinstance(call.func, ast.Name)
                and call.func.id == "create_or_recover_order_thread"
                for statement in child.body
                for call in ast.walk(statement)
            )
            and any(
                ast.unparse(handler.type) == "discord.Forbidden"
                for handler in child.handlers
                if handler.type is not None
            )
        ]
        self.assertEqual(len(candidates), 1)
        handlers = candidates[0].handlers
        handler_types = [
            ast.unparse(handler.type) if handler.type is not None else None
            for handler in handlers
        ]
        self.assertEqual(handler_types[:3], [
            "OrderLeaseOwnershipLost",
            "(ProviderOperationOutcomeUnknown, ProviderOperationRecoveryRequired)",
            "discord.Forbidden",
        ])

        ownership_source = ast.get_source_segment(self.source, handlers[0])
        self.assertIn("raise", ownership_source)
        self.assertNotIn("retry_discord_request", ownership_source)
        self.assertNotIn("order_writer.save", ownership_source)

        recovery_source = ast.get_source_segment(self.source, handlers[1])
        self.assertIn('order.status = "INTERRUPTED"', recovery_source)
        self.assertIn("await order_writer.save(order)", recovery_source)
        self.assertIn("return", recovery_source)
        self.assertNotIn('order.status = "ERROR"', recovery_source)
        self.assertNotIn("retry_discord_request", recovery_source)

    def test_process_order_uses_fenced_thread_creation_and_exact_recovery(self):
        node = self.functions["process_order"]
        calls = [
            child for child in ast.walk(node)
            if isinstance(child, ast.Call)
            and isinstance(child.func, ast.Name)
            and child.func.id == "create_or_recover_order_thread"
        ]
        self.assertEqual(len(calls), 1)
        keywords = {keyword.arg: keyword.value for keyword in calls[0].keywords}
        self.assertIn("order_writer", keywords)
        self.assertIsInstance(keywords["order_writer"], ast.Name)
        self.assertEqual(keywords["order_writer"].id, "order_writer")
        self.assertIn("create_thread", keywords)
        self.assertIsInstance(keywords["create_thread"], ast.Lambda)
        callback_calls = [
            child for child in ast.walk(keywords["create_thread"])
            if isinstance(child, ast.Call)
            and isinstance(child.func, ast.Name)
            and child.func.id == "create_order_thread_with_retry"
        ]
        self.assertEqual(len(callback_calls), 1)
        self.assertEqual(len(callback_calls[0].args), 2)
        self.assertIn("from discord_thread_recovery import (", self.source)
        self.assertIn("    create_or_recover_order_thread,", self.source)
        self.assertIn("    fetch_existing_order_thread,", self.source)

    def test_worker_helpers_receive_writer_and_do_not_bypass_it(self):
        for name in ("discover_requirements", "build_and_deploy_software_bot"):
            with self.subTest(function=name):
                node = self.functions[name]
                args = {arg.arg for arg in node.args.args}
                self.assertIn("order_writer", args)
                calls = [
                    child for child in ast.walk(node)
                    if isinstance(child, ast.Call)
                ]
                call_names = {
                    child.func.id if isinstance(child.func, ast.Name)
                    else child.func.attr if isinstance(child.func, ast.Attribute)
                    else None
                    for child in calls
                }
                self.assertIn("save", call_names)
                self.assertNotIn("save_order", call_names)

    def test_process_passes_writer_to_each_persisting_worker_helper(self):
        node = self.functions["process_order"]
        calls = [
            child for child in ast.walk(node)
            if isinstance(child, ast.Call)
            and isinstance(child.func, ast.Name)
            and child.func.id in {"discover_requirements", "build_and_deploy_software_bot"}
        ]
        self.assertEqual(len(calls), 2)
        for call in calls:
            self.assertTrue(any(
                isinstance(keyword.value, ast.Name)
                and keyword.arg == "order_writer"
                and keyword.value.id == "order_writer"
                for keyword in call.keywords
            ))

    def test_terminal_completion_stops_heartbeat_before_post_delivery_conversation(self):
        node = self.functions["process_order"]
        source = ast.get_source_segment(self.source, node)
        completed = source.index('order.status = "COMPLETED"')
        terminal_save = source.index("await order_writer.save(order)", completed)
        heartbeat_stop = source.index("await lease_context.stop_heartbeat()", terminal_save)
        follow_up = source.index("await post_delivery_conversation(", terminal_save)
        self.assertLess(completed, terminal_save)
        self.assertLess(terminal_save, heartbeat_stop)
        self.assertLess(heartbeat_stop, follow_up)

    def test_ownership_loss_skips_notifications_and_finally_writes(self):
        node = self.functions["process_order"]
        handlers = [
            child for child in ast.walk(node)
            if isinstance(child, ast.ExceptHandler)
            and isinstance(child.type, ast.Name)
            and child.type.id == "OrderLeaseOwnershipLost"
        ]
        # Nested lease-loss guards may be added around provider/token
        # operations; require the outer ownership handler, not a brittle total.
        self.assertGreaterEqual(len(handlers), 2)
        ownership_handler = next(
            handler for handler in handlers
            if "lease_ownership_lost = True" in ast.get_source_segment(self.source, handler)
        )
        handler_source = ast.get_source_segment(self.source, ownership_handler)
        self.assertIn("lease_ownership_lost = True", handler_source)
        self.assertNotIn("retry_discord_request", handler_source)
        self.assertNotIn("save_order", handler_source)

        finalizer = ast.get_source_segment(self.source, node)
        self.assertIn("not lease_ownership_lost", finalizer)
        self.assertIn("lease_context.lost", finalizer)

    def test_uncertain_finalization_has_dedicated_non_retry_handlers(self):
        expected = (
            "process_order",
            "resume_interrupted_intake",
            "resume_interrupted_deployment",
            "verify_recovered_render_orders",
        )
        for name in expected:
            with self.subTest(function=name):
                node = self.functions[name]
                handlers = [
                    child for child in ast.walk(node)
                    if isinstance(child, ast.ExceptHandler)
                    and isinstance(child.type, ast.Name)
                    and child.type.id == "OrderLeaseFinalizationUncertain"
                ]
                self.assertTrue(handlers)
                preparation_handlers = [
                    child for child in ast.walk(node)
                    if isinstance(child, ast.ExceptHandler)
                    and isinstance(child.type, ast.Name)
                    and child.type.id == "OrderLeaseFinalizationPreparationFailed"
                ]
                self.assertTrue(preparation_handlers)
                for handler in preparation_handlers:
                    source = ast.get_source_segment(self.source, handler)
                    self.assertNotIn("retry_discord_request", source)
                    self.assertNotIn("order_writer.save", source)
                generic_uncertainty_handlers = [
                    child for child in ast.walk(node)
                    if isinstance(child, ast.ExceptHandler)
                    and isinstance(child.type, ast.Name)
                    and child.type.id == "OrderLeasePersistenceUncertain"
                ]
                self.assertFalse(generic_uncertainty_handlers)
                for handler in handlers:
                    source = ast.get_source_segment(self.source, handler)
                    self.assertNotIn("retry_discord_request", source)
                    self.assertNotIn("order_writer.save", source)
        process_source = ast.get_source_segment(self.source, self.functions["process_order"])
        self.assertIn("finalization_attempted", process_source)

    def test_deployment_snapshot_ownership_loss_bypasses_token_release(self):
        node = self.functions["build_and_deploy_software_bot"]
        handlers = [
            child for child in ast.walk(node)
            if isinstance(child, ast.ExceptHandler)
            and isinstance(child.type, ast.Name)
            and child.type.id == "OrderLeaseOwnershipLost"
        ]
        self.assertEqual(len(handlers), 16)
        for handler in handlers:
            source = ast.get_source_segment(self.source, handler)
            self.assertIn("raise", source)
            self.assertNotIn("release_generated_discord_token", source)
            self.assertNotIn("retry_discord_request", source)

    def test_deployment_handler_propagates_lease_loss_before_generic_failure_notice(self):
        node = self.functions["process_order"]
        candidates = [
            child for child in ast.walk(node)
            if isinstance(child, ast.Try)
            and any(
                isinstance(statement, (ast.Assign, ast.Expr))
                and any(
                    isinstance(call, ast.Call)
                    and isinstance(call.func, ast.Name)
                    and call.func.id == "build_and_deploy_software_bot"
                    for call in ast.walk(statement)
                )
                for statement in child.body
            )
        ]
        self.assertEqual(len(candidates), 1)
        handlers = candidates[0].handlers
        self.assertGreaterEqual(len(handlers), 2)
        self.assertIsInstance(handlers[0].type, ast.Name)
        self.assertEqual(handlers[0].type.id, "OrderLeaseOwnershipLost")
        self.assertIsInstance(handlers[1].type, ast.Name)
        self.assertEqual(handlers[1].type.id, "Exception")

    def test_startup_render_recovery_requires_matching_durable_operation_and_token(self):
        node = self.functions["recover_unlinked_render_services"]
        source = ast.get_source_segment(self.source, node)
        for required in (
            "JOIN grox_order_operations",
            "render_create:",
            "reservation_count",
            "token_fingerprint",
            "render_recovery_operation_matches",
            'operation_identity = row["provider_identity"]',
            "json.loads(operation_identity)",
            "operation_result.get",
            "op.state = 'CONFIRMED'",
            "'CONFIRMED'",
        ):
            with self.subTest(required=required):
                self.assertIn(required, source)
        recovery_check = source.index("render_recovery_operation_matches")
        render_lookup = source.index("reconcile_render_service")
        persist = source.index("UPDATE grox_orders")
        self.assertLess(recovery_check, render_lookup)
        self.assertLess(render_lookup, persist)
        self.assertIn("confirmed ledger", source)

    def test_recovered_readiness_uses_exact_git_or_immutable_image_evidence(self):
        node = self.functions["verify_recovered_render_orders"]
        source = ast.get_source_segment(self.source, node)
        self.assertIn('health_path="/health" if is_bot2_project(order.task) else "/"', source)
        self.assertIn('order_data.get("container_image_ref")', source)
        self.assertIn('order_data.get("container_image_digest")', source)
        self.assertIn('"expected_image_ref": expected_image_ref', source)
        self.assertIn('"expected_image_digest": expected_image_digest', source)
        self.assertIn('"expected_commit_sha": expected_commit_sha', source)
        self.assertIn('expected_image_ref.endswith("@" + expected_image_digest)', source)
        self.assertIn('"immutable image evidence; left incomplete."', source)
        self.assertIn('**readiness_evidence', source)
        self.assertIn("expected_bot_id=bot_id", source)
        self.assertIn('expected_status="DEPLOYMENT_RECOVERED"', source)

    def test_recovered_order_routes_unresolved_notice_through_fenced_reconciliation(self):
        node = self.functions["verify_recovered_render_orders"]
        source = ast.get_source_segment(self.source, node)
        self.assertIn("send_order_completion_notice(", source)
        self.assertIn("history_limit=None", source)
        self.assertIn("reconcile_planned=True", source)
        self.assertIn("async def submit_completion_notice", source)
        runtime_path = Path(__file__).resolve().parents[1] / "provider_operation_runtime.py"
        runtime_source = runtime_path.read_text(encoding="utf-8")
        self.assertIn('"SUBMISSION_POSSIBLE"', runtime_source)
        self.assertIn('"OUTCOME_UNKNOWN"', runtime_source)
        self.assertIn('"REJECTED_NO_EFFECT"', runtime_source)

    def test_owner_resume_routes_durable_intake_to_fenced_intake_worker(self):
        node = self.functions["resume_order_command"]
        source = ast.get_source_segment(self.source, node)
        self.assertIn("is_intake_resume_candidate(", source)
        self.assertIn('"AWAITING_INITIAL"', source)
        self.assertIn("is_ready_deployment_handoff(", source)
        self.assertIn("ready_deployment_handoff", source)
        self.assertIn("not ready_deployment_handoff", source)
        self.assertIn("validate_intake_state(order.intake_state)", source)
        self.assertIn("async def claim_resume_lease()", source)
        self.assertIn("except BaseException:", source)
        self.assertIn("release_order_slot(", source)
        self.assertEqual(source.count("await claim_resume_lease()"), 2)
        self.assertIn("OrderLeaseContext.claim_resumable(", source)
        self.assertIn("resume_interrupted_intake(order, thread, lease_context=lease_context)", source)
        self.assertIn('order.project_type != "IT-проєкт"', source)
        self.assertIn("resume_interrupted_deployment(order, thread, lease_context=lease_context)", source)
        intake_index = source.index("resume_interrupted_intake(")
        deployment_guard_index = source.index('order.project_type != "IT-проєкт"')
        deployment_index = source.index("resume_interrupted_deployment(")
        self.assertLess(intake_index, deployment_guard_index)
        self.assertLess(deployment_guard_index, deployment_index)

    def test_initial_intake_cursor_is_persisted_before_thread_creation(self):
        node = self.functions["process_order"]
        source = ast.get_source_segment(self.source, node)
        snapshot_at = source.index("order.intake_state = new_intake_state(message.id)")
        snapshot_save_at = source.index("await order_writer.save(order)", snapshot_at)
        thread_create_at = source.index("create_or_recover_order_thread(")
        self.assertLess(snapshot_at, snapshot_save_at)
        self.assertLess(snapshot_save_at, thread_create_at)

    def test_intake_resume_worker_can_recover_the_first_client_message(self):
        node = self.functions["resume_interrupted_intake"]
        source = ast.get_source_segment(self.source, node)
        self.assertIn('if order.intake_state["phase"] == "AWAITING_INITIAL":', source)
        self.assertIn("wait_for_next_client_message(", source)
        self.assertIn('after_message_id=order.intake_state["last_message_id"]', source)
        self.assertIn("record_client_message(", source)
        self.assertIn('initial_content = getattr(initial_lookup.message, "content", None)', source)
        self.assertIn("if not isinstance(initial_content, str):", source)
        self.assertIn('"initial_client_message_content_unavailable"', source)
        self.assertIn('order.status = "EXPIRED"', source)
        self.assertIn('order.error_type = "EmptyTask"', source)

    def test_intake_resume_worker_restores_exact_saved_conversation_under_lease(self):
        node = self.functions["resume_interrupted_intake"]
        source = ast.get_source_segment(self.source, node)
        self.assertIn("lease_context.start_heartbeat(worker_task)", source)
        self.assertIn("order.intake_state = validate_intake_state(order.intake_state)", source)
        self.assertIn('if order.intake_state["phase"] == "AWAITING_INITIAL":', source)
        self.assertIn("initial_lookup = await wait_for_next_client_message(", source)
        self.assertIn('after_message_id=order.intake_state["last_message_id"]', source)
        self.assertIn('saved_conversation = order.intake_state["conversation"]', source)
        self.assertIn('first_message = saved_conversation[0]["content"]', source)
        self.assertIn("discover_requirements(", source)
        self.assertIn("order_writer=order_writer", source)
        self.assertIn("build_and_deploy_software_bot(", source)
        self.assertIn("send_order_completion_notice(", source)
        self.assertIn('order.status = "INTERRUPTED"', source)
        self.assertIn("await lease_context.stop_heartbeat()", source)
        self.assertIn("release_order_slot(", source)

    def test_owner_resume_recovers_missing_thread_id_from_exact_starter_without_creating(self):
        node = self.functions["resume_order_command"]
        source = ast.get_source_segment(self.source, node)
        self.assertIn("fetch_existing_order_thread(", source)
        self.assertIn("source_channel_id=order.source_channel_id", source)
        self.assertIn("source_message_id=order.discord_message_id", source)
        self.assertIn('if lookup.status != "found":', source)
        self.assertIn("order.thread_id = thread.id", source)
        self.assertIn("thread.id != order.discord_message_id", source)
        self.assertIn("thread.parent_id != order.source_channel_id", source)
        self.assertNotIn("create_or_recover_order_thread(", source)
        self.assertNotIn("create_order_thread_with_retry(", source)
        self.assertIn("order.thread_id < 0", source)
        self.assertIn("isinstance(order.thread_id, bool)", source)

    def test_owner_resume_uses_exhaustive_completion_notice_reconciliation(self):
        node = self.functions["resume_interrupted_deployment"]
        calls = [
            child for child in ast.walk(node)
            if isinstance(child, ast.Call)
            and isinstance(child.func, ast.Name)
            and child.func.id == "send_order_completion_notice"
        ]
        self.assertEqual(len(calls), 1)
        keywords = {keyword.arg: keyword.value for keyword in calls[0].keywords}
        self.assertEqual(ast.unparse(keywords["history_limit"]), "None")
        self.assertEqual(ast.unparse(keywords["reconcile_planned"]), "True")

    def test_completion_notice_is_confirmed_before_terminal_order_save(self):
        node = self.functions["process_order"]
        notice_calls = [
            child for child in ast.walk(node)
            if isinstance(child, ast.Call)
            and isinstance(child.func, ast.Name)
            and child.func.id == "send_order_completion_notice"
        ]
        completed_assignments = [
            child for child in ast.walk(node)
            if isinstance(child, ast.Assign)
            and any(
                isinstance(target, ast.Attribute)
                and isinstance(target.value, ast.Name)
                and target.value.id == "order"
                and target.attr == "status"
                for target in child.targets
            )
            and isinstance(child.value, ast.Constant)
            and child.value.value == "COMPLETED"
        ]
        self.assertEqual(len(notice_calls), 1)
        self.assertEqual(len(completed_assignments), 1)
        self.assertLess(notice_calls[0].lineno, completed_assignments[0].lineno)

    def test_recovered_completion_notice_uses_fenced_sender_and_stable_nonce(self):
        node = self.functions["verify_recovered_render_orders"]
        calls = [
            child for child in ast.walk(node)
            if isinstance(child, ast.Call)
            and isinstance(child.func, ast.Name)
            and child.func.id == "send_order_completion_notice"
        ]
        self.assertEqual(len(calls), 1)
        keywords = {keyword.arg: keyword.value for keyword in calls[0].keywords}
        self.assertEqual(ast.unparse(keywords["history_limit"]), "None")
        self.assertEqual(ast.unparse(keywords["reconcile_planned"]), "True")
        source = ast.get_source_segment(self.source, node)
        self.assertIn("send_discord_message_once", source)
        self.assertIn("OrderLeaseContext.claim", source)
        self.assertIn("OrderLeaseWriter", source)

    def test_uncertain_provider_outcomes_leave_orders_interruptible_for_recovery(self):
        node = self.functions["process_order"]
        handlers = [
            child for child in ast.walk(node)
            if isinstance(child, ast.ExceptHandler)
            and isinstance(child.type, ast.Tuple)
            and {
                item.id for item in child.type.elts if isinstance(item, ast.Name)
            } == {"ProviderOperationOutcomeUnknown", "ProviderOperationRecoveryRequired"}
        ]
        recovery_handlers = [
            handler for handler in handlers
            if 'order.status = "INTERRUPTED"' in ast.get_source_segment(self.source, handler)
        ]
        self.assertGreaterEqual(len(recovery_handlers), 1)
        for handler in recovery_handlers:
            source = ast.get_source_segment(self.source, handler)
            self.assertNotIn('order.status = "ERROR"', source)

    def test_grox_owner_id_is_parsed_as_discord_snowflake_integer(self):
        assignment = next(
            node for node in ast.walk(ast.parse(self.source))
            if isinstance(node, ast.Assign)
            and any(
                isinstance(target, ast.Name) and target.id == "GROX_OWNER_ID"
                for target in node.targets
            )
        )
        self.assertIsInstance(assignment.value, ast.Call)
        self.assertIsInstance(assignment.value.func, ast.Name)
        self.assertEqual(assignment.value.func.id, "parse_int_setting")

    def test_owner_resume_blocks_deployment_for_incomplete_intake_even_with_ledger_rows(self):
        node = self.functions["resume_order_command"]
        source = ast.get_source_segment(self.source, node)
        snapshot_guard = source.index('payload.get("intake_state") is not None')
        candidate_guard = source.index("not intake_resume_candidate", snapshot_guard)
        ready_guard = source.index("not ready_deployment_handoff", candidate_guard)
        early_return = source.index("return", ready_guard)
        unresolved_gate = source.index("if (", early_return)
        deployment_worker = source.index("resume_interrupted_deployment(", unresolved_gate)
        self.assertLess(snapshot_guard, unresolved_gate)
        self.assertLess(early_return, deployment_worker)
        self.assertIn("ready_deployment_handoff =", source)

    def test_owner_resume_command_requires_unresolved_operation_and_atomic_lease(self):
        node = self.functions["resume_order_command"]
        source = ast.get_source_segment(self.source, node)
        self.assertIn("interaction.user.id != GROX_OWNER_ID", source)
        self.assertIn("unresolved_count", source)
        self.assertIn("operation_count", source)
        self.assertIn("resume_order_can_reenter_discord_token", source)
        self.assertIn("'CONFIRMED'", source)
        self.assertIn("'OUTCOME_UNKNOWN'", source)
        self.assertIn('"DEPLOYMENT_RECOVERED"', source)
        self.assertIn("OrderLeaseContext.claim_resumable(", source)
        self.assertIn('expected_status=row["status"]', source)
        self.assertIn("resume_interrupted_deployment", source)

    def test_resume_allows_token_reentry_only_before_any_provider_operation(self):
        node = self.functions["resume_order_can_reenter_discord_token"]
        module = ast.Module(body=[node], type_ignores=[])
        namespace = {}
        exec(compile(module, str(SOURCE), "exec"), namespace)
        can_resume = namespace["resume_order_can_reenter_discord_token"]

        self.assertTrue(
            can_resume(
                "INTERRUPTED",
                {"error_stage": "discord_token_input"},
                0,
            )
        )
        self.assertFalse(
            can_resume(
                "IN_PROGRESS",
                {"error_stage": "discord_token_input"},
                0,
            )
        )
        self.assertFalse(
            can_resume(
                "INTERRUPTED",
                {"error_stage": "render_readiness"},
                0,
            )
        )
        self.assertFalse(
            can_resume(
                "INTERRUPTED",
                {"error_stage": "discord_token_input"},
                1,
            )
        )
        self.assertFalse(
            can_resume(
                "INTERRUPTED",
                {"error_stage": "discord_token_input"},
                True,
            )
        )

    def test_resume_worker_requires_preclaimed_status_fenced_lease(self):
        node = self.functions["resume_interrupted_deployment"]
        source = ast.get_source_segment(self.source, node)
        self.assertNotIn("OrderLeaseContext.claim_resumable", source)
        self.assertIn("a preclaimed, status-fenced order lease is required", source)
        self.assertIn("build_and_deploy_software_bot", source)
        self.assertIn("send_order_completion_notice", source)
        self.assertIn('order.status = "COMPLETED"', source)
        self.assertIn('order.status = "INTERRUPTED"', source)

    def test_resume_keeps_order_interrupted_when_owner_token_reentry_times_out(self):
        build_node = self.functions["build_and_deploy_software_bot"]
        build_source = ast.get_source_segment(self.source, build_node)
        self.assertIn('order.error_stage = "discord_token_input"', build_source)
        self.assertIn('order.error_type = order.error_type or "DiscordTokenInputRequired"', build_source)

        resume_node = self.functions["resume_interrupted_deployment"]
        resume_source = ast.get_source_segment(self.source, resume_node)
        self.assertIn('order.error_stage == "discord_token_input"', resume_source)
        self.assertIn('order.status = "INTERRUPTED"', resume_source)

    def test_resume_keeps_provider_recovery_and_readiness_failures_interruptible(self):
        node = self.functions["resume_interrupted_deployment"]
        source = ast.get_source_segment(self.source, node)
        for stage in (
            "discord_token_input",
            "github_publish_outcome_unknown",
            "github_publish_reconciliation_required",
            "generated_project_sandbox_pending",
            "generated_project_sandbox_repair_ready",
            "generated_project_sandbox_lookup",
            "generated_project_sandbox_evidence",
            "render_readiness",
        ):
            with self.subTest(stage=stage):
                self.assertIn(f'"{stage}"', self.source)
        self.assertIn(
            "if order.error_stage in RECOVERABLE_DEPLOYMENT_ERROR_STAGES",
            source,
        )
        self.assertIn('order.status = "INTERRUPTED"', source)
        self.assertIn('order.status = "ERROR"', source)

    def test_confirmed_render_operation_recovers_without_requesting_raw_token(self):
        build_node = self.functions["build_and_deploy_software_bot"]
        source = ast.get_source_segment(self.source, build_node)
        confirmed_check = source.index('recovered_render_operation.state == "CONFIRMED"')
        reservation_read = source.index("get_generated_discord_token_reservation")
        token_request = source.index("request_generated_discord_token")
        self.assertLess(reservation_read, confirmed_check)
        self.assertLess(confirmed_check, token_request)
        self.assertLess(reservation_read, token_request)
        self.assertIn("recovered_render_operation.provider_identity != expected_render_identity", source)
        self.assertIn("render_info = recovered_render_info", source)
        self.assertIn('render_env_fingerprint["DISCORD_TOKEN"] = recovered_token_fingerprint', source)

    def test_confirmed_render_recovery_requires_persisted_token_fingerprint_and_bot_id(self):
        node = next(
            item for item in self.tree.body
            if isinstance(item, ast.AsyncFunctionDef)
            and item.name == "get_generated_discord_token_reservation"
        )
        source = ast.get_source_segment(self.source, node)
        self.assertIn("token_fingerprint", source)
        self.assertIn("bot_id", source)
        self.assertIn("len(rows) != 1", source)
        self.assertIn(r"[0-9a-f]{64}", source)
        self.assertIn(r"[0-9]{17,20}", source)

    def test_interrupted_github_operation_is_read_before_regenerating_project(self):
        node = self.functions["build_and_deploy_software_bot"]
        operation_reads = [
            child for child in ast.walk(node)
            if isinstance(child, ast.Call)
            and isinstance(child.func, ast.Attribute)
            and child.func.attr == "get_provider_operation"
        ]
        generation_calls = [
            child for child in ast.walk(node)
            if isinstance(child, ast.Call)
            and isinstance(child.func, ast.Name)
            and child.func.id == "generate_software_project"
        ]
        operation_reads.sort(key=lambda call: call.lineno)
        generation_calls.sort(key=lambda call: call.lineno)
        self.assertEqual(len(operation_reads), 3)
        self.assertEqual(len(generation_calls), 2)
        self.assertLess(operation_reads[0].lineno, generation_calls[0].lineno)
        self.assertLess(operation_reads[1].lineno, generation_calls[1].lineno)
        self.assertGreater(operation_reads[2].lineno, generation_calls[1].lineno)
        source = ast.get_source_segment(self.source, node)
        self.assertIn('f"github_publish:', source)
        self.assertIn('f"render_create:', source)
        self.assertIn("fetch_published_project_files", source)
        self.assertIn('"file_manifest": github_blob_manifest', source)

    def test_render_create_is_authorized_and_reconciled_through_operation_ledger(self):
        node = self.functions["build_and_deploy_software_bot"]
        calls = [
            child for child in ast.walk(node)
            if isinstance(child, ast.Call)
            and isinstance(child.func, ast.Name)
            and child.func.id == "execute_fenced_provider_operation"
        ]
        render_calls = [
            call for call in calls
            if any(
                keyword.arg == "provider"
                and isinstance(keyword.value, ast.Constant)
                and keyword.value.value == "render"
                for keyword in call.keywords
            )
        ]
        self.assertEqual(len(render_calls), 1)
        keywords = {keyword.arg: keyword.value for keyword in render_calls[0].keywords}
        self.assertIn("submit", keywords)
        self.assertIn("reconcile", keywords)
        self.assertIn("definitive_no_effect", keywords)
        direct_deploy_calls = [
            child for child in ast.walk(node)
            if isinstance(child, ast.Call)
            and isinstance(child.func, ast.Name)
            and child.func.id == "deploy_project_to_render"
        ]
        self.assertEqual(len(direct_deploy_calls), 1)
        self.assertTrue(any(
            isinstance(child, ast.AsyncFunctionDef)
            and child.name == "submit_render_create"
            and direct_deploy_calls[0] in list(ast.walk(child))
            for child in node.body
        ))

    def test_discord_token_reservation_requires_the_active_order_writer(self):
        reserve_function = self.functions["reserve_generated_discord_token"]
        reserve_source = ast.get_source_segment(self.source, reserve_function)
        self.assertIn("order_writer.reserve_pre_render_token_reservation", reserve_source)

        build_function = self.functions["build_and_deploy_software_bot"]
        calls = [
            child for child in ast.walk(build_function)
            if isinstance(child, ast.Call)
            and isinstance(child.func, ast.Name)
            and child.func.id == "reserve_generated_discord_token"
        ]
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(calls[0].args), 4)
        self.assertIsInstance(calls[0].args[3], ast.Name)
        self.assertEqual(calls[0].args[3].id, "order_writer")

    def test_pre_render_token_release_is_generation_fenced_at_every_callsite(self):
        node = self.functions["build_and_deploy_software_bot"]
        calls = [
            child for child in ast.walk(node)
            if isinstance(child, ast.Call)
            and isinstance(child.func, ast.Name)
            and child.func.id == "release_generated_discord_token"
        ]
        self.assertEqual(len(calls), 6)
        for call in calls:
            with self.subTest(line=call.lineno):
                self.assertEqual(len(call.args), 3)
                self.assertIsInstance(call.args[2], ast.Name)
                self.assertEqual(call.args[2].id, "order_writer")

        ownership_handlers = [
            child for child in ast.walk(node)
            if isinstance(child, ast.ExceptHandler)
            and isinstance(child.type, ast.Name)
            and child.type.id == "OrderLeaseOwnershipLost"
        ]
        self.assertGreaterEqual(len(ownership_handlers), 5)

    def test_database_startup_fails_closed_without_lease_schema(self):
        node = self.functions["initialize_database"]
        source = ast.get_source_segment(self.source, node)
        self.assertIn("lease_owner", source)
        self.assertIn("lease_generation", source)
        self.assertIn("lease_expires_at", source)
        self.assertIn("missing or has an incomplete active-order lease schema", source)
        self.assertIn("2026-12-21-active-order-leases.sql", source)

    def test_startup_only_interrupts_orders_without_a_live_lease(self):
        node = self.functions["initialize_database"]
        sql_literals = [
            child.value for child in ast.walk(node)
            if isinstance(child, ast.Constant)
            and isinstance(child.value, str)
            and "UPDATE grox_orders" in child.value
        ]
        self.assertEqual(len(sql_literals), 1)
        sql = sql_literals[0].lower()
        self.assertIn("lease_owner = null", sql)
        self.assertIn("lease_expires_at = null", sql)
        self.assertIn("(lease_owner is null and lease_expires_at is null)", sql)
        self.assertIn("(lease_owner is not null and lease_expires_at <= clock_timestamp())", sql)
        self.assertNotIn("or lease_expires_at is null", sql)
        self.assertIn("status in ('waiting_tz', 'in_progress')", sql)


    def test_order_persists_source_channel_for_exact_thread_recovery(self):
        order_node = next(
            node for node in ast.walk(ast.parse(self.source))
            if isinstance(node, ast.ClassDef) and node.name == "Order"
        )
        source_channel_fields = [
            node for node in order_node.body
            if isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == "source_channel_id"
        ]
        self.assertEqual(len(source_channel_fields), 1)
        self.assertIsInstance(source_channel_fields[0].value, ast.Constant)
        self.assertEqual(source_channel_fields[0].value.value, 0)

        create_node = self.functions["create_order"]
        assignments = [
            node for node in ast.walk(create_node)
            if isinstance(node, ast.keyword) and node.arg == "source_channel_id"
        ]
        self.assertEqual(len(assignments), 1)
        value = assignments[0].value
        self.assertIsInstance(value, ast.Attribute)
        self.assertEqual(value.attr, "id")
        self.assertIsInstance(value.value, ast.Attribute)
        self.assertEqual(value.value.attr, "channel")


    def test_transient_clarification_failure_preserves_durable_intake_for_recovery(self):
        node = self.functions["process_order"]
        source = ast.get_source_segment(self.source, node)
        self.assertIn('current_stage == "discover_requirements"', source)
        self.assertIn('intake_phase in {"PROCESSING", "QUESTION_PENDING", "AWAITING_ANSWER"}', source)
        self.assertIn('order.status = "INTERRUPTED"', source)
        self.assertIn('order.status in {"ERROR", "INTERRUPTED"}', source)

    def test_discover_requirements_uses_fenced_durable_intake_transitions(self):
        node = self.functions["discover_requirements"]
        calls = [
            child for child in ast.walk(node)
            if isinstance(child, ast.Call)
        ]
        names = {
            child.func.id if isinstance(child.func, ast.Name)
            else child.func.attr if isinstance(child.func, ast.Attribute)
            else None
            for child in calls
        }
        for required in (
            "validate_intake_state",
            "record_client_message",
            "prepare_question",
            "confirm_question_sent",
            "mark_intake_ready",
            "wait_for_next_client_message",
            "execute_fenced_provider_operation",
            "discord_rest_send_once",
        ):
            with self.subTest(required=required):
                self.assertIn(required, names)

        source = ast.get_source_segment(self.source, node)
        self.assertIn("discord_intake_question:", source)
        self.assertIn("nonce = question_key[:25]", source)
        self.assertIn("reconcile=reconcile", source)
        self.assertIn("expected_parent_channel_id=order.source_channel_id", source)
        self.assertIn("order.intake_state = state", source)
        self.assertIn("order.task = conversation", source)
        self.assertIn('if lookup.status == "unresolved":', source)
        self.assertIn('if lookup.status == "timeout":', source)
        self.assertIn('if state["phase"] == "QUESTION_PENDING":', source)
        self.assertIn('if state["phase"] == "AWAITING_ANSWER":', source)
        self.assertIn('if state["round"] >= MAX_REQUIREMENT_ROUNDS:', source)
        self.assertIn('after_message_id=max(', source)
        self.assertIn('state["last_seen_message_id"]', source)
        self.assertIn("advance_intake_seen_cursor(", source)
        self.assertIn('state["phase"] == "AWAITING_INITIAL"', source)
        self.assertIn("initial_client_message_not_found", source)
        self.assertNotIn("await bot.wait_for(", source)



    def test_process_order_terminalizes_definitive_provider_rejection_before_generic_recovery(self):
        node = self.functions["process_order"]
        handler_groups = [
            child for child in ast.walk(node)
            if isinstance(child, ast.Try)
            and any(
                isinstance(handler.type, ast.Name)
                and handler.type.id == "ProviderOperationRejectedNoEffect"
                for handler in child.handlers
            )
            and any(
                isinstance(handler.type, ast.Name)
                and handler.type.id == "Exception"
                for handler in child.handlers
            )
            and any(
                "order.error_stage = order.error_stage or current_stage"
                in ast.get_source_segment(self.source, handler)
                for handler in child.handlers
                if isinstance(handler.type, ast.Name)
                and handler.type.id == "ProviderOperationRejectedNoEffect"
            )
        ]
        self.assertTrue(handler_groups)
        handlers = handler_groups[-1].handlers
        rejected_index = next(
            index for index, handler in enumerate(handlers)
            if isinstance(handler.type, ast.Name)
            and handler.type.id == "ProviderOperationRejectedNoEffect"
        )
        generic_index = next(
            index for index, handler in enumerate(handlers)
            if isinstance(handler.type, ast.Name)
            and handler.type.id == "Exception"
        )
        self.assertLess(rejected_index, generic_index)
        rejected_source = ast.get_source_segment(self.source, handlers[rejected_index])
        self.assertIn('order.status = "ERROR"', rejected_source)
        self.assertIn("order.error_stage = order.error_stage or current_stage", rejected_source)
        self.assertNotIn('order.status = "INTERRUPTED"', rejected_source)

    def test_recovered_render_completion_rejection_is_terminal_not_resumable(self):
        node = self.functions["verify_recovered_render_orders"]
        candidate = None
        for child in ast.walk(node):
            if not isinstance(child, ast.Try):
                continue
            body_calls = [
                call for statement in child.body for call in ast.walk(statement)
                if isinstance(call, ast.Call)
            ]
            has_completion_call = any(
                isinstance(call.func, ast.Name)
                and call.func.id == "send_order_completion_notice"
                for call in body_calls
            )
            has_rejected_handler = any(
                isinstance(handler.type, ast.Name)
                and handler.type.id == "ProviderOperationRejectedNoEffect"
                for handler in child.handlers
            )
            if has_completion_call and has_rejected_handler:
                candidate = child
                break
        self.assertIsNotNone(candidate)
        handlers = candidate.handlers
        rejected_index = next(
            index for index, handler in enumerate(handlers)
            if isinstance(handler.type, ast.Name)
            and handler.type.id == "ProviderOperationRejectedNoEffect"
        )
        generic_index = next(
            index for index, handler in enumerate(handlers)
            if isinstance(handler.type, ast.Name)
            and handler.type.id == "Exception"
        )
        self.assertLess(rejected_index, generic_index)
        rejected_source = ast.get_source_segment(self.source, handlers[rejected_index])
        self.assertIn('order.status = "ERROR"', rejected_source)
        self.assertIn('order.error_stage = "discord_completion_notice"', rejected_source)
        self.assertIn("await lease_writer.save(order)", rejected_source)
        self.assertNotIn('order.status = "INTERRUPTED"', rejected_source)

    def test_resumed_completion_releases_capacity_before_follow_up_chat(self):
        for function_name in (
            "resume_interrupted_intake",
            "resume_interrupted_deployment",
        ):
            node = self.functions[function_name]
            calls = [
                child for child in ast.walk(node)
                if isinstance(child, ast.Call)
            ]
            stop_lines = [
                child.lineno for child in calls
                if isinstance(child.func, ast.Attribute)
                and child.func.attr == "stop_heartbeat"
            ]
            release_lines = [
                child.lineno for child in calls
                if isinstance(child.func, ast.Name)
                and child.func.id == "release_order_slot"
            ]
            follow_up_lines = [
                child.lineno for child in calls
                if isinstance(child.func, ast.Name)
                and child.func.id == "post_delivery_conversation"
            ]
            completed_lines = [
                child.lineno for child in ast.walk(node)
                if isinstance(child, ast.Assign)
                and any(
                    isinstance(target, ast.Attribute)
                    and target.attr == "status"
                    for target in child.targets
                )
                and isinstance(child.value, ast.Constant)
                and child.value.value == "COMPLETED"
            ]
            with self.subTest(function=function_name):
                self.assertTrue(stop_lines)
                self.assertTrue(release_lines)
                self.assertTrue(follow_up_lines)
                self.assertTrue(completed_lines)
                self.assertLess(min(completed_lines), min(stop_lines))
                self.assertLess(min(stop_lines), min(release_lines))
                self.assertLess(min(release_lines), min(follow_up_lines))


    def test_initial_project_snapshot_is_persisted_before_generation_returns(self):
        node = self.functions["build_and_deploy_software_bot"]
        source = ast.get_source_segment(self.source, node)
        self.assertIn("encode_initial_project_snapshot(", source)
        self.assertIn("order.order_id, order.task, files", source)
        self.assertIn("await order_writer.save(order)", source)
        self.assertIn("on_project_ready=(", source)
        self.assertIn("persist_initial_project_snapshot if repair_context is None else None", source)

    def test_initial_project_snapshot_recovers_before_any_regeneration(self):
        node = self.functions["build_and_deploy_software_bot"]
        source = ast.get_source_segment(self.source, node)
        restore_at = source.index("decode_initial_project_snapshot(")
        generate_at = source.index("files = await generate_order_project()")
        self.assertLess(restore_at, generate_at)
        self.assertIn("order_id=order.order_id", source[restore_at:generate_at])
        self.assertIn("task=order.task", source[restore_at:generate_at])

    def test_token_prompt_follows_durable_initial_snapshot_restore_or_generation(self):
        node = self.functions["build_and_deploy_software_bot"]
        source = ast.get_source_segment(self.source, node)
        token_prompt_at = source.index("request_generated_discord_token(order, thread)")
        restore_at = source.index("decode_initial_project_snapshot(")
        generation_at = source.index("files = await generate_order_project()")
        self.assertLess(restore_at, token_prompt_at)
        self.assertLess(generation_at, token_prompt_at)
        self.assertIn(
            "persist_initial_project_snapshot if repair_context is None else None",
            source[:token_prompt_at],
        )
        reserve_at = source.index("reserve_generated_discord_token(")
        publish_at = source.index("publish_files_atomically(", token_prompt_at)
        self.assertLess(token_prompt_at, reserve_at)
        self.assertLess(reserve_at, publish_at)

    def test_initial_project_snapshot_is_released_only_after_exact_github_commit(self):
        node = self.functions["build_and_deploy_software_bot"]
        source = ast.get_source_segment(self.source, node)
        commit_at = source.index("order.project_commit_sha = published_commit_sha")
        clear_at = source.index("order.initial_project_snapshot_json = None")
        persist_at = source.index("await order_writer.save(order)", clear_at)
        self.assertLess(commit_at, clear_at)
        self.assertLess(clear_at, persist_at)
        self.assertIn("published_commit_sha", source[commit_at:clear_at])

    def test_github_manifest_recovery_precedes_snapshot_restore_and_new_generation(self):
        node = self.functions["build_and_deploy_software_bot"]
        source = ast.get_source_segment(self.source, node)
        identity_at = source.index('existing_root_dir = getattr(order, "project_repo_path", None)')
        manifest_lookup_at = source.index("existing_operation = await order_writer.get_provider_operation(", identity_at)
        manifest_fetch_at = source.index("fetch_published_project_files(", manifest_lookup_at)
        snapshot_restore_at = source.index("decode_initial_project_snapshot(", manifest_fetch_at)
        generation_at = source.index("files = await generate_order_project()", snapshot_restore_at)
        token_request_at = source.index("request_generated_discord_token(order, thread)", generation_at)
        self.assertLess(identity_at, manifest_lookup_at)
        self.assertLess(manifest_lookup_at, manifest_fetch_at)
        self.assertLess(manifest_fetch_at, snapshot_restore_at)
        self.assertLess(snapshot_restore_at, generation_at)
        self.assertLess(generation_at, token_request_at)
        self.assertIn('if files is None and order.initial_project_snapshot_json is not None:', source)
        self.assertIn('if files is None:', source[snapshot_restore_at:generation_at])

    def test_owner_resume_defers_corrupt_snapshot_rejection_when_provider_work_is_unresolved(self):
        node = self.functions["resume_order_command"]
        source = ast.get_source_segment(self.source, node)
        validation_at = source.index("decode_initial_project_snapshot(")
        unresolved_guard_at = source.index("if not github_unresolved_count:", validation_at)
        rejection_at = source.index("Повторну генерацію не запускаю", unresolved_guard_at)
        candidate_gate_at = source.index("and not initial_snapshot_candidate")
        claim_at = source.index("await claim_resume_lease()")
        self.assertLess(validation_at, unresolved_guard_at)
        self.assertLess(unresolved_guard_at, rejection_at)
        self.assertLess(rejection_at, candidate_gate_at)
        self.assertLess(candidate_gate_at, claim_at)
        self.assertIn('payload.get("project_type") != "IT-проєкт"', source)
        self.assertIn('payload.get("intake_state") is not None', source)
        self.assertIn("initial_snapshot_value", source)
        self.assertIn("github_unresolved_count = await connection.fetchval(", source)
        self.assertIn("provider = 'github'", source)
        github_query_start = source.index("github_unresolved_count = await connection.fetchval(")
        github_query_end = source.index("\n        )", github_query_start)
        github_query = source[github_query_start:github_query_end]
        self.assertIn("'SUBMISSION_POSSIBLE'", github_query)
        self.assertIn("'OUTCOME_UNKNOWN'", github_query)
        self.assertIn("'CONFIRMED'", github_query)
        self.assertNotIn("'PLANNED'", github_query)
        self.assertIn("if not github_unresolved_count:", source)
        self.assertIn("initial_snapshot_candidate = True", source)

    def test_order_model_snapshot_field_is_legacy_compatible(self):
        order_class = next(
            node for node in self.tree.body
            if isinstance(node, ast.ClassDef) and node.name == "Order"
        )
        field = next(
            node for node in order_class.body
            if isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == "initial_project_snapshot_json"
        )
        self.assertIsInstance(field.value, ast.Constant)
        self.assertIsNone(field.value.value)


if __name__ == "__main__":
    unittest.main()
