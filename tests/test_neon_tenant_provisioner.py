import unittest

from neon_tenant_provisioner import (
    NeonProvisioningError,
    NeonProvisioningIdentityError,
    NeonProvisioningReconciliationRequired,
    NeonTenantProjectProvisioner,
    derive_tenant_project_name,
    validate_tenant_project_name,
)


API_KEY = "test-neon-api-key-never-log-this"
ORG_ID = "org-test-123"
REGION_ID = "aws-us-east-2"
TENANT_SECRET = "t" * 48


def project_record(order_id=701, *, org_id=ORG_ID, region_id=REGION_ID):
    return {
        "id": f"project-{order_id}",
        "name": derive_tenant_project_name(order_id, TENANT_SECRET),
        "org_id": org_id,
        "region_id": region_id,
    }


class FakeNeonAPI:
    def __init__(self, *, get_pages=None, post_result=None, post_error=None):
        self.get_pages = list(get_pages or [])
        self.post_result = post_result
        self.post_error = post_error
        self.calls = []

    async def __call__(self, method, url, *, headers, params, payload):
        self.calls.append(
            {
                "method": method,
                "url": url,
                "headers": dict(headers),
                "params": dict(params),
                "payload": payload,
            }
        )
        if method == "GET":
            if self.get_pages:
                return self.get_pages.pop(0)
            return 200, {"projects": [], "pagination": {"cursor": "last"}}
        if method == "POST":
            if self.post_error:
                raise self.post_error
            return self.post_result
        raise AssertionError(f"Unexpected method: {method}")


def provisioner(fake):
    return NeonTenantProjectProvisioner(
        api_key=API_KEY,
        org_id=ORG_ID,
        region_id=REGION_ID,
        request_json=fake,
    )


async def durable_create_intent():
    return True


async def live_create_lease():
    return True


async def provision_with_create(fake):
    return await provisioner(fake).provision_project(
        order_id=701,
        tenant_project_name=derive_tenant_project_name(701, TENANT_SECRET),
        allow_create=True,
        before_create=durable_create_intent,
        ensure_live_lease=live_create_lease,
    )


class NeonTenantProjectProvisionerTests(unittest.IsolatedAsyncioTestCase):
    def test_tenant_name_is_stable_opaque_and_order_scoped(self):
        first = derive_tenant_project_name(701, TENANT_SECRET)
        self.assertEqual(first, derive_tenant_project_name(701, TENANT_SECRET))
        self.assertNotEqual(first, derive_tenant_project_name(702, TENANT_SECRET))
        self.assertRegex(first, r"^grox-order-701-[0-9a-f]{12}$")
        with self.assertRaises(ValueError):
            derive_tenant_project_name(0, TENANT_SECRET)
        with self.assertRaises(ValueError):
            derive_tenant_project_name(701, "short")
        persisted = derive_tenant_project_name(701, TENANT_SECRET)
        self.assertEqual(validate_tenant_project_name(701, persisted), persisted)
        with self.assertRaises(ValueError):
            validate_tenant_project_name(702, persisted)

    async def test_create_uses_explicit_org_region_and_free_pilot_ceilings(self):
        project = project_record()
        fake = FakeNeonAPI(
            get_pages=[(200, {"projects": [], "pagination": {"cursor": "empty"}})],
            post_result=(
                201,
                {
                    "project": project,
                    "branch": {"id": "branch-main"},
                    "operations": [{"id": "operation-create"}],
                    "connection_uris": [
                        {"connection_uri": "postgresql://sensitive-owner-password"}
                    ],
                },
            ),
        )
        result = await provision_with_create(fake)
        self.assertTrue(result.created)
        self.assertEqual(result.project_id, "project-701")
        self.assertEqual(result.branch_id, "branch-main")
        self.assertEqual(result.operation_ids, ("operation-create",))
        self.assertNotIn("sensitive-owner-password", repr(result))
        post = next(call for call in fake.calls if call["method"] == "POST")
        body = post["payload"]["project"]
        self.assertEqual(body["org_id"], ORG_ID)
        self.assertEqual(body["region_id"], REGION_ID)
        self.assertEqual(body["settings"]["quota"]["logical_size_bytes"], 1_073_741_824)
        self.assertEqual(
            body["default_endpoint_settings"]["suspend_timeout_seconds"], 300
        )
        self.assertEqual(post["headers"]["Authorization"], f"Bearer {API_KEY}")

    async def test_project_reconciliation_stops_before_api_call_when_lease_is_lost(self):
        fake = FakeNeonAPI()
        async def lost_lease():
            return False
        with self.assertRaisesRegex(
            NeonProvisioningReconciliationRequired, "lease was lost"
        ):
            await provisioner(fake).provision_project(
                order_id=701,
                tenant_project_name=derive_tenant_project_name(701, TENANT_SECRET),
                ensure_live_lease=lost_lease,
            )
        self.assertEqual(fake.calls, [])

    async def test_project_reconciliation_renews_lease_before_each_page(self):
        full_page = [{"id": f"other-{i}", "name": f"other-{i}"} for i in range(100)]
        fake = FakeNeonAPI(get_pages=[
            (200, {"projects": full_page, "pagination": {"cursor": "next-page"}}),
            (200, {"projects": [project_record()], "pagination": {"cursor": "done"}}),
        ])
        lease_checks = []
        async def live_lease():
            lease_checks.append(True)
            return True
        result = await provisioner(fake).provision_project(
            order_id=701,
            tenant_project_name=derive_tenant_project_name(701, TENANT_SECRET),
            ensure_live_lease=live_lease,
        )
        self.assertEqual(result.project_id, "project-701")
        self.assertEqual(len(lease_checks), 2)
        self.assertEqual(sum(call["method"] == "GET" for call in fake.calls), 2)

    async def test_existing_exact_project_is_reused_without_post(self):
        fake = FakeNeonAPI(
            get_pages=[
                (200, {"projects": [project_record()], "pagination": {"cursor": "done"}})
            ]
        )
        result = await provisioner(fake).provision_project(
            order_id=701, tenant_project_name=derive_tenant_project_name(701, TENANT_SECRET)
        )
        self.assertFalse(result.created)
        self.assertEqual(result.project_id, "project-701")
        self.assertFalse(any(call["method"] == "POST" for call in fake.calls))

    async def test_timeout_reconciles_exact_project_without_second_post(self):
        fake = FakeNeonAPI(
            get_pages=[
                (200, {"projects": [], "pagination": {"cursor": "before"}}),
                (200, {"projects": [project_record()], "pagination": {"cursor": "after"}}),
            ],
            post_error=TimeoutError("do not expose provider exception"),
        )
        result = await provision_with_create(fake)
        self.assertFalse(result.created)
        self.assertEqual(
            sum(call["method"] == "POST" for call in fake.calls), 1
        )

    async def test_ambiguous_create_without_reconciliation_never_retries_post(self):
        fake = FakeNeonAPI(
            get_pages=[
                (200, {"projects": [], "pagination": {"cursor": "before"}}),
                (200, {"projects": [], "pagination": {"cursor": "after"}}),
            ],
            post_error=TimeoutError("private"),
        )
        with self.assertRaises(NeonProvisioningReconciliationRequired):
            await provision_with_create(fake)
        self.assertEqual(sum(call["method"] == "POST" for call in fake.calls), 1)

    async def test_project_with_same_name_but_wrong_org_is_rejected(self):
        fake = FakeNeonAPI(
            get_pages=[
                (
                    200,
                    {
                        "projects": [project_record(org_id="org-other")],
                        "pagination": {"cursor": "done"},
                    },
                )
            ]
        )
        with self.assertRaises(NeonProvisioningIdentityError):
            await provisioner(fake).provision_project(
                order_id=701, tenant_project_name=derive_tenant_project_name(701, TENANT_SECRET)
            )
        self.assertFalse(any(call["method"] == "POST" for call in fake.calls))

    async def test_duplicate_exact_names_fail_closed(self):
        fake = FakeNeonAPI(
            get_pages=[
                (
                    200,
                    {
                        "projects": [project_record(), project_record()],
                        "pagination": {"cursor": "done"},
                    },
                )
            ]
        )
        with self.assertRaises(NeonProvisioningIdentityError):
            await provisioner(fake).provision_project(
                order_id=701, tenant_project_name=derive_tenant_project_name(701, TENANT_SECRET)
            )

    async def test_definitive_client_error_does_not_retry_or_reconcile(self):
        fake = FakeNeonAPI(
            get_pages=[
                (200, {"projects": [], "pagination": {"cursor": "before"}})
            ],
            post_result=(403, {"message": "forbidden"}),
        )
        with self.assertRaisesRegex(NeonProvisioningError, "HTTP 403"):
            await provision_with_create(fake)
        self.assertEqual(sum(call["method"] == "POST" for call in fake.calls), 1)
        self.assertEqual(sum(call["method"] == "GET" for call in fake.calls), 1)

    async def test_durable_create_intent_callback_runs_before_neon_post(self):
        order = []

        async def record_intent():
            order.append("ledger")
            return True

        class OrderedFake(FakeNeonAPI):
            async def __call__(self, method, url, *, headers, params, payload):
                if method == "POST":
                    order.append("neon_post")
                return await super().__call__(
                    method, url, headers=headers, params=params, payload=payload
                )

        fake = OrderedFake(
            get_pages=[
                (200, {"projects": [], "pagination": {"cursor": "before"}})
            ],
            post_result=(201, {"project": project_record(), "branch": {"id": "branch-main"}}),
        )
        result = await provisioner(fake).provision_project(
            order_id=701,
            tenant_project_name=derive_tenant_project_name(701, TENANT_SECRET),
            allow_create=True,
            before_create=record_intent,
            ensure_live_lease=live_create_lease,
        )
        self.assertTrue(result.created)
        self.assertEqual(order, ["ledger", "neon_post"])

    async def test_failed_durable_create_intent_never_sends_post(self):
        async def reject_intent():
            return False

        fake = FakeNeonAPI(
            get_pages=[
                (200, {"projects": [], "pagination": {"cursor": "before"}})
            ],
            post_result=(201, {"project": project_record()}),
        )
        with self.assertRaises(NeonProvisioningReconciliationRequired):
            await provisioner(fake).provision_project(
                order_id=701,
                tenant_project_name=derive_tenant_project_name(701, TENANT_SECRET),
                allow_create=True,
                before_create=reject_intent,
                ensure_live_lease=live_create_lease,
            )
        self.assertFalse(any(call["method"] == "POST" for call in fake.calls))

    async def test_lease_loss_after_intent_blocks_neon_create_post(self):
        fake = FakeNeonAPI(
            get_pages=[
                (200, {"projects": [], "pagination": {"cursor": "before"}})
            ],
            post_result=(201, {"project": project_record()}),
        )
        intent_calls = []
        lease_calls = []

        async def record_intent():
            intent_calls.append(True)
            return True

        async def lost_lease():
            lease_calls.append(True)
            return len(lease_calls) == 1

        with self.assertRaises(NeonProvisioningReconciliationRequired):
            await provisioner(fake).provision_project(
                order_id=701,
                tenant_project_name=derive_tenant_project_name(701, TENANT_SECRET),
                allow_create=True,
                before_create=record_intent,
                ensure_live_lease=lost_lease,
            )
        self.assertEqual(len(intent_calls), 1)
        self.assertEqual(len(lease_calls), 2)
        self.assertFalse(any(call["method"] == "POST" for call in fake.calls))

    async def test_project_creation_is_blocked_without_ledger_intent(self):
        fake = FakeNeonAPI(
            get_pages=[
                (200, {"projects": [], "pagination": {"cursor": "before"}})
            ],
            post_result=(201, {"project": project_record()}),
        )
        with self.assertRaises(NeonProvisioningReconciliationRequired):
            await provisioner(fake).provision_project(
                order_id=701,
                tenant_project_name=derive_tenant_project_name(701, TENANT_SECRET),
            )
        self.assertFalse(any(call["method"] == "POST" for call in fake.calls))


    async def test_repeated_full_page_cursor_fails_closed_before_create(self):
        full_page = [
            {"id": f"other-{index}", "name": f"other-{index}"}
            for index in range(100)
        ]
        fake = FakeNeonAPI(
            get_pages=[
                (200, {"projects": full_page, "pagination": {"cursor": "same"}}),
                (200, {"projects": full_page, "pagination": {"cursor": "same"}}),
            ]
        )
        with self.assertRaisesRegex(NeonProvisioningError, "pagination repeated"):
            await provisioner(fake).provision_project(
                order_id=701, tenant_project_name=derive_tenant_project_name(701, TENANT_SECRET)
            )
        self.assertFalse(any(call["method"] == "POST" for call in fake.calls))

    async def test_final_repeated_cursor_terminates_on_empty_page(self):
        full_page = [
            {"id": f"other-{index}", "name": f"other-{index}"}
            for index in range(100)
        ]
        fake = FakeNeonAPI(
            get_pages=[
                (200, {"projects": full_page, "pagination": {"cursor": "same"}}),
                (200, {"projects": [], "pagination": {"cursor": "same"}}),
            ],
            post_result=(201, {"project": project_record(), "branch": {"id": "branch-main"}}),
        )
        result = await provision_with_create(fake)
        self.assertTrue(result.created)
        self.assertEqual(sum(call["method"] == "GET" for call in fake.calls), 2)
        self.assertEqual(sum(call["method"] == "POST" for call in fake.calls), 1)


    async def test_wait_for_operations_polls_until_finished(self):
        operation_id = "12345678-1234-4234-8234-123456789abc"
        class OperationAPI:
            def __init__(self):
                self.statuses = ["running", "finished"]
                self.calls = []
            async def __call__(self, method, url, *, headers, params, payload):
                self.calls.append((method, url))
                status = self.statuses.pop(0)
                return 200, {"operation": {"id": operation_id, "status": status}}

        api = OperationAPI()
        sleeps = []
        async def fake_sleep(seconds):
            sleeps.append(seconds)
        result = await provisioner(api).wait_for_operations(
            project_id="project-701",
            operation_ids=[operation_id],
            poll_interval_seconds=0.1,
            sleep=fake_sleep,
        )
        self.assertEqual(result, ("finished",))
        self.assertEqual(len(api.calls), 2)
        self.assertEqual(sleeps, [0.1])
        self.assertTrue(all(call[0] == "GET" for call in api.calls))

    async def test_wait_for_operations_renews_lease_before_each_poll_round(self):
        operation_id = "12345678-1234-4234-8234-123456789abc"
        class OperationAPI:
            def __init__(self):
                self.statuses = ["running", "finished"]
                self.calls = 0
            async def __call__(self, method, url, *, headers, params, payload):
                self.calls += 1
                return 200, {"operation": {"id": operation_id, "status": self.statuses.pop(0)}}

        api = OperationAPI()
        lease_checks = []
        async def live_lease():
            lease_checks.append(True)
            return True
        async def fake_sleep(_seconds):
            return None
        result = await provisioner(api).wait_for_operations(
            project_id="project-701",
            operation_ids=[operation_id],
            poll_interval_seconds=0.1,
            sleep=fake_sleep,
            ensure_live_lease=live_lease,
        )
        self.assertEqual(result, ("finished",))
        self.assertEqual(api.calls, 2)
        self.assertEqual(len(lease_checks), 2)

    async def test_wait_for_operations_stops_before_poll_when_lease_is_lost(self):
        operation_id = "12345678-1234-4234-8234-123456789abc"
        fake = FakeNeonAPI()
        async def lost_lease():
            return False
        with self.assertRaisesRegex(
            NeonProvisioningReconciliationRequired, "lease was lost"
        ):
            await provisioner(fake).wait_for_operations(
                project_id="project-701",
                operation_ids=[operation_id],
                ensure_live_lease=lost_lease,
            )
        self.assertEqual(fake.calls, [])

    async def test_wait_for_operations_reconciles_if_lease_check_fails(self):
        operation_id = "12345678-1234-4234-8234-123456789abc"
        fake = FakeNeonAPI()
        async def broken_lease_check():
            raise RuntimeError("private database detail")
        with self.assertRaisesRegex(
            NeonProvisioningReconciliationRequired, "could not be verified"
        ) as raised:
            await provisioner(fake).wait_for_operations(
                project_id="project-701",
                operation_ids=[operation_id],
                ensure_live_lease=broken_lease_check,
            )
        self.assertNotIn("private database detail", str(raised.exception))
        self.assertEqual(fake.calls, [])

    async def test_wait_for_operations_rejects_failed_and_unknown_statuses(self):
        operation_id = "12345678-1234-4234-8234-123456789abc"
        for status in ("failed", "mystery"):
            class OperationAPI:
                async def __call__(self, method, url, *, headers, params, payload):
                    return 200, {"operation": {"id": operation_id, "status": status}}
            with self.subTest(status=status):
                with self.assertRaises(NeonProvisioningError):
                    await provisioner(OperationAPI()).wait_for_operations(
                        project_id="project-701",
                        operation_ids=[operation_id],
                    )

    async def test_wait_for_operations_times_out_without_claiming_readiness(self):
        operation_id = "12345678-1234-4234-8234-123456789abc"
        class OperationAPI:
            async def __call__(self, method, url, *, headers, params, payload):
                return 200, {"operation": {"id": operation_id, "status": "running"}}
        with self.assertRaises(NeonProvisioningReconciliationRequired):
            await provisioner(OperationAPI()).wait_for_operations(
                project_id="project-701",
                operation_ids=[operation_id],
                timeout_seconds=1,
                poll_interval_seconds=1,
            )

    async def test_wait_for_operations_rejects_mismatched_operation_identity(self):
        operation_id = "12345678-1234-4234-8234-123456789abc"
        class OperationAPI:
            async def __call__(self, method, url, *, headers, params, payload):
                return 200, {"operation": {"id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", "status": "finished"}}
        with self.assertRaises(NeonProvisioningIdentityError):
            await provisioner(OperationAPI()).wait_for_operations(
                project_id="project-701",
                operation_ids=[operation_id],
            )

    async def test_wait_for_operations_empty_list_is_immediate_and_validates_ids(self):
        fake = FakeNeonAPI()
        instance = provisioner(fake)
        self.assertEqual(await instance.wait_for_operations(
            project_id="project-701", operation_ids=[]
        ), ())
        with self.assertRaises(ValueError):
            await instance.wait_for_operations(
                project_id="project-701", operation_ids=["not-an-id"]
            )
        self.assertEqual(fake.calls, [])


if __name__ == "__main__":
    unittest.main()
