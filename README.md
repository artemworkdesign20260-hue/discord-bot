# Grox — private Discord bot builder

Grox is a private, owner-only Discord assistant. Its active development focus is generating, validating, publishing, and deploying Discord bots. Website generation and non-Discord bot deployment are disabled.

## What Grox does

- Accepts project instructions from the configured owner in one Discord channel.
- Asks follow-up questions and prepares a technical specification.
- Generates a Discord bot project (main.py, requirements.txt, and README.md).
- Runs static syntax, dependency, secret, unsafe-call, unfinished-code, and Discord startup checks.
- Requests bounded repairs from Groq and re-runs validation before publishing.
- Publishes validated files to GitHub and creates a separate Render service.
- Waits for the generated service's health endpoint to confirm Discord Gateway readiness.

Passing static QA is not proof that every bot command or integration works. The current pipeline does not execute generated code in an isolated sandbox and does not yet run a live end-to-end command test.

## Required Grox environment variables

| Variable | Purpose |
|---|---|
| DISCORD_TOKEN | Token of the Grox Discord application |
| GROX_OWNER_ID | Numeric Discord user ID allowed to use Grox |
| GROQ_API_KEY | Groq key used by Grox for generation and repair |
| CLIENT_CHANNEL_ID | Discord channel ID where the owner starts tasks |
| GROX_DATABASE_URL | Dedicated Neon PostgreSQL connection string for Grox order history |

Set secrets only in Render's private Environment settings. Never send tokens or API keys in Discord or commit them to GitHub.

## Optional publishing environment variables

| Variable | Purpose |
|---|---|
| GITHUB_TOKEN | Permission to write generated projects to GitHub |
| GITHUB_REPO | Target repository in owner/repository format |
| GITHUB_BRANCH | Target branch; defaults to main |
| RENDER_API_KEY | Permission to create Render services |
| GROX_BUILDER_DISCORD_TOKEN | Unique token for the generated Discord bot being deployed |
| GROX_BUILDER_GROQ_API_KEY | Separate Groq key for a generated bot that explicitly reads GROQ_API_KEY |

BUILDER_DISCORD_TOKEN is retained as a legacy fallback. A Discord bot token is fingerprinted and reserved for one generated project; do not reuse it for another bot. Services created before fingerprinting cannot be matched retroactively, so use a fresh, unique bot token before the first deployment after this update. Grox also blocks repeating an ambiguous Render deployment for the same order. Grox never forwards its own GROQ_API_KEY to generated projects. If a generated project needs Groq, configure a separate GROX_BUILDER_GROQ_API_KEY.

## Optional behavior settings

- GROQ_MODEL — defaults to openai/gpt-oss-120b.
- GROQ_RETRIES — retries for temporary Groq failures (default 4).
- GROQ_TPM_LIMIT, GROQ_TPM_RESERVE, GROQ_MIN_COMPLETION_TOKENS — output budgeting.
- CLIENT_TIMEOUT — seconds to wait for an owner reply (default 600).
- MAX_REQUIREMENT_ROUNDS — clarification rounds (default 3).
- MAX_TASK_LENGTH — maximum task size (default 12000).
- MAX_ACTIVE_ORDERS_PER_USER — maximum simultaneous tasks (default 3).
- PORT — health server port (default 10000).

## Discord setup

1. Create the Grox application in the Discord Developer Portal.
2. Enable Message Content Intent.
3. Invite Grox to a private server with permission to view the task channel, send messages, create threads, and send messages in threads.
4. Enable Developer Mode, copy the owner's numeric Discord user ID, and set it as GROX_OWNER_ID.
5. Set the task channel ID as CLIENT_CHANNEL_ID.
6. Add the Grox token and Groq key to Render Environment.

Grox ignores messages from every Discord account except the configured owner ID.

## Render deployment

- Build command: pip install -r requirements.txt && playwright install chromium
- Start command: python main.py
- Liveness endpoints: / and /healthz
- Readiness endpoint: /readyz

## Data persistence

Grox creates and uses its own grox_orders table in GROX_DATABASE_URL. It stores order details, conversation state, status, thread IDs, and deployment metadata. Database persistence does not automatically resume a generation interrupted by a process restart.

## QA limits

GitHub Actions runs Python compilation and unit/regression tests. Static QA inspects generated source but does not execute it. There is no isolated execution sandbox, no real Groq API test in CI, and no live Discord command test in CI. A successful CI run therefore confirms the tested code paths, not full production reliability.
