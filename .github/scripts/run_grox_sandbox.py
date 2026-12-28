#!/usr/bin/env python3
"""Run a generated Discord bot self-test in a disposable, network-isolated container."""
from __future__ import annotations

import os
from pathlib import Path
import resource
import subprocess
import sys
import tempfile
import uuid
import stat


REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPOSITORY_ROOT))

from project_generation import _requirements  # noqa: E402


MAX_PROJECT_BYTES = 5 * 1024 * 1024
MAX_WHEELHOUSE_BYTES = 512 * 1024 * 1024
DOCKER_IMAGE = (
    "python:3.12-slim@sha256:"
    "df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76"
)
PIP_DOWNLOAD_TIMEOUT = 120
CONTAINER_TIMEOUT = 180
MAX_CAPTURE_BYTES = 2 * 1024 * 1024


def validate_project_directory(project_dir: Path, generated_root: Path) -> tuple[str, str]:
    """Accept only a regular generated project tree with the generator's exact lock."""
    generated_root = Path(generated_root).resolve(strict=True)
    raw_project_dir = Path(project_dir)
    try:
        relative_project = raw_project_dir.relative_to(generated_root)
    except ValueError as error:
        raise ValueError("Generated project path escaped its checkout root.") from error
    if not relative_project.parts:
        raise ValueError("Generated project path is empty.")
    project_cursor = generated_root
    for part in relative_project.parts:
        project_cursor = project_cursor / part
        if project_cursor.is_symlink():
            raise ValueError("Generated project path contains a symbolic link.")
    project_dir = project_cursor.resolve(strict=True)
    if not project_dir.is_relative_to(generated_root) or not project_dir.is_dir():
        raise ValueError("Generated project directory is not a regular directory.")

    total_bytes = 0
    for root, dirs, files in os.walk(project_dir, followlinks=False):
        root_path = Path(root)
        for name in dirs + files:
            candidate = root_path / name
            if candidate.is_symlink():
                raise ValueError("Generated project contains a symbolic link.")
            mode = candidate.lstat().st_mode
            if name in files:
                if not stat.S_ISREG(mode):
                    raise ValueError("Generated project contains a non-regular file.")
                total_bytes += candidate.stat().st_size
                if total_bytes > MAX_PROJECT_BYTES:
                    raise ValueError("Generated project exceeds the sandbox size limit.")
            elif not stat.S_ISDIR(mode):
                raise ValueError("Generated project contains a non-directory entry.")

    main_path = project_dir / "main.py"
    requirements_path = project_dir / "requirements.txt"
    if (
        not main_path.is_file()
        or main_path.is_symlink()
        or not requirements_path.is_file()
        or requirements_path.is_symlink()
    ):
        raise ValueError("Generated project must contain regular main.py and requirements.txt files.")

    source = main_path.read_text(encoding="utf-8")
    requirements = requirements_path.read_text(encoding="utf-8")
    expected_requirements = _requirements(source)
    if requirements != expected_requirements:
        raise ValueError(
            "Generated requirements do not exactly match the trusted dependency map."
        )
    return source, requirements


def write_hashed_lock(report_path: Path, lock_path: Path) -> int:
    import json
    import re

    report = json.loads(Path(report_path).read_text(encoding="utf-8"))
    installs = report.get("install")
    if not isinstance(installs, list) or not installs:
        raise RuntimeError("Dependency resolution report is empty or invalid.")
    locked = {}
    for item in installs:
        metadata = item.get("metadata") if isinstance(item, dict) else None
        download = item.get("download_info") if isinstance(item, dict) else None
        archive = download.get("archive_info") if isinstance(download, dict) else None
        hashes = archive.get("hashes") if isinstance(archive, dict) else None
        name = metadata.get("name") if isinstance(metadata, dict) else None
        version = metadata.get("version") if isinstance(metadata, dict) else None
        digest = hashes.get("sha256") if isinstance(hashes, dict) else None
        if not all(isinstance(value, str) and value for value in (name, version, digest)):
            raise RuntimeError("Dependency report lacks a package name, version, or SHA-256 hash.")
        normalized = re.sub(r"[-_.]+", "-", name).lower()
        if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", normalized):
            raise RuntimeError("Dependency report contains an invalid package name.")
        if not re.fullmatch(r"[A-Za-z0-9.!+_-]+", version):
            raise RuntimeError("Dependency report contains an invalid package version.")
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise RuntimeError("Dependency report contains an invalid SHA-256 hash.")
        requirement = f"{normalized}=={version}"
        if requirement in locked and locked[requirement] != digest:
            raise RuntimeError("Dependency report contains conflicting hashes.")
        locked[requirement] = digest
    lines = [
        f"{requirement} --hash=sha256:{locked[requirement]}"
        for requirement in sorted(locked)
    ]
    Path(lock_path).write_text("\n".join(lines) + "\n", encoding="utf-8")
    return len(lines)


def validate_wheelhouse(wheelhouse: Path) -> int:
    """Accept only regular wheel files and enforce the aggregate download limit."""
    items = list(Path(wheelhouse).iterdir())
    if not items:
        raise RuntimeError("Offline dependency wheelhouse is empty.")
    total_bytes = 0
    for item in items:
        if item.is_symlink() or not item.is_file() or item.suffix != ".whl":
            raise RuntimeError("Offline dependency wheelhouse contains an unexpected entry.")
        total_bytes += item.stat().st_size
        if total_bytes > MAX_WHEELHOUSE_BYTES:
            raise RuntimeError("Offline dependency wheelhouse exceeds its size limit.")
    return total_bytes


def _run(command: list[str], *, timeout: int, output=None, cwd=None) -> subprocess.CompletedProcess:
    return subprocess.run(
        command,
        cwd=cwd,
        check=False,
        text=True,
        stdout=output if output is not None else subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=timeout,
    )


def _tail(path, limit: int = 12000) -> str:
    path.seek(0, os.SEEK_END)
    size = path.tell()
    path.seek(max(0, size - limit))
    return path.read(limit).decode("utf-8", errors="replace")


def _limit_log_file() -> None:
    resource.setrlimit(
        resource.RLIMIT_FSIZE,
        (MAX_CAPTURE_BYTES, MAX_CAPTURE_BYTES),
    )


def run_project_self_test(project_dir: Path, generated_root: Path) -> None:
    """Download wheels without installing them on the host; install/run only offline in Docker."""
    _, requirements = validate_project_directory(project_dir, generated_root)

    with tempfile.TemporaryDirectory(prefix="grox-sandbox-") as temp_dir:
        temp_root = Path(temp_dir)
        wheelhouse = temp_root / "wheelhouse"
        # The sandbox runs as UID 65532 and needs read/traverse access only.
        wheelhouse.mkdir(mode=0o755)
        # Dependency resolution and downloads run inside the exact pinned image.
        # Generated project source is deliberately not mounted into this networked phase.
        work_root = temp_root / "dependency-work"
        work_root.mkdir(mode=0o777)
        work_root.chmod(0o777)
        wheelhouse.mkdir(mode=0o777)
        wheelhouse.chmod(0o777)
        requirements_file = work_root / "requirements.txt"
        requirements_file.write_text(requirements, encoding="utf-8")
        report_file = work_root / "dependency-report.json"
        lock_file = work_root / "requirements.lock"

        pull = _run(["docker", "pull", DOCKER_IMAGE], timeout=PIP_DOWNLOAD_TIMEOUT)
        if pull.returncode != 0:
            raise RuntimeError("Could not pull the pinned Python sandbox runtime image.")

        dependency_container = "grox-deps-" + uuid.uuid4().hex
        dependency_limits = [
            "docker", "run", "--rm", "--init",
            "--name", dependency_container,
            "--network", "bridge",
            "--read-only",
            "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges",
            "--pids-limit", "64",
            "--memory", "768m",
            "--memory-swap", "768m",
            "--cpus", "1",
            "--ulimit", "nofile=256:256",
            "--ulimit", "core=0:0",
            "--user", "65532:65532",
            "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=256m,mode=1777",
            "--mount", f"type=bind,src={work_root},dst=/work,rw",
            "--workdir", "/work",
            "--env", "HOME=/tmp",
            "--env", "PIP_CACHE_DIR=/tmp/pip-cache",
            "--env", "PIP_DISABLE_PIP_VERSION_CHECK=1",
            "--env", "PYTHONDONTWRITEBYTECODE=1",
            DOCKER_IMAGE,
            "sh", "-lc",
        ]
        try:
            resolution = _run(
                dependency_limits + [
                    "/usr/local/bin/python -m pip install --dry-run --ignore-installed "
                    "--only-binary=:all: --disable-pip-version-check --no-cache-dir "
                    "--no-input --retries 1 --timeout 15 "
                    "--report /work/dependency-report.json -r /work/requirements.txt"
                ],
                timeout=PIP_DOWNLOAD_TIMEOUT,
                cwd=REPOSITORY_ROOT,
            )
            if resolution.returncode != 0:
                output = (resolution.stdout or "")[-12000:]
                raise RuntimeError(
                    "Could not resolve a complete hashed dependency lock in the pinned container; "
                    "no generated code was executed.\\n" + output
                )
            write_hashed_lock(report_file, lock_file)

            download_command = [
                "docker", "run", "--rm", "--init",
                "--name", dependency_container,
                "--network", "bridge",
                "--read-only",
                "--cap-drop", "ALL",
                "--security-opt", "no-new-privileges",
                "--pids-limit", "64",
                "--memory", "768m",
                "--memory-swap", "768m",
                "--cpus", "1",
                "--ulimit", "nofile=256:256",
                "--ulimit", "core=0:0",
                "--user", "65532:65532",
                "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=256m,mode=1777",
                "--mount", f"type=bind,src={lock_file},dst=/requirements.lock,readonly",
                "--mount", f"type=bind,src={wheelhouse},dst=/wheelhouse,rw",
                "--workdir", "/tmp",
                "--env", "HOME=/tmp",
                "--env", "PIP_CACHE_DIR=/tmp/pip-cache",
                "--env", "PIP_DISABLE_PIP_VERSION_CHECK=1",
                "--env", "PYTHONDONTWRITEBYTECODE=1",
                DOCKER_IMAGE,
                "sh", "-lc",
                "/usr/local/bin/python -m pip download --only-binary=:all: "
                "--require-hashes --disable-pip-version-check --no-cache-dir "
                "--no-input --retries 1 --timeout 15 --dest /wheelhouse "
                "-r /requirements.lock",
            ]
            download = _run(
                download_command,
                timeout=PIP_DOWNLOAD_TIMEOUT,
                cwd=REPOSITORY_ROOT,
            )
            if download.returncode != 0:
                output = (download.stdout or "")[-12000:]
                raise RuntimeError(
                    "Could not download the exact SHA-256-locked wheelhouse in the pinned container; "
                    "no generated code was executed.\\n" + output
                )
        finally:
            subprocess.run(
                ["docker", "rm", "-f", dependency_container],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=10,
            )

        validate_wheelhouse(wheelhouse)

        pull = _run(["docker", "pull", DOCKER_IMAGE], timeout=PIP_DOWNLOAD_TIMEOUT)
        if pull.returncode != 0:
            raise RuntimeError("Could not pull the pinned Python sandbox runtime image.")

        container_name = "grox-sandbox-" + uuid.uuid4().hex
        container_command = [
            "docker", "run", "--rm", "--init",
            "--name", container_name,
            "--network", "none",
            "--read-only",
            "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges",
            "--pids-limit", "64",
            "--memory", "768m",
            "--memory-swap", "768m",
            "--cpus", "1",
            "--ulimit", "nofile=256:256",
            "--ulimit", "core=0:0",
            "--user", "65532:65532",
            "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=256m,mode=1777",
            "--mount", f"type=bind,src={project_dir},dst=/src,readonly",
            "--mount", f"type=bind,src={wheelhouse},dst=/wheelhouse,readonly",
            "--mount", f"type=bind,src={lock_file},dst=/requirements.lock,readonly",
            "--workdir", "/tmp",
            "--env", "HOME=/tmp",
            "--env", "PIP_CACHE_DIR=/tmp/pip-cache",
            "--env", "PIP_DISABLE_PIP_VERSION_CHECK=1",
            "--env", "PYTHONDONTWRITEBYTECODE=1",
            "--env", "DISCORD_TOKEN=grox-sandbox-dummy-discord-token",
            "--env", "GROQ_API_KEY=grox-sandbox-dummy-groq-key",
            "--env", "DATABASE_URL=postgresql://sandbox:sandbox@127.0.0.1:5432/sandbox",
            DOCKER_IMAGE,
            "sh", "-lc",
            (
                "set -eu; "
                "python -m venv /tmp/venv; "
                "/tmp/venv/bin/python -m pip install --no-index --require-hashes "
                "--find-links=/wheelhouse --disable-pip-version-check "
                "--no-input -r /requirements.lock; "
                "/tmp/venv/bin/python -I /src/main.py --self-test"
            ),
        ]

        try:
            with tempfile.TemporaryFile() as output:
                process = subprocess.Popen(
                    container_command,
                    cwd=REPOSITORY_ROOT,
                    stdout=output,
                    stderr=subprocess.STDOUT,
                    preexec_fn=_limit_log_file,
                )
                try:
                    return_code = process.wait(timeout=CONTAINER_TIMEOUT)
                except subprocess.TimeoutExpired as error:
                    subprocess.run(
                        ["docker", "kill", container_name],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        check=False,
                        timeout=10,
                    )
                    process.wait(timeout=15)
                    raise TimeoutError(
                        "Generated self-test exceeded the 180-second sandbox limit."
                    ) from error

                if return_code != 0:
                    raise RuntimeError(
                        "Generated Discord bot self-test failed inside the isolated container.\n"
                        + _tail(output)
                    )
        finally:
            subprocess.run(
                ["docker", "rm", "-f", container_name],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=10,
            )


def main() -> int:
    generated_root = REPOSITORY_ROOT / "generated-source"
    relative_project = os.environ.get("PROJECT_PATH", "")
    if (
        not relative_project.startswith("generated_projects/order_")
        or ".." in Path(relative_project).parts
        or Path(relative_project).is_absolute()
    ):
        raise ValueError("Invalid generated project path supplied to sandbox runner.")
    project_dir = generated_root / relative_project
    run_project_self_test(project_dir, generated_root)
    print("Grox sandbox self-test passed.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as error:
        print(f"Grox sandbox self-test failed: {type(error).__name__}: {error}", file=sys.stderr)
        raise SystemExit(1)
