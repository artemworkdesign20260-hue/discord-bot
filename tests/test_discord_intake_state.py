import unittest

from discord_intake_state import (
    IntakeStateError,
    confirm_question_sent,
    advance_intake_seen_cursor,
    mark_intake_ready,
    is_ready_deployment_handoff,
    new_intake_state,
    prepare_question,
    record_client_message,
    validate_intake_state,
)


SOURCE_ID = 100000000000000001
FIRST_ID = 100000000000000010
QUESTION_ID = 100000000000000020
ANSWER_ID = 100000000000000030


class DurableIntakeStateTests(unittest.TestCase):
    def setUp(self):
        self.state = new_intake_state(SOURCE_ID)

    def test_new_state_starts_after_exact_source_message(self):
        self.assertEqual(self.state["phase"], "AWAITING_INITIAL")
        self.assertEqual(self.state["last_message_id"], SOURCE_ID)
        self.assertEqual(self.state["conversation"], [])

    def test_first_client_message_is_saved_once(self):
        updated, status = record_client_message(
            self.state,
            message_id=FIRST_ID,
            content="  Build a Discord bot  ",
            max_length=100,
        )
        self.assertEqual(status, "accepted")
        self.assertEqual(updated["phase"], "PROCESSING")
        self.assertEqual(updated["first_task_message_id"], FIRST_ID)
        self.assertEqual(updated["conversation"], [
            {"message_id": FIRST_ID, "content": "Build a Discord bot"}
        ])

    def test_replayed_client_message_is_idempotent(self):
        updated, _ = record_client_message(
            self.state, message_id=FIRST_ID, content="Build a bot", max_length=100
        )
        replay, status = record_client_message(
            updated, message_id=FIRST_ID, content="Build a bot", max_length=100
        )
        self.assertEqual(status, "duplicate")
        self.assertEqual(replay, updated)

    def test_replayed_message_id_with_different_content_fails_closed(self):
        updated, _ = record_client_message(
            self.state, message_id=FIRST_ID, content="Build a bot", max_length=100
        )
        with self.assertRaises(IntakeStateError) as error:
            record_client_message(
                updated, message_id=FIRST_ID, content="Different payload", max_length=100
            )
        self.assertEqual(str(error.exception), "client_message_identity_conflict")

    def test_rejects_empty_and_oversized_messages(self):
        for content in ("  ", "x" * 11):
            with self.subTest(content_length=len(content)):
                with self.assertRaises(IntakeStateError):
                    record_client_message(
                        self.state, message_id=FIRST_ID, content=content, max_length=10
                    )

    def test_question_intent_is_stable_across_retry(self):
        working, _ = record_client_message(
            self.state, message_id=FIRST_ID, content="Build a bot", max_length=100
        )
        pending, key = prepare_question(working, "Which commands should it support?")
        retried, retry_key = prepare_question(pending, "Which commands should it support?")
        self.assertEqual(key, retry_key)
        self.assertEqual(retried, pending)
        with self.assertRaises(IntakeStateError):
            prepare_question(pending, "A different question")

    def test_question_confirmation_is_idempotent_for_exact_message(self):
        working, _ = record_client_message(
            self.state, message_id=FIRST_ID, content="Build a bot", max_length=100
        )
        pending, key = prepare_question(working, "Which commands?")
        sent = confirm_question_sent(pending, question_key=key, message_id=QUESTION_ID)
        self.assertEqual(sent["phase"], "AWAITING_ANSWER")
        self.assertEqual(
            confirm_question_sent(sent, question_key=key, message_id=QUESTION_ID),
            sent,
        )
        with self.assertRaises(IntakeStateError):
            confirm_question_sent(sent, question_key=key, message_id=QUESTION_ID + 1)

    def test_wrong_question_key_and_out_of_order_message_are_rejected(self):
        working, _ = record_client_message(
            self.state, message_id=FIRST_ID, content="Build a bot", max_length=100
        )
        pending, key = prepare_question(working, "Which commands?")
        with self.assertRaises(IntakeStateError):
            confirm_question_sent(pending, question_key="0" * 64, message_id=QUESTION_ID)
        with self.assertRaises(IntakeStateError):
            confirm_question_sent(pending, question_key=key, message_id=FIRST_ID)

    def test_answer_advances_cursor_and_preserves_conversation(self):
        working, _ = record_client_message(
            self.state, message_id=FIRST_ID, content="Build a bot", max_length=100
        )
        pending, key = prepare_question(working, "Which commands?")
        awaiting = confirm_question_sent(pending, question_key=key, message_id=QUESTION_ID)
        answered, status = record_client_message(
            awaiting, message_id=ANSWER_ID, content="Help and status", max_length=100
        )
        self.assertEqual(status, "accepted")
        self.assertEqual(answered["phase"], "PROCESSING")
        self.assertEqual(answered["last_message_id"], ANSWER_ID)
        self.assertEqual([x["message_id"] for x in answered["conversation"]], [FIRST_ID, ANSWER_ID])

    def test_ignored_answer_advances_seen_cursor_without_accepting_content(self):
        working, _ = record_client_message(
            self.state, message_id=FIRST_ID, content="Build a bot", max_length=100
        )
        pending, key = prepare_question(working, "Which commands?")
        awaiting = confirm_question_sent(pending, question_key=key, message_id=QUESTION_ID)

        ignored = advance_intake_seen_cursor(
            awaiting, message_id=QUESTION_ID + 1
        )
        self.assertEqual(ignored["phase"], "AWAITING_ANSWER")
        self.assertEqual(ignored["last_message_id"], FIRST_ID)
        self.assertEqual(ignored["last_seen_message_id"], QUESTION_ID + 1)
        self.assertEqual(ignored["conversation"], awaiting["conversation"])

        accepted, result = record_client_message(
            ignored,
            message_id=QUESTION_ID + 2,
            content="Help and moderation",
            max_length=100,
        )
        self.assertEqual(result, "accepted")
        self.assertEqual(accepted["last_message_id"], QUESTION_ID + 2)
        self.assertEqual(accepted["last_seen_message_id"], QUESTION_ID + 2)

    def test_ignored_answer_cursor_rejects_wrong_phase_and_non_monotonic_ids(self):
        with self.assertRaises(IntakeStateError):
            advance_intake_seen_cursor(self.state, message_id=FIRST_ID)
        working, _ = record_client_message(
            self.state, message_id=FIRST_ID, content="Build a bot", max_length=100
        )
        pending, key = prepare_question(working, "Which commands?")
        awaiting = confirm_question_sent(pending, question_key=key, message_id=QUESTION_ID)
        for invalid_id in (QUESTION_ID, QUESTION_ID - 1, True):
            with self.subTest(message_id=invalid_id), self.assertRaises(IntakeStateError):
                advance_intake_seen_cursor(awaiting, message_id=invalid_id)

    def test_seen_cursor_cannot_advance_outside_awaiting_answer(self):
        working, _ = record_client_message(
            self.state, message_id=FIRST_ID, content="Build a bot", max_length=100
        )
        corrupt = dict(working)
        corrupt["last_seen_message_id"] = FIRST_ID + 1
        with self.assertRaises(IntakeStateError):
            validate_intake_state(corrupt)

    def test_client_answer_must_follow_confirmed_question_message(self):
        working, _ = record_client_message(
            self.state, message_id=FIRST_ID, content="Build a bot", max_length=100
        )
        pending, key = prepare_question(working, "Which commands?")
        awaiting = confirm_question_sent(pending, question_key=key, message_id=QUESTION_ID)
        with self.assertRaises(IntakeStateError):
            record_client_message(
                awaiting,
                message_id=FIRST_ID + 1,
                content="Too early",
                max_length=100,
            )

    def test_first_task_id_must_match_first_persisted_message(self):
        working, _ = record_client_message(
            self.state, message_id=FIRST_ID, content="Build a bot", max_length=100
        )
        corrupt = dict(working)
        corrupt["first_task_message_id"] = FIRST_ID + 1
        with self.assertRaises(IntakeStateError):
            validate_intake_state(corrupt)

    def test_ready_state_requires_processing_and_nonempty_final_task(self):
        working, _ = record_client_message(
            self.state, message_id=FIRST_ID, content="Build a bot", max_length=100
        )
        ready = mark_intake_ready(working, final_task="Build a bot with help command")
        self.assertEqual(ready["phase"], "READY")
        self.assertEqual(ready["final_task"], "Build a bot with help command")
        with self.assertRaises(IntakeStateError):
            mark_intake_ready(self.state, final_task="")

    def test_invalid_non_monotonic_persisted_history_fails_closed(self):
        corrupt = dict(self.state)
        corrupt["last_message_id"] = FIRST_ID
        with self.assertRaises(IntakeStateError):
            validate_intake_state(corrupt)

    def test_malformed_version_and_phase_types_fail_closed(self):
        for field, value in (("version", True), ("phase", [])):
            with self.subTest(field=field):
                corrupt = dict(self.state)
                corrupt[field] = value
                with self.assertRaises(IntakeStateError):
                    validate_intake_state(corrupt)

    def test_first_task_message_id_rejects_boolean_alias(self):
        state = self.state.copy()
        state["first_task_message_id"] = False
        with self.assertRaises(IntakeStateError):
            validate_intake_state(state)

    def test_pending_question_key_must_match_exact_question_identity(self):
        working, _ = record_client_message(
            self.state, message_id=FIRST_ID, content="Build a bot", max_length=100
        )
        pending, _ = prepare_question(working, "Which commands?")
        tampered = pending.copy()
        tampered["pending_question_key"] = "0" * 64
        with self.assertRaises(IntakeStateError) as error:
            validate_intake_state(tampered)
        self.assertEqual(str(error.exception), "pending_question_key_mismatch")

    def test_pending_question_message_id_requires_exact_integer_zero(self):
        working, _ = record_client_message(
            self.state, message_id=FIRST_ID, content="Build a bot", max_length=100
        )
        pending, _ = prepare_question(working, "Which commands?")
        malformed = dict(pending)
        malformed["pending_question_message_id"] = 0.0
        with self.assertRaises(IntakeStateError) as error:
            validate_intake_state(malformed)
        self.assertEqual(str(error.exception), "unconfirmed_question_has_message_id")

    def test_non_question_state_requires_exact_integer_zero_message_id(self):
        malformed = dict(self.state)
        malformed["pending_question_message_id"] = 0.0
        with self.assertRaises(IntakeStateError) as error:
            validate_intake_state(malformed)
        self.assertEqual(
            str(error.exception), "unexpected_pending_question_message_id"
        )

    def test_non_question_state_rejects_missing_question_message_id_field(self):
        malformed = dict(self.state)
        malformed.pop("pending_question_message_id")
        with self.assertRaises(IntakeStateError) as error:
            validate_intake_state(malformed)
        self.assertEqual(
            str(error.exception), "unexpected_pending_question_message_id"
        )

    def test_boolean_and_invalid_snowflakes_fail_closed(self):
        for source_id in (True, 0, -1, "123"):
            with self.subTest(source_id=source_id):
                with self.assertRaises(IntakeStateError):
                    new_intake_state(source_id)



    def test_ready_intake_resume_candidate_stops_after_task_handoff_persistence(self):
        from discord_intake_state import is_intake_resume_candidate

        final_task = "Build a Discord bot with moderation"
        working, _ = record_client_message(
            self.state,
            message_id=FIRST_ID,
            content="Build a Discord bot",
            max_length=100,
        )
        ready = mark_intake_ready(working, final_task=final_task)
        handed_off = {
            "intake_state": ready,
            "project_type": "IT-проєкт",
            "task": final_task,
        }
        self.assertFalse(is_intake_resume_candidate("IN_PROGRESS", handed_off))
        self.assertFalse(is_intake_resume_candidate("INTERRUPTED", handed_off))

        mismatched_handoff = {
            **handed_off,
            "task": "A different task that must not reach deployment",
        }
        self.assertTrue(is_intake_resume_candidate("INTERRUPTED", mismatched_handoff))

        not_yet_handed_off = {
            "intake_state": {"phase": "READY"},
            "project_type": "",
            "task": "Conversation transcript",
        }
        self.assertTrue(is_intake_resume_candidate("IN_PROGRESS", not_yet_handed_off))
        self.assertTrue(is_intake_resume_candidate("INTERRUPTED", not_yet_handed_off))

    def test_ready_task_handoff_is_eligible_for_deployment_recovery_without_prior_provider_ops(self):
        from discord_intake_state import (
            is_ready_deployment_handoff,
            mark_intake_ready,
        )

        working, _ = record_client_message(
            self.state,
            message_id=FIRST_ID,
            content="Build a Discord bot",
            max_length=100,
        )
        final_task = "Build a Discord bot with moderation"
        ready = mark_intake_ready(working, final_task=final_task)
        handed_off = {
            "intake_state": ready,
            "project_type": "IT-проєкт",
            "task": final_task,
        }
        self.assertTrue(is_ready_deployment_handoff("IN_PROGRESS", handed_off))
        self.assertTrue(is_ready_deployment_handoff("INTERRUPTED", handed_off))
        self.assertTrue(is_ready_deployment_handoff("DEPLOYMENT_RECOVERED", handed_off))
        self.assertFalse(is_ready_deployment_handoff("COMPLETED", handed_off))
        self.assertFalse(is_ready_deployment_handoff(
            "INTERRUPTED",
            {**handed_off, "task": ""},
        ))
        self.assertFalse(is_ready_deployment_handoff(
            "INTERRUPTED",
            {**handed_off, "intake_state": {"phase": "AWAITING_ANSWER"}},
        ))

    def test_ready_deployment_handoff_requires_valid_matching_final_task(self):
        from discord_intake_state import (
            is_ready_deployment_handoff,
            mark_intake_ready,
        )

        working, _ = record_client_message(
            self.state,
            message_id=FIRST_ID,
            content="Build a Discord bot",
            max_length=100,
        )
        final_task = "Build a Discord bot with moderation"
        ready = mark_intake_ready(working, final_task=final_task)
        payload = {
            "intake_state": ready,
            "project_type": "IT-проєкт",
            "task": final_task,
        }
        self.assertTrue(is_ready_deployment_handoff("INTERRUPTED", payload))
        self.assertTrue(is_ready_deployment_handoff("DEPLOYMENT_RECOVERED", payload))
        self.assertFalse(is_ready_deployment_handoff(
            "INTERRUPTED", {**payload, "task": "Different task"}
        ))
        malformed = {**ready, "final_task": ""}
        self.assertFalse(is_ready_deployment_handoff(
            "INTERRUPTED", {**payload, "intake_state": malformed}
        ))
        self.assertFalse(is_ready_deployment_handoff(
            "COMPLETED", payload
        ))

    def test_intake_resume_candidate_fails_closed_for_unhashable_phase(self):
        from discord_intake_state import is_intake_resume_candidate

        for phase in ([], {}, None, True):
            with self.subTest(phase=phase):
                self.assertFalse(is_intake_resume_candidate(
                    "INTERRUPTED",
                    {"intake_state": {"phase": phase}},
                ))

    def test_incomplete_intake_resume_candidate_requires_intake_only_order(self):
        from discord_intake_state import is_intake_resume_candidate

        base = {"intake_state": {"phase": "AWAITING_ANSWER"}}
        self.assertTrue(is_intake_resume_candidate("INTERRUPTED", base))
        self.assertTrue(is_intake_resume_candidate(
            "IN_PROGRESS",
            {**base, "project_type": "IT-проєкт", "task": ""},
        ))
        self.assertFalse(is_intake_resume_candidate(
            "IN_PROGRESS",
            {**base, "project_type": "IT-проєкт", "task": "Completed task"},
        ))
        self.assertFalse(is_intake_resume_candidate("COMPLETED", base))
        valid_initial_wait = {
            "intake_state": new_intake_state(SOURCE_ID),
            "task": "",
            "project_type": "",
        }
        self.assertTrue(is_intake_resume_candidate("INTERRUPTED", valid_initial_wait))
        self.assertTrue(is_intake_resume_candidate("IN_PROGRESS", valid_initial_wait))
        self.assertFalse(is_intake_resume_candidate(
            "INTERRUPTED", {"intake_state": {"phase": "AWAITING_INITIAL"}}
        ))
        self.assertFalse(is_intake_resume_candidate(
            "COMPLETED", valid_initial_wait
        ))

    def test_ignored_message_advances_seen_cursor_without_polluting_conversation(self):
        state, _ = record_client_message(
            self.state, message_id=FIRST_ID, content="Build a bot", max_length=100
        )
        state, question_key = prepare_question(state, "Which features?")
        state = confirm_question_sent(
            state, question_key=question_key, message_id=QUESTION_ID
        )
        ignored_id = QUESTION_ID + 5
        advanced = advance_intake_seen_cursor(state, message_id=ignored_id)
        self.assertEqual(advanced["last_message_id"], FIRST_ID)
        self.assertEqual(advanced["last_seen_message_id"], ignored_id)
        self.assertEqual(advanced["conversation"][-1]["message_id"], FIRST_ID)
        with self.assertRaises(IntakeStateError):
            record_client_message(
                advanced, message_id=ignored_id, content="ignored", max_length=100
            )

    def test_valid_answer_must_follow_seen_cursor_after_ignored_messages(self):
        state, _ = record_client_message(
            self.state, message_id=FIRST_ID, content="Build a bot", max_length=100
        )
        state, question_key = prepare_question(state, "Which features?")
        state = confirm_question_sent(
            state, question_key=question_key, message_id=QUESTION_ID
        )
        state = advance_intake_seen_cursor(
            state, message_id=QUESTION_ID + 5
        )
        with self.assertRaises(IntakeStateError):
            record_client_message(
                state, message_id=QUESTION_ID + 4, content="too old", max_length=100
            )
        accepted, result = record_client_message(
            state, message_id=QUESTION_ID + 6, content="Moderation", max_length=100
        )
        self.assertEqual(result, "accepted")
        self.assertEqual(accepted["last_seen_message_id"], QUESTION_ID + 6)
        self.assertEqual(accepted["last_message_id"], QUESTION_ID + 6)


if __name__ == "__main__":
    unittest.main()
