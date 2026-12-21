# Provider provisioner contract

This document defines the provider-neutral contract required before a sandbox
provisioner can create real resources. It is an implementation gate, not a
provider adapter or a claim that resource provisioning is available.

## Current repository boundary

The resource registry in
`migrations/20261220g_sandbox_broker_resource_evidence.sql` requires a
non-null provider `resource_id`, so it records an identified external resource
rather than a pre-create placeholder. The durable pre-create intent is stored
separately in `sandbox_broker_provisioning_intents` by migration
`20261220h_sandbox_broker_provisioning_intent.sql`.

A crash window still exists between the provider's external create side effect
and durable registration of the returned provider resource ID:

1. The provider creates a VM or container.
2. The provisioner process crashes before `sandbox_broker_register_resource`
   commits the returned provider ID.
3. The broker has no durable resource identity to reconcile or terminate.

A retry that blindly creates again can leak duplicate resources. This is a
confirmed schema/workflow gap, not a provider-specific implementation bug.

## Existing controls versus missing workflow

The current repository already has a `sandbox_broker_provisioner` NOLOGIN
role and a SECURITY DEFINER function named
`sandbox_broker_register_resource`. The function allows that role to register
an exact provider/account/resource identity, permits an identical replay, and
rejects a changed identity. The resource table also has uniqueness constraints
for provider/account/resource ID and provider/account/idempotency key.

These registration controls are now complemented, on the stacked feature
branch, by a durable pre-create intent and a Provisioner lease. The intent
binds the job, tenant, request fingerprint, provider/account scope, idempotency
key, resource profile, and policy version. The lease migration adds atomic
claims, bounded expiry, a fixed attempt deadline, token-hash and revision
fencing for the create-request transition and resource registration.

The restricted PostgreSQL Provisioner client is now implemented on the
stacked feature branch (PR #248). It calls only Provisioner-scoped
SECURITY DEFINER procedures and has a disposable-PostgreSQL integration test.
The remaining workflow gaps are the long-running Provisioner dispatcher/loop,
a concrete provider adapter, provider-side idempotency/reconciliation wired to
that adapter, and the handoff from a durably registered resource to the worker.
The client is a persistence boundary, not a running Provisioner service.

## Provisioning-intent schema and invariants

Migration `20261220h_sandbox_broker_provisioning_intent.sql` creates
`sandbox_broker_provisioning_intents` separately from the resource registry.
The following describes the actual schema on this feature branch, including
lease/retry columns added by later migrations; it is not a proposed schema.

| Actual column | Enforced meaning |
|---|---|
| `intent_key` | Immutable text primary key. |
| `job_id` | Unique foreign key to one broker job; at most one intent per job. |
| `tenant_id` | Tenant copied from the admitted broker job and checked by the intent-recording procedure. |
| `request_fingerprint` | SHA-256 fingerprint of the admitted request. |
| `provider`, `account_scope` | Immutable provider and configured account scope. |
| `idempotency_key` | Immutable key, unique within provider/account scope. |
| `resource_profile_version`, `policy_version` | Immutable versions bound to the admitted job/profile and provisioning policy. |
| `lifecycle_state` | Constrained to `INTENT_RECORDED`, `CREATE_REQUESTED`, `RESOURCE_IDENTIFIED`, `ACTIVE`, or `UNKNOWN`. |
| `revision` | Monotonic compare-and-swap revision. |
| `attempt_count`, `attempt_limit`, `next_attempt_at` | Bounded attempt count (limit 1–50) and due time for retry scheduling. |
| `lease_owner`, `lease_token_hash`, `lease_expires_at`, `lease_deadline_at` | Either all null or a constrained lease tuple; the plaintext token is never stored. |
| `last_attempt_at`, `last_error_code`, `manual_review_required` | Sanitized attempt diagnostics and manual-review gate. |
| `created_at`, `updated_at` | Database wall-clock timestamps. |

The actual uniqueness constraints are the primary key on `intent_key`, a
unique `job_id`, and `UNIQUE(provider, account_scope, idempotency_key)`.
There is no `intent_id`, `resource_generation`, or explicit intent foreign
key on `sandbox_broker_resources` in these migrations. The resource row is
bound to the intent through the same job and the exact provider/account/
idempotency tuple checked by the restricted registration procedure. Do not
document the proposed composite foreign key or generation scheme as already
implemented.

## Required database procedure boundaries

- Admission/API: create one intent atomically with the accepted job or via a
  transactional outbox; never create a provider resource directly.
- Provisioner: claim due intents with `FOR UPDATE SKIP LOCKED`, issue a
  one-time token, and return only the immutable specification and trusted
  account alias needed for that attempt.
- Provisioner: record `CREATE_REQUESTED` before the provider call, then
  register the exact resource identity only when the job, provider, account,
  idempotency key, live Provisioner lease token hash, and expected revision
  match the durable intent. The current schema uses `intent_key` and
  `request_fingerprint`, not `intent_id` and `spec_fingerprint`.
- Provisioner: treat an ambiguous provider result as still
  `CREATE_REQUESTED` and reconcile it; the schema also permits `UNKNOWN`,
  but the current retry path deliberately preserves `CREATE_REQUESTED`.
  Never clear quota or claim failure merely because an HTTP call timed out.
- Worker: currently has no procedure to read provider resource identity and
  no direct table access. A future handoff must expose only the exact
  registered resource needed for execution, without provider credentials.
- Supervisor: retains exclusive termination and cleanup verification. It
  cannot use a create intent to bypass the existing cleanup lease/evidence
  checks.

Every SECURITY DEFINER procedure must have a fixed safe search path, a
least-privilege NOLOGIN owner, explicit grants/revokes, role-membership checks
against the authenticated session principal, and PostgreSQL integration tests
using actual restricted roles. Trigger logic and table ACLs must be tested
together so a test does not mistake an ACL denial for a trigger result.

## Required durable lifecycle

Before enabling real provisioning, persist a create intent in the
dedicated provisioning-intent record. The current feature-branch schema already
does this before any provider call; it does not insert placeholder provider IDs
into the resource registry.

The durable intent currently binds, immutably:

- broker job ID and tenant ID;
- provider identifier and account/project scope;
- provider/account-scoped idempotency key;
- admitted request fingerprint, resource-profile version, and policy version;
- intent revision and database timestamps;
- lifecycle state, bounded attempt state, and manual-review classification.

The current schema permits one intent per broker job and enforces uniqueness
of the provider/account/idempotency tuple. It does not have a
resource-generation column. If future support requires multiple resource
generations per job, that requires a separately reviewed schema migration and
must not be assumed by the current runtime contract.

Current lifecycle values are constrained to
`INTENT_RECORDED`, `CREATE_REQUESTED`, `RESOURCE_IDENTIFIED`, `ACTIVE`,
and `UNKNOWN`. The current retry procedure preserves `CREATE_REQUESTED`
after an ambiguous create outcome; it does not introduce a
`CREATE_UNKNOWN` or `RECONCILIATION_REQUIRED` database state. Do not treat a
timeout as proof that creation failed or release quota while an external
resource may exist.

## Provisioner operation contract

1. Claim a due intent using a short database transaction and a one-time,
   hashed lease token with a fixed attempt deadline.
2. Load provider and account scope from trusted server configuration. Never
   accept provider credentials, account IDs, arbitrary images, network
   policies, or resource IDs from the tenant request.
3. Derive the provider idempotency key deterministically from the persisted
   intent. Send the exact same key and immutable create specification on every
   retry.
4. Use a provider create operation that guarantees idempotent replay, or a
   provider lookup by that key that can unambiguously reconcile the outcome.
   If the provider offers neither guarantee, do not enable automatic retries
   after an ambiguous response; require controlled manual reconciliation.
5. On a confirmed create response, validate the provider account/project,
   resource type, exact resource ID, and immutable configuration against the
   intent. Register the exact resource identity through the restricted
   provisioner procedure. Never accept a resource ID supplied by the tenant.
6. Only after durable registration may the broker hand the exact resource
   identity to the execution worker. The worker receives no provider
   credentials and cannot create, list, or terminate provider resources.
7. If the create response is lost, the provisioner must look up the same
   idempotency key in the exact configured account before another create call.
   If lookup is unavailable, ambiguous, stale, or mismatched, fail closed and
   retain quota for reconciliation.
8. Persist sanitized error classes and provider request references only. Never
   persist credentials, authorization headers, signed URLs, or raw secret
   responses.

## Crash and retry matrix

| Failure point | Required recovery |
|---|---|
| Before intent commit | No provider call has occurred; safe to submit/claim again. |
| After intent commit, before create call | Reclaim the same intent and use the same idempotency key. |
| During create call or timeout | Treat outcome as unknown; reconcile by the same key before retry. |
| Provider created resource, process crashed before ID persistence | Lookup by idempotency key; register the discovered exact resource. |
| After resource registration, before worker handoff | Read the registered identity and safely resume handoff; do not create again. |
| Provider lookup returns wrong account/resource or conflicting identity | Quarantine intent; no worker handoff and no quota release. |
| Provider unavailable or rate-limited | Persist bounded retry time; keep quota occupied. |

Exactly-once external side effects cannot be assumed from a database lease.
Leases fence broker writes; provider idempotency and reconciliation handle
external side effects.

## Security boundary

- Provisioner is a separate service principal; it is not the worker or
  supervisor and does not share their credentials.
- Its provider credential is scoped to one dedicated sandbox account and only
  the required create/read operations. Termination remains in the supervisor
  path.
- Provider account scope is resolved from trusted configuration and checked on
  every read/write. No unscoped resource lookup or termination is permitted.
- Resource creation uses an immutable, allowlisted profile. Tenant input cannot
  choose privileged images, host mounts, privileged mode, startup scripts,
  metadata credentials, public ingress, or arbitrary network rules.
- No production database credentials, Grox secrets, Discord tokens, or general
  cloud credentials enter the guest runtime.
- Guest workloads have bounded CPU, memory, disk, wall time, process count,
  and network egress. Prefer a disposable microVM boundary for untrusted code;
  a normal container alone is not evidence of a hostile-code isolation boundary.
- Every external call has a bounded timeout. Timeout means unknown outcome,
  never automatic success or confirmed failure.

## Generated-bot test harness is a separate missing integration

The repository has a strict JSON acceptance-test DSL and a deterministic
runner, but these components do not execute generated project code:

- `sandbox_test_dsl.py` accepts only a small allowlist of fake Discord
  fixtures, command invocation, and assertions. It validates declarative JSON;
  it does not execute Python or load a generated bot.
- `sandbox_test_runner.py` calls a trusted `FakeDiscordAdapter`. Its module
  documentation explicitly says it never imports or evaluates generated
  project code and is not a VM launcher or security boundary.
- `project_generation.py` currently asks the planning model for structured
  natural-language `acceptance_test_cases` (setup/action/expected effect,
  response, and negative case). It does not import the DSL, generate a DSL
  document, or call `run_test_dsl`.
- The generated project artifact list does not include an executable
  acceptance-test bundle, and the generation/deploy path does not invoke this
  runner.

Therefore a green unit/integration test for the DSL proves the validator and
fake-adapter interpreter behave as specified. It does **not** prove that a
generated `main.py` starts, handles Discord interactions, or performs the
requested side effects.

A complete end-to-end pipeline needs a separate isolated guest harness that
loads the generated bot inside the disposable runtime, supplies fake Discord
objects from inside that same boundary, captures structured effects and
responses, and returns a bounded report. The generated code must never run in
the Grox API, worker, supervisor, or provisioner process. The guest harness
must not receive production Discord tokens or other secrets.

This integration is a separate gate from provider provisioning: both the
resource lifecycle and the guest execution/test harness must be implemented
and independently verified before Grox can claim generated-bot runtime tests
have passed.

## Provider-neutral database foundation now implemented on a feature branch

The feature branch adds migration
`20261220h_sandbox_broker_provisioning_intent.sql` with a durable
`sandbox_broker_provisioning_intents` registry. It binds one intent to the
broker job, tenant, admitted request fingerprint, provider, account scope,
provider idempotency key, admitted resource profile, and policy version.

The provisioner-only database procedures currently provide:

- `sandbox_broker_record_provisioning_intent`: records the immutable intent
  while the broker job is `STARTING`; exact replay is idempotent and changed
  identity is rejected;
- `sandbox_broker_get_provisioning_intent`: reads the durable record through
  the provisioner boundary without granting direct table access;
- `sandbox_broker_mark_create_requested`: compare-and-swap transition from
  `INTENT_RECORDED` to `CREATE_REQUESTED`, fenced by the expected revision;
- the resource-registration procedure now requires the matching
  `CREATE_REQUESTED` intent and atomically advances it to
  `RESOURCE_IDENTIFIED` with resource registration.

The migration is provider-neutral and does not call any provider API. A
`CREATE_REQUESTED` record means the external create attempt may have begun;
after a crash, the future adapter must reconcile by the same provider/account
idempotency key before deciding whether another create call is safe. Database
idempotency alone does not provide exactly-once external side effects.

This work remains on an unmerged feature branch and has not been applied to
live Neon or connected to Render. The Provisioner lease/heartbeat is now
implemented on the same feature branch (see the next section). A provider
adapter, crash-reconciliation loop, runtime isolation, and generated-bot
execution tests remain unimplemented gates.

## Provisioner lease foundation implemented on a feature branch

Migration `20261221a_sandbox_broker_provisioner_lease.sql` adds a durable
Provisioner lease to each provisioning intent:

- atomic claim with `FOR UPDATE SKIP LOCKED`, a one-time token hash, bounded
  lease duration, fixed per-attempt deadline, attempt counter, and revision;
- reclaim of expired `INTENT_RECORDED` and `CREATE_REQUESTED` intents;
  reclaiming `CREATE_REQUESTED` means reconcile the same provider idempotency
  key first, never blindly issue a second create;
- heartbeat requires the exact job, Provisioner identity, token hash, current
  revision, live lease, and live fixed deadline; it cannot extend past that
  deadline;
- transition to `CREATE_REQUESTED` and resource registration require the live
  lease and expected revision; the legacy unfenced procedure signatures are
  revoked from the Provisioner service role;
- successful resource registration atomically advances to
  `RESOURCE_IDENTIFIED` and clears the lease.

The migration is isolated on a feature branch and has not been applied to live
Neon. The lease fences database writes; it does not make provider side effects
exactly-once. A trusted provider adapter and idempotency-key reconciliation
remain mandatory before any external create call.

## Fenced Provisioner retry scheduling implemented on a feature branch

Migration `20261221b_sandbox_broker_provisioner_retry.sql` adds
`sandbox_broker_schedule_provisioning_retry`. It requires the exact job,
Provisioner identity, one-time token hash, expected revision, a live lease, and
a live fixed deadline. It accepts only bounded retry delays (1–900 seconds)
and sanitized error codes, records the next-attempt timestamp, increments the
revision, and clears the consumed lease atomically.

When the attempt limit is exhausted, or the caller marks an error as requiring
human review, the procedure sets `manual_review_required` instead of making
the intent eligible for automatic retry. The lifecycle state is deliberately
preserved: in particular, `CREATE_REQUESTED` stays `CREATE_REQUESTED`.
That state means a provider side effect may already have happened; a future
Provisioner runtime must reconcile the same provider/account/idempotency key
before it may decide whether another create request is safe.

The procedure only persists retry scheduling. It does not implement a
scheduler/dispatcher, provider lookup, provider create call, or a runtime
retry loop. It is isolated on an unmerged feature branch and has not been
applied to live Neon or connected to Render.

## Explicit reconciliation flag on reclaimed create intents

Migration `20261221c_sandbox_broker_claim_reconciliation_flag.sql` updates
the Provisioner claim result with `reconciliation_required`. It is false for
a fresh `INTENT_RECORDED` claim and true whenever an expired
`CREATE_REQUESTED` intent is reclaimed. This makes the crash-recovery
obligation explicit in the data returned to the future Provisioner runtime:
a reclaimed create request is a reconciliation task, not permission to issue
another create call. The flag is a workflow signal, not proof of provider
state; the selected provider must still supply authoritative lookup semantics.

This is a provider-neutral database guardrail only. It does not implement
provider lookup or make the database itself capable of verifying that an
external resource exists or is absent.

## Live cancellation snapshot for Provisioner reads

The Provisioner-only `sandbox_broker_get_provisioning_intent` procedure now
returns the intent together with the current broker `cancel_requested` flag
and `job_state`. The Provisioner can re-read this narrow snapshot after
claiming and immediately before making an external provider call. It does not
grant direct table access to API, worker, or supervisor roles.

This is a point-in-time read, not a distributed lock held across the provider
request. Cancellation can still race after the read; any already-authorized
`CREATE_REQUESTED` operation must therefore retain the same idempotency key
and reconcile the provider outcome. A true cancellation flag means do not
initiate a new create request; reconcile only an operation that may already
have been sent and register any discovered resource for cleanup.

## Cancellation fencing for Provisioner work

The claim/transition/retry procedures also honor the broker job's
`cancel_requested` flag:

- a cancelled `INTENT_RECORDED` job is not newly claimed;
- the fenced transition to `CREATE_REQUESTED` rejects a cancellation that
  arrived after claim but before the create request was authorized;
- a previously `CREATE_REQUESTED` job remains reclaimable after cancellation,
  but the claim explicitly returns both `reconciliation_required=true` and
  `cancel_requested=true`. The runtime must only look up the original
  provider/account/idempotency identity; it must not issue a new create call;
- if retry scheduling occurs after cancellation, the intent is quarantined
  for manual review instead of being automatically retried;
- resource registration remains permitted for an already-issued create request
  so a resource returned by the provider can be durably recorded and handed to
  cleanup. Rejecting that registration could orphan a resource.

There is an unavoidable race between a database transition and an external
provider call. A cancellation arriving after `CREATE_REQUESTED` is recorded
cannot prove that no create call was sent. The adapter must reconcile the
same idempotency key and register any discovered resource for cleanup.

## Required provider-specific acceptance tests

Before enabling a provider, test at least:

- same idempotency key replay returns the same resource and does not duplicate;
- same key with changed immutable specification is rejected;
- lost create response is reconciled to the original resource;
- crash after provider create but before DB registration is recoverable;
- crash after DB registration but before worker handoff does not recreate;
- wrong account, wrong project, wrong resource type, and wrong resource ID fail
  closed;
- rate limits, auth errors, network timeout, provider eventual consistency,
  and malformed responses retain quota;
- concurrent provisioners cannot create duplicate resources;
- expired/stale leases cannot register or hand off a resource;
- worker role cannot invoke provider operations or register resources;
- provisioner cannot terminate resources or finalize cleanup;
- resource limits and network policy are enforced by the actual runtime.

## Implementation gate

Do not implement a concrete adapter until a provider is selected and its API
semantics are verified for idempotent create, lookup by idempotency key,
account scoping, resource identity, eventual consistency, and termination
verification.

Do not apply migrations to live Neon, connect Render services, create cloud
resources, or provision credentials as part of this design work.

This contract and the stacked feature branches add provider-neutral
database foundations only. They do not add a concrete provider SDK, a running
Provisioner service, a scheduler/dispatcher, isolated guest execution, quota
release, or production behavior.


## Fail-closed decision policy for ambiguous create outcomes

The pure helper `sandbox_provisioning_reconciliation.py` makes the provider
lookup result explicit. It performs no network calls and is not a provider
adapter. The adapter/runtime must supply these facts from the exact configured
provider account and persisted intent:

- `lookup_state`: `FOUND`, `CONFIRMED_ABSENT`, or `UNKNOWN`;
- `lookup_authoritative`: whether the response is authoritative for that
  account and idempotency key;
- `identity_matches_intent`: whether every returned identity component
  matches the immutable intent;
- `absence_is_authoritative`: whether provider documentation guarantees that
  this lookup can prove absence (rather than eventual or partial visibility);
- `consistency_window_elapsed`: whether the provider-documented visibility
  window has elapsed;
- `idempotency_replay_safe`: whether replaying the exact same key and
  immutable request is still guaranteed safe, including the provider's key
  retention/expiration rules.

The decision order is deliberately fail-closed:

1. An authoritative exact match is registered, even if cancellation has
   arrived, so the cleanup supervisor can find a resource that may already
   exist. A mismatch requires manual review.
2. An unknown or non-authoritative result retries lookup; it never authorizes
   create.
3. An absence result before the documented consistency window, or without a
   provider guarantee that absence is authoritative, retries lookup.
4. If cancellation is present after authoritative absence, stop without
   creating.
5. Otherwise, a new create attempt is allowed only when replaying the original
   idempotency key is still guaranteed safe. If that guarantee is missing or
   expired, require manual review; do not generate a replacement key.

The provider's idempotency retention period, lookup consistency window,
account-scope semantics, and authoritative response definition must be
verified against the selected provider's current documentation and tests.
This repository intentionally supplies no generic duration or default.


## Restricted Provisioner PostgreSQL client

`sandbox_broker_provisioner.py` is a database client boundary, not a running
Provisioner service. It connects through an asyncpg-compatible pool that must
authenticate as a login inheriting `sandbox_broker_provisioner`. It calls only
the Provisioner-granted SECURITY DEFINER procedures; it does not issue direct
table SQL.

The client exposes the current database foundation:

- `record_intent`: persist the immutable intent before any external side
  effect;
- `claim_next`: atomically claim one due intent and return the live
  cancellation snapshot plus a one-time lease token to the process while only
  its SHA-256 hash is sent to PostgreSQL;
- `get_owned_intent`: read the live cancellation snapshot and immutable
  identity, checking owner, token hash, and revision, then remove the token
  hash from the returned object;
- `heartbeat`: renew only the exact fenced lease;
- `mark_create_requested`: perform the cancellation-aware, fenced transition
  immediately before a provider create call;
- `register_resource`: register the exact returned provider identity under
  the same lease and revision;
- `schedule_retry`: persist a bounded retry or manual-review decision under
  the same fence.

All JSON responses are shape- and type-validated. The client rejects
unexpected fields, mismatched identities, stale revisions, malformed
timestamps, and unexpected state transitions. It never logs or returns the
stored lease-token hash.

This is still not an operational Provisioner loop: no scheduler, provider
adapter, provider credentials, external lookup/create call, process lifecycle,
or Worker handoff is implemented. In particular, a caller must reconcile
ambiguous provider outcomes with the pure policy helper and the selected
provider's documented guarantees before it can decide whether to create,
register, retry lookup, or stop. No production service should use this client
until the provider adapter, account isolation, lifecycle supervisor, and
end-to-end tests exist.
