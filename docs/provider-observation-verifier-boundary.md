# Provider observation verifier trust boundary

Status: design decision required; documentation only. This document does not
create roles, credentials, provider integrations, or runtime behavior.

## Current finding

The current migration grants `EXECUTE` on
`sandbox_broker_record_provider_observation(...)` to
`sandbox_broker_supervisor`. The function checks membership in that role and
then stores caller-supplied `authoritative`, response digest, request
reference, adapter version, and verification-policy version.

Those checks fence *who owns the cleanup lease* and *which resource row is
being observed*. They do not prove that a provider API was contacted, that the
response came from the expected account, or that the digest represents a
genuine provider response. A SHA-256 digest proves only that some bytes were
hashed; it is not provider authentication. Therefore the current
`authoritative` column is an assertion by the caller, not independently
verified evidence.

The pure adapter protocol is also not a concrete provider integration. Its
`authoritative` boolean is supplied by the adapter implementation and can be
constructed by any caller that can instantiate the dataclass.

## Required trust separation

Do not solve this by renaming the boolean, adding another caller-supplied
boolean, or trusting a Supervisor code comment. The write path must be
separated at the database principal boundary:

1. **Supervisor / orchestrator** owns cleanup leases and decides which exact
   registered resource needs reconciliation. It may request a verification,
   but must not have permission to append authoritative provider observations.
2. **Provider verifier service** is a separately deployed, narrowly scoped
   process with a dedicated database login. Only this login is a member of a
   non-login `sandbox_broker_provider_verifier` role. Supervisor, Worker, API,
   and Provisioner logins must not inherit that role.
3. **Provider adapter** runs inside the verifier boundary. It uses credentials
   restricted to the dedicated sandbox account and minimum required
   read/termination operations. It independently reads status after requesting
   termination, using the exact provider, account/project scope, and resource
   ID registered for the job.
4. **Database verifier-write function** accepts the verified result and
   transactionally rechecks the exact resource identity, cleanup state,
   lease/revision fencing, and allowed status. It checks
   `session_user` membership in the verifier role, not merely a
   caller-supplied verifier name. Only this function may append evidence.
5. **Finalizer** consumes only verifier-written evidence. It must not infer
   trust from a row's `authoritative` flag alone; evidence provenance and
   exact resource binding must be enforced by constraints and function
   ownership/grants.

The verifier login must not be shared with the Supervisor process. If both
processes use the same database credentials, a role split is cosmetic and
does not establish an independent boundary.

## What the verifier must establish before writing

For each observation, the verifier must:

- Load the resource identity from the broker's fenced lookup; never accept an
  arbitrary resource ID or account scope supplied by a user or Worker.
- Use the expected provider account/project, and reject any account or
  resource mismatch.
- Make a fresh provider status request. A successful terminate request,
  cached response, unscoped lookup, or eventual-consistency response is not
  proof of termination.
- Validate the provider response against the provider's documented API
  contract and the adapter's pinned version. If the provider offers signed
  responses, validate the signature against a trusted key set. Do not invent
  signature verification where the provider does not offer it.
- Treat authenticated TLS plus correctly scoped credentials and validated
  API response semantics as the trust basis when provider-signed responses
  are unavailable; record that assurance mode explicitly.
- Derive `authoritative` from the verifier's successful policy result. Never
  accept it as an untrusted request field.
- Compute the digest over a documented canonical representation of the
  response. The digest is audit correlation, not authentication.
- Select adapter and policy versions from verifier-controlled, allowlisted
  configuration, not from caller-provided strings.
- Record provider request/response correlation IDs where available, verifier
  identity, observation time, receipt time, exact resource tuple, status,
  assurance mode, adapter version, and policy version. Do not persist access
  tokens, secret headers, or raw response bodies that may contain secrets.
- Fail closed on timeouts, rate limits, authentication errors, malformed
  responses, stale data, ambiguous state, or identity mismatch. Such outcomes
  may be recorded as non-authoritative diagnostics but cannot release quota.

## Database migration requirements

A future migration must be reviewed and tested as one unit:

- Create `sandbox_broker_provider_verifier NOLOGIN` with no ownership,
  superuser, bypass-RLS, schema-create, or broad table privileges.
- Revoke Supervisor's `EXECUTE` on the current observation-write function.
  Replace it with a verifier-only SECURITY DEFINER function owned by a
  dedicated non-login owner, fixed `search_path`, and explicit argument and
  row checks.
- Check `session_user` membership in the verifier role inside the function.
  Do not rely only on `current_user`, which changes under SECURITY DEFINER.
- Ensure no Supervisor, Worker, API, or Provisioner login is a member of the
  verifier role, directly or through inherited roles.
- Keep observations append-only and bind them by composite foreign key to
  the exact resource identity. The journal must reference the exact
  observation, status, and authority result.
- Make it impossible for the Supervisor to insert a forged authoritative
  observation through direct table access, another SECURITY DEFINER
  function, ownership, or inherited grants.
- Keep a non-authoritative diagnostic path separate from evidence eligible
  for finalization.
- Ensure the finalizer accepts only evidence produced through this verifier
  boundary and rechecks freshness and newest-observation ordering atomically.

## Required adversarial tests

Use real disposable PostgreSQL roles and sessions, not mocks alone:

- Supervisor cannot execute the verifier-write function or insert directly.
- Worker, API, and Provisioner cannot execute it or inherit verifier access.
- A session authenticated as the verifier login can append only a
  lease-fenced observation for the exact registered resource.
- A verifier cannot attest a different provider, account scope, resource ID,
  job, status, or stale/future timestamp.
- A supervisor cannot change an observation after insertion or manufacture a
  matching journal row.
- A forged `authoritative=true` supplied through the old Supervisor path is
  rejected.
- A valid verifier observation can be consumed by the finalizer; a newer
  contradictory or non-authoritative observation blocks it.
- Quota remains occupied after every failure and is released only by the
  atomic, verified finalization transition.

## Implementation gate

No finalizer, quota release, real provider credentials, or deployment should
be implemented until the repository contains a concrete provider adapter,
the separate verifier service/login, and PostgreSQL integration tests proving
the privilege boundary. Until then, the current observation table is audit
metadata only and must not be treated as proof that a cloud resource stopped.
