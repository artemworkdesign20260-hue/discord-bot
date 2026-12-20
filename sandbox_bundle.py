"""Metadata-only validation for untrusted generated-project ZIP bundles.

This module deliberately does not extract files or execute project code. Passing
this check is only permission to continue to a separately isolated extraction
stage; it is not proof that an archive is safe to execute.
"""
from dataclasses import dataclass
import io
import re
import stat
import unicodedata
import zipfile


MAX_ARCHIVE_BYTES = 8 * 1024 * 1024
MAX_ENTRIES = 256
MAX_FILE_BYTES = 4 * 1024 * 1024
MAX_TOTAL_UNCOMPRESSED_BYTES = 16 * 1024 * 1024
MAX_PATH_DEPTH = 8
MAX_PATH_LENGTH = 240
MAX_COMPONENT_LENGTH = 100
MAX_COMPRESSION_RATIO = 1000

_ALLOWED_COMPRESSION = {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}
_DRIVE_PREFIX = re.compile(r"^[A-Za-z]:")


@dataclass(frozen=True)
class BundleEntry:
    """A validated regular-file entry; no file bytes have been extracted."""

    path: str
    size: int
    compressed_size: int


def _normalized_archive_path(raw_path: str, is_directory: bool) -> str:
    if not isinstance(raw_path, str) or not raw_path:
        raise ValueError("ZIP bundle contains an empty path.")
    if "\x00" in raw_path or "\\" in raw_path:
        raise ValueError("ZIP bundle contains a NUL or backslash path.")
    if raw_path.startswith("/") or _DRIVE_PREFIX.match(raw_path):
        raise ValueError("ZIP bundle contains an absolute path.")

    candidate = raw_path[:-1] if is_directory and raw_path.endswith("/") else raw_path
    parts = candidate.split("/")
    if not candidate or any(part in {"", ".", ".."} for part in parts):
        raise ValueError("ZIP bundle contains an unsafe path component.")
    if len(parts) > MAX_PATH_DEPTH:
        raise ValueError("ZIP bundle path exceeds the directory-depth limit.")
    if len(candidate) > MAX_PATH_LENGTH or any(
        len(part) > MAX_COMPONENT_LENGTH for part in parts
    ):
        raise ValueError("ZIP bundle path exceeds the portable path-length limit.")

    for part in parts:
        if ":" in part or part.endswith((" ", ".")):
            raise ValueError("ZIP bundle contains a non-portable path component.")
        if any(ord(char) < 32 or ord(char) == 127 for char in part):
            raise ValueError("ZIP bundle contains a control character in a path.")
        device_stem = part.split(".", 1)[0].rstrip(" .").upper()
        if device_stem in {
            "CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$",
            *(f"COM{index}" for index in range(1, 10)),
            *(f"LPT{index}" for index in range(1, 10)),
        }:
            raise ValueError("ZIP bundle contains a reserved device filename.")

    return unicodedata.normalize("NFC", "/".join(parts))


def validate_zip_bundle(bundle: bytes) -> tuple[BundleEntry, ...]:
    """Validate ZIP metadata with strict limits; never extract or execute files."""
    if not isinstance(bundle, bytes) or not bundle:
        raise ValueError("ZIP bundle must be non-empty bytes.")
    if len(bundle) > MAX_ARCHIVE_BYTES:
        raise ValueError("ZIP bundle exceeds the compressed archive size limit.")

    try:
        archive = zipfile.ZipFile(io.BytesIO(bundle))
    except (zipfile.BadZipFile, OSError, ValueError) as error:
        raise ValueError("ZIP bundle is malformed or unreadable.") from error

    with archive:
        infos = archive.infolist()
        if not infos:
            raise ValueError("ZIP bundle is empty.")
        if len(infos) > MAX_ENTRIES:
            raise ValueError("ZIP bundle exceeds the entry-count limit.")

        seen_paths = set()
        file_paths = set()
        directory_paths = set()
        entries = []
        total_size = 0

        for info in infos:
            if info.flag_bits & 0x1:
                raise ValueError("Encrypted ZIP entries are not supported.")
            if info.compress_type not in _ALLOWED_COMPRESSION:
                raise ValueError("ZIP bundle uses an unsupported compression method.")
            if info.file_size < 0 or info.compress_size < 0:
                raise ValueError("ZIP bundle contains invalid size metadata.")

            is_directory = info.is_dir()
            path = _normalized_archive_path(info.filename, is_directory)
            collision_key = path.casefold()
            if collision_key in seen_paths:
                if (
                    (collision_key in directory_paths and not is_directory)
                    or (collision_key in file_paths and is_directory)
                ):
                    raise ValueError("ZIP bundle path is both a file and a directory.")
                raise ValueError("ZIP bundle contains duplicate or colliding paths.")
            seen_paths.add(collision_key)

            mode = info.external_attr >> 16
            file_type = stat.S_IFMT(mode)
            expected_type = stat.S_IFDIR if is_directory else stat.S_IFREG
            if file_type and file_type != expected_type:
                raise ValueError("ZIP bundle contains a link or special filesystem entry.")
            if is_directory:
                if info.file_size != 0:
                    raise ValueError("ZIP directory entry unexpectedly contains data.")
                directory_paths.add(collision_key)
                continue

            if info.file_size > MAX_FILE_BYTES:
                raise ValueError("ZIP bundle contains a file over the per-file size limit.")
            if info.file_size and not info.compress_size:
                raise ValueError("ZIP bundle contains inconsistent compressed-size metadata.")
            if info.compress_size and info.file_size / info.compress_size > MAX_COMPRESSION_RATIO:
                raise ValueError("ZIP bundle contains an excessive compression ratio.")

            total_size += info.file_size
            if total_size > MAX_TOTAL_UNCOMPRESSED_BYTES:
                raise ValueError("ZIP bundle exceeds the total uncompressed-size limit.")

            file_paths.add(collision_key)
            entries.append(BundleEntry(path, info.file_size, info.compress_size))

        if not entries:
            raise ValueError("ZIP bundle contains no regular files.")

        for path in file_paths:
            if path in directory_paths:
                raise ValueError("ZIP bundle path is both a file and a directory.")
            components = path.split("/")
            for index in range(1, len(components)):
                parent = "/".join(components[:index]).casefold()
                if parent in file_paths:
                    raise ValueError("ZIP bundle file path conflicts with a parent directory.")

        return tuple(sorted(entries, key=lambda entry: entry.path))
