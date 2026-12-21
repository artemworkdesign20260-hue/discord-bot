# Generated project verification boundary

## Scope

This note records what the current Grox generation pipeline proves, what it does
not prove, and the gate required before generated code is described as runtime
verified. It does not change generation, publication, deployment, or production.

## Confirmed current pipeline

The inspected `main` implementation has these gates:

1. Gemini generates the Python source. Groq creates a bounded technical plan
   and separately reviews generated Python and `requirements.txt` in chunks.
2. `validate_generated_project` performs deterministic checks, including
   Python AST parsing, required files, import/dependency consistency, selected
   unsafe Python APIs, secret-like literals, and Discord runtime wiring.
3. Groq's reviewer must return a parseable approval. A rejection is sent back
   through the generation retry loop; a reviewer error or truncated response
   fails closed.
4. Only after these checks does the generation function return the project
   files to the publication/deployment orchestration.

The inspected workflow
`.github/workflows/generated-project-tests.yml` runs the repository's
`unittest discover -s tests -v` suite on Python 3.12 and 3.14. The generated
project validation tests exercise the static validator. The generation
pipeline tests use stubbed validator/reviewer callbacks to verify orchestration
and rejection behavior.

## What this does not prove

- AST parsing and static checks do not prove that the generated program imports,
  starts, remains healthy, or behaves correctly at runtime.
- An LLM review is a useful second opinion, not a deterministic security proof.
  Chunked review can miss cross-file or cross-chunk interactions.
- Passing the repository's unit tests does not mean each newly generated bot
  has been executed or integration-tested.
- Running generated code or installing its dependencies directly on the
  Grox host would execute untrusted code and package build/install hooks. It
  must not be used as a substitute for an isolated test environment.

Therefore current status should be described as **statically validated and
LLM-reviewed**, not **runtime verified**.

## Required safe runtime-verification gate

Before claiming a generated bot is runtime verified, add a separate disposable
runner with all of these properties:

1. A fresh isolated environment per generated project (container or equivalent
   strong isolation); never execute generated code in the Grox process.
2. No host filesystem, Docker socket, cloud credentials, Discord token,
   GitHub token, Render key, Neon URL, or other production secret mounted.
3. Network disabled by default. If a test genuinely needs network access, use
   an explicit allowlist/proxy and test-only credentials with strict quotas.
4. CPU, memory, process count, disk, and wall-clock limits; terminate the whole
   sandbox on timeout and delete it afterwards.
5. Dependency installation occurs only inside the disposable sandbox, with
   bounded install time and package count. The current generator's pinned
   dependency mapping should remain the source of allowed packages; do not
   accept arbitrary generated package URLs or VCS dependencies.
6. Run compile/import/startup checks and project-specific tests using fake
   Discord/provider clients. Do not connect to a real Discord guild or deploy
   a Render service during verification.
7. Capture bounded, redacted logs and a machine-readable result tied to the
   exact source digest, dependency manifest digest, runner image/version, and
   test policy version.
8. Treat timeout, sandbox failure, missing test coverage, or ambiguous results
   as **not verified**. Do not publish/deploy as a verified success.

## Implementation gate

Do not implement an improvised local subprocess runner or claim that a Python
AST scan is a sandbox. First select and threat-model the isolation technology,
prove that secrets and host resources are inaccessible, and add adversarial
tests for escape attempts, resource exhaustion, network denial, cleanup, and
result-to-source digest binding. Until then, retain the current static and LLM
checks, clearly label their assurance level, and do not claim runtime
verification.
