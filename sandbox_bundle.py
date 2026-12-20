"""Validate and safely extract untrusted generated-project ZIP bundles.

Extraction writes files into a new private directory using POSIX no-follow
filesystem operations. This module never installs dependencies or executes
project code; successful validation/extraction is not proof that a bundle is
safe to execute.
"""
from dataclasses import dataclass
import io
import os
import re
import shutil
import stat
import struct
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
    """Metadata for a validated regular-file entry in the ZIP bundle."""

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
        len(part) > MAX_COMPONENT_LENGTH
        or len(part.encode("utf-8")) > 255
        for part in parts
    ):
        raise ValueError("ZIP bundle path exceeds the portable path-length limit.")

    for part in parts:
        if ":" in part or part.endswith((" ", ".")):
            raise ValueError("ZIP bundle contains a non-portable path component.")
        if any(unicodedata.category(char) == "Cc" for char in part):
            raise ValueError("ZIP bundle contains a control character in a path.")
        device_stem = part.split(".", 1)[0].rstrip(" .").upper()
        if device_stem in {
            "CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$",
            *(f"COM{index}" for index in range(1, 10)),
            *(f"LPT{index}" for index in range(1, 10)),
            "COM¹", "COM²", "COM³", "LPT¹", "LPT²", "LPT³",
        }:
            raise ValueError("ZIP bundle contains a reserved device filename.")

    return unicodedata.normalize("NFC", "/".join(parts))


def _validate_extra_fields(extra: bytes) -> None:
    """Reject malformed or cross-tool-ambiguous ZIP extra fields."""
    offset = 0
    while offset < len(extra):
        if offset + 4 > len(extra):
            raise ValueError("ZIP bundle contains a truncated extra-field header.")
        field_id, field_size = struct.unpack_from("<HH", extra, offset)
        offset += 4
        if offset + field_size > len(extra):
            raise ValueError("ZIP bundle contains a truncated extra field.")
        if field_id == 0x7075:
            raise ValueError(
                "ZIP Unicode Path extra fields are not supported because "
                "they can make filename interpretation differ between extractors."
            )
        offset += field_size


def _validate_local_extra_fields(bundle: bytes, info: zipfile.ZipInfo) -> None:
    """Inspect local-header extras as well as central-directory extras."""
    offset = info.header_offset
    if offset < 0 or offset + 30 > len(bundle):
        raise ValueError("ZIP bundle contains an invalid local file header.")
    signature = struct.unpack_from("<I", bundle, offset)[0]
    if signature != 0x04034B50:
        raise ValueError("ZIP bundle contains an invalid local file header.")
    local_flags, local_compression = struct.unpack_from("<HH", bundle, offset + 6)
    if local_flags != info.flag_bits:
        raise ValueError("ZIP local and central directory flags do not match.")
    if local_compression != info.compress_type:
        raise ValueError("ZIP local and central directory compression methods do not match.")

    local_crc, local_compressed_size, local_file_size = struct.unpack_from(
        "<III", bundle, offset + 14
    )
    expected_local_values = (
        (local_crc, info.CRC),
        (local_compressed_size, info.compress_size),
        (local_file_size, info.file_size),
    )
    # Bit 3 permits CRC/sizes to be deferred to a data descriptor. When it is
    # clear, the local header must exactly agree with the central directory.
    # When it is set, accept zero placeholders or matching eager values only.
    if local_flags & 0x08:
        if any(actual not in (0, expected) for actual, expected in expected_local_values):
            raise ValueError("ZIP local and central directory size or CRC metadata do not match.")
    elif any(actual != expected for actual, expected in expected_local_values):
        raise ValueError("ZIP local and central directory size or CRC metadata do not match.")

    filename_length, extra_length = struct.unpack_from("<HH", bundle, offset + 26)
    filename_start = offset + 30
    filename_end = filename_start + filename_length
    extra_start = filename_end
    extra_end = extra_start + extra_length
    if extra_end > len(bundle):
        raise ValueError("ZIP bundle contains a truncated local extra field.")

    # The ZIP specification stores the filename in both headers. Reject a
    # mismatch so different readers cannot disagree about the extracted path.
    encoding = "utf-8" if info.flag_bits & 0x800 else "cp437"
    try:
        central_filename = info.orig_filename.encode(encoding)
    except UnicodeEncodeError as error:
        raise ValueError("ZIP bundle contains an unrepresentable filename.") from error
    if bundle[filename_start:filename_end] != central_filename:
        raise ValueError("ZIP local and central directory filenames do not match.")

    _validate_extra_fields(bundle[extra_start:extra_end])


def validate_zip_bundle(bundle: bytes) -> tuple[BundleEntry, ...]:
    """Validate ZIP metadata with strict limits; never extract or execute files."""
    if not isinstance(bundle, bytes) or not bundle:
        raise ValueError("ZIP bundle must be non-empty bytes.")
    if len(bundle) > MAX_ARCHIVE_BYTES:
        raise ValueError("ZIP bundle exceeds the compressed archive size limit.")

    try:
        archive = zipfile.ZipFile(io.BytesIO(bundle))
    except UnicodeDecodeError as error:
        raise ValueError("ZIP bundle contains a filename that is not valid UTF-8.") from error
    except (zipfile.BadZipFile, OSError, ValueError) as error:
        raise ValueError("ZIP bundle is malformed or unreadable.") from error

    with archive:
        try:
            infos = archive.infolist()
        except UnicodeDecodeError as error:
            raise ValueError("ZIP bundle contains a filename that is not valid UTF-8.") from error
        if not infos:
            raise ValueError("ZIP bundle is empty.")
        if len(infos) > MAX_ENTRIES:
            raise ValueError("ZIP bundle exceeds the entry-count limit.")

        seen_paths = set()
        file_paths = set()
        directory_paths = set()
        directory_spellings = {}
        entries = []
        total_size = 0

        for info in infos:
            _validate_extra_fields(info.extra)
            _validate_local_extra_fields(bundle, info)
            if info.flag_bits & 0x1:
                raise ValueError("Encrypted ZIP entries are not supported.")
            if info.compress_type not in _ALLOWED_COMPRESSION:
                raise ValueError("ZIP bundle uses an unsupported compression method.")
            if info.file_size < 0 or info.compress_size < 0:
                raise ValueError("ZIP bundle contains invalid size metadata.")

            is_directory = info.is_dir()
            path = _normalized_archive_path(info.orig_filename, is_directory)
            collision_key = path.casefold()

            # Portable archives must not use two spellings for the same
            # case-insensitive directory prefix, even when the full file paths
            # differ (for example, Foo/a.py and foo/b.py).
            components = path.split("/")
            directory_component_count = len(components) if is_directory else len(components) - 1
            for index in range(1, directory_component_count + 1):
                directory_path = "/".join(components[:index])
                directory_key = directory_path.casefold()
                previous_spelling = directory_spellings.setdefault(directory_key, directory_path)
                if previous_spelling != directory_path:
                    raise ValueError("ZIP bundle contains colliding directory path spellings.")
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
                if info.file_size != 0 or info.compress_size != 0:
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


def _open_directory_chain(root_fd: int, components: list[str]) -> int:
    """Open/create child directories relative to an already trusted directory FD."""
    current_fd = os.dup(root_fd)
    directory_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(
        os, "O_NOFOLLOW", 0
    )
    try:
        for component in components:
            try:
                os.mkdir(component, mode=0o700, dir_fd=current_fd)
            except FileExistsError:
                pass
            next_fd = os.open(component, directory_flags, dir_fd=current_fd)
            os.close(current_fd)
            current_fd = next_fd
        return current_fd
    except Exception:
        os.close(current_fd)
        raise


def _open_directory_path_no_follow(path: str) -> int:
    """Open an absolute directory path component-by-component without symlinks."""
    if not os.path.isabs(path):
        raise ValueError("Trusted parent path must be absolute.")
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    current_fd = os.open(os.path.sep, directory_flags)
    try:
        for component in path.split(os.path.sep):
            if not component:
                continue
            next_fd = os.open(component, directory_flags, dir_fd=current_fd)
            component_mode = os.fstat(next_fd).st_mode
            if component_mode & 0o022 and not component_mode & stat.S_ISVTX:
                os.close(next_fd)
                raise PermissionError(
                    "Extraction path contains a directory writable by other users "
                    "without the sticky bit."
                )
            os.close(current_fd)
            current_fd = next_fd
        return current_fd
    except Exception:
        os.close(current_fd)
        raise


def extract_zip_bundle(bundle: bytes, destination: str | os.PathLike) -> tuple[BundleEntry, ...]:
    """Extract a validated ZIP into a new private directory without following links.

    The destination's parent must be a trusted directory not writable by
    untrusted users. Extraction is POSIX-only and fails closed if the platform
    lacks directory-relative, no-follow filesystem operations. On any failure,
    the newly created destination is removed.
    """
    entries = validate_zip_bundle(bundle)
    required_flags = ("O_DIRECTORY", "O_NOFOLLOW")
    if os.name != "posix" or any(not hasattr(os, flag) for flag in required_flags):
        raise NotImplementedError("Secure ZIP extraction requires POSIX no-follow directory operations.")

    destination_text = os.fspath(destination)
    if not isinstance(destination_text, str) or not destination_text or "\x00" in destination_text:
        raise ValueError("Extraction destination must be a valid filesystem path.")

    parent_path, leaf_name = os.path.split(os.path.abspath(destination_text))
    if leaf_name in {"", ".", ".."}:
        raise ValueError("Extraction destination must name a new directory.")
    parent_fd = _open_directory_path_no_follow(parent_path)
    parent_mode = os.fstat(parent_fd).st_mode
    if parent_mode & 0o022 and not parent_mode & stat.S_ISVTX:
        os.close(parent_fd)
        raise PermissionError(
            "Extraction parent must not be writable by other users unless it is sticky."
        )
    root_fd = None
    created = False
    try:
        os.mkdir(leaf_name, mode=0o700, dir_fd=parent_fd)
        created = True
        root_fd = os.open(
            leaf_name,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
            dir_fd=parent_fd,
        )

        with zipfile.ZipFile(io.BytesIO(bundle)) as archive:
            total_written = 0
            for info in archive.infolist():
                is_directory = info.is_dir()
                normalized_path = _normalized_archive_path(info.orig_filename, is_directory)
                components = normalized_path.split("/")
                if is_directory:
                    directory_fd = _open_directory_chain(root_fd, components)
                    os.close(directory_fd)
                    continue

                parent_fd_for_file = _open_directory_chain(root_fd, components[:-1])
                file_fd = None
                written_for_file = 0
                try:
                    file_flags = (
                        os.O_WRONLY | os.O_CREAT | os.O_EXCL
                        | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
                    )
                    file_fd = os.open(
                        components[-1],
                        file_flags,
                        0o600,
                        dir_fd=parent_fd_for_file,
                    )
                    with archive.open(info, "r") as source:
                        while True:
                            chunk = source.read(64 * 1024)
                            if not chunk:
                                break
                            written_for_file += len(chunk)
                            total_written += len(chunk)
                            if written_for_file > MAX_FILE_BYTES or written_for_file > info.file_size:
                                raise ValueError("ZIP entry expanded beyond its declared or permitted size.")
                            if total_written > MAX_TOTAL_UNCOMPRESSED_BYTES:
                                raise ValueError("ZIP bundle expanded beyond the total size limit.")
                            view = memoryview(chunk)
                            while view:
                                count = os.write(file_fd, view)
                                if count <= 0:
                                    raise OSError("Short write while extracting ZIP entry.")
                                view = view[count:]
                    if written_for_file != info.file_size:
                        raise ValueError("ZIP entry size did not match its declared size.")
                finally:
                    if file_fd is not None:
                        os.close(file_fd)
                    os.close(parent_fd_for_file)
        return entries
    except Exception:
        if created:
            try:
                shutil.rmtree(leaf_name, dir_fd=parent_fd)
            except FileNotFoundError:
                pass
        raise
    finally:
        if root_fd is not None:
            os.close(root_fd)
        os.close(parent_fd)
