# Provider provisioner contract

This document defines the provider-neutral contract required before a sandbox
provisioner can create real resources. It is an implementation gate, not a
provider adapter or a claim that resource provisioning is available.

## Current repository boundary

The resource registry in
`migrations/20261220g_sandbox_broker_resource_evidence.sql` requires a
non-null provider `resource_id`. The provisioner registration procedure
therefore records an already-created resource; it cannot durably record the
intent before the external create call.

That leaves a crash window:

1. The provider creates a VM or container.
2. The provisioner process crashes before `sandbox_broker_register_resource`
   commits the returned provider ID.
3. The broker has no durable resource identity to reconcile or terminate.

A retry that blindly creates again can leak duplicate resources. This is a
confirmed schema/workflow gap, not a provider-specific implementation bug.

## Required durable lifecycle

Before enabling real provisioning, persist a create intent in a dedicated
provisioning-intent record (or an equivalent schema with the same guarantees).
Do not weaken the existing evidence registry by inserting placeholder provider
IDs.

The durable intent must bind, immutably:

- broker job ID and tenant ID;
- provider identifier and configured account/project scope;
- deterministic idempotency key derived from the broker job and resource
  generation (never supplied as an arbitrary provider resource ID);
- immutable resource profile/version and bounded resource limits;
- provisioner policy/adapter version;
- intent revision and timestamps;
- lifecycle state and a bounded error/reconciliation classification.

The intent must exist before the first external side effect. A unique constraint
must prevent two intents for the same job/resource generation, and a unique
provider/account/idempotency constraint must prevent cross-job key reuse.

Suggested lifecycle:

`INTENT_RECORDED -> CREATE_REQUESTED -> RESOURCE_IDENTIFIED -> ACTIVE`

Ambiguous or failed outcomes must remain nonterminal, for example
`CREATE_UNKNOWN` or `RECONCILIATION_REQUIRED`. Do not treat a timeout as
proof that creation failed. Do not release job quota while an external resource
may exist.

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

This contract does not add a provisioner, provider SDK, runtime, scheduler,
migration, quota release, or production behavior.
