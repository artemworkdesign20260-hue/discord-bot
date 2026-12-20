import io
import os
import random
import struct
import stat
import tempfile
import unittest
import zipfile

from sandbox_bundle import (
    MAX_ARCHIVE_BYTES,
    MAX_ENTRIES,
    MAX_FILE_BYTES,
    MAX_TOTAL_UNCOMPRESSED_BYTES,
    BundleEntry,
    extract_zip_bundle,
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


def make_zip_with_invalid_utf8_filename():
    """Build a ZIP with a filename marked UTF-8 but containing invalid bytes."""
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr("safe.py", b"payload")
    bundle = bytearray(stream.getvalue())
    local_header = bundle.find(b"PK\x03\x04")
    central_header = bundle.find(b"PK\x01\x02")
    local_name_length = struct.unpack_from("<H", bundle, local_header + 26)[0]
    central_name_length = struct.unpack_from("<H", bundle, central_header + 28)[0]
    if local_name_length != 7 or central_name_length != 7:
        raise AssertionError("Unexpected ZIP fixture filename length")
    local_name_start = local_header + 30
    central_name_start = central_header + 46
    bundle[local_name_start] = 0xFF
    bundle[central_name_start] = 0xFF
    struct.pack_into("<H", bundle, local_header + 6, 0x800)
    struct.pack_into("<H", bundle, central_header + 8, 0x800)
    return bytes(bundle)


def make_zip_with_local_unicode_path_extra_field():
    """Build a ZIP with Unicode Path metadata only in the local header."""
    extra = struct.pack("<HH", 0x7075, 5) + b"\x01\x00\x00\x00\x00"
    info = zipfile.ZipInfo("safe.py")
    info.extra = extra
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr(info, b"payload")
    bundle = bytearray(stream.getvalue())

    central_header = bundle.find(b"PK\x01\x02")
    central_name_length = struct.unpack_from("<H", bundle, central_header + 28)[0]
    central_extra_length = struct.unpack_from("<H", bundle, central_header + 30)[0]
    central_extra_start = central_header + 46 + central_name_length
    central_extra_end = central_extra_start + central_extra_length
    del bundle[central_extra_start:central_extra_end]
    struct.pack_into("<H", bundle, central_header + 30, 0)

    eocd = bundle.find(b"PK\x05\x06")
    central_size = struct.unpack_from("<I", bundle, eocd + 12)[0]
    struct.pack_into("<I", bundle, eocd + 12, central_size - central_extra_length)
    return bytes(bundle)


def make_zip_with_nul_filename():
    """Build a valid ZIP whose raw filename contains a NUL byte."""
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr("safe.py", b"payload")
    bundle = bytearray(stream.getvalue())
    suffix = b"\x00evil"
    delta = len(suffix)

    local_header = bundle.find(b"PK\x03\x04")
    local_name_length = struct.unpack_from("<H", bundle, local_header + 26)[0]
    local_name_end = local_header + 30 + local_name_length
    bundle[local_name_end:local_name_end] = suffix
    struct.pack_into("<H", bundle, local_header + 26, local_name_length + delta)

    central_header = bundle.find(b"PK\x01\x02")
    central_name_length = struct.unpack_from("<H", bundle, central_header + 28)[0]
    central_name_end = central_header + 46 + central_name_length
    bundle[central_name_end:central_name_end] = suffix
    struct.pack_into("<H", bundle, central_header + 28, central_name_length + delta)

    eocd = bundle.find(b"PK\x05\x06")
    central_offset = struct.unpack_from("<I", bundle, eocd + 16)[0]
    central_size = struct.unpack_from("<I", bundle, eocd + 12)[0]
    struct.pack_into("<I", bundle, eocd + 16, central_offset + delta)
    struct.pack_into("<I", bundle, eocd + 12, central_size + delta)
    return bytes(bundle)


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

    def test_rejects_invalid_utf8_filename_as_value_error(self):
        with self.assertRaisesRegex(ValueError, "not valid UTF-8"):
            validate_zip_bundle(make_zip_with_invalid_utf8_filename())

    def test_rejects_raw_nul_byte_in_filename_before_zipfile_truncates_it(self):
        bundle = make_zip_with_nul_filename()
        with zipfile.ZipFile(io.BytesIO(bundle)) as archive:
            info = archive.infolist()[0]
            self.assertEqual(info.filename, "safe.py")
            self.assertIn("\x00", info.orig_filename)
        with self.assertRaisesRegex(ValueError, "NUL"):
            validate_zip_bundle(bundle)

    def test_rejects_ambiguous_unicode_path_extra_field(self):
        info = zipfile.ZipInfo("safe.py")
        # Info-ZIP Unicode Path (0x7075) can make other extractors interpret
        # a different filename than Python's zipfile implementation.
        info.extra = struct.pack("<HH", 0x7075, 5) + b"\x01\x00\x00\x00\x00"
        bundle = make_zip([("ignored", info)])
        with self.assertRaisesRegex(ValueError, "Unicode Path extra fields"):
            validate_zip_bundle(bundle)

    def test_rejects_unicode_path_extra_field_in_local_header(self):
        bundle = make_zip_with_local_unicode_path_extra_field()
        with zipfile.ZipFile(io.BytesIO(bundle)) as archive:
            self.assertEqual(archive.infolist()[0].extra, b"")
        with self.assertRaisesRegex(ValueError, "Unicode Path extra fields"):
            validate_zip_bundle(bundle)

    def test_rejects_local_central_directory_filename_mismatch(self):
        bundle = bytearray(make_zip([("safe.py", b"payload")]))
        local_header = bundle.find(b"PK\x03\x04")
        self.assertNotEqual(local_header, -1)
        local_name_start = local_header + 30
        # Keep the byte length unchanged while making the local name disagree
        # with the central-directory name.
        bundle[local_name_start] = ord("x")
        with self.assertRaisesRegex(ValueError, "filenames do not match"):
            validate_zip_bundle(bytes(bundle))

    def test_rejects_local_central_directory_flag_mismatch(self):
        bundle = bytearray(make_zip([("safe.py", b"payload")]))
        local_header = bundle.find(bytes((0x50, 0x4b, 0x03, 0x04)))
        self.assertNotEqual(local_header, -1)
        bundle[local_header + 6] ^= 0x08
        with self.assertRaisesRegex(ValueError, "flags do not match"):
            validate_zip_bundle(bytes(bundle))

    def test_rejects_local_central_directory_compression_mismatch(self):
        bundle = bytearray(make_zip([("safe.py", b"payload")]))
        local_header = bundle.find(bytes((0x50, 0x4b, 0x03, 0x04)))
        self.assertNotEqual(local_header, -1)
        bundle[local_header + 8:local_header + 10] = (zipfile.ZIP_BZIP2).to_bytes(2, "little")
        with self.assertRaisesRegex(ValueError, "compression methods do not match"):
            validate_zip_bundle(bytes(bundle))

    def test_rejects_local_central_directory_crc_mismatch(self):
        bundle = bytearray(make_zip([("safe.py", b"payload")]))
        local_header = bundle.find(bytes((0x50, 0x4b, 0x03, 0x04)))
        self.assertNotEqual(local_header, -1)
        struct.pack_into("<I", bundle, local_header + 14, 0x12345678)
        with self.assertRaisesRegex(ValueError, "size or CRC metadata do not match"):
            validate_zip_bundle(bytes(bundle))

    def test_rejects_local_central_directory_compressed_size_mismatch(self):
        bundle = bytearray(make_zip([("safe.py", b"payload")]))
        local_header = bundle.find(bytes((0x50, 0x4b, 0x03, 0x04)))
        self.assertNotEqual(local_header, -1)
        struct.pack_into("<I", bundle, local_header + 18, 99)
        with self.assertRaisesRegex(ValueError, "size or CRC metadata do not match"):
            validate_zip_bundle(bytes(bundle))

    def test_rejects_local_central_directory_file_size_mismatch(self):
        bundle = bytearray(make_zip([("safe.py", b"payload")]))
        local_header = bundle.find(bytes((0x50, 0x4b, 0x03, 0x04)))
        self.assertNotEqual(local_header, -1)
        struct.pack_into("<I", bundle, local_header + 22, 99)
        with self.assertRaisesRegex(ValueError, "size or CRC metadata do not match"):
            validate_zip_bundle(bytes(bundle))

    def test_rejects_backslash_and_control_character_paths(self):
        for name in ("..\\evil.py", "src\\evil.py", "bad\x01name.py", "bad\u0085name.py", "bad\u009fname.py"):
            with self.subTest(name=repr(name)):
                with self.assertRaises(ValueError):
                    validate_zip_bundle(make_zip([(name, b"x")]))

    def test_rejects_casefold_collisions_in_implicit_directory_prefixes(self):
        bundle = make_zip([
            ("Foo/a.py", b"a"),
            ("foo/b.py", b"b"),
        ])
        with self.assertRaisesRegex(ValueError, "colliding directory"):
            validate_zip_bundle(bundle)

    def test_rejects_casefold_collision_between_explicit_directory_and_child(self):
        bundle = make_zip([
            ("Foo/", b""),
            ("foo/main.py", b"code"),
        ])
        with self.assertRaisesRegex(ValueError, "colliding directory"):
            validate_zip_bundle(bundle)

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
            "name:stream", "folder/CON .txt", "COM¹.txt", "COM²",
            "COM³.log", "LPT¹", "LPT².txt", "LPT³",
        ):
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    validate_zip_bundle(make_zip([(name, b"x")]))

    def test_rejects_excessive_path_depth(self):
        name = "/".join(["a"] * 9 + ["file.py"])
        with self.assertRaisesRegex(ValueError, "depth"):
            validate_zip_bundle(make_zip([(name, b"x")]))

    def test_rejects_excessive_path_or_component_length(self):
        for name in (
            "a" * 241,
            "folder/" + "b" * 101,
            "folder/" + ("😀" * 70),
        ):
            with self.subTest(name_length=len(name)):
                with self.assertRaisesRegex(ValueError, "path-length"):
                    validate_zip_bundle(make_zip([(name, b"x")]))

    def test_rejects_directory_entry_with_compressed_payload_metadata(self):
        bundle = bytearray(make_zip([("empty/", b"")]))
        central_header = bundle.find(b"PK\x01\x02")
        self.assertNotEqual(central_header, -1)
        local_header = bundle.find(b"PK\\x03\\x04")
        self.assertNotEqual(local_header, -1)
        bundle[central_header + 20:central_header + 24] = (1).to_bytes(4, "little")
        bundle[local_header + 18:local_header + 22] = (1).to_bytes(4, "little")
        with self.assertRaisesRegex(ValueError, "directory entry unexpectedly contains data"):
            validate_zip_bundle(bytes(bundle))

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

    def test_extracts_regular_files_into_new_private_directory(self):
        bundle = make_zip([
            ("main.py", b"print('hello')"),
            ("src/helper.py", b"VALUE = 42"),
        ])
        with tempfile.TemporaryDirectory() as parent:
            destination = os.path.join(parent, "unpacked")
            entries = extract_zip_bundle(bundle, destination)
            self.assertEqual(len(entries), 2)
            with open(os.path.join(destination, "main.py"), "rb") as source:
                self.assertEqual(source.read(), b"print('hello')")
            with open(os.path.join(destination, "src", "helper.py"), "rb") as source:
                self.assertEqual(source.read(), b"VALUE = 42")
            self.assertEqual(os.stat(destination).st_mode & 0o777, 0o700)
            self.assertEqual(
                os.stat(os.path.join(destination, "main.py")).st_mode & 0o777,
                0o600,
            )

    def test_extraction_allows_sticky_shared_parent(self):
        bundle = make_zip([("main.py", b"safe")])
        with tempfile.TemporaryDirectory() as parent:
            os.chmod(parent, 0o1777)
            destination = os.path.join(parent, "unpacked")
            extract_zip_bundle(bundle, destination)
            with open(os.path.join(destination, "main.py"), "rb") as source:
                self.assertEqual(source.read(), b"safe")

    def test_extraction_rejects_writable_ancestor_even_if_parent_is_private(self):
        bundle = make_zip([("main.py", b"new")])
        with tempfile.TemporaryDirectory() as root:
            unsafe_ancestor = os.path.join(root, "unsafe")
            parent = os.path.join(unsafe_ancestor, "private")
            os.mkdir(unsafe_ancestor)
            os.mkdir(parent, 0o700)
            os.chmod(unsafe_ancestor, 0o777)
            destination = os.path.join(parent, "unpacked")
            with self.assertRaisesRegex(PermissionError, "directory writable by other users"):
                extract_zip_bundle(bundle, destination)
            self.assertFalse(os.path.lexists(destination))

    def test_extraction_rejects_shared_writable_non_sticky_parent(self):
        bundle = make_zip([("main.py", b"new")])
        with tempfile.TemporaryDirectory() as parent:
            os.chmod(parent, 0o777)
            destination = os.path.join(parent, "unpacked")
            with self.assertRaisesRegex(PermissionError, "writable by other users"):
                extract_zip_bundle(bundle, destination)
            self.assertFalse(os.path.lexists(destination))

    def test_extraction_rejects_symlinked_parent_path(self):
        bundle = make_zip([("main.py", b"new")])
        with tempfile.TemporaryDirectory() as parent:
            real_parent = os.path.join(parent, "real")
            os.mkdir(real_parent)
            linked_parent = os.path.join(parent, "linked")
            os.symlink(real_parent, linked_parent)
            destination = os.path.join(linked_parent, "unpacked")
            with self.assertRaises(OSError):
                extract_zip_bundle(bundle, destination)
            self.assertFalse(os.path.lexists(os.path.join(real_parent, "unpacked")))

    def test_extraction_refuses_existing_destination_without_modifying_it(self):
        bundle = make_zip([("main.py", b"new")])
        with tempfile.TemporaryDirectory() as parent:
            destination = os.path.join(parent, "existing")
            os.mkdir(destination)
            sentinel = os.path.join(destination, "keep.txt")
            with open(sentinel, "wb") as target:
                target.write(b"keep")
            with self.assertRaises(FileExistsError):
                extract_zip_bundle(bundle, destination)
            with open(sentinel, "rb") as source:
                self.assertEqual(source.read(), b"keep")

    def test_extraction_removes_partial_output_after_crc_failure(self):
        bundle = bytearray(make_zip([("src/main.py", b"original payload")]))
        central_header = bundle.find(b"PK\x01\x02")
        self.assertNotEqual(central_header, -1)
        local_header = bundle.find(b"PK\\x03\\x04")
        self.assertNotEqual(local_header, -1)
        bundle[central_header + 16] ^= 0xFF
        bundle[local_header + 14] ^= 0xFF
        with tempfile.TemporaryDirectory() as parent:
            destination = os.path.join(parent, "failed")
            with self.assertRaises(zipfile.BadZipFile):
                extract_zip_bundle(bytes(bundle), destination)
            self.assertFalse(os.path.exists(destination))

    def test_extraction_rejects_declared_size_mismatch_and_cleans_up(self):
        bundle = bytearray(make_zip([("src/main.py", b"short")]))
        central_header = bundle.find(b"PK\x01\x02")
        self.assertNotEqual(central_header, -1)
        declared_size = int.from_bytes(bundle[central_header + 24:central_header + 28], "little")
        local_header = bundle.find(b"PK\\x03\\x04")
        self.assertNotEqual(local_header, -1)
        bundle[central_header + 24:central_header + 28] = (declared_size + 1).to_bytes(4, "little")
        bundle[local_header + 22:local_header + 26] = (declared_size + 1).to_bytes(4, "little")
        with tempfile.TemporaryDirectory() as parent:
            destination = os.path.join(parent, "size-mismatch")
            with self.assertRaisesRegex(ValueError, "did not match"):
                extract_zip_bundle(bytes(bundle), destination)
            self.assertFalse(os.path.exists(destination))


if __name__ == "__main__":
    unittest.main()
