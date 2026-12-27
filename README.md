# Grox — private AI developer assistant

Grox is an owner-only Discord assistant for one configured owner. It is not a public client-order or freelance bot.

**Repository visibility is separate from runtime access:** the GitHub repositories may be public even though the running Grox bot ignores everyone except the configured owner. Do not store credentials, tokens, private data, or customer secrets in these repositories. Change repository visibility only after checking the Render GitHub integration and deployment access.

## What it does

- Accepts project instructions from the owner in the configured Discord channel.
- Asks follow-up questions and prepares a technical specification.
- Generates and deploys Discord bots only.
- Telegram and WhatsApp integrations are rejected; website, landing-page, web-app generation and Vercel deployment are disabled.
- Can publish generated Discord bot projects to GitHub and create Render services.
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
| `GITHUB_TOKEN` | Write generated project files to GitHub |
| `GITHUB_REPO` | Target repository in `owner/repository` format |
| `GITHUB_BRANCH` | Base branch used when creating an isolated project branch; defaults to `main` |
| `GROX_PROJECTS_BRANCH` | Prefix for per-project branches; defaults to `generated-projects` |
| `RENDER_API_KEY` | Create Render services for generated bots |
| `GROX_BUILDER_GROQ_API_KEY` | Optional separate Groq key for generated bots that explicitly need `GROQ_API_KEY`. Grox never forwards its own `GROQ_API_KEY`; generation stops if a generated project requests this variable and the separate key is missing. |
| `BOT2_DATABASE_URL` | Dedicated persistent PostgreSQL connection string required only when deploying the special Bot 2. Bot 2 deployment is blocked if this is missing; it is passed to the generated service as `DATABASE_URL`. Do not reuse `GROX_DATABASE_URL`. |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_API_ID`, `TELEGRAM_API_HASH` | Legacy variables only. The current builder rejects Telegram projects and does not pass these credentials to generated services. |

For each generated Discord bot, Grox now requests the bot token through the private `/provide-bot-token` Discord form. Do not send the token in channel messages or commit it to GitHub. Grox validates it with Discord, stores only its SHA-256 fingerprint in Neon, and passes the raw token directly to the generated Render service as `DISCORD_TOKEN`.

If a required integration is not configured, the corresponding publishing step cannot run.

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

**Before deploying the current lease-aware runtime to a new Neon database**, run these owner-run migrations in order in the Neon SQL Editor:

1. `migrations/001_grox_database.sql` creates the order tables and ID sequence, sets the sequence default, and grants the runtime role its base table/sequence permissions.
2. `migrations/2026-12-17-discord-application-identity.sql` adds `bot_id` and its unique partial index. Its legacy backfill affects only order `1049` if that row exists.
3. `migrations/2026-12-21-active-order-leases.sql` adds the lease owner, generation, and expiry columns to `grox_orders`. This migration deliberately grants no privileges: verify that the configured runtime role can read and update the lease columns before starting the service.
4. `migrations/2026-12-21-token-reservation-order-uniqueness.sql` enforces one token reservation per order. It stops if duplicate `order_id` reservations exist; review those rows manually rather than deleting them automatically.
5. `migrations/2026-12-22-order-operation-ledger.sql` creates the durable provider-operation ledger, attempt history, observations, and integrity triggers. It deliberately does not grant runtime-role privileges.
6. `migrations/2026-12-26-order-operation-ledger-json-bounds.sql` adds database-side size checks for provider identity, operation result, and observation evidence. It does not grant privileges or apply itself at runtime; inspect existing ledger rows first because the migration intentionally fails if any stored JSONB value exceeds its 16 KiB textual representation limit.

The Python Ledger helper separately caps canonical UTF-8 JSON objects at 8 KiB before database I/O. PostgreSQL's JSONB text representation has different formatting, so the database applies a 16 KiB representation ceiling as a second guard for alternate writers. These size bounds do not replace provider-specific field allowlists or secret redaction; those remain required before production Ledger dispatch is enabled.

The current startup guard requires all three operation-ledger tables, all seven expected enabled triggers wired to their expected functions, and the runtime privileges checked by `initialize_database()`. For the default runtime role `grox_runtime`, grant exactly the table privileges checked by the current code (substitute the actual role name if different):

```sql
GRANT SELECT, INSERT, UPDATE
    ON public.grox_order_operations TO grox_runtime;
GRANT INSERT
    ON public.grox_order_operation_attempts TO grox_runtime;
GRANT SELECT, INSERT
    ON public.grox_order_operation_observations TO grox_runtime;
```

The active-order lease migration also grants no privileges. Confirm that the runtime role already has the required access to `grox_orders` and its lease columns; do not give the runtime role schema-owner or migration privileges merely to make startup pass.

The runtime allocates IDs with PostgreSQL `nextval()` and does not run privileged ALTER TABLE or ALTER SEQUENCE commands during startup. Set `GROX_DATABASE_URL` to the connection string for the runtime role, not the database owner. Keep the connection string private and add it only to the Grox Render service's Environment settings. Do not use Bot 2's `DATABASE_URL` or `BOT2_DATABASE_URL` for Grox.

At startup, Grox fails closed if the order-ID sequence is missing or behind, lease columns are missing, the ledger tables/triggers are incomplete or disabled, or required runtime privileges are absent. Startup recovery marks only expired active orders with no unresolved `SUBMISSION_POSSIBLE` or `OUTCOME_UNKNOWN` provider operation as `INTERRUPTED`; orders with unresolved provider work are preserved for reconciliation. Grox does not automatically resume interrupted generation. Neon Free also has usage limits, and compute can be suspended when monthly quotas are exhausted.

## Local syntax check

```bash
python -m py_compile main.py
```

The GitHub Actions workflow runs this syntax check on pushes to the Grox branch and pull requests targeting `main`. Passing syntax checks does not replace integration tests against Discord, Groq, GitHub, or Render.
