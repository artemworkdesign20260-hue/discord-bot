import json
import unittest

from project_snapshot import (
    MAX_FILE_BYTES,
    decode_initial_project_snapshot,
    encode_initial_project_snapshot,
)


def sample_files():
    return {
        "main.py": "print('hello')\n",
        "requirements.txt": "discord.py==2.7.1\n",
        "README.md": "# Bot\n",
        ".gitignore": ".env\n",
    }


class InitialProjectSnapshotTests(unittest.TestCase):
    def test_round_trip_preserves_exact_files(self):
        files = sample_files()
        encoded = encode_initial_project_snapshot(42, "Create a bot", files)
        self.assertEqual(
            decode_initial_project_snapshot(
                encoded, order_id=42, task="Create a bot"
            ),
            files,
        )

    def test_snapshot_is_bound_to_order_and_task(self):
        encoded = encode_initial_project_snapshot(42, "Create a bot", sample_files())
        with self.assertRaisesRegex(ValueError, "different order task"):
            decode_initial_project_snapshot(
                encoded, order_id=42, task="Create a different bot"
            )
        with self.assertRaisesRegex(ValueError, "identity or version"):
            decode_initial_project_snapshot(
                encoded, order_id=43, task="Create a bot"
            )

    def test_changed_file_content_fails_digest_check(self):
        encoded = encode_initial_project_snapshot(42, "Create a bot", sample_files())
        envelope = json.loads(encoded)
        envelope["files"]["main.py"] += "# modified\n"
        tampered = json.dumps(envelope)
        with self.assertRaisesRegex(ValueError, "digest does not match"):
            decode_initial_project_snapshot(
                tampered, order_id=42, task="Create a bot"
            )

    def test_incomplete_or_extra_file_sets_are_rejected(self):
        files = sample_files()
        del files["README.md"]
        with self.assertRaisesRegex(ValueError, "incomplete or unexpected"):
            encode_initial_project_snapshot(42, "Create a bot", files)
        files = sample_files()
        files[".env"] = "SECRET=value"
        with self.assertRaisesRegex(ValueError, "incomplete or unexpected"):
            encode_initial_project_snapshot(42, "Create a bot", files)

    def test_oversized_file_is_rejected_before_serialization(self):
        files = sample_files()
        files["main.py"] = "x" * (MAX_FILE_BYTES + 1)
        with self.assertRaisesRegex(ValueError, "file exceeds its byte limit"):
            encode_initial_project_snapshot(42, "Create a bot", files)

    def test_aggregate_file_bytes_are_bounded(self):
        files = sample_files()
        files["main.py"] = "x" * 90_000
        files["README.md"] = "y" * 80_000
        with self.assertRaisesRegex(ValueError, "total byte limit"):
            encode_initial_project_snapshot(42, "Create a bot", files)

    def test_duplicate_json_keys_are_rejected(self):
        encoded = encode_initial_project_snapshot(42, "Create a bot", sample_files())
        duplicated = encoded.replace('"version":1', '"version":1,"version":1', 1)
        with self.assertRaisesRegex(ValueError, "duplicate JSON keys"):
            decode_initial_project_snapshot(
                duplicated, order_id=42, task="Create a bot"
            )

    def test_malformed_and_oversized_snapshots_fail_closed(self):
        with self.assertRaisesRegex(ValueError, "not valid JSON"):
            decode_initial_project_snapshot("{", order_id=42, task="Create a bot")
        with self.assertRaisesRegex(ValueError, "not valid JSON"):
            decode_initial_project_snapshot(
                "[" * 2_000 + "]" * 2_000,
                order_id=42,
                task="Create a bot",
            )
        with self.assertRaisesRegex(ValueError, "byte limit"):
            decode_initial_project_snapshot(
                " " * 160_001, order_id=42, task="Create a bot"
            )

    def test_encoder_rejects_unpaired_surrogates(self):
        with self.assertRaisesRegex(ValueError, "task is not valid UTF-8"):
            encode_initial_project_snapshot(42, "Create a bot \ud800", sample_files())

        files = sample_files()
        files["main.py"] = "print('bad')\ud800"
        with self.assertRaisesRegex(ValueError, "file is not valid UTF-8"):
            encode_initial_project_snapshot(42, "Create a bot", files)

    def test_numeric_identity_fields_require_exact_integer_types(self):
        encoded = encode_initial_project_snapshot(42, "Create a bot", sample_files())
        envelope = json.loads(encoded)
        envelope["version"] = 1.0
        with self.assertRaisesRegex(ValueError, "identity or version"):
            decode_initial_project_snapshot(
                json.dumps(envelope), order_id=42, task="Create a bot"
            )

        envelope = json.loads(encoded)
        envelope["order_id"] = 42.0
        with self.assertRaisesRegex(ValueError, "identity or version"):
            decode_initial_project_snapshot(
                json.dumps(envelope), order_id=42, task="Create a bot"
            )

    def test_invalid_unicode_in_serialized_file_fails_closed(self):
        encoded = encode_initial_project_snapshot(42, "Create a bot", sample_files())
        envelope = json.loads(encoded)
        envelope["files"]["main.py"] = "\ud800"
        tampered = json.dumps(envelope)
        with self.assertRaisesRegex(ValueError, "not valid UTF-8"):
            decode_initial_project_snapshot(
                tampered, order_id=42, task="Create a bot"
            )


if __name__ == "__main__":
    unittest.main()
