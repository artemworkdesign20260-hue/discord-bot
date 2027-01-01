import unittest

from sandbox_artifact_manifest import encode_artifact_manifest
from sandbox_artifact_store import (
    ArtifactIntegrityError,
    ArtifactNotFound,
    TenantArtifactStore,
)


class MemoryImmutableBackend:
    def __init__(self):
        self.objects = {}

    async def put_if_absent(self, object_key, payload):
        if object_key in self.objects:
            return False
        self.objects[object_key] = bytes(payload)
        return True

    async def get(self, object_key):
        value = self.objects.get(object_key)
        return None if value is None else bytes(value)


class TenantArtifactStoreTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.backend = MemoryImmutableBackend()
        self.store = TenantArtifactStore(
            backend=self.backend, key_secret=b"artifact-key-secret-" + b"x" * 32
        )
        self.files = {
            "main.py": "print('isolated')\n",
            "pkg/worker.py": "def run():\n    return 1\n",
        }

    async def test_round_trip_returns_exact_files(self):
        receipt = await self.store.put("tenant-alpha", self.files)
        self.assertEqual(
            await self.store.get("tenant-alpha", receipt.object_key, receipt.artifact_sha256),
            self.files,
        )

    async def test_key_is_opaque_and_does_not_contain_tenant_or_digest(self):
        receipt = await self.store.put("tenant-alpha", self.files)
        self.assertNotIn("tenant-alpha", receipt.object_key)
        self.assertNotIn(receipt.artifact_sha256, receipt.object_key)
        self.assertRegex(receipt.object_key, r"^v1/[0-9a-f]{64}$")

    async def test_cross_tenant_read_is_not_found(self):
        receipt = await self.store.put("tenant-alpha", self.files)
        with self.assertRaises(ArtifactNotFound):
            await self.store.get("tenant-beta", receipt.object_key, receipt.artifact_sha256)

    async def test_caller_cannot_choose_arbitrary_object_key(self):
        receipt = await self.store.put("tenant-alpha", self.files)
        with self.assertRaises(ArtifactNotFound):
            await self.store.get("tenant-alpha", "https://attacker.invalid/object", receipt.artifact_sha256)

    async def test_idempotent_put_preserves_existing_bytes(self):
        first = await self.store.put("tenant-alpha", self.files)
        before = dict(self.backend.objects)
        second = await self.store.put("tenant-alpha", dict(reversed(list(self.files.items()))))
        self.assertEqual(first, second)
        self.assertEqual(self.backend.objects, before)

    async def test_existing_object_with_conflicting_bytes_fails_closed(self):
        receipt = await self.store.put("tenant-alpha", self.files)
        self.backend.objects[receipt.object_key] = encode_artifact_manifest({"main.py": "tampered"})
        with self.assertRaises(ArtifactIntegrityError):
            await self.store.put("tenant-alpha", self.files)

    async def test_tampered_object_is_rejected_on_read(self):
        receipt = await self.store.put("tenant-alpha", self.files)
        self.backend.objects[receipt.object_key] = b"not a manifest"
        with self.assertRaises(ArtifactIntegrityError):
            await self.store.get("tenant-alpha", receipt.object_key, receipt.artifact_sha256)

    async def test_unknown_object_is_not_found(self):
        receipt = await self.store.put("tenant-alpha", self.files)
        del self.backend.objects[receipt.object_key]
        with self.assertRaises(ArtifactNotFound):
            await self.store.get("tenant-alpha", receipt.object_key, receipt.artifact_sha256)

    async def test_invalid_tenant_and_digest_are_rejected(self):
        with self.assertRaises(ValueError):
            await self.store.put("../tenant", self.files)
        with self.assertRaises(ValueError):
            await self.store.get("tenant-alpha", "v1/" + "a" * 64, "Z" * 64)

    async def test_backend_failure_does_not_fall_back_to_local_storage(self):
        class BrokenBackend(MemoryImmutableBackend):
            async def put_if_absent(self, object_key, payload):
                raise OSError("private backend unavailable")
        broken = TenantArtifactStore(backend=BrokenBackend(), key_secret=b"k" * 32)
        with self.assertRaises(OSError):
            await broken.put("tenant-alpha", self.files)


if __name__ == "__main__":
    unittest.main()
