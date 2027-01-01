import unittest

from isolated_generated_project_qa import artifact_sha256
from sandbox_artifact_manifest import (
    decode_artifact_manifest,
    encode_artifact_manifest,
)


class SandboxArtifactManifestTests(unittest.TestCase):
    def setUp(self):
        self.files = {
            "main.py": "print('hello')\n",
            "pkg/__init__.py": "",
            "pkg/worker.py": "def run():\n    return True\n",
        }
        self.digest = artifact_sha256(self.files)
        self.payload = encode_artifact_manifest(self.files)

    def test_round_trip_preserves_exact_files_and_digest(self):
        self.assertEqual(decode_artifact_manifest(self.payload, self.digest), self.files)

    def test_encoding_is_deterministic_independent_of_mapping_order(self):
        reversed_files = dict(reversed(list(self.files.items())))
        self.assertEqual(encode_artifact_manifest(reversed_files), self.payload)

    def test_digest_mismatch_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "digest"):
            decode_artifact_manifest(self.payload, "b" * 64)

    def test_corrupted_payload_is_rejected(self):
        corrupted = bytearray(self.payload)
        corrupted[-1] ^= 1
        with self.assertRaisesRegex(ValueError, "digest"):
            decode_artifact_manifest(bytes(corrupted), self.digest)

    def test_truncated_payload_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "truncated|size"):
            decode_artifact_manifest(self.payload[:-1], self.digest)

    def test_trailing_bytes_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "trailing"):
            decode_artifact_manifest(self.payload + b"x", self.digest)

    def test_invalid_magic_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "magic"):
            decode_artifact_manifest(b"BADMAGIC" + self.payload[8:], self.digest)

    def test_non_bytes_payload_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "must be bytes"):
            decode_artifact_manifest("not bytes", self.digest)

    def test_empty_manifest_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "at least one"):
            encode_artifact_manifest({})

    def test_duplicate_or_unsorted_paths_are_rejected(self):
        # A two-entry manifest with equal path names is structurally invalid.
        from struct import pack
        payload = (
            b"GROXQA1\\x00" + pack(">I", 2)
            + pack(">II", 4, 1) + b"a.pyx"
            + pack(">II", 4, 1) + b"a.pyy"
        )
        with self.assertRaisesRegex(ValueError, "sorted"):
            decode_artifact_manifest(payload, self.digest)

    def test_manifest_reuses_project_path_validation(self):
        with self.assertRaisesRegex(ValueError, "invalid path"):
            encode_artifact_manifest({"../escape.py": "bad"})


if __name__ == "__main__":
    unittest.main()
