import io
import random
import stat
import unittest
import zipfile

from sandbox_bundle import (
    MAX_ARCHIVE_BYTES,
    MAX_ENTRIES,
    MAX_FILE_BYTES,
    MAX_TOTAL_UNCOMPRESSED_BYTES,
    BundleEntry,
    validate_zip_bundle,
)


def make_zip(entries, compression=zipfile.ZIP_STORED):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", compression=compression) as archive:
        for name, value in entries:
            if isinstance(value, zipfile.ZipInfo):
                archive.writestr(value, b"")
            else:
                archive.writestr(name, value)
    return stream.getvalue()


class SandboxBundleMetadataTests(unittest.TestCase):
    def test_accepts_small_regular_project_bundle(self):
        bundle = make_zip([
            ("main.py", b"print('hello')"),
            ("requirements.txt", b"discord.py==2.5.0"),
            ("src/helper.py", b"VALUE = 1"),
        ])
        result = validate_zip_bundle(bundle)
        self.assertEqual(
            result,
            (
                BundleEntry("main.py", 14, 14),
                BundleEntry("requirements.txt", 17, 17),
                BundleEntry("src/helper.py", 9, 9),
            ),
        )

    def test_rejects_empty_or_non_zip_input(self):
        for value in (b"", b"not a zip"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    validate_zip_bundle(value)

    def test_rejects_non_bytes_input(self):
        with self.assertRaisesRegex(ValueError, "bytes"):
            validate_zip_bundle("not bytes")

    def test_rejects_absolute_and_traversal_paths(self):
        for name in ("/tmp/evil.py", "../evil.py", "src/../../evil.py", "C:/evil.py"):
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    validate_zip_bundle(make_zip([(name, b"x")]))

    def test_rejects_backslash_and_control_character_paths(self):
        for name in ("..\\evil.py", "src\\evil.py", "bad\x01name.py"):
            with self.subTest(name=repr(name)):
                with self.assertRaises(ValueError):
                    validate_zip_bundle(make_zip([(name, b"x")]))

    def test_rejects_duplicate_and_casefold_colliding_paths(self):
        for names in (
            ("main.py", "main.py"),
            ("Main.py", "main.py"),
            ("cafe\u0301.py", "café.py"),
        ):
            with self.subTest(names=names):
                with self.assertRaisesRegex(ValueError, "duplicate|colliding"):
                    validate_zip_bundle(make_zip([(names[0], b"a"), (names[1], b"b")]))

    def test_rejects_symlink_entries(self):
        info = zipfile.ZipInfo("link.py")
        info.create_system = 3
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        with self.assertRaisesRegex(ValueError, "link or special"):
            validate_zip_bundle(make_zip([("ignored", info)]))

    def test_rejects_device_and_fifo_entries(self):
        for file_type in (stat.S_IFCHR, stat.S_IFIFO, stat.S_IFSOCK):
            with self.subTest(file_type=file_type):
                info = zipfile.ZipInfo("special")
                info.create_system = 3
                info.external_attr = (file_type | 0o600) << 16
                with self.assertRaisesRegex(ValueError, "link or special"):
                    validate_zip_bundle(make_zip([("ignored", info)]))

    def test_rejects_reserved_and_nonportable_names(self):
        for name in (
            "CON.txt", "folder/NUL", "trailing./file.py",
            "name:stream", "folder/CON .txt",
        ):
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    validate_zip_bundle(make_zip([(name, b"x")]))

    def test_rejects_excessive_path_depth(self):
        name = "/".join(["a"] * 9 + ["file.py"])
        with self.assertRaisesRegex(ValueError, "depth"):
            validate_zip_bundle(make_zip([(name, b"x")]))

    def test_rejects_excessive_path_or_component_length(self):
        for name in ("a" * 241, "folder/" + "b" * 101):
            with self.subTest(name_length=len(name)):
                with self.assertRaisesRegex(ValueError, "path-length"):
                    validate_zip_bundle(make_zip([(name, b"x")]))

    def test_rejects_directory_only_archives(self):
        with self.assertRaisesRegex(ValueError, "no regular files"):
            validate_zip_bundle(make_zip([("empty/", b"")]))

    def test_rejects_file_directory_prefix_conflict(self):
        with self.assertRaisesRegex(ValueError, "parent directory"):
            validate_zip_bundle(make_zip([("src", b"file"), ("src/main.py", b"code")]))

    def test_rejects_directory_file_collision(self):
        with self.assertRaisesRegex(ValueError, "both a file and a directory"):
            validate_zip_bundle(make_zip([("src", b"file"), ("src/", b"")]))

    def test_rejects_too_many_entries(self):
        bundle = make_zip([(f"file-{index}.txt", b"x") for index in range(MAX_ENTRIES + 1)])
        with self.assertRaisesRegex(ValueError, "entry-count"):
            validate_zip_bundle(bundle)

    def test_rejects_oversized_individual_file(self):
        payload = b"x" * (MAX_FILE_BYTES + 1)
        with self.assertRaisesRegex(ValueError, "per-file"):
            validate_zip_bundle(make_zip([("large.bin", payload)]))

    def test_rejects_oversized_total_uncompressed_data(self):
        # Repeated 8 KiB pseudorandom blocks compress moderately (below the
        # ratio ceiling), keeping the ZIP below its compressed-size limit.
        block = random.Random(42).randbytes(8 * 1024)
        payload = block * (MAX_FILE_BYTES // len(block))
        bundle = make_zip(
            [(f"file-{index}.bin", payload) for index in range(5)],
            compression=zipfile.ZIP_DEFLATED,
        )
        self.assertLess(len(bundle), MAX_ARCHIVE_BYTES)
        self.assertGreater(
            len(payload) * 5, MAX_TOTAL_UNCOMPRESSED_BYTES
        )
        with self.assertRaisesRegex(ValueError, "total uncompressed"):
            validate_zip_bundle(bundle)

    def test_rejects_unsupported_compression(self):
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_BZIP2) as archive:
            archive.writestr("main.py", b"print('hello')")
        with self.assertRaisesRegex(ValueError, "unsupported compression"):
            validate_zip_bundle(stream.getvalue())

    def test_rejects_excessive_compression_ratio(self):
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("repeat.txt", b"A" * 1_000_000)
        with self.assertRaisesRegex(ValueError, "compression ratio"):
            validate_zip_bundle(stream.getvalue())

    def test_rejects_encrypted_entries(self):
        # The encrypted flag is metadata; patch the central-directory and local
        # headers so zipfile sees it without requiring a password implementation.
        bundle = bytearray(make_zip([("secret.txt", b"secret")]))
        local_header = bundle.find(b"PK\x03\x04")
        central_header = bundle.find(b"PK\x01\x02")
        bundle[local_header + 6] |= 1
        bundle[central_header + 8] |= 1
        with self.assertRaisesRegex(ValueError, "Encrypted"):
            validate_zip_bundle(bytes(bundle))

    def test_rejects_archive_over_compressed_size_limit(self):
        # A non-ZIP payload is enough to test the early byte-size gate.
        with self.assertRaisesRegex(ValueError, "compressed archive size"):
            validate_zip_bundle(b"x" * (MAX_ARCHIVE_BYTES + 1))


if __name__ == "__main__":
    unittest.main()
