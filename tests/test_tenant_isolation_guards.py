import ast
from pathlib import Path
import re
import unittest


class GeneratedTenantIsolationGuardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        source_path = Path(__file__).resolve().parents[1] / "main.py"
        cls.source = source_path.read_text(encoding="utf-8")
        cls.tree = ast.parse(cls.source)
        cls.deploy_function = next(
            node for node in cls.tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "build_and_deploy_software_bot"
        )

    @staticmethod
    def _contains_call(node, function_name):
        return any(
            isinstance(child, ast.Call)
            and isinstance(child.func, ast.Name)
            and child.func.id == function_name
            for child in ast.walk(node)
        )

    @staticmethod
    def _returns_false(node):
        return any(
            isinstance(child, ast.Return)
            and isinstance(child.value, ast.Constant)
            and child.value.value is False
            for child in ast.walk(node)
        )

    def test_bot2_is_blocked_before_generation_tokens_publication_and_render(self):
        statements = self.deploy_function.body
        bot2_guard_index = next(
            index for index, statement in enumerate(statements)
            if isinstance(statement, ast.If)
            and isinstance(statement.test, ast.Name)
            and statement.test.id == "bot2"
            and self._returns_false(statement)
        )
        protected_calls = (
            "generate_software_project",
            "request_generated_discord_token",
            "reserve_generated_discord_token",
            "publish_files_atomically",
            "deploy_project_to_render",
        )
        for function_name in protected_calls:
            call_index = next(
                index for index, statement in enumerate(statements)
                if self._contains_call(statement, function_name)
            )
            with self.subTest(function_name=function_name):
                self.assertLess(bot2_guard_index, call_index)

    def test_groq_dependent_projects_are_blocked_before_token_collection(self):
        statements = self.deploy_function.body
        groq_guard_index = next(
            index for index, statement in enumerate(statements)
            if isinstance(statement, ast.If)
            and self._contains_call(statement.test, "requires_groq_api_key")
            and self._returns_false(statement)
        )
        token_index = next(
            index for index, statement in enumerate(statements)
            if self._contains_call(statement, "request_generated_discord_token")
        )
        publish_index = next(
            index for index, statement in enumerate(statements)
            if self._contains_call(statement, "publish_files_atomically")
        )
        self.assertLess(groq_guard_index, token_index)
        self.assertLess(groq_guard_index, publish_index)

    def test_tenant_provisioning_service_is_not_enabled_in_production_order_flow(self):
        self.assertNotIn("tenant_provisioning_service", self.source)
        self.assertNotIn("provision_tenant_neon_project(", self.source)

    def test_shared_tenant_credentials_are_not_forwarded(self):
        self.assertNotIn('os.getenv("BOT2_DATABASE_URL")', self.source)
        self.assertNotIn('render_env["DATABASE_URL"] = BOT2_DATABASE_URL', self.source)
        self.assertNotIn("GROX_BUILDER_GROQ_API_KEY", self.source)
        self.assertNotIn('render_env["GROQ_API_KEY"]', self.source)


    def test_tenant_provisioning_ledger_persists_identity_without_secrets(self):
        migration_path = (
            Path(__file__).resolve().parents[1]
            / "migrations"
            / "20261231_grox_tenant_database_provisioning.sql"
        )
        migration = migration_path.read_text(encoding="utf-8")
        match = re.search(
            r"CREATE TABLE IF NOT EXISTS public\.grox_tenant_database_provisioning \((.*?)\n\);",
            migration,
            re.DOTALL,
        )
        self.assertIsNotNone(match)
        table_definition = match.group(1).lower()
        for required in (
            "order_id bigint primary key",
            "tenant_key text not null unique",
            "neon_org_id text not null",
            "neon_project_name text not null unique",
            "neon_project_id text unique",
            "neon_branch_id text",
            "runtime_role_name text",
            "credential_operation_ids jsonb",
            "lease_token uuid",
            "lease_expires_at timestamptz",
            "create_attempted_at timestamptz",
        ):
            with self.subTest(required=required):
                self.assertIn(required, table_definition)
        self.assertNotRegex(
            table_definition,
            r"\b(password|api_key|connection_string|database_url)\b",
        )

    def test_runtime_role_provisioner_uses_no_login_and_least_privilege_grants(self):
        module_path = (
            Path(__file__).resolve().parents[1]
            / "neon_runtime_role_provisioner.py"
        )
        source = module_path.read_text(encoding="utf-8").lower()
        self.assertIn("await create_role(role_name, temporary_password)", source)
        self.assertNotIn("password {_literal(temporary_password)}", source)
        owner_source = (
            Path(__file__).resolve().parents[1] / "neon_owner_sql.py"
        ).read_text(encoding="utf-8").lower()
        self.assertIn("create role", owner_source)
        self.assertIn("current_setting('grox.bootstrap.password')", owner_source)
        self.assertIn("set_config('grox.bootstrap.password', $1, true)", owner_source)
        self.assertIn("grant connect on database", source)
        self.assertIn("grant usage on schema", source)
        self.assertIn("grant select, insert, update, delete on all tables", source)
        self.assertIn("alter default privileges for role", source)
        self.assertNotIn("neon_superuser", source)
        self.assertNotIn("createdb", source)
        self.assertNotIn("createrole", source)
        self.assertNotIn("bypassrls", source)

    def test_tenant_migration_has_one_complete_transaction_and_no_trailing_fragments(self):
        migration_path = (
            Path(__file__).resolve().parents[1]
            / "migrations"
            / "20261231_grox_tenant_database_provisioning.sql"
        )
        migration = migration_path.read_text(encoding="utf-8")
        self.assertEqual(
            migration.count("CREATE TABLE IF NOT EXISTS public.grox_tenant_database_provisioning"),
            1,
        )
        self.assertEqual(migration.count("COMMIT;"), 1)
        self.assertEqual(migration.count("BEGIN;"), 1)
        self.assertTrue(migration.rstrip().endswith("COMMIT;"))
        self.assertNotIn("),\\n    render_service_id TEXT", migration)
        self.assertNotIn("AND length(runtime_role_name)", migration)
        self.assertNotIn("srv-[A-Za-z0-9-]{8,80}    attempt_count", migration)

    def test_tenant_provisioning_ledger_has_recovery_and_state_constraints(self):
        migration_path = (
            Path(__file__).resolve().parents[1]
            / "migrations"
            / "20261231_grox_tenant_database_provisioning.sql"
        )
        migration = migration_path.read_text(encoding="utf-8").lower()
        for required in (
            "'requested'",
            "'creating'",
            "'project_created'",
            "'credential_ready'",
            "'ready'",
            "'needs_reconciliation'",
            "'cleanup_pending'",
            "'deleted'",
            "lease_token is null and lease_expires_at is null",
            "lease_token is not null and lease_expires_at is not null",
            "on delete restrict",
            "check (tenant_key = neon_project_name)",
            "status <> 'creating' or create_attempted_at is not null",
            "status <> 'requested' or create_attempted_at is null",
            "status <> 'credential_ready'",
            "render_service_id is not null and credential_ready_at is not null",
            "status not in ('credential_ready', 'ready')",
            "credential_ready_at is not null and credential_operation_ids <> '[]'::jsonb",
            "runtime_role_name is null or (length(runtime_role_name)",
            "render_service_id is null or (length(render_service_id)",
            "render_deploy_id is null or (",
            "render_deploy_commit_sha is null",
            "render_deploy_intended_commit_sha is null",
            "(render_deploy_attempted_at is null)",
            "= (render_deploy_intended_commit_sha is null)",
            "render_deploy_commit_sha = render_deploy_intended_commit_sha",
            "(render_deploy_id is null) = (render_deploy_commit_sha is null)",
            "render_deployed_at is null",
            "render_deploy_attempted_at is not null",
            "render_deploy_intended_commit_sha is not null",
            "render_deploy_id is not null",
            "render_deploy_commit_sha is not null",
            "status <> 'ready'",
            "render_deployed_at is not null",
            "ready_at is not null",
            "grant select, insert, update",
        ):
            with self.subTest(required=required):
                self.assertIn(required, migration)


if __name__ == "__main__":
    unittest.main()
