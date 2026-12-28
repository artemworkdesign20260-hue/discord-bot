import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from project_generation import _requirements


SCRIPT_PATH = (
    Path(__file__).resolve().parents[1]
    / ".github"
    / "scripts"
    / "run_grox_sandbox.py"
)
SPEC = importlib.util.spec_from_file_location("grox_sandbox_script", SCRIPT_PATH)
SANDBOX_SCRIPT = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(SANDBOX_SCRIPT)


class SandboxRuntimeValidationTests(unittest.TestCase):
    def make_project(self, root):
        project = root / "generated_projects" / "order_1049_f9ffcb"
        project.mkdir(parents=True)
        source = "import discord\nfrom aiohttp import web\n"
        (project / "main.py").write_text(source, encoding="utf-8")
        (project / "requirements.txt").write_text(
            _requirements(source), encoding="utf-8"
        )
        (project / "README.md").write_text("# Bot\n", encoding="utf-8")
        return project

    def test_numpy_and_opencv_pins_are_compatible(self):
        requirements = _requirements("import numpy\nimport cv2\n")
        self.assertIn("numpy==2.2.6", requirements)
        self.assertIn("opencv-python-headless==4.12.0.88", requirements)
        self.assertNotIn("numpy==2.3.5", requirements)

    def test_accepts_generated_project_with_exact_trusted_requirements(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            project = self.make_project(root)
            source, requirements = SANDBOX_SCRIPT.validate_project_directory(
                project, root
            )
            self.assertIn("import discord", source)
            self.assertEqual(requirements, _requirements(source))

    def test_rejects_requirements_not_matching_trusted_generator(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            project = self.make_project(root)
            (project / "requirements.txt").write_text(
                "discord.py==2.7.1\n--index-url https://attacker.invalid\n",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "trusted dependency map"):
                SANDBOX_SCRIPT.validate_project_directory(project, root)

    def test_rejects_project_outside_checkout_root(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            project = self.make_project(root)
            outside = root.parent / (root.name + "-outside")
            outside.mkdir()
            try:
                with self.assertRaisesRegex(ValueError, "escaped"):
                    SANDBOX_SCRIPT.validate_project_directory(outside, root)
            finally:
                outside.rmdir()

    def test_rejects_symlinked_project_file(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            project = self.make_project(root)
            target = project / "main.py"
            target.unlink()
            target.symlink_to(project / "requirements.txt")
            with self.assertRaisesRegex(ValueError, "symbolic link"):
                SANDBOX_SCRIPT.validate_project_directory(project, root)

    def test_rejects_symlinked_project_directory(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            project = self.make_project(root)
            parent = root / "generated_projects"
            project.rename(parent / "actual")
            (parent / "order_1049_f9ffcb").symlink_to(
                parent / "actual", target_is_directory=True
            )
            with self.assertRaisesRegex(ValueError, "symbolic link"):
                SANDBOX_SCRIPT.validate_project_directory(
                    parent / "order_1049_f9ffcb", root
                )

    def test_hashed_lock_contains_every_resolved_package_and_digest(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            report = root / "report.json"
            lock = root / "requirements.lock"
            report.write_text(json.dumps({
                "install": [
                    {
                        "metadata": {"name": "Discord.py", "version": "2.7.1"},
                        "download_info": {"archive_info": {"hashes": {"sha256": "a" * 64}}},
                    },
                    {
                        "metadata": {"name": "aiohttp", "version": "3.14.5"},
                        "download_info": {"archive_info": {"hashes": {"sha256": "b" * 64}}},
                    },
                ]
            }), encoding="utf-8")
            self.assertEqual(SANDBOX_SCRIPT.write_hashed_lock(report, lock), 2)
            contents = lock.read_text(encoding="utf-8")
            self.assertIn("discord-py==2.7.1 --hash=sha256:" + "a" * 64, contents)
            self.assertIn("aiohttp==3.14.5 --hash=sha256:" + "b" * 64, contents)
            self.assertEqual(contents.count("\n"), 2)

    def test_hashed_lock_fails_closed_without_sha256(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            report = root / "report.json"
            lock = root / "requirements.lock"
            report.write_text(json.dumps({
                "install": [{
                    "metadata": {"name": "aiohttp", "version": "3.14.5"},
                    "download_info": {"archive_info": {"hashes": {}}},
                }]
            }), encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "SHA-256"):
                SANDBOX_SCRIPT.write_hashed_lock(report, lock)

    def test_wheelhouse_accepts_only_regular_wheels(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            wheelhouse = Path(temp_dir)
            (wheelhouse / "discord.py.whl").write_bytes(b"wheel")
            (wheelhouse / "aiohttp.whl").write_bytes(b"wheel-data")
            self.assertEqual(SANDBOX_SCRIPT.validate_wheelhouse(wheelhouse), 15)

    def test_wheelhouse_rejects_non_wheel_entries(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            wheelhouse = Path(temp_dir)
            (wheelhouse / "unexpected.txt").write_text("not a wheel", encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "unexpected entry"):
                SANDBOX_SCRIPT.validate_wheelhouse(wheelhouse)

    def test_wheelhouse_rejects_symlinked_wheels(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            wheelhouse = Path(temp_dir)
            target = wheelhouse / "real.whl"
            target.write_bytes(b"wheel")
            (wheelhouse / "linked.whl").symlink_to(target)
            with self.assertRaisesRegex(RuntimeError, "unexpected entry"):
                SANDBOX_SCRIPT.validate_wheelhouse(wheelhouse)

    def test_wheelhouse_enforces_aggregate_size_limit(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            wheelhouse = Path(temp_dir)
            (wheelhouse / "first.whl").write_bytes(b"1234")
            (wheelhouse / "second.whl").write_bytes(b"5678")
            with patch.object(SANDBOX_SCRIPT, "MAX_WHEELHOUSE_BYTES", 7):
                with self.assertRaisesRegex(RuntimeError, "size limit"):
                    SANDBOX_SCRIPT.validate_wheelhouse(wheelhouse)

    def test_wheelhouse_rejects_empty_directory(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with self.assertRaisesRegex(RuntimeError, "empty"):
                SANDBOX_SCRIPT.validate_wheelhouse(Path(temp_dir))

    def test_rejects_non_regular_project_entries(self):
        if not hasattr(os, "mkfifo"):
            self.skipTest("FIFO files are not supported on this platform.")
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            project = self.make_project(root)
            os.mkfifo(project / "unexpected-pipe")
            with self.assertRaisesRegex(ValueError, "non-regular"):
                SANDBOX_SCRIPT.validate_project_directory(project, root)


class SandboxWorkflowHardeningTests(unittest.TestCase):
    def make_project(self, root):
        project = root / "generated_projects" / "order_1049_f9ffcb"
        project.mkdir(parents=True)
        source = "import discord\nfrom aiohttp import web\n"
        (project / "main.py").write_text(source, encoding="utf-8")
        (project / "requirements.txt").write_text(
            _requirements(source), encoding="utf-8"
        )
        (project / "README.md").write_text("# Bot\n", encoding="utf-8")
        return project

    def test_workflow_uses_minimal_permissions_and_secretless_checkout(self):
        workflow = (
            Path(__file__).resolve().parents[1]
            / ".github"
            / "workflows"
            / "grox-sandbox-self-test.yml"
        ).read_text(encoding="utf-8")
        self.assertIn("permissions:\n  contents: read", workflow)
        self.assertIn("persist-credentials: false", workflow)
        self.assertIn("repository_dispatch:", workflow)
        self.assertIn("project_commit", workflow)
        self.assertIn("wheelhouse.mkdir(mode=0o777)", SCRIPT_PATH.read_text(encoding="utf-8"))
        self.assertIn("Verify the exact published commit", workflow)

    def test_sandbox_smoke_workflow_runs_for_stacked_fix_branches(self):
        workflow = (
            Path(__file__).resolve().parents[1]
            / ".github"
            / "workflows"
            / "grox-sandbox-smoke.yml"
        ).read_text(encoding="utf-8")
        self.assertIn('push:\n    branches: [main]', workflow)
        self.assertIn('pull_request:\n    branches: [main, "fix/**"]', workflow)

    def test_timeout_cleanup_preserves_timeout_when_process_exits_during_kill(self):
        class ExitingProcess:
            def __init__(self):
                self.wait_calls = 0
                self.kill_calls = 0

            def wait(self, timeout=None):
                self.wait_calls += 1
                if self.wait_calls == 1:
                    raise SANDBOX_SCRIPT.subprocess.TimeoutExpired("docker run", timeout)
                if self.wait_calls == 2:
                    raise SANDBOX_SCRIPT.subprocess.TimeoutExpired("docker run", timeout)
                raise OSError("process already exited")

            def kill(self):
                self.kill_calls += 1
                raise OSError("process already exited")

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            project = self.make_project(root)
            process = ExitingProcess()
            completed = SANDBOX_SCRIPT.subprocess.CompletedProcess(
                args=["docker"], returncode=0, stdout=""
            )

            def write_lock(_report, lock_path):
                lock_path.write_text("aiohttp==3.14.5 --hash=sha256:" + "a" * 64 + "\n")
                return 1

            with (
                patch.object(SANDBOX_SCRIPT, "_run", return_value=completed),
                patch.object(SANDBOX_SCRIPT, "write_hashed_lock", side_effect=write_lock),
                patch.object(SANDBOX_SCRIPT, "validate_wheelhouse"),
                patch.object(SANDBOX_SCRIPT.subprocess, "Popen", return_value=process),
                patch.object(SANDBOX_SCRIPT, "_remove_container", return_value=True) as cleanup,
                patch.object(SANDBOX_SCRIPT, "CONTAINER_TIMEOUT", 1),
            ):
                with self.assertRaisesRegex(
                    TimeoutError, "Generated self-test exceeded the 180-second sandbox limit"
                ):
                    SANDBOX_SCRIPT.run_project_self_test(project, root)

            self.assertEqual(process.wait_calls, 3)
            self.assertEqual(process.kill_calls, 1)
            self.assertEqual(cleanup.call_count, 3)
            self.assertTrue(cleanup.call_args_list[0].args[0].startswith("grox-deps-"))
            self.assertTrue(cleanup.call_args_list[1].args[0].startswith("grox-sandbox-"))
            self.assertEqual(cleanup.call_args_list[1], cleanup.call_args_list[2])

    def test_timeout_handler_keeps_timeout_error_when_process_exits_during_cleanup(self):
        source = SCRIPT_PATH.read_text(encoding="utf-8")
        self.assertIn("except OSError:", source)
        self.assertIn("except (OSError, subprocess.TimeoutExpired):", source)
        self.assertIn("Generated self-test exceeded the 180-second sandbox limit.", source)

    def test_container_cleanup_does_not_mask_original_failure(self):
        with patch.object(
            SANDBOX_SCRIPT.subprocess,
            "run",
            side_effect=SANDBOX_SCRIPT.subprocess.TimeoutExpired("docker rm", 10),
        ):
            self.assertFalse(SANDBOX_SCRIPT._remove_container("grox-test-timeout"))
        with patch.object(
            SANDBOX_SCRIPT.subprocess,
            "run",
            side_effect=OSError("docker unavailable"),
        ):
            self.assertFalse(SANDBOX_SCRIPT._remove_container("grox-test-error"))

    def test_container_cleanup_reports_success(self):
        completed = SANDBOX_SCRIPT.subprocess.CompletedProcess(
            args=["docker", "rm", "-f", "grox-test"], returncode=0
        )
        with patch.object(SANDBOX_SCRIPT.subprocess, "run", return_value=completed):
            self.assertTrue(SANDBOX_SCRIPT._remove_container("grox-test"))

    def test_runner_pulls_the_pinned_runtime_image_once(self):
        source = SCRIPT_PATH.read_text(encoding="utf-8")
        self.assertEqual(source.count('["docker", "pull", DOCKER_IMAGE]'), 1)

    def test_dependency_workspace_is_writable_by_unprivileged_container_user(self):
        source = SCRIPT_PATH.read_text(encoding="utf-8")
        self.assertIn('work_root.mkdir(mode=0o777)', source)
        self.assertIn('work_root.chmod(0o777)', source)
        self.assertIn('wheelhouse.mkdir(mode=0o777)', source)
        self.assertIn('wheelhouse.chmod(0o777)', source)

    def test_dependency_resolution_uses_pinned_image_without_project_mount(self):
        source = SCRIPT_PATH.read_text(encoding="utf-8")
        self.assertIn('"--network", "bridge"', source)
        self.assertIn("dependency_limits + [", source)
        self.assertIn('"/usr/local/bin/python -m pip install --dry-run', source)
        self.assertIn('"/usr/local/bin/python -m pip download --only-binary=:all: "', source)
        self.assertIn('"--mount", f"type=bind,src={work_root},dst=/work"', source)
        self.assertIn('"--mount", f"type=bind,src={wheelhouse},dst=/wheelhouse"', source)
        self.assertNotIn("dst=/work,rw", source)
        self.assertNotIn("dst=/wheelhouse,rw", source)
        self.assertIn("DOCKER_IMAGE", source)
        project_mount = '"--mount", f"type=bind,src={project_dir},dst=/src,readonly"'
        self.assertEqual(source.count(project_mount), 1)
        self.assertIn('"--network", "none"', source)

    def test_container_runner_has_required_isolation_controls(self):
        source = SCRIPT_PATH.read_text(encoding="utf-8")
        for control in (
            '"--network", "none"',
            '"--read-only"',
            '"--cap-drop", "ALL"',
            '"--security-opt", "no-new-privileges"',
            '"--pids-limit", "64"',
            '"--memory", "768m"',
            '"--memory-swap", "768m"',
            '"--cpus", "1"',
            '"--ulimit", "core=0:0"',
            '"--user", "65532:65532"',
            '"--tmpfs", "/tmp:rw,noexec,nosuid,nodev',
            '"--mount", f"type=bind,src={project_dir},dst=/src,readonly"',
            '"--mount", f"type=bind,src={wheelhouse},dst=/wheelhouse,readonly"',
            "--dry-run --ignore-installed",
            "--report /work/dependency-report.json -r /work/requirements.txt",
            "pip download --only-binary=:all:",
            "--require-hashes --disable-pip-version-check --no-cache-dir",
            '"--mount", f"type=bind,src={lock_file},dst=/requirements.lock,readonly"',
            "--no-index --require-hashes",
            "--find-links=/wheelhouse",
            "--no-input -r /requirements.lock; ",
            "/tmp/venv/bin/python -I /src/main.py --self-test",
        ):
            with self.subTest(control=control):
                self.assertIn(control, source)


if __name__ == "__main__":
    unittest.main()
