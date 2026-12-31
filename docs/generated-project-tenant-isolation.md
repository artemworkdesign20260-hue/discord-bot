# Generated-project tenant isolation

Status: design requirements; not yet implemented.  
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

Neon's current AI Agent integration guide describes project-per-tenant provisioning and explicitly lists enrollment in the Neon Agent Plan as a prerequisite. It expects separate Free and Paid organizations and organization API keys for their respective provisioning flows. Do not assume an ordinary Free Neon account is entitled to this sponsored multi-tenant model. Before enabling automatic project creation, verify the account's plan, organization IDs, project limits, quotas, storage billing, and cleanup policy. See https://neon.com/docs/guides/ai-agent-integration.

The Grox deployment path now fails closed for Bot 2 because no verified per-order Neon provisioner exists. The legacy shared `BOT2_DATABASE_URL` is no longer read or forwarded. This intentionally blocks new Bot 2 deployments rather than falsely claiming tenant isolation.

Projects whose generated code reads `GROQ_API_KEY` also fail closed before Discord-token reservation. The shared builder key is no longer forwarded, and the Render environment allowlist rejects `GROQ_API_KEY` until a tenant-authenticated proxy or secure per-owner credential flow is implemented.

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
