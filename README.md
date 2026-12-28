# Grox — private AI developer assistant

Grox is an owner-only Discord assistant for one configured owner. It is not a public client-order or freelance bot.

**Repository visibility is separate from runtime access:** the GitHub repositories may be public even though the running Grox bot ignores everyone except the configured owner. Do not store credentials, tokens, private data, or customer secrets in these repositories. Change repository visibility only after checking the Render GitHub integration and deployment access.

## What it does

- Accepts project instructions from the owner in the configured Discord channel.
- Asks follow-up questions and prepares a technical specification.
- Generates and deploys Discord bots only.
- Telegram and WhatsApp integrations are rejected; website, landing-page, web-app generation and Vercel deployment are disabled.
- Can publish generated Discord bot projects to GitHub and create Render services.
- Every generated Discord bot must pass `python main.py --self-test` in a disposable, network-isolated Docker container before Grox creates its Render service. The container receives only dummy credentials, has no network, uses read-only project/wheel mounts, and has CPU, memory, process, filesystem, and time limits. If the workflow is unavailable or any self-test fails, Grox does not create the Render service. Bot 2 also retains its additional task-specific checks.
- If a generated Discord bot's Render service is created but Discord readiness is not yet confirmed (for example, the bot has not been invited to a server), Grox persists the existing service identity and schedules bounded readiness retries. It checks that same service rather than creating a duplicate.
- Publishes each generated bot to its own Git branch (by default `generated-projects/<project-slug>`), preventing a new bot from triggering redeploys of other generated bot services.
- Publishes every generated project as one Git tree and one Git commit; a new project branch is created only after the complete commit exists. A failed tree/commit/ref operation stops deployment rather than leaving Grox to continue with a partially uploaded project.

## Required Render environment variables

| Variable | Purpose |
|---|---|
| `DISCORD_TOKEN` | Token of the Grox Discord application |
| `GROX_OWNER_ID` | Numeric Discord user ID of the only person allowed to use Grox |
| `GROQ_API_KEY` | Grox conversations, requirement analysis, planning, orchestration, and independent code review |
| `GEMINI_API_KEY` | Gemini API key used only to generate and repair project code; code generation fails closed if this key is missing (no fallback to Groq) |
| `CLIENT_CHANNEL_ID` | Numeric ID of the Discord text channel where the owner starts tasks |
| `GROX_DATABASE_URL` | Dedicated Neon PostgreSQL connection string for Grox's saved tasks and order history |

Grox can start without `GEMINI_API_KEY`, but project generation stays disabled until the key is configured.

Do not post tokens or API keys in Discord, GitHub, or this README. Set them only in the Render service's private Environment settings.

## Optional integrations

| Variable | Purpose |
|---|---|
| `VERCEL_TOKEN` | Legacy variable; website deployment is disabled and this key is not used by the active workflow |
| `GITHUB_TOKEN` | Publish generated project files and dispatch/read the isolated generated Discord bot self-test workflow. Fine-grained tokens need repository Contents: read/write and Actions: read. |
| `GITHUB_REPO` | Target repository in `owner/repository` format |
| `GITHUB_BRANCH` | Base branch used when creating an isolated project branch; defaults to `main` |
| `GROX_PROJECTS_BRANCH` | Prefix for per-project branches; defaults to `generated-projects` |
| `RENDER_API_KEY` | Create Render services for generated bots |
| `GROX_BUILDER_GROQ_API_KEY` | Optional separate Groq key for generated bots that explicitly need `GROQ_API_KEY`. Grox never forwards its own `GROQ_API_KEY`; generation stops if a generated project requests this variable and the separate key is missing. |
| `BOT2_DATABASE_URL` | Dedicated persistent PostgreSQL connection string required only when deploying the special Bot 2. Bot 2 deployment is blocked if this is missing; it is passed to the generated service as `DATABASE_URL`. Do not reuse `GROX_DATABASE_URL`. |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_API_ID`, `TELEGRAM_API_HASH` | Legacy variables only. The current builder rejects Telegram projects and does not pass these credentials to generated services. |

For each generated Discord bot, Grox now requests the bot token through the private `/provide-bot-token` Discord form. Do not send the token in channel messages or commit it to GitHub. Grox validates it with Discord, stores only its SHA-256 fingerprint in Neon, and passes the raw token directly to the generated Render service as `DISCORD_TOKEN`.

If a required integration is not configured, the corresponding publishing step cannot run.

The generated Discord bot self-test workflow is defined in `.github/workflows/grox-sandbox-self-test.yml` and runs only from the repository's default branch after a `repository_dispatch`. It checks out the exact published project commit. The host runner downloads wheels only; it does not install or execute generated code. Wheels are installed offline inside a pinned Python container with no network or Grox secrets. The container is a defense-in-depth boundary, not a guarantee against every possible container-runtime or kernel vulnerability.

## Optional behavior settings

- `GROQ_MODEL` — defaults to `openai/gpt-oss-120b`.
- `GEMINI_MODEL` — defaults to `gemini-3.8-flash`.
- `GEMINI_RETRIES` — bounded Gemini retry count (default 3).
- `GEMINI_API_TIMEOUT_SECONDS` — Gemini request timeout (default 180).
- `GROQ_RETRIES` — retry count for temporary Groq failures (default 4).
- `GROQ_TPM_LIMIT` — conservative rolling 60-second token budget (default 8000).
- `GROQ_TPM_RESERVE` — tokens kept free for other workspace usage (default 700).
- `GROQ_MIN_COMPLETION_TOKENS` — minimum allowed completion reservation (default 256).
- `CLIENT_TIMEOUT` — seconds to wait for an owner reply (default 600).
- `MAX_REQUIREMENT_ROUNDS` — maximum clarification rounds (default 3).
- `MAX_TASK_LENGTH` — maximum task/message size (default 12000).
- `POST_DELIVERY_TIMEOUT` — follow-up window in seconds (default 86400).
- `MAX_ACTIVE_ORDERS_PER_USER` — maximum simultaneous tasks (default 3).
- `PORT` — health server port (default 10000).
- `BOT2_DEPLOY_WAIT_SECONDS` — maximum time to verify a generated service's Render deploy and health endpoint (default 600).
- `BOT2_HEALTH_POLL_INTERVAL` — seconds between Render deploy/health checks (default 15).

`BOT2_DATABASE_URL` is required for the separate Bot 2 lead-finding project because Render Free local storage is ephemeral. `BOT2_DEPLOY_WAIT_SECONDS` and `BOT2_HEALTH_POLL_INTERVAL` are optional verification settings. These settings are not Grox's own order database. The Render deployment helper also rejects unapproved environment-variable names and unsafe project root paths.

## Discord setup

1. Create or open the Grox application in the Discord Developer Portal.
2. Enable the Message Content Intent.
3. Invite the bot to your private server with permission to view the task channel, send messages, create public threads, and send messages in threads.
4. Enable Developer Mode in Discord, copy your own user ID, and set that numeric value as `GROX_OWNER_ID`.
5. Copy the task channel ID into `CLIENT_CHANNEL_ID`.
6. Add the bot token, Groq API key, and Gemini API key to Render Environment variables.

Grox ignores messages from every Discord account except the configured owner ID.

## Render deployment

- Python runtime is pinned to 3.14.3 in `.python-version`; direct production dependencies are pinned in `requirements.txt`.
- Build command: `pip install -r requirements.txt && playwright install chromium`
- Start command: `python main.py`
- Liveness endpoints: `/` and `/healthz`
- Readiness endpoint: `/readyz` (requires both Discord Gateway readiness and a successful Neon `SELECT 1`).
- Generated bot delivery requires Render's latest deploy status to be `live`, followed by a successful application health check and `discord_ready: true`.

## Grox data persistence

Grox requires a dedicated `GROX_DATABASE_URL` connection string. The database stores task details, requirement conversations, statuses, thread IDs, deployment metadata, and SHA-256 fingerprints of reserved Discord bot tokens. Raw bot tokens are never stored in Neon.

**Before connecting a new Neon database**, run both migrations in order in the Neon SQL Editor as the database owner:

1. `migrations/001_grox_database.sql` creates the order tables and ID sequence, sets the sequence default, and grants the runtime role its required table/sequence permissions.
2. `migrations/2026-12-17-discord-application-identity.sql` adds the `bot_id` column and its unique partial index, which the current runtime requires when reserving generated Discord bots. Its legacy backfill affects only the existing order `1049` if that row is present.

Both migrations are safe to rerun. The first never moves an already-used sequence backwards. The scripts grant access to the production role `grox_runtime`; change that role name in the GRANT statements of the first migration if your runtime connection uses a different role.

The runtime allocates IDs with PostgreSQL `nextval()` and does not run privileged ALTER TABLE or ALTER SEQUENCE commands during startup. Set `GROX_DATABASE_URL` to the connection string for the runtime role, not the database owner.

Keep the connection string private and add it only to the Grox Render service's Environment settings. Do not use Bot 2's `DATABASE_URL` or `BOT2_DATABASE_URL` for Grox.

On startup, Grox validates that the owner-run migration created an order-ID sequence that is not behind saved records, counts saved records, and marks unfinished orders as INTERRUPTED. The runtime role performs no privileged ALTER operations; if the sequence is missing or behind, startup stops with instructions to rerun the migration. Grox does not reload interrupted orders into active tasks or automatically resume generation. Neon Free also has usage limits, and compute can be suspended when monthly quotas are exhausted.

## Local syntax check

```bash
python -m py_compile main.py
```

The GitHub Actions workflow runs this syntax check on pushes to the Grox branch and pull requests targeting `main`. Passing syntax checks does not replace integration tests against Discord, Groq, GitHub, or Render.
