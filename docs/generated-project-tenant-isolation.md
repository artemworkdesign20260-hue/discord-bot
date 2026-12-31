# Generated-project tenant isolation

Status: protective fail-closed gates, a non-secret provisioning ledger, and an isolated reconciliation-first Neon API module are implemented; live per-tenant deployment remains unimplemented.  
Reviewed against the Grox code on 2026-12-31.

## Current blockers

### Bot 2 database credentials are shared

Earlier versions of the order flow read one process-level `BOT2_DATABASE_URL` and forwarded it to every generated Bot 2 service as `DATABASE_URL`. That path is now removed from `main.py`, and `render_deploy.py` rejects every Bot 2 payload. A PostgreSQL URL being syntactically valid does not prove that the database, role, schema, or grants belong exclusively to that order.

Do not describe Bot 2 data as tenant-isolated while this shared credential path exists. Do not copy Grox's own `GROX_DATABASE_URL` into a generated service.

### Groq provider credentials are shared

Earlier versions passed `GROX_BUILDER_GROQ_API_KEY` to generated services as `GROQ_API_KEY`. That path is now removed from `main.py`, and `render_deploy.py` rejects `GROQ_API_KEY` in generated service environments. The required per-tenant proxy or owner-key flow is not implemented yet.

## Implemented fail-closed controls (PR #340)

- Bot 2 requests are rejected before code generation, Discord-token collection/reservation, GitHub publication, and Render creation. The Render payload builder independently rejects Bot 2 payloads, even if a caller supplies a syntactically valid PostgreSQL URL.
- The legacy shared `BOT2_DATABASE_URL` setting is removed from the Grox control plane and generated Bot 2 technical requirements. Bot 2 code must use `DATABASE_URL` when the provisioner is eventually implemented.
- Generated projects that read `GROQ_API_KEY` are rejected before token collection/reservation and publication. The shared `GROX_BUILDER_GROQ_API_KEY` forwarding path is removed, and the Render env allowlist rejects `GROQ_API_KEY`.
- These are protective deployment blocks, not the completed database provisioner, provider proxy, or QA Sandbox.

## Neon account and plan prerequisite

There are two distinct deployment paths; do not conflate them:

- **Small pilot on a standard Neon plan:** Neon documents project-per-app/per-tenant isolation as a supported pattern. Its current plan documentation lists a 100-project cap for Free and Launch organizations, 1,000 for Scale, and Free allowances including 100 CU-hours and 1 GB Postgres storage per project. This can support a deliberately capped pilot, subject to the actual account quota and billing limits. It does not provide the sponsored free-user organization or platform-scale Agent Plan benefits.
- **Platform-scale AI-agent integration:** Neon’s AI Agent integration guide requires enrollment in the Agent Plan and uses separate sponsored Free and paid organizations with organization API keys. The current Agent Plan application page says applicants need an active Scale plan and a credit card on file, followed by Neon approval. Do not assume the connected Free organization has this entitlement.

For Grox, the connected Neon organization is currently on the standard Free plan and contains one project (Grox). That leaves a theoretical project-count ceiling under the published Free plan, not a guarantee of available compute/storage budget or Agent Plan access. Before enabling automated provisioning, verify current quotas, billing, rate limits, API-key ownership, project cleanup, and a hard per-tenant spend cap. References: https://neon.com/docs/introduction/plans, https://neon.com/docs/guides/ai-agent-integration, https://neon.com/programs/agents.

The Grox deployment path now fails closed for Bot 2 because no verified per-order Neon provisioner exists. The legacy shared `BOT2_DATABASE_URL` is no longer read or forwarded. This intentionally blocks new Bot 2 deployments rather than falsely claiming tenant isolation.

Projects whose generated code reads `GROQ_API_KEY` also fail closed before Discord-token reservation. The shared builder key is no longer forwarded, and the Render environment allowlist rejects `GROQ_API_KEY` until a tenant-authenticated proxy or secure per-owner credential flow is implemented.

A first database migration, `migrations/20261231_grox_tenant_database_provisioning.sql`, defines a per-order resource ledger with unique tenant/project identity, provisioning states, retry/reconciliation markers, and expiring leases. It stores identifiers and status only—not Neon API keys, passwords, or connection strings. The migration has not been applied to production.

The new `neon_tenant_provisioner.py` module adds a deterministic HMAC-derived project name (generated once and persisted in the order ledger) and a reconciliation-first Neon API client. Retries use the persisted name rather than re-deriving it, so rotating the HMAC secret cannot silently create a second project for the same order. It lists the target organization’s projects, reuses only one exact name/org/region match, and issues at most one create-project POST. If that POST times out or returns an ambiguous status, it lists projects again and either reconciles the exact project or stops with a manual-reconciliation error; it never blindly repeats the POST. It applies conservative Free-pilot quotas (100 compute-hours, 1 GiB storage, 5 GiB transfer), 0.25–2 CU autoscaling, and a 300-second suspend timeout.

The new `tenant_provisioning_ledger.py` adds atomic PostgreSQL helpers for insert-once tenant identity, lease claims with expiry fencing, lease renewal, one-time create-intent persistence, verified project-ID persistence, reconciliation status, and exact-token release. The migration adds `create_attempted_at`; a row in `creating` must have a durable create-intent timestamp, and a row in `requested` must not. The Neon API module now refuses to issue a create-project POST unless the caller first supplies a successful durable `before_create` callback. A retry may create only when no create intent has ever been persisted; existing `creating` or `needs_reconciliation` records with a create timestamp are read-only reconciliation paths and cannot issue another POST. This closes the crash/retry duplicate-creation gap conservatively: if Grox crashes after recording intent but before sending the POST, the project may require manual reconciliation rather than an automatic retry.

The new `tenant_provisioning_service.py` coordinates the ledger and Neon API module: it creates/validates the order identity, atomically claims a 15-minute lease, releases database connections before external HTTP calls, records create intent through a fresh short-lived connection, and persists verified project IDs only while its exact lease token remains valid. It also stops if another worker owns the lease and records ambiguous provider outcomes for reconciliation. A static regression test confirms this service is not imported or called by the production order flow while Bot 2 remains blocked.

The tested project-provisioning helpers are still not wired to the production order flow, Render deployment, or Bot 2 gate. No Neon project has been created. They remain control-plane primitives, not a production-ready provisioner.

A separate primitive, `neon_runtime_role_provisioner.py`, now defines the least-privilege credential lifecycle behind injected callbacks. It creates a deterministic, validated PostgreSQL role as `NOLOGIN`, uses a disposable random temporary password only because Neon requires an existing password before its password-reset API can generate the final credential, and grants only CONNECT, schema USAGE, DML on existing tables/sequences, and matching default privileges for future tables/sequences owned by the database owner. It does not grant schema CREATE, CREATEDB, CREATEROLE, BYPASSRLS, or membership in `neon_superuser`. It deliberately does not use Neon's Create role API for application roles: roles created through that API default to `neon_superuser` membership unless a supported least-privilege access mode is explicitly used.

After creating the role, the primitive calls the Neon password-reset callback, validates and durably persists the returned operation IDs in the separate `credential_operation_ids` JSONB ledger field under the live lease fence, waits for successful terminal operation states, and only then enables LOGIN. It retrieves the final connection URI in memory, checks the URI's role/database identity, invokes the tenant orchestrator's fixed read/write smoke-test callback, and passes the URI to a secret-only Render delivery callback. If verification or delivery is not confirmed, it attempts to return the role to NOLOGIN. The URI and final password are never returned or written to the provisioning ledger.

The credential stage now writes a durable `credential_reset_attempted_at` intent under the live lease immediately before the Neon password-reset POST. The intent is single-use: if the process is interrupted after recording it, the next worker fences the order into `needs_reconciliation` and does not issue another reset POST. Any uncertain or post-reset failure is also marked for reconciliation. This is intentionally conservative; automatic resumption of a pending reset operation is not yet implemented. The migration containing this field is still unapplied to production.\n\nImportant limits: the owner SQL connection adapter is implemented and wired into the credential-stage orchestrator, but that stage is still not wired into the production order flow or `main.py`. Neon API reset/URI, operation polling, read/write smoke-test, and Render delivery callbacks remain injected primitives and are not production adapters. A separate `render_tenant_credentials.py` primitive now verifies the exact Render service identity (service ID, name, owner, repository, branch, and root directory), validates the Neon URI's exact expected endpoint hostname, role, database, and SSL mode (not merely any host ending in neon.tech), refuses to overwrite a different existing `DATABASE_URL`, updates only that one direct service variable through Render's per-key API, and reconciles ambiguous PUT outcomes with a read-only GET rather than sending a second PUT. It never replaces the full environment list, returns or logs the URI, or triggers a deploy. The runtime-role primitive can use this as its secret-delivery callback, but no production caller currently wires it in; a separate durable deploy-trigger and health-check stage is still required. The ledger now binds one exact Render service ID under the live lease before credential delivery, and the credential_ready state is constrained to require that service ID, the runtime role name, the branch ID, a credential-ready timestamp, and persisted credential operation IDs. The role primitive now performs a reconciliation-first check through an injected owner-SQL inspector before any CREATE: it creates only when the role is confirmed absent; an existing role is reusable only when superuser/createdb/createrole/bypassrls are explicitly false and it has no role memberships. An existing LOGIN role is forced to NOLOGIN before grants/password rotation, and grants are reapplied idempotently. Neon reset responses must identify the exact expected role before operation IDs are persisted. This prevents a worker restart from blindly rerunning CREATE ROLE or continuing with a role that has elevated privileges. However, the SQL inspector/owner connection and API adapters are still caller-supplied and not yet wired into the production worker; ambiguous failures still require an operator or future reconciliation worker to inspect provider and ledger state. It validates that the resulting connection URL uses a Neon hostname, the expected role and database, and required SSL; the Render handoff additionally compares the hostname to the exact endpoint recorded for that tenant. The temporary password is ephemeral and must not be logged; it is rotated before LOGIN is enabled. The owner adapter creates the temporary NOLOGIN role without interpolating the password into SQL text: it binds role name and password as protocol parameters, stores them in transaction-local PostgreSQL settings on the same connection, and executes a fixed PL/pgSQL block that builds the CREATE ROLE statement server-side. The secret is absent from the outer SQL statement text/query-statistics entry, but provider-side parameter logging must still be reviewed before production. Neon documents this temporary-password-then-reset pattern for least-privilege role creation; the role is reset through the Neon API before LOGIN is enabled. This temporary value is not a usable application credential. No live credentials or Neon resources have been created.

### Pilot provisioning constraints

A capped Free-plan pilot may be technically possible without the Agent Plan, but the platform must enforce the standard plan's project, storage, compute, and egress quotas and stop provisioning before limits are reached. Do not treat the advertised 100-project ceiling as 100 free production tenants with unlimited runtime. For the current Grox organization, the management API reports one existing project; no tenant project has been created during this audit.

The deployed Grox control plane cannot use ChatGPT's connected Neon session as its own API credential. A separate Neon API key must be provisioned by the account owner and stored only as a control-plane secret in Render. It must never enter generated Render environment variables. The first implementation should require explicit configuration of the Neon organization ID and a restricted provisioning workflow, verify the API key is scoped to the intended organization, enforce project quotas, and persist non-secret resource identity before any Render deployment.

### Control-plane secrets and generated-service boundary

The future Grox control plane will need `NEON_API_KEY`, `NEON_ORG_ID`, `NEON_REGION_ID`, and `NEON_TENANT_KEY_SECRET` as its own Render secrets/configuration. None may be passed to a generated service. The Render environment allowlist tests now explicitly reject these values, as well as a raw `DATABASE_URL`. These settings have not been added to the live Render service.

The project API module intentionally returns only non-secret project metadata. Neon create-project responses can include privileged connection URIs; the module discards them. The runtime-role primitive is an additional separate stage, not a reason to pass the owner URI into a generated service. The owner-connection adapter, Neon reset/URI adapters, lease-bound ledger adapter, and end-to-end read/write self-test are implemented and covered by tests, but remain a standalone orchestrator not wired into the production order worker. The Render secret-store primitive is separate from deployment: it only stores a single tenant-specific DATABASE_URL after exact service identity checks, and it does not start a deploy. Neon documents that project and role configuration operations can be asynchronous and that non-idempotent POST requests should not be blindly retried after timeouts; the implementation therefore persists operation IDs before polling and refuses to assume readiness.

## Required target architecture

### Database isolation

Preferred first implementation: one independently provisioned Neon project per generated Bot 2 tenant, rather than a branch cloned from the production Grox database.

Reasons:
- A branch cloned from the production branch can inherit existing rows unless it is explicitly schema-only.
- Branches in one Neon project still share project-level control-plane and role-management boundaries; do not assume a branch-local URL alone proves complete credential isolation.
- A per-tenant Neon project provides a clearer independent project, compute endpoint, database, and owner credential boundary.

Provisioning contract:
1. Generate, statically review, validate, and run the project in a real isolated QA runner before allocating paid or persistent tenant infrastructure.
2. Derive a deterministic, non-secret tenant key from the immutable Grox order ID; never use a user-supplied project name as a resource identifier.
3. Create a dedicated Neon project with a generated unique name, region and conservative compute limits. Record project ID, branch ID, database name, and provisioning state in the order record; never record a raw connection string or password.
4. Obtain a connection URL for that tenant's database and deliver it only to that one Render service as `DATABASE_URL`. Never pass the Grox database URL or a shared Bot 2 database URL.
5. Verify the endpoint identity and execute a minimal schema/read-write self-test before declaring deployment ready.
6. On uncertain Neon or Render API outcomes, reconcile by deterministic tenant key before retrying. Do not blindly create duplicate projects or delete an unknown resource.
7. On teardown, require an explicit retention policy, verify the exact tenant mapping, revoke service access first, and only then delete the exact tenant project. Keep audit metadata without secrets.

If per-tenant Neon project provisioning is not configured, Bot 2 deployment must fail closed before Discord-token reservation, GitHub publication, or Render creation. A shared `BOT2_DATABASE_URL` is not an acceptable fallback.

### Groq key isolation

Preferred options, in order:
1. Do not pass a provider key into generated services. Route provider calls through an authenticated Grox-controlled proxy with per-tenant identity, strict model allowlist, rate limits, spend ceilings, request size limits, timeout limits, and audit metadata.
2. Alternatively, require the project owner to supply their own provider key through a secure per-order secret flow, store it only in that service's secret store, and never persist or log it in Grox.
3. Never expose `GROQ_API_KEY` belonging to Grox itself to generated code. A single shared builder key should not be treated as tenant isolation.


## Render tenant deploy primitive (not yet production-wired)

The new `render_tenant_deploy.py` module adds a single-attempt deploy trigger and bounded post-deploy verification:

- It requires a durable `record_deploy_intent` callback before sending the Render deploy POST.
- It requests one specific full Git commit SHA and never sends a second POST after a timeout or ambiguous provider response.
- Ambiguous outcomes are reconciled through the read-only service deploy list, requiring one unique API-triggered deploy for the exact commit and time window.
- The returned deploy ID must be durably persisted before it is returned to the caller.
- The waiter verifies the exact service ID through Render, derives the health URL from that service's returned `onrender.com` URL (it does not trust a caller-supplied host), polls the exact deploy ID, and accepts success only when Render reports `live` and the service `/health` probe succeeds.
- Failed, unknown, timed-out, or unpersisted states fail closed and require reconciliation.

The primitive is covered by focused tests but is not yet wired to the tenant ledger, production order flow, or a real Render API client. No deploy has been triggered by these changes. The durable ledger columns/helpers and host-pinned Render API/health adapters have since been added in this PR. Production wiring still requires an approved application of the migration, integration into the tenant provisioning/order worker, the control-plane secret configuration, and an explicit release approval. No production deploy has been triggered.


The tenant ledger now also has durable Render release fields: a single-use `render_deploy_attempted_at` intent, `render_deploy_id`, the full `render_deploy_commit_sha`, and `render_deployed_at`. New lease-fenced helpers record the one-time intent, bind one exact deploy ID to the already-bound service and full commit, and transition to `ready` only when the caller supplies that same persisted identity after the deploy waiter has confirmed both Render's `live` state and a successful service `/health` check. The schema's `ready` constraint requires all these values. Five focused ledger tests cover the intent, exact identity binding, invalid IDs, and the final readiness gate. These fields are in the unapplied migration only; no production database schema has changed.

Crash boundary: if a worker stops after recording deploy intent but before persisting the returned deploy ID, the next worker must not send another deploy POST. It can only perform read-only reconciliation for the exact service/commit and require an operator if identity is ambiguous. The current deploy module reconciles ambiguous POST responses within one invocation; cross-process recovery still needs a dedicated ledger-backed reconciler. The production order worker is not wired to these helpers yet.


A separate `tenant_render_deploy_service.py` now orchestrates this deploy stage against the tenant ledger. It claims the lease only for `credential_ready` rows, reads the Render service ID from the ledger, records the one-time intent before the first POST, persists the exact deploy ID and full commit SHA, waits for `live` plus the service health check, and only then transitions the same lease-fenced row to `ready`. If a worker restarts after both deploy ID and commit were persisted, it resumes read-only status polling and health verification without another POST. If it finds an intent without a persisted ID, or a commit mismatch, it fences the row into `needs_reconciliation` and does not redeploy. Five orchestration tests cover first deployment, safe resume, interrupted intent, commit mismatch, and status gating.

This remains an opt-in primitive: no production order handler calls it, and the migration is unapplied. A trusted Render HTTP adapter and health-check implementation still need to be supplied by a future integration; this change does not trigger a real deploy.


A host-pinned HTTP adapter, `render_tenant_http.py`, now supplies the default Render API and health callbacks to the ledger-backed deployment stage. API calls are restricted to HTTPS `api.render.com`, GET/POST only, with redirects disabled, bounded timeouts and response size. Health probes are restricted to HTTPS `*.onrender.com/health`, also with redirects disabled. Readiness requires `status=ok`, `discord_ready=true`, the exact expected Discord `bot_id`, and `guild_count > 0`; this matches the existing Bot 2 readiness gate rather than accepting a generic HTTP 200. The expected bot ID is validated before claiming the tenant lease and is forwarded to the health probe. Focused tests cover host allowlists, redirect prevention, exact bot identity, and guild presence.

The deploy stage can now use these default HTTP adapters without a caller-supplied request/health callback. It still requires the caller to supply the Render API key and expected Discord bot ID and remains intentionally unwired to `main.py` until the tenant database migration, provisioning callbacks, and order-flow integration are approved and available.


### Crash recovery after a Render deploy intent

The Render deployment ledger now persists `render_deploy_intended_commit_sha` atomically with `render_deploy_attempted_at`, before the one allowed deploy POST. Database constraints require the timestamp and intended full commit SHA to be present together, require any persisted deploy commit to equal the intended commit, and keep the final `ready` state gated on the complete deploy identity.

If a worker restarts after the intent was committed but before the deploy ID was persisted, the next lease owner performs read-only recovery against the exact service's Render deploy list using the persisted intent timestamp and intended commit. It verifies API trigger type, commit SHA, deploy creation time, and deploy ID. The list is paginated with a maximum of three 100-item pages; repeated/missing cursors, a full final page, zero matches, or multiple matches fail closed into manual reconciliation. Recovery never sends a second deploy POST. A uniquely verified deploy ID is persisted under the current lease before normal deploy polling and the exact bot/guild health check resume.

The immutable intended commit prevents a later worker invocation from silently changing the commit associated with an already-recorded deploy intent. This recovery path is covered by tests for exact matches, no/multiple matches, wrong commits, pre-intent deploys, pagination, cursor repetition, page-bound exhaustion, and changed commit input.

## Release gates

- [ ] Per-tenant database provisioner is implemented and idempotent.
- [ ] No shared database URL fallback exists.
- [ ] Generated service receives only its tenant database URL.
- [ ] Tests prove two tenants receive distinct database projects and credentials.
- [ ] Tests prove control-plane credentials and other tenants' credentials cannot enter Render env.
- [ ] Runtime self-test confirms database identity and read/write permissions.
- [ ] Provisioning failure blocks token reservation, GitHub publication, and Render deployment.
- [ ] Cleanup/recovery handles partial Neon and Render creation without deleting another tenant's resources.
- [ ] Provider-key proxy or per-owner key flow is implemented; no shared Groq key is passed to tenant code.
- [ ] Full QA Sandbox runs before resource allocation and publication.

## Operational notes

- Creating one Neon project per tenant can have plan limits and compute/storage costs. Do not enable automatic provisioning until account quotas, cost ceilings, cleanup, and failure recovery are verified.
- The current Neon production database contains Grox order data. It must not be used as a source branch for tenant databases.
- This document is a design decision and audit record, not evidence that tenant isolation has been implemented.
