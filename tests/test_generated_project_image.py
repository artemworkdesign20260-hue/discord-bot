import io
import json
from pathlib import Path
import unittest
import zipfile

from generated_project_image import (
    GeneratedImageEvidenceError,
    fetch_generated_project_image_evidence,
)


REPOSITORY = "artemworkdesign20260-hue/grox-projects"
WORKFLOW_REPOSITORY = "artemworkdesign20260-hue/discord-bot"
BRANCH = "generated-projects/order_2001_abcdef"
SHA = "a" * 40
DIGEST = "sha256:" + "b" * 64
IMAGE = f"ghcr.io/artemworkdesign20260-hue/grox-generated-projects@{DIGEST}"


def evidence(**overrides):
    value = {
        "schema_version": 1,
        "repository": REPOSITORY,
        "project_branch": BRANCH,
        "project_commit_sha": SHA,
        "workflow_run_id": 123,
        "run_attempt": 2,
        "image_ref": IMAGE,
        "image_digest": DIGEST,
        "platform": "linux/amd64",
        "sandbox_conclusion": "success",
    }
    value.update(overrides)
    return value


def archive_bytes(value):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("evidence.json", json.dumps(value))
    return stream.getvalue()


class FakeContent:
    def __init__(self, body):
        self.body = body

    async def iter_chunked(self, size):
        for offset in range(0, len(self.body), size):
            yield self.body[offset:offset + size]


class FakeResponse:
    def __init__(self, status, payload=None, body=b"", headers=None):
        self.status = status
        self.payload = payload
        self.body = body
        self.headers = headers or {}
        self.content = FakeContent(body)

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def json(self):
        return self.payload

    async def read(self):
        return self.body


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    def get(self, url, **kwargs):
        self.requests.append((url, kwargs))
        if not self.responses:
            raise AssertionError("unexpected extra HTTP request")
        return self.responses.pop(0)


def artifact(*, download_url=None, run_id=123, expired=False, size=100):
    return {
        "id": 456,
        "name": f"grox-image-evidence-{SHA}",
        "expired": expired,
        "size_in_bytes": size,
        "archive_download_url": download_url or (
            f"https://api.github.com/repos/{WORKFLOW_REPOSITORY}/actions/artifacts/456/zip"
        ),
        "workflow_run": {"id": run_id},
    }


class GeneratedProjectImageWorkflowTests(unittest.TestCase):
    def test_evidence_digest_is_captured_from_the_exact_push_response(self):
        workflow_path = (
            Path(__file__).resolve().parents[1]
            / ".github"
            / "workflows"
            / "generated-project-sandbox.yml"
        )
        workflow = workflow_path.read_text(encoding="utf-8")
        self.assertIn('push_output="$(docker push "$image_name:$PROJECT_COMMIT_SHA" 2>&1)"', workflow)
        self.assertIn("matches = re.findall(", workflow)
        self.assertNotIn("docker buildx imagetools inspect", workflow)


class GeneratedProjectImageEvidenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_accepts_exact_run_artifact_and_digest(self):
        session = FakeSession([
            FakeResponse(200, {"artifacts": [artifact()]}),
            FakeResponse(200, body=archive_bytes(evidence())),
        ])
        result = await fetch_generated_project_image_evidence(
            session, "https://api.github.com", {"Authorization": "Bearer test"},
            REPOSITORY, BRANCH, SHA, 123, 2,
        )
        self.assertEqual(result["image_ref"], IMAGE)
        self.assertEqual(result["image_digest"], DIGEST)
        self.assertEqual(result["artifact_id"], 456)
        self.assertEqual(len(session.requests), 2)

    async def test_rejects_missing_or_ambiguous_artifact(self):
        for artifacts in ([], [artifact(), artifact()]):
            session = FakeSession([FakeResponse(200, {"artifacts": artifacts})])
            with self.subTest(count=len(artifacts)):
                with self.assertRaises(GeneratedImageEvidenceError):
                    await fetch_generated_project_image_evidence(
                        session, "https://api.github.com", {}, REPOSITORY,
                        BRANCH, SHA, 123, 2,
                    )

    async def test_rejects_artifact_from_another_run(self):
        session = FakeSession([
            FakeResponse(200, {"artifacts": [artifact(run_id=999)]}),
        ])
        with self.assertRaises(GeneratedImageEvidenceError):
            await fetch_generated_project_image_evidence(
                session, "https://api.github.com", {}, REPOSITORY,
                BRANCH, SHA, 123, 2,
            )

    async def test_artifact_redirect_uses_trusted_blob_host_without_github_auth(self):
        blob_url = "https://account.blob.core.windows.net/container/evidence.zip?sig=temporary"
        session = FakeSession([
            FakeResponse(200, {"artifacts": [artifact()]}),
            FakeResponse(302, {}, headers={"Location": blob_url}),
            FakeResponse(200, body=archive_bytes(evidence())),
        ])
        result = await fetch_generated_project_image_evidence(
            session, "https://api.github.com", {"Authorization": "Bearer test"},
            REPOSITORY, BRANCH, SHA, 123, 2,
        )
        self.assertEqual(result["image_ref"], IMAGE)
        self.assertFalse(session.requests[1][1]["allow_redirects"])
        self.assertEqual(session.requests[1][1]["headers"], {"Authorization": "Bearer test"})
        self.assertFalse(session.requests[2][1]["allow_redirects"])
        self.assertEqual(session.requests[2][1]["headers"], {})

    async def test_rejects_untrusted_image_artifact_redirect_without_following_it(self):
        session = FakeSession([
            FakeResponse(200, {"artifacts": [artifact()]}),
            FakeResponse(302, {}, headers={"Location": "https://evil.example/evidence.zip"}),
        ])
        with self.assertRaises(GeneratedImageEvidenceError):
            await fetch_generated_project_image_evidence(
                session, "https://api.github.com", {"Authorization": "Bearer test"},
                REPOSITORY, BRANCH, SHA, 123, 2,
            )
        self.assertEqual(len(session.requests), 2)

    async def test_rejects_image_artifact_redirect_loop_after_bounded_hops(self):
        responses = [FakeResponse(200, {"artifacts": [artifact()]})]
        responses.extend(
            FakeResponse(
                302, {}, headers={"Location": f"https://account.blob.core.windows.net/{index}"}
            )
            for index in range(4)
        )
        session = FakeSession(responses)
        with self.assertRaises(GeneratedImageEvidenceError):
            await fetch_generated_project_image_evidence(
                session, "https://api.github.com", {"Authorization": "Bearer test"},
                REPOSITORY, BRANCH, SHA, 123, 2,
            )
        self.assertEqual(len(session.requests), 5)

    async def test_rejects_untrusted_download_host(self):
        session = FakeSession([
            FakeResponse(200, {"artifacts": [artifact(download_url="https://evil.example/evidence.zip")]}),
        ])
        with self.assertRaises(GeneratedImageEvidenceError):
            await fetch_generated_project_image_evidence(
                session, "https://api.github.com", {}, REPOSITORY,
                BRANCH, SHA, 123, 2,
            )
    async def test_rejects_malformed_or_untrusted_download_authorities(self):
        trusted_path = f"/repos/{WORKFLOW_REPOSITORY}/actions/artifacts/456/zip"
        untrusted_urls = (
            f"https://api.github.com:444{trusted_path}",
            f"https://api.github.com:invalid{trusted_path}",
            f"https://user@api.github.com{trusted_path}",
            f"https://user:password@api.github.com{trusted_path}",
            f"https://api.github.com{trusted_path}?redirect=evil",
            f"https://api.github.com{trusted_path}#fragment",
        )
        for download_url in untrusted_urls:
            session = FakeSession([
                FakeResponse(200, {"artifacts": [artifact(download_url=download_url)]}),
            ])
            with self.subTest(download_url=download_url):
                with self.assertRaises(GeneratedImageEvidenceError):
                    await fetch_generated_project_image_evidence(
                        session, "https://api.github.com", {}, REPOSITORY,
                        BRANCH, SHA, 123, 2,
                    )
                self.assertEqual(len(session.requests), 1)

    async def test_rejects_evidence_for_different_commit_or_attempt(self):
        for payload in (
            evidence(project_commit_sha="c" * 40),
            evidence(run_attempt=1),
            evidence(image_digest="sha256:" + "c" * 64),
        ):
            session = FakeSession([
                FakeResponse(200, {"artifacts": [artifact()]}),
                FakeResponse(200, body=archive_bytes(payload)),
            ])
            with self.subTest(payload=payload):
                with self.assertRaises(GeneratedImageEvidenceError):
                    await fetch_generated_project_image_evidence(
                        session, "https://api.github.com", {}, REPOSITORY,
                        BRANCH, SHA, 123, 2,
                    )

    async def test_rejects_boolean_numeric_identity_fields(self):
        for field in ("schema_version", "workflow_run_id", "run_attempt"):
            payload = evidence(**{field: True})
            session = FakeSession([
                FakeResponse(200, {"artifacts": [artifact()]}),
                FakeResponse(200, body=archive_bytes(payload)),
            ])
            with self.subTest(field=field):
                with self.assertRaises(GeneratedImageEvidenceError):
                    await fetch_generated_project_image_evidence(
                        session, "https://api.github.com", {}, REPOSITORY,
                        BRANCH, SHA, 123, 2,
                    )

        # bool is a subclass of int in Python; True must not impersonate run ID 1.
        malformed = artifact(run_id=True)
        session = FakeSession([FakeResponse(200, {"artifacts": [malformed]})])
        with self.assertRaises(GeneratedImageEvidenceError):
            await fetch_generated_project_image_evidence(
                session, "https://api.github.com", {}, REPOSITORY,
                BRANCH, SHA, 1, 2,
            )
        self.assertEqual(len(session.requests), 1)

    async def test_finds_exact_artifact_after_first_page(self):
        fillers = [{"name": f"unrelated-{index}"} for index in range(100)]
        session = FakeSession([
            FakeResponse(200, {"artifacts": fillers}),
            FakeResponse(200, {"artifacts": [artifact()]}),
            FakeResponse(200, body=archive_bytes(evidence())),
        ])
        result = await fetch_generated_project_image_evidence(
            session, "https://api.github.com", {}, REPOSITORY, BRANCH, SHA, 123, 2,
        )
        self.assertEqual(result["artifact_id"], 456)
        self.assertEqual(len(session.requests), 3)
        self.assertEqual(session.requests[0][1]["params"]["page"], "1")
        self.assertEqual(session.requests[1][1]["params"]["page"], "2")

    async def test_rejects_duplicate_exact_artifact_on_later_page(self):
        fillers = [{"name": f"unrelated-{index}"} for index in range(99)]
        first_page = [artifact(), *fillers]
        second_page = [artifact()]
        session = FakeSession([
            FakeResponse(200, {"artifacts": first_page}),
            FakeResponse(200, {"artifacts": second_page}),
        ])
        with self.assertRaises(GeneratedImageEvidenceError):
            await fetch_generated_project_image_evidence(
                session, "https://api.github.com", {}, REPOSITORY, BRANCH, SHA, 123, 2,
            )
        self.assertEqual(len(session.requests), 2)

    async def test_rejects_oversized_stream_even_without_content_length(self):
        session = FakeSession([
            FakeResponse(200, {"artifacts": [artifact()]}),
            FakeResponse(
                200,
                body=archive_bytes(evidence()) + b"x" * 2048,
            ),
        ])
        with self.assertRaises(GeneratedImageEvidenceError):
            await fetch_generated_project_image_evidence(
                session, "https://api.github.com", {}, REPOSITORY,
                BRANCH, SHA, 123, 2, max_archive_bytes=1024,
            )
        self.assertEqual(len(session.requests), 2)

    async def test_rejects_oversized_archive(self):
        session = FakeSession([
            FakeResponse(200, {"artifacts": [artifact(size=2_000_000)]}),
        ])
        with self.assertRaises(GeneratedImageEvidenceError):
            await fetch_generated_project_image_evidence(
                session, "https://api.github.com", {}, REPOSITORY,
                BRANCH, SHA, 123, 2, max_archive_bytes=1_000_000,
            )


if __name__ == "__main__":
    unittest.main()
