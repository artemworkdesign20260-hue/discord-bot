import asyncio
import ast
import os
import re
import uuid
import random
import base64
import json
import hashlib
import time
import signal
import sys
from dataclasses import asdict, dataclass
from urllib.parse import quote

import aiohttp
from google import genai
from github_atomic_publish import publish_files_atomically, generated_project_branch, GitHubPublicationOutcomeUncertain, verify_branch_commit_read_only
from sandbox_runner import run_generated_project_self_test, validate_sandbox_reference
from groq_retry import is_groq_tpm_limit_error, is_retryable_groq_error, parse_retry_delay_seconds
from project_generation import generate_discord_project
from gemini_provider import generate_gemini_text
from dual_brain import review_generated_project
from render_deploy import build_render_service_payload, normalize_render_service_response, normalize_discord_token, requires_groq_api_key, requires_database_url, validate_bot2_storage, RenderServiceCreationError, render_creation_outcome_uncertain, render_service_matches_request, render_recovery_identity_from_order, render_owner_id_from_response, render_recovery_payload_updates, select_render_service_candidate
from grox_platform import detect_bot_platform, is_website_project
from order_intent import has_order_intent
from order_limits import reserve_order_slot, release_order_slot
from discord_invite_permissions import infer_invite_permissions
from shutdown_control import wait_or_shutdown
from discord_session import close_http_session
from env_config import normalize_groq_tpm_settings, parse_int_setting
from runtime_coordination import allocate_order_id, insert_order_if_new, validate_order_id_sequence
import asyncpg
from aiohttp import web

import discord
from discord import app_commands
from discord.ext import commands
from discord_token_flow import PendingDiscordTokenRequests, normalize_submitted_token

from playwright.async_api import async_playwright



# ============================================================
# ENVIRONMENT VARIABLES
# ============================================================

DISCORD_TOKEN = normalize_discord_token(os.getenv("DISCORD_TOKEN"))
GROQ_API_KEY = os.getenv("GROQ_API_KEY")
VERCEL_TOKEN = os.getenv("VERCEL_TOKEN")

# Optional GitHub/Render integration for generated Discord bots.
# Grox can still start in owner-only diagnostic mode before these are configured.
RENDER_API_KEY = os.getenv("RENDER_API_KEY")
GITHUB_TOKEN = os.getenv("GITHUB_TOKEN")
GITHUB_REPO = os.getenv("GITHUB_REPO")
GITHUB_BRANCH = os.getenv("GITHUB_BRANCH", "main").strip() or "main"
# Each generated bot gets its own Git branch so a new project cannot redeploy
# every other Render service watching the generated-projects repository.
GROX_PROJECTS_BRANCH = (
    os.getenv("GROX_PROJECTS_BRANCH", "generated-projects").strip().strip("/")
    or "generated-projects"
)

# Optional Telegram credentials passed to generated Telegram projects.
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAM_API_ID = os.getenv("TELEGRAM_API_ID")
TELEGRAM_API_HASH = os.getenv("TELEGRAM_API_HASH")

# Dedicated database for Grox's own persistent order history.
# This is deliberately separate from Bot 2's DATABASE_URL.
GROX_DATABASE_URL = os.getenv("GROX_DATABASE_URL")

# Optional durable database connection for generated Bot 2 projects.
# On Render, SQLite files may be lost when an instance is replaced unless
# a persistent disk is configured. Prefer PostgreSQL via DATABASE_URL.
BOT2_DATABASE_URL = (
    os.getenv("BOT2_DATABASE_URL")
)
BOT2_MIN_GUILD_MEMBERS = parse_int_setting(os.getenv("BOT2_MIN_GUILD_MEMBERS"), 500, minimum=0, maximum=1_000_000)
BOT2_DEPLOY_WAIT_SECONDS = parse_int_setting(os.getenv("BOT2_DEPLOY_WAIT_SECONDS"), 600, minimum=30, maximum=3600)
BOT2_HEALTH_POLL_INTERVAL = parse_int_setting(os.getenv("BOT2_HEALTH_POLL_INTERVAL"), 15, minimum=1, maximum=120)

CLIENT_CHANNEL_ID = os.getenv("CLIENT_CHANNEL_ID")
GROX_OWNER_ID = os.getenv("GROX_OWNER_ID", "").strip()

# ============================================================
# SECRET REDACTION
# ============================================================

_SECRET_ENV_NAME_RE = re.compile(
    r"(?:TOKEN|API_KEY|SECRET|PASSWORD|DATABASE_URL|API_HASH|PRIVATE_KEY)",
    re.IGNORECASE,
)
_SECRET_VALUE_PATTERNS = (
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}", re.IGNORECASE),
    re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}", re.IGNORECASE),
    re.compile(r"mfa\.[A-Za-z0-9_-]{20,}", re.IGNORECASE),
    re.compile(r"(?<![A-Za-z0-9])[A-Za-z0-9_-]{24,}\.[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{20,}(?![A-Za-z0-9])"),
)


def redact_sensitive_text(value) -> str:
    """Remove configured secrets and common credential formats from diagnostics."""
    result = str(value)
    for name, secret in os.environ.items():
        if _SECRET_ENV_NAME_RE.search(name) and secret and len(secret) >= 6:
            result = result.replace(secret, "[REDACTED]")
    for pattern in _SECRET_VALUE_PATTERNS:
        result = pattern.sub("[REDACTED]", result)
    return result


def safe_exception(error: Exception) -> str:
    """Return only the exception class; raw messages may contain credentials or user data."""
    return type(error).__name__


def safe_error_detail(error: Exception, limit: int = 1200) -> str:
    """Expose sanitized diagnostics for expected and unexpected exceptions."""
    error_type = type(error).__name__
    try:
        detail = redact_sensitive_text(str(error)).strip()
        detail = re.sub(r"(?i)(bearer\s+)[^\s]+", r"\1[REDACTED]", detail)
        # Keep diagnostics compact and prevent control characters from shaping
        # Discord messages or log output.
        detail = re.sub(r"[\r\n\t]+", " ", detail)
        detail = re.sub(r"\s+", " ", detail).strip()
    except Exception:
        return error_type
    if not detail:
        return error_type
    return f"{error_type}: {detail[:limit]}"



GROQ_MODEL = os.getenv(
    "GROQ_MODEL",
    "openai/gpt-oss-120b"
)

# Gemini is a dedicated code-generation/fix provider. Groq remains the
# conversation, planning, orchestration, and independent code-review provider.
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.8-flash").strip()
GEMINI_RETRIES = parse_int_setting(os.getenv("GEMINI_RETRIES"), 3, minimum=0, maximum=6)
GEMINI_API_TIMEOUT_SECONDS = parse_int_setting(
    os.getenv("GEMINI_API_TIMEOUT_SECONDS"), 180, minimum=15, maximum=600
)
GEMINI_CLIENT = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None

# Keep provider HTTP waits separate from the 10-minute client task timeout.
GROQ_API_TIMEOUT_SECONDS = parse_int_setting(os.getenv("GROQ_API_TIMEOUT_SECONDS"), 120, minimum=10, maximum=600)

# Groq TPM guard. Keep a safety margin because the provider counts input,
# reserved output tokens, and other requests made during the same minute.
GROQ_TPM_LIMIT = parse_int_setting(os.getenv("GROQ_TPM_LIMIT"), 8000, minimum=1024, maximum=1_000_000)
GROQ_TPM_RESERVE = parse_int_setting(os.getenv("GROQ_TPM_RESERVE"), 700, minimum=0, maximum=100_000)
GROQ_MIN_COMPLETION_TOKENS = parse_int_setting(os.getenv("GROQ_MIN_COMPLETION_TOKENS"), 256, minimum=64, maximum=3000)
GROQ_TPM_LIMIT, GROQ_TPM_RESERVE, GROQ_MIN_COMPLETION_TOKENS = normalize_groq_tpm_settings(
    GROQ_TPM_LIMIT,
    GROQ_TPM_RESERVE,
    GROQ_MIN_COMPLETION_TOKENS,
)

CLIENT_TIMEOUT = parse_int_setting(os.getenv("CLIENT_TIMEOUT"), 600, minimum=30, maximum=86400)

# How long Grox stays available for follow-up questions and revisions
# after the project is delivered. Discord threads auto-archive, so 24h
# is a practical default.
POST_DELIVERY_TIMEOUT = parse_int_setting(os.getenv("POST_DELIVERY_TIMEOUT"), 86400, minimum=60, maximum=604800)

# Maximum number of clarification rounds before Grox builds the final TЗ.
MAX_REQUIREMENT_ROUNDS = parse_int_setting(os.getenv("MAX_REQUIREMENT_ROUNDS"), 3, minimum=1, maximum=10)

PORT = parse_int_setting(os.getenv("PORT"), 10000, minimum=1, maximum=65535)


# ============================================================
# SECURITY / PROJECT SETTINGS
# ============================================================

MAX_TASK_LENGTH = parse_int_setting(os.getenv("MAX_TASK_LENGTH"), 12000, minimum=256, maximum=12000)

GROQ_RETRIES = parse_int_setting(os.getenv("GROQ_RETRIES"), 4, minimum=0, maximum=8)

MAX_WEBSITE_FIX_ATTEMPTS = 4

# How often the approval/payment state is checked.
STATE_CHECK_INTERVAL = 1

# Maximum number of simultaneously open orders (threads) per client.
MAX_ACTIVE_ORDERS_PER_USER = parse_int_setting(os.getenv("MAX_ACTIVE_ORDERS_PER_USER"), 3, minimum=1, maximum=20)

# Grox is a private, owner-only developer assistant. Every Discord action
# and every deployment must originate from this single configured account.


# ============================================================
# CHECK ENVIRONMENT
# ============================================================

required_variables = {
    "DISCORD_TOKEN": DISCORD_TOKEN,
    "GROQ_API_KEY": GROQ_API_KEY,
    "CLIENT_CHANNEL_ID": CLIENT_CHANNEL_ID,
    "GROX_OWNER_ID": GROX_OWNER_ID,
    "GROX_DATABASE_URL": GROX_DATABASE_URL,
}

missing_variables = [
    name
    for name, value in required_variables.items()
    if not value
]

if missing_variables:
    raise RuntimeError(
        "Відсутні Environment Variables: "
        + ", ".join(missing_variables)
    )


try:
    CLIENT_CHANNEL_ID = int(CLIENT_CHANNEL_ID)
except ValueError:
    raise RuntimeError(
        "CLIENT_CHANNEL_ID повинен бути числом."
    )

try:
    GROX_OWNER_ID = int(GROX_OWNER_ID)
except ValueError:
    raise RuntimeError(
        "GROX_OWNER_ID повинен бути Discord ID власника (лише цифри)."
    )


# ============================================================
# GROQ CLIENT CONFIGURATION
# ============================================================

if not GROQ_API_KEY:
    raise RuntimeError("Відсутня Environment Variable: GROQ_API_KEY")

print(f"[GROQ] API configured. Model: {GROQ_MODEL}")

print("[SECURITY] Owner-only mode enabled.")


# ============================================================
# DISCORD
# ============================================================

intents = discord.Intents.default()
intents.message_content = True
intents.messages = True
intents.guilds = True

bot = commands.Bot(
    command_prefix="!",
    intents=intents
)


pending_discord_token_requests = PendingDiscordTokenRequests()
application_commands_synced = False
GENERATED_BOT_TOKEN_WAIT_SECONDS = 600


async def validate_discord_bot_token(token: str) -> str | None:
    """Return the Discord application bot ID for a valid token, without logging it."""
    try:
        timeout = aiohttp.ClientTimeout(total=15)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get("https://discord.com/api/v10/users/@me", headers={"Authorization": f"Bot {token}"}) as response:
                if response.status != 200:
                    return None
                payload = await response.json(content_type=None)
                if not isinstance(payload, dict) or payload.get("bot") is not True:
                    return None
                bot_id = payload.get("id")
                if not isinstance(bot_id, str) or not bot_id.isdigit() or not 17 <= len(bot_id) <= 20:
                    return None
                return bot_id
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
        return None


class GeneratedDiscordBotTokenModal(discord.ui.Modal, title="Токен нового Discord-бота"):
    token_input = discord.ui.TextInput(label="Токен Discord-застосунку", placeholder="Встав сюди токен нового бота", min_length=30, max_length=100, required=True)

    def __init__(self, order_id: int):
        super().__init__()
        self.order_id = order_id

    async def on_submit(self, interaction: discord.Interaction):
        if interaction.user.id != GROX_OWNER_ID:
            await interaction.response.send_message("🔒 Це приватна дія, доступна лише власнику Grox.", ephemeral=True)
            return
        token = normalize_submitted_token(self.token_input.value)
        if token is None:
            await interaction.response.send_message("❌ Формат токена некоректний. Перевір значення й спробуй ще раз.", ephemeral=True)
            return
        if token == DISCORD_TOKEN:
            await interaction.response.send_message("🔒 Це токен самого Grox. Потрібен окремий токен нового бота.", ephemeral=True)
            return
        if not pending_discord_token_requests.is_pending(self.order_id):
            await interaction.response.send_message("⌛ Для цього замовлення зараз немає активного запиту токена.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        bot_id = await validate_discord_bot_token(token)
        if bot_id is None:
            await interaction.followup.send("❌ Discord не підтвердив цей токен як чинний токен бота. Перевір його в Developer Portal.", ephemeral=True)
            return
        if bot.user is not None and bot_id == str(bot.user.id):
            await interaction.followup.send("🔒 Це той самий Discord-застосунок, що й у Grox. Потрібен окремий застосунок для нового бота.", ephemeral=True)
            return
        if not pending_discord_token_requests.resolve(self.order_id, token, bot_id):
            await interaction.followup.send("⌛ Запит токена вже завершився. Запусти замовлення повторно.", ephemeral=True)
            return
        await interaction.followup.send("✅ Токен перевірено й передано Grox для цього замовлення. Сам токен не відображається в чаті.", ephemeral=True)


@bot.tree.command(name="provide-bot-token", description="Приватно передати токен Discord-бота для активного замовлення Grox")
@app_commands.describe(order_id="Номер активного замовлення Grox")
async def provide_bot_token(interaction: discord.Interaction, order_id: int):
    if interaction.user.id != GROX_OWNER_ID:
        await interaction.response.send_message("🔒 Ця команда доступна лише власнику Grox.", ephemeral=True)
        return
    if not pending_discord_token_requests.is_pending(order_id):
        await interaction.response.send_message("⌛ Для цього замовлення немає активного запиту токена.", ephemeral=True)
        return
    await interaction.response.send_modal(GeneratedDiscordBotTokenModal(order_id))


async def request_generated_discord_token(order, thread) -> tuple[str, str] | None:
    try:
        pending_discord_token_requests.begin(order.order_id)
    except RuntimeError:
        await retry_discord_request(thread.send, "⚠️ Для цього замовлення вже очікується приватне введення токена.")
        return None
    try:
        await retry_discord_request(
            thread.send,
            "🔐 **Потрібен окремий токен нового Discord-бота.**\n\n"
            f"Відкрий приватну форму командою `/provide-bot-token` і вкажи номер замовлення `{order.order_id}`. "
            "Токен не надсилай повідомленням у чат. Форма доступна лише власнику Grox; токен буде перевірено через Discord і передано напряму в Render.\n\n"
            "Очікування — до 10 хвилин.",
        )
        return await pending_discord_token_requests.wait(order.order_id, GENERATED_BOT_TOKEN_WAIT_SECONDS)
    except asyncio.TimeoutError:
        await retry_discord_request(thread.send, "⌛ Час очікування токена минув. Жоден токен не збережено, публікацію та Render-розгортання не виконано.")
        return None
    finally:
        pending_discord_token_requests.cancel(order.order_id)


# ============================================================
# ORDER DATA
# ============================================================

@dataclass
class Order:
    order_id: int
    discord_message_id: int
    client_id: int
    client_name: str

    budget: int = 0

    thread_id: int = 0

    task: str = ""
    project_type: str = ""
    complexity: str = ""
    price_reason: str = ""

    client_budget: int | None = None
    client_approved_price: bool = False

    site_url: str | None = None
    site_code: str | None = None

    # Generated software-bot deployment information.
    project_repo_path: str | None = None
    project_branch: str | None = None
    project_commit_sha: str | None = None
    sandbox_request_id: str | None = None
    sandbox_run_id: int | None = None
    sandbox_run_url: str | None = None
    sandbox_status: str | None = None
    deployment_url: str | None = None
    render_service_id: str | None = None
    render_service_name: str | None = None

    status: str = "WAITING_TZ"

    # Safe diagnostic metadata for future failed orders (no raw exception text).
    error_type: str | None = None
    error_stage: str | None = None

    # Used to prevent stale/duplicate approval handling.
    approval_message_id: int = 0


active_orders: set[int] = set()
order_tasks: set[asyncio.Task] = set()
recovered_order_verification_task: asyncio.Task | None = None
recovered_order_verification_requested = False
recovered_order_verification_lock = asyncio.Lock()

# Suppress rapid repeats of the same owner request when Discord is rate-limiting
# Grox's acknowledgement. This is intentionally in-memory and time-bounded.
DUPLICATE_ORDER_WINDOW_SECONDS = 600
recent_order_prompts: dict[tuple[int, str], tuple[float, int]] = {}

# Number of currently building orders per client (see MAX_ACTIVE_ORDERS_PER_USER).
active_clients: dict[int, int] = {}

# Discord bot tokens are reserved by SHA-256 fingerprint in Neon.
# Raw tokens are never written to the database.

db_pool: asyncpg.Pool | None = None


async def initialize_database():
    """Create Grox's own tables and restore saved order records."""
    global db_pool

    if not GROX_DATABASE_URL:
        raise RuntimeError("Відсутня Environment Variable: GROX_DATABASE_URL")

    # Neon connection strings include libpq query parameters such as
    # sslmode/channel_binding. asyncpg uses ssl=True instead.
    if db_pool is not None:
        await db_pool.close()
        db_pool = None

    database_dsn = GROX_DATABASE_URL.split("?", 1)[0]
    db_pool = await asyncpg.create_pool(
        dsn=database_dsn,
        ssl=True,
        min_size=0,
        max_size=3,
        max_inactive_connection_lifetime=240,
        command_timeout=30,
    )

    async with db_pool.acquire() as connection:
        await connection.execute("""
            CREATE TABLE IF NOT EXISTS grox_orders (
                order_id BIGINT PRIMARY KEY,
                discord_message_id BIGINT NOT NULL UNIQUE,
                client_id BIGINT NOT NULL,
                status TEXT NOT NULL,
                payload JSONB NOT NULL,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)
        await connection.execute("""
            CREATE TABLE IF NOT EXISTS grox_discord_token_reservations (
                token_fingerprint TEXT PRIMARY KEY,
                order_id BIGINT NOT NULL,
                reserved_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)
        # Verify the owner-run migration has prepared the sequence. The runtime
        # role is intentionally not granted privileged ALTER permissions.
        await validate_order_id_sequence(connection)
        has_bot_id_column = await connection.fetchval(
            """
            SELECT EXISTS (
                SELECT 1
                FROM information_schema.columns
                WHERE table_schema = 'public'
                  AND table_name = 'grox_discord_token_reservations'
                  AND column_name = 'bot_id'
            )
            """
        )
        if not has_bot_id_column:
            raise RuntimeError(
                "Grox database is missing the required bot_id column. "
                "Run migrations/2026-12-17-discord-application-identity.sql "
                "as the database owner."
            )
        has_bot_id_unique_index = await connection.fetchval(
            """
            SELECT EXISTS (
                SELECT 1
                FROM pg_indexes
                WHERE schemaname = 'public'
                  AND tablename = 'grox_discord_token_reservations'
                  AND indexname = 'grox_discord_token_reservations_bot_id_key'
                  AND indexdef ILIKE '%UNIQUE%'
                  AND indexdef ILIKE '%(bot_id)%'
            )
            """
        )
        if not has_bot_id_unique_index:
            raise RuntimeError(
                "Grox database is missing the unique bot_id reservation index. "
                "Run migrations/2026-12-17-discord-application-identity.sql "
                "as the database owner."
            )
        restored = await connection.fetchval(
            "SELECT COUNT(*) FROM grox_orders"
        )
        interrupted_result = await connection.execute(
            """
            UPDATE grox_orders
            SET status = 'INTERRUPTED',
                payload = jsonb_set(payload, '{status}', to_jsonb('INTERRUPTED'::text), true),
                updated_at = NOW()
            WHERE status IN ('WAITING_TZ', 'IN_PROGRESS')
            """
        )

    interrupted = int(interrupted_result.rsplit(" ", 1)[-1])
    try:
        orphaned_reservations = await release_orphaned_generated_discord_tokens()
        if orphaned_reservations:
            print(
                f"[TOKEN RECOVERY] Released {orphaned_reservations} orphaned "
                "reservation(s) for orders with no Render service identity."
            )
    except asyncio.CancelledError:
        raise
    except Exception as error:
        print(
            f"[TOKEN RECOVERY] Cleanup unavailable ({type(error).__name__}); "
            "reservations retained for safety."
        )

    print(
        f"[DATABASE] Neon connected; found {restored} saved order(s); "
        f"marked {interrupted} interrupted order(s)."
    )

    try:
        await recover_uncertain_github_publications()
    except asyncio.CancelledError:
        raise
    except Exception as error:
        print(
            f"[GITHUB PUBLICATION RECOVERY] Startup verification unavailable ({type(error).__name__}); "
            "uncertain publications remain reserved for manual review."
        )

    try:
        await recover_unlinked_render_services()
    except asyncio.CancelledError:
        raise
    except Exception as error:
        print(
            f"[RENDER RECOVERY] Startup reconciliation unavailable "
            f"({type(error).__name__}); Grox will continue without creating services."
        )


RENDER_RECOVERY_PAGE_SIZE = 1
RENDER_RECOVERY_MAX_ORDERS_PER_PASS = 1
RENDER_RECOVERY_QUARANTINE_BATCH_SIZE = 100
RENDER_RECOVERY_ORDER_TIMEOUT_SECONDS = 120
RECOVERY_CLAIM_LEASE_MINUTES = 20
GITHUB_PUBLICATION_RECOVERY_CLAIM_SECONDS = 180


async def mark_invalid_interrupted_render_orders_for_manual_review():
    """Quarantine malformed interrupted Render identities instead of silently skipping them."""
    if db_pool is None:
        return 0
    async with db_pool.acquire() as connection:
        rows = await connection.fetch(
            """
            WITH candidates AS (
                SELECT candidate.order_id,
                       CASE
                           WHEN jsonb_typeof(candidate.payload) IS DISTINCT FROM 'object'
                               THEN 'payload_not_object'
                           WHEN candidate.payload->>'error_stage' = 'github_publish'
                                AND jsonb_typeof(candidate.payload->'project_repo_path') = 'string'
                                AND COALESCE(BTRIM(candidate.payload->>'project_repo_path'), '') <> ''
                                AND candidate.payload->>'project_repo_path' = BTRIM(candidate.payload->>'project_repo_path')
                                AND jsonb_typeof(candidate.payload->'project_branch') = 'string'
                                AND COALESCE(BTRIM(candidate.payload->>'project_branch'), '') <> ''
                                AND candidate.payload->>'project_branch' = BTRIM(candidate.payload->>'project_branch')
                               THEN 'github_publication_requires_verification'
                           WHEN NOT (candidate.payload ?| ARRAY[
                               'render_service_name', 'render_service_id', 'project_repo_path', 'project_branch'
                           ])
                               THEN 'interrupted_before_render_identity'
                           ELSE 'invalid_render_identity'
                       END AS review_reason
                FROM grox_orders AS candidate
                WHERE (candidate.status = 'INTERRUPTED' OR (candidate.status = 'ERROR' AND candidate.payload->>'error_stage' IN ('persist_render_identity', 'render_commit_deploy')))
                  AND COALESCE(
                      candidate.payload->'render_recovery_manual_review',
                      'false'::jsonb
                  ) <> 'true'::jsonb
                  AND (
                      jsonb_typeof(candidate.payload) IS DISTINCT FROM 'object'
                      OR (
                          jsonb_typeof(candidate.payload) = 'object'
                          AND NOT (candidate.payload ?| ARRAY[
                              'render_service_name', 'render_service_id', 'project_repo_path', 'project_branch'
                          ])
                      )
                      OR (
                          jsonb_typeof(candidate.payload) = 'object'
                          AND candidate.payload ?| ARRAY[
                              'render_service_name', 'render_service_id', 'project_repo_path', 'project_branch'
                          ]
                          -- A Sandbox-only checkpoint has project path/branch fields but no
                          -- Render identity; keep it for the observe-only Sandbox worker.
                          AND NOT (
                              candidate.payload->>'sandbox_status' IN ('RUNNING', 'UNKNOWN')
                              AND COALESCE(candidate.payload->>'sandbox_request_id', '') ~ '^[a-f0-9]{32}$'
                              AND COALESCE(candidate.payload->>'project_commit_sha', '') ~ '^[a-f0-9]{40}$'
                              AND jsonb_typeof(candidate.payload->'project_repo_path') = 'string'
                              AND COALESCE(BTRIM(candidate.payload->>'project_repo_path'), '') <> ''
                              AND candidate.payload->>'project_repo_path' = BTRIM(candidate.payload->>'project_repo_path')
                              AND jsonb_typeof(candidate.payload->'project_branch') = 'string'
                              AND COALESCE(BTRIM(candidate.payload->>'project_branch'), '') <> ''
                              AND candidate.payload->>'project_branch' = BTRIM(candidate.payload->>'project_branch')
                          )
                          AND NOT (
                              jsonb_typeof(candidate.payload->'render_service_name') = 'string'
                              AND COALESCE(BTRIM(candidate.payload->>'render_service_name'), '') <> ''
                              AND candidate.payload->>'render_service_name' = BTRIM(candidate.payload->>'render_service_name')
                              AND jsonb_typeof(candidate.payload->'project_repo_path') = 'string'
                              AND COALESCE(BTRIM(candidate.payload->>'project_repo_path'), '') <> ''
                              AND candidate.payload->>'project_repo_path' = BTRIM(candidate.payload->>'project_repo_path')
                              AND jsonb_typeof(candidate.payload->'project_branch') = 'string'
                              AND COALESCE(BTRIM(candidate.payload->>'project_branch'), '') <> ''
                              AND candidate.payload->>'project_branch' = BTRIM(candidate.payload->>'project_branch')
                          )
                      )
                  )
                  -- A well-formed persisted Sandbox checkpoint is handled by the
                  -- observe-only worker; do not quarantine it as a missing Render identity.
                  AND NOT (
                      jsonb_typeof(candidate.payload) = 'object'
                      AND candidate.payload->>'sandbox_status' IN ('RUNNING', 'UNKNOWN')
                      AND COALESCE(candidate.payload->>'sandbox_request_id', '') ~ '^[a-f0-9]{32}$'
                      AND COALESCE(candidate.payload->>'project_commit_sha', '') ~ '^[a-f0-9]{40}$'
                      AND jsonb_typeof(candidate.payload->'project_repo_path') = 'string'
                      AND COALESCE(BTRIM(candidate.payload->>'project_repo_path'), '') <> ''
                      AND candidate.payload->>'project_repo_path' = BTRIM(candidate.payload->>'project_repo_path')
                      AND jsonb_typeof(candidate.payload->'project_branch') = 'string'
                      AND COALESCE(BTRIM(candidate.payload->>'project_branch'), '') <> ''
                      AND candidate.payload->>'project_branch' = BTRIM(candidate.payload->>'project_branch')
                  )
                ORDER BY candidate.order_id ASC
                LIMIT $1
                FOR UPDATE OF candidate SKIP LOCKED
            )
            UPDATE grox_orders AS orders
            SET payload = (
                CASE
                    WHEN jsonb_typeof(orders.payload) = 'object' THEN orders.payload
                    ELSE jsonb_build_object('render_recovery_original_payload', orders.payload)
                END
            ) || jsonb_build_object(
                'render_recovery_manual_review', TRUE,
                'render_recovery_manual_review_reason', candidates.review_reason,
                'render_recovery_manual_review_at', NOW()
            ),
                updated_at = NOW()
            FROM candidates
            WHERE orders.order_id = candidates.order_id
              AND (orders.status = 'INTERRUPTED' OR (orders.status = 'ERROR' AND orders.payload->>'error_stage' IN ('persist_render_identity', 'render_commit_deploy')))
            RETURNING orders.order_id, candidates.review_reason
            """,
            RENDER_RECOVERY_QUARANTINE_BATCH_SIZE,
        )
    for row in rows:
        print(
            f"[RENDER RECOVERY] Interrupted order #{row['order_id']} moved to manual review "
            f"({row['review_reason']}); no service identity was guessed."
        )
    return len(rows)


async def recover_unlinked_render_services():
    """Link existing Render services in bounded, fair queue passes."""
    if db_pool is None:
        return False

    # Interrupted orders without a persisted Render identity cannot be
    # automatically replayed safely. Quarantine them even when Render
    # credentials are unavailable, so they remain visible for manual review.
    quarantined_count = await mark_invalid_interrupted_render_orders_for_manual_review()
    if not RENDER_API_KEY or not GITHUB_REPO:
        return False
    if quarantined_count >= RENDER_RECOVERY_QUARANTINE_BATCH_SIZE:
        # Keep draining malformed rows in separate bounded task windows rather than
        # silently leaving a backlog after the finite retry loop is exhausted.
        schedule_recovered_order_verification(force_followup=True)

    headers = {"Authorization": f"Bearer {RENDER_API_KEY}", "Accept": "application/json"}
    api_url = "https://api.render.com/v1"
    repo = validate_github_repo(GITHUB_REPO)
    timeout = aiohttp.ClientTimeout(total=30)
    recovered_count = 0
    checked_count = 0
    retry_needed = quarantined_count >= RENDER_RECOVERY_QUARANTINE_BATCH_SIZE

    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(f"{api_url}/owners", headers=headers) as response:
            if response.status != 200:
                raise RuntimeError(f"Render owner lookup returned HTTP {response.status}.")
            owners_body = await response.text()
        try:
            owners_data = json.loads(owners_body)
        except json.JSONDecodeError as error:
            raise RuntimeError("Render owner lookup returned invalid JSON.") from error
        owner_id = render_owner_id_from_response(owners_data)
        if owner_id is None:
            raise RuntimeError("Render owner lookup returned no usable workspace ID.")

        while True:
            if checked_count >= RENDER_RECOVERY_MAX_ORDERS_PER_PASS:
                async with db_pool.acquire() as connection:
                    pending_claims = await connection.fetchval(
                        """
                        SELECT EXISTS (
                            SELECT 1
                            FROM grox_orders
                            WHERE (status = 'INTERRUPTED' OR (status = 'ERROR' AND payload->>'error_stage' IN ('persist_render_identity', 'render_commit_deploy')))
                              AND jsonb_typeof(payload) = 'object'
                              AND jsonb_typeof(payload->'render_service_name') = 'string'
                              AND jsonb_typeof(payload->'project_repo_path') = 'string'
                              AND jsonb_typeof(payload->'project_branch') = 'string'
                              AND COALESCE(payload->>'render_service_name', '') <> ''
                              AND COALESCE(payload->>'project_repo_path', '') <> ''
                              AND COALESCE(payload->>'project_branch', '') <> ''
                              AND COALESCE(payload->'render_recovery_manual_review', 'false'::jsonb) <> 'true'::jsonb
                              -- A capped pass must leave remaining eligible work queued.
                              -- This also sees rows whose concurrent claim is uncommitted.
                        )
                        """,
                    )
                retry_needed = retry_needed or bool(pending_claims)
                break

            page_limit = min(
                RENDER_RECOVERY_PAGE_SIZE,
                RENDER_RECOVERY_MAX_ORDERS_PER_PASS - checked_count,
            )
            async with db_pool.acquire() as connection:
                rows = await connection.fetch(
                    """
                    WITH candidates AS (
                        SELECT order_id
                        FROM grox_orders
                        WHERE (status = 'INTERRUPTED' OR (status = 'ERROR' AND payload->>'error_stage' IN ('persist_render_identity', 'render_commit_deploy')))
                          AND jsonb_typeof(payload) = 'object'
                          AND jsonb_typeof(payload->'render_service_name') = 'string'
                          AND jsonb_typeof(payload->'project_repo_path') = 'string'
                          AND jsonb_typeof(payload->'project_branch') = 'string'
                          AND COALESCE(payload->>'render_service_name', '') <> ''
                          AND COALESCE(payload->>'project_repo_path', '') <> ''
                          AND COALESCE(payload->>'project_branch', '') <> ''
                          AND COALESCE(payload->'render_recovery_manual_review', 'false'::jsonb) <> 'true'::jsonb
                          AND CASE
                                WHEN jsonb_typeof(payload->'render_recovery_claim_until_epoch') = 'number'
                                THEN (payload->>'render_recovery_claim_until_epoch')::numeric
                                ELSE 0
                              END <= EXTRACT(EPOCH FROM NOW())
                        -- Move every examined row to the back of the queue when its
                        -- claim is released. This makes bounded passes fair across runs.
                        ORDER BY CASE
                                WHEN jsonb_typeof(payload->'render_recovery_last_checked_at_epoch') = 'number'
                                THEN (payload->>'render_recovery_last_checked_at_epoch')::numeric
                                ELSE 0
                              END ASC, updated_at ASC NULLS FIRST, order_id ASC
                        LIMIT $1
                        FOR UPDATE SKIP LOCKED
                    )
                    UPDATE grox_orders AS orders
                    SET payload = orders.payload || jsonb_build_object(
                            'render_recovery_claim_until_epoch',
                            EXTRACT(EPOCH FROM NOW() + ($2 * INTERVAL '1 minute')),
                            'render_recovery_last_checked_at_epoch',
                            EXTRACT(EPOCH FROM NOW())
                        )
                    FROM candidates
                    WHERE orders.order_id = candidates.order_id
                    RETURNING orders.order_id, orders.payload, orders.payload->>'render_recovery_claim_until_epoch' AS claim_until_epoch
                    """,
                    page_limit, RECOVERY_CLAIM_LEASE_MINUTES,
                )
            if not rows:
                async with db_pool.acquire() as connection:
                    pending_claims = await connection.fetchval(
                        """
                        SELECT EXISTS (
                            SELECT 1
                            FROM grox_orders
                            WHERE (status = 'INTERRUPTED' OR (status = 'ERROR' AND payload->>'error_stage' IN ('persist_render_identity', 'render_commit_deploy')))
                              AND COALESCE(payload->>'render_service_name', '') <> ''
                              AND COALESCE(payload->>'project_repo_path', '') <> ''
                              AND COALESCE(payload->>'project_branch', '') <> ''
                              AND jsonb_typeof(payload) = 'object'
                              AND jsonb_typeof(payload->'render_service_name') = 'string'
                              AND jsonb_typeof(payload->'project_repo_path') = 'string'
                              AND jsonb_typeof(payload->'project_branch') = 'string'
                              AND COALESCE(payload->'render_recovery_manual_review', 'false'::jsonb) <> 'true'::jsonb
                              -- Keep retrying while any eligible recovery row remains.
                              -- A row locked by an uncommitted SKIP LOCKED claim is still
                              -- visible here without its not-yet-committed lease.
                        )
                        """,
                    )
                retry_needed = retry_needed or bool(pending_claims)
                break
            # The SQL already returns rows in fair updated_at/order_id order.
            checked_count += len(rows)

            for row in rows:
                try:
                    claim_until_epoch = row.get("claim_until_epoch")
                    if claim_until_epoch is None:
                        retry_needed = True
                        print(
                            f"[RENDER RECOVERY] Order #{row['order_id']} has no recovery claim; "
                            "stale result was discarded."
                        )
                        continue
                    claim_until_epoch = str(claim_until_epoch)
                    payload = row["payload"]
                    if isinstance(payload, str):
                        try:
                            payload = json.loads(payload)
                        except json.JSONDecodeError:
                            print(
                                f"[RENDER RECOVERY] Order #{row['order_id']} has invalid persisted "
                                "payload; identity was left reserved for manual review."
                            )
                            continue
                    identity = render_recovery_identity_from_order(payload)
                    if identity is None:
                        async with db_pool.acquire() as connection:
                            await connection.execute(
                                """
                                UPDATE grox_orders
                                SET payload = payload || jsonb_build_object(
                                        'render_recovery_manual_review', TRUE,
                                        'render_recovery_manual_review_reason', 'invalid_render_identity'
                                    ),
                                    updated_at = NOW()
                                WHERE order_id = $1
                                  AND (status = 'INTERRUPTED' OR (status = 'ERROR' AND payload->>'error_stage' IN ('persist_render_identity', 'render_commit_deploy')))
                                  AND payload->>'render_recovery_claim_until_epoch' = $2
                                  AND CASE
                                        WHEN jsonb_typeof(payload->'render_recovery_claim_until_epoch') = 'number'
                                        THEN (payload->>'render_recovery_claim_until_epoch')::numeric
                                        ELSE 0
                                      END > EXTRACT(EPOCH FROM NOW())
                                """,
                                row["order_id"], claim_until_epoch,
                            )
                        print(
                            f"[RENDER RECOVERY] Order #{row['order_id']} has incomplete or invalid "
                            "Render identity; excluded from automatic retries for manual review."
                        )
                        continue
                    expected_commit_sha = payload.get("project_commit_sha")
                    if (
                        not isinstance(expected_commit_sha, str)
                        or not re.fullmatch(r"[a-f0-9]{40}", expected_commit_sha)
                    ):
                        async with db_pool.acquire() as connection:
                            await connection.execute(
                                """
                                UPDATE grox_orders
                                SET payload = payload || jsonb_build_object(
                                        'render_recovery_manual_review', TRUE,
                                        'render_recovery_manual_review_reason', 'missing_or_invalid_commit_sha'
                                    ),
                                    updated_at = NOW()
                                WHERE order_id = $1
                                  AND (status = 'INTERRUPTED' OR (status = 'ERROR' AND payload->>'error_stage' IN ('persist_render_identity', 'render_commit_deploy')))
                                  AND payload->>'render_recovery_claim_until_epoch' = $2
                                  AND CASE
                                        WHEN jsonb_typeof(payload->'render_recovery_claim_until_epoch') = 'number'
                                        THEN (payload->>'render_recovery_claim_until_epoch')::numeric
                                        ELSE 0
                                      END > EXTRACT(EPOCH FROM NOW())
                                """,
                                row["order_id"], claim_until_epoch,
                            )
                        print(
                            f"[RENDER RECOVERY] Order #{row['order_id']} has no valid published "
                            "commit SHA; moved to manual review."
                        )
                        continue
                    try:
                        recovered = await asyncio.wait_for(
                            reconcile_render_service(
                                session, api_url, headers,
                                service_name=identity["service_name"], owner_id=owner_id,
                                repo=repo, branch=identity["branch"], root_dir=identity["root_dir"],
                            ),
                            timeout=RENDER_RECOVERY_ORDER_TIMEOUT_SECONDS,
                        )
                        if recovered is None:
                            retry_needed = True
                            continue
                        persisted_service_id = str(payload.get("render_service_id") or "").strip()
                        recovered_service_id = str(recovered.get("id") or "").strip()
                        if not recovered_service_id:
                            raise RuntimeError("Render reconciliation returned no service ID.")
                        if persisted_service_id and persisted_service_id != recovered_service_id:
                            async with db_pool.acquire() as connection:
                                await connection.execute(
                                    """
                                    UPDATE grox_orders
                                    SET payload = payload || jsonb_build_object(
                                            'render_recovery_manual_review', TRUE,
                                            'render_recovery_manual_review_reason', 'render_service_id_mismatch'
                                        ),
                                        updated_at = NOW()
                                    WHERE order_id = $1
                                      AND (status = 'INTERRUPTED' OR (status = 'ERROR' AND payload->>'error_stage' IN ('persist_render_identity', 'render_commit_deploy')))
                                      AND payload->>'render_recovery_claim_until_epoch' = $2
                                      AND COALESCE(payload->>'render_service_id', '') = $3
                                      AND CASE
                                            WHEN jsonb_typeof(payload->'render_recovery_claim_until_epoch') = 'number'
                                            THEN (payload->>'render_recovery_claim_until_epoch')::numeric
                                            ELSE 0
                                          END > EXTRACT(EPOCH FROM NOW())
                                    """,
                                    row["order_id"], claim_until_epoch, persisted_service_id,
                                )
                            print(
                                f"[RENDER RECOVERY] Order #{row['order_id']} identity mismatch; "
                                "persisted service ID was not overwritten and automatic retries were stopped."
                            )
                            continue
                        await trigger_render_commit_deploy(
                            recovered_service_id,
                            expected_commit_sha,
                        )
                        async with db_pool.acquire() as connection:
                            result = await connection.execute(
                                """
                                UPDATE grox_orders
                                SET status = 'DEPLOYMENT_RECOVERED',
                                    payload = payload || $2::jsonb,
                                    updated_at = NOW()
                                WHERE order_id = $1
                                  AND (status = 'INTERRUPTED' OR (status = 'ERROR' AND payload->>'error_stage' IN ('persist_render_identity', 'render_commit_deploy')))
                                  AND COALESCE(payload->>'render_service_id', '') = $3
                                  AND payload->>'render_recovery_claim_until_epoch' = $4
                                  AND CASE
                                        WHEN jsonb_typeof(payload->'render_recovery_claim_until_epoch') = 'number'
                                        THEN (payload->>'render_recovery_claim_until_epoch')::numeric
                                        ELSE 0
                                      END > EXTRACT(EPOCH FROM NOW())
                                  AND payload->>'render_service_name' = $5
                                  AND payload->>'project_branch' = $6
                                  AND payload->>'project_repo_path' = $7
                                """,
                                row["order_id"],
                                json.dumps(render_recovery_payload_updates(
                                    recovered_service_id, recovered.get("url")
                                )),
                                persisted_service_id,
                                claim_until_epoch,
                                identity["service_name"],
                                identity["branch"],
                                payload.get("project_repo_path"),
                            )
                        if result.endswith(" 1"):
                            recovered_count += 1
                            print(f"[RENDER RECOVERY] Linked existing service to order #{row['order_id']}.")
                    except asyncio.CancelledError:
                        raise
                    except Exception as error:
                        retry_needed = True
                        print(
                            f"[RENDER RECOVERY] Order #{row['order_id']} unresolved "
                            f"({type(error).__name__}); no service was created."
                        )
                finally:
                    claim_until_epoch = row.get("claim_until_epoch")
                    if claim_until_epoch is not None:
                        try:
                            async with db_pool.acquire() as connection:
                                await connection.execute(
                                    """
                                    UPDATE grox_orders
                                    SET payload = payload - 'render_recovery_claim_until_epoch'
                                    WHERE order_id = $1
                                      AND payload->>'render_recovery_claim_until_epoch' = $2
                                    """,
                                    row["order_id"], str(claim_until_epoch),
                                )
                        except asyncio.CancelledError:
                            raise
                        except Exception as error:
                            retry_needed = True
                            print(
                                f"[RENDER RECOVERY] Could not release claim for order "
                                f"#{row['order_id']} ({type(error).__name__}); lease will expire."
                            )
    print(
        f"[RENDER RECOVERY] Checked {checked_count} unlinked order(s); "
        f"recovered {recovered_count}; retry_needed={retry_needed}."
    )
    return retry_needed


RECOVERED_ORDER_VERIFY_MAX_ATTEMPTS = 6
RECOVERED_ORDER_VERIFY_RETRY_DELAYS = (60, 300, 900, 1800, 3600)


RECOVERED_ORDER_VERIFY_PAGE_SIZE = 5


async def mark_invalid_recovered_render_orders_for_manual_review():
    """Durably quarantine malformed recovered orders instead of silently ignoring them."""
    if db_pool is None:
        return 0
    async with db_pool.acquire() as connection:
        rows = await connection.fetch(
            """
            WITH candidates AS (
                SELECT candidate.order_id,
                       CASE
                           WHEN jsonb_typeof(candidate.payload) IS DISTINCT FROM 'object'
                               THEN 'payload_not_object'
                           WHEN NOT (candidate.payload ?& ARRAY[
                               'order_id', 'discord_message_id', 'client_id', 'client_name'
                           ])
                               THEN 'missing_required_fields'
                           WHEN candidate.payload->>'order_id' IS DISTINCT FROM candidate.order_id::text
                             OR candidate.payload->>'discord_message_id' IS DISTINCT FROM candidate.discord_message_id::text
                             OR candidate.payload->>'client_id' IS DISTINCT FROM candidate.client_id::text
                               THEN 'payload_identity_mismatch'
                           WHEN jsonb_typeof(candidate.payload->'client_name') IS DISTINCT FROM 'string'
                             OR COALESCE(BTRIM(candidate.payload->>'client_name'), '') = ''
                               THEN 'invalid_client_name'
                           WHEN COALESCE(candidate.payload->>'thread_id', '') = ''
                             OR COALESCE(candidate.payload->>'thread_id', '') ~ '[^0-9]'
                               THEN 'invalid_thread_id'
                           WHEN jsonb_typeof(candidate.payload->'render_service_id') IS DISTINCT FROM 'string'
                             OR COALESCE(BTRIM(candidate.payload->>'render_service_id'), '') = ''
                             OR candidate.payload->>'render_service_id' <> BTRIM(candidate.payload->>'render_service_id')
                               THEN 'invalid_render_service_id'
                           WHEN COALESCE(candidate.payload->>'deployment_url', '') NOT LIKE 'https://%'
                               THEN 'invalid_deployment_url'
                           WHEN COALESCE(candidate.payload->>'project_commit_sha', '') !~ '^[a-f0-9]{40}$'
                               THEN 'invalid_project_commit_sha'
                           WHEN reservation.reservation_count <> 1
                               THEN 'reservation_count_not_one'
                           WHEN COALESCE(reservation.bot_id, '') = ''
                             OR reservation.bot_id ~ '[^0-9]'
                             OR LENGTH(reservation.bot_id) NOT BETWEEN 17 AND 20
                               THEN 'invalid_reserved_bot_id'
                           ELSE 'invalid_recovered_order'
                       END AS review_reason
                FROM grox_orders AS candidate
                CROSS JOIN LATERAL (
                    SELECT COUNT(*) AS reservation_count, MIN(bot_id) AS bot_id
                    FROM grox_discord_token_reservations
                    WHERE order_id = candidate.order_id
                ) AS reservation
                WHERE candidate.status = 'DEPLOYMENT_RECOVERED'
                  AND COALESCE(
                      candidate.payload->'recovered_verify_manual_review',
                      'false'::jsonb
                  ) <> 'true'::jsonb
                  AND NOT (
                      jsonb_typeof(candidate.payload) = 'object'
                      AND candidate.payload ?& ARRAY[
                          'order_id', 'discord_message_id', 'client_id', 'client_name'
                      ]
                      AND candidate.payload->>'order_id' = candidate.order_id::text
                      AND candidate.payload->>'discord_message_id' = candidate.discord_message_id::text
                      AND candidate.payload->>'client_id' = candidate.client_id::text
                      AND jsonb_typeof(candidate.payload->'client_name') = 'string'
                      AND COALESCE(BTRIM(candidate.payload->>'client_name'), '') <> ''
                      AND COALESCE(candidate.payload->>'thread_id', '') <> ''
                      AND COALESCE(candidate.payload->>'thread_id', '') !~ '[^0-9]'
                      AND jsonb_typeof(candidate.payload->'render_service_id') = 'string'
                      AND COALESCE(BTRIM(candidate.payload->>'render_service_id'), '') <> ''
                      AND candidate.payload->>'render_service_id' = BTRIM(candidate.payload->>'render_service_id')
                      AND COALESCE(candidate.payload->>'deployment_url', '') LIKE 'https://%'
                      AND COALESCE(candidate.payload->>'project_commit_sha', '') ~ '^[a-f0-9]{40}$'
                      AND reservation.reservation_count = 1
                      AND COALESCE(reservation.bot_id, '') <> ''
                      AND reservation.bot_id !~ '[^0-9]'
                      AND LENGTH(reservation.bot_id) BETWEEN 17 AND 20
                  )
                FOR UPDATE OF candidate SKIP LOCKED
            )
            UPDATE grox_orders AS o
            SET payload = (
                CASE
                    WHEN jsonb_typeof(o.payload) = 'object' THEN o.payload
                    ELSE jsonb_build_object('recovered_verify_original_payload', o.payload)
                END
            ) || jsonb_build_object(
                'recovered_verify_manual_review', TRUE,
                'recovered_verify_manual_review_reason', candidates.review_reason,
                'recovered_verify_manual_review_at', NOW()
            )
            FROM candidates
            WHERE o.order_id = candidates.order_id
              AND o.status = 'DEPLOYMENT_RECOVERED'
            RETURNING o.order_id, candidates.review_reason
            """
        )
    for row in rows:
        print(
            f"[RENDER RECOVERY VERIFY] Order #{row['order_id']} moved to manual review "
            f"({row['review_reason']}); no automatic identity guess or service action was made."
        )
    return len(rows)


async def mark_recovered_order_for_manual_review(
    order_id: int, reason: str, claim_until_epoch: str,
    service_id: str, service_url: str,
) -> None:
    """Persist a Discord identity failure only while this worker owns the live claim."""
    if db_pool is None:
        return
    async with db_pool.acquire() as connection:
        await connection.execute(
            """
            UPDATE grox_orders
            SET payload = payload || jsonb_build_object(
                'recovered_verify_manual_review', TRUE,
                'recovered_verify_manual_review_reason', $2::text,
                'recovered_verify_manual_review_at', NOW()
            )
            WHERE order_id = $1
              AND status = 'DEPLOYMENT_RECOVERED'
              AND jsonb_typeof(payload) = 'object'
              AND COALESCE(
                  payload->'recovered_verify_manual_review',
                  'false'::jsonb
              ) <> 'true'::jsonb
              AND payload->>'recovered_verify_claim_until_epoch' = $3
              AND CASE
                    WHEN jsonb_typeof(payload->'recovered_verify_claim_until_epoch') = 'number'
                    THEN (payload->>'recovered_verify_claim_until_epoch')::numeric
                    ELSE 0
                  END > EXTRACT(EPOCH FROM NOW())
              AND payload->>'render_service_id' = $4
              AND payload->>'deployment_url' = $5
            """,
            order_id, reason, claim_until_epoch, service_id, service_url,
        )


async def verify_recovered_render_orders():
    """Verify recovered deployments in bounded keyset-paginated batches."""
    if db_pool is None or not discord_ready:
        return False

    async with recovered_order_verification_lock:
        try:
            await mark_invalid_recovered_render_orders_for_manual_review()
        except asyncio.CancelledError:
            raise
        except Exception as error:
            print(
                "[RENDER RECOVERY VERIFY] Could not quarantine malformed recovered orders "
                f"({type(error).__name__}); they remain visible for another bounded pass."
            )
            return True
        needs_retry = False
        last_order_id = 0
        while True:
            try:
                async with db_pool.acquire() as connection:
                    rows = await connection.fetch(
                        """
                        WITH candidates AS (
                            SELECT candidate.order_id, reservation.reservation_count, reservation.bot_id
                            FROM grox_orders AS candidate
                            CROSS JOIN LATERAL (
                                SELECT COUNT(*) AS reservation_count, MIN(bot_id) AS bot_id
                                FROM grox_discord_token_reservations
                                WHERE order_id = candidate.order_id
                            ) AS reservation
                            WHERE candidate.status = 'DEPLOYMENT_RECOVERED'
                              AND candidate.order_id > $1
                              AND COALESCE(
                                  candidate.payload->'recovered_verify_manual_review',
                                  'false'::jsonb
                              ) <> 'true'::jsonb
                              AND jsonb_typeof(candidate.payload) = 'object'
                              AND candidate.payload ?& ARRAY[
                                  'order_id', 'discord_message_id', 'client_id', 'client_name'
                              ]
                              AND candidate.payload->>'order_id' = candidate.order_id::text
                              AND candidate.payload->>'discord_message_id' = candidate.discord_message_id::text
                              AND candidate.payload->>'client_id' = candidate.client_id::text
                              AND jsonb_typeof(candidate.payload->'client_name') = 'string'
                              AND COALESCE(BTRIM(candidate.payload->>'client_name'), '') <> ''
                              AND COALESCE(candidate.payload->>'thread_id', '') <> ''
                              AND COALESCE(candidate.payload->>'thread_id', '') !~ '[^0-9]'
                              AND jsonb_typeof(candidate.payload->'render_service_id') = 'string'
                              AND COALESCE(BTRIM(candidate.payload->>'render_service_id'), '') <> ''
                              AND candidate.payload->>'render_service_id' = BTRIM(candidate.payload->>'render_service_id')
                              AND COALESCE(candidate.payload->>'deployment_url', '') LIKE 'https://%'
                              AND reservation.reservation_count = 1
                              AND COALESCE(reservation.bot_id, '') <> ''
                              AND reservation.bot_id !~ '[^0-9]'
                              AND LENGTH(reservation.bot_id) BETWEEN 17 AND 20
                              AND CASE
                                    WHEN jsonb_typeof(candidate.payload->'recovered_verify_claim_until_epoch') = 'number'
                                    THEN (candidate.payload->>'recovered_verify_claim_until_epoch')::numeric
                                    ELSE 0
                                  END <= EXTRACT(EPOCH FROM NOW())
                            ORDER BY candidate.order_id ASC
                            LIMIT $2
                            FOR UPDATE OF candidate SKIP LOCKED
                        )
                        UPDATE grox_orders AS o
                        SET payload = o.payload || jsonb_build_object(
                                'recovered_verify_claim_until_epoch',
                                EXTRACT(EPOCH FROM NOW() + ($3 * INTERVAL '1 minute'))
                            )
                        FROM candidates
                        WHERE o.order_id = candidates.order_id
                        RETURNING o.order_id, o.payload,
                                  candidates.reservation_count, candidates.bot_id,
                                  o.payload->>'recovered_verify_claim_until_epoch' AS claim_until_epoch
                        """,
                        last_order_id, RECOVERED_ORDER_VERIFY_PAGE_SIZE, RECOVERY_CLAIM_LEASE_MINUTES,
                    )
            except asyncio.CancelledError:
                raise
            except Exception as error:
                print(
                    "[RENDER RECOVERY VERIFY] Could not load recovered orders "
                    f"({type(error).__name__})."
                )
                return True
            if not rows:
                try:
                    async with db_pool.acquire() as connection:
                        pending_claims = await connection.fetchval(
                            """
                            SELECT EXISTS (
                                SELECT 1
                                FROM grox_orders AS candidate
                                WHERE candidate.status = 'DEPLOYMENT_RECOVERED'
                                  AND COALESCE(
                                      candidate.payload->'recovered_verify_manual_review',
                                      'false'::jsonb
                                  ) <> 'true'::jsonb
                            )
                            """
                        )
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    print(
                        "[RENDER RECOVERY VERIFY] Could not inspect pending leased orders "
                        f"({type(error).__name__})."
                    )
                    return True
                needs_retry = needs_retry or bool(pending_claims)
                break
            rows = sorted(rows, key=lambda row: row["order_id"])
            page_last_order_id = rows[-1]["order_id"]
            if page_last_order_id <= last_order_id:
                print("[RENDER RECOVERY VERIFY] Pagination did not advance; stopped safely.")
                return True

            for row in rows:
                try:
                    order_id = row["order_id"]
                    claim_until_epoch = row.get("claim_until_epoch")
                    if claim_until_epoch is None:
                        needs_retry = True
                        print(
                            f"[RENDER RECOVERY VERIFY] Order #{order_id} has no verification claim; "
                            "stale result was discarded."
                        )
                        continue
                    claim_until_epoch = str(claim_until_epoch)
                    try:
                        payload = row["payload"]
                        if isinstance(payload, str):
                            payload = json.loads(payload)
                        if not isinstance(payload, dict):
                            raise ValueError("Recovered order payload is not an object.")
                        reservation_count = row["reservation_count"]
                        bot_id = row["bot_id"]
                        if reservation_count != 1:
                            print(
                                f"[RENDER RECOVERY VERIFY] Order #{order_id} has "
                                f"{reservation_count} token reservations; expected exactly one. "
                                "Discord identity is ambiguous, so the order was left incomplete "
                                "for manual review."
                            )
                            continue
                        if (
                            not isinstance(bot_id, str)
                            or not bot_id.isdigit()
                            or not 17 <= len(bot_id) <= 20
                        ):
                            print(
                                f"[RENDER RECOVERY VERIFY] Order #{order_id} has no "
                                "valid reserved Discord application ID; left incomplete."
                            )
                            continue
                        allowed_fields = set(Order.__dataclass_fields__)
                        order_data = {key: value for key, value in payload.items() if key in allowed_fields}
                        required_fields = {"order_id", "discord_message_id", "client_id", "client_name"}
                        if not required_fields.issubset(order_data):
                            print(
                                f"[RENDER RECOVERY VERIFY] Order #{order_id} has an "
                                "incomplete saved order record; left incomplete."
                            )
                            continue
                        thread_id = order_data.get("thread_id")
                        service_id = order_data.get("render_service_id")
                        service_url = order_data.get("deployment_url")
                        if (
                            isinstance(thread_id, bool)
                            or not str(thread_id or "").isdigit()
                            or not isinstance(service_id, str)
                            or not service_id.strip()
                            or not isinstance(service_url, str)
                            or not service_url.startswith("https://")
                        ):
                            print(
                                f"[RENDER RECOVERY VERIFY] Order #{order_id} is missing "
                                "thread or Render identity data; left incomplete."
                            )
                            continue
                        order = Order(**order_data)
                        try:
                            thread = await bot.fetch_channel(int(thread_id))
                        except (discord.NotFound, discord.Forbidden) as error:
                            reason = (
                                "discord_thread_not_found"
                                if isinstance(error, discord.NotFound)
                                else "discord_thread_forbidden"
                            )
                            await mark_recovered_order_for_manual_review(
                                order_id, reason, claim_until_epoch, service_id, service_url
                            )
                            print(
                                f"[RENDER RECOVERY VERIFY] Order #{order_id} Discord "
                                f"thread unavailable ({type(error).__name__}); moved to manual review."
                            )
                            continue
                        if not isinstance(thread, discord.Thread):
                            await mark_recovered_order_for_manual_review(
                                order_id, "discord_channel_not_thread",
                                claim_until_epoch, service_id, service_url,
                            )
                            print(
                                f"[RENDER RECOVERY VERIFY] Order #{order_id} channel "
                                "is not a Discord thread; moved to manual review."
                            )
                            continue
                        ready = await wait_for_generated_service_ready(
                            service_url, thread, service_id=service_id,
                            require_discord_ready=True,
                            health_path="/health" if is_bot2_project(order.task) else "/",
                            expected_bot_id=bot_id,
                            expected_commit_sha=order.project_commit_sha,
                            max_wait_seconds=120,
                        )
                        if not ready:
                            needs_retry = True
                            print(
                                f"[RENDER RECOVERY VERIFY] Order #{order_id} readiness "
                                "not confirmed; left incomplete and queued for another bounded check."
                            )
                            continue
                        async with db_pool.acquire() as connection:
                            result = await connection.execute(
                                """
                                UPDATE grox_orders
                                SET status = 'COMPLETED',
                                    payload = jsonb_set(
                                        jsonb_set(
                                            payload,
                                            '{status}', to_jsonb('COMPLETED'::text), true
                                        ),
                                        '{completion_notification_status}',
                                        to_jsonb('pending'::text), true
                                    ) || jsonb_build_object(
                                        'completion_notification_marker',
                                        $5::text,
                                        'completion_notification_queued_at', NOW()
                                    ),
                                    updated_at = NOW()
                                WHERE order_id = $1
                                  AND status = 'DEPLOYMENT_RECOVERED'
                                  AND COALESCE(
                                      payload->'recovered_verify_manual_review',
                                      'false'::jsonb
                                  ) <> 'true'::jsonb
                                  AND payload->>'recovered_verify_claim_until_epoch' = $2
                                  AND CASE
                                        WHEN jsonb_typeof(payload->'recovered_verify_claim_until_epoch') = 'number'
                                        THEN (payload->>'recovered_verify_claim_until_epoch')::numeric
                                        ELSE 0
                                      END > EXTRACT(EPOCH FROM NOW())
                                  AND payload->>'render_service_id' = $3
                                  AND payload->>'deployment_url' = $4
                                """,
                                order_id, claim_until_epoch, service_id, service_url,
                                COMPLETION_NOTIFICATION_MARKER.format(order_id=order_id),
                            )
                        if result.endswith(" 1"):
                            order.status = "COMPLETED"
                            await deliver_completion_notification(order, thread)
                            print(
                                f"[RENDER RECOVERY VERIFY] Order #{order_id} completed "
                                "after Render and Discord identity verification."
                            )
                        else:
                            print(
                                f"[RENDER RECOVERY VERIFY] Order #{order_id} changed "
                                "during verification; completion update skipped."
                            )
                    except asyncio.CancelledError:
                        raise
                    except Exception as error:
                        needs_retry = True
                        print(
                            f"[RENDER RECOVERY VERIFY] Order #{order_id} failed safely "
                            f"({type(error).__name__}); left incomplete and queued for another bounded check."
                        )
                finally:
                    claim_until_epoch = row.get("claim_until_epoch")
                    if claim_until_epoch is not None:
                        try:
                            async with db_pool.acquire() as connection:
                                await connection.execute(
                                    """
                                    UPDATE grox_orders
                                    SET payload = payload - 'recovered_verify_claim_until_epoch'
                                    WHERE order_id = $1
                                      AND payload->>'recovered_verify_claim_until_epoch' = $2
                                    """,
                                    order_id, str(claim_until_epoch),
                                )
                        except asyncio.CancelledError:
                            raise
                        except Exception as error:
                            needs_retry = True
                            print(
                                f"[RENDER RECOVERY VERIFY] Could not release claim for order "
                                f"#{order_id} ({type(error).__name__}); lease will expire."
                            )
            last_order_id = page_last_order_id
        return needs_retry


SANDBOX_RECOVERY_CLAIM_SECONDS = 180
SANDBOX_RECOVERY_OBSERVE_TIMEOUT_SECONDS = 25


async def recover_uncertain_github_publications():
    """Verify persisted uncertain GitHub publications with GET only; never resume deployment."""
    if db_pool is None or not GITHUB_TOKEN or not GITHUB_REPO:
        return False

    repo = validate_github_repo(GITHUB_REPO)
    headers = {
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    now_epoch = int(time.time())
    async with db_pool.acquire() as connection:
        row = await connection.fetchrow(
            """
            WITH candidate AS (
                SELECT order_id
                FROM grox_orders
                WHERE status IN ('INTERRUPTED', 'ERROR')
                  AND jsonb_typeof(payload) = 'object'
                  AND payload->>'error_stage' = 'github_publish'
                  AND jsonb_typeof(payload->'project_repo_path') = 'string'
                  AND COALESCE(BTRIM(payload->>'project_repo_path'), '') <> ''
                  AND payload->>'project_repo_path' = BTRIM(payload->>'project_repo_path')
                  AND jsonb_typeof(payload->'project_branch') = 'string'
                  AND COALESCE(BTRIM(payload->>'project_branch'), '') <> ''
                  AND payload->>'project_branch' = BTRIM(payload->>'project_branch')
                  AND COALESCE(payload->>'project_commit_sha', '') ~ '^[a-f0-9]{40}$'
                  AND COALESCE(payload->>'github_publication_verified', 'false') <> 'true'
                  AND COALESCE(payload->>'github_publication_verification_status', '')
                      NOT IN ('verified', 'not_matched', 'invalid_checkpoint')
                  AND CASE
                        WHEN COALESCE(payload->>'github_publication_verification_claim_until_epoch', '') <> ''
                         AND translate(
                               payload->>'github_publication_verification_claim_until_epoch',
                               '0123456789', ''
                             ) = ''
                         AND length(payload->>'github_publication_verification_claim_until_epoch') <= 18
                        THEN (payload->>'github_publication_verification_claim_until_epoch')::numeric
                        ELSE 0
                      END <= $1
                ORDER BY order_id ASC
                LIMIT 1
                FOR UPDATE SKIP LOCKED
            )
            UPDATE grox_orders AS orders
            SET payload = orders.payload || jsonb_build_object(
                'github_publication_verification_claim_until_epoch',
                $1 + $2
            )
            FROM candidate
            WHERE orders.order_id = candidate.order_id
            RETURNING orders.order_id, orders.payload,
                      orders.payload->>'github_publication_verification_claim_until_epoch' AS claim_until_epoch
            """,
            now_epoch,
            GITHUB_PUBLICATION_RECOVERY_CLAIM_SECONDS,
        )

    if row is None:
        async with db_pool.acquire() as connection:
            pending = await connection.fetchval(
                """
                SELECT EXISTS (
                    SELECT 1
                    FROM grox_orders
                    WHERE status IN ('INTERRUPTED', 'ERROR')
                      AND jsonb_typeof(payload) = 'object'
                      AND payload->>'error_stage' = 'github_publish'
                      AND jsonb_typeof(payload->'project_repo_path') = 'string'
                      AND COALESCE(BTRIM(payload->>'project_repo_path'), '') <> ''
                      AND payload->>'project_repo_path' = BTRIM(payload->>'project_repo_path')
                      AND jsonb_typeof(payload->'project_branch') = 'string'
                      AND COALESCE(BTRIM(payload->>'project_branch'), '') <> ''
                      AND payload->>'project_branch' = BTRIM(payload->>'project_branch')
                      AND COALESCE(payload->>'project_commit_sha', '') ~ '^[a-f0-9]{40}$'
                      AND COALESCE(payload->>'github_publication_verified', 'false') <> 'true'
                      AND COALESCE(payload->>'github_publication_verification_status', '')
                          NOT IN ('verified', 'not_matched', 'invalid_checkpoint')
                )
                """
            )
        return bool(pending)

    order_id = row["order_id"]
    payload = row["payload"]
    if isinstance(payload, str):
        payload = json.loads(payload)
    claim_until_epoch = str(row["claim_until_epoch"])
    expected_sha = payload.get("project_commit_sha")
    branch = payload.get("project_branch")
    project_path = payload.get("project_repo_path")

    async def release_claim():
        if db_pool is None:
            return
        async with db_pool.acquire() as connection:
            await connection.execute(
                """
                UPDATE grox_orders
                SET payload = payload - 'github_publication_verification_claim_until_epoch'
                WHERE order_id = $1
                  AND status IN ('INTERRUPTED', 'ERROR')
                  AND payload->>'github_publication_verification_claim_until_epoch' = $2
                  AND payload->>'project_commit_sha' = $3
                  AND payload->>'project_branch' = $4
                  AND payload->>'project_repo_path' = $5
                """,
                order_id,
                claim_until_epoch,
                expected_sha,
                branch,
                project_path,
            )

    try:
        if (
            not isinstance(project_path, str)
            or not project_path
            or project_path.strip() != project_path
            or project_path.startswith("/")
            or "\\" in project_path
            or any(part in {"", ".", ".."} for part in project_path.split("/"))
        ):
            raise ValueError("Invalid persisted GitHub project path.")
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=25, connect=10, sock_read=10)
        ) as session:
            matched = await verify_branch_commit_read_only(
                session,
                GITHUB_API_URL,
                headers,
                repo,
                branch,
                expected_sha,
            )
    except asyncio.CancelledError:
        try:
            await release_claim()
        except Exception:
            pass
        raise
    except ValueError as error:
        async with db_pool.acquire() as connection:
            await connection.execute(
                """
                UPDATE grox_orders
                SET payload = (payload - 'github_publication_verification_claim_until_epoch')
                    || jsonb_build_object(
                        'github_publication_verification_status', 'invalid_checkpoint',
                        'github_publication_verification_reason', 'invalid_github_publication_checkpoint',
                        'render_recovery_manual_review', TRUE,
                        'render_recovery_manual_review_reason', 'invalid_github_publication_checkpoint',
                        'render_recovery_manual_review_at', NOW()
                    ),
                    updated_at = NOW()
                WHERE order_id = $1
                  AND status IN ('INTERRUPTED', 'ERROR')
                  AND payload->>'github_publication_verification_claim_until_epoch' = $2
                  AND payload->>'project_commit_sha' = $3
                  AND payload->>'project_branch' = $4
                  AND payload->>'project_repo_path' = $5
                """,
                order_id,
                claim_until_epoch,
                expected_sha,
                branch,
                project_path,
            )
        print(
            f"[GITHUB PUBLICATION RECOVERY] Order #{order_id} has an invalid checkpoint "
            f"({type(error).__name__}); retained for manual review."
        )
        return True
    except Exception as error:
        try:
            await release_claim()
        except Exception as release_error:
            print(
                f"[GITHUB PUBLICATION RECOVERY] Could not release claim for order "
                f"#{order_id} ({type(release_error).__name__}); lease will expire."
            )
        print(
            f"[GITHUB PUBLICATION RECOVERY] Read-only verification unavailable for "
            f"order #{order_id} ({type(error).__name__}); no publication or deployment "
            "was retried."
        )
        return True

    if matched:
        status = "verified"
        reason = "github_published_token_required"
    else:
        status = "not_matched"
        reason = "github_branch_missing_or_sha_mismatch"

    async with db_pool.acquire() as connection:
        result = await connection.execute(
            """
            UPDATE grox_orders
            SET payload = (payload - 'github_publication_verification_claim_until_epoch')
                || jsonb_build_object(
                    'github_publication_verified', $4::boolean,
                    'github_publication_verification_status', $5::text,
                    'github_publication_verified_at', NOW(),
                    'render_recovery_manual_review', TRUE,
                    'render_recovery_manual_review_reason', $6::text,
                    'render_recovery_manual_review_at', NOW()
                ),
                updated_at = NOW()
            WHERE order_id = $1
              AND status IN ('INTERRUPTED', 'ERROR')
              AND payload->>'github_publication_verification_claim_until_epoch' = $2
              AND payload->>'project_commit_sha' = $3
              AND payload->>'project_branch' = $7
              AND payload->>'project_repo_path' = $8
            """,
            order_id,
            claim_until_epoch,
            expected_sha,
            bool(matched),
            status,
            reason,
            branch,
            project_path,
        )
    if not result.endswith(" 1"):
        print(
            f"[GITHUB PUBLICATION RECOVERY] Order #{order_id} changed during "
            "verification; persisted state was not overwritten."
        )
        return True

    if matched:
        print(
            f"[GITHUB PUBLICATION RECOVERY] Order #{order_id} branch SHA verified. "
            "A fresh Discord bot token is still required; no Render deployment was started."
        )
    else:
        print(
            f"[GITHUB PUBLICATION RECOVERY] Order #{order_id} branch is missing or "
            "does not point to the expected SHA; manual review required."
        )

    # Process one order per pass, but keep the bounded retry loop awake when
    # another eligible checkpoint remains in the queue.
    async with db_pool.acquire() as connection:
        pending = await connection.fetchval(
            """
            SELECT EXISTS (
                SELECT 1
                FROM grox_orders
                WHERE status IN ('INTERRUPTED', 'ERROR')
                  AND jsonb_typeof(payload) = 'object'
                  AND payload->>'error_stage' = 'github_publish'
                  AND jsonb_typeof(payload->'project_repo_path') = 'string'
                  AND COALESCE(BTRIM(payload->>'project_repo_path'), '') <> ''
                  AND payload->>'project_repo_path' = BTRIM(payload->>'project_repo_path')
                  AND jsonb_typeof(payload->'project_branch') = 'string'
                  AND COALESCE(BTRIM(payload->>'project_branch'), '') <> ''
                  AND payload->>'project_branch' = BTRIM(payload->>'project_branch')
                  AND COALESCE(payload->>'project_commit_sha', '') ~ '^[a-f0-9]{40}$'
                  AND COALESCE(payload->>'github_publication_verified', 'false') <> 'true'
                  AND COALESCE(payload->>'github_publication_verification_status', '')
                      NOT IN ('verified', 'not_matched', 'invalid_checkpoint')
            )
            """
        )
    return bool(pending)


async def recover_interrupted_sandbox_checkpoints():
    """Observe persisted Sandbox runs without dispatching or resuming deployment."""
    if db_pool is None or not GITHUB_TOKEN or not GITHUB_REPO:
        return False

    repo = validate_github_repo(GITHUB_REPO)
    headers = {
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    now_epoch = int(time.time())
    async with db_pool.acquire() as connection:
        row = await connection.fetchrow(
            """
            WITH candidate AS (
                SELECT order_id
                FROM grox_orders
                WHERE status IN ('INTERRUPTED', 'ERROR')
                  AND jsonb_typeof(payload) = 'object'
                  AND payload->>'sandbox_status' IN ('RUNNING', 'UNKNOWN')
                  AND COALESCE(payload->>'sandbox_request_id', '') ~ '^[a-f0-9]{32}$'
                  AND COALESCE(payload->>'project_commit_sha', '') ~ '^[a-f0-9]{40}$'
                  AND COALESCE(BTRIM(payload->>'project_repo_path'), '') <> ''
                  AND COALESCE(BTRIM(payload->>'project_branch'), '') <> ''
                  AND COALESCE(payload->>'render_service_name', '') = ''
                  AND COALESCE(payload->>'render_service_id', '') = ''
                  AND COALESCE(payload->>'sandbox_recovery_manual_review', 'false') <> 'true'
                  AND (
                      COALESCE(payload->>'sandbox_recovery_claim_until_epoch', '') = ''
                      OR translate(payload->>'sandbox_recovery_claim_until_epoch', '0123456789', '') <> ''
                      OR length(payload->>'sandbox_recovery_claim_until_epoch') > 18
                      OR CASE
                          WHEN COALESCE(payload->>'sandbox_recovery_claim_until_epoch', '') <> ''
                               AND translate(payload->>'sandbox_recovery_claim_until_epoch', '0123456789', '') = ''
                               AND length(payload->>'sandbox_recovery_claim_until_epoch') <= 18
                          THEN (payload->>'sandbox_recovery_claim_until_epoch')::bigint < $1
                          ELSE FALSE
                      END
                  )
                ORDER BY
                    CASE
                        WHEN payload->>'sandbox_recovery_last_checked_at_epoch' ~ '^[0-9]+$'
                             AND length(payload->>'sandbox_recovery_last_checked_at_epoch') <= 18
                        THEN (payload->>'sandbox_recovery_last_checked_at_epoch')::bigint
                        ELSE 0
                    END ASC,
                    order_id ASC
                LIMIT 1
                FOR UPDATE SKIP LOCKED
            )
            UPDATE grox_orders AS orders
            SET payload = orders.payload || jsonb_build_object(
                'sandbox_recovery_claim_until_epoch', $1 + $2,
                'sandbox_recovery_last_checked_at_epoch', GREATEST(
                    $1,
                    CASE
                        WHEN orders.payload->>'sandbox_recovery_last_checked_at_epoch' ~ '^[0-9]+$'
                             AND length(orders.payload->>'sandbox_recovery_last_checked_at_epoch') <= 18
                        THEN (orders.payload->>'sandbox_recovery_last_checked_at_epoch')::bigint + 1
                        ELSE 0
                    END
                )
            )
            FROM candidate
            WHERE orders.order_id = candidate.order_id
            RETURNING orders.order_id, orders.payload
            """,
            now_epoch,
            SANDBOX_RECOVERY_CLAIM_SECONDS,
        )

    if row is None:
        # A lease held by another worker is still pending work. Ignore the lease
        # in this probe so SKIP LOCKED does not cause a lost wake-up.
        async with db_pool.acquire() as connection:
            pending = await connection.fetchval(
                """
                SELECT EXISTS (
                    SELECT 1
                    FROM grox_orders
                    WHERE status IN ('INTERRUPTED', 'ERROR')
                      AND jsonb_typeof(payload) = 'object'
                      AND payload->>'sandbox_status' IN ('RUNNING', 'UNKNOWN')
                      AND COALESCE(payload->>'sandbox_request_id', '') ~ '^[a-f0-9]{32}$'
                      AND COALESCE(payload->>'project_commit_sha', '') ~ '^[a-f0-9]{40}$'
                      AND COALESCE(BTRIM(payload->>'project_repo_path'), '') <> ''
                      AND COALESCE(BTRIM(payload->>'project_branch'), '') <> ''
                      AND COALESCE(payload->>'render_service_name', '') = ''
                      AND COALESCE(payload->>'render_service_id', '') = ''
                      AND COALESCE(payload->>'sandbox_recovery_manual_review', 'false') <> 'true'
                )
                """
            )
        return bool(pending)

    order_id = row["order_id"]
    payload = row["payload"]
    if isinstance(payload, str):
        payload = json.loads(payload)
    request_id = payload["sandbox_request_id"]
    claim_until_epoch = str(payload["sandbox_recovery_claim_until_epoch"])

    async def release_claim():
        if db_pool is None:
            return
        async with db_pool.acquire() as connection:
            await connection.execute(
                """
                UPDATE grox_orders
                SET payload = payload - 'sandbox_recovery_claim_until_epoch'
                WHERE order_id = $1
                  AND status IN ('INTERRUPTED', 'ERROR')
                  AND payload->>'sandbox_request_id' = $2
                  AND payload->>'sandbox_recovery_claim_until_epoch' = $3
                  AND payload->>'sandbox_recovery_manual_review' IS DISTINCT FROM 'true'
                """,
                order_id,
                request_id,
                claim_until_epoch,
            )

    try:
        validate_sandbox_reference(
            repo,
            payload["project_branch"],
            payload["project_repo_path"],
            payload["project_commit_sha"],
            request_id,
        )
    except ValueError:
        async with db_pool.acquire() as connection:
            await connection.execute(
                """
                UPDATE grox_orders
                SET payload = (payload - 'sandbox_recovery_claim_until_epoch')
                    || jsonb_build_object(
                        'sandbox_recovery_manual_review', TRUE,
                        'sandbox_recovery_manual_review_reason', 'invalid_persisted_sandbox_checkpoint',
                        'sandbox_recovery_manual_review_at', NOW()
                    ),
                    updated_at = NOW()
                WHERE order_id = $1
                  AND status IN ('INTERRUPTED', 'ERROR')
                  AND payload->>'sandbox_request_id' = $2
                  AND payload->>'sandbox_recovery_claim_until_epoch' = $3
                  AND payload->>'sandbox_recovery_manual_review' IS DISTINCT FROM 'true'
                """,
                order_id,
                request_id,
                claim_until_epoch,
            )
        print(
            f"[SANDBOX RECOVERY] Order #{order_id} has an invalid persisted checkpoint; "
            "manual review required and no workflow was dispatched."
        )
        return True

    try:
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=40, connect=10, sock_read=10)
        ) as session:
            result = await run_generated_project_self_test(
                session,
                GITHUB_API_URL,
                headers,
                repo,
                payload["project_branch"],
                payload["project_repo_path"],
                payload["project_commit_sha"],
                request_id,
                dispatch=False,
                timeout_seconds=SANDBOX_RECOVERY_OBSERVE_TIMEOUT_SECONDS,
                poll_interval=5,
            )
    except asyncio.CancelledError:
        try:
            await release_claim()
        except Exception:
            pass
        raise
    except ValueError:
        async with db_pool.acquire() as connection:
            await connection.execute(
                """
                UPDATE grox_orders
                SET payload = (payload - 'sandbox_recovery_claim_until_epoch')
                    || jsonb_build_object(
                        'sandbox_recovery_manual_review', TRUE,
                        'sandbox_recovery_manual_review_reason', 'invalid_persisted_sandbox_checkpoint',
                        'sandbox_recovery_manual_review_at', NOW()
                    ),
                    updated_at = NOW()
                WHERE order_id = $1
                  AND status IN ('INTERRUPTED', 'ERROR')
                  AND payload->>'sandbox_request_id' = $2
                  AND payload->>'sandbox_recovery_claim_until_epoch' = $3
                  AND payload->>'sandbox_recovery_manual_review' IS DISTINCT FROM 'true'
                """,
                order_id,
                request_id,
                claim_until_epoch,
            )
        print(
            f"[SANDBOX RECOVERY] Order #{order_id} has an invalid persisted checkpoint; "
            "manual review required and no workflow was dispatched."
        )
        return True
    except Exception as error:
        try:
            await release_claim()
        except Exception as release_error:
            print(
                f"[SANDBOX RECOVERY] Could not release claim for order #{order_id} "
                f"({type(release_error).__name__}); lease will expire."
            )
        print(
            f"[SANDBOX RECOVERY] Order #{order_id} remains unresolved "
            f"({type(error).__name__}); no new workflow was dispatched."
        )
        return True

    run_id = result.get("run_id")
    run_url = result.get("run_url")
    if isinstance(run_id, bool) or not isinstance(run_id, int) or run_id <= 0:
        async with db_pool.acquire() as connection:
            await connection.execute(
                """
                UPDATE grox_orders
                SET payload = (payload - 'sandbox_recovery_claim_until_epoch')
                    || jsonb_build_object(
                        'sandbox_recovery_manual_review', TRUE,
                        'sandbox_recovery_manual_review_reason', 'invalid_sandbox_run_identity',
                        'sandbox_recovery_manual_review_at', NOW()
                    ),
                    updated_at = NOW()
                WHERE order_id = $1
                  AND status IN ('INTERRUPTED', 'ERROR')
                  AND payload->>'sandbox_request_id' = $2
                  AND payload->>'sandbox_recovery_claim_until_epoch' = $3
                  AND payload->>'sandbox_recovery_manual_review' IS DISTINCT FROM 'true'
                """,
                order_id,
                request_id,
                claim_until_epoch,
            )
        print(
            f"[SANDBOX RECOVERY] Order #{order_id} returned an invalid run identity; "
            "moved to manual review and will not be retried automatically."
        )
        return True
    if not isinstance(run_url, str) or not run_url.startswith("https://github.com/"):
        run_url = None

    sandbox_status = "PASSED" if result.get("success") is True else "FAILED"
    review_reason = (
        "sandbox_passed_after_restart_deployment_not_resumed_token_unavailable"
        if sandbox_status == "PASSED"
        else "sandbox_failed_after_restart_manual_review_required"
    )
    async with db_pool.acquire() as connection:
        updated = await connection.execute(
            """
            UPDATE grox_orders
            SET payload = (payload - 'sandbox_recovery_claim_until_epoch')
                || jsonb_build_object(
                    'sandbox_status', $3,
                    'sandbox_run_id', $4,
                    'sandbox_run_url', $5,
                    'sandbox_recovery_manual_review', TRUE,
                    'sandbox_recovery_manual_review_reason', $6,
                    'sandbox_recovery_manual_review_at', NOW()
                ),
                updated_at = NOW()
            WHERE order_id = $1
              AND status IN ('INTERRUPTED', 'ERROR')
              AND payload->>'sandbox_request_id' = $2
              AND payload->>'sandbox_status' IN ('RUNNING', 'UNKNOWN')
              AND COALESCE(payload->>'render_service_name', '') = ''
              AND COALESCE(payload->>'render_service_id', '') = ''
              AND payload->>'sandbox_recovery_claim_until_epoch' = $7
              AND payload->>'sandbox_recovery_manual_review' IS DISTINCT FROM 'true'
            """,
            order_id,
            request_id,
            sandbox_status,
            run_id,
            run_url,
            review_reason,
            claim_until_epoch,
        )
    if not updated.endswith(" 1"):
        print(
            f"[SANDBOX RECOVERY] Order #{order_id} changed while the run was observed; "
            "checkpoint was not overwritten."
        )
        return True

    print(
        f"[SANDBOX RECOVERY] Order #{order_id} observed as {sandbox_status} "
        f"(run {run_id}); deployment remains stopped for manual review."
    )
    return True

async def run_recovered_order_verification_with_retries():
    """Retry pending recovery checks a small, bounded number of times."""
    for attempt in range(RECOVERED_ORDER_VERIFY_MAX_ATTEMPTS):
        if not discord_ready or db_pool is None:
            return
        try:
            needs_github_retry = await recover_uncertain_github_publications()
        except asyncio.CancelledError:
            raise
        except Exception as error:
            needs_github_retry = True
            print(
                "[GITHUB PUBLICATION RECOVERY] Verification pass failed "
                f"({type(error).__name__}); no publication or deployment will be retried."
            )
        try:
            needs_sandbox_retry = await recover_interrupted_sandbox_checkpoints()
        except asyncio.CancelledError:
            raise
        except Exception as error:
            needs_sandbox_retry = True
            print(
                "[SANDBOX RECOVERY] Checkpoint observation failed "
                f"({type(error).__name__}); no new workflow will be dispatched."
            )
        try:
            needs_reconciliation_retry = await recover_unlinked_render_services()
        except asyncio.CancelledError:
            raise
        except Exception as error:
            needs_reconciliation_retry = True
            print(
                "[RENDER RECOVERY] Reconciliation pass failed "
                f"({type(error).__name__}); will retry within the bounded window."
            )
        try:
            needs_verification_retry = await verify_recovered_render_orders()
        except asyncio.CancelledError:
            raise
        except Exception as error:
            needs_verification_retry = True
            print(
                "[RENDER RECOVERY VERIFY] Verification pass failed "
                f"({type(error).__name__}); will retry within the bounded window."
            )
        if not (
            needs_github_retry
            or needs_sandbox_retry
            or needs_reconciliation_retry
            or needs_verification_retry
        ):
            return
        if attempt >= RECOVERED_ORDER_VERIFY_MAX_ATTEMPTS - 1:
            break
        delay = RECOVERED_ORDER_VERIFY_RETRY_DELAYS[attempt]
        print(
            f"[RENDER RECOVERY VERIFY] Pending orders remain; "
            f"retry {attempt + 2}/{RECOVERED_ORDER_VERIFY_MAX_ATTEMPTS} "
            f"in {delay}s."
        )
        await asyncio.sleep(delay)

    print(
        "[RENDER RECOVERY] Bounded reconciliation window ended; "
        "unresolved Render identities remain reserved for manual review."
    )


def _on_recovered_order_verification_done(task: asyncio.Task) -> None:
    """Coalesce requests without letting stale callbacks consume a newer task's request."""
    global recovered_order_verification_task, recovered_order_verification_requested
    order_tasks.discard(task)
    if recovered_order_verification_task is not task:
        return
    recovered_order_verification_task = None
    if recovered_order_verification_requested:
        recovered_order_verification_requested = False
        task_was_cancelled = getattr(task, "cancelled", lambda: False)()
        if not task_was_cancelled and discord_ready and db_pool is not None:
            schedule_recovered_order_verification()


def schedule_recovered_order_verification(force_followup: bool = False):
    """Schedule a recovery pass; only durable new work requests a follow-up."""
    global recovered_order_verification_task, recovered_order_verification_requested
    if not discord_ready or db_pool is None:
        return
    if (
        recovered_order_verification_task is not None
        and not recovered_order_verification_task.done()
    ):
        if force_followup:
            recovered_order_verification_requested = True
        return

    recovered_order_verification_requested = False
    recovered_order_verification_task = asyncio.create_task(
        run_recovered_order_verification_with_retries(),
        name="verify-recovered-render-orders",
    )
    order_tasks.add(recovered_order_verification_task)
    recovered_order_verification_task.add_done_callback(
        _on_recovered_order_verification_done
    )
    print("[RENDER RECOVERY VERIFY] Scheduled post-Discord recovery verification.")


async def close_database():
    global db_pool
    if db_pool is not None:
        await db_pool.close()
        db_pool = None


async def cancel_order_tasks():
    """Stop tracked order/follow-up tasks and let their finally blocks persist state."""
    pending = [task for task in order_tasks if not task.done()]
    if not pending:
        return
    print(f"[SHUTDOWN] Cancelling {len(pending)} active order task(s).")
    for task in pending:
        task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)
    order_tasks.difference_update(pending)


async def reserve_generated_discord_token(order_id: int, token: str, bot_id: str) -> tuple[bool, str]:
    """Reserve both token fingerprint and Discord bot identity without storing the token."""
    if db_pool is None:
        raise RuntimeError("Grox database is not initialized.")
    if not isinstance(token, str) or len(token) < 30:
        raise RuntimeError("Токен нового Discord-бота відсутній або має неправильний формат.")
    if not isinstance(bot_id, str) or not bot_id.isdigit() or not 17 <= len(bot_id) <= 20:
        raise RuntimeError("Discord application ID відсутній або має неправильний формат.")

    fingerprint = hashlib.sha256(token.encode("utf-8")).hexdigest()
    async with db_pool.acquire() as connection:
        inserted = await connection.fetchval(
            """
            INSERT INTO grox_discord_token_reservations (token_fingerprint, order_id, bot_id)
            VALUES ($1, $2, $3)
            ON CONFLICT DO NOTHING
            RETURNING token_fingerprint
            """,
            fingerprint,
            order_id,
            bot_id,
        )
        if inserted:
            return True, fingerprint

        # A reservation is permanent for this deployment attempt. Even a
        # retry of the same order must not create a second Render service
        # with the same token; that would start a second Gateway session.
        return False, fingerprint


async def release_orphaned_generated_discord_tokens() -> int:
    """Release reservations only when no durable publication or Render identity exists.

    The Render service name is persisted before the create request. However,
    a GitHub project path/branch is also persisted before the first publication
    write. A timeout or process restart after that checkpoint can leave the
    GitHub ref outcome uncertain even when no Render identity exists. Keep the
    token reservation for every such project checkpoint until manual recovery;
    only orders with neither publication nor Render identity are reclaimable.
    """
    if db_pool is None:
        raise RuntimeError("Grox database is not initialized.")

    async with db_pool.acquire() as connection:
        result = await connection.execute(
            """
            DELETE FROM grox_discord_token_reservations AS reservations
            USING grox_orders AS orders
            WHERE reservations.order_id = orders.order_id
              AND orders.status IN ('INTERRUPTED', 'ERROR')
              AND COALESCE(orders.payload->>'render_service_name', '') = ''
              AND COALESCE(orders.payload->>'render_service_id', '') = ''
              -- GitHub publication intent is checkpointed before the first
              -- ref write. Even without a commit SHA, the branch may have
              -- been published before a timeout/restart; do not free its token.
              AND COALESCE(BTRIM(orders.payload->>'project_repo_path'), '') = ''
              AND COALESCE(BTRIM(orders.payload->>'project_branch'), '') = ''
            """
        )
    return int(result.rsplit(" ", 1)[-1])


async def release_generated_discord_token(order_id: int, token: str) -> bool:
    """Release only when the order has no durable publication or deployment identity."""
    if db_pool is None:
        raise RuntimeError("Grox database is not initialized.")
    if not isinstance(token, str) or len(token) < 30:
        raise RuntimeError("Discord token cannot be normalized for reservation release.")

    fingerprint = hashlib.sha256(token.encode("utf-8")).hexdigest()
    async with db_pool.acquire() as connection:
        result = await connection.execute(
            """
            DELETE FROM grox_discord_token_reservations
            WHERE token_fingerprint = $1 AND order_id = $2
              AND EXISTS (
                  SELECT 1
                  FROM grox_orders AS orders
                  WHERE orders.order_id = grox_discord_token_reservations.order_id
                    AND orders.status NOT IN ('COMPLETED', 'DEPLOYMENT_RECOVERED')
                    AND COALESCE(orders.payload->>'render_service_id', '') = ''
                    AND COALESCE(orders.payload->>'deployment_url', '') = ''
                    AND COALESCE(orders.payload->>'project_commit_sha', '') = ''
                    AND NOT (
                        orders.status = 'INTERRUPTED'
                        AND COALESCE(orders.payload->>'error_stage', '') = 'render_create'
                        AND COALESCE(orders.payload->>'render_service_name', '') <> ''
                    )
              )
            """,
            fingerprint,
            order_id,
        )
    return result.endswith(" 1")


async def save_order(order: Order):
    """Persist a complete order snapshot; fail loudly if storage is unavailable."""
    if db_pool is None:
        raise RuntimeError("Grox database is not initialized.")

    payload = json.dumps(asdict(order), ensure_ascii=False)
    last_error = None
    for attempt in range(1, 4):
        try:
            async with db_pool.acquire() as connection:
                await connection.execute(
                    """
                    INSERT INTO grox_orders (
                        order_id, discord_message_id, client_id, status, payload, updated_at
                    )
                    VALUES ($1, $2, $3, $4, $5::jsonb, NOW())
                    ON CONFLICT (order_id) DO UPDATE SET
                        -- Order IDs and their Discord/client ownership are immutable
                        -- once inserted; an old dataclass snapshot cannot rewrite them.
                        status = CASE
                            WHEN grox_orders.status IN (
                                'COMPLETED', 'CANCELLED', 'EXPIRED', 'UNSUPPORTED', 'ERROR'
                            ) AND EXCLUDED.status <> grox_orders.status
                                THEN grox_orders.status
                            -- A recovered deployment can only advance to COMPLETED.
                            WHEN grox_orders.status = 'DEPLOYMENT_RECOVERED'
                                 AND EXCLUDED.status <> 'COMPLETED'
                                THEN grox_orders.status
                            ELSE EXCLUDED.status
                        END,
                        -- Recovery claims and manual-review decisions are DB-owned state.
                        -- Preserve them when an older Order dataclass snapshot is saved.
                        payload = jsonb_set(
                            EXCLUDED.payload || jsonb_strip_nulls(jsonb_build_object(
                            'order_id', to_jsonb(grox_orders.order_id),
                            'discord_message_id', to_jsonb(grox_orders.discord_message_id),
                            'client_id', to_jsonb(grox_orders.client_id),
                            -- Persisted deployment/thread identity must not be erased by
                            -- an older snapshot whose dataclass still has NULL/zero fields.
                            'thread_id', COALESCE(
                                NULLIF(NULLIF(NULLIF(grox_orders.payload->'thread_id', 'null'::jsonb), '0'::jsonb), '""'::jsonb),
                                NULLIF(NULLIF(NULLIF(EXCLUDED.payload->'thread_id', 'null'::jsonb), '0'::jsonb), '""'::jsonb)
                            ),
                            'render_service_name', COALESCE(
                                NULLIF(NULLIF(grox_orders.payload->'render_service_name', 'null'::jsonb), '""'::jsonb),
                                NULLIF(NULLIF(EXCLUDED.payload->'render_service_name', 'null'::jsonb), '""'::jsonb)
                            ),
                            'project_repo_path', COALESCE(
                                NULLIF(NULLIF(grox_orders.payload->'project_repo_path', 'null'::jsonb), '""'::jsonb),
                                NULLIF(NULLIF(EXCLUDED.payload->'project_repo_path', 'null'::jsonb), '""'::jsonb)
                            ),
                            'project_branch', COALESCE(
                                NULLIF(NULLIF(grox_orders.payload->'project_branch', 'null'::jsonb), '""'::jsonb),
                                NULLIF(NULLIF(EXCLUDED.payload->'project_branch', 'null'::jsonb), '""'::jsonb)
                            ),
                            'project_commit_sha', COALESCE(
                                NULLIF(NULLIF(grox_orders.payload->'project_commit_sha', 'null'::jsonb), '""'::jsonb),
                                NULLIF(NULLIF(EXCLUDED.payload->'project_commit_sha', 'null'::jsonb), '""'::jsonb)
                            ),
                            'sandbox_request_id', COALESCE(
                                NULLIF(NULLIF(grox_orders.payload->'sandbox_request_id', 'null'::jsonb), '""'::jsonb),
                                NULLIF(NULLIF(EXCLUDED.payload->'sandbox_request_id', 'null'::jsonb), '""'::jsonb)
                            ),
                            'sandbox_run_id', COALESCE(
                                NULLIF(NULLIF(grox_orders.payload->'sandbox_run_id', 'null'::jsonb), '0'::jsonb),
                                NULLIF(NULLIF(EXCLUDED.payload->'sandbox_run_id', 'null'::jsonb), '0'::jsonb)
                            ),
                            'sandbox_run_url', COALESCE(
                                NULLIF(NULLIF(grox_orders.payload->'sandbox_run_url', 'null'::jsonb), '""'::jsonb),
                                NULLIF(NULLIF(EXCLUDED.payload->'sandbox_run_url', 'null'::jsonb), '""'::jsonb)
                            ),
                            'sandbox_status', CASE
                                WHEN grox_orders.payload->>'sandbox_status' IN ('PASSED', 'FAILED')
                                    THEN grox_orders.payload->'sandbox_status'
                                ELSE COALESCE(
                                    NULLIF(EXCLUDED.payload->'sandbox_status', 'null'::jsonb),
                                    grox_orders.payload->'sandbox_status'
                                )
                            END,
                            'render_service_id', COALESCE(
                                NULLIF(NULLIF(grox_orders.payload->'render_service_id', 'null'::jsonb), '""'::jsonb),
                                NULLIF(NULLIF(EXCLUDED.payload->'render_service_id', 'null'::jsonb), '""'::jsonb)
                            ),
                            'deployment_url', COALESCE(
                                NULLIF(NULLIF(grox_orders.payload->'deployment_url', 'null'::jsonb), '""'::jsonb),
                                NULLIF(NULLIF(EXCLUDED.payload->'deployment_url', 'null'::jsonb), '""'::jsonb)
                            ),
                            'render_recovery_manual_review',
                                grox_orders.payload->'render_recovery_manual_review',
                            'render_recovery_manual_review_reason',
                                grox_orders.payload->'render_recovery_manual_review_reason',
                            'render_recovery_manual_review_at',
                                grox_orders.payload->'render_recovery_manual_review_at',
                            'github_publication_verification_claim_until_epoch',
                                grox_orders.payload->'github_publication_verification_claim_until_epoch',
                            'github_publication_verified',
                                grox_orders.payload->'github_publication_verified',
                            'github_publication_verification_status',
                                grox_orders.payload->'github_publication_verification_status',
                            'github_publication_verification_reason',
                                grox_orders.payload->'github_publication_verification_reason',
                            'github_publication_verified_at',
                                grox_orders.payload->'github_publication_verified_at',
                            'render_recovery_original_payload',
                                grox_orders.payload->'render_recovery_original_payload',
                            'render_recovery_claim_until_epoch',
                                grox_orders.payload->'render_recovery_claim_until_epoch',
                            'render_recovery_last_checked_at_epoch',
                                grox_orders.payload->'render_recovery_last_checked_at_epoch',
                            'recovered_verify_manual_review',
                                grox_orders.payload->'recovered_verify_manual_review',
                            'recovered_verify_manual_review_reason',
                                grox_orders.payload->'recovered_verify_manual_review_reason',
                            'recovered_verify_manual_review_at',
                                grox_orders.payload->'recovered_verify_manual_review_at',
                            'recovered_verify_original_payload',
                                grox_orders.payload->'recovered_verify_original_payload',
                            'recovered_verify_claim_until_epoch',
                                grox_orders.payload->'recovered_verify_claim_until_epoch',
                            'sandbox_recovery_claim_until_epoch',
                                grox_orders.payload->'sandbox_recovery_claim_until_epoch',
                            'sandbox_recovery_last_checked_at_epoch',
                                grox_orders.payload->'sandbox_recovery_last_checked_at_epoch',
                            'sandbox_recovery_manual_review',
                                grox_orders.payload->'sandbox_recovery_manual_review',
                            'sandbox_recovery_manual_review_reason',
                                grox_orders.payload->'sandbox_recovery_manual_review_reason',
                            'sandbox_recovery_manual_review_at',
                                grox_orders.payload->'sandbox_recovery_manual_review_at',
                            'completion_notification_status',
                                CASE
                                    WHEN EXCLUDED.status = 'COMPLETED'
                                     AND grox_orders.payload->>'completion_notification_status' IS DISTINCT FROM 'sent'
                                        THEN to_jsonb('pending'::text)
                                    ELSE grox_orders.payload->'completion_notification_status'
                                END,
                            'completion_notification_marker',
                                grox_orders.payload->'completion_notification_marker',
                            'completion_notification_queued_at',
                                grox_orders.payload->'completion_notification_queued_at',
                            'completion_notification_message_id',
                                grox_orders.payload->'completion_notification_message_id',
                            'completion_notification_sent_at',
                                grox_orders.payload->'completion_notification_sent_at'
                            )),
                            '{status}',
                            to_jsonb(CASE
                                WHEN grox_orders.status IN (
                                    'COMPLETED', 'CANCELLED', 'EXPIRED', 'UNSUPPORTED', 'ERROR'
                                ) AND EXCLUDED.status <> grox_orders.status
                                    THEN grox_orders.status
                                WHEN grox_orders.status = 'DEPLOYMENT_RECOVERED'
                                     AND EXCLUDED.status <> 'COMPLETED'
                                    THEN grox_orders.status
                                ELSE EXCLUDED.status
                            END),
                            TRUE
                        ),
                        updated_at = NOW()
                    """,
                    order.order_id,
                    order.discord_message_id,
                    order.client_id,
                    order.status,
                    payload,
                )
            return
        except asyncio.CancelledError:
            raise
        except Exception as error:
            last_error = error
            if attempt >= 3:
                break
            delay = attempt * 2
            print(
                f"[DATABASE] Order save attempt {attempt}/3 failed "
                f"({type(error).__name__}); retrying in {delay}s."
            )
            await asyncio.sleep(delay)

    raise RuntimeError(
        f"Не вдалося зберегти замовлення після 3 спроб: {type(last_error).__name__}"
    )


# ============================================================
# ORDER HELPERS
# ============================================================

async def create_order(message: discord.Message):
    order_id = await allocate_order_id(db_pool)

    order = Order(
        order_id=order_id,
        discord_message_id=message.id,
        client_id=message.author.id,
        client_name=message.author.name,
    )
    payload = json.dumps(asdict(order), ensure_ascii=False)
    async with db_pool.acquire() as connection:
        inserted = await insert_order_if_new(
            connection,
            order_id=order.order_id,
            discord_message_id=order.discord_message_id,
            client_id=order.client_id,
            status=order.status,
            payload=payload,
        )

    if not inserted:
        print(
            f"[DUPLICATE ORDER EVENT] message_id={message.id}; "
            "an order for this Discord message already exists."
        )
        return None

    print(
        f"[ORDER CREATED] #{order.order_id} "
        f"client={order.client_id} "
        f"message={message.id}"
    )

    return order


def get_order_thread(order: Order):
    if not order.thread_id:
        return None

    channel = bot.get_channel(order.thread_id)

    if isinstance(channel, discord.Thread):
        return channel

    return None


async def retry_discord_request(request, *args, **kwargs):
    """Retry Discord message sends after transient global rate limits."""
    max_attempts = 4
    for attempt in range(1, max_attempts + 1):
        try:
            return await request(*args, **kwargs)
        except discord.HTTPException as error:
            retryable = (
                getattr(error, "status", None) == 429
                or "1015" in str(error)
            )
            if not retryable or attempt >= max_attempts:
                raise
            delay, reason = discord_retry_delay(error, attempt)
            print(
                f"[DISCORD SEND RETRY] {reason}; "
                f"retrying in {delay}s (attempt {attempt}/{max_attempts - 1})."
            )
            await asyncio.sleep(delay)
    raise RuntimeError("Discord send retries exhausted.")


async def notify_order_progress(channel, message: str):
    """Send a non-critical progress update without aborting deployment."""
    try:
        await retry_discord_request(channel.send, message)
    except asyncio.CancelledError:
        raise
    except Exception as error:
        print(
            f"[PROGRESS NOTIFICATION ERROR] {type(error).__name__}; "
            "continuing the deployment workflow."
        )


COMPLETION_NOTIFICATION_MARKER = "\u2063grox-completion:{order_id}\u2063"
completion_notification_lock = asyncio.Lock()


async def deliver_completion_notification(order: Order, thread) -> bool:
    """Persist a completion outbox entry and deliver it idempotently."""
    if db_pool is None:
        raise RuntimeError("Grox database is not initialized.")

    marker = COMPLETION_NOTIFICATION_MARKER.format(order_id=order.order_id)
    message = completed_message(order)
    async with completion_notification_lock:
        async with db_pool.acquire() as connection:
            queued = await connection.execute(
                """
                UPDATE grox_orders
                SET payload = jsonb_set(
                    COALESCE(payload, '{}'::jsonb),
                    '{completion_notification_status}',
                    to_jsonb('pending'::text), TRUE
                ) || jsonb_build_object(
                    'completion_notification_marker', $2::text,
                    'completion_notification_queued_at', NOW()
                ),
                updated_at = NOW()
                WHERE order_id = $1
                  AND status = 'COMPLETED'
                """,
                order.order_id, marker,
            )
        if not queued.endswith(" 1"):
            print(
                f"[COMPLETION OUTBOX] Order #{order.order_id} is no longer completed; "
                "notification was not sent."
            )
            return False

        # A previous send may have succeeded immediately before a process crash.
        # Search recent thread history before retrying to avoid duplicate delivery.
        try:
            already_delivered = False
            async for existing in thread.history(limit=100):
                if marker in (existing.content or ""):
                    already_delivered = True
                    delivered_message_id = existing.id
                    break
            else:
                delivered_message_id = None

            if not already_delivered:
                sent = await retry_discord_request(
                    thread.send, f"{message}\n\n{marker}"
                )
                delivered_message_id = getattr(sent, "id", None)

            async with db_pool.acquire() as connection:
                await connection.execute(
                    """
                    UPDATE grox_orders
                    SET payload = payload || jsonb_build_object(
                        'completion_notification_status', 'sent',
                        'completion_notification_message_id', $2::text,
                        'completion_notification_sent_at', NOW()
                    ),
                    updated_at = NOW()
                    WHERE order_id = $1
                      AND status = 'COMPLETED'
                      AND payload->>'completion_notification_marker' = $3
                    """,
                    order.order_id,
                    str(delivered_message_id) if delivered_message_id is not None else "",
                    marker,
                )
            return True
        except asyncio.CancelledError:
            raise
        except Exception as error:
            print(
                f"[COMPLETION OUTBOX] Order #{order.order_id} delivery remains pending "
                f"({type(error).__name__}); it will be retried after startup."
            )
            return False


async def retry_pending_completion_notifications() -> bool:
    """Retry durable completion notifications after gateway/database recovery."""
    if db_pool is None or not discord_ready:
        return False
    async with db_pool.acquire() as connection:
        rows = await connection.fetch(
            """
            SELECT order_id, payload
            FROM grox_orders
            WHERE status = 'COMPLETED'
              AND payload->>'completion_notification_status' = 'pending'
            ORDER BY order_id ASC
            LIMIT 25
            """
        )
    pending = False
    for row in rows:
        try:
            payload = row["payload"]
            if isinstance(payload, str):
                payload = json.loads(payload)
            if not isinstance(payload, dict):
                continue
            order_data = {
                key: value for key, value in payload.items()
                if key in Order.__dataclass_fields__
            }
            order = Order(**order_data)
            thread_id = order.thread_id
            if isinstance(thread_id, bool) or not str(thread_id or "").isdigit():
                print(
                    f"[COMPLETION OUTBOX] Order #{order.order_id} has no valid thread ID; "
                    "notification remains pending for manual repair."
                )
                pending = True
                continue
            thread = await bot.fetch_channel(int(thread_id))
            if not isinstance(thread, discord.Thread):
                pending = True
                continue
            if not await deliver_completion_notification(order, thread):
                pending = True
        except asyncio.CancelledError:
            raise
        except Exception as error:
            pending = True
            print(
                f"[COMPLETION OUTBOX] Retry failed for order #{row['order_id']} "
                f"({type(error).__name__}); pending state preserved."
            )
    return pending


async def run_completion_notification_retry_loop():
    """Retry pending completion notices with bounded backoff; never alter deployment state."""
    delays = (5, 15, 30, 60, 120)
    for attempt in range(len(delays) + 1):
        try:
            pending = await retry_pending_completion_notifications()
        except asyncio.CancelledError:
            raise
        except Exception as error:
            pending = True
            print(
                f"[COMPLETION OUTBOX] Retry pass failed ({type(error).__name__}); "
                "pending notices remain durable."
            )
        if not pending or attempt >= len(delays):
            return
        await asyncio.sleep(delays[attempt])


async def send_chunks(channel, text: str, limit: int = 1900):
    """
    Discord rejects messages longer than 2000 characters.
    Sends long text as several consecutive messages.
    """
    text = (text or "").strip() or "…"

    while text:
        if len(text) <= limit:
            await retry_discord_request(channel.send,text)
            break

        cut = text.rfind("\n", 0, limit)

        if cut < limit // 2:
            cut = text.rfind(" ", 0, limit)

        if cut < limit // 2:
            cut = limit

        await retry_discord_request(channel.send,text[:cut].rstrip())
        text = text[cut:].lstrip()


def normalize_user_text(text: str) -> str:
    """
    Normalizes client messages so approval works even when:
    - capitalization differs;
    - there are extra spaces;
    - Discord/mobile adds line breaks;
    - the user sends punctuation;
    - the user repeats the approval phrase.
    """
    text = text.casefold().strip()

    text = text.replace("’", "'")
    text = text.replace("`", "")
    text = re.sub(r"[^\w\s'а-яіїєґёa-z0-9-]", " ", text, flags=re.IGNORECASE)
    text = re.sub(r"\s+", " ", text)

    return text.strip()


def is_price_approval(text: str) -> bool:
    """
    Accepts natural variants instead of requiring the entire
    message to equal exactly one word.
    """
    normalized = normalize_user_text(text)

    approval_phrases = (
        "погоджуюсь",
        "погоджуюся",
        "погоджуюсь!",
        "погоджуюся!",
        "згоден",
        "згодна",
        "підтверджую",
        "підтверджую!",
        "agree",
        "approved",
        "approve",
        "yes",
        "ok",
        "okay",
        "ок",
        "так",
    )

    if normalized in approval_phrases:
        return True

    # Also accept messages such as:
    # "Погоджуюсь, робимо"
    # "Так, погоджуюсь"
    # "Погоджуюсь 👍"
    words = set(normalized.split())

    if "погоджуюсь" in words:
        return True

    if "погоджуюся" in words:
        return True

    if "підтверджую" in words:
        return True

    if normalized.startswith("погоджуюсь "):
        return True

    if normalized.startswith("погоджуюся "):
        return True

    return False


def is_new_task_message(text: str) -> bool:
    """
    A message in the price-approval stage that is not approval
    is treated as a new/changed task rather than silently ignored.
    """
    normalized = normalize_user_text(text)

    if not normalized:
        return False

    return not is_price_approval(normalized)


# ============================================================
# ORDER STATUS MESSAGES
# ============================================================

def completed_message(order: Order):
    return (
        f"🟢 **Замовлення #{order.order_id} завершене!**\n\n"
        f"✅ Проєкт виконано."
    )


# ============================================================
# ORDER DETECTION
# ============================================================

KEYWORDS = [
    "bot",
    "бот",
    "bots",
    "бота",
    "ботом",

    "site",
    "сайт",
    "website",
    "web",
    "веб",

    "app",
    "апка",
    "додаток",
    "додатку",
    "додатки",
    "додатків",

    "script",
    "скрипт",

    "development",
    "розробк",

    "landing",
    "лендинг",

    "discord bot",
    "discord бот",
]


def _keyword_regex(keyword: str) -> str:
    """
    Latin keywords must match as WHOLE words (optionally plural):
    "bot" must not match "both" or "robot".
    Cyrillic keywords match from the START of a word, so declensions work
    ("бот" -> "ботів", "сайт" -> "сайту") but "робота" is NOT a match.
    """
    keyword = keyword.casefold().strip()
    escaped = re.escape(keyword).replace(r"\ ", r"\s+")

    if re.search(r"[а-яіїєґё]", keyword):
        return rf"(?<!\w){escaped}"

    return rf"(?<!\w){escaped}s?(?!\w)"


def has_keyword(text: str, keywords) -> bool:
    text = (text or "").casefold()

    return any(
        re.search(_keyword_regex(keyword), text)
        for keyword in keywords
    )


def contains_service_keyword(text: str) -> bool:
    return has_keyword(text, KEYWORDS)


def is_order_message(text: str) -> bool:
    return contains_service_keyword(text) and has_order_intent(text)


# ============================================================
# OPTIONAL CLIENT BUDGET
# ============================================================

BUDGET_PATTERN = re.compile(
    r"""
    (?:
        \$\s*(\d[\d\s,\.]*)
        |
        (\d[\d\s,\.]*)\s*\$
        |
        (\d[\d\s,\.]*)\s*
        (?:usd|dollars?|долар(?:ів|и)?)
    )
    """,
    re.IGNORECASE | re.VERBOSE
)


def _parse_amount(raw: str):
    """
    "10.50" -> 10, "1,000" -> 1000, "1 000" -> 1000, "1.000,50" -> 1000.
    The old code removed every '.' and ',', so "$10.50" became 1050.
    """
    s = raw.replace(" ", "").strip(".,")

    if not s:
        return None

    if "," in s and "." in s:
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif "," in s:
        if re.fullmatch(r"\d{1,3}(,\d{3})+", s):
            s = s.replace(",", "")
        else:
            s = s.replace(",", ".")
    elif "." in s:
        if re.fullmatch(r"\d{1,3}(\.\d{3})+", s):
            s = s.replace(".", "")

    try:
        return int(float(s))
    except ValueError:
        return None


def extract_budget(text: str):
    match = BUDGET_PATTERN.search(text)

    if not match:
        return None

    for group in match.groups():
        if group:
            return _parse_amount(group)

    return None


# ============================================================
# PAYMENT TEST SYSTEM
# ============================================================



# ============================================================
# ADMIN PAYMENT CONFIRMATION
# ============================================================


# ============================================================
# GROQ REQUEST
# ============================================================

GROQ_REQUEST_LOCK = asyncio.Lock()
GROQ_TPM_RESERVATIONS: list[tuple[float, int]] = []
GROQ_TPM_WINDOW_SECONDS = 60


async def reserve_groq_tpm_capacity(tokens: int):
    """Reserve a conservative rolling 60-second TPM budget before each API attempt."""
    capacity = max(1, GROQ_TPM_LIMIT - GROQ_TPM_RESERVE)
    if tokens > capacity:
        raise RuntimeError(
            "Один запит до Groq перевищує доступний бюджет TPM навіть без інших запитів."
        )

    while True:
        now = time.monotonic()
        cutoff = now - GROQ_TPM_WINDOW_SECONDS
        GROQ_TPM_RESERVATIONS[:] = [
            (timestamp, amount)
            for timestamp, amount in GROQ_TPM_RESERVATIONS
            if timestamp > cutoff
        ]
        used = sum(amount for _, amount in GROQ_TPM_RESERVATIONS)
        if used + tokens <= capacity:
            GROQ_TPM_RESERVATIONS.append((now, tokens))
            return

        oldest_timestamp = GROQ_TPM_RESERVATIONS[0][0]
        delay = max(0.1, oldest_timestamp + GROQ_TPM_WINDOW_SECONDS - now + 0.1)
        print(
            f"[GROQ] Rolling TPM budget full ({used}/{capacity}); "
            f"waiting {delay:.1f}s before next request."
        )
        await asyncio.sleep(delay)


def estimate_groq_prompt_tokens(prompt: str) -> int:
    """
    Conservative local estimate without another tokenizer dependency.
    Non-ASCII text is budgeted more heavily; ASCII code/punctuation also
    gets a conservative allowance. This is a guard, not an exact tokenizer.
    """
    non_ascii = sum(1 for char in prompt if ord(char) > 127)
    ascii_chars = len(prompt) - non_ascii
    # Calibrated against token counts reported by Groq in live logs.
    # The old character-per-token estimate was too high and left only
    # 812 completion tokens for a complete multi-file project.
    return max(200, int(non_ascii * 0.65 + ascii_chars * 0.4) + 200)


async def _groq_request_unlocked(
    prompt: str,
    max_output_tokens: int,
    return_metadata: bool = False,
):
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("Порожній запит до Groq.")

    last_error = None
    total_attempts = max(1, GROQ_RETRIES + 1)

    # Leave headroom for estimation error and concurrent requests using the
    # same organization-level TPM quota.
    estimated_input_tokens = estimate_groq_prompt_tokens(prompt)
    available_output_tokens = (
        GROQ_TPM_LIMIT - GROQ_TPM_RESERVE - estimated_input_tokens
    )
    if available_output_tokens < GROQ_MIN_COMPLETION_TOKENS:
        raise RuntimeError(
            "Запит до Groq завеликий для поточного ліміту TPM. "
            "Потрібно скоротити вхідний контекст або розбити завдання на частини. "
            f"Оцінка вхідних токенів: {estimated_input_tokens}; "
            f"ліміт: {GROQ_TPM_LIMIT}; резерв: {GROQ_TPM_RESERVE}."
        )

    current_max_output_tokens = min(
        max(GROQ_MIN_COMPLETION_TOKENS, int(max_output_tokens)),
        available_output_tokens,
    )
    if current_max_output_tokens < max_output_tokens:
        print(
            f"[GROQ] Output cap adjusted: requested={max_output_tokens}, "
            f"using={current_max_output_tokens}, "
            f"estimated_input={estimated_input_tokens}, "
            f"TPM_limit={GROQ_TPM_LIMIT}"
        )

    headers = {
        "Authorization": f"Bearer {GROQ_API_KEY}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": GROQ_MODEL,
        "messages": [{"role": "user", "content": prompt}],
        "max_completion_tokens": current_max_output_tokens,
    }
    timeout = aiohttp.ClientTimeout(total=GROQ_API_TIMEOUT_SECONDS)

    for attempt in range(1, total_attempts + 1):
        retry_delay_hint = None
        try:
            # Count every retry attempt: failed/413 requests can still consume
            # provider-side rate budget. Leave the configured reserve for other usage.
            await reserve_groq_tpm_capacity(
                estimated_input_tokens + int(payload["max_completion_tokens"])
            )
            print(
                f"[GROQ] Attempt {attempt}/{total_attempts} "
                f"model={GROQ_MODEL} "
                f"max_completion_tokens={payload['max_completion_tokens']}"
            )

            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(
                    "https://api.groq.com/openai/v1/chat/completions",
                    headers=headers,
                    json=payload,
                ) as response:
                    response_text = await response.text()
                    try:
                        data = json.loads(response_text)
                    except json.JSONDecodeError:
                        data = {}

                    if response.status >= 400:
                        api_error = data.get("error") if isinstance(data, dict) else None
                        if isinstance(api_error, dict):
                            error_message = api_error.get("message") or response_text
                        elif isinstance(api_error, str):
                            error_message = api_error
                        else:
                            error_message = response_text or "порожня відповідь API"
                        error_message = redact_sensitive_text(str(error_message))
                        error_message = re.sub(
                            r"(?i)(bearer\s+)[^\s]+",
                            r"\1[REDACTED]",
                            error_message,
                        )
                        if is_groq_tpm_limit_error(response.status, error_message):
                            retry_delay_hint = (
                                parse_retry_delay_seconds(response.headers.get("retry-after"))
                                or parse_retry_delay_seconds(
                                    response.headers.get("x-ratelimit-reset-tokens")
                                )
                                or 60
                            )
                        raise RuntimeError(
                            f"Groq API HTTP {response.status}: {error_message[:500]}"
                        )

                    if not isinstance(data, dict):
                        raise RuntimeError("Groq API повернув JSON неочікуваного формату.")

                    choices = data.get("choices")
                    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
                        raise RuntimeError("Groq API не повернув список choices у відповіді.")

                    response_choice = choices[0]
                    response_message = response_choice.get("message")
                    content = (
                        response_message.get("content")
                        if isinstance(response_message, dict)
                        else None
                    )
                    if not isinstance(content, str) or not content.strip():
                        raise RuntimeError("Groq повернув порожню або некоректну відповідь.")

                    usage = data.get("usage")
                    if isinstance(usage, dict):
                        print(
                            "[GROQ] Usage: "
                            f"prompt={usage.get('prompt_tokens', 'unknown')} "
                            f"completion={usage.get('completion_tokens', 'unknown')} "
                            f"total={usage.get('total_tokens', 'unknown')}"
                        )
                    finish_reason = response_choice.get("finish_reason")
                    if finish_reason == "length":
                        print(
                            "[GROQ] WARNING: response reached the output token limit; "
                            "the generated content may be incomplete."
                        )
                        # Callers that do not explicitly handle response metadata
                        # must never consume a truncated answer (notably HTML,
                        # requirement analysis, website fixes, and chat replies).
                        if not return_metadata:
                            raise RuntimeError(
                                "Groq обрізав відповідь за лімітом токенів; "
                                "неповний результат відхилено."
                            )

                    if return_metadata:
                        return {
                            "content": content.strip(),
                            "finish_reason": finish_reason,
                            "usage": usage if isinstance(usage, dict) else {},
                        }
                    return content.strip()

        except Exception as error:
            last_error = error
            print(
                f"[GROQ ERROR] Attempt {attempt}/{total_attempts}: "
                f"{safe_error_detail(error)}"
            )
            error_text = str(error).lower()

            # A 413 from Groq can mean the reserved completion budget would
            # exceed TPM. Reduce the output reservation before retrying.
            if (
                is_groq_tpm_limit_error(413, str(error))
                and payload["max_completion_tokens"] > GROQ_MIN_COMPLETION_TOKENS
            ):
                requested_match = re.search(r"Requested\s+(\d+)", str(error), re.IGNORECASE)
                limit_match = re.search(r"Limit\s+(\d+)", str(error), re.IGNORECASE)
                if requested_match and limit_match:
                    overage = max(
                        1,
                        int(requested_match.group(1)) - int(limit_match.group(1))
                    )
                    reduced = payload["max_completion_tokens"] - overage - 300
                else:
                    reduced = int(payload["max_completion_tokens"] * 0.65)

                payload["max_completion_tokens"] = max(
                    GROQ_MIN_COMPLETION_TOKENS,
                    min(payload["max_completion_tokens"] - 1, reduced),
                )
                print(
                    "[GROQ] HTTP 413: reduced max_completion_tokens to "
                    f"{payload['max_completion_tokens']} and will retry."
                )

            # asyncio.TimeoutError and aiohttp network errors often have an
            # EMPTY message, so the text check below cannot recognise them.
            status_match = re.search(
                r"\bHTTP\s+(\d{3})\b",
                str(error),
                re.IGNORECASE,
            )
            if status_match:
                temporary = is_retryable_groq_error(
                    int(status_match.group(1)), str(error)
                )
            else:
                temporary = isinstance(
                    error,
                    (asyncio.TimeoutError, aiohttp.ClientError)
                ) or any(marker in error_text for marker in (
                    "rate limit", "resource exhausted", "unavailable",
                    "temporarily", "deadline", "timeout", "overloaded",
                    "service unavailable",
                ))
            if not temporary:
                print("[TRACEBACK OMITTED] Деталі помилки приховано, щоб виключити витік секретів.")
                raise
            if attempt >= total_attempts:
                break
            delay = min(60, (2 ** (attempt - 1)) + random.uniform(0.5, 2.0))
            retry_after_match = re.search(
                r"(?:try again in|retry after)\s*([0-9]+(?:\.[0-9]+)?)\s*s",
                str(error),
                re.IGNORECASE,
            )
            if retry_after_match:
                provider_delay = float(retry_after_match.group(1))
                delay = max(delay, provider_delay + random.uniform(0.25, 0.75))
            if retry_delay_hint is not None:
                delay = max(delay, float(retry_delay_hint))
            delay = min(120, delay)
            print(f"[GROQ] Тимчасова помилка. Повтор через {delay:.1f}s...")
            await asyncio.sleep(delay)

    last_error_detail = (
        safe_error_detail(last_error)
        if last_error is not None
        else "невідома помилка"
    )
    raise RuntimeError(
        f"Groq тимчасово недоступний після {total_attempts} спроб. "
        f"Остання помилка: {last_error_detail}"
    )


async def groq_request(
    prompt: str,
    max_output_tokens: int,
    return_metadata: bool = False,
):
    """Serialize requests and retries against the shared organization TPM quota."""
    async with GROQ_REQUEST_LOCK:
        return await _groq_request_unlocked(
            prompt,
            max_output_tokens,
            return_metadata=return_metadata,
        )


# ============================================================
# REQUIREMENT DISCOVERY / CLIENT CONVERSATION
# ============================================================

async def analyze_requirements(conversation: str):
    prompt = f"""
Ти — Grox, AI-менеджер IT-проєктів.

Ти зараз ведеш розмову з клієнтом ПЕРЕД початком роботи.
Твоя головна мета — повністю зрозуміти, що саме клієнт хоче отримати.

РОЗМОВА З КЛІЄНТОМ:
{conversation}

Виріши, чи вже достатньо інформації для виконання проєкту.

Постав уточнювальне питання ТІЛЬКИ якщо без відповіді неможливо почати роботу.
Не запитуй необов'язкові побажання, кольори, назви, дрібні деталі або те,
для чого можна безпечно вибрати стандартне рішення.
Для необов'язкових деталей самостійно застосуй прості професійні значення.
Максимум одне коротке питання за раунд. Не повторюй уже надану інформацію.
Якщо завдання зрозуміле хоча б на базовому рівні — сформуй ТЗ і починай роботу.

ВАЖЛИВО ПРО СЕКРЕТИ ТА ІНТЕГРАЦІЇ:
- НІКОЛИ не проси клієнта надсилати GitHub PAT, GitHub token, API key,
  пароль, database URL, .env або будь-який інший секрет у Discord чи чат.
- Інтеграції Grox уже налаштовуються власником через змінні середовища сервера.
  Для GitHub використовуй налаштований GITHUB_TOKEN автоматично.
- Якщо потрібного секрету немає в серверній конфігурації, не проси його у клієнта:
  повідом про внутрішню помилку конфігурації власнику Grox окремо.
- Наявність або відсутність секретів НЕ є уточненням до технічного завдання клієнта.

Якщо інформації достатньо:
- сформуй СТИСЛЕ фінальне ТЗ (ціль — до 8000 символів);
- збережи всі функції, команди, обмеження, ролі та конкретні значення;
- прибери повтори, вступи й необов'язкові пояснення;
- використовуй ТІЛЬКИ інформацію з розмови, нічого не вигадуй.

Поверни РІВНО такий формат:

READY: YES або NO
QUESTION: ...
FINAL_TZ: ...

Якщо READY: NO — FINAL_TZ залиш порожнім.
Якщо READY: YES — QUESTION залиш порожнім.
"""

    # Keep the first response metadata so a length-truncated answer can be
    # continued instead of being discarded by groq_request().
    generation = await groq_request(
        prompt,
        max_output_tokens=3000,
        return_metadata=True,
    )
    result = generation["content"]

    # Continue only when Groq explicitly reports finish_reason="length".
    # Each continuation receives the accumulated text and must return only
    # the missing suffix, preventing the requirements stage from losing the
    # already generated specification or restarting the order.
    continuation_round = 0
    max_continuations = 3
    while generation.get("finish_reason") == "length" and continuation_round < max_continuations:
        continuation_round += 1
        # Preserve the complete source conversation: early requirements can
        # contain commands, permissions, and constraints absent from its tail.
        # groq_request applies the TPM budget and fails closed if this context
        # leaves insufficient room for a safe continuation.
        previous_tail = result[-3500:]
        task_context = conversation
        continuation_prompt = f"""
Ти продовжуєш відповідь Grox для цього завдання:
{task_context}

Попередню відповідь обрізало обмеження токенів.
Продовж її точно з місця зупинки. Не повторюй уже наявний текст.
Не починай відповідь заново й не додавай пояснень або Markdown-огорож.
Зберігай формат READY: YES/NO, QUESTION і FINAL_TZ.
Поверни лише відсутнє продовження.

КІНЕЦЬ ПОПЕРЕДНЬОЇ ВІДПОВІДІ:
{previous_tail}
"""
        generation = await groq_request(
            continuation_prompt,
            max_output_tokens=2200,
            return_metadata=True,
        )
        continuation = generation.get("content", "")
        if not isinstance(continuation, str) or not continuation.strip():
            raise RuntimeError(
                "Groq не повернув продовження обрізаного технічного завдання."
            )
        result += continuation

    if generation.get("finish_reason") == "length":
        raise RuntimeError(
            "Groq продовжував обрізати технічне завдання після "
            f"{max_continuations} додаткових спроб; неповний результат відхилено."
        )

    ready_match = re.search(
        r"READY\s*:\s*(YES|NO)",
        result,
        re.IGNORECASE
    )

    question_match = re.search(
        r"QUESTION\s*:[ \t]*(.*?)(?=\nFINAL_TZ\s*:|\Z)",
        result,
        re.IGNORECASE | re.DOTALL
    )

    final_match = re.search(
        r"FINAL_TZ\s*:\s*(.*)\Z",
        result,
        re.IGNORECASE | re.DOTALL
    )

    ready = bool(
        ready_match
        and ready_match.group(1).upper() == "YES"
    )
    question = question_match.group(1).strip() if question_match else ""
    final_tz = final_match.group(1).strip() if final_match else ""

    # Never let the requirements model ask a client to disclose credentials.
    # Integrations are configured by the owner in the server environment.
    credential_request = re.search(
        r"(?i)\b(?:github\s*)?(?:pat|token|api\s*key|access\s*key|"
        r"парол\w*|токен\w*|ключ\w*|секрет\w*|"
        r"database\s*url|\.env)\b",
        question
    )
    if credential_request:
        if GITHUB_TOKEN:
            # The credential is already configured server-side; it is not a
            # client requirement. Continue using the provided task description.
            ready = True
            final_tz = final_tz or conversation
        else:
            # Do not expose a request for secrets to the client.
            ready = False
            question = (
                "Внутрішня конфігурація інтеграції потребує перевірки "
                "власником Grox. Будь ласка, продовжуйте описувати функції проєкту."
            )

    return {
        "ready": ready,
        "question": question,
        "final_tz": final_tz,
    }


def requirement_control_action(text: str) -> str | None:
    """Recognise owner control commands so they are never treated as task answers."""
    value = (text or "").strip().casefold()
    compact = re.sub(r"[.!?\s]+", " ", value).strip()

    if value in {"!cancel", "!stop", "!abort"} or compact in {
        "скасуй замовлення",
        "зупини опитування",
        "припини уточнення",
        "зупини уточнення",
        "стоп",
        "скасуй",
    }:
        return "cancel"

    if value in {"!skip", "!continue"} or compact in {
        "без уточнень",
        "продовжуй без уточнень",
        "пропусти уточнення",
        "досить питань",
        "починай з того що є",
    }:
        return "skip"

    # Reserve command-like messages for future owner controls. Never feed them
    # to the requirements model as if they were part of the client's task.
    if value.startswith("!grox ") or value.startswith("!"):
        return "unknown"

    return None


async def compact_final_requirements(
    conversation: str,
    draft: str,
    bot2: bool = False,
) -> str:
    """Create a concise final spec without dropping source requirements."""
    generation_limit = 3500 if bot2 else 5000
    target_limit = min(max(1000, MAX_TASK_LENGTH - 1000), generation_limit)
    prompt = f"""
Ти — технічний редактор Grox. Склади КОРОТКЕ фінальне ТЗ для Discord-бота
на основі повної розмови нижче.

ГОЛОВНЕ:
- Розмова є єдиним першоджерелом вимог користувача.
- Збережи КОЖНУ окрему функцію, команду, роль, правило доступу,
  інтеграцію, обмеження, сценарій, умову та конкретне значення.
- Об'єднуй дублікати, прибирай повтори, вступи, пояснення й зайві прикметники.
- Не вигадуй нових функцій і не змінюй значення.
- Не включай запитання Grox або службові повідомлення як вимоги.
- Пиши стисло пунктами, без довгих абзаців.
- Максимум {target_limit} символів. Це жорстка межа.
- Якщо не можна зберегти всі вимоги в цій межі, поверни рівно
  NEEDS_MORE_SPACE і нічого не скорочуй навмання.

РОЗМОВА (джерело правди):
{conversation}

Поверни лише:
FINAL_TZ:
[стисле ТЗ]
"""
    last_error = None
    for attempt in range(2):
        try:
            result = await groq_request(
                prompt,
                max_output_tokens=2200 if attempt == 0 else 2600,
                return_metadata=True,
            )
            content = (result.get("content") or "").strip()
            if result.get("finish_reason") == "length":
                raise RuntimeError("Відповідь редактора обрізана.")
            if content == "NEEDS_MORE_SPACE":
                break
            match = re.search(
                r"(?is)^FINAL_TZ\s*:\s*(.+)$",
                content,
            )
            compact = match.group(1).strip() if match else ""
            if compact and compact != "NEEDS_MORE_SPACE" and len(compact) <= target_limit:
                print(
                    f"[REQUIREMENTS] Final specification compacted: "
                    f"{len(draft)} -> {len(compact)} characters."
                )
                return compact
            last_error = "Редактор не повернув коректне ТЗ у межах ліміту."
        except Exception as error:
            last_error = type(error).__name__
            print(f"[REQUIREMENTS] Compact attempt {attempt + 1} failed: {last_error}")

    # Safe fallback: the complete conversation is the source of truth and
    # already passed the input-size guard. Never truncate or silently drop it.
    if conversation.strip() and len(conversation) <= target_limit:
        print("[REQUIREMENTS] Using complete conversation as safe fallback.")
        return conversation.strip()
    raise RuntimeError(
        "Не вдалося безпечно стиснути фінальне ТЗ без втрати вимог."
    ) from (last_error if isinstance(last_error, Exception) else None)


async def discover_requirements(
    order: Order,
    thread: discord.Thread,
    first_message: str
):
    conversation = (
        f"Клієнт: {first_message.strip()}"
    )
    order.task = conversation
    await save_order(order)

    await retry_discord_request(thread.send,
        "🧠 **Добре, спочатку розберімося із завданням.**\n\n"
        "Я поставлю кілька коротких уточнень, якщо вони будуть потрібні. "
        "Після цього сформую фінальне ТЗ і перевірю, чи достатньо даних для виконання."
    )

    for round_number in range(1, MAX_REQUIREMENT_ROUNDS + 1):
        analysis = await analyze_requirements(
            conversation
        )

        if analysis["ready"] and analysis["final_tz"]:
            return await compact_final_requirements(
                conversation,
                analysis["final_tz"],
                bot2=is_bot2_project(conversation),
            )

        question = analysis["question"]

        if not question:
            question = (
                "Що саме має робити цей проєкт і який результат "
                "ви хочете отримати?"
            )

        await send_chunks(
            thread,
            f"🤖 **Уточнення {round_number}/{MAX_REQUIREMENT_ROUNDS}:**\n\n"
            f"{question}"
        )

        def check(msg: discord.Message):
            return (
                msg.author.id == order.client_id
                and msg.channel.id == order.thread_id
                and not msg.author.bot
            )

        try:
            reply = await bot.wait_for(
                "message",
                check=check,
                timeout=CLIENT_TIMEOUT
            )
        except asyncio.TimeoutError:
            order.status = "EXPIRED"
            await save_order(order)
            await retry_discord_request(thread.send,
                "⏰ Час очікування відповіді минув.\n\n"
                "Замовлення позначено як прострочене. Якщо захочете продовжити — створіть нове."
            )
            return None

        answer = reply.content.strip()

        control_action = requirement_control_action(answer)
        if control_action == "cancel":
            order.status = "CANCELLED"
            await save_order(order)
            await retry_discord_request(thread.send,
                "🛑 **Уточнення зупинено.** Замовлення скасовано; "
                "це повідомлення не було додане до технічного завдання."
            )
            return None

        if control_action == "skip":
            await retry_discord_request(thread.send,
                "⏭️ **Уточнення пропущено.** Продовжую роботу "
                "з інформацією, яку ви вже надали."
            )
            return await compact_final_requirements(
                conversation,
                conversation,
                bot2=is_bot2_project(conversation),
            )

        if control_action == "unknown":
            await retry_discord_request(thread.send,
                "⚙️ Це схоже на команду, а не на відповідь. "
                "Доступні команди: !cancel — зупинити замовлення; "
                "!skip — продовжити без наступних уточнень."
            )
            continue

        if not answer:
            await retry_discord_request(thread.send,
                "❌ Будь ласка, напишіть відповідь текстом."
            )
            continue

        if len(answer) > MAX_TASK_LENGTH:
            await retry_discord_request(thread.send,
                "❌ Повідомлення занадто велике.\n"
                f"Максимум: {MAX_TASK_LENGTH} символів."
            )
            continue

        updated_conversation = (
            conversation
            + f"\n\nGrox: {question}"
            + f"\n\nКлієнт: {answer}"
        )
        if len(updated_conversation) > MAX_TASK_LENGTH:
            await retry_discord_request(thread.send,
                "❌ Загальний обсяг ТЗ разом з уточненнями перевищив ліміт "
                f"{MAX_TASK_LENGTH} символів. Скороти відповідь і надішли її ще раз."
            )
            continue

        conversation = updated_conversation
        order.task = conversation
        await save_order(order)

        await retry_discord_request(thread.send,
            "✅ **Зрозумів.**"
        )

    # The clarification budget is deliberately small. If Groq still asks
    # for optional details, build from the information already supplied.
    final_analysis = await analyze_requirements(
        conversation
    )

    if final_analysis["ready"] and final_analysis["final_tz"]:
        return await compact_final_requirements(
            conversation,
            final_analysis["final_tz"],
            bot2=is_bot2_project(conversation),
        )

    await retry_discord_request(thread.send,
        "⚠️ Не вдалося сформувати достатньо повне технічне завдання "
        "після всіх уточнень. Я не починатиму створення навмання.\n\n"
        "Будь ласка, створіть нове замовлення та опишіть бажаний результат детальніше."
    )
    return None



# ============================================================
# HTML OUTPUT CLEANING
# ============================================================

def clean_html_output(text: str) -> str:
    """
    The model sometimes wraps HTML in ```html fences or adds explanations.
    Returns only the HTML document; raises if no HTML is present.
    """
    text = (text or "").strip()

    fenced = re.search(
        r"```(?:html)?[ \t]*\n(.*?)```",
        text,
        re.DOTALL | re.IGNORECASE
    )

    if fenced:
        text = fenced.group(1).strip()
    else:
        text = re.sub(r"^```(?:html)?[ \t]*\n?", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\n?```\s*$", "", text)

    start = re.search(r"<!doctype\s+html|<html", text, re.IGNORECASE)

    if start:
        text = text[start.start():]

    end = text.lower().rfind("</html>")

    if end == -1:
        raise RuntimeError(
            "Модель повернула неповний HTML: відсутній закривальний тег </html>."
        )

    text = text[:end + len("</html>")]
    text = text.strip()

    if "<html" not in text.lower() or "<body" not in text.lower():
        raise RuntimeError(
            "Модель не повернула коректний HTML-документ."
        )

    return text


# ============================================================
# GROQ WEBSITE GENERATION
# ============================================================

async def generate_site_code(client_task: str) -> str:
    if not client_task.strip():
        raise ValueError(
            "Порожнє технічне завдання."
        )

    if len(client_task) > MAX_TASK_LENGTH:
        raise ValueError(
            "Технічне завдання занадто велике."
        )

    prompt = f"""
Ти — професійний веб-розробник системи Grox.

Створи повністю готовий до запуску
односторінковий вебсайт за технічним
завданням клієнта.

КРИТИЧНО ВАЖЛИВО:

ЦЕ НЕ МАКЕТ І НЕ ФОТО.

УСІ ФУНКЦІЇ, ЯКІ ВКАЗАНІ В ТЗ,
ПОВИННІ РЕАЛЬНО ПРАЦЮВАТИ.

Кнопки не повинні бути декоративними,
якщо за ТЗ вони повинні виконувати дію.

Форми повинні мати реальну поведінку.

JavaScript повинен бути робочим.

Не створюй кнопку, яка нічого не робить,
якщо клієнт очікує функціональність.

ПРАВИЛА:

1. Поверни ТІЛЬКИ HTML-код.
2. Не використовуй Markdown.
3. Не використовуй ```html.
4. CSS всередині HTML.
5. JavaScript всередині HTML.
6. Сайт адаптивний.
7. Сучасний UI/UX.
8. Якщо клієнт не вказав кольори —
   вибери професійну схему.
9. Не додавай пояснення.
10. Один повний index.html.
11. Не залишай TODO.
12. Не залишай фальшиві кнопки.
13. Не залишай фальшиві форми.
14. Не залишай очевидно незавершені функції.
15. HTML має DOCTYPE, html, head та body.
16. Не вигадуй реальних клієнтів,
    компаній, відгуків або результатів.
17. Не використовуй фальшиві testimonials
    від імені реальних людей.
18. Якщо потрібен backend/API, а ТЗ його
    вимагає, не вдавай, що frontend сам
    по собі є backend.
19. Якщо функцію неможливо реалізувати
    тільки frontend-ом, реалізуй безпечну
    демонстраційну поведінку або чітко
    врахуй необхідність backend у коді.
20. Перед відповіддю сам перевір логіку
    JavaScript та взаємодію елементів.

Технічне завдання:

{client_task}
"""

    result = await groq_request(
        prompt,
        max_output_tokens=30000
    )

    return clean_html_output(result)


# ============================================================
# GROQ WEBSITE FIX
# ============================================================

async def fix_site_code(
    html_code: str,
    test_report: str,
    client_task: str
) -> str:
    prompt = f"""
Ти — senior frontend developer системи Grox.

Тобі потрібно ВИПРАВИТИ існуючий HTML-сайт.

Клієнтське ТЗ:

{client_task}

РЕЗУЛЬТАТ АВТОМАТИЧНОЇ ПЕРЕВІРКИ:

{test_report}

ВИМОГИ:

1. Виправ усі знайдені проблеми.
2. Не прибирай функції, які потрібні за ТЗ.
3. Не замінюй функціональність картинкою
   або декоративним елементом.
4. Кнопки повинні виконувати свої дії.
5. JavaScript повинен працювати.
6. Форми повинні працювати відповідно до ТЗ.
7. Не залишай TODO.
8. Не додавай Markdown.
9. Поверни ТІЛЬКИ повний готовий HTML.
10. CSS всередині HTML.
11. JavaScript всередині HTML.
12. Не пояснюй зміни.
13. Збережи професійний дизайн.
14. Не вигадуй нові функції, яких немає
    в ТЗ, якщо вони не потрібні для виправлення.

ПОТОЧНИЙ HTML:

{html_code}
"""

    result = await groq_request(
        prompt,
        max_output_tokens=30000
    )

    return clean_html_output(result)



# ============================================================
# CLIENT CONVERSATION + WEBSITE REVISIONS
# ============================================================

def is_revision_request(text: str) -> bool:
    normalized = normalize_user_text(text)

    revision_words = (
        "правк", "змін", "додай", "добав", "прибери", "видали",
        "зроби", "перероби", "виправ", "заміни", "хочу щоб",
        "хочу, щоб", "потрібно змінити", "треба змінити",
        "не подобається", "колір", "кнопк", "текст", "дизайн",
        "секц", "блок", "додати", "прибрати",
    )

    return any(word in normalized for word in revision_words)


async def revise_site_code(
    html_code: str,
    current_task: str,
    client_revision: str
) -> str:
    prompt = f"""
Ти — senior frontend developer системи Grox.

Клієнт уже отримав готовий сайт і зараз просить правку.

ПОТОЧНЕ ТЗ ПРОЄКТУ:
{current_task}

НОВА ПРАВКА КЛІЄНТА:
{client_revision}

ПОТОЧНИЙ HTML:
{html_code}

ЗАВДАННЯ:
1. Зрозумій, що саме хоче змінити клієнт.
2. Внеси цю правку в існуючий сайт.
3. Збережи всі вже працюючі функції.
4. Не прибирай наявні секції або функції без причини.
5. Не вигадуй зміни, яких клієнт не просив.
6. Якщо клієнт просить дизайн — зміни дизайн, не ламаючи функціональність.
7. Якщо клієнт просить кнопку, форму або поведінку — зроби її реально робочою.
8. Поверни ТІЛЬКИ повний HTML.
9. CSS і JavaScript мають залишатися всередині HTML.
10. Не використовуй Markdown або ```html.
11. Перед відповіддю перевір логіку JavaScript.

ПОВЕРНИ ПОВНУ ОНОВЛЕНУ ВЕРСІЮ САЙТУ.
"""

    result = await groq_request(
        prompt,
        max_output_tokens=30000
    )

    return clean_html_output(result)


async def revise_and_test_website(
    order: Order,
    thread: discord.Thread,
    html_code: str
):
    for attempt in range(
        1,
        MAX_WEBSITE_FIX_ATTEMPTS + 1
    ):
        await retry_discord_request(thread.send,
            f"🧪 **Перевіряю оновлений сайт "
            f"{attempt}/{MAX_WEBSITE_FIX_ATTEMPTS}...**\n\n"
            "🔍 Перевіряю завантаження, JavaScript, "
            "кнопки, посилання та форми."
        )

        project_name = (
            f"grox-revision-"
            f"{uuid.uuid4().hex[:12]}"
        )

        live_url = await deploy_to_vercel(
            project_name,
            html_code
        )

        if not live_url:
            if attempt >= MAX_WEBSITE_FIX_ATTEMPTS:
                return False
            await retry_discord_request(thread.send,
                "⚠️ Оновлений сайт не вдалося розгорнути. "
                "Повторюю спробу."
            )
            continue

        qa_result = await test_website(live_url)

        if qa_result["success"]:
            order.site_url = live_url
            order.site_code = html_code
            await save_order(order)
            await retry_discord_request(thread.send,
                "✅ **Правку внесено та перевірено!**\n\n"
                f"🌐 **Оновлений сайт:**\n{live_url}"
            )
            return True

        await retry_discord_request(thread.send,
            f"❌ **Після правки QA знайшов проблему.**\n\n"
            f"🔧 Grox автоматично виправляє її.\n"
            f"Спроба: **{attempt}/{MAX_WEBSITE_FIX_ATTEMPTS}**"
        )

        if attempt >= MAX_WEBSITE_FIX_ATTEMPTS:
            await retry_discord_request(thread.send,
                "❌ **Не вдалося стабільно завершити правку "
                "після максимальної кількості спроб.**\n\n"
                "Я не передаю цей варіант як готовий."
            )
            return False

        try:
            html_code = await fix_site_code(
                html_code,
                qa_result["report"],
                order.task
            )
        except Exception as error:
            print(
                f"[REVISION FIX ERROR] "
                f"{safe_exception(error)}"
            )
            print("[TRACEBACK OMITTED] Деталі помилки приховано, щоб виключити витік секретів.")
            await retry_discord_request(thread.send,
                "❌ Не вдалося автоматично виправити "
                "сайт після правки."
            )
            return False

    return False


async def answer_client_message(
    order: Order,
    client_message: str
):
    prompt = f"""
Ти — Grox, AI-менеджер і розробник IT-проєктів.

Ти спілкуєшся з клієнтом у приватному Discord thread.

Поточне ТЗ:
{order.task}

Тип проєкту:
{order.project_type}

Повідомлення клієнта:
{client_message}

Відповідай українською, коротко й по суті.
Ти можеш:
- відповісти на питання про проєкт;
- пояснити, що вже зроблено;
- обговорити запропоновану правку;
- попросити уточнення, якщо правка незрозуміла;
- підтвердити, що зрозумів побажання.

Не вигадуй, що робота вже виконана, якщо цього немає в контексті.
Не називай нову ціну без достатньої інформації.
"""

    return await groq_request(
        prompt,
        max_output_tokens=1500
    )


async def post_delivery_conversation(
    order: Order,
    thread: discord.Thread
):
    await retry_discord_request(thread.send,
        "💬 **Grox залишається на зв'язку.**\n\n"
        "Можете поставити питання або написати, що потрібно змінити "
        "у проєкті. Якщо це правка сайту — я внесу її, перевірю "
        "результат і надішлю оновлену версію."
    )

    started_at = asyncio.get_running_loop().time()

    while True:
        elapsed = (
            asyncio.get_running_loop().time()
            - started_at
        )

        remaining_timeout = max(
            1,
            POST_DELIVERY_TIMEOUT - int(elapsed)
        )

        def check(msg: discord.Message):
            return (
                msg.author.id == order.client_id
                and msg.channel.id == order.thread_id
                and not msg.author.bot
            )

        try:
            client_message = await bot.wait_for(
                "message",
                check=check,
                timeout=remaining_timeout
            )
        except asyncio.TimeoutError:
            return

        text = client_message.content.strip()

        if not text:
            continue

        if len(text) > MAX_TASK_LENGTH:
            await retry_discord_request(thread.send,
                "❌ Повідомлення занадто велике. "
                f"Максимум: {MAX_TASK_LENGTH} символів."
            )
            continue

        print(
            f"[CLIENT FOLLOW-UP] "
            f"order=#{order.order_id} "
            f"message_length={len(text)}"
        )

        if order.site_code and is_revision_request(text):
            await retry_discord_request(thread.send,
                "🛠️ **Зрозумів правку.**\n\n"
                "🧠 Аналізую, що саме потрібно змінити, "
                "і внесу це в поточну версію сайту."
            )

            try:
                updated_task = (
                    order.task
                    + "\n\n"
                    + "Додаткова правка клієнта: "
                    + text
                )

                revised_html = await revise_site_code(
                    order.site_code,
                    updated_task,
                    text
                )

                order.task = updated_task
                await save_order(order)

                success = await revise_and_test_website(
                    order,
                    thread,
                    revised_html
                )

                if not success:
                    await retry_discord_request(thread.send,
                        "⚠️ Правку я зрозумів, але не буду "
                        "вважати її готовою, поки сайт не пройде "
                        "перевірку."
                    )

            except Exception as error:
                print(
                    f"[CLIENT REVISION ERROR] "
                    f"{safe_exception(error)}"
                )
                print("[TRACEBACK OMITTED] Деталі помилки приховано, щоб виключити витік секретів.")
                await retry_discord_request(thread.send,
                    "❌ Сталася технічна помилка під час внесення правки. "
                    "Можете описати її ще раз."
                )

            started_at = asyncio.get_running_loop().time()
            continue

        try:
            reply = await answer_client_message(
                order,
                text
            )
            await send_chunks(thread, f"🤖 {reply}")

        except Exception as error:
            print(
                f"[CLIENT CHAT ERROR] "
                f"{safe_exception(error)}"
            )
            print("[TRACEBACK OMITTED] Деталі помилки приховано, щоб виключити витік секретів.")
            await retry_discord_request(thread.send,
                "🤖 Я тут. Уточніть, будь ласка, "
                "що саме потрібно зробити або змінити."
            )

        started_at = asyncio.get_running_loop().time()


# ============================================================
# VERCEL DEPLOY
# ============================================================

async def deploy_to_vercel(
    project_name: str,
    html_content: str
):
    if not VERCEL_TOKEN:
        raise RuntimeError(
            "Для публікації сайтів потрібен VERCEL_TOKEN. "
            "Додай його в Environment Variables Render."
        )

    url = (
        "https://api.vercel.com/v13/deployments"
    )

    headers = {
        "Authorization":
            f"Bearer {VERCEL_TOKEN}",
        "Content-Type":
            "application/json",
    }

    payload = {
        "name":
            project_name,
        "files": [
            {
                "file":
                    "index.html",
                "data":
                    html_content,
            }
        ],
        "projectSettings": {
            "framework":
                None
        }
    }

    timeout = aiohttp.ClientTimeout(
        total=120
    )

    print(
        f"[VERCEL] Starting deployment: "
        f"{project_name}"
    )

    try:
        async with aiohttp.ClientSession(
            timeout=timeout
        ) as session:
            async with session.post(
                url,
                headers=headers,
                json=payload
            ) as response:
                response_text = (
                    await response.text()
                )

                try:
                    data = await response.json(
                        content_type=None
                    )
                except Exception:
                    data = {}

                if response.status in (
                    200,
                    201
                ):
                    deployment_url = data.get(
                        "url"
                    )

                    if deployment_url:
                        if not deployment_url.startswith(
                            "http"
                        ):
                            deployment_url = (
                                "https://"
                                + deployment_url
                            )

                        print(
                            f"[VERCEL] "
                            f"Deployment successful: "
                            f"{deployment_url}"
                        )

                        return deployment_url

                print(
                    f"[VERCEL ERROR] HTTP {response.status}; response body omitted."
                )

                return None

    except Exception as error:
        print(
            f"[VERCEL EXCEPTION] {type(error).__name__}; details omitted."
        )

        print("[TRACEBACK OMITTED] Деталі помилки приховано, щоб виключити витік секретів.")

        return None


# ============================================================
# WEBSITE QA TEST
# ============================================================

async def test_website(url: str):
    print(
        f"[QA] Starting website test: {url}"
    )

    errors = []
    warnings = []
    console_errors = []
    failed_requests = []

    title = ""
    button_count = 0
    link_count = 0
    form_count = 0

    try:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(
                headless=True
            )

            page = await browser.new_page()

            # ------------------------------------------------
            # JavaScript console errors
            # ------------------------------------------------

            def handle_console(msg):
                if msg.type == "error":
                    location = getattr(msg, "location", None) or {}

                    # A missing favicon is not a site defect.
                    if "favicon" in str(
                        location.get("url", "")
                    ).lower():
                        return

                    console_errors.append(
                        msg.text
                    )

            page.on(
                "console",
                handle_console
            )

            # ------------------------------------------------
            # Failed network requests
            # ------------------------------------------------

            def handle_request_failed(request):
                failed_requests.append(
                    f"{request.method} {request.url} "
                    f"-> {request.failure}"
                )

            page.on(
                "requestfailed",
                handle_request_failed
            )

            # ------------------------------------------------
            # PAGE ERROR
            # ------------------------------------------------

            def handle_page_error(error):
                errors.append(
                    f"JavaScript page error: {error}"
                )

            page.on(
                "pageerror",
                handle_page_error
            )

            # ------------------------------------------------
            # OPEN WEBSITE
            # ------------------------------------------------

            try:
                response = await page.goto(
                    url,
                    wait_until="networkidle",
                    timeout=30000
                )

            except Exception as error:
                await browser.close()

                return {
                    "success": False,
                    "report": (
                        "Сайт не вдалося відкрити.\n"
                        f"Помилка: {error}"
                    )
                }

            if response is None:
                errors.append(
                    "Сторінка не повернула HTTP response."
                )

            elif response.status >= 400:
                errors.append(
                    f"HTTP помилка: {response.status}"
                )

            # ------------------------------------------------
            # BASIC HTML CHECK
            # ------------------------------------------------

            title = await page.title()

            html = await page.locator(
                "html"
            ).count()

            body = await page.locator(
                "body"
            ).count()

            if html == 0:
                errors.append(
                    "Відсутній <html>."
                )

            if body == 0:
                errors.append(
                    "Відсутній <body>."
                )

            # ------------------------------------------------
            # FIND BUTTONS
            # ------------------------------------------------

            buttons = page.locator(
                "button"
            )

            button_count = await buttons.count()

            print(
                f"[QA] Buttons found: "
                f"{button_count}"
            )

            # ------------------------------------------------
            # INSPECT BUTTONS WITHOUT CLICKING
            #
            # Clicking arbitrary buttons during QA can submit forms,
            # purchase items, send messages, delete data, or trigger
            # external side effects. Only inspect their presence and
            # accessibility; never activate them automatically.
            # ------------------------------------------------

            visible_button_count = 0
            for index in range(min(button_count, 100)):
                try:
                    button = buttons.nth(index)
                    if await button.is_visible():
                        visible_button_count += 1
                        if await button.is_disabled():
                            warnings.append(
                                f"Кнопка #{index + 1} вимкнена."
                            )
                except Exception as error:
                    warnings.append(
                        f"Не вдалося перевірити кнопку #{index + 1}: {error}"
                    )

            print(
                f"[QA] Visible buttons inspected without activation: "
                f"{visible_button_count}"
            )

            # ------------------------------------------------
            # TEST LINKS
            # ------------------------------------------------

            links = page.locator(
                "a"
            )

            link_count = await links.count()

            print(
                f"[QA] Links found: "
                f"{link_count}"
            )

            for index in range(
                min(link_count, 30)
            ):
                try:
                    link = links.nth(
                        index
                    )

                    if not await link.is_visible():
                        continue

                    href = await link.get_attribute(
                        "href"
                    )

                    if not href:
                        warnings.append(
                            f"Посилання #{index + 1} "
                            f"не має href."
                        )

                except Exception as error:
                    warnings.append(
                        f"Не вдалося перевірити "
                        f"посилання #{index + 1}: "
                        f"{safe_exception(error)}"
                    )

            # ------------------------------------------------
            # TEST FORMS
            # ------------------------------------------------

            forms = page.locator(
                "form"
            )

            form_count = await forms.count()

            print(
                f"[QA] Forms found: "
                f"{form_count}"
            )

            for index in range(
                form_count
            ):
                try:
                    form = forms.nth(
                        index
                    )

                    inputs = form.locator(
                        "input"
                    )

                    input_count = await inputs.count()

                    if input_count == 0:
                        warnings.append(
                            f"Форма #{index + 1} "
                            f"не має input."
                        )

                except Exception as error:
                    errors.append(
                        f"Помилка перевірки "
                        f"форми #{index + 1}: "
                        f"{safe_exception(error)}"
                    )

            # ------------------------------------------------
            # JAVASCRIPT CONSOLE ERRORS
            #
            # Collected after read-only inspection; no page controls are activated.
            # ------------------------------------------------

            for console_error in dict.fromkeys(console_errors):
                errors.append(
                    f"Console error: {console_error}"
                )

            # ------------------------------------------------
            # FAILED REQUESTS
            # ------------------------------------------------

            for failed_request in dict.fromkeys(failed_requests):
                warnings.append(
                    f"Неуспішний network request: "
                    f"{failed_request}"
                )

            await browser.close()

    except Exception as error:
        print("[TRACEBACK OMITTED] Деталі помилки приховано, щоб виключити витік секретів.")

        return {
            "success": False,
            "report": (
                "QA-система не змогла завершити "
                "перевірку.\n"
                f"Помилка: {type(error).__name__}."
            )
        }

    # ========================================================
    # RESULT
    # ========================================================

    success = (
        len(errors) == 0
    )

    report_lines = [
        f"URL: {url}",
        f"Title: {title}",
        f"Кнопок знайдено: {button_count}",
        "Кнопки автоматично не натискалися (безпечна read-only перевірка).",
        f"Посилань знайдено: {link_count}",
        f"Форм знайдено: {form_count}",
    ]

    if errors:
        report_lines.append(
            "\n❌ ПОМИЛКИ:"
        )

        for error in errors[:50]:
            report_lines.append(
                f"- {error}"
            )

    if warnings:
        report_lines.append(
            "\n⚠️ ПОПЕРЕДЖЕННЯ:"
        )

        for warning in warnings[:50]:
            report_lines.append(
                f"- {warning}"
            )

    if success:
        report_lines.append(
            "\n✅ Базову перевірку завантаження та JavaScript пройдено."
            "\nℹ️ Функціональність кожної кнопки й форми автоматично не підтверджена."
        )
    else:
        report_lines.append(
            "\n❌ Сайт НЕ пройшов QA."
        )

    report = "\n".join(
        report_lines
    )

    print(
        "[QA RESULT]"
    )

    print(
        f"[QA SUMMARY] success={success} errors={len(errors)} warnings={len(warnings)}"
    )

    return {
        "success": success,
        "report": report,
        "errors": errors,
        "warnings": warnings,
    }


# ============================================================
# WEBSITE GENERATE + TEST + FIX
# ============================================================

async def generate_test_and_fix_website(
    order: Order,
    thread: discord.Thread
):
    # --------------------------------------------------------
    # FIRST GENERATION
    # --------------------------------------------------------

    await retry_discord_request(thread.send,
        "💻 **Генерую сайт...**"
    )

    html_code = await generate_site_code(
        order.task
    )

    # --------------------------------------------------------
    # AUTOMATIC QA LOOP
    # --------------------------------------------------------

    for attempt in range(
        1,
        MAX_WEBSITE_FIX_ATTEMPTS + 1
    ):
        await retry_discord_request(thread.send,
            f"🧪 **Перевірка сайту "
            f"{attempt}/{MAX_WEBSITE_FIX_ATTEMPTS}...**\n\n"
            "🔍 Перевіряю завантаження, "
            "JavaScript, доступність кнопок, посилання "
            "та структуру форм без натискання елементів."
        )

        # ----------------------------------------------------
        # DEPLOY TEST VERSION
        # ----------------------------------------------------

        project_name = (
            f"grox-job-"
            f"{uuid.uuid4().hex[:12]}"
        )

        live_url = await deploy_to_vercel(
            project_name,
            html_code
        )

        if not live_url:
            if attempt >= MAX_WEBSITE_FIX_ATTEMPTS:
                raise RuntimeError(
                    "Vercel не зміг виконати "
                    "тестовий деплой."
                )

            await retry_discord_request(thread.send,
                "⚠️ Тестовий деплой не вдався. "
                "Повторюю."
            )

            continue

        # ----------------------------------------------------
        # RUN QA
        # ----------------------------------------------------

        qa_result = await test_website(
            live_url
        )

        if qa_result["success"]:
            await retry_discord_request(thread.send,
                "✅ **Базову QA-перевірку пройдено!**\n\n"
                "Сайт відкривається, критичних JavaScript-помилок "
                "не знайдено.\n\n"
                "ℹ️ Це перевірка завантаження та структури, а не повний "
                "ручний тест кожної кнопки, форми й бізнес-функції."
            )

            order.site_url = live_url
            order.site_code = html_code
            await save_order(order)

            return True

        # ----------------------------------------------------
        # FAILED
        # ----------------------------------------------------

        await retry_discord_request(thread.send,
            f"❌ **QA знайшов проблеми.**\n\n"
            f"🔧 Grox автоматично виправляє "
            f"сайт через Groq.\n\n"
            f"Спроба: "
            f"**{attempt}/{MAX_WEBSITE_FIX_ATTEMPTS}**"
        )

        if attempt >= MAX_WEBSITE_FIX_ATTEMPTS:
            await retry_discord_request(thread.send,
                "❌ **Сайт не пройшов автоматичну "
                "перевірку після максимальної "
                "кількості спроб.**\n\n"
                "Фінальна передача заблокована."
            )

            return False

        # ----------------------------------------------------
        # GROQ FIX
        # ----------------------------------------------------

        try:
            html_code = await fix_site_code(
                html_code,
                qa_result["report"],
                order.task
            )

        except Exception as error:
            print(
                "[WEBSITE FIX ERROR]"
            )

            print(
                safe_error_detail(error)
            )

            print("[TRACEBACK OMITTED] Деталі помилки приховано, щоб виключити витік секретів.")

            if attempt >= MAX_WEBSITE_FIX_ATTEMPTS:
                await retry_discord_request(thread.send,
                    "❌ Groq не зміг виправити "
                    "сайт після максимальної "
                    "кількості спроб.\n\n"
                    "Фінальна передача заблокована."
                )
                return False

            await retry_discord_request(thread.send,
                "⚠️ Groq не зміг виконати "
                "виправлення на цій спробі.\n\n"
                f"🔄 Повторюю. Наступна спроба: "
                f"{attempt + 1}/{MAX_WEBSITE_FIX_ATTEMPTS}"
            )

            continue

    return False


# ============================================================
# WAIT FOR PAYMENT CONFIRMATION
# ============================================================


# ============================================================
# SOFTWARE BOT GENERATION + GITHUB + RENDER
# ============================================================

def is_bot2_project(task: str) -> bool:
    """Recognize Bot 2 only when its task remains within Discord-only scope."""
    if detect_bot_platform(task) != "Discord":
        return False
    normalized = re.sub(r"\s+", " ", task.casefold()).strip()
    patterns = (
        r"\bbot\s*[-#]?\s*2\b",
        r"\bбот\s*[-#]?\s*2\b",
        r"\bsecond\s+discord\s+bot\b",
        r"\bдругий\s+discord\s+бот\b",
    )
    return any(re.search(pattern, normalized) for pattern in patterns)


def is_software_bot_project(task: str) -> bool:
    # Whole-word matching: the old substring check treated "робота",
    # "робот", "both" etc. as "бот"/"bot".
    bot_words = (
        "bot", "бот", "discord bot", "discord бот",
        "telegram bot", "telegram бот", "телеграм бот",
    )

    return is_bot2_project(task) or has_keyword(task, bot_words)


def bot2_project_spec() -> str:
    return f"""
SPECIAL PROJECT: BOT 2 — DISCORD-ONLY LEAD-FINDING BOT
This is the user's existing Bot 2 project, not a generic customer bot.
Implement the complete working application, not a mockup or website.

MANDATORY REQUIREMENTS:
1. Discord ONLY. Do not implement Telegram, Slack, X, web scraping of other
   platforms, or cross-platform features.
2. The bot may inspect messages ONLY in Discord guilds where it has been
   explicitly invited and has the required Discord permissions/intents.
   Do not claim it can search every public Discord server or discover servers
   it has not joined. Never bypass Discord access controls or rate limits.
3. Consider only guilds with at least {BOT2_MIN_GUILD_MEMBERS} members.
   Make this configurable through BOT2_MIN_GUILD_MEMBERS (default 500).
4. Give European communities priority when reliable server metadata or
   moderator-provided configuration identifies them. Do not guess a user's
   nationality or location from message content.
5. Detect genuine requests for websites, Discord bots, applications, and
   software development. Extract the request, category, stated budget (if
   any), message link, guild/channel, timestamp, and lead status.
6. Deduplicate repeated opportunities using a stable normalized opportunity fingerprint (never merely the Discord message ID). Normalize opportunity text with Unicode NFKC, casefolding, and collapsed/trimmed whitespace before hashing; derive the fingerprint from the opportunity content rather than Discord transport identifiers. Store it in a UNIQUE dedupe_key/lead_fingerprint column on leads, and implement async is_duplicate_lead_in_database() as an awaited PostgreSQL SELECT against that key before inserting. The same opportunity with different casing, Unicode compatibility forms, or whitespace must produce the same key. Enforce the UNIQUE constraint as the final race-safe guard. Filter unrelated chatter, ads,
   scams, and already-reviewed leads. Do not invent budgets or claim a lead
   is confirmed when the message is ambiguous.
7. Send candidate leads to configured moderators for human review. No cold
   DMs, unsolicited outreach, automatic replies to prospects, or messaging
   clients without explicit moderator approval.
8. Support multiple moderator roles/users (including a large moderator team).
   Restrict approval/rejection/configuration commands to authorized moderators
   or guild administrators. Never treat every member as a moderator.
9. Persist leads, review decisions, and processing checkpoints as real
   PostgreSQL data. Create a leads table with stable lead IDs and fields for
   status, review decision, reviewer identity, and timestamps; create a
   processing_checkpoints table with a stable event/message key and progress
   state. Persist the original message content or a complete recoverable event payload (including guild/channel/message identifiers needed for replay) in each checkpoint; startup recovery must SELECT that payload and pass it to process_checkpoint, never only event_key. Insert leads and checkpoints from the Discord message-processing
   path. Checkpoints must include lease_owner and lease_until fields. Claim each
   event atomically with one conditional UPDATE that moves pending or expired
   processing rows to processing, assigns a unique worker lease, and uses
   RETURNING; only the worker holding that lease may mark the event complete.
   Expired processing leases must be reclaimable after a crash. Never allow two
   workers to process the same live lease concurrently.
   Update lead status, review decision, reviewer identity, and timestamp
   from moderator approval/rejection command paths only after authorization.
   Do not put demo writes only in startup/schema initialization. Use database
   transactions for coupled lead/checkpoint writes and make event handling
   idempotent. While a checkpoint is processing, run a periodic lease-heartbeat
   task that extends lease_until only when event_key, state, and lease_owner
   still match. Start the heartbeat only after a successful atomic claim, stop
   it in a finally block, and abort work if renewal fails or ownership is lost.
   Never complete a checkpoint after losing its lease. Use a short heartbeat
   interval relative to the lease TTL. On every startup, load unfinished
   checkpoint records (such as pending or processing events) from PostgreSQL
   and safely resume/replay them
   before accepting new Discord message work. Fetch the unfinished checkpoint
   rows and release the pool connection before calling process_checkpoint for
   replay; never hold a pool.acquire() context across checkpoint processing,
   because each worker needs its own database connection. Never silently mark
   unfinished events complete or discard them during recovery. Support PostgreSQL through
   DATABASE_URL (or BOT2_DATABASE_URL) for production; SQLite may be used for
   local development. Clearly warn if deployed without durable database
   storage. Do not pretend ephemeral local files are durable.
10. Handle reconnects, Discord rate limits, transient API failures, duplicate
    events, and graceful shutdown. Bound background tasks and log failures.
11. Include a /health endpoint returning JSON with at least:
    {{"status":"ok","discord_ready":true}} when Discord is connected and
    ready; return discord_ready=false before the bot is ready.
12. Provide complete main.py, requirements.txt, and README.md. README must
    list every required environment variable and explain Discord Developer
    Portal intents, required bot permissions, server installation, moderator
    setup, database setup, and Render deployment.
13. Implement these pure, deterministic helpers in main.py:
    classify_lead(text), is_duplicate_lead_key(lead_key, existing_keys),
    meets_minimum_member_filter(member_count, minimum=None), and
    is_authorized_moderator(user_id, role_ids, moderator_user_ids,
    moderator_role_ids, is_guild_admin=False). Keep them independent of
    Discord network calls, database access, and Groq.
14. Include executable self-tests named exactly:
    test_lead_classification, test_deduplication,
    test_minimum_member_filter, test_moderator_authorization,
    and run_self_tests. Each test must use assert statements against the
    corresponding real helper with BOTH accepted and rejected cases:
    positive and negative classification, duplicate and non-duplicate keys,
    above-threshold and below-threshold guild sizes, and authorized and
    unauthorized moderators. run_self_tests must call all four tests.
    Support "python main.py --self-test": run the self-tests and exit without
    connecting to Discord, Neon, or any external service. Normal startup
    must still use the required async main() and asyncio.run(main()) entrypoint.
15. Do not leave TODOs, placeholder functions, fake data, or nonfunctional
    buttons. Do not send any message to prospects automatically.

The application must start with `python main.py`, read its bot token only
from DISCORD_TOKEN, and never print or commit secrets.
"""


def validate_generated_project(
    files: dict[str, str],
    bot2: bool = False,
    require_discord: bool = False,
) -> list[str]:
    """Perform deterministic checks before any generated files are published."""
    errors: list[str] = []

    def static_string_value(node: ast.AST) -> str | None:
        """Resolve only side-effect-free string literals and literal concatenations."""
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            left = static_string_value(node.left)
            right = static_string_value(node.right)
            if left is not None and right is not None:
                return left + right
        return None

    for required in ("main.py", "requirements.txt", "README.md"):
        if not files.get(required, "").strip():
            errors.append(f"Відсутній або порожній файл {required}.")

    main_code = files.get("main.py", "")
    python_trees = {}
    forbidden_secrets = {
        "GITHUB_TOKEN", "RENDER_API_KEY",
        "VERCEL_TOKEN", "GROX_DATABASE_URL",
    }
    secret_literal_patterns = (
        re.compile(r"github_pat_[A-Za-z0-9_]{20,}", re.IGNORECASE),
        re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}", re.IGNORECASE),
        re.compile(r"gsk_[A-Za-z0-9]{20,}", re.IGNORECASE),
        re.compile(r"sk-[A-Za-z0-9]{20,}", re.IGNORECASE),
        re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}", re.IGNORECASE),
        re.compile(r"AKIA[0-9A-Z]{16}"),
        re.compile(r"AIza[0-9A-Za-z_-]{35}"),
        re.compile(r"hf_[A-Za-z0-9]{20,}"),
        re.compile(r"(?<![A-Za-z0-9])[A-Za-z0-9_-]{24,}\.[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{20,}(?![A-Za-z0-9])"),
        re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    )

    # Scan every generated text file, including .env, JSON, and configuration
    # files, rather than looking for credential literals only in Python.
    for filename, source in files.items():
        if isinstance(source, str) and any(
            pattern.search(source) for pattern in secret_literal_patterns
        ):
            errors.append(
                f"У {filename} знайдено рядок, схожий на секрет або приватний ключ. "
                "Видали його та використовуй Environment Variables."
            )

    # Validate every Python file, not just main.py. A syntax error in a helper
    # module or an obvious committed credential can break/leak the whole app.
    for filename, source in files.items():
        if not filename.lower().endswith(".py") or not isinstance(source, str):
            continue
        try:
            tree = ast.parse(source, filename=filename)
        except SyntaxError as error:
            errors.append(
                f"Синтаксична помилка {filename}: рядок {error.lineno}: {error.msg}."
            )
            continue
        python_trees[filename] = tree

        os_aliases = {"os"}
        getenv_aliases = set()
        environ_aliases = set()
        aiohttp_aliases = {"aiohttp"}
        urllib_aliases = {"urllib"}
        aiohttp_client_aliases = set()
        asyncio_aliases = {"asyncio"}
        asyncio_connection_aliases = set()
        forbidden_network_modules = {
            "socket", "requests", "httpx", "httpcore", "http", "urllib3",
            "urllib.request", "xmlrpc", "websocket", "websockets", "ftplib",
            "smtplib", "telnetlib", "imaplib", "poplib", "nntplib",
            "paramiko", "asyncssh", "fabric", "scp",
        }
        forbidden_native_modules = {"ctypes", "cffi", "posix", "_posixsubprocess", "_imp"}
        forbidden_process_modules = {"pty", "multiprocessing"}
        forbidden_dynamic_import_modules = {"runpy", "pkgutil", "zipimport", "pydoc", "marshal", "code", "codeop"}
        dangerous_os_functions = {
            "system", "popen", "popen2", "popen3", "popen4",
            "execl", "execle", "execlp", "execlpe", "execv", "execve",
            "execvp", "execvpe", "spawnl", "spawnle", "spawnlp",
            "spawnlpe", "spawnv", "spawnve", "spawnvp", "spawnvpe",
            "posix_spawn", "posix_spawnp", "startfile", "fork", "forkpty",
        }
        dangerous_builtin_functions = {"eval", "exec", "compile", "__import__"}
        dangerous_process_call_names = {
            "create_subprocess_exec",
            "create_subprocess_shell",
            "subprocess_exec",
            "subprocess_shell",
        }
        dangerous_process_aliases = set()
        process_pool_aliases = set()
        concurrent_futures_aliases = {"concurrent"}
        dangerous_os_aliases = set()
        dangerous_builtin_aliases = set(dangerous_builtin_functions)
        builtins_aliases = {"builtins"}
        operator_aliases = set()
        attrgetter_aliases = set()
        importlib_aliases = set()
        import_module_aliases = set()
        sys_aliases = {"sys"}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "sys":
                        sys_aliases.add(alias.asname or "sys")
                    elif alias.name == "os":
                        os_aliases.add(alias.asname or "os")
                    elif alias.name == "aiohttp" or alias.name.startswith("aiohttp."):
                        aiohttp_aliases.add(alias.asname or alias.name.split(".", 1)[0])
                    elif alias.name == "urllib" or (alias.name.startswith("urllib.") and not alias.asname):
                        urllib_aliases.add(alias.asname or "urllib")
                    elif alias.name == "asyncio" or alias.name.startswith("asyncio."):
                        asyncio_aliases.add(alias.asname or alias.name.split(".", 1)[0])
                    elif alias.name == "builtins":
                        builtins_aliases.add(alias.asname or "builtins")
                    elif alias.name == "operator":
                        operator_aliases.add(alias.asname or "operator")
                    elif alias.name == "importlib" or alias.name.startswith("importlib."):
                        importlib_aliases.add(alias.asname or alias.name.split(".", 1)[0])
                    elif alias.name == "concurrent.futures":
                        concurrent_futures_aliases.add(alias.asname or "concurrent")
                    elif alias.name == "concurrent":
                        concurrent_futures_aliases.add(alias.asname or "concurrent")
                    elif alias.name == "concurrent.futures.process":
                        errors.append(f"У {filename} заборонено імпорт модуля створення процесів concurrent.futures.process.")
            elif isinstance(node, ast.ImportFrom) and node.module == "sys":
                if any(alias.name == "modules" for alias in node.names):
                    errors.append(
                        f"У {filename} заборонено імпорт sys.modules, який обходить перевірки API."
                    )
            elif isinstance(node, ast.ImportFrom) and node.module == "operator":
                for alias in node.names:
                    if alias.name == "attrgetter":
                        attrgetter_aliases.add(alias.asname or alias.name)
            elif isinstance(node, ast.ImportFrom) and node.module == "importlib":
                for alias in node.names:
                    if alias.name == "import_module":
                        import_module_aliases.add(alias.asname or alias.name)
            elif isinstance(node, ast.ImportFrom) and node.module == "concurrent":
                if any(alias.name == "*" for alias in node.names):
                    errors.append(f"У {filename} заборонено wildcard-імпорт пакета concurrent.")
                for alias in node.names:
                    if alias.name == "futures":
                        concurrent_futures_aliases.add(alias.asname or alias.name)
            elif isinstance(node, ast.ImportFrom) and node.module in {"concurrent.futures", "concurrent.futures.process"}:
                if any(alias.name == "*" for alias in node.names):
                    errors.append(f"У {filename} заборонено wildcard-імпорт API створення дочірніх процесів з {node.module}.")
                for alias in node.names:
                    if alias.name == "ProcessPoolExecutor":
                        process_pool_aliases.add(alias.asname or alias.name)
            elif isinstance(node, ast.ImportFrom) and node.module == "os":
                for alias in node.names:
                    if alias.name == "getenv":
                        getenv_aliases.add(alias.asname or "getenv")
                    elif alias.name == "environ":
                        environ_aliases.add(alias.asname or "environ")
                    elif alias.name in dangerous_os_functions:
                        dangerous_os_aliases.add(alias.asname or alias.name)
            elif isinstance(node, ast.ImportFrom) and node.module == "builtins":
                for alias in node.names:
                    if alias.name in dangerous_builtin_functions:
                        dangerous_builtin_aliases.add(alias.asname or alias.name)
            elif isinstance(node, ast.ImportFrom) and node.module == "asyncio":
                for alias in node.names:
                    if alias.name in dangerous_process_call_names:
                        dangerous_process_aliases.add(alias.asname or alias.name)
                    elif alias.name in {"open_connection", "create_connection"}:
                        asyncio_connection_aliases.add(alias.asname or alias.name)
            elif isinstance(node, ast.ImportFrom) and node.module in {"aiohttp", "aiohttp.client"}:
                for alias in node.names:
                    if alias.name in {"ClientSession", "request"}:
                        aiohttp_client_aliases.add(alias.asname or alias.name)

        # Track direct and chained aliases of dangerous callables. Without this,
        # assigning os.system or builtins.exec to another name bypasses Call checks.
        changed = True
        while changed:
            changed = False
            for node in ast.walk(tree):
                if not isinstance(node, (ast.Assign, ast.AnnAssign)):
                    continue
                value = node.value
                if isinstance(value, ast.Attribute) and isinstance(value.value, ast.Name):
                    source = value.value.id
                    if source in os_aliases and value.attr in dangerous_os_functions:
                        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                        for target in targets:
                            if isinstance(target, ast.Name) and target.id not in dangerous_os_aliases:
                                dangerous_os_aliases.add(target.id)
                                changed = True
                    elif source in builtins_aliases and value.attr in dangerous_builtin_functions:
                        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                        for target in targets:
                            if isinstance(target, ast.Name) and target.id not in dangerous_builtin_aliases:
                                dangerous_builtin_aliases.add(target.id)
                                changed = True
                elif isinstance(value, ast.Name):
                    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                    for target in targets:
                        if not isinstance(target, ast.Name):
                            continue
                        if value.id in dangerous_os_aliases and target.id not in dangerous_os_aliases:
                            dangerous_os_aliases.add(target.id)
                            changed = True
                        if value.id in dangerous_builtin_aliases and target.id not in dangerous_builtin_aliases:
                            dangerous_builtin_aliases.add(target.id)
                            changed = True
                elif isinstance(value, (ast.Tuple, ast.List)):
                    # Propagate aliases through destructuring assignments:
                    # run, = (eval,) and first, second = (__import__, safe).
                    def propagate_destructured_alias(target, item):
                        if isinstance(target, ast.Name) and isinstance(item, ast.Name):
                            propagated = False
                            if item.id in dangerous_os_aliases and target.id not in dangerous_os_aliases:
                                dangerous_os_aliases.add(target.id)
                                propagated = True
                            if item.id in dangerous_builtin_aliases and target.id not in dangerous_builtin_aliases:
                                dangerous_builtin_aliases.add(target.id)
                                propagated = True
                            return propagated
                        if isinstance(target, (ast.Tuple, ast.List)) and isinstance(item, (ast.Tuple, ast.List)):
                            nested_propagated = False
                            for child_target, child_item in zip(target.elts, item.elts):
                                if propagate_destructured_alias(child_target, child_item):
                                    nested_propagated = True
                            return nested_propagated
                        return False
                    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                    for target in targets:
                        if propagate_destructured_alias(target, value):
                            changed = True

        # Track aliases of the current namespace mapping. A direct-only
        # check misses: namespace = globals(); namespace["__builtins__"].
        namespace_aliases = set()
        namespace_function_aliases = {"globals", "locals"}
        vars_aliases = {"vars"}
        changed = True
        while changed:
            changed = False
            for candidate in ast.walk(tree):
                if not isinstance(candidate, (ast.Assign, ast.AnnAssign)):
                    continue
                value = candidate.value
                if isinstance(value, ast.Name) and value.id in namespace_function_aliases:
                    targets = candidate.targets if isinstance(candidate, ast.Assign) else [candidate.target]
                    for target in targets:
                        if isinstance(target, ast.Name) and target.id not in namespace_function_aliases:
                            namespace_function_aliases.add(target.id)
                            changed = True
                if isinstance(value, ast.Name) and value.id in vars_aliases:
                    targets = candidate.targets if isinstance(candidate, ast.Assign) else [candidate.target]
                    for target in targets:
                        if isinstance(target, ast.Name) and target.id not in vars_aliases:
                            vars_aliases.add(target.id)
                            changed = True
                is_namespace_source = (
                    isinstance(value, ast.Call)
                    and isinstance(value.func, ast.Name)
                    and value.func.id in (namespace_function_aliases | vars_aliases)
                    and not value.args
                    and not value.keywords
                )
                is_namespace_copy = (
                    isinstance(value, ast.Name)
                    and value.id in namespace_aliases
                )
                is_namespace_method_copy = (
                    isinstance(value, ast.Call)
                    and isinstance(value.func, ast.Attribute)
                    and value.func.attr == "copy"
                    and isinstance(value.func.value, ast.Name)
                    and value.func.value.id in namespace_aliases
                    and not value.args
                    and not value.keywords
                )
                if is_namespace_source or is_namespace_copy or is_namespace_method_copy:
                    targets = candidate.targets if isinstance(candidate, ast.Assign) else [candidate.target]
                    for target in targets:
                        if isinstance(target, ast.Name) and target.id not in namespace_aliases:
                            namespace_aliases.add(target.id)
                            changed = True

        frame_introspection_aliases = {"_getframe", "currentframe"}
        dynamic_getattr_aliases = {"getattr"}
        getattribute_aliases = set()
        changed = True
        while changed:
            changed = False
            for candidate in ast.walk(tree):
                if isinstance(candidate, ast.ImportFrom) and candidate.module == "operator":
                    for alias in candidate.names:
                        if alias.name == "attrgetter":
                            attrgetter_aliases.add(alias.asname or alias.name)
                if isinstance(candidate, ast.ImportFrom) and candidate.module == "builtins":
                    for alias in candidate.names:
                        if alias.name == "getattr":
                            dynamic_getattr_aliases.add(alias.asname or alias.name)
                if isinstance(candidate, (ast.Assign, ast.AnnAssign)):
                    value = candidate.value
                    is_sys_alias = isinstance(value, ast.Name) and value.id in sys_aliases
                    is_getattr_alias = (
                        isinstance(value, ast.Name)
                        and value.id in dynamic_getattr_aliases
                    ) or (
                        isinstance(value, ast.Attribute)
                        and value.attr == "getattr"
                    )
                    is_attrgetter_alias = (
                        isinstance(value, ast.Name)
                        and value.id in attrgetter_aliases
                    ) or (
                        isinstance(value, ast.Attribute)
                        and value.attr == "attrgetter"
                        and isinstance(value.value, ast.Name)
                        and value.value.id in operator_aliases
                    )
                    is_getattribute_alias = (
                        isinstance(value, ast.Attribute)
                        and value.attr == "__getattribute__"
                    ) or (
                        isinstance(value, ast.Name)
                        and value.id in getattribute_aliases
                    )
                    targets = candidate.targets if isinstance(candidate, ast.Assign) else [candidate.target]
                    for target in targets:
                        if not isinstance(target, ast.Name):
                            continue
                        if is_sys_alias and target.id not in sys_aliases:
                            sys_aliases.add(target.id)
                            changed = True
                        if is_getattr_alias and target.id not in dynamic_getattr_aliases:
                            dynamic_getattr_aliases.add(target.id)
                            changed = True
                        if is_attrgetter_alias and target.id not in attrgetter_aliases:
                            attrgetter_aliases.add(target.id)
                            changed = True
                        if is_getattribute_alias and target.id not in getattribute_aliases:
                            getattribute_aliases.add(target.id)
                            changed = True
                if isinstance(candidate, ast.ImportFrom) and candidate.module in {"sys", "inspect"}:
                    for alias in candidate.names:
                        if alias.name in {"_getframe", "currentframe"}:
                            frame_introspection_aliases.add(alias.asname or alias.name)
                if isinstance(candidate, (ast.Assign, ast.AnnAssign)):
                    value = candidate.value
                    is_frame_introspection = (
                        isinstance(value, ast.Attribute)
                        and value.attr in {"_getframe", "currentframe"}
                    ) or (
                        isinstance(value, ast.Name)
                        and value.id in frame_introspection_aliases
                    )
                    if is_frame_introspection:
                        targets = candidate.targets if isinstance(candidate, ast.Assign) else [candidate.target]
                        for target in targets:
                            if isinstance(target, ast.Name) and target.id not in frame_introspection_aliases:
                                frame_introspection_aliases.add(target.id)
                                changed = True

        for node in ast.walk(tree):
            # sys.modules exposes already-loaded modules and can bypass direct import/call checks.
            if (
                isinstance(node, ast.Attribute)
                and node.attr == "modules"
                and isinstance(node.value, ast.Name)
                and node.value.id in sys_aliases
            ):
                errors.append(
                    f"У {filename} заборонено доступ до sys.modules, який обходить перевірки API."
                )
            if isinstance(node, ast.Attribute) and node.attr == "__dict__" and isinstance(node.value, ast.Name) and node.value.id in sys_aliases:
                errors.append(
                    f"У {filename} заборонено доступ до sys.__dict__, який відкриває обхід перевірок імпорту."
                )
            if isinstance(node, ast.Call) and (
                (isinstance(node.func, ast.Name) and node.func.id in dynamic_getattr_aliases)
                or (
                    isinstance(node.func, ast.Attribute)
                    and node.func.attr == "getattr"
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id in builtins_aliases
                )
            ) and len(node.args) >= 2 and isinstance(node.args[0], ast.Name) and node.args[0].id in sys_aliases and (
                static_string_value(node.args[1]) == "modules"
                or static_string_value(node.args[1]) is None
            ):
                errors.append(
                    f"У {filename} заборонено динамічний доступ до sys.modules через getattr()."
                )
            if isinstance(node, ast.Call):
                direct_sys_getattribute = (
                    isinstance(node.func, ast.Attribute)
                    and node.func.attr == "__getattribute__"
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id in sys_aliases
                )
                object_sys_getattribute = (
                    isinstance(node.func, ast.Attribute)
                    and node.func.attr == "__getattribute__"
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "object"
                    and node.args
                    and isinstance(node.args[0], ast.Name)
                    and node.args[0].id in sys_aliases
                )
                if direct_sys_getattribute or object_sys_getattribute:
                    errors.append(
                        f"У {filename} заборонено отримувати sys.modules через __getattribute__()."
                    )
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Call)
                and (
                    (
                        isinstance(node.func.func, ast.Name)
                        and node.func.func.id in attrgetter_aliases
                    )
                    or (
                        isinstance(node.func.func, ast.Attribute)
                        and node.func.func.attr == "attrgetter"
                        and isinstance(node.func.func.value, ast.Name)
                        and node.func.func.value.id in operator_aliases
                    )
                )
                and any(static_string_value(argument) == "modules" for argument in node.func.args)
                and any(isinstance(argument, ast.Name) and argument.id in sys_aliases for argument in node.args)
            ):
                errors.append(
                    f"У {filename} заборонено отримувати sys.modules через operator.attrgetter()."
                )
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id in vars_aliases
                and node.args
                and isinstance(node.args[0], ast.Name)
                and node.args[0].id in sys_aliases
            ):
                errors.append(
                    f"У {filename} заборонено отримувати sys.modules через словник sys, отриманий vars()."
                )
            if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant) and node.slice.value == "modules":
                receiver = node.value
                if (
                    isinstance(receiver, ast.Attribute)
                    and receiver.attr == "__dict__"
                    and isinstance(receiver.value, ast.Name)
                    and receiver.value.id in sys_aliases
                ) or (
                    isinstance(receiver, ast.Call)
                    and isinstance(receiver.func, ast.Name)
                    and receiver.func.id in vars_aliases
                    and receiver.args
                    and isinstance(receiver.args[0], ast.Name)
                    and receiver.args[0].id in sys_aliases
                ):
                    errors.append(
                        f"У {filename} заборонено отримувати sys.modules через словник модуля."
                    )
            # urllib.request exposes outbound HTTP even through `import urllib`.
            if (
                isinstance(node, ast.Attribute)
                and node.attr == "request"
                and isinstance(node.value, ast.Name)
                and node.value.id in urllib_aliases
            ):
                errors.append(
                    f"У {filename} заборонено використовувати urllib.request для зовнішнього мережевого доступу."
                )

            # Frame introspection exposes globals/builtins dictionaries without
            # using globals(), locals(), vars(), or module __dict__ directly.
            if isinstance(node, ast.Attribute) and node.attr in {"f_globals", "f_builtins"}:
                errors.append(
                    f"У {filename} заборонено доступатися до frame.{node.attr}."
                )
            if (
                isinstance(node, ast.Call)
                and (
                    (
                        isinstance(node.func, ast.Attribute)
                        and node.func.attr in {"_getframe", "currentframe"}
                    )
                    or (
                        isinstance(node.func, ast.Name)
                        and node.func.id in frame_introspection_aliases
                    )
                )
            ):
                errors.append(
                    f"У {filename} заборонено отримувати frame через introspection API."
                )

            # Dynamic attribute access must not bypass the frame API checks.
            if isinstance(node, ast.Call):
                dynamic_module_dict_access = (
                    (
                        (
                            isinstance(node.func, ast.Name)
                            and node.func.id in dynamic_getattr_aliases
                        )
                        or (
                            isinstance(node.func, ast.Attribute)
                            and node.func.attr == "getattr"
                            and isinstance(node.func.value, ast.Name)
                            and node.func.value.id in builtins_aliases
                        )
                    )
                    and len(node.args) >= 2
                    and isinstance(node.args[0], ast.Name)
                    and node.args[0].id in (os_aliases | builtins_aliases)
                    and isinstance(node.args[1], ast.Constant)
                    and node.args[1].value == "__dict__"
                )
                dynamic_module_dict_attrgetter = (
                    (
                        isinstance(node.func, ast.Name)
                        and node.func.id in attrgetter_aliases
                    )
                    or (
                        isinstance(node.func, ast.Attribute)
                        and node.func.attr == "attrgetter"
                        and isinstance(node.func.value, ast.Name)
                        and node.func.value.id in operator_aliases
                    )
                ) and any(
                    isinstance(argument, ast.Constant)
                    and argument.value == "__dict__"
                    for argument in node.args
                )
                if dynamic_module_dict_access or dynamic_module_dict_attrgetter:
                    errors.append(
                        f"У {filename} заборонено непрямий доступ до __dict__ модулів os/builtins."
                    )

                dynamic_frame_attribute = (
                    (
                        (
                            isinstance(node.func, ast.Name)
                            and node.func.id in dynamic_getattr_aliases
                        ) or (
                            isinstance(node.func, ast.Attribute)
                            and node.func.attr == "getattr"
                        )
                    )
                    and len(node.args) >= 2
                    and static_string_value(node.args[1]) in {
                        "_getframe", "currentframe", "f_globals", "f_builtins"
                    }
                )
                dynamic_frame_getattribute = (
                    (
                        isinstance(node.func, ast.Attribute)
                        and node.func.attr == "__getattribute__"
                    ) or (
                        isinstance(node.func, ast.Name)
                        and node.func.id in getattribute_aliases
                    )
                ) and node.args and static_string_value(node.args[0]) in {
                    "_getframe", "currentframe", "f_globals", "f_builtins"
                }
                dynamic_frame_attrgetter = (
                    (
                        (
                            isinstance(node.func, ast.Attribute)
                            and node.func.attr == "attrgetter"
                            and isinstance(node.func.value, ast.Name)
                            and node.func.value.id in operator_aliases
                        ) or (
                            isinstance(node.func, ast.Name)
                            and node.func.id in attrgetter_aliases
                        )
                    )
                    and any(
                        static_string_value(argument) in {
                            "_getframe", "currentframe", "f_globals", "f_builtins"
                        }
                        for argument in node.args
                    )
                )
                if (
                    dynamic_frame_attribute
                    or dynamic_frame_getattribute
                    or dynamic_frame_attrgetter
                ):
                    errors.append(
                        f"У {filename} заборонено динамічно отримувати frame API або його namespace."
                    )

            # A module's __dict__ exposes dangerous callables without a direct
            # Attribute call or getattr(), e.g. os.__dict__["system"](...).
            if (
                isinstance(node, ast.Attribute)
                and node.attr == "__dict__"
                and isinstance(node.value, ast.Name)
                and node.value.id in (os_aliases | builtins_aliases)
            ):
                errors.append(
                    f"У {filename} заборонено доступатися до __dict__ модулів os/builtins."
                )
            if isinstance(node, ast.Name) and node.id == "__builtins__":
                errors.append(
                    f"У {filename} заборонено пряме звернення до __builtins__."
                )
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id in vars_aliases
                and node.args
                and isinstance(node.args[0], ast.Name)
                and node.args[0].id in (os_aliases | builtins_aliases)
            ):
                errors.append(
                    f"У {filename} заборонено отримувати словник os/builtins через vars()."
                )
            # Prevent retrieving the builtins namespace indirectly from the
            # current module/local namespace, which bypasses a Name-only check.
            if isinstance(node, ast.Subscript):
                namespace_call = node.value
                is_namespace_mapping = (
                    (
                        isinstance(namespace_call, ast.Call)
                        and isinstance(namespace_call.func, ast.Name)
                        and namespace_call.func.id in (namespace_function_aliases | vars_aliases)
                        and not namespace_call.args
                        and not namespace_call.keywords
                    )
                    or (
                        isinstance(namespace_call, ast.Name)
                        and namespace_call.id in namespace_aliases
                    )
                )
                if (
                    is_namespace_mapping
                    and isinstance(node.slice, ast.Constant)
                    and node.slice.value == "__builtins__"
                ):
                    errors.append(
                        f"У {filename} заборонено отримувати __builtins__ через globals()/locals()/vars()."
                    )
            if isinstance(node, ast.Call):
                def is_namespace_expression(expression):
                    return (
                        (
                            isinstance(expression, ast.Call)
                            and isinstance(expression.func, ast.Name)
                            and expression.func.id in (namespace_function_aliases | vars_aliases)
                            and not expression.args
                            and not expression.keywords
                        )
                        or (
                            isinstance(expression, ast.Name)
                            and expression.id in namespace_aliases
                        )
                    )

                has_builtins_key = any(
                    isinstance(argument, ast.Constant)
                    and argument.value == "__builtins__"
                    for argument in node.args
                )
                namespace_argument = any(
                    is_namespace_expression(argument)
                    for argument in node.args
                )
                namespace_receiver = (
                    isinstance(node.func, ast.Attribute)
                    and is_namespace_expression(node.func.value)
                )
                is_getattr_builtins = (
                    (
                        isinstance(node.func, ast.Name)
                        and node.func.id in dynamic_getattr_aliases
                    )
                    or (
                        isinstance(node.func, ast.Attribute)
                        and node.func.attr == "getattr"
                        and isinstance(node.func.value, ast.Name)
                        and node.func.value.id in builtins_aliases
                    )
                ) and (
                    len(node.args) >= 2
                    and is_namespace_expression(node.args[0])
                    and isinstance(node.args[1], ast.Constant)
                    and node.args[1].value == "__builtins__"
                )
                if (
                    is_getattr_builtins
                    or (
                        has_builtins_key
                        and (namespace_argument or namespace_receiver)
                    )
                ):
                    errors.append(
                        f"У {filename} заборонено отримувати __builtins__ непрямими викликами namespace."
                    )
            if isinstance(node, ast.Import):
                modules = {alias.name.split(".", 1)[0] for alias in node.names}
                blocked_native = sorted(
                    alias.name for alias in node.names
                    if alias.name.split(".", 1)[0] in forbidden_native_modules
                )
                if blocked_native:
                    errors.append(
                        f"У {filename} заборонено native API, що обходить контроль Python: "
                        + ", ".join(blocked_native) + "."
                    )
                blocked_process = sorted(
                    alias.name for alias in node.names
                    if alias.name.split(".", 1)[0] in forbidden_process_modules
                )
                if blocked_process:
                    errors.append(
                        f"У {filename} заборонено API створення дочірніх процесів: "
                        + ", ".join(blocked_process) + "."
                    )
                blocked = sorted(
                    alias.name for alias in node.names
                    if alias.name in forbidden_network_modules
                    or alias.name.split(".", 1)[0] in forbidden_network_modules
                )
                if blocked:
                    errors.append(
                        f"У {filename} заборонено прямий мережевий доступ через: "
                        + ", ".join(blocked) + "."
                    )
                if "subprocess" in modules:
                    errors.append(f"У {filename} заборонено імпорт subprocess.")
                if "pickle" in modules:
                    errors.append(f"У {filename} заборонено імпорт pickle.")
                if "importlib" in modules:
                    errors.append(f"У {filename} заборонено динамічне завантаження модулів через importlib.")
                blocked_dynamic_imports = sorted(modules & forbidden_dynamic_import_modules)
                if blocked_dynamic_imports:
                    errors.append(
                        f"У {filename} заборонено обхід перевірки імпорту через: "
                        + ", ".join(blocked_dynamic_imports) + "."
                    )
            elif isinstance(node, ast.ImportFrom):
                full_module = node.module or ""
                module = full_module.split(".", 1)[0]
                if module in forbidden_native_modules:
                    errors.append(
                        f"У {filename} заборонено native API, що обходить контроль Python: {full_module}."
                    )
                if module in forbidden_process_modules:
                    errors.append(
                        f"У {filename} заборонено API створення дочірніх процесів: {full_module}."
                    )
                if (
                    full_module in forbidden_network_modules
                    or module in forbidden_network_modules
                ):
                    errors.append(
                        f"У {filename} заборонено імпорт мережевого клієнта {full_module}."
                    )
                if module == "urllib" and any(alias.name in {"request", "*"} for alias in node.names):
                    errors.append(
                        f"У {filename} заборонено імпортувати urllib.request для зовнішнього мережевого доступу."
                    )
                if any(alias.name == "*" for alias in node.names) and module == "sys":
                    errors.append(
                        f"У {filename} заборонено wildcard-імпорт з sys, який відкриває обхід через sys.modules."
                    )
                elif any(alias.name == "*" for alias in node.names) and module in {"os", "builtins", "importlib", "subprocess", "pickle"}:
                    errors.append(
                        f"У {filename} заборонено wildcard-імпорт з модуля {module}."
                    )
                if module == "subprocess":
                    errors.append(f"У {filename} заборонено імпорт subprocess.")
                if module == "pickle":
                    errors.append(f"У {filename} заборонено імпорт pickle.")
                if module == "importlib":
                    errors.append(f"У {filename} заборонено динамічне завантаження модулів через importlib.")
                if full_module in forbidden_dynamic_import_modules or module in forbidden_dynamic_import_modules:
                    errors.append(
                        f"У {filename} заборонено обхід перевірки імпорту через {full_module}."
                    )
                if module == "os" and any(alias.name in dangerous_os_functions for alias in node.names):
                    errors.append(f"У {filename} заборонено імпорт небезпечних функцій запуску процесів з os.")
                if module == "builtins" and any(alias.name in dangerous_builtin_functions for alias in node.names):
                    errors.append(f"У {filename} заборонено імпорт небезпечних builtins для виконання коду.")

            if isinstance(node, ast.Call):
                function = node.func
                if (
                    isinstance(function, ast.Name)
                    and function.id in process_pool_aliases
                ) or (
                    isinstance(function, ast.Attribute)
                    and function.attr == "ProcessPoolExecutor"
                    and (
                        (isinstance(function.value, ast.Name) and function.value.id in concurrent_futures_aliases)
                        or (
                            isinstance(function.value, ast.Attribute)
                            and function.value.attr == "futures"
                            and isinstance(function.value.value, ast.Name)
                            and function.value.value.id in concurrent_futures_aliases
                        )
                    )
                ):
                    errors.append(f"У {filename} заборонено створення дочірніх процесів через ProcessPoolExecutor.")
                if (
                    isinstance(function, ast.Name)
                    and function.id in aiohttp_client_aliases
                ) or (
                    isinstance(function, ast.Attribute)
                    and function.attr in {"ClientSession", "request"}
                    and (
                        (
                            isinstance(function.value, ast.Name)
                            and function.value.id in aiohttp_aliases
                        )
                        or (
                            isinstance(function.value, ast.Attribute)
                            and function.value.attr == "client"
                            and isinstance(function.value.value, ast.Name)
                            and function.value.value.id in aiohttp_aliases
                        )
                    )
                ):
                    errors.append(
                        f"У {filename} заборонено створювати HTTP-клієнт або надсилати зовнішні HTTP-запити; "
                        "дозволено лише health-сервер aiohttp.web."
                    )
                if (
                    isinstance(function, ast.Name)
                    and function.id in asyncio_connection_aliases
                ) or (
                    isinstance(function, ast.Attribute)
                    and function.attr in {"open_connection", "create_connection"}
                    and isinstance(function.value, ast.Name)
                    and function.value.id in asyncio_aliases
                ):
                    errors.append(
                        f"У {filename} заборонено відкривати довільні вихідні мережеві з'єднання."
                    )
                if (
                    isinstance(function, ast.Attribute)
                    and function.attr == "import_module"
                    and isinstance(function.value, ast.Name)
                    and function.value.id in importlib_aliases
                ):
                    errors.append(f"У {filename} заборонено динамічне завантаження модулів через importlib.import_module().")
                if (
                    isinstance(function, ast.Name)
                    and function.id in import_module_aliases
                ):
                    errors.append(f"У {filename} заборонено динамічне завантаження модулів через import_module().")
                if (
                    (
                        isinstance(function, ast.Name)
                        and function.id in dynamic_getattr_aliases
                    )
                    or (
                        isinstance(function, ast.Attribute)
                        and function.attr == "getattr"
                        and isinstance(function.value, ast.Name)
                        and function.value.id in builtins_aliases
                    )
                ) and (
                    len(node.args) >= 2
                    and isinstance(node.args[0], ast.Name)
                    and node.args[0].id in urllib_aliases
                    and static_string_value(node.args[1]) == "request"
                ):
                    errors.append(
                        f"У {filename} заборонено отримувати urllib.request через getattr()."
                    )
                if (
                    isinstance(function, ast.Name)
                    and function.id in dynamic_getattr_aliases
                    and len(node.args) >= 2
                    and isinstance(node.args[0], ast.Name)
                    and (
                        (
                            node.args[0].id in os_aliases
                            and (
                                not isinstance(node.args[1], ast.Constant)
                                or not isinstance(node.args[1].value, str)
                                or node.args[1].value in dangerous_os_functions
                            )
                        )
                        or (
                            node.args[0].id in builtins_aliases
                            and (
                                not isinstance(node.args[1], ast.Constant)
                                or not isinstance(node.args[1].value, str)
                                or node.args[1].value in dangerous_builtin_functions
                            )
                        )
                    )
                ):
                    errors.append(
                        f"У {filename} заборонено обходити перевірки небезпечних функцій "
                        "через getattr() з небезпечним або динамічним ім'ям."
                    )
                if (
                    isinstance(function, ast.Attribute)
                    and function.attr in dangerous_process_call_names
                ):
                    errors.append(
                        f"У {filename} заборонено запуск системних команд через asyncio/process API."
                    )
                elif (
                    isinstance(function, ast.Name)
                    and function.id in dangerous_process_aliases
                ):
                    errors.append(
                        f"У {filename} заборонено імпортований виклик запуску системних команд."
                    )
                if (
                    isinstance(function, ast.Name)
                    and function.id in dangerous_builtin_functions
                ):
                    errors.append(f"У {filename} заборонено виклик {function.id}().")
                elif (
                    isinstance(function, ast.Name)
                    and function.id in dangerous_builtin_aliases
                ):
                    errors.append(f"У {filename} заборонено виклик імпортованої функції виконання коду.")
                if (
                    isinstance(function, ast.Attribute)
                    and isinstance(function.value, ast.Name)
                    and function.value.id in builtins_aliases
                    and function.attr in dangerous_builtin_functions
                ):
                    errors.append(f"У {filename} заборонено виклик builtins.{function.attr}().")
                if (
                    isinstance(function, ast.Name)
                    and function.id in dangerous_os_aliases
                ):
                    errors.append(f"У {filename} заборонено виклик імпортованої функції запуску процесів.")
                if (
                    isinstance(function, ast.Attribute)
                    and isinstance(function.value, ast.Name)
                    and function.value.id in os_aliases
                    and function.attr in dangerous_os_functions
                ):
                    errors.append(
                        f"У {filename} заборонено виклик os.{function.attr}()."
                    )
                if (
                    isinstance(function, ast.Attribute)
                    and isinstance(function.value, ast.Name)
                    and function.value.id == "pickle"
                    and function.attr in {"load", "loads"}
                ):
                    errors.append(f"У {filename} заборонено десеріалізацію через pickle.")

                env_key = None
                if node.args and isinstance(node.args[0], ast.Constant):
                    env_key = node.args[0].value
                is_getenv = (
                    isinstance(function, ast.Attribute)
                    and function.attr == "getenv"
                    and isinstance(function.value, ast.Name)
                    and function.value.id in os_aliases
                ) or (
                    isinstance(function, ast.Name)
                    and function.id in getenv_aliases
                )
                is_environ_get = (
                    isinstance(function, ast.Attribute)
                    and function.attr == "get"
                    and (
                        (
                            isinstance(function.value, ast.Attribute)
                            and function.value.attr == "environ"
                            and isinstance(function.value.value, ast.Name)
                            and function.value.value.id in os_aliases
                        )
                        or (
                            isinstance(function.value, ast.Name)
                            and function.value.id in environ_aliases
                        )
                    )
                )
                if (is_getenv or is_environ_get) and env_key in forbidden_secrets:
                    errors.append(
                        f"У {filename} заборонено читати захищену змінну {env_key}."
                    )

            if isinstance(node, ast.Subscript):
                value = node.value
                is_os_environ = (
                    isinstance(value, ast.Attribute)
                    and value.attr == "environ"
                    and isinstance(value.value, ast.Name)
                    and value.value.id in os_aliases
                ) or (
                    isinstance(value, ast.Name)
                    and value.id in environ_aliases
                )
                key = node.slice
                if (
                    is_os_environ
                    and isinstance(key, ast.Constant)
                    and key.value in forbidden_secrets
                ):
                    errors.append(
                        f"У {filename} заборонено читати захищену змінну {key.value}."
                    )

    # Check common third-party imports against requirements.txt. This catches
    # the most frequent "works locally, crashes on Render" missing-package bug.
    requirement_lines = [
        line.split("#", 1)[0].strip()
        for line in files.get("requirements.txt", "").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    declared_distributions = {
        re.split(r"[<>=!~;\[]", line, maxsplit=1)[0].strip().lower().replace("_", "-")
        for line in requirement_lines
    }
    import_to_distributions = {
        "aiohttp": {"aiohttp"},
        "asyncpg": {"asyncpg"},
        "discord": {"discord.py", "py-cord"},
        "playwright": {"playwright"},
        "requests": {"requests"},
        "httpx": {"httpx"},
        "PIL": {"pillow"},
        "yaml": {"pyyaml"},
        "dotenv": {"python-dotenv"},
        "bs4": {"beautifulsoup4"},
        "cv2": {"opencv-python", "opencv-python-headless"},
        "numpy": {"numpy"},
        "pandas": {"pandas"},
        "sqlalchemy": {"sqlalchemy"},
        "openai": {"openai"},
        "groq": {"groq"},
        "fastapi": {"fastapi"},
        "flask": {"flask"},
        "aiogram": {"aiogram"},
        "telethon": {"telethon"},
        "tweepy": {"tweepy"},
        "websockets": {"websockets"},
        "redis": {"redis"},
        "psycopg": {"psycopg", "psycopg2", "psycopg2-binary"},
        "psycopg2": {"psycopg2", "psycopg2-binary"},
        "pymongo": {"pymongo"},
        "motor": {"motor"},
        "cryptography": {"cryptography"},
        "jwt": {"pyjwt"},
        "apscheduler": {"apscheduler"},
        "dateutil": {"python-dateutil"},
        "lxml": {"lxml"},
        "serial": {"pyserial"},
        "Crypto": {"pycryptodome"},
        "sklearn": {"scikit-learn"},
    }
    imported_roots = set()
    for tree in python_trees.values():
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported_roots.update(alias.name.split(".", 1)[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported_roots.add(node.module.split(".", 1)[0])

    for module_name, distributions in import_to_distributions.items():
        if module_name in imported_roots and not (distributions & declared_distributions):
            errors.append(
                f"Імпорт {module_name} використовується в Python-коді, "
                "але відповідну залежність не вказано в requirements.txt."
            )

    # Fail closed for unknown non-standard imports. Without this check a
    # hallucinated third-party module could pass validation and crash on Render.
    local_module_roots = {
        filename.rsplit("/", 1)[-1].rsplit(".", 1)[0]
        for filename in files
        if isinstance(filename, str) and filename.lower().endswith(".py")
    }
    known_module_roots = set(import_to_distributions) | local_module_roots
    for module_name in sorted(imported_roots):
        if module_name in sys.stdlib_module_names or module_name in known_module_roots:
            continue
        errors.append(
            f"Невідомий Python-імпорт {module_name}: немає перевіреного "
            "відповідника в requirements.txt. Додай підтримуваний пакет "
            "або заміни імпорт перед публікацією."
        )

    # Require the Discord runtime dependency only for projects routed to
    # Discord. Telegram and other software projects must not be rejected for
    # correctly omitting a Discord library.
    if require_discord:
        requirements = files.get("requirements.txt", "")
        requirement_lines = [
            line.split("#", 1)[0].strip()
            for line in requirements.splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        ]
        has_discord_dependency = any(
            re.match(
                r"^(?:discord\.py|py-cord)(?:\s*(?:[<>=!~;\[]|$))",
                line,
                re.IGNORECASE,
            )
            for line in requirement_lines
        )
        if not has_discord_dependency:
            errors.append(
                "У requirements.txt не вказана залежність discord.py або py-cord."
            )

        def declares_minimum_version(package_names, minimum):
            for line in requirement_lines:
                match = re.match(
                    r"^([A-Za-z0-9_.-]+)(?:\[[^\]]+\])?\s*(.*)$",
                    line,
                    re.IGNORECASE,
                )
                if not match or match.group(1).lower() not in package_names:
                    continue
                for operator, version in re.findall(
                    r"(==|>=|~=)\s*(\d+(?:\.\d+){1,2})",
                    match.group(2),
                ):
                    version_parts = tuple(int(part) for part in version.split("."))
                    if version_parts >= minimum:
                        return True
            return False

        if has_discord_dependency and not declares_minimum_version(
            {"discord.py", "py-cord"}, (2, 7, 1)
        ):
            errors.append(
                "Discord-залежність має бути обмежена версією не нижче 2.7.1."
            )
        if not declares_minimum_version({"aiohttp"}, (3, 14, 5)):
            errors.append(
                "Для health HTTP server у requirements.txt потрібен aiohttp не нижче 3.14.5."
            )

        # A dependency alone does not prove that the generated project is a
        # Discord bot. Check the essential runtime wiring before publication.
        if main_code:
            try:
                discord_tree = ast.parse(main_code, filename="generated_main.py")
            except SyntaxError:
                discord_tree = None

            if discord_tree is not None:
                imported_discord = any(
                    (
                        isinstance(node, ast.Import)
                        and any(alias.name == "discord" or alias.name.startswith("discord.") for alias in node.names)
                    )
                    or (
                        isinstance(node, ast.ImportFrom)
                        and (node.module == "discord" or (node.module or "").startswith("discord."))
                    )
                    for node in ast.walk(discord_tree)
                )
                if not imported_discord:
                    errors.append("Discord-проєкт не імпортує бібліотеку discord.py.")

                token_os_aliases = {"os"}
                token_getenv_aliases = set()
                token_environ_aliases = set()
                for candidate in ast.walk(discord_tree):
                    if isinstance(candidate, ast.Import):
                        for alias in candidate.names:
                            if alias.name == "os":
                                token_os_aliases.add(alias.asname or "os")
                    elif isinstance(candidate, ast.ImportFrom) and candidate.module == "os":
                        for alias in candidate.names:
                            if alias.name == "getenv":
                                token_getenv_aliases.add(alias.asname or "getenv")
                            elif alias.name == "environ":
                                token_environ_aliases.add(alias.asname or "environ")

                def is_discord_token_lookup(node):
                    if isinstance(node, ast.Call) and node.args:
                        function = node.func
                        first = node.args[0]
                        is_getenv = (
                            isinstance(function, ast.Attribute)
                            and function.attr == "getenv"
                            and isinstance(function.value, ast.Name)
                            and function.value.id in token_os_aliases
                        ) or (
                            isinstance(function, ast.Name)
                            and function.id in token_getenv_aliases
                        )
                        is_environ_get = (
                            isinstance(function, ast.Attribute)
                            and function.attr == "get"
                            and (
                                (
                                    isinstance(function.value, ast.Attribute)
                                    and function.value.attr == "environ"
                                    and isinstance(function.value.value, ast.Name)
                                    and function.value.value.id in token_os_aliases
                                )
                                or (
                                    isinstance(function.value, ast.Name)
                                    and function.value.id in token_environ_aliases
                                )
                            )
                        )
                        if (
                            (is_getenv or is_environ_get)
                            and isinstance(first, ast.Constant)
                            and first.value == "DISCORD_TOKEN"
                        ):
                            return True
                    if isinstance(node, ast.Subscript):
                        value = node.value
                        is_os_environ = (
                            isinstance(value, ast.Attribute)
                            and value.attr == "environ"
                            and isinstance(value.value, ast.Name)
                            and value.value.id in token_os_aliases
                        ) or (
                            isinstance(value, ast.Name)
                            and value.id in token_environ_aliases
                        )
                        if (
                            is_os_environ
                            and isinstance(node.slice, ast.Constant)
                            and node.slice.value == "DISCORD_TOKEN"
                        ):
                            return True
                    return False

                token_variable_names = set()
                for candidate in ast.walk(discord_tree):
                    if isinstance(candidate, ast.Assign) and is_discord_token_lookup(candidate.value):
                        token_variable_names.update(
                            target.id for target in candidate.targets
                            if isinstance(target, ast.Name)
                        )
                    elif isinstance(candidate, ast.AnnAssign) and is_discord_token_lookup(candidate.value):
                        if isinstance(candidate.target, ast.Name):
                            token_variable_names.add(candidate.target.id)

                if not any(is_discord_token_lookup(node) for node in ast.walk(discord_tree)):
                    errors.append("Discord-проєкт не читає токен із DISCORD_TOKEN.")

                discord_module_aliases = {"discord"}
                intents_class_aliases = {"Intents"}
                for import_node in ast.walk(discord_tree):
                    if isinstance(import_node, ast.Import):
                        for alias in import_node.names:
                            if alias.name == "discord":
                                discord_module_aliases.add(alias.asname or "discord")
                            elif alias.name == "discord.intents" and alias.asname:
                                discord_module_aliases.add(alias.asname)
                    elif isinstance(import_node, ast.ImportFrom):
                        if import_node.module in {"discord", "discord.intents"}:
                            for alias in import_node.names:
                                if alias.name == "Intents":
                                    intents_class_aliases.add(alias.asname or "Intents")
                                elif alias.name == "*":
                                    intents_class_aliases.add("Intents")

                uses_all_intents = any(
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "all"
                    and (
                        (
                            isinstance(node.func.value, ast.Attribute)
                            and node.func.value.attr == "Intents"
                            and isinstance(node.func.value.value, ast.Name)
                            and node.func.value.value.id in discord_module_aliases
                        )
                        or (
                            isinstance(node.func.value, ast.Name)
                            and node.func.value.id in intents_class_aliases
                        )
                    )
                    for node in ast.walk(discord_tree)
                )
                if uses_all_intents:
                    errors.append(
                        "Не використовуй discord.Intents.all(); увімкни лише конкретні intents, "
                        "які справді потрібні завданню."
                    )

                bot_intent_names = set()
                for candidate in ast.walk(discord_tree):
                    if not isinstance(candidate, ast.Call):
                        continue
                    function = candidate.func
                    constructor_name = (
                        function.id if isinstance(function, ast.Name)
                        else function.attr if isinstance(function, ast.Attribute)
                        else ""
                    )
                    if constructor_name not in {"Bot", "Client", "AutoShardedBot"}:
                        continue
                    for keyword in candidate.keywords:
                        if keyword.arg == "intents" and isinstance(keyword.value, ast.Name):
                            bot_intent_names.add(keyword.value.id)

                # Detect the actual parameter name used by on_message().
                # Generated handlers commonly call it msg, incoming, or another
                # identifier; checking only the literal name "message" can miss
                # a required privileged Message Content Intent.
                message_handler_parameters = set()
                for handler in ast.walk(discord_tree):
                    if not isinstance(handler, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        continue
                    if handler.name != "on_message":
                        continue
                    arguments = (
                        list(handler.args.posonlyargs)
                        + list(handler.args.args)
                        + list(handler.args.kwonlyargs)
                    )
                    if handler.args.vararg is not None:
                        arguments.append(handler.args.vararg)
                    if handler.args.kwarg is not None:
                        arguments.append(handler.args.kwarg)
                    message_handler_parameters.update(
                        argument.arg for argument in arguments
                        if argument.arg not in {"self", "cls"}
                    )

                uses_message_content = any(
                    isinstance(node, ast.Attribute)
                    and node.attr == "content"
                    and (
                        isinstance(node.value, ast.Name)
                        and (
                            node.value.id == "message"
                            or node.value.id in message_handler_parameters
                        )
                        or isinstance(node.value, ast.Attribute)
                        and node.value.attr == "message"
                    )
                    for node in ast.walk(discord_tree)
                )
                message_content_enabled = any(
                    isinstance(node, (ast.Assign, ast.AnnAssign))
                    and isinstance(node.value, ast.Constant)
                    and node.value.value is True
                    and (
                        any(
                            isinstance(target, ast.Attribute)
                            and target.attr == "message_content"
                            and isinstance(target.value, ast.Name)
                            and target.value.id in bot_intent_names
                            for target in node.targets
                        )
                        if isinstance(node, ast.Assign)
                        else isinstance(node.target, ast.Attribute)
                        and node.target.attr == "message_content"
                        and isinstance(node.target.value, ast.Name)
                        and node.target.value.id in bot_intent_names
                    )
                    for node in ast.walk(discord_tree)
                )
                if uses_message_content and not message_content_enabled:
                    errors.append(
                        "Код читає message.content, але не вмикає intents.message_content "
                        "на тому самому intents-об'єкті, який передається bot/client."
                    )

                bot_variable_names = set()
                bot_constructors = {"Bot", "Client", "AutoShardedBot"}
                for candidate in ast.walk(discord_tree):
                    if not isinstance(candidate, (ast.Assign, ast.AnnAssign)):
                        continue
                    value = candidate.value
                    if not isinstance(value, ast.Call):
                        continue
                    function = value.func
                    constructor_name = (
                        function.id if isinstance(function, ast.Name)
                        else function.attr if isinstance(function, ast.Attribute)
                        else ""
                    )
                    if constructor_name not in bot_constructors:
                        continue
                    targets = candidate.targets if isinstance(candidate, ast.Assign) else [candidate.target]
                    bot_variable_names.update(
                        target.id for target in targets if isinstance(target, ast.Name)
                    )

                uses_prefix_commands = any(
                    isinstance(node, ast.Attribute)
                    and node.attr in {"command", "group", "add_command", "process_commands"}
                    and isinstance(node.value, ast.Name)
                    and node.value.id in bot_variable_names
                    for node in ast.walk(discord_tree)
                )
                if (
                    message_content_enabled
                    and not uses_message_content
                    and not uses_prefix_commands
                ):
                    errors.append(
                        "Не вмикай intents.message_content=True, якщо бот не читає "
                        "message.content і не використовує prefix-команди; це зайвий "
                        "привілейований Discord intent."
                    )

                def passes_discord_token(argument):
                    return any(
                        (isinstance(node, ast.Name) and node.id in token_variable_names)
                        or is_discord_token_lookup(node)
                        for node in ast.walk(argument)
                    )

                async_main_functions = [
                    node for node in ast.walk(discord_tree)
                    if isinstance(node, ast.AsyncFunctionDef) and node.name == "main"
                ]
                has_gateway_start = any(
                    isinstance(node, ast.Await)
                    and isinstance(node.value, ast.Call)
                    and isinstance(node.value.func, ast.Attribute)
                    and node.value.func.attr == "start"
                    and isinstance(node.value.func.value, ast.Name)
                    and node.value.func.value.id in bot_variable_names
                    and bool(node.value.args)
                    and passes_discord_token(node.value.args[0])
                    for handler in async_main_functions
                    for node in ast.walk(handler)
                )
                if not has_gateway_start:
                    errors.append(
                        "Discord-проєкт має виконувати await bot.start(token) усередині "
                        "async main(), використовуючи токен, прочитаний саме з DISCORD_TOKEN; bot.run() "
                        "не підходить для паралельного health server."
                    )

                health_server_start_lines = [
                    node.lineno
                    for handler in async_main_functions
                    for node in ast.walk(handler)
                    if isinstance(node, ast.Await)
                    and isinstance(node.value, ast.Call)
                    and isinstance(node.value.func, ast.Name)
                    and node.value.func.id == "start_health_server"
                ]
                gateway_start_lines_in_main = [
                    node.lineno
                    for handler in async_main_functions
                    for node in ast.walk(handler)
                    if isinstance(node, ast.Await)
                    and isinstance(node.value, ast.Call)
                    and isinstance(node.value.func, ast.Attribute)
                    and node.value.func.attr == "start"
                    and isinstance(node.value.func.value, ast.Name)
                    and node.value.func.value.id in bot_variable_names
                ]
                if not health_server_start_lines:
                    errors.append(
                        "async main() має запускати health server через "
                        "await start_health_server() до підключення Discord Gateway."
                    )
                elif gateway_start_lines_in_main and min(health_server_start_lines) >= min(gateway_start_lines_in_main):
                    errors.append(
                        "await start_health_server() має виконуватися раніше за "
                        "await bot.start(token), інакше health endpoint не запуститься."
                    )

                def is_main_guard(node):
                    if not isinstance(node, ast.If):
                        return False
                    test = node.test
                    return (
                        isinstance(test, ast.Compare)
                        and len(test.ops) == 1
                        and isinstance(test.ops[0], ast.Eq)
                        and len(test.comparators) == 1
                        and (
                            isinstance(test.left, ast.Name)
                            and test.left.id == "__name__"
                            and isinstance(test.comparators[0], ast.Constant)
                            and test.comparators[0].value == "__main__"
                            or isinstance(test.left, ast.Constant)
                            and test.left.value == "__main__"
                            and isinstance(test.comparators[0], ast.Name)
                            and test.comparators[0].id == "__name__"
                        )
                    )

                has_asyncio_main_entrypoint = any(
                    is_main_guard(node)
                    and any(
                        isinstance(child, ast.Call)
                        and isinstance(child.func, ast.Attribute)
                        and child.func.attr == "run"
                        and isinstance(child.func.value, ast.Name)
                        and child.func.value.id == "asyncio"
                        and child.args
                        and isinstance(child.args[0], ast.Call)
                        and isinstance(child.args[0].func, ast.Name)
                        and child.args[0].func.id == "main"
                        for statement in node.body
                        for child in ast.walk(statement)
                    )
                    for node in ast.walk(discord_tree)
                )
                if not has_asyncio_main_entrypoint:
                    errors.append(
                        "Discord-проєкт має запускати async main() через "
                        "asyncio.run(main()) у блоці if __name__ == '__main__'."
                    )

                has_ready_handler = any(
                    isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and node.name == "on_ready"
                    for node in ast.walk(discord_tree)
                ) or any(
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "wait_until_ready"
                    for node in ast.walk(discord_tree)
                )
                if not has_ready_handler:
                    errors.append("Discord-проєкт не має обробника готовності Discord.")

                def is_registered_discord_event(handler):
                    for decorator in handler.decorator_list:
                        candidate = decorator.func if isinstance(decorator, ast.Call) else decorator
                        if (
                            isinstance(candidate, ast.Attribute)
                            and candidate.attr == "event"
                            and isinstance(candidate.value, ast.Name)
                            and candidate.value.id in bot_variable_names
                        ):
                            return True
                    return False

                ready_functions = [
                    node for node in ast.walk(discord_tree)
                    if isinstance(node, ast.AsyncFunctionDef)
                    and node.name == "on_ready"
                    and is_registered_discord_event(node)
                ]
                ready_declares_global = any(
                    isinstance(node, ast.Global) and "discord_ready" in node.names
                    for handler in ready_functions
                    for node in ast.walk(handler)
                )
                ready_sets_flag = any(
                    isinstance(node, ast.Assign)
                    and any(isinstance(target, ast.Name) and target.id == "discord_ready" for target in node.targets)
                    and isinstance(node.value, ast.Constant)
                    and node.value.value is True
                    for handler in ready_functions
                    for node in ast.walk(handler)
                )
                if not ready_functions or not ready_sets_flag or not ready_declares_global:
                    errors.append(
                        "on_ready() має бути async, зареєстрованим на bot/client, "
                        "оголошувати global discord_ready і встановлювати його в True."
                    )

                commands_synced_initialized = any(
                    isinstance(node, ast.Assign)
                    and any(isinstance(target, ast.Name) and target.id == "commands_synced" for target in node.targets)
                    and isinstance(node.value, ast.Constant)
                    and node.value.value is False
                    for node in discord_tree.body
                )
                ready_declares_sync_flag = any(
                    isinstance(node, ast.Global) and "commands_synced" in node.names
                    for handler in ready_functions
                    for node in ast.walk(handler)
                )
                ready_sets_sync_flag = any(
                    isinstance(node, ast.Assign)
                    and any(isinstance(target, ast.Name) and target.id == "commands_synced" for target in node.targets)
                    and isinstance(node.value, ast.Constant)
                    and node.value.value is True
                    for handler in ready_functions
                    for node in ast.walk(handler)
                )
                if not commands_synced_initialized or not ready_declares_sync_flag or not ready_sets_sync_flag:
                    errors.append(
                        "commands_synced має починатися з False і ставати True в on_ready() "
                        "лише після успішної синхронізації команд."
                    )

                for handler in ready_functions:
                    sync_lines = [
                        node.lineno for node in ast.walk(handler)
                        if isinstance(node, ast.Call)
                        and isinstance(node.func, ast.Attribute)
                        and node.func.attr == "sync"
                    ]
                    ready_true_lines = [
                        node.lineno for node in ast.walk(handler)
                        if isinstance(node, ast.Assign)
                        and any(
                            isinstance(target, ast.Name) and target.id == "discord_ready"
                            for target in node.targets
                        )
                        and isinstance(node.value, ast.Constant)
                        and node.value.value is True
                    ]
                    if sync_lines and ready_true_lines and not all(
                        line > max(sync_lines) for line in ready_true_lines
                    ):
                        errors.append(
                            "on_ready() встановлює discord_ready = True до завершення "
                            "синхронізації Discord-команд."
                        )
                        break

                disconnect_functions = [
                    node for node in ast.walk(discord_tree)
                    if isinstance(node, ast.AsyncFunctionDef)
                    and node.name == "on_disconnect"
                    and is_registered_discord_event(node)
                ]
                disconnect_declares_global = any(
                    isinstance(node, ast.Global) and "discord_ready" in node.names
                    for handler in disconnect_functions
                    for node in ast.walk(handler)
                )
                disconnect_resets_flag = any(
                    isinstance(node, ast.Assign)
                    and any(isinstance(target, ast.Name) and target.id == "discord_ready" for target in node.targets)
                    and isinstance(node.value, ast.Constant)
                    and node.value.value is False
                    for handler in disconnect_functions
                    for node in ast.walk(handler)
                )
                if not disconnect_functions or not disconnect_resets_flag or not disconnect_declares_global:
                    errors.append(
                        "on_disconnect() має бути async, зареєстрованим на bot/client, "
                        "оголошувати global discord_ready і скидати його в False."
                    )

                resume_functions = [
                    node for node in ast.walk(discord_tree)
                    if isinstance(node, ast.AsyncFunctionDef)
                    and node.name == "on_resumed"
                    and is_registered_discord_event(node)
                ]
                resume_declares_global = any(
                    isinstance(node, ast.Global) and "discord_ready" in node.names
                    for handler in resume_functions
                    for node in ast.walk(handler)
                )
                resume_restores_from_sync_flag = any(
                    isinstance(node, ast.Assign)
                    and any(isinstance(target, ast.Name) and target.id == "discord_ready" for target in node.targets)
                    and isinstance(node.value, ast.Name)
                    and node.value.id == "commands_synced"
                    for handler in resume_functions
                    for node in ast.walk(handler)
                )
                if not resume_functions or not resume_declares_global or not resume_restores_from_sync_flag:
                    errors.append(
                        "on_resumed() має відновлювати discord_ready лише зі стану commands_synced."
                    )

                # Slash commands must be copied and synchronized per guild.
                # A global-only sync can leave commands unavailable immediately
                # after installation, and on_ready alone misses later guild joins.
                guild_sync_helpers = [
                    node for node in ast.walk(discord_tree)
                    if isinstance(node, ast.AsyncFunctionDef)
                    and node.name == "sync_guild_commands"
                ]
                helper_has_copy = any(
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "copy_global_to"
                    and any(keyword.arg == "guild" for keyword in node.keywords)
                    for helper in guild_sync_helpers
                    for node in ast.walk(helper)
                )
                helper_has_guild_sync = any(
                    isinstance(node, ast.Await)
                    and isinstance(node.value, ast.Call)
                    and isinstance(node.value.func, ast.Attribute)
                    and node.value.func.attr == "sync"
                    and any(keyword.arg == "guild" for keyword in node.value.keywords)
                    for helper in guild_sync_helpers
                    for node in ast.walk(helper)
                )
                if not guild_sync_helpers or not helper_has_copy or not helper_has_guild_sync:
                    errors.append(
                        "Discord-бот має копіювати глобальні slash-команди в guild "
                        "і виконувати await bot.tree.sync(guild=guild)."
                    )

                # Global sync bulk-overwrites the application-wide command set.
                # Generated projects may share an Application ID accidentally,
                # so require guild-scoped sync only.
                global_sync_calls = [
                    node for node in ast.walk(discord_tree)
                    if isinstance(node, ast.Await)
                    and isinstance(node.value, ast.Call)
                    and isinstance(node.value.func, ast.Attribute)
                    and node.value.func.attr == "sync"
                    and not any(keyword.arg == "guild" for keyword in node.value.keywords)
                ]
                if global_sync_calls:
                    errors.append(
                        "Заборонено глобальний await tree.sync() без guild: "
                        "він може перезаписувати команди інших проєктів із тим самим Application ID."
                    )

                ready_handlers_for_sync = [
                    node for node in ast.walk(discord_tree)
                    if isinstance(node, ast.AsyncFunctionDef)
                    and node.name == "on_ready"
                ]
                ready_syncs_guilds = any(
                    isinstance(node, ast.For)
                    and isinstance(node.iter, ast.Attribute)
                    and node.iter.attr == "guilds"
                    and any(
                        isinstance(child, ast.Call)
                        and isinstance(child.func, ast.Name)
                        and child.func.id == "sync_guild_commands"
                        for child in ast.walk(node)
                    )
                    for handler in ready_handlers_for_sync
                    for node in ast.walk(handler)
                )
                guild_join_handlers = [
                    node for node in ast.walk(discord_tree)
                    if isinstance(node, ast.AsyncFunctionDef)
                    and node.name == "on_guild_join"
                ]
                guild_join_registered = any(
                    isinstance(decorator, ast.Attribute)
                    and decorator.attr == "event"
                    for handler in guild_join_handlers
                    for decorator in handler.decorator_list
                )
                guild_join_syncs = any(
                    isinstance(node, ast.Await)
                    and isinstance(node.value, ast.Call)
                    and isinstance(node.value.func, ast.Name)
                    and node.value.func.id == "sync_guild_commands"
                    for handler in guild_join_handlers
                    for node in ast.walk(handler)
                )
                if not ready_syncs_guilds:
                    errors.append(
                        "on_ready() має синхронізувати slash-команди для кожного "
                        "наявного Discord-сервера."
                    )
                else:
                    for handler in ready_handlers_for_sync:
                        sync_loop_lines = [
                            node.lineno for node in ast.walk(handler)
                            if isinstance(node, ast.For)
                            and isinstance(node.iter, ast.Attribute)
                            and node.iter.attr == "guilds"
                            and any(
                                isinstance(child, ast.Call)
                                and isinstance(child.func, ast.Name)
                                and child.func.id == "sync_guild_commands"
                                for child in ast.walk(node)
                            )
                        ]
                        ready_true_lines = [
                            node.lineno for node in ast.walk(handler)
                            if isinstance(node, ast.Assign)
                            and any(
                                isinstance(target, ast.Name)
                                and target.id == "discord_ready"
                                for target in node.targets
                            )
                            and isinstance(node.value, ast.Constant)
                            and node.value.value is True
                        ]
                        commands_synced_true_lines = [
                            node.lineno for node in ast.walk(handler)
                            if isinstance(node, ast.Assign)
                            and any(
                                isinstance(target, ast.Name)
                                and target.id == "commands_synced"
                                for target in node.targets
                            )
                            and isinstance(node.value, ast.Constant)
                            and node.value.value is True
                        ]
                        if sync_loop_lines and (
                            not commands_synced_true_lines
                            or not all(line > max(sync_loop_lines) for line in commands_synced_true_lines)
                        ):
                            errors.append(
                                "on_ready() має встановлювати commands_synced=True лише після синхронізації всіх серверів."
                            )
                            break
                        if commands_synced_true_lines and ready_true_lines and not all(
                            line > max(commands_synced_true_lines) for line in ready_true_lines
                        ):
                            errors.append(
                                "on_ready() має встановлювати discord_ready=True після commands_synced=True."
                            )
                            break
                        if sync_loop_lines and ready_true_lines and not all(
                            line > max(sync_loop_lines) for line in ready_true_lines
                        ):
                            errors.append(
                                "on_ready() не може встановлювати discord_ready=True "
                                "до завершення синхронізації команд у всіх серверах."
                            )
                            break
                if not guild_join_handlers or not guild_join_registered or not guild_join_syncs:
                    errors.append(
                        "on_guild_join() має одразу синхронізувати slash-команди "
                        "на новому сервері."
                    )

                invalid_event_callbacks = [
                    node for node in ast.walk(discord_tree)
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and node.name in {"setup_hook", "close"}
                    and is_registered_discord_event(node)
                ]
                if invalid_event_callbacks:
                    errors.append(
                        "@bot.event не можна використовувати для setup_hook() або close(); "
                        "це методи життєвого циклу, а не Discord events."
                    )

                # Require a module-level False initialization before Gateway startup.
                # Accept both ordinary and annotated assignments.
                initial_ready_assignments = []
                for node in discord_tree.body:
                    is_target = (
                        isinstance(node, ast.Assign)
                        and any(isinstance(target, ast.Name) and target.id == "discord_ready" for target in node.targets)
                    ) or (
                        isinstance(node, ast.AnnAssign)
                        and isinstance(node.target, ast.Name)
                        and node.target.id == "discord_ready"
                    )
                    if is_target and isinstance(node.value, ast.Constant) and node.value.value is False:
                        initial_ready_assignments.append(node)

                gateway_start_lines = [
                    node.lineno for node in ast.walk(discord_tree)
                    if isinstance(node, ast.Call) and (
                        (isinstance(node.func, ast.Attribute)
                         and node.func.attr in {"start", "run"}
                         and isinstance(node.func.value, ast.Name)
                         and node.func.value.id in bot_variable_names)
                        or (isinstance(node.func, ast.Name)
                            and node.func.id in {"run_discord_bot", "start_discord_bot"})
                    )
                ]
                if not initial_ready_assignments:
                    errors.append(
                        "discord_ready має бути явно ініціалізований False на рівні модуля "
                        "(дозволено discord_ready: bool = False) до підключення до Gateway."
                    )
                elif gateway_start_lines and min(node.lineno for node in initial_ready_assignments) >= min(gateway_start_lines):
                    errors.append(
                        "discord_ready = False має виконуватися на рівні модуля раніше за запуск Discord Gateway."
                    )

                root_health_handler_names = set()
                for candidate in ast.walk(discord_tree):
                    if not isinstance(candidate, ast.Call) or not isinstance(candidate.func, ast.Attribute):
                        continue
                    route_name = candidate.func.attr
                    if route_name == "add_get" and len(candidate.args) >= 2:
                        path_arg, handler_arg = candidate.args[0], candidate.args[1]
                    elif route_name == "add_route" and len(candidate.args) >= 3:
                        path_arg, handler_arg = candidate.args[1], candidate.args[2]
                    else:
                        continue
                    if (
                        isinstance(path_arg, ast.Constant)
                        and path_arg.value == "/"
                        and isinstance(handler_arg, ast.Name)
                    ):
                        root_health_handler_names.add(handler_arg.id)

                root_health_handlers = [
                    node for node in ast.walk(discord_tree)
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and node.name in root_health_handler_names
                ]
                if not root_health_handlers:
                    errors.append(
                        "Discord-проєкт не реєструє функцію-обробник health endpoint на кореневому шляху /."
                    )

                has_health_flag_payload = any(
                    isinstance(node, ast.Dict)
                    and any(
                        isinstance(key, ast.Constant)
                        and key.value == "discord_ready"
                        and isinstance(value, ast.Name)
                        and value.id == "discord_ready"
                        for key, value in zip(node.keys, node.values)
                    )
                    and any(
                        isinstance(key, ast.Constant)
                        and key.value == "status"
                        and isinstance(value, ast.Constant)
                        and value.value == "ok"
                        for key, value in zip(node.keys, node.values)
                    )
                    for handler in root_health_handlers
                    for node in ast.walk(handler)
                )
                if not has_health_flag_payload:
                    errors.append(
                        "Health endpoint не повертає фактичний прапорець discord_ready зі status=ok "
                        "у зареєстрованому обробнику кореневого маршруту."
                    )

                has_json_response = any(
                    isinstance(node, ast.Call)
                    and (
                        isinstance(node.func, ast.Name)
                        and node.func.id == "json_response"
                        or isinstance(node.func, ast.Attribute)
                        and node.func.attr == "json_response"
                    )
                    for handler in root_health_handlers
                    for node in ast.walk(handler)
                )
                if not has_json_response:
                    errors.append(
                        "Health handler має повертати web.json_response(...), "
                        "а не звичайний dict, щоб aiohttp віддав коректний HTTP JSON."
                    )

                health_handler_nodes = [
                    node for handler in root_health_handlers for node in ast.walk(handler)
                ]
                has_bot_identity = any(
                    isinstance(node, ast.Attribute)
                    and node.attr == "id"
                    and isinstance(node.value, ast.Attribute)
                    and node.value.attr == "user"
                    and isinstance(node.value.value, ast.Name)
                    and node.value.value.id in bot_variable_names
                    for node in health_handler_nodes
                ) and any(
                    isinstance(node, ast.Constant) and node.value == "bot_id"
                    for handler in root_health_handlers for node in ast.walk(handler)
                )
                has_guild_count = any(
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name)
                    and node.func.id == "len"
                    and node.args
                    and isinstance(node.args[0], ast.Attribute)
                    and node.args[0].attr == "guilds"
                    and isinstance(node.args[0].value, ast.Name)
                    and node.args[0].value.id in bot_variable_names
                    for node in health_handler_nodes
                ) and any(
                    isinstance(node, ast.Constant) and node.value == "guild_count"
                    for handler in root_health_handlers for node in ast.walk(handler)
                )
                if not has_bot_identity:
                    errors.append(
                        "Health endpoint має повертати bot_id з фактичного bot.user.id."
                    )
                stringified_bot_id = any(
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name)
                    and node.func.id == "str"
                    and any(
                        isinstance(child, ast.Attribute)
                        and child.attr == "id"
                        and isinstance(child.value, ast.Attribute)
                        and child.value.attr == "user"
                        for child in ast.walk(node)
                    )
                    for handler in root_health_handlers
                    for node in ast.walk(handler)
                )
                if stringified_bot_id:
                    errors.append(
                        "Health endpoint має повертати bot_id як JSON integer "
                        "(bot.user.id), не перетворювати його на str."
                    )
                if not has_guild_count:
                    errors.append(
                        "Health endpoint має повертати guild_count з len(bot.guilds), "
                        "щоб перевірити фактичне встановлення бота на сервер."
                    )

                health_server_functions = set()
                for function in ast.walk(discord_tree):
                    if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        continue
                    calls = [
                        node for node in ast.walk(function)
                        if isinstance(node, ast.Call)
                    ]
                    has_public_tcp_site = any(
                        (
                            isinstance(call.func, ast.Attribute)
                            and call.func.attr == "TCPSite"
                            or isinstance(call.func, ast.Name)
                            and call.func.id == "TCPSite"
                        )
                        and len(call.args) >= 2
                        and isinstance(call.args[1], ast.Constant)
                        and call.args[1].value == "0.0.0.0"
                        and (len(call.args) >= 3 or any(
                            keyword.arg == "port" for keyword in call.keywords
                        ))
                        for call in calls
                    )
                    starts_site = any(
                        isinstance(node, ast.Await)
                        and isinstance(node.value, ast.Call)
                        and isinstance(node.value.func, ast.Attribute)
                        and node.value.func.attr == "start"
                        for node in ast.walk(function)
                    )
                    if has_public_tcp_site and starts_site:
                        health_server_functions.add(function.name)

                main_functions = [
                    node for node in ast.walk(discord_tree)
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and node.name == "main"
                ]
                async_main_functions = [
                    function for function in main_functions
                    if isinstance(function, ast.AsyncFunctionDef)
                ]

                def contains_health_server_start(node):
                    return any(
                        isinstance(child, ast.Call)
                        and isinstance(child.func, ast.Name)
                        and child.func.id in health_server_functions
                        for child in ast.walk(node)
                    )

                starts_health_from_main = any(
                    (
                        isinstance(node, ast.Await)
                        and contains_health_server_start(node.value)
                    )
                    or (
                        isinstance(node, ast.Call)
                        and isinstance(node.func, ast.Attribute)
                        and node.func.attr == "create_task"
                        and contains_health_server_start(node)
                    )
                    for function in async_main_functions
                    for node in ast.walk(function)
                )

                def is_gateway_start_call(node):
                    return (
                        isinstance(node, ast.Call)
                        and isinstance(node.func, ast.Attribute)
                        and node.func.attr == "start"
                        and isinstance(node.func.value, ast.Name)
                        and node.func.value.id in bot_variable_names
                        and bool(node.args)
                        and passes_discord_token(node.args[0])
                    )

                def contains_gateway_start(node):
                    return any(
                        is_gateway_start_call(child)
                        for child in ast.walk(node)
                    )

                gateway_starts_from_main = any(
                    (
                        isinstance(node, ast.Await)
                        and contains_gateway_start(node.value)
                    )
                    or (
                        isinstance(node, ast.Call)
                        and isinstance(node.func, ast.Attribute)
                        and node.func.attr == "create_task"
                        and contains_gateway_start(node)
                    )
                    for function in async_main_functions
                    for node in ast.walk(function)
                )
                def is_guarded_main_entrypoint(statement):
                    if not isinstance(statement, ast.If):
                        return False
                    guard = statement.test
                    if not (
                        isinstance(guard, ast.Compare)
                        and len(guard.ops) == 1
                        and isinstance(guard.ops[0], ast.Eq)
                        and (
                            (
                                isinstance(guard.left, ast.Name)
                                and guard.left.id == "__name__"
                                and len(guard.comparators) == 1
                                and isinstance(guard.comparators[0], ast.Constant)
                                and guard.comparators[0].value == "__main__"
                            )
                            or (
                                len(guard.comparators) == 1
                                and isinstance(guard.left, ast.Constant)
                                and guard.left.value == "__main__"
                                and isinstance(guard.comparators[0], ast.Name)
                                and guard.comparators[0].id == "__name__"
                            )
                        )
                    ):
                        return False
                    return any(
                        isinstance(node, ast.Call)
                        and isinstance(node.func, ast.Attribute)
                        and node.func.attr == "run"
                        and isinstance(node.func.value, ast.Name)
                        and node.func.value.id == "asyncio"
                        and node.args
                        and isinstance(node.args[0], ast.Call)
                        and isinstance(node.args[0].func, ast.Name)
                        and node.args[0].func.id == "main"
                        for statement_body in statement.body
                        for node in ast.walk(statement_body)
                    )

                main_is_invoked = any(
                    is_guarded_main_entrypoint(statement)
                    for statement in discord_tree.body
                )

                missing_runtime_checks = []
                if not health_server_functions:
                    missing_runtime_checks.append(
                        "створи web.TCPSite(runner, \"0.0.0.0\", PORT) і виконай await site.start() в одній async-функції"
                    )
                if not starts_health_from_main:
                    missing_runtime_checks.append(
                        "у async main() виклич await start_health_server() (або назву функції, що створює TCPSite)"
                    )
                if not async_main_functions:
                    missing_runtime_checks.append("оголоси async def main()")
                if not gateway_starts_from_main:
                    missing_runtime_checks.append(
                        "у main() виклич await bot.start(token, reconnect=True), де token = os.getenv(\"DISCORD_TOKEN\")"
                    )
                if not main_is_invoked:
                    missing_runtime_checks.append(
                        "виклич asyncio.run(main()) під if __name__ == \"__main__\""
                    )
                if missing_runtime_checks:
                    errors.append(
                        "main() має запускати Discord Gateway; Health HTTP server. "
                        "Не виконано вимоги каркаса запуску: "
                        + "; ".join(missing_runtime_checks)
                    )

    # AI chat history is mutable shared state. Require a bounded async lock
    # around generation whenever a bot keeps per-conversation chat history.
    if "CHAT_HISTORY" in main_code and "generate_chat_reply" in main_code:
        on_message_handler = next(
            (
                node for node in ast.walk(python_trees.get("main.py", ast.Module(body=[], type_ignores=[])))
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                and node.name == "on_message"
            ),
            None,
        )
        on_message_source = (
            ast.get_source_segment(main_code, on_message_handler) or ""
            if on_message_handler is not None else ""
        )
        if (
            "asyncio.Lock" not in main_code
            or "async with" not in on_message_source
            or "generate_chat_reply" not in on_message_source
        ):
            errors.append(
                "Бот з CHAT_HISTORY має серіалізувати оновлення історії "
                "через asyncio.Lock та async with навколо generate_chat_reply()."
            )

    # Add semantic safety checks for generated moderation commands. These
    # checks are intentionally conditional: bots without moderation features
    # are not forced to implement unrelated commands.
    main_tree = python_trees.get("main.py")
    if main_tree is not None:
        # Discord application command handlers are registered at module scope.
        # Nested helpers with the same name must never shadow the real handler.
        function_map = {
            node.name: node
            for node in main_tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        # Also inspect direct methods on Cog/classes, but never descend into
        # nested helpers. Keep class-qualified keys so same-named commands
        # in separate Cogs are all validated.
        for class_node in main_tree.body:
            if not isinstance(class_node, ast.ClassDef):
                continue
            for method in class_node.body:
                if isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    function_map[f"{class_node.name}.{method.name}"] = method
                    function_map.setdefault(method.name, method)
        def handler_executable_nodes(handler_node):
            pending = list(handler_node.body)
            while pending:
                node = pending.pop()
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                    continue
                yield node
                pending.extend(ast.iter_child_nodes(node))

        def attribute_path(node):
            if isinstance(node, ast.Name):
                return node.id
            if isinstance(node, ast.Attribute):
                parent = attribute_path(node.value)
                return f"{parent}.{node.attr}" if parent else None
            return None

        def has_attribute(handler_node, expected_path):
            return any(
                attribute_path(node) == expected_path
                for node in handler_executable_nodes(handler_node)
            )

        def has_protection_tuple(handler_node):
            required = {"guild.owner_id", "bot.user.id", "interaction.user.id"}
            for node in handler_executable_nodes(handler_node):
                if not isinstance(node, ast.Compare) or not any(
                    isinstance(op, ast.In) for op in node.ops
                ):
                    continue
                if attribute_path(node.left) != "member.id":
                    continue
                for comparator in node.comparators:
                    if isinstance(comparator, (ast.Tuple, ast.List, ast.Set)):
                        present = {
                            attribute_path(item)
                            for item in ast.walk(comparator)
                            if isinstance(item, (ast.Name, ast.Attribute))
                        }
                        if required.issubset(present):
                            return True
            return False

        def has_role_hierarchy_guard(handler_node, left_path, right_path):
            for node in handler_executable_nodes(handler_node):
                if not isinstance(node, ast.Compare) or len(node.ops) != 1:
                    continue
                op = node.ops[0]
                left = attribute_path(node.left)
                right = attribute_path(node.comparators[0])
                if (
                    isinstance(op, (ast.Gt, ast.GtE))
                    and left == left_path and right == right_path
                ) or (
                    isinstance(op, (ast.Lt, ast.LtE))
                    and left == right_path and right == left_path
                ):
                    return True
            return False

        def registered_command_names(handler_node):
            names = set()
            for decorator in handler_node.decorator_list:
                if not isinstance(decorator, ast.Call):
                    continue
                decorator_path = attribute_path(decorator.func)
                if not (
                    decorator_path
                    and (
                        decorator_path.endswith(".tree.command")
                        or decorator_path in {"tree.command", "app_commands.command"}
                    )
                ):
                    continue
                explicit_name = next(
                    (
                        keyword.value
                        for keyword in decorator.keywords
                        if keyword.arg == "name"
                    ),
                    decorator.args[0] if decorator.args else None,
                )
                if (
                    isinstance(explicit_name, ast.Constant)
                    and isinstance(explicit_name.value, str)
                ):
                    names.add(explicit_name.value.casefold())
            return names


        for command_name, action_name, permission_name in (
            ("kick", "kick", "kick_members"),
            ("ban", "ban", "ban_members"),
        ):
            handlers = [
                candidate for candidate in function_map.values()
                if candidate.name == command_name
                or command_name in registered_command_names(candidate)
            ]
            for handler in handlers:
                performs_action = any(
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == action_name
                    for node in handler_executable_nodes(handler)
                )
                if not performs_action:
                    continue
                missing = []
                if not has_attribute(
                    handler, f"interaction.user.guild_permissions.{permission_name}"
                ):
                    missing.append("actor permission")
                if not has_attribute(
                    handler, f"bot_member.guild_permissions.{permission_name}"
                ):
                    missing.append("bot permission")
                if not has_role_hierarchy_guard(
                    handler, "member.top_role", "bot_member.top_role"
                ):
                    missing.append("bot role hierarchy")
                if not has_role_hierarchy_guard(
                    handler, "member.top_role", "interaction.user.top_role"
                ):
                    missing.append("actor role hierarchy")
                if not has_protection_tuple(handler):
                    missing.append("self/owner/bot protection")
                if missing:
                    errors.append(
                        f"Команда /{command_name} не має повного захисту: "
                        + ", ".join(missing) + "."
                    )

        clear_handler = function_map.get("clear")
        if clear_handler is not None:
            performs_purge = any(
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "purge"
                for node in handler_executable_nodes(clear_handler)
            )
            if performs_purge:
                comparisons = [
                    node for node in handler_executable_nodes(clear_handler)
                    if isinstance(node, ast.Compare)
                ]
                has_lower_bound = any(
                    isinstance(node.left, ast.Name)
                    and node.left.id == "count"
                    and any(
                        isinstance(op, (ast.Lt, ast.LtE))
                        and isinstance(value, ast.Constant)
                        and isinstance(value.value, int)
                        and value.value <= 1
                        for op, value in zip(node.ops, node.comparators)
                    )
                    or any(
                        isinstance(value, ast.Name)
                        and value.id == "count"
                        and isinstance(op, (ast.Gt, ast.GtE))
                        and isinstance(node.left, ast.Constant)
                        and isinstance(node.left.value, int)
                        and node.left.value <= 1
                        for op, value in zip(node.ops, node.comparators)
                    )
                    for node in comparisons
                )
                has_upper_bound = any(
                    isinstance(node.left, ast.Name)
                    and node.left.id == "count"
                    and any(
                        isinstance(op, (ast.Gt, ast.GtE))
                        and isinstance(value, ast.Constant)
                        and isinstance(value.value, int)
                        and value.value >= 100
                        for op, value in zip(node.ops, node.comparators)
                    )
                    or any(
                        isinstance(value, ast.Name)
                        and value.id == "count"
                        and isinstance(op, (ast.Lt, ast.LtE))
                        and isinstance(node.left, ast.Constant)
                        and isinstance(node.left.value, int)
                        and node.left.value >= 100
                        for op, value in zip(node.ops, node.comparators)
                    )
                    for node in comparisons
                )
                if (
                    not has_lower_bound
                    or not has_upper_bound
                    or not has_attribute(
                        clear_handler, "interaction.user.guild_permissions.manage_messages"
                    )
                ):
                    errors.append(
                        "Команда /clear має перевіряти межі кількості 1–100 "
                        "та право Manage Messages."
                    )
                has_bulk_delete = any(
                    isinstance(node, ast.Call)
                    and any(
                        keyword.arg == "bulk"
                        and isinstance(keyword.value, ast.Constant)
                        and keyword.value.value is True
                        for keyword in node.keywords
                    )
                    for node in handler_executable_nodes(clear_handler)
                )
                handles_old_message_error = any(
                    isinstance(node, ast.Constant) and node.value == 50034
                    for node in handler_executable_nodes(clear_handler)
                )
                if has_bulk_delete and not handles_old_message_error:
                    errors.append(
                        "Команда /clear має повторювати видалення по одному "
                        "лише для Discord error 50034 (повідомлення старші за 14 днів)."
                    )

        unban_handler = function_map.get("unban")
        if unban_handler is not None:
            performs_unban = any(
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "unban"
                for node in handler_executable_nodes(unban_handler)
            )
            checks_existing_ban = any(
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in {"fetch_ban", "bans"}
                for node in handler_executable_nodes(unban_handler)
            )
            if performs_unban and not checks_existing_ban:
                errors.append(
                    "Команда /unban має перевіряти існування бану через fetch_ban() або bans()."
                )

    # Every generated Discord bot must expose meaningful offline self-tests.
    if require_discord and main_code.strip():
        try:
            self_test_tree = ast.parse(main_code, filename="main.py")
        except SyntaxError:
            self_test_tree = None
        if self_test_tree is not None:
            top_level_functions = {
                node.name: node for node in self_test_tree.body
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            }
            generated_tests = {
                name: node for name, node in top_level_functions.items()
                if name.startswith("test_")
            }
            if not generated_tests:
                errors.append("Кожен Discord-бот має містити хоча б один реальний test_* самотест.")
            for test_name, test_node in generated_tests.items():
                assertions = [
                    child for child in ast.walk(test_node)
                    if isinstance(child, ast.Assert)
                ]
                if not assertions:
                    errors.append(f"Самотест {test_name}() має містити assert-перевірку.")
                    continue
                meaningful_assertions = [
                    assertion for assertion in assertions
                    if any(
                        isinstance(node, (ast.Compare, ast.Call))
                        for node in ast.walk(assertion.test)
                    )
                    and not (
                        isinstance(assertion.test, ast.Constant)
                        and bool(assertion.test.value)
                    )
                ]
                if not meaningful_assertions:
                    errors.append(
                        f"Самотест {test_name}() має перевіряти результат функції або порівняння, "
                        "а не константу чи порожню умову."
                    )
                called_helpers = {
                    node.func.id for assertion in assertions
                    for node in ast.walk(assertion.test)
                    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                    and node.func.id in top_level_functions
                    and not node.func.id.startswith("test_")
                    and node.func.id != "run_self_tests"
                }
                if not called_helpers:
                    errors.append(
                        f"Самотест {test_name}() має перевіряти реальну функцію цього бота."
                    )

            runner = top_level_functions.get("run_self_tests")
            if runner is None:
                errors.append("Кожен Discord-бот має містити run_self_tests().")
            else:
                called_tests = {
                    statement.value.func.id
                    for statement in runner.body
                    if isinstance(statement, ast.Expr)
                    and isinstance(statement.value, ast.Call)
                    and isinstance(statement.value.func, ast.Name)
                }
                missing_tests = sorted(set(generated_tests) - called_tests)
                if missing_tests:
                    errors.append(
                        "run_self_tests() має запускати кожен самотест: "
                        + ", ".join(missing_tests) + "."
                    )

            main_guard = next(
                (
                    node for node in self_test_tree.body
                    if isinstance(node, ast.If)
                    and isinstance(node.test, ast.Compare)
                    and isinstance(node.test.left, ast.Name)
                    and node.test.left.id == "__name__"
                    and any(
                        isinstance(value, ast.Constant) and value.value == "__main__"
                        for value in node.test.comparators
                    )
                ),
                None,
            )
            cli_branch = (
                main_guard.body[0]
                if main_guard is not None and main_guard.body
                else None
            )
            cli_is_first = (
                isinstance(cli_branch, ast.If)
                and any(
                    isinstance(value, ast.Constant) and value.value == "--self-test"
                    for value in ast.walk(cli_branch.test)
                )
            )
            cli_calls_runner_first = (
                cli_is_first
                and bool(cli_branch.body)
                and isinstance(cli_branch.body[0], ast.Expr)
                and isinstance(cli_branch.body[0].value, ast.Call)
                and isinstance(cli_branch.body[0].value.func, ast.Name)
                and cli_branch.body[0].value.func.id == "run_self_tests"
            )
            cli_exits_after_test = (
                cli_is_first
                and len(cli_branch.body) >= 2
                and (
                    isinstance(cli_branch.body[1], ast.Raise)
                    or (
                        isinstance(cli_branch.body[1], ast.Expr)
                        and isinstance(cli_branch.body[1].value, ast.Call)
                        and isinstance(cli_branch.body[1].value.func, ast.Attribute)
                        and isinstance(cli_branch.body[1].value.func.value, ast.Name)
                        and cli_branch.body[1].value.func.value.id == "sys"
                        and cli_branch.body[1].value.func.attr == "exit"
                    )
                )
            )
            if not (cli_calls_runner_first and cli_exits_after_test):
                errors.append(
                    'Кожен Discord-бот має запускати run_self_tests() ПЕРШОЮ дією '
                    'в main entrypoint за "--self-test", а потім завершувати процес '
                    "до запуску health server або Discord Gateway."
                )


    if not bot2 or not main_code:
        return errors

    checks = [
        (r"import\s+discord|from\s+discord", "Discord.py"),
        (r"on_message|wait_for\s*\(|message_content", "обробка повідомлень Discord"),

        (r"europe|european|eu\b|європ", "пріоритет європейських спільнот"),
        (r"website|web\s*site|discord\s*bot|application|software|сайт|застосунок|розроб", "пошук IT-замовлень"),
        (r"dedup|duplicate|дубл", "захист від дублікатів"),
        (r"/health|health_handler|discord_ready", "перевірка готовності Discord у health endpoint"),
    ]
    for pattern, label in checks:
        if not re.search(pattern, main_code, re.IGNORECASE):
            errors.append(f"У main.py не знайдено реалізацію: {label}.")

    if not re.search(r"""\.router\.add_get\s*\(\s*["']\/health["']\s*,\s*health_handler""", main_code):
        errors.append(
            "Bot 2 має реєструвати health_handler на маршруті /health, "
            "оскільки Render і Grox перевіряють готовність саме за цією адресою."
        )

    # Bot 2 is deployed on Render with a PostgreSQL DATABASE_URL. Merely
    # mentioning sqlite or a database variable is not proof of durable storage.
    if not ({"asyncpg", "psycopg", "psycopg2"} & imported_roots):
        errors.append(
            "Bot 2 має використовувати PostgreSQL-клієнт (asyncpg, psycopg або psycopg2); "
            "SQLite не підходить як production-сховище Render."
        )
    if not re.search(r"\bDATABASE_URL\b", main_code):
        errors.append(
            "Bot 2 має підключатися до PostgreSQL через DATABASE_URL."
        )

    main_tree_for_storage = python_trees.get("main.py")
    if main_tree_for_storage is not None:
        postgres_module_aliases = set()
        postgres_callable_aliases = set()
        for node in ast.walk(main_tree_for_storage):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.split(".", 1)[0] in {"asyncpg", "psycopg", "psycopg2"}:
                        postgres_module_aliases.add(
                            alias.asname or alias.name.split(".", 1)[0]
                        )
            elif isinstance(node, ast.ImportFrom):
                module_root = (node.module or "").split(".", 1)[0]
                if module_root in {"asyncpg", "psycopg", "psycopg2"}:
                    for alias in node.names:
                        if alias.name in {"connect", "create_pool"}:
                            postgres_callable_aliases.add(alias.asname or alias.name)

        os_module_aliases = {"os"}
        getenv_aliases = set()
        environ_aliases = set()
        for node in ast.walk(main_tree_for_storage):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "os":
                        os_module_aliases.add(alias.asname or "os")
            elif isinstance(node, ast.ImportFrom) and node.module == "os":
                for alias in node.names:
                    if alias.name == "getenv":
                        getenv_aliases.add(alias.asname or "getenv")
                    elif alias.name == "environ":
                        environ_aliases.add(alias.asname or "environ")

        def is_database_url_lookup(node):
            allowed_names = {"DATABASE_URL", "BOT2_DATABASE_URL"}
            if isinstance(node, ast.Call) and node.args:
                function = node.func
                key = node.args[0]
                is_getenv = (
                    isinstance(function, ast.Attribute)
                    and function.attr == "getenv"
                    and isinstance(function.value, ast.Name)
                    and function.value.id in os_module_aliases
                ) or (
                    isinstance(function, ast.Name)
                    and function.id in getenv_aliases
                )
                is_environ_get = (
                    isinstance(function, ast.Attribute)
                    and function.attr == "get"
                    and (
                        (
                            isinstance(function.value, ast.Attribute)
                            and function.value.attr == "environ"
                            and isinstance(function.value.value, ast.Name)
                            and function.value.value.id in os_module_aliases
                        )
                        or (
                            isinstance(function.value, ast.Name)
                            and function.value.id in environ_aliases
                        )
                    )
                )
                if (
                    (is_getenv or is_environ_get)
                    and isinstance(key, ast.Constant)
                    and key.value in allowed_names
                ):
                    return True
            if isinstance(node, ast.Subscript):
                value = node.value
                is_os_environ = (
                    isinstance(value, ast.Attribute)
                    and value.attr == "environ"
                    and isinstance(value.value, ast.Name)
                    and value.value.id in os_module_aliases
                ) or (
                    isinstance(value, ast.Name)
                    and value.id in environ_aliases
                )
                return (
                    is_os_environ
                    and isinstance(node.slice, ast.Constant)
                    and node.slice.value in allowed_names
                )
            return False

        database_url_variables = set()
        for node in ast.walk(main_tree_for_storage):
            if isinstance(node, ast.Assign) and is_database_url_lookup(node.value):
                database_url_variables.update(
                    target.id for target in node.targets if isinstance(target, ast.Name)
                )
            elif isinstance(node, ast.AnnAssign) and is_database_url_lookup(node.value):
                if isinstance(node.target, ast.Name):
                    database_url_variables.add(node.target.id)

        def references_database_url(node):
            return any(
                (
                    isinstance(child, ast.Name)
                    and child.id in database_url_variables
                )
                or is_database_url_lookup(child)
                for child in ast.walk(node)
            )

        uses_postgres_connection = any(
            isinstance(node, ast.Call)
            and (
                (
                    isinstance(node.func, ast.Attribute)
                    and node.func.attr in {"connect", "create_pool"}
                    and any(
                        isinstance(child, ast.Name)
                        and child.id in postgres_module_aliases
                        for child in ast.walk(node.func)
                    )
                )
                or (
                    isinstance(node.func, ast.Name)
                    and node.func.id in postgres_callable_aliases
                )
            )
            and (
                any(references_database_url(argument) for argument in node.args)
                or any(
                    keyword.arg in {"dsn", "database", "url"}
                    and references_database_url(keyword.value)
                    for keyword in node.keywords
                )
            )
            for node in ast.walk(main_tree_for_storage)
        )
        if not uses_postgres_connection:
            errors.append(
                "Bot 2 має відкривати з'єднання PostgreSQL саме з DATABASE_URL "
                "або BOT2_DATABASE_URL, а не з жорстко заданою адресою чи іншим рядком."
            )

        # A pool connection alone is not durable lead storage. Require actual
        # SQL writes to be issued through PostgreSQL execution methods, not
        # merely SQL-looking strings or unused helper constants.
        def static_sql(node):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                return node.value.strip().casefold()
            if isinstance(node, ast.JoinedStr):
                parts = [
                    value.value for value in node.values
                    if isinstance(value, ast.Constant) and isinstance(value.value, str)
                ]
                return " ".join(parts).strip().casefold()
            if isinstance(node, ast.Name):
                for candidate in ast.walk(main_tree_for_storage):
                    if isinstance(candidate, (ast.Assign, ast.AnnAssign)):
                        value = candidate.value
                        targets = candidate.targets if isinstance(candidate, ast.Assign) else [candidate.target]
                        if any(isinstance(target, ast.Name) and target.id == node.id for target in targets):
                            resolved = static_sql(value) if value is not node else ""
                            if resolved:
                                return resolved
            return ""

        # Only count database writes in functions reachable from application
        # entrypoints/event handlers. Unused sample SQL or dead helper functions
        # must not satisfy the persistence contract.
        # Only module-level functions are globally resolvable by a bare Name
        # call. Nested functions can legally reuse names; including them in this
        # map lets an unrelated nested definition shadow a real application
        # helper and corrupt every reachability check below.
        storage_functions = {
            node.name: node
            for node in main_tree_for_storage.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }

        def executable_nodes(function):
            """Yield nodes executed in this function, excluding nested definitions."""
            pending_nodes = list(function.body)
            while pending_nodes:
                node = pending_nodes.pop()
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                    continue
                yield node
                pending_nodes.extend(ast.iter_child_nodes(node))

        def reachable_executable_nodes(function):
            """Yield nodes on statically reachable paths; stop after definite exits."""
            def constant_truth(expression):
                if isinstance(expression, ast.Constant):
                    return bool(expression.value)
                if isinstance(expression, ast.UnaryOp) and isinstance(expression.op, ast.Not):
                    value = constant_truth(expression.operand)
                    return None if value is None else not value
                if isinstance(expression, ast.BoolOp):
                    values = [constant_truth(value) for value in expression.values]
                    if any(value is None for value in values):
                        return None
                    if isinstance(expression.op, ast.And):
                        return all(values)
                    if isinstance(expression.op, ast.Or):
                        return any(values)
                if isinstance(expression, ast.Compare) and len(expression.ops) == 1 and len(expression.comparators) == 1:
                    left, right = expression.left, expression.comparators[0]
                    if isinstance(left, ast.Constant) and isinstance(right, ast.Constant):
                        a, b = left.value, right.value
                        op = expression.ops[0]
                        try:
                            if isinstance(op, ast.Eq): return a == b
                            if isinstance(op, ast.NotEq): return a != b
                            if isinstance(op, ast.Lt): return a < b
                            if isinstance(op, ast.LtE): return a <= b
                            if isinstance(op, ast.Gt): return a > b
                            if isinstance(op, ast.GtE): return a >= b
                            if isinstance(op, ast.Is): return a is b
                            if isinstance(op, ast.IsNot): return a is not b
                        except (TypeError, ValueError):
                            return None
                return None

            def visit_block(statements):
                definitely_exits = False
                for statement in statements:
                    if definitely_exits:
                        break
                    yield from visit(statement)
                    definitely_exits = statement_exits(statement)

            def loop_has_break(loop):
                def node_has_break(node):
                    if isinstance(node, ast.Break):
                        return True
                    if isinstance(
                        node,
                        (
                            ast.FunctionDef,
                            ast.AsyncFunctionDef,
                            ast.ClassDef,
                            ast.Lambda,
                            ast.For,
                            ast.AsyncFor,
                            ast.While,
                        ),
                    ):
                        return False
                    if isinstance(node, ast.If):
                        truth = constant_truth(node.test)
                        if truth is True:
                            return block_has_break(node.body)
                        if truth is False:
                            return block_has_break(node.orelse)
                        return (
                            block_has_break(node.body)
                            or block_has_break(node.orelse)
                        )
                    if isinstance(node, (ast.Try, ast.TryStar)):
                        return (
                            block_has_break(node.body)
                            or any(block_has_break(handler.body) for handler in node.handlers)
                            or block_has_break(node.finalbody)
                            or (
                                not block_exits(node.body)
                                and block_has_break(node.orelse)
                            )
                        )
                    if isinstance(node, ast.While) and constant_truth(node.test) is False:
                        return block_has_break(node.orelse)
                    return any(node_has_break(child) for child in ast.iter_child_nodes(node))

                def block_has_break(statements):
                    return any(node_has_break(statement) for statement in statements)

                return block_has_break(loop.body)

            def block_always_break(statements):
                for statement in statements:
                    if isinstance(statement, (ast.Break, ast.Return, ast.Raise)):
                        return True
                    if isinstance(statement, ast.Continue):
                        return False
                    if isinstance(statement, ast.If):
                        truth = constant_truth(statement.test)
                        if truth is True:
                            return block_always_break(statement.body)
                        if truth is False:
                            return block_always_break(statement.orelse)
                        return bool(statement.orelse) and (
                            block_always_break(statement.body)
                            and block_always_break(statement.orelse)
                        )
                    if isinstance(
                        statement,
                        (
                            ast.Expr,
                            ast.Assign,
                            ast.AnnAssign,
                            ast.AugAssign,
                            ast.Delete,
                            ast.Pass,
                            ast.Assert,
                            ast.Import,
                            ast.ImportFrom,
                            ast.Global,
                            ast.Nonlocal,
                        ),
                    ):
                        continue
                    return False
                return False

            def statement_exits(statement):
                if isinstance(statement, (ast.Return, ast.Raise, ast.Break, ast.Continue)):
                    return True
                if (
                    isinstance(statement, ast.While)
                    and constant_truth(statement.test) is True
                    and not loop_has_break(statement)
                ):
                    return True
                if isinstance(statement, ast.If):
                    truth = constant_truth(statement.test)
                    if truth is True:
                        return block_exits(statement.body)
                    if truth is False:
                        return block_exits(statement.orelse) if statement.orelse else False
                    if statement.orelse:
                        return block_exits(statement.body) and block_exits(statement.orelse)
                    return False
                if isinstance(statement, (ast.Try, ast.TryStar)):
                    if statement.finalbody and block_exits(statement.finalbody):
                        return True
                    handlers_exit = all(
                        block_exits(handler.body) for handler in statement.handlers
                    )
                    body_exits = block_exits(statement.body)
                    if body_exits and handlers_exit:
                        return True
                    if (
                        not body_exits
                        and statement.orelse
                        and block_exits(statement.orelse)
                        and handlers_exit
                    ):
                        return True
                return False

            def block_exits(statements):
                for statement in statements:
                    if statement_exits(statement):
                        return True
                return False

            def visit(node):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                    return
                yield node
                if isinstance(node, ast.If):
                    yield from visit(node.test)
                    truth = constant_truth(node.test)
                    if truth is True:
                        yield from visit_block(node.body)
                    elif truth is False:
                        yield from visit_block(node.orelse)
                    else:
                        yield from visit_block(node.body)
                        yield from visit_block(node.orelse)
                    return
                if isinstance(node, ast.While):
                    yield from visit(node.test)
                    truth = constant_truth(node.test)
                    if truth is False:
                        yield from visit_block(node.orelse)
                    elif truth is True:
                        yield from visit_block(node.body)
                    else:
                        yield from visit_block(node.body)
                        yield from visit_block(node.orelse)
                    return
                if isinstance(node, ast.IfExp):
                    yield from visit(node.test)
                    truth = constant_truth(node.test)
                    if truth is True:
                        yield from visit(node.body)
                    elif truth is False:
                        yield from visit(node.orelse)
                    else:
                        yield from visit(node.body)
                        yield from visit(node.orelse)
                    return
                if isinstance(node, ast.BoolOp):
                    for value in node.values:
                        yield from visit(value)
                        truth = constant_truth(value)
                        if isinstance(node.op, ast.And) and truth is False:
                            break
                        if isinstance(node.op, ast.Or) and truth is True:
                            break
                    return
                if isinstance(node, (ast.Try, ast.TryStar)):
                    # A try body is a real sequential block: definite exits
                    # inside it must make later statements in that body unreachable.
                    yield from visit_block(node.body)
                    for handler in node.handlers:
                        yield handler
                        if handler.type is not None:
                            yield from visit(handler.type)
                        yield from visit_block(handler.body)
                    if not block_exits(node.body):
                        yield from visit_block(node.orelse)
                    yield from visit_block(node.finalbody)
                    return
                if isinstance(node, (ast.For, ast.AsyncFor)):
                    iterable = node.iter
                    is_statically_invalid_range = False
                    is_statically_empty = (
                        isinstance(iterable, (ast.List, ast.Tuple, ast.Set))
                        and not iterable.elts
                    ) or (
                        isinstance(iterable, ast.Dict)
                        and not iterable.keys
                    )
                    if (
                        isinstance(iterable, ast.Call)
                        and isinstance(iterable.func, ast.Name)
                        and iterable.func.id == "range"
                        and not iterable.keywords
                        and 1 <= len(iterable.args) <= 3
                        and all(
                            isinstance(argument, ast.Constant)
                            and type(argument.value) is int
                            for argument in iterable.args
                        )
                    ):
                        range_values = [argument.value for argument in iterable.args]
                        if len(range_values) == 1:
                            range_start, range_stop, range_step = 0, range_values[0], 1
                        elif len(range_values) == 2:
                            range_start, range_stop = range_values
                            range_step = 1
                        else:
                            range_start, range_stop, range_step = range_values
                        is_statically_invalid_range = range_step == 0
                        is_statically_empty = (
                            range_step > 0 and range_start >= range_stop
                        ) or (
                            range_step < 0 and range_start <= range_stop
                        )
                    is_statically_nonempty = (
                        isinstance(iterable, (ast.List, ast.Tuple, ast.Set))
                        and bool(iterable.elts)
                    ) or (
                        isinstance(iterable, ast.Dict)
                        and bool(iterable.keys)
                    )
                    if (
                        isinstance(iterable, ast.Call)
                        and isinstance(iterable.func, ast.Name)
                        and iterable.func.id == "range"
                        and not iterable.keywords
                        and 1 <= len(iterable.args) <= 3
                        and all(
                            isinstance(argument, ast.Constant)
                            and type(argument.value) is int
                            for argument in iterable.args
                        )
                    ):
                        range_values = [argument.value for argument in iterable.args]
                        if len(range_values) == 1:
                            range_start, range_stop, range_step = 0, range_values[0], 1
                        elif len(range_values) == 2:
                            range_start, range_stop = range_values
                            range_step = 1
                        else:
                            range_start, range_stop, range_step = range_values
                        is_statically_nonempty = (
                            range_step > 0 and range_start < range_stop
                        ) or (
                            range_step < 0 and range_start > range_stop
                        )
                    yield from visit(iterable)
                    if is_statically_invalid_range:
                        return
                    if is_statically_empty:
                        yield from visit_block(node.orelse)
                    else:
                        yield from visit_block(node.body)
                        if not (
                            is_statically_nonempty
                            and block_always_break(node.body)
                        ):
                            yield from visit_block(node.orelse)
                    return
                for child in ast.iter_child_nodes(node):
                    yield from visit(child)

            yield from visit_block(function.body)
        roots = {
            name for name in storage_functions
            if name in {"main", "on_message"}
        }
        for function in storage_functions.values():
            for decorator in function.decorator_list:
                candidate = decorator.func if isinstance(decorator, ast.Call) else decorator
                if isinstance(candidate, ast.Attribute) and candidate.attr in {"event", "command"}:
                    roots.add(function.name)
        reachable = set()
        pending = list(roots)
        while pending:
            function_name = pending.pop()
            if function_name in reachable:
                continue
            reachable.add(function_name)
            function = storage_functions.get(function_name)
            if function is None:
                continue
            for call in reachable_executable_nodes(function):
                if (
                    isinstance(call, ast.Call)
                    and isinstance(call.func, ast.Name)
                    and call.func.id in storage_functions
                    and call.func.id not in reachable
                ):
                    pending.append(call.func.id)

        def sql_for_reachable_functions(root_names):
            reachable_names = set()
            pending_names = list(root_names)
            while pending_names:
                current_name = pending_names.pop()
                if current_name in reachable_names:
                    continue
                reachable_names.add(current_name)
                function = storage_functions.get(current_name)
                if function is None:
                    continue
                for call in reachable_executable_nodes(function):
                    if (
                        isinstance(call, ast.Call)
                        and isinstance(call.func, ast.Name)
                        and call.func.id in storage_functions
                        and call.func.id not in reachable_names
                    ):
                        pending_names.append(call.func.id)
            statements = []
            for name in reachable_names:
                function = storage_functions.get(name)
                if function is None:
                    continue
                for candidate in reachable_executable_nodes(function):
                    if not isinstance(candidate, ast.Call) or not isinstance(candidate.func, ast.Attribute):
                        continue
                    if candidate.func.attr not in {"execute", "executemany", "fetch", "fetchrow", "fetchval"}:
                        continue
                    sql_node = candidate.args[0] if candidate.args else next(
                        (keyword.value for keyword in candidate.keywords if keyword.arg in {"query", "sql"}),
                        None,
                    )
                    if sql_node is None:
                        continue
                    sql = static_sql(sql_node)
                    if sql:
                        statements.append(sql)
            return statements

        startup_sql = sql_for_reachable_functions({"main"})
        message_sql = sql_for_reachable_functions({"on_message"})
        moderator_roots = {
            function.name
            for function in storage_functions.values()
            if any(
                isinstance(call, ast.Call)
                and isinstance(call.func, ast.Name)
                and call.func.id == "is_authorized_moderator"
                for call in reachable_executable_nodes(function)
            )
            and any(
                isinstance(
                    decorator.func if isinstance(decorator, ast.Call) else decorator,
                    ast.Attribute,
                )
                and (decorator.func if isinstance(decorator, ast.Call) else decorator).attr == "command"
                for decorator in function.decorator_list
            )
        }
        moderator_sql = sql_for_reachable_functions(moderator_roots)

        has_schema_creation = any(
            re.search(r"\bcreate\s+table\b", sql) for sql in startup_sql
        )
        has_lead_insert = any(
            re.search(r"\binsert\s+into\s+leads\b", sql) for sql in message_sql
        )
        has_checkpoint_table = any(
            re.search(r"\bcreate\s+table\b[^;]*\bprocessing_checkpoints\b", sql)
            for sql in startup_sql
        )
        has_checkpoint_write = any(
            re.search(r"\b(?:insert\s+into|update)\s+processing_checkpoints\b", sql)
            for sql in message_sql
        )
        has_pending_checkpoint_insert = any(
            re.search(r"\binsert\s+into\s+processing_checkpoints\b", sql)
            and re.search(r"""['"](?:pending|processing)['"]""", sql, re.IGNORECASE)
            for sql in message_sql
        )
        has_startup_checkpoint_recovery = any(
            re.search(r"\bselect\b", sql)
            and re.search(r"\bfrom\s+processing_checkpoints\b", sql)
            and re.search(r"\bwhere\b", sql)
            and ("pending" in sql.casefold() or "processing" in sql.casefold())
            for sql in startup_sql
        )

        has_expired_checkpoint_recovery_filter = any(
            (executable_sql := re.sub(r"/\*.*?\*/|--[^\r\n]*", " ", sql, flags=re.DOTALL))
            and re.search(r"\bselect\b", executable_sql)
            and re.search(r"\bfrom\s+processing_checkpoints\b", executable_sql)
            and re.search(r"\bwhere\b", executable_sql)
            and re.search(
                r"""\bwhere\s+state\s*=\s*['"]pending['"]\s+or\s*\(\s*state\s*=\s*['"]processing['"]\s+and\s*\(\s*lease_until\s+is\s+null\s+or\s+lease_until\s*(?:<=|<)\s*clock_timestamp\s*\(\s*\)\s*\)\s*\)""",
                executable_sql,
                re.IGNORECASE,
            )
            # Exactly two ORs: pending vs processing, then NULL vs expired.
            # An extra disjunction could admit an active processing lease.
            and len(re.findall(r"\bor\b", executable_sql, re.IGNORECASE))
            == 2
            for sql in startup_sql
        )

        checkpoint_payload_columns = {"content", "payload", "message_content", "event_payload"}
        required_checkpoint_identity_columns = {"guild_id", "channel_id", "message_id"}
        has_checkpoint_identity_columns = any(
            re.search(r"\bcreate\s+table\b[^;]*\bprocessing_checkpoints\b", sql, re.IGNORECASE)
            and all(re.search(rf"\b{column}\b", sql, re.IGNORECASE) for column in required_checkpoint_identity_columns)
            for sql in startup_sql
        )
        has_checkpoint_payload_column = any(
            re.search(r"\bcreate\s+table\b[^;]*\bprocessing_checkpoints\b", sql, re.IGNORECASE)
            and any(re.search(rf"\b{column}\b", sql, re.IGNORECASE) for column in checkpoint_payload_columns)
            for sql in startup_sql
        )
        has_checkpoint_payload_insert = any(
            re.search(r"\binsert\s+into\s+processing_checkpoints\b", sql, re.IGNORECASE)
            and re.search(r"\b(?:content|payload|message_content|event_payload)\b", sql, re.IGNORECASE)
            for sql in message_sql
        )
        has_checkpoint_identity_insert = any(
            re.search(r"\binsert\s+into\s+processing_checkpoints\b", sql, re.IGNORECASE)
            and all(re.search(rf"\b{column}\b", sql, re.IGNORECASE) for column in required_checkpoint_identity_columns)
            for sql in message_sql
        )
        has_recovery_payload = any(
            re.search(r"\bselect\b[^;]*\b(?:content|payload|message_content|event_payload)\b", sql, re.IGNORECASE)
            and re.search(r"\bfrom\s+processing_checkpoints\b", sql, re.IGNORECASE)
            for sql in startup_sql
        )
        has_recovery_identity = any(
            re.search(r"\bselect\b[^;]*\bguild_id\b", sql, re.IGNORECASE)
            and re.search(r"\bchannel_id\b", sql, re.IGNORECASE)
            and re.search(r"\bmessage_id\b", sql, re.IGNORECASE)
            and re.search(r"\bfrom\s+processing_checkpoints\b", sql, re.IGNORECASE)
            for sql in startup_sql
        )
        payload_message_reachable = set()
        pending_payload_names = ["on_message"]
        while pending_payload_names:
            current_name = pending_payload_names.pop()
            if current_name in payload_message_reachable:
                continue
            payload_message_reachable.add(current_name)
            current_function = storage_functions.get(current_name)
            if current_function is None:
                continue
            for nested_call in reachable_executable_nodes(current_function):
                if (
                    isinstance(nested_call, ast.Call)
                    and isinstance(nested_call.func, ast.Name)
                    and nested_call.func.id in storage_functions
                    and nested_call.func.id not in payload_message_reachable
                ):
                    pending_payload_names.append(nested_call.func.id)

        def contains_persisted_event_payload(node):
            return any(
                (
                    isinstance(candidate, ast.Name)
                    and candidate.id in {"content", "payload", "event_payload", "message_content"}
                )
                or (
                    isinstance(candidate, ast.Attribute)
                    and candidate.attr in {"content", "payload", "event_payload", "message_content"}
                )
                or (
                    isinstance(candidate, ast.Subscript)
                    and isinstance(candidate.slice, ast.Constant)
                    and candidate.slice.value in {"content", "payload", "event_payload", "message_content"}
                )
                for candidate in ast.walk(node)
            )

        has_checkpoint_payload_value = False
        for function_name in payload_message_reachable:
            current_function = storage_functions.get(function_name)
            if current_function is None:
                continue
            for candidate in reachable_executable_nodes(current_function):
                if not (
                    isinstance(candidate, ast.Call)
                    and isinstance(candidate.func, ast.Attribute)
                    and candidate.func.attr in {"execute", "executemany"}
                    and candidate.args
                ):
                    continue
                insert_sql = static_sql(candidate.args[0])
                insert_match = re.search(
                    r"\binsert\s+into\s+processing_checkpoints\s*\(([^)]*)\)\s*values\s*\(([^)]*)\)",
                    insert_sql,
                    re.IGNORECASE | re.DOTALL,
                )
                if insert_match is None:
                    continue
                columns = [column.strip().strip('"').casefold() for column in insert_match.group(1).split(",")]
                if not any(column in checkpoint_payload_columns for column in columns):
                    continue
                payload_column_index = next(
                    index for index, column in enumerate(columns)
                    if column in checkpoint_payload_columns
                )
                values = [value.strip() for value in insert_match.group(2).split(",")]
                if payload_column_index >= len(values):
                    continue
                parameter_match = re.fullmatch(r"\$(\d+)", values[payload_column_index])
                if parameter_match is None:
                    continue
                argument_index = int(parameter_match.group(1))
                if argument_index < 1 or argument_index >= len(candidate.args):
                    continue
                if contains_persisted_event_payload(candidate.args[argument_index]):
                    has_checkpoint_payload_value = True
                    break
            if has_checkpoint_payload_value:
                break

        has_checkpoint_identity_values = False
        for function_name in payload_message_reachable:
            current_function = storage_functions.get(function_name)
            if current_function is None:
                continue
            for candidate in reachable_executable_nodes(current_function):
                if not (
                    isinstance(candidate, ast.Call)
                    and isinstance(candidate.func, ast.Attribute)
                    and candidate.func.attr in {"execute", "executemany"}
                    and candidate.args
                ):
                    continue
                insert_match = re.search(
                    r"\binsert\s+into\s+processing_checkpoints\s*\(([^)]*)\)\s*values\s*\(([^)]*)\)",
                    static_sql(candidate.args[0]),
                    re.IGNORECASE | re.DOTALL,
                )
                if insert_match is None:
                    continue
                columns = [column.strip().strip('"').casefold() for column in insert_match.group(1).split(",")]
                values = [value.strip() for value in insert_match.group(2).split(",")]
                if not required_checkpoint_identity_columns.issubset(set(columns)):
                    continue
                identity_paths = {}
                for column in required_checkpoint_identity_columns:
                    column_index = columns.index(column)
                    if column_index >= len(values):
                        continue
                    parameter_match = re.fullmatch(r"\$(\d+)", values[column_index])
                    if parameter_match is None:
                        continue
                    argument_index = int(parameter_match.group(1))
                    if argument_index < 1 or argument_index >= len(candidate.args):
                        continue
                    identity_paths[column] = {
                        attribute_path(node)
                        for node in ast.walk(candidate.args[argument_index])
                        if isinstance(node, (ast.Name, ast.Attribute))
                    }
                guild_paths = identity_paths.get("guild_id", set())
                channel_paths = identity_paths.get("channel_id", set())
                message_paths = identity_paths.get("message_id", set())
                has_guild_id = any(path == "guild_id" or path.endswith(".guild.id") for path in guild_paths if path)
                has_channel_id = any(path == "channel_id" or path.endswith(".channel.id") for path in channel_paths if path)
                has_message_id = any(path == "message_id" or path.endswith(".message.id") or path == "message.id" for path in message_paths if path)
                if has_guild_id and has_channel_id and has_message_id:
                    has_checkpoint_identity_values = True
                    break
            if has_checkpoint_identity_values:
                break

        if not (has_checkpoint_payload_column and has_checkpoint_payload_insert and has_checkpoint_payload_value and has_recovery_payload and has_checkpoint_identity_columns and has_checkpoint_identity_insert and has_recovery_identity and has_checkpoint_identity_values):
            errors.append(
                "Bot 2 має зберігати в PostgreSQL реальний вміст події та guild_id/channel_id/message_id разом із checkpoint і читати їх під час startup recovery; одного event_key або сталого placeholder недостатньо."
            )

        startup_reachable_names = set()
        pending_startup_names = ["main"]
        while pending_startup_names:
            current_name = pending_startup_names.pop()
            if current_name in startup_reachable_names:
                continue
            startup_reachable_names.add(current_name)
            startup_function = storage_functions.get(current_name)
            if startup_function is None:
                continue
            for call in reachable_executable_nodes(startup_function):
                if (
                    isinstance(call, ast.Call)
                    and isinstance(call.func, ast.Name)
                    and call.func.id in storage_functions
                    and call.func.id not in startup_reachable_names
                ):
                    pending_startup_names.append(call.func.id)
        recovery_function_is_startup_reachable = (
            "recover_incomplete_checkpoints" in startup_reachable_names
        )
        main_startup_function = storage_functions.get("main")
        recovery_startup_line = min(
            (
                node.lineno
                for node in reachable_executable_nodes(main_startup_function)
                if isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "recover_incomplete_checkpoints"
            ),
            default=None,
        ) if main_startup_function is not None else None
        recovery_startup_is_awaited = (
            main_startup_function is not None
            and any(
                isinstance(node, ast.Await)
                and isinstance(node.value, ast.Call)
                and isinstance(node.value.func, ast.Name)
                and node.value.func.id == "recover_incomplete_checkpoints"
                for node in reachable_executable_nodes(main_startup_function)
            )
        )
        gateway_startup_line = min(
            (
                node.lineno
                for node in reachable_executable_nodes(main_startup_function)
                if isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "start"
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "bot"
            ),
            default=None,
        ) if main_startup_function is not None else None
        recovery_runs_before_gateway = (
            recovery_startup_line is not None
            and recovery_startup_is_awaited
            and gateway_startup_line is not None
            and recovery_startup_line < gateway_startup_line
        )
        recovery_function = storage_functions.get("recover_incomplete_checkpoints")
        def recovery_helper_replays_checkpoints(function_name, visited=None):
            # A replay helper called while a pool connection is checked out
            # can deadlock when process_checkpoint acquires another connection.
            # Follow the local helper call graph, but inspect only executable
            # statements and stop recursion on already visited functions.
            if function_name == "process_checkpoint":
                return True
            if visited is None:
                visited = set()
            if function_name in visited:
                return False
            visited.add(function_name)
            helper_function = storage_functions.get(function_name)
            if helper_function is None:
                return False
            for helper_node in reachable_executable_nodes(helper_function):
                if not isinstance(helper_node, ast.Call) or not isinstance(helper_node.func, ast.Name):
                    continue
                if recovery_helper_replays_checkpoints(helper_node.func.id, visited):
                    return True
            return False

        # Track simple local aliases of the database pool so renaming
        # pool to database_pool cannot bypass the connection-lifetime check.
        recovery_pool_names = {"pool", "db_pool"}
        if recovery_function is not None:
            aliases_changed = True
            while aliases_changed:
                aliases_changed = False
                for alias_node in reachable_executable_nodes(recovery_function):
                    if isinstance(alias_node, ast.Assign):
                        alias_value = alias_node.value
                        alias_targets = alias_node.targets
                    elif isinstance(alias_node, ast.AnnAssign):
                        alias_value = alias_node.value
                        alias_targets = [alias_node.target]
                    else:
                        continue
                    if not isinstance(alias_value, ast.Name) or alias_value.id not in recovery_pool_names:
                        continue
                    for alias_target in alias_targets:
                        for alias_name in ast.walk(alias_target):
                            if (
                                isinstance(alias_name, ast.Name)
                                and isinstance(alias_name.ctx, ast.Store)
                                and alias_name.id not in recovery_pool_names
                            ):
                                recovery_pool_names.add(alias_name.id)
                                aliases_changed = True

        recovery_holds_pool_connection_during_replay = False
        if recovery_function is not None:
            for recovery_node in reachable_executable_nodes(recovery_function):
                if not isinstance(recovery_node, (ast.With, ast.AsyncWith)):
                    continue
                acquires_pool_connection = any(
                    isinstance(item.context_expr, ast.Call)
                    and isinstance(item.context_expr.func, ast.Attribute)
                    and item.context_expr.func.attr == "acquire"
                    and isinstance(item.context_expr.func.value, ast.Name)
                    and item.context_expr.func.value.id in recovery_pool_names
                    for item in recovery_node.items
                )
                if not acquires_pool_connection:
                    continue
                pending_recovery_nodes = list(recovery_node.body)
                while pending_recovery_nodes:
                    nested = pending_recovery_nodes.pop()
                    if isinstance(nested, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                        continue
                    if (
                        isinstance(nested, ast.Await)
                        and isinstance(nested.value, ast.Call)
                        and isinstance(nested.value.func, ast.Name)
                        and nested.value.func.id in storage_functions
                        and recovery_helper_replays_checkpoints(nested.value.func.id)
                    ):
                        recovery_holds_pool_connection_during_replay = True
                        break
                    if isinstance(nested, (ast.For, ast.AsyncFor)):
                        loop_target_names = {
                            target.id
                            for target in ast.walk(nested.target)
                            if isinstance(target, ast.Name)
                        }
                        loop_replays_checkpoint = any(
                            isinstance(call, ast.Call)
                            and isinstance(call.func, ast.Name)
                            and call.func.id == "process_checkpoint"
                            and any(
                                isinstance(argument, ast.Name)
                                and argument.id in loop_target_names
                                for argument in call.args
                            )
                            for call in reachable_executable_nodes(nested)
                        )
                        if loop_replays_checkpoint:
                            recovery_holds_pool_connection_during_replay = True
                            break
                    pending_recovery_nodes.extend(ast.iter_child_nodes(nested))
                if recovery_holds_pool_connection_during_replay:
                    break
        recovery_retry_function = storage_functions.get("recover_checkpoint_loop")
        recovery_retry_nodes = (
            list(reachable_executable_nodes(recovery_retry_function))
            if recovery_retry_function is not None else []
        )
        # The retry delay must run on the normal path before each sweep.
        # A sleep only in the exception handler still permits successful
        # sweeps to spin continuously and overload the database.
        recovery_retry_has_loop = any(
            isinstance(node, ast.While)
            and (
                sleep_indices := [
                    index for index, statement in enumerate(node.body)
                    if isinstance(statement, ast.Expr)
                    and isinstance(statement.value, ast.Await)
                    and isinstance(statement.value.value, ast.Call)
                    and isinstance(statement.value.value.func, ast.Attribute)
                    and statement.value.value.func.attr == "sleep"
                    and statement.value.value.args
                    and isinstance(statement.value.value.args[0], ast.Constant)
                    and type(statement.value.value.args[0].value) in (int, float)
                    and 1 <= statement.value.value.args[0].value <= 60
                ]
            )
            and (
                sweep_indices := [
                    index for index, statement in enumerate(node.body)
                    if any(
                        isinstance(child, ast.Await)
                        and isinstance(child.value, ast.Call)
                        and isinstance(child.value.func, ast.Name)
                        and child.value.func.id == "recover_incomplete_checkpoints"
                        for child in ast.walk(statement)
                    )
                ]
            )
            and min(sleep_indices) < min(sweep_indices)
            for node in recovery_retry_nodes
        )
        # A failed sweep must not terminate the background recovery task.
        # Require the replay await to be inside a try that catches Exception,
        # so transient database/runtime failures are logged/handled and the
        # while-loop can make another attempt.
        recovery_retry_catches_sweep_errors = any(
            isinstance(loop_node, ast.While)
            and any(
                isinstance(try_node, ast.Try)
                and any(
                    isinstance(handler.type, ast.Name)
                    and handler.type.id == "Exception"
                    # A handler that exits or re-raises terminates the retry
                    # loop instead of allowing the next recovery sweep.
                    and not any(
                        isinstance(statement, (ast.Return, ast.Raise, ast.Break, ast.Continue))
                        for statement in reachable_executable_nodes(handler)
                    )
                    for handler in try_node.handlers
                )
                and any(
                    isinstance(body_node, ast.Expr)
                    and isinstance(body_node.value, ast.Await)
                    and isinstance(body_node.value.value, ast.Call)
                    and isinstance(body_node.value.value.func, ast.Name)
                    and body_node.value.value.func.id == "recover_incomplete_checkpoints"
                    for body_node in try_node.body
                )
                for try_node in reachable_executable_nodes(loop_node)
            )
            for loop_node in recovery_retry_nodes
        )
        recovery_retry_started = (
            main_startup_function is not None
            and any(
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "create_task"
                and any(
                    isinstance(argument, ast.Call)
                    and isinstance(argument.func, ast.Name)
                    and argument.func.id == "recover_checkpoint_loop"
                    for argument in node.args
                )
                for node in reachable_executable_nodes(main_startup_function)
            )
        )
        has_checkpoint_recovery_retry = recovery_retry_has_loop and recovery_retry_started
        recovery_task_cleanup_is_safe = False
        if main_startup_function is not None:
            for startup_node in reachable_executable_nodes(main_startup_function):
                if not isinstance(startup_node, ast.Try):
                    continue
                # Inspect only executable statements in finally. ast.walk()
                # also descends into nested helpers that may never be called,
                # allowing dead cleanup code to satisfy the shutdown contract.
                finalbody_nodes = []
                pending_finalbody_nodes = list(startup_node.finalbody)
                while pending_finalbody_nodes:
                    child = pending_finalbody_nodes.pop()
                    if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                        continue
                    finalbody_nodes.append(child)
                    pending_finalbody_nodes.extend(ast.iter_child_nodes(child))
                cancels_recovery_task = any(
                    isinstance(child, ast.Call)
                    and isinstance(child.func, ast.Attribute)
                    and child.func.attr == "cancel"
                    and isinstance(child.func.value, ast.Name)
                    and child.func.value.id == "recovery_task"
                    for child in finalbody_nodes
                )
                awaits_recovery_task_with_cancellation_handler = False
                for cleanup_try in finalbody_nodes:
                    if not isinstance(cleanup_try, ast.Try):
                        continue
                    handles_cancellation = any(
                        (
                            isinstance(handler.type, ast.Attribute)
                            and handler.type.attr == "CancelledError"
                        )
                        or (
                            isinstance(handler.type, ast.Name)
                            and handler.type.id == "CancelledError"
                        )
                        for handler in cleanup_try.handlers
                    )
                    if not handles_cancellation:
                        continue
                    pending_try_body = list(cleanup_try.body)
                    while pending_try_body:
                        protected_node = pending_try_body.pop()
                        if isinstance(
                            protected_node,
                            (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda),
                        ):
                            continue
                        if (
                            isinstance(protected_node, ast.Await)
                            and isinstance(protected_node.value, ast.Name)
                            and protected_node.value.id == "recovery_task"
                        ):
                            awaits_recovery_task_with_cancellation_handler = True
                            break
                        pending_try_body.extend(ast.iter_child_nodes(protected_node))
                    if awaits_recovery_task_with_cancellation_handler:
                        break
                if cancels_recovery_task and awaits_recovery_task_with_cancellation_handler:
                    recovery_task_cleanup_is_safe = True
                    break
        checkpoint_processor = storage_functions.get("process_checkpoint")
        checkpoint_processor_exists = checkpoint_processor is not None
        classifier_call_lines = []
        deduplicator_call_lines = []
        checkpoint_completion_update_lines = []
        checkpoint_claim_lines = []
        checkpoint_completion_owner_parameters = []
        checkpoint_claim_owner_parameters = []
        checkpoint_claim_owner_values = []
        checkpoint_completion_owner_values = []
        checkpoint_claim_event_values = []
        checkpoint_completion_event_values = []
        checkpoint_claim_guard_lines = []
        checkpoint_processor_calls_classifier = False
        checkpoint_processor_calls_deduplicator = False
        checkpoint_processor_marks_processed = False
        checkpoint_processor_has_atomic_claim = False
        checkpoint_claim_precedes_processing = False
        if checkpoint_processor is not None:
            processor_nodes = list(reachable_executable_nodes(checkpoint_processor))
            awaited_processor_call_ids = {
                id(awaited.value)
                for awaited in ast.walk(checkpoint_processor)
                if isinstance(awaited, ast.Await)
                and isinstance(awaited.value, ast.Call)
            }
            for candidate in processor_nodes:
                if isinstance(candidate, ast.If):
                    test = candidate.test
                    if (
                        isinstance(test, ast.Compare)
                        and isinstance(test.left, ast.Name)
                        and test.left.id == "claim"
                        and len(test.ops) == 1
                        and isinstance(test.ops[0], ast.Is)
                        and len(test.comparators) == 1
                        and isinstance(test.comparators[0], ast.Constant)
                        and test.comparators[0].value is None
                    ):
                        pending_guard_nodes = list(candidate.body)
                        has_early_return = False
                        while pending_guard_nodes:
                            guard_node = pending_guard_nodes.pop()
                            if isinstance(guard_node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                                continue
                            if isinstance(guard_node, ast.Return):
                                has_early_return = True
                                break
                            pending_guard_nodes.extend(ast.iter_child_nodes(guard_node))
                        if has_early_return:
                            checkpoint_claim_guard_lines.append(candidate.lineno)
                if isinstance(candidate, ast.Call) and isinstance(candidate.func, ast.Name):
                    if candidate.func.id == "classify_lead":
                        classifier_call_lines.append(candidate.lineno)
                    elif candidate.func.id == "is_duplicate_lead_in_database":
                        deduplicator_call_lines.append(candidate.lineno)
                if (
                    isinstance(candidate, ast.Call)
                    and isinstance(candidate.func, ast.Attribute)
                    and candidate.func.attr in {"execute", "executemany", "fetchrow"}
                    and id(candidate) in awaited_processor_call_ids
                ):
                    sql_node = candidate.args[0] if candidate.args else next(
                        (keyword.value for keyword in candidate.keywords if keyword.arg in {"query", "sql"}),
                        None,
                    )
                    sql = static_sql(sql_node) if sql_node is not None else None
                    if sql is not None:
                        sql = re.sub(r"/\*.*?\*/|--[^\r\n]*", " ", sql, flags=re.DOTALL)
                    claim_set_match = re.search(
                        r"\bset\b(.*?)(?:\bwhere\b)",
                        sql,
                        re.IGNORECASE | re.DOTALL,
                    ) if sql else None
                    claim_set_clause = claim_set_match.group(1) if claim_set_match else ""
                    claim_owner_match = re.search(
                        r"\blease_owner\s*=\s*\$(\d+)",
                        claim_set_clause,
                        re.IGNORECASE,
                    )
                    if (
                        sql
                        and claim_owner_match
                        and re.search(r"\bupdate\s+processing_checkpoints\b", sql, re.IGNORECASE)
                        and re.search(r"\bstate\s*=\s*'processing'", claim_set_clause, re.IGNORECASE)
                        and re.search(r"\blease_until\s*=\s*clock_timestamp\s*\(\s*\)\s*\+", claim_set_clause, re.IGNORECASE)
                        and re.search(r"\bwhere\b[^;]*\bevent_key\s*=\s*\$\d+", sql, re.IGNORECASE)
                        and re.search(r"\bstate\s+in\s*\(\s*'pending'\s*,\s*'processing'", sql, re.IGNORECASE)
                        and re.search(r"\band\s*\(\s*lease_until\s+is\s+null\s+or\s+[^)]*\blease_until\s*<\s*clock_timestamp\s*\(\s*\)\s*\)", sql, re.IGNORECASE)
                        # The claim predicate needs exactly one OR: the
                        # parenthesized NULL-or-expired lease check. Any extra
                        # OR can weaken the guard and admit an active lease.
                        and len(re.findall(r"\bor\b", sql, re.IGNORECASE)) == 1
                        and re.search(r"\breturning\s+event_key\b", sql, re.IGNORECASE)
                    ):
                        checkpoint_claim_lines.append(candidate.lineno)
                        checkpoint_claim_owner_parameters.append(int(claim_owner_match.group(1)))
                        owner_index = int(claim_owner_match.group(1))
                        checkpoint_claim_owner_values.append(
                            candidate.args[owner_index] if len(candidate.args) > owner_index else None
                        )
                        claim_event_match = re.search(r"\bevent_key\s*=\s*\$(\d+)", sql, re.IGNORECASE)
                        if claim_event_match is not None:
                            event_index = int(claim_event_match.group(1))
                            checkpoint_claim_event_values.append(
                                candidate.args[event_index] if len(candidate.args) > event_index else None
                            )
                if not (
                    isinstance(candidate, ast.Call)
                    and isinstance(candidate.func, ast.Attribute)
                    and candidate.func.attr in {"execute", "executemany", "fetchrow"}
                    and id(candidate) in awaited_processor_call_ids
                ):
                    continue
                sql_node = candidate.args[0] if candidate.args else next(
                    (keyword.value for keyword in candidate.keywords if keyword.arg in {"query", "sql"}),
                    None,
                )
                sql = static_sql(sql_node) if sql_node is not None else None
                if sql is not None:
                    sql = re.sub(r"/\*.*?\*/|--[^\r\n]*", " ", sql, flags=re.DOTALL)
                completion_owner_match = re.search(r"\blease_owner\s*=\s*\$(\d+)", sql, re.IGNORECASE) if sql else None
                if (
                    sql
                    and completion_owner_match
                        and re.search(r"\bupdate\s+processing_checkpoints\b", sql, re.IGNORECASE)
                    and re.search(r"\bset\b[^;]*\bstate\s*=", sql)
                    and re.search(r"""['"](?:processed|completed|done)['"]""", sql, re.IGNORECASE)
                    and re.search(r"\bwhere\b(?:(?!\breturning\b)[^;])*\b(?:event_key|message_id|checkpoint_id)\b", sql)
                    and re.search(r"\blease_owner\s*=\s*\$\d+", sql, re.IGNORECASE)
                    and re.search(r"\bstate\s*=\s*[\'\"]processing[\'\"]", sql, re.IGNORECASE)
                    and re.search(r"\blease_until\s*>\s*clock_timestamp\s*\(\s*\)", sql, re.IGNORECASE)
                        and re.search(r"\breturning\s+event_key\b", sql, re.IGNORECASE)
                ):
                    checkpoint_completion_update_lines.append(candidate.lineno)
                    checkpoint_completion_owner_parameters.append(int(completion_owner_match.group(1)))
                    owner_index = int(completion_owner_match.group(1))
                    checkpoint_completion_owner_values.append(
                        candidate.args[owner_index] if len(candidate.args) > owner_index else None
                    )
                    completion_event_match = re.search(r"\bevent_key\s*=\s*\$(\d+)", sql, re.IGNORECASE)
                    if completion_event_match is not None:
                        event_index = int(completion_event_match.group(1))
                        checkpoint_completion_event_values.append(
                            candidate.args[event_index] if len(candidate.args) > event_index else None
                        )
            if checkpoint_claim_lines:
                claim_line = min(checkpoint_claim_lines)
                checkpoint_processor_has_atomic_claim = True
                checkpoint_claim_precedes_processing = (
                    bool(classifier_call_lines)
                    and bool(deduplicator_call_lines)
                    and claim_line < min(classifier_call_lines)
                    and claim_line < min(deduplicator_call_lines)
                )
            if checkpoint_completion_update_lines:
                completion_line = min(checkpoint_completion_update_lines)
                checkpoint_processor_marks_processed = True
                checkpoint_processor_calls_classifier = any(
                    line < completion_line for line in classifier_call_lines
                )
                checkpoint_processor_calls_deduplicator = any(
                    line < completion_line for line in deduplicator_call_lines
                )
        checkpoint_completion_is_atomic_with_lead = False
        checkpoint_completion_result_checked_in_transaction = False
        if checkpoint_processor is not None:
            for context in processor_nodes:
                if not isinstance(context, (ast.With, ast.AsyncWith)):
                    continue
                is_transaction = any(
                    isinstance(item.context_expr, ast.Call)
                    and isinstance(item.context_expr.func, ast.Attribute)
                    and item.context_expr.func.attr == "transaction"
                    for item in context.items
                )
                if not is_transaction:
                    continue
                transaction_connection_names = {
                    item.context_expr.func.value.id
                    for item in context.items
                    if isinstance(item.context_expr, ast.Call)
                    and isinstance(item.context_expr.func, ast.Attribute)
                    and item.context_expr.func.attr == "transaction"
                    and isinstance(item.context_expr.func.value, ast.Name)
                }
                transaction_sql = []
                transaction_calls = []
                reachable_transaction_nodes = list(reachable_executable_nodes(context))
                awaited_transaction_call_ids = {
                    id(awaited.value)
                    for awaited in reachable_transaction_nodes
                    if isinstance(awaited, ast.Await)
                    and isinstance(awaited.value, ast.Call)
                }
                for child in reachable_transaction_nodes:
                    if (
                        isinstance(child, ast.Call)
                        and isinstance(child.func, ast.Attribute)
                        and isinstance(child.func.value, ast.Name)
                        and child.func.value.id in transaction_connection_names
                        and id(child) in awaited_transaction_call_ids
                    ):
                        if child.func.attr in {"execute", "executemany", "fetchrow"} and child.args:
                            query = static_sql(child.args[0])
                            if query is not None:
                                query = re.sub(r"/\*.*?\*/|--[^\r\n]*", " ", query, flags=re.DOTALL)
                            if query:
                                transaction_sql.append(query)
                                transaction_calls.append((query, child))
                expected_owner_value = checkpoint_claim_owner_values[0] if checkpoint_claim_owner_values else None
                def is_checkpoint_event_key_argument(argument):
                    return (
                        isinstance(argument, ast.Subscript)
                        and isinstance(argument.value, ast.Name)
                        and argument.value.id == "checkpoint"
                        and isinstance(argument.slice, ast.Constant)
                        and argument.slice.value == "event_key"
                    )
                guarded_lead_insert = any(
                    re.search(r"\binsert\s+into\s+leads\b", query, re.IGNORECASE)
                    and re.search(r"\bwhere\s+exists\s*\(\s*select\s+1\s+from\s+processing_checkpoints\b", query, re.IGNORECASE)
                    and re.search(r"\bwhere\b(?:(?!\breturning\b)[^;])*\b(?:event_key|message_id|checkpoint_id)\b", query, re.IGNORECASE)
                    and (owner_match := re.search(r"\blease_owner\s*=\s*\$(\d+)", query, re.IGNORECASE)) is not None
                    and expected_owner_value is not None
                    and len(call.args) > int(owner_match.group(1))
                    and ast.dump(call.args[int(owner_match.group(1))]) == ast.dump(expected_owner_value)
                    and (event_match := re.search(r"\bevent_key\s*=\s*\$(\d+)", query, re.IGNORECASE)) is not None
                    and len(call.args) > int(event_match.group(1))
                    and is_checkpoint_event_key_argument(call.args[int(event_match.group(1))])
                    and re.search(r"\blease_until\s*>\s*clock_timestamp\s*\(\s*\)", query, re.IGNORECASE)
                    for query, call in transaction_calls
                )
                fenced_completion_calls = [
                    (query, call)
                    for query, call in transaction_calls
                    if (
                        re.search(r"\bupdate\s+processing_checkpoints\b", query, re.IGNORECASE)
                        and re.search(r"\bset\b[^;]*\bstate\s*=", query, re.IGNORECASE)
                        and any(value in query.lower() for value in ("'processed'", "'completed'", "'done'"))
                        and re.search(r"\bwhere\b(?:(?!\breturning\b)[^;])*\bevent_key\b", query, re.IGNORECASE)
                        and (completion_event_match := re.search(r"\bevent_key\s*=\s*\$(\d+)", query, re.IGNORECASE)) is not None
                        and len(call.args) > int(completion_event_match.group(1))
                        and is_checkpoint_event_key_argument(call.args[int(completion_event_match.group(1))])
                        and (completion_owner_match := re.search(r"\blease_owner\s*=\s*\$(\d+)", query, re.IGNORECASE)) is not None
                        and expected_owner_value is not None
                        and len(call.args) > int(completion_owner_match.group(1))
                        and ast.dump(call.args[int(completion_owner_match.group(1))]) == ast.dump(expected_owner_value)
                        and re.search(r"\blease_until\s*>\s*clock_timestamp\s*\(\s*\)", query, re.IGNORECASE)
                        and re.search(r"\breturning\s+event_key\b", query, re.IGNORECASE)
                    )
                ]
                fenced_completion = bool(fenced_completion_calls)
                transaction_completion_result_names = set()
                transaction_nodes = reachable_transaction_nodes
                for candidate in transaction_nodes:
                    if not isinstance(candidate, (ast.Assign, ast.AnnAssign)):
                        continue
                    value = candidate.value
                    awaited_calls = [
                        node.value for node in ast.walk(value)
                        if isinstance(node, ast.Await)
                        and isinstance(node.value, ast.Call)
                        and isinstance(node.value.func, ast.Attribute)
                        and node.value.func.attr == "fetchrow"
                        and node.value.args
                    ]
                    if not any(
                        call is fenced_call
                        for call in awaited_calls
                        for _, fenced_call in fenced_completion_calls
                    ):
                        continue
                    targets = candidate.targets if isinstance(candidate, ast.Assign) else [candidate.target]
                    for target in targets:
                        transaction_completion_result_names.update(
                            node.id for node in ast.walk(target)
                            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)
                        )
                transaction_completion_result_checked = any(
                    isinstance(candidate, ast.If)
                    and isinstance(candidate.test, ast.Compare)
                    and isinstance(candidate.test.left, ast.Name)
                    and candidate.test.left.id in transaction_completion_result_names
                    and len(candidate.test.ops) == 1
                    and isinstance(candidate.test.ops[0], ast.Is)
                    and len(candidate.test.comparators) == 1
                    and isinstance(candidate.test.comparators[0], ast.Constant)
                    and candidate.test.comparators[0].value is None
                    and any(
                        isinstance(statement, ast.Raise)
                        for statement in candidate.body
                    )
                    for candidate in transaction_nodes
                )
                if guarded_lead_insert and fenced_completion and transaction_completion_result_checked:
                    checkpoint_completion_is_atomic_with_lead = True
                    checkpoint_completion_result_checked_in_transaction = True
                    break
        completion_without_live_lease = any(
            isinstance(candidate, ast.Call)
            and isinstance(candidate.func, ast.Attribute)
            and candidate.func.attr in {"execute", "executemany", "fetchrow"}
            and candidate.args
            and (sql := static_sql(candidate.args[0]))
             and re.search(r"\bupdate\s+processing_checkpoints\b", sql, re.IGNORECASE)
             and re.search(r"""\bset\b[^;]*\bstate\s*=\s*['"](?:processed|completed|done)['"]""", sql, re.IGNORECASE)
            and re.search(r"\blease_owner\s*=\s*\$\d+", sql, re.IGNORECASE)
            and not re.search(r"\blease_until\s*>\s*clock_timestamp\s*\(\s*\)", sql, re.IGNORECASE)
            for candidate in processor_nodes
        ) if checkpoint_processor is not None else False
        if checkpoint_processor_exists and not checkpoint_completion_is_atomic_with_lead:
            errors.append(
                "Запис ліда та завершення контрольної точки мають бути в одній транзакції, із перевіркою чинного lease перед записом і fenced UPDATE ... RETURNING."
            )
        if checkpoint_processor_exists and checkpoint_completion_update_lines and not checkpoint_completion_result_checked_in_transaction:
            errors.append(
                "process_checkpoint(checkpoint) має перевіряти результат fenced UPDATE всередині тієї самої транзакції; якщо RETURNING не повернув рядок, потрібно підняти виняток до виходу з транзакції, щоб відкотити вставку ліда."
            )
        if checkpoint_processor_exists and completion_without_live_lease:
            errors.append(
                "Завершення контрольної точки має вимагати lease_until > clock_timestamp(), щоб прострочений worker не міг позначити подію обробленою."
            )
        replays_each_checkpoint = False
        if recovery_function is not None:
            for loop in reachable_executable_nodes(recovery_function):
                if not isinstance(loop, (ast.For, ast.AsyncFor)):
                    continue
                loop_target_names = {
                    node.id for node in ast.walk(loop.target)
                    if isinstance(node, ast.Name)
                }
                if not loop_target_names:
                    continue
                for candidate in reachable_executable_nodes(loop):
                    if (
                        isinstance(candidate, ast.Call)
                        and isinstance(candidate.func, ast.Name)
                        and candidate.func.id == "process_checkpoint"
                        and any(
                            isinstance(argument, ast.Name)
                            and argument.id in loop_target_names
                            for argument in candidate.args
                        )
                    ):
                        replays_each_checkpoint = True
                        break
                if replays_each_checkpoint:
                    break
        has_lead_idempotency = any(
            re.search(r"\bcreate\s+table\b[^;]*\bleads\b", sql)
            and ("primary key" in sql or "unique" in sql)
            for sql in startup_sql
        )
        has_checkpoint_idempotency = any(
            re.search(r"\bcreate\s+table\b[^;]*\bprocessing_checkpoints\b", sql)
            and ("primary key" in sql or "unique" in sql)
            for sql in startup_sql
        )
        has_idempotent_lead_insert = any(
            re.search(r"\binsert\s+into\s+leads\b", sql)
            and "on conflict" in sql
            for sql in message_sql
        )
        has_idempotent_checkpoint_write = any(
            re.search(r"\binsert\s+into\s+processing_checkpoints\b", sql)
            and "on conflict" in sql
            for sql in message_sql
        )
        message_reachable_names = set()
        pending_message_names = ["on_message"]
        while pending_message_names:
            current_name = pending_message_names.pop()
            if current_name in message_reachable_names:
                continue
            message_reachable_names.add(current_name)
            function = storage_functions.get(current_name)
            if function is None:
                continue
            for call in reachable_executable_nodes(function):
                if (
                    isinstance(call, ast.Call)
                    and isinstance(call.func, ast.Name)
                    and call.func.id in storage_functions
                    and call.func.id not in message_reachable_names
                ):
                    pending_message_names.append(call.func.id)
        atomic_message_persistence = False
        for function_name in message_reachable_names:
            function = storage_functions.get(function_name)
            if function is None:
                continue
            # The original event payload and pending checkpoint must be
            # committed together before processing starts. Lead insertion is
            # checked separately with the fenced checkpoint completion below.
            pending_scope = list(function.body)
            while pending_scope:
                context = pending_scope.pop()
                if isinstance(context, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                    continue
                if isinstance(context, (ast.With, ast.AsyncWith)):
                    transaction_context = any(
                        isinstance(item.context_expr, ast.Call)
                        and isinstance(item.context_expr.func, ast.Attribute)
                        and item.context_expr.func.attr == "transaction"
                        for item in context.items
                    )
                    if transaction_context:
                        transaction_connection_names = {
                            item.context_expr.func.value.id
                            for item in context.items
                            if isinstance(item.context_expr, ast.Call)
                            and isinstance(item.context_expr.func, ast.Attribute)
                            and item.context_expr.func.attr == "transaction"
                            and isinstance(item.context_expr.func.value, ast.Name)
                        }
                        awaited_transaction_call_ids = {
                            id(awaited.value)
                            for awaited in ast.walk(context)
                            if isinstance(awaited, ast.Await)
                            and isinstance(awaited.value, ast.Call)
                        }
                        transaction_sql = []
                        pending_nodes = list(context.body)
                        while pending_nodes:
                            node = pending_nodes.pop()
                            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                                continue
                            if (
                                isinstance(node, ast.Call)
                                and isinstance(node.func, ast.Attribute)
                                and isinstance(node.func.value, ast.Name)
                                and node.func.value.id in transaction_connection_names
                                and id(node) in awaited_transaction_call_ids
                            ):
                                if node.func.attr in {"execute", "executemany"}:
                                    sql_node = node.args[0] if node.args else next(
                                        (keyword.value for keyword in node.keywords if keyword.arg in {"query", "sql"}),
                                        None,
                                    )
                                    if sql_node is not None:
                                        sql = static_sql(sql_node)
                                        if sql:
                                            transaction_sql.append(sql)
                            pending_nodes.extend(ast.iter_child_nodes(node))
                        if any(
                            re.search(r"\binsert\s+into\s+processing_checkpoints\b", sql, re.IGNORECASE)
                            and re.search(r"\b(?:content|payload|message_content|event_payload)\b", sql, re.IGNORECASE)
                            for sql in transaction_sql
                        ):
                            atomic_message_persistence = True
                            break
                pending_scope.extend(ast.iter_child_nodes(context))
            if atomic_message_persistence:
                break
        dedupe_function = storage_functions.get("is_duplicate_lead_in_database")
        dedupe_has_database_lookup = False
        dedupe_lookup_parameter = (
            dedupe_function.args.args[0].arg
            if dedupe_function is not None and dedupe_function.args.args
            else None
        )
        if dedupe_function is not None and dedupe_lookup_parameter is not None:
            for candidate in reachable_executable_nodes(dedupe_function):
                if not (isinstance(candidate, ast.Call) and isinstance(candidate.func, ast.Attribute)):
                    continue
                if candidate.func.attr not in {"fetch", "fetchrow", "fetchval"}:
                    continue
                sql_node = candidate.args[0] if candidate.args else next(
                    (keyword.value for keyword in candidate.keywords if keyword.arg in {"query", "sql"}),
                    None,
                )
                sql = static_sql(sql_node) if sql_node is not None else ""
                lookup_match = re.search(
                    r"\b(?:dedupe_key|lead_fingerprint)\s*=\s*\$(\d+)",
                    sql,
                    re.IGNORECASE,
                )
                if (
                    re.search(r"\bselect\b", sql, re.IGNORECASE)
                    and re.search(r"\bfrom\s+leads\b", sql, re.IGNORECASE)
                    and lookup_match is not None
                ):
                    argument_index = int(lookup_match.group(1))
                    if (
                        argument_index >= 1
                        and argument_index < len(candidate.args)
                        and isinstance(candidate.args[argument_index], ast.Name)
                        and candidate.args[argument_index].id == dedupe_lookup_parameter
                    ):
                        dedupe_has_database_lookup = True
                        break
        processor_awaits_database_dedupe = False
        processor_database_dedupe_line = None
        processor_derives_dedupe_key_from_content = False
        processor_dedupe_key_line = None
        processor_inserts_same_dedupe_key = False
        processor_lead_insert_line = None
        processor_completion_line = None
        if checkpoint_processor is not None:
            processor_nodes_for_dedupe = list(reachable_executable_nodes(checkpoint_processor))
            processor_completion_line = min(
                (
                    candidate.lineno
                    for candidate in processor_nodes_for_dedupe
                    if isinstance(candidate, ast.Call)
                    and isinstance(candidate.func, ast.Attribute)
                    and candidate.func.attr in {"execute", "executemany", "fetchrow"}
                    and candidate.args
                    and (completion_sql := static_sql(candidate.args[0]))
                        and re.search(r"\bupdate\s+processing_checkpoints\b", completion_sql, re.IGNORECASE)
                        and re.search(r"""\bset\b[^;]*\bstate\s*=\s*['"](?:processed|completed|done)['"]""", completion_sql, re.IGNORECASE)
                ),
                default=None,
            )
            for candidate in processor_nodes_for_dedupe:
                if not isinstance(candidate, ast.Await) or not isinstance(candidate.value, ast.Call):
                    continue
                call = candidate.value
                if (
                    isinstance(call.func, ast.Name)
                    and call.func.id == "is_duplicate_lead_in_database"
                    and call.args
                    and isinstance(call.args[0], ast.Name)
                    and call.args[0].id == "dedupe_key"
                ):
                    processor_awaits_database_dedupe = True
                    processor_database_dedupe_line = candidate.lineno
                    break

            dedupe_key_assignment_count = 0
            valid_dedupe_key_assignment = False
            for candidate in processor_nodes_for_dedupe:
                value = None
                targets = []
                if isinstance(candidate, ast.Assign):
                    value = candidate.value
                    for target in candidate.targets:
                        targets.extend(
                            node.id for node in ast.walk(target)
                            if isinstance(node, ast.Name)
                        )
                elif isinstance(candidate, ast.AnnAssign):
                    value = candidate.value
                    targets.extend(
                        node.id for node in ast.walk(candidate.target)
                        if isinstance(node, ast.Name)
                    )
                elif isinstance(candidate, ast.AugAssign):
                    if isinstance(candidate.target, ast.Name):
                        targets.append(candidate.target.id)
                if "dedupe_key" not in targets:
                    continue
                dedupe_key_assignment_count += 1
                if isinstance(candidate, (ast.Assign, ast.AnnAssign)):
                    processor_dedupe_key_line = candidate.lineno
                if (
                    not isinstance(value, ast.Call)
                    or not isinstance(value.func, ast.Name)
                    or value.func.id != "build_dedupe_key"
                    or not value.args
                ):
                    continue
                content_argument = value.args[0]
                if any(
                    isinstance(node, ast.Subscript)
                    and isinstance(node.value, ast.Name)
                    and node.value.id == "checkpoint"
                    and isinstance(node.slice, ast.Constant)
                    and node.slice.value == "content"
                    for node in ast.walk(content_argument)
                ):
                    valid_dedupe_key_assignment = True
            processor_derives_dedupe_key_from_content = (
                dedupe_key_assignment_count == 1
                and valid_dedupe_key_assignment
            )

            for candidate in processor_nodes_for_dedupe:
                if not (
                    isinstance(candidate, ast.Call)
                    and isinstance(candidate.func, ast.Attribute)
                    and candidate.func.attr in {"execute", "executemany"}
                    and candidate.args
                ):
                    continue
                sql = static_sql(candidate.args[0])
                if not sql:
                    continue
                insert_match = re.search(
                    r"\binsert\s+into\s+leads\s*\(([^)]*)\)\s*select\s+(.*?)(?:\s+where\b|\s+on\s+conflict\b|$)",
                    sql,
                    re.IGNORECASE | re.DOTALL,
                )
                if insert_match is None:
                    continue
                columns = [column.strip().strip('"').casefold() for column in insert_match.group(1).split(",")]
                key_column = next(
                    (name for name in ("dedupe_key", "lead_fingerprint") if name in columns),
                    None,
                )
                if key_column is None:
                    continue
                values = [value.strip() for value in insert_match.group(2).split(",")]
                key_value_index = columns.index(key_column)
                if key_value_index >= len(values):
                    continue
                parameter_match = re.fullmatch(r"\$(\d+)", values[key_value_index])
                if parameter_match is None:
                    continue
                argument_index = int(parameter_match.group(1))
                if (
                    argument_index >= 1
                    and argument_index < len(candidate.args)
                    and isinstance(candidate.args[argument_index], ast.Name)
                    and candidate.args[argument_index].id == "dedupe_key"
                ):
                    processor_inserts_same_dedupe_key = True
                    processor_lead_insert_line = candidate.lineno
                    break

        processor_dedupe_operations_in_order = (
            processor_dedupe_key_line is not None
            and processor_database_dedupe_line is not None
            and processor_lead_insert_line is not None
            and processor_completion_line is not None
            and processor_dedupe_key_line < processor_database_dedupe_line
            < processor_lead_insert_line < processor_completion_line
        )
        dedupe_builder_is_normalized_content_hash = False
        dedupe_builder = storage_functions.get("build_dedupe_key")
        if dedupe_builder is not None:
            builder_arguments = [
                argument.arg for argument in dedupe_builder.args.args
            ]
            content_parameter = builder_arguments[0] if builder_arguments else None
            normalized_names = set()
            for candidate in reachable_executable_nodes(dedupe_builder):
                value = None
                targets = []
                if isinstance(candidate, ast.Assign):
                    value = candidate.value
                    for target in candidate.targets:
                        targets.extend(
                            node.id for node in ast.walk(target)
                            if isinstance(node, ast.Name)
                        )
                elif isinstance(candidate, ast.AnnAssign):
                    value = candidate.value
                    targets.extend(
                        node.id for node in ast.walk(candidate.target)
                        if isinstance(node, ast.Name)
                    )
                if not isinstance(value, ast.Call) or not isinstance(value.func, ast.Attribute):
                    continue
                if value.func.attr != "normalize" or len(value.args) < 2:
                    continue
                if not (
                    isinstance(value.args[0], ast.Constant)
                    and value.args[0].value == "NFKC"
                ):
                    continue
                normalized_expression = value.args[1]
                normalized_nodes = list(ast.walk(normalized_expression))
                has_casefold = any(
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "casefold"
                    for node in normalized_nodes
                )
                has_split = any(
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "split"
                    for node in normalized_nodes
                )
                has_join = any(
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "join"
                    for node in normalized_nodes
                )
                has_content_input = content_parameter is not None and any(
                    isinstance(node, ast.Name) and node.id == content_parameter
                    for node in normalized_nodes
                )
                if has_casefold and has_split and has_join and has_content_input:
                    normalized_names.update(targets)
            normalized_assignment_counts = {name: 0 for name in normalized_names}
            for candidate in reachable_executable_nodes(dedupe_builder):
                assigned_names = []
                if isinstance(candidate, ast.Assign):
                    for target in candidate.targets:
                        assigned_names.extend(
                            node.id for node in ast.walk(target)
                            if isinstance(node, ast.Name)
                        )
                elif isinstance(candidate, (ast.AnnAssign, ast.AugAssign)):
                    assigned_names.extend(
                        node.id for node in ast.walk(candidate.target)
                        if isinstance(node, ast.Name)
                    )
                for name in normalized_names:
                    if name in assigned_names:
                        normalized_assignment_counts[name] += 1
            normalized_values_are_not_reassigned = (
                bool(normalized_names)
                and all(count == 1 for count in normalized_assignment_counts.values())
            )
            for candidate in reachable_executable_nodes(dedupe_builder):
                if not isinstance(candidate, ast.Return) or candidate.value is None:
                    continue
                return_nodes = list(ast.walk(candidate.value))
                has_hash = any(
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr in {"sha256", "sha3_256", "blake2b", "blake2s"}
                    for node in return_nodes
                )
                has_hex_digest = any(
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "hexdigest"
                    for node in return_nodes
                )
                uses_normalized_value = any(
                    isinstance(node, ast.Name) and node.id in normalized_names
                    for node in return_nodes
                )
                if (
                    has_hash
                    and has_hex_digest
                    and uses_normalized_value
                    and normalized_values_are_not_reassigned
                ):
                    dedupe_builder_is_normalized_content_hash = True
                    break
        has_unique_lead_dedupe_key = any(
            re.search(r"\bcreate\s+table\b[^;]*\bleads\b", sql, re.IGNORECASE)
            and re.search(r"\b(?:dedupe_key|lead_fingerprint)\b[^,;]*\bunique\b|\bunique\s*\(\s*(?:dedupe_key|lead_fingerprint)\s*\)", sql, re.IGNORECASE)
            for sql in startup_sql
        )
        if not (
            dedupe_has_database_lookup
            and processor_awaits_database_dedupe
            and processor_derives_dedupe_key_from_content
            and processor_inserts_same_dedupe_key
            and processor_dedupe_operations_in_order
            and dedupe_builder_is_normalized_content_hash
            and has_unique_lead_dedupe_key
        ):
            errors.append(
                "Bot 2 має будувати dedupe_key як нормалізований хеш вмісту checkpoint['content'] (NFKC, casefold і згортання пробілів), передавати саме цей ключ у PostgreSQL SELECT та INSERT і забезпечувати UNIQUE-обмеження; event_key/message_id не є ключем дедуплікації."
            )
        has_review_update = any(
            re.search(r"\bupdate\s+leads\s+set\b", sql)
            and ("review_decision" in sql or "review" in sql)
            and ("reviewed_by" in sql or "moderator" in sql or "reviewer" in sql)
            for sql in moderator_sql
        )
        if not has_schema_creation:
            errors.append(
                "Bot 2 має створювати схему PostgreSQL під час ініціалізації."
            )
        if not has_lead_insert:
            errors.append(
                "Обробник Discord-повідомлень має викликати реальне збереження лідів через INSERT INTO leads."
            )
        if not has_checkpoint_table or not has_checkpoint_write:
            errors.append(
                "Bot 2 має створювати processing_checkpoints і записувати контрольні точки з обробника повідомлень."
            )
        if not has_pending_checkpoint_insert:
            errors.append(
                "Bot 2 має створювати кожну нову контрольну точку в незавершеному стані pending/processing, а не одразу позначати її завершеною."
            )
        if not has_startup_checkpoint_recovery:
            errors.append(
                "Bot 2 має під час запуску знаходити незавершені processing_checkpoints для безпечного відновлення після перезапуску."
            )
        elif not has_expired_checkpoint_recovery_filter:
            errors.append(
                "recover_incomplete_checkpoints() має вибирати pending checkpoint і лише processing checkpoint із відсутньою або простроченою lease, а не сканувати активні lease."
            )
        if recovery_holds_pool_connection_during_replay:
            errors.append(
                "recover_incomplete_checkpoints() не повинна утримувати pool.acquire() під час replay: спочатку отримай checkpoint через pool.fetch(), відпусти з'єднання, потім викликай process_checkpoint(), щоб уникнути deadlock при вичерпанні пулу."
            )
        if has_startup_checkpoint_recovery and not has_checkpoint_recovery_retry:
            errors.append(
                "Bot 2 має запускати фоновий recovery loop із повторним пошуком pending/прострочених checkpoint після пропуску активної чужої lease; цикл повинен мати паузу та запускатися через asyncio.create_task до bot.start()."
            )
        if (
            has_startup_checkpoint_recovery
            and recovery_retry_has_loop
            and not recovery_retry_catches_sweep_errors
        ):
            errors.append(
                "recover_checkpoint_loop() має перехоплювати Exception навколо кожного recovery sweep, щоб тимчасова помилка одного проходу не зупинила всі наступні спроби відновлення."
            )
        if has_checkpoint_recovery_retry and not recovery_task_cleanup_is_safe:
            errors.append(
                "main() має скасовувати recovery_task і await-ити її у finally, обробляючи asyncio.CancelledError під час завершення бота."
            )
        if not recovery_function_is_startup_reachable:
            errors.append(
                "main() має викликати recover_incomplete_checkpoints() до запуску приймання нових повідомлень."
            )
        elif not recovery_runs_before_gateway:
            errors.append(
                "main() має await-ити recover_incomplete_checkpoints() і завершити відновлення до bot.start(), щоб нові повідомлення не оброблялися паралельно зі startup recovery."
            )
        if not checkpoint_processor_exists:
            errors.append(
                "Bot 2 має реалізувати process_checkpoint(checkpoint) для відновлення незавершених подій."
            )
        if checkpoint_processor_exists and not checkpoint_processor_marks_processed:
            errors.append(
                "process_checkpoint(checkpoint) має після успішної обробки позначати контрольну точку як processed/completed у PostgreSQL."
            )
        if checkpoint_processor_exists and not checkpoint_processor_has_atomic_claim:
            errors.append(
                "process_checkpoint(checkpoint) має атомарно захоплювати pending або прострочену processing-контрольну точку через умовний UPDATE ... RETURNING із lease_until."
            )
        if checkpoint_processor_exists and checkpoint_processor_has_atomic_claim and not checkpoint_claim_precedes_processing:
            errors.append(
                "process_checkpoint(checkpoint) має захопити контрольну точку з lease_owner до класифікації та перевірки дублікатів."
            )
        if checkpoint_processor_exists and checkpoint_processor_has_atomic_claim and (
            not checkpoint_claim_guard_lines
            or min(checkpoint_claim_guard_lines) >= min(classifier_call_lines or [float("inf")])
        ):
            errors.append(
                "process_checkpoint(checkpoint) має припиняти обробку через return, якщо атомарне захоплення повернуло None."
            )
        if checkpoint_processor_exists and checkpoint_completion_update_lines and (
            not checkpoint_claim_owner_parameters
            or not checkpoint_completion_owner_parameters
            or checkpoint_claim_owner_parameters[0] != checkpoint_completion_owner_parameters[0]
        ):
            errors.append(
                "process_checkpoint(checkpoint) має використовувати той самий параметр lease_owner під час захоплення та завершення контрольної точки."
            )
        heartbeat_function = storage_functions.get("renew_checkpoint_lease")
        heartbeat_nodes = list(reachable_executable_nodes(heartbeat_function)) if heartbeat_function is not None else []
        heartbeat_has_loop = any(isinstance(node, (ast.While, ast.AsyncFor, ast.For)) for node in heartbeat_nodes)
        heartbeat_has_sleep = any(
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "sleep"
            for node in heartbeat_nodes
        )
        # The delay must be awaited as a direct loop-body statement before
        # the renewal query. A sleep hidden only in an error handler still
        # allows the successful path to spin on PostgreSQL without a pause.
        heartbeat_sleep_within_safe_window = any(
            isinstance(loop_node, (ast.While, ast.AsyncFor, ast.For))
            and (
                renewal_indices := [
                    index for index, statement in enumerate(loop_node.body)
                    if any(
                        isinstance(child, ast.Call)
                        and isinstance(child.func, ast.Attribute)
                        and child.func.attr == "fetchrow"
                        for child in ast.walk(statement)
                    )
                ]
            )
            and any(
                index < min(renewal_indices)
                and isinstance(statement, ast.Expr)
                and isinstance(statement.value, ast.Await)
                and isinstance(statement.value.value, ast.Call)
                and isinstance(statement.value.value.func, ast.Attribute)
                and statement.value.value.func.attr == "sleep"
                and statement.value.value.args
                and isinstance(statement.value.value.args[0], ast.Constant)
                and isinstance(statement.value.value.args[0].value, (int, float))
                and 0 < statement.value.value.args[0].value <= 60
                for index, statement in enumerate(loop_node.body)
            )
            for loop_node in heartbeat_nodes
            if isinstance(loop_node, (ast.While, ast.AsyncFor, ast.For))
        )
        heartbeat_signals_loss = any(
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "set"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "lease_lost"
            for node in heartbeat_nodes
        )
        def executable_handler_nodes(handler):
            # Reuse the validator's control-flow-aware traversal so a signal
            # hidden behind an unreachable branch cannot satisfy this guard.
            yield from reachable_executable_nodes(
                ast.AsyncFunctionDef(body=handler.body)
            )

        heartbeat_handles_errors = any(
            isinstance(node, ast.Try)
            and any(
                isinstance(child, ast.Call)
                and isinstance(child.func, ast.Attribute)
                and child.func.attr == "set"
                and isinstance(child.func.value, ast.Name)
                and child.func.value.id == "lease_lost"
                for child in executable_handler_nodes(handler)
            )
            for node in heartbeat_nodes
            if isinstance(node, ast.Try)
            for handler in node.handlers
        )
        heartbeat_checks_lost_lease = any(
            isinstance(node, ast.If)
            and isinstance(node.test, ast.Compare)
            and isinstance(node.test.left, ast.Name)
            and node.test.left.id == "renewed"
            and len(node.test.ops) == 1
            and isinstance(node.test.ops[0], ast.Is)
            and len(node.test.comparators) == 1
            and isinstance(node.test.comparators[0], ast.Constant)
            and node.test.comparators[0].value is None
            and any(
                isinstance(child, ast.Call)
                and isinstance(child.func, ast.Attribute)
                and child.func.attr == "set"
                and isinstance(child.func.value, ast.Name)
                and child.func.value.id == "lease_lost"
                for statement in node.body
                for child in executable_handler_nodes(
                    ast.ExceptHandler(body=[statement])
                )
            )
            for node in heartbeat_nodes
        )
        heartbeat_has_fenced_update = False
        heartbeat_sql_binds_event_and_owner = False
        if heartbeat_function is not None:
            awaited_heartbeat_call_ids = {
                id(awaited.value)
                for awaited in ast.walk(heartbeat_function)
                if isinstance(awaited, ast.Await)
                and isinstance(awaited.value, ast.Call)
            }
            heartbeat_parameters = [
                argument.arg for argument in heartbeat_function.args.args
            ]
            heartbeat_event_parameter = heartbeat_parameters[0] if heartbeat_parameters else None
            heartbeat_owner_parameter = heartbeat_parameters[1] if len(heartbeat_parameters) > 1 else None
            for node in heartbeat_nodes:
                if not (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "fetchrow"
                    and id(node) in awaited_heartbeat_call_ids
                ):
                    continue
                sql_node = node.args[0] if node.args else None
                heartbeat_sql = static_sql(sql_node) if sql_node is not None else ""
                if heartbeat_sql:
                    heartbeat_sql = re.sub(r"/\*.*?\*/|--[^\r\n]*", " ", heartbeat_sql, flags=re.DOTALL)
                event_match = re.search(
                    r"\bevent_key\s*=\s*\$(\d+)", heartbeat_sql, re.IGNORECASE
                )
                owner_match = re.search(
                    r"\blease_owner\s*=\s*\$(\d+)", heartbeat_sql, re.IGNORECASE
                )
                event_argument = (
                    node.args[int(event_match.group(1))]
                    if event_match is not None and len(node.args) > int(event_match.group(1))
                    else None
                )
                owner_argument = (
                    node.args[int(owner_match.group(1))]
                    if owner_match is not None and len(node.args) > int(owner_match.group(1))
                    else None
                )
                heartbeat_set_match = re.search(
                    r"\bset\b(.*?)(?:\bwhere\b)",
                    heartbeat_sql,
                    re.IGNORECASE | re.DOTALL,
                )
                if (
                    heartbeat_sql
                    and re.search(r"\bupdate\s+processing_checkpoints\b", heartbeat_sql, re.IGNORECASE)
                    and heartbeat_set_match is not None
                    and re.search(
                        r"\blease_until\s*=\s*clock_timestamp\s*\(\s*\)\s*\+",
                        heartbeat_set_match.group(1),
                        re.IGNORECASE,
                    )
                    and event_match is not None
                    and owner_match is not None
                    and re.search(r"\bstate\s*=\s*'processing'", heartbeat_sql, re.IGNORECASE)
                    and re.search(r"\blease_until\s*>\s*clock_timestamp\s*\(\s*\)", heartbeat_sql, re.IGNORECASE)
                     and re.search(r"\breturning\s+event_key\b", heartbeat_sql, re.IGNORECASE)
                ):
                    heartbeat_has_fenced_update = True
                    heartbeat_sql_binds_event_and_owner = (
                        heartbeat_event_parameter is not None
                        and heartbeat_owner_parameter is not None
                        and isinstance(event_argument, ast.Name)
                        and event_argument.id == heartbeat_event_parameter
                        and isinstance(owner_argument, ast.Name)
                        and owner_argument.id == heartbeat_owner_parameter
                    )
                    if heartbeat_sql_binds_event_and_owner:
                        break
        processor_starts_heartbeat = False
        processor_starts_heartbeat_for_claimed_event = False
        processor_starts_heartbeat_after_claim = False
        if checkpoint_processor is not None:
            processor_nodes_for_heartbeat = list(reachable_executable_nodes(checkpoint_processor))
            # Reuse the already validated atomic-claim locations. A second,
            # weaker SQL parser here can reject valid parameterized/aliased
            # connection calls and drift from the canonical claim contract.
            claim_call_lines = checkpoint_claim_lines
            claim_guard_lines_for_heartbeat = [
                line for line in checkpoint_claim_guard_lines
            ]
            expected_claim_owner = (
                checkpoint_claim_owner_values[0].id
                if checkpoint_claim_owner_values
                and isinstance(checkpoint_claim_owner_values[0], ast.Name)
                else None
            )
            for node in processor_nodes_for_heartbeat:
                if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute) or node.func.attr != "create_task":
                    continue
                for child in ast.walk(node):
                    if not (
                        isinstance(child, ast.Call)
                        and isinstance(child.func, ast.Name)
                        and child.func.id == "renew_checkpoint_lease"
                    ):
                        continue
                    processor_starts_heartbeat = True
                    event_argument = child.args[0] if len(child.args) > 0 else None
                    owner_argument = child.args[1] if len(child.args) > 1 else None
                    lost_argument = child.args[2] if len(child.args) > 2 else None
                    if (
                        isinstance(event_argument, ast.Subscript)
                        and isinstance(event_argument.value, ast.Name)
                        and event_argument.value.id == "checkpoint"
                        and isinstance(event_argument.slice, ast.Constant)
                        and event_argument.slice.value == "event_key"
                        and expected_claim_owner is not None
                        and isinstance(owner_argument, ast.Name)
                        and owner_argument.id == expected_claim_owner
                        and isinstance(lost_argument, ast.Name)
                        and lost_argument.id == "lease_lost"
                    ):
                        processor_starts_heartbeat_for_claimed_event = True
                        if claim_call_lines and claim_guard_lines_for_heartbeat:
                            processor_starts_heartbeat_after_claim = (
                                node.lineno > max(claim_call_lines)
                                and node.lineno > max(claim_guard_lines_for_heartbeat)
                            )
                        break
                if processor_starts_heartbeat_for_claimed_event:
                    break
        processor_stops_heartbeat = False
        processor_awaits_heartbeat_cleanup = False
        if checkpoint_processor is not None:
            for node in reachable_executable_nodes(checkpoint_processor):
                if not isinstance(node, ast.Try):
                    continue
                has_cancel = any(
                    isinstance(child, ast.Call)
                    and isinstance(child.func, ast.Attribute)
                    and child.func.attr == "cancel"
                    and isinstance(child.func.value, ast.Name)
                    and child.func.value.id == "heartbeat"
                    for statement in node.finalbody
                    for child in ast.walk(statement)
                )
                awaits_task = any(
                    isinstance(child, ast.Await)
                    and isinstance(child.value, ast.Name)
                    and child.value.id == "heartbeat"
                    for statement in node.finalbody
                    for child in ast.walk(statement)
                )
                if has_cancel and awaits_task:
                    processor_awaits_heartbeat_cleanup = True
                    break
        if checkpoint_processor is not None:
            for node in reachable_executable_nodes(checkpoint_processor):
                if not isinstance(node, ast.Try):
                    continue
                if any(
                    isinstance(child, ast.Call)
                    and isinstance(child.func, ast.Attribute)
                    and child.func.attr == "cancel"
                    for statement in node.finalbody
                    for child in ast.walk(statement)
                ):
                    processor_stops_heartbeat = True
                    break
        # A heartbeat can signal lease loss after a transient database error
        # even while the old lease has not expired yet. The processor must
        # observe that signal inside its write transaction before inserting
        # a lead; the fenced SQL remains the final race-safe protection.
        processor_aborts_after_lease_loss = False
        if checkpoint_processor is not None and processor_lead_insert_line is not None:
            for transaction_node in processor_nodes_for_heartbeat:
                if not isinstance(transaction_node, (ast.With, ast.AsyncWith)):
                    continue
                if not any(
                    isinstance(item.context_expr, ast.Call)
                    and isinstance(item.context_expr.func, ast.Attribute)
                    and item.context_expr.func.attr == "transaction"
                    for item in transaction_node.items
                ):
                    continue
                for guard_node in reachable_executable_nodes(transaction_node):
                    if not (
                        isinstance(guard_node, ast.If)
                        and isinstance(guard_node.test, ast.Call)
                        and isinstance(guard_node.test.func, ast.Attribute)
                        and guard_node.test.func.attr == "is_set"
                        and isinstance(guard_node.test.func.value, ast.Name)
                        and guard_node.test.func.value.id == "lease_lost"
                    ):
                        continue
                    guard_body_nodes = reachable_executable_nodes(
                        ast.AsyncFunctionDef(body=guard_node.body)
                    )
                    if (
                        guard_node.lineno < processor_lead_insert_line
                        and any(isinstance(child, ast.Raise) for child in guard_body_nodes)
                    ):
                        processor_aborts_after_lease_loss = True
                        break
                if processor_aborts_after_lease_loss:
                    break

        if checkpoint_processor_exists and not (
            heartbeat_function is not None
            and heartbeat_has_loop
            and heartbeat_has_sleep
            and heartbeat_sleep_within_safe_window
            and heartbeat_has_fenced_update
            and heartbeat_sql_binds_event_and_owner
            and heartbeat_checks_lost_lease
            and processor_starts_heartbeat_for_claimed_event
            and processor_starts_heartbeat_after_claim
            and heartbeat_handles_errors
            and heartbeat_signals_loss
            and processor_starts_heartbeat
            and processor_stops_heartbeat
            and processor_awaits_heartbeat_cleanup
            and processor_aborts_after_lease_loss
        ):
            errors.append(
                "Bot 2 має запускати періодичне поновлення lease через renew_checkpoint_lease(): heartbeat повинен циклічно поновлювати lease, перевіряти RETURNING і сигналізувати про втрату lease також при помилках БД, запускатися після захоплення та скасовуватися та очікувати завершення у finally."
            )
        expected_event_key = ast.Subscript(
            value=ast.Name(id="checkpoint", ctx=ast.Load()),
            slice=ast.Constant(value="event_key"),
            ctx=ast.Load(),
        )
        expected_event_key_dump = ast.dump(expected_event_key)
        if checkpoint_processor_exists and checkpoint_claim_lines and (
            not checkpoint_claim_event_values
            or not checkpoint_completion_event_values
            or ast.dump(checkpoint_claim_event_values[0]) != expected_event_key_dump
            or ast.dump(checkpoint_completion_event_values[0]) != expected_event_key_dump
        ):
            errors.append(
                "Захоплення та завершення контрольної точки мають використовувати саме checkpoint['event_key'], а не інший ідентифікатор."
            )
        if checkpoint_processor_exists and checkpoint_claim_lines and (
            not checkpoint_claim_owner_values
            or not checkpoint_completion_owner_values
            or not isinstance(checkpoint_claim_owner_values[0], ast.Name)
            or not isinstance(checkpoint_completion_owner_values[0], ast.Name)
            or checkpoint_claim_owner_values[0].id != checkpoint_completion_owner_values[0].id
        ):
            errors.append(
                "process_checkpoint(checkpoint) має передавати один і той самий динамічний worker_id під час захоплення та завершення контрольної точки."
            )
        elif checkpoint_processor_exists and checkpoint_claim_owner_values:
            owner_name = checkpoint_claim_owner_values[0].id
            creates_unique_owner = any(
                isinstance(node, ast.Assign)
                and any(isinstance(target, ast.Name) and target.id == owner_name for target in node.targets)
                and isinstance(node.value, ast.Attribute)
                and node.value.attr == "hex"
                and isinstance(node.value.value, ast.Call)
                and isinstance(node.value.value.func, ast.Attribute)
                and node.value.value.func.attr == "uuid4"
                for node in reachable_executable_nodes(checkpoint_processor)
            )
            if not creates_unique_owner:
                errors.append(
                    "process_checkpoint(checkpoint) має створювати унікальний worker_id для кожного захоплення, а не використовувати спільний сталий ідентифікатор."
                )
        if checkpoint_processor_exists and (
            not checkpoint_processor_calls_classifier
            or not checkpoint_processor_calls_deduplicator
        ):
            errors.append(
                "process_checkpoint(checkpoint) має реально класифікувати подію через classify_lead() і перевіряти дублікати через is_duplicate_lead_in_database() до її завершення."
            )
        if not replays_each_checkpoint:
            errors.append(
                "recover_incomplete_checkpoints() має повторно обробляти кожну незавершену подію через process_checkpoint(checkpoint)."
            )
        if not has_lead_idempotency or not has_checkpoint_idempotency:
            errors.append(
                "Таблиці leads і processing_checkpoints мають мати PRIMARY KEY або UNIQUE для захисту від дублікатів."
            )
        if not has_idempotent_lead_insert or not has_idempotent_checkpoint_write:
            errors.append(
                "Записи лідів і контрольних точок мають бути ідемпотентними через ON CONFLICT."
            )
        if not atomic_message_persistence:
            errors.append(
                "Збереження payload повідомлення й pending checkpoint має виконуватися разом в одній транзакції обробника Discord-повідомлення; запис ліда та fenced completion перевіряються окремою транзакцією."
            )
        if not has_review_update:
            errors.append(
                "Команди модераторів мають після перевірки прав зберігати review_decision та reviewer identity через UPDATE leads."
            )

    if main_tree_for_storage is not None:
        function_nodes = {
            node.name: node
            for node in ast.walk(main_tree_for_storage)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }

        # Check that Bot 2's durable checkpoint helpers are actually wired
        # into startup, message ingestion, and recovery—not merely defined.
        # Ensure the PostgreSQL pool returned by the connection factory is
        # retained in the module scope used by message, recovery, and lease
        # helpers. Merely awaiting connect_database() and discarding its
        # return value leaves every later pool access uninitialized.
        database_pool_initializers = []
        for initializer_name, initializer_node in storage_functions.items():
            initializer_pool_names = set()
            initializer_globals = {
                name
                for statement in reachable_executable_nodes(initializer_node)
                if isinstance(statement, ast.Global)
                for name in statement.names
            }
            for initializer_statement in reachable_executable_nodes(initializer_node):
                if not isinstance(initializer_statement, (ast.Assign, ast.AnnAssign)):
                    continue
                initializer_value = initializer_statement.value
                if not any(
                    isinstance(child, ast.Call)
                    and isinstance(child.func, ast.Attribute)
                    and child.func.attr == "create_pool"
                    for child in ast.walk(initializer_value)
                ):
                    continue
                targets = (
                    initializer_statement.targets
                    if isinstance(initializer_statement, ast.Assign)
                    else [initializer_statement.target]
                )
                initializer_pool_names.update(
                    target.id for target in targets if isinstance(target, ast.Name)
                )
            if initializer_pool_names:
                database_pool_initializers.append(
                    (initializer_name, initializer_pool_names, initializer_globals)
                )

        database_pool_is_retained = False
        for initializer_name, pool_names, initializer_globals in database_pool_initializers:
            if pool_names & initializer_globals:
                database_pool_is_retained = True
                break
            main_initializer = storage_functions.get("main")
            if main_initializer is None:
                continue
            main_globals = {
                name
                for statement in reachable_executable_nodes(main_initializer)
                if isinstance(statement, ast.Global)
                for name in statement.names
            }
            for assignment in reachable_executable_nodes(main_initializer):
                if not isinstance(assignment, (ast.Assign, ast.AnnAssign)):
                    continue
                value = assignment.value
                if not (
                    isinstance(value, ast.Await)
                    and isinstance(value.value, ast.Call)
                    and isinstance(value.value.func, ast.Name)
                    and value.value.func.id == initializer_name
                ):
                    continue
                targets = assignment.targets if isinstance(assignment, ast.Assign) else [assignment.target]
                assigned_names = {
                    target.id for target in targets if isinstance(target, ast.Name)
                }
                if assigned_names & pool_names & main_globals:
                    database_pool_is_retained = True
                    break
            if database_pool_is_retained:
                break
        if database_pool_initializers and not database_pool_is_retained:
            errors.append(
                "Bot 2 має зберігати створений PostgreSQL pool у спільній змінній: "
                "connect_database() не може повертати pool, який main() просто відкидає."
            )

        def awaited_function_calls(function_node):
            # Count only awaits in reachable executable code. A dead branch
            # such as "if False: await process_checkpoint(...)" must not
            # satisfy a required checkpoint pipeline edge.
            return {
                node.value.func.id
                for node in reachable_executable_nodes(function_node)
                if isinstance(node, ast.Await)
                and isinstance(node.value, ast.Call)
                and isinstance(node.value.func, ast.Name)
            }

        top_level_function_nodes = {
            node.name: node
            for node in main_tree_for_storage.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        required_pipeline_edges = (
            ("main", "recover_incomplete_checkpoints", "startup recovery"),
            ("on_message", "persist_message_and_checkpoint", "message checkpoint persistence"),
            ("persist_message_and_checkpoint", "process_checkpoint", "checkpoint processing"),
            ("recover_incomplete_checkpoints", "process_checkpoint", "checkpoint replay"),
        )
        for caller_name, callee_name, label in required_pipeline_edges:
            caller_node = top_level_function_nodes.get(caller_name)
            if caller_node is None or callee_name not in awaited_function_calls(caller_node):
                errors.append(
                    f"Bot 2 має реально з'єднувати {label}: "
                    f"{caller_name}() має викликати {callee_name}()."
                )
        self_test_helpers = {
            "test_lead_classification": "classify_lead",
            "test_deduplication": "is_duplicate_lead_key",
            "test_minimum_member_filter": "meets_minimum_member_filter",
            "test_moderator_authorization": "is_authorized_moderator",
        }
        for helper_name in (
            "classify_lead",
            "is_duplicate_lead_key",
            "meets_minimum_member_filter",
            "is_authorized_moderator",
        ):
            if helper_name not in function_nodes:
                errors.append(
                    f"Bot 2 має реалізувати функцію {helper_name}() для перевірюваної логіки."
                )
        # Policy helpers must guard the actual Discord event/command paths.
        # Merely calling them from an unrelated helper or from on_message for
        # moderator authorization is not sufficient.
        def call_nodes(function_node, helper_name):
            return [
                node for node in ast.walk(function_node)
                if isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == helper_name
            ]

        def guarded_helper_calls(function_node, helper_name):
            """Accept only a negative policy check whose failure branch returns."""
            guarded = []
            for statement in reachable_executable_nodes(function_node):
                if not isinstance(statement, ast.If):
                    continue
                condition = statement.test
                if not (
                    isinstance(condition, ast.UnaryOp)
                    and isinstance(condition.op, ast.Not)
                    and isinstance(condition.operand, ast.Call)
                    and isinstance(condition.operand.func, ast.Name)
                    and condition.operand.func.id == helper_name
                ):
                    continue
                # A nested return may belong to another conditional or nested
                # function and does not prove that the command is blocked.
                if statement.body and isinstance(
                    statement.body[0], (ast.Return, ast.Raise)
                ):
                    guarded.append(condition.operand)
            return guarded

        def contains_attribute_path(node, expected):
            return any(
                attribute_path(candidate) == expected
                for candidate in ast.walk(node)
                if isinstance(candidate, (ast.Name, ast.Attribute))
            )

        message_handlers = [
            node for node in ast.walk(main_tree_for_storage)
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "on_message"
            and any(
                (
                    isinstance(decorator.func if isinstance(decorator, ast.Call) else decorator, ast.Attribute)
                    and (decorator.func if isinstance(decorator, ast.Call) else decorator).attr == "event"
                )
                for decorator in node.decorator_list
            )
        ]
        member_filter_is_wired = False
        for handler in message_handlers:
            handler_parameters = (
                list(handler.args.posonlyargs)
                + list(handler.args.args)
                + list(handler.args.kwonlyargs)
            )
            message_parameter = next(
                (argument.arg for argument in handler_parameters if argument.arg not in {"self", "cls"}),
                None,
            )
            expected_member_count_path = (
                f"{message_parameter}.guild.member_count"
                if message_parameter else None
            )
            for call in guarded_helper_calls(handler, "meets_minimum_member_filter"):
                if (
                    call.args
                    and expected_member_count_path
                    and contains_attribute_path(call.args[0], expected_member_count_path)
                ):
                    member_filter_is_wired = True
                    break
            if member_filter_is_wired:
                break
        if "meets_minimum_member_filter" in function_nodes and not member_filter_is_wired:
            errors.append(
                "Bot 2 має застосовувати meets_minimum_member_filter(message.guild.member_count) "
                "у зареєстрованому on_message() до обробки повідомлень."
            )

        def is_registered_application_command(handler):
            for decorator in handler.decorator_list:
                candidate = decorator.func if isinstance(decorator, ast.Call) else decorator
                path = attribute_path(candidate)
                if path and (
                    path.endswith(".tree.command")
                    or path in {"tree.command", "app_commands.command"}
                ):
                    return True
            return False

        def application_command_name(handler):
            for decorator in handler.decorator_list:
                candidate = decorator.func if isinstance(decorator, ast.Call) else decorator
                if not is_registered_application_command(handler):
                    continue
                if isinstance(decorator, ast.Call):
                    for keyword in decorator.keywords:
                        if (
                            keyword.arg == "name"
                            and isinstance(keyword.value, ast.Constant)
                            and isinstance(keyword.value.value, str)
                        ):
                            return keyword.value.value.casefold()
            return handler.name.casefold()

        moderator_action_words = {
            "moderator", "mod", "approve", "reject", "ban", "kick",
            "mute", "unmute", "timeout", "purge", "clear", "delete",
            "remove", "role", "config", "settings", "block", "assign",
            "promote", "demote", "whitelist", "blacklist", "allowlist",
            "denylist", "unban", "warn", "warnings", "softban", "deafen",
            "undeafen", "lock", "unlock", "slowmode", "prune", "restrict",
            "quarantine", "infractions", "case", "cases",
        }
        moderator_commands = [
            node for node in ast.walk(main_tree_for_storage)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and is_registered_application_command(node)
            and moderator_action_words.intersection(
                re.findall(
                    r"[a-z]+",
                    f"{node.name} {application_command_name(node)}".casefold(),
                )
            )
        ]
        protected_commands_without_authorization = []
        for handler in moderator_commands:
            handler_is_authorized = False
            for call in guarded_helper_calls(handler, "is_authorized_moderator"):
                if len(call.args) < 5:
                    continue
                actor_id_is_interaction_user = contains_attribute_path(
                    call.args[0], "interaction.user.id"
                )
                role_ids_are_interaction_roles = (
                    contains_attribute_path(call.args[1], "interaction.user.roles")
                    and contains_attribute_path(call.args[1], "role.id")
                )
                admin_flag_is_real_permission = contains_attribute_path(
                    call.args[4], "interaction.user.guild_permissions.administrator"
                )
                if (
                    actor_id_is_interaction_user
                    and role_ids_are_interaction_roles
                    and admin_flag_is_real_permission
                ):
                    handler_is_authorized = True
                    break
            if not handler_is_authorized:
                protected_commands_without_authorization.append(
                    application_command_name(handler)
                )

        moderator_authorization_is_wired = (
            bool(moderator_commands)
            and not protected_commands_without_authorization
        )
        if (
            "is_authorized_moderator" in function_nodes
            and not moderator_authorization_is_wired
        ):
            detail = (
                ", ".join(sorted(set(protected_commands_without_authorization)))
                if protected_commands_without_authorization
                else "не знайдено зареєстрованих slash-команд модерації"
            )
            errors.append(
                "Кожна slash-команда модерації Bot 2 має захищати дію через "
                "is_authorized_moderator() з interaction.user.id, ID ролей із "
                "interaction.user.roles та реальним guild_permissions.administrator. "
                f"Проблемні команди: {detail}."
            )
        for test_name, helper_name in self_test_helpers.items():
            test_node = function_nodes.get(test_name)
            if test_node is None:
                errors.append(
                    f"Bot 2 має містити self-test {test_name}()."
                )
                continue
            if not any(isinstance(node, ast.Assert) for node in ast.walk(test_node)):
                errors.append(
                    f"Self-test {test_name}() має містити assert-перевірки."
                )
            def assertion_calls_helper(expression, expected_helper):
                for candidate in ast.walk(expression):
                    if isinstance(candidate, ast.Call) and isinstance(candidate.func, ast.Name) and candidate.func.id == expected_helper:
                        return True
                    if isinstance(candidate, ast.Await) and isinstance(candidate.value, ast.Call) and isinstance(candidate.value.func, ast.Name) and candidate.value.func.id == expected_helper:
                        return True
                return False

            helper_assertions = [
                assertion for assertion in ast.walk(test_node)
                if isinstance(assertion, ast.Assert)
                and assertion_calls_helper(assertion.test, helper_name)
            ]
            if not helper_assertions:
                errors.append(
                    f"Self-test {test_name}() має перевіряти реальну функцію {helper_name}()."
                )
            positive_assertion = any(
                (
                    isinstance(assertion.test, ast.Call)
                    and isinstance(assertion.test.func, ast.Name)
                    and assertion.test.func.id == helper_name
                )
                or (
                    isinstance(assertion.test, ast.Await)
                    and isinstance(assertion.test.value, ast.Call)
                    and isinstance(assertion.test.value.func, ast.Name)
                    and assertion.test.value.func.id == helper_name
                )
                for assertion in helper_assertions
            )
            negative_assertion = any(
                isinstance(assertion.test, ast.UnaryOp)
                and isinstance(assertion.test.op, ast.Not)
                and (
                    (
                        isinstance(assertion.test.operand, ast.Call)
                        and isinstance(assertion.test.operand.func, ast.Name)
                        and assertion.test.operand.func.id == helper_name
                    )
                    or (
                        isinstance(assertion.test.operand, ast.Await)
                        and isinstance(assertion.test.operand.value, ast.Call)
                        and isinstance(assertion.test.operand.value.func, ast.Name)
                        and assertion.test.operand.value.func.id == helper_name
                    )
                )
                for assertion in helper_assertions
            )
            if not positive_assertion or not negative_assertion:
                errors.append(
                    f"Self-test {test_name}() має перевіряти і позитивний, і негативний випадок "
                    f"для {helper_name}()."
                )

        runner_node = function_nodes.get("run_self_tests")
        if runner_node is None:
            errors.append("Bot 2 має містити run_self_tests() для запуску всіх перевірок.")
        else:
            called_tests = {
                node.func.id
                for node in ast.walk(runner_node)
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            }
            missing_tests = set(self_test_helpers) - called_tests
            if missing_tests:
                errors.append(
                    "run_self_tests() має запускати всі перевірки: "
                    + ", ".join(sorted(missing_tests))
                    + "."
                )

        self_test_cli_ready = False
        for guard in ast.walk(main_tree_for_storage):
            is_main_guard = (
                isinstance(guard, ast.If)
                and isinstance(guard.test, ast.Compare)
                and isinstance(guard.test.left, ast.Name)
                and guard.test.left.id == "__name__"
                and any(
                    isinstance(comparator, ast.Constant)
                    and comparator.value == "__main__"
                    for comparator in guard.test.comparators
                )
            )
            if not is_main_guard:
                continue
            for candidate in ast.walk(guard):
                if not isinstance(candidate, ast.If):
                    continue
                has_self_test_flag = any(
                    isinstance(node, ast.Constant) and node.value == "--self-test"
                    for node in ast.walk(candidate.test)
                )
                calls_self_test_runner = any(
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name)
                    and node.func.id == "run_self_tests"
                    for statement in candidate.body
                    for node in ast.walk(statement)
                )
                if has_self_test_flag and calls_self_test_runner:
                    self_test_cli_ready = True
                    break
            if self_test_cli_ready:
                break
        if not self_test_cli_ready:
            errors.append(
                "Bot 2 має запускати run_self_tests() у гілці --self-test під main entrypoint."
            )


    readme = files.get("README.md", "").casefold()
    if "discord" not in readme or not re.search(r"environment|змін", readme):
        errors.append("README.md не містить достатніх інструкцій Discord та Environment Variables.")
    required_bot2_readme = {
        "DATABASE_URL": r"\b(?:database_url|bot2_database_url)\b",
        "BOT2_MIN_GUILD_MEMBERS": r"\bBOT2_MIN_GUILD_MEMBERS\b",
        "PostgreSQL": r"postgres(?:ql)?",
        "moderator setup": r"moderator|модератор",
        "Render deployment": r"render",
        "self-test command": r"--self-test",
    }
    for label, pattern in required_bot2_readme.items():
        if not re.search(pattern, readme, re.IGNORECASE):
            errors.append(
                f"README.md Bot 2 має описувати {label}."
            )

    return errors


async def generate_software_project(client_task: str):
    bot2 = is_bot2_project(client_task)
    if is_website_project(client_task):
        raise RuntimeError("Grox створює лише Discord-ботів; запит на сайт або вебзастосунок відхилено.")
    platform = "Discord" if bot2 else detect_bot_platform(client_task)
    if platform != "Discord":
        raise RuntimeError("Grox зараз підтримує автоматичне створення лише Discord-ботів.")
    special_requirements = bot2_project_spec() if bot2 else ""

    async def gemini_code_request(prompt, max_output_tokens, return_metadata=False):
        return await generate_gemini_text(
            GEMINI_CLIENT,
            GEMINI_MODEL,
            prompt,
            max_output_tokens,
            retries=GEMINI_RETRIES,
            timeout_seconds=GEMINI_API_TIMEOUT_SECONDS,
            return_metadata=return_metadata,
        )

    async def groq_code_review(**review_args):
        return await review_generated_project(
            **review_args,
            groq_request=groq_request,
        )

    return await generate_discord_project(
        client_task=client_task,
        groq_request=groq_request,
        code_request=gemini_code_request,
        review_request=groq_code_review,
        validate_project=validate_generated_project,
        bot2=bot2,
        special_requirements=special_requirements,
        max_task_length=MAX_TASK_LENGTH,
    )

async def wait_for_generated_service_ready(
    service_url: str,
    thread: discord.Thread,
    service_id: str | None = None,
    require_discord_ready: bool = False,
    health_path: str = "/",
    invite_permissions: int = 68608,
    expected_bot_id: str | int | None = None,
    expected_commit_sha: str | None = None,
    max_wait_seconds: int | None = None,
) -> bool:
    """Require the exact published Git commit to be live and healthy."""
    if (
        not isinstance(expected_commit_sha, str)
        or not re.fullmatch(r"[a-f0-9]{40}", expected_commit_sha)
    ):
        await notify_order_progress(
            thread,
            "❌ Не вдалося перевірити точну версію GitHub-коміту. "
            "Готовність Render не підтверджена."
        )
        return False
    if health_path not in {"/", "/health"}:
        raise ValueError("Unsupported generated-service health path.")
    if not service_url or not service_id or not RENDER_API_KEY:
        await notify_order_progress(thread,
            "⚠️ Render створив сервіс без повного набору даних для перевірки "
            "(service ID, URL або API key). Готовність не підтверджена."
        )
        return False

    health_url = service_url.rstrip("/") + health_path
    deploys_url = (
        "https://api.render.com/v1/services/"
        + quote(service_id, safe="")
        + "/deploys?limit=1"
    )
    render_headers = {"Authorization": f"Bearer {RENDER_API_KEY}", "Accept": "application/json"}
    wait_seconds = BOT2_DEPLOY_WAIT_SECONDS if max_wait_seconds is None else max(30, min(int(max_wait_seconds), BOT2_DEPLOY_WAIT_SECONDS))
    deadline = asyncio.get_running_loop().time() + wait_seconds
    last_problem = "Render ще запускає сервіс."
    invite_prompt_sent = False
    timeout = aiohttp.ClientTimeout(total=25)
    terminal_failures = {
        "build_failed", "update_failed", "pre_deploy_failed", "canceled", "deactivated"
    }

    await notify_order_progress(thread,"⏳ **Перевіряю статус деплою та запуск створеного сервісу в Render...**")
    async with aiohttp.ClientSession(timeout=timeout) as session:
        while asyncio.get_running_loop().time() < deadline:
            try:
                async with session.get(deploys_url, headers=render_headers) as response:
                    if response.status != 200:
                        last_problem = f"Render Deploy API повернув HTTP {response.status}."
                        await asyncio.sleep(max(3, BOT2_HEALTH_POLL_INTERVAL))
                        continue
                    deploy_data = await response.json(content_type=None)
                    if isinstance(deploy_data, list) and deploy_data:
                        first = deploy_data[0]
                        deploy = first.get("deploy", first) if isinstance(first, dict) else {}
                    elif isinstance(deploy_data, dict):
                        deploy = deploy_data.get("deploy", deploy_data)
                    else:
                        deploy = {}
                    deploy_status = deploy.get("status") if isinstance(deploy, dict) else None
                    deploy_commit = deploy.get("commit") if isinstance(deploy, dict) else None
                    deployed_sha = (
                        deploy_commit.get("id")
                        if isinstance(deploy_commit, dict)
                        else None
                    )
                    if deployed_sha != expected_commit_sha:
                        last_problem = (
                            "Render ще не запустив опублікований коміт "
                            f"{expected_commit_sha}; поточний коміт: "
                            f"{deployed_sha if isinstance(deployed_sha, str) else 'невідомий'}."
                        )
                        await asyncio.sleep(max(3, BOT2_HEALTH_POLL_INTERVAL))
                        continue
                    if deploy_status in terminal_failures:
                        await notify_order_progress(thread,
                            "❌ **Render повідомив про невдалий деплой.**\n\n"
                            f"Статус: {deploy_status}. Код проєкту збережено в GitHub; "
                            "я не позначаю бота як готового. Сервіс автоматично не видаляю."
                        )
                        return False
                    if deploy_status != "live":
                        last_problem = (
                            f"Render deploy status: {deploy_status or 'невідомий'}."
                        )
                        await asyncio.sleep(max(3, BOT2_HEALTH_POLL_INTERVAL))
                        continue
            except (aiohttp.ClientError, asyncio.TimeoutError, json.JSONDecodeError) as error:
                last_problem = f"Перевірка Render Deploy API: {type(error).__name__}."
                await asyncio.sleep(max(3, BOT2_HEALTH_POLL_INTERVAL))
                continue

            try:
                async with session.get(health_url) as response:
                    body = await response.text()
                    if response.status == 200:
                        try:
                            payload = json.loads(body)
                        except json.JSONDecodeError:
                            payload = {}
                        healthy = isinstance(payload, dict) and payload.get("status") == "ok"
                        discord_ok = (
                            not require_discord_ready
                            or (isinstance(payload, dict) and payload.get("discord_ready") is True)
                        )
                        if healthy and discord_ok:
                            bot_id = payload.get("bot_id") if isinstance(payload, dict) else None
                            guild_count = payload.get("guild_count") if isinstance(payload, dict) else None
                            if (
                                require_discord_ready
                                and (
                                    not isinstance(bot_id, int)
                                    or isinstance(bot_id, bool)
                                    or not isinstance(guild_count, int)
                                    or isinstance(guild_count, bool)
                                    or guild_count < 0
                                )
                            ):
                                last_problem = (
                                    "Discord підключений, але health endpoint не повернув "
                                    "коректні bot_id та guild_count. Готовність не підтверджена."
                                )
                            elif (
                                require_discord_ready
                                and expected_bot_id is not None
                                and str(bot_id) != str(expected_bot_id)
                            ):
                                last_problem = (
                                    "Discord підключився, але health endpoint повернув "
                                    "інший bot_id. Готовність не підтверджена."
                                )
                            elif require_discord_ready and guild_count == 0:
                                invite_url = (
                                    "https://discord.com/oauth2/authorize?client_id="
                                    + str(bot_id)
                                    + "&scope=bot%20applications.commands&permissions="
                                    + str(max(0, int(invite_permissions)))
                                )
                                if not invite_prompt_sent:
                                    await notify_order_progress(thread,
                                        "⚠️ **Бот підключився до Discord, але ще не доданий "
                                        "на жоден сервер.**\n"
                                        + "ID бота: " + str(bot_id) + "\n"
                                        + "Запроси його на свій сервер: " + invite_url + "\n"
                                        + "Після запрошення Grox повторно перевірить guild_count. "
                                        + "Поки що замовлення НЕ позначається повністю готовим."
                                    )
                                    invite_prompt_sent = True
                                last_problem = "Бот ще не доданий на Discord-сервер (guild_count=0)."
                            else:
                                await notify_order_progress(thread,
                                    "✅ **Render deploy live, Discord Gateway готовий, "
                                    "ідентичність бота підтверджена, бот є щонайменше на одному сервері.**"
                                )
                                return True
                        else:
                            last_problem = "Деплой live, але health endpoint або Discord ще не готовий."
                    else:
                        last_problem = f"Health endpoint повернув HTTP {response.status}."
            except (aiohttp.ClientError, asyncio.TimeoutError) as error:
                last_problem = f"Очікування health endpoint: {type(error).__name__}."

            await asyncio.sleep(max(3, BOT2_HEALTH_POLL_INTERVAL))

    await notify_order_progress(thread,
        "❌ **Не вдалося підтвердити готовність сервісу.**\n\n"
        f"Останній стан: {last_problem}\n"
        "Проєкт збережено в GitHub, але я не позначаю його як готовий. Перевір Render Logs."
    )
    return False



# ============================================================
# GITHUB CONTENTS API
# ============================================================

GITHUB_API_URL = "https://api.github.com"
GITHUB_WRITE_LOCK = asyncio.Lock()

_GITHUB_REPO_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")


def validate_github_repo(value) -> str:
    """GITHUB_REPO має бути рівно `owner/repository` (без URL, .git і пробілів)."""
    repo = value or ""

    if (
        not _GITHUB_REPO_RE.fullmatch(repo)
        or repo.lower().endswith(".git")
    ):
        raise RuntimeError(
            "GITHUB_REPO має формат `owner/repository`, наприклад "
            "`myname/grox-projects` (без https://github.com/, без .git, "
            "без пробілів і переносів рядка). "
            "Перевір GITHUB_REPO у Render Environment; значення не виводиться з міркувань безпеки."
        )

    return repo


async def _diagnose_github_404(session, headers, repo, branch) -> str:
    """
    Після PUT 404 з'ясовує, ЩО саме GitHub не знайшов:
    репозиторій / доступ токена, право запису чи гілку.
    Токен ніколи не потрапляє у відповідь.
    """
    async with session.get(
        f"{GITHUB_API_URL}/repos/{repo}",
        headers=headers
    ) as response:
        status = response.status
        repo_data = await response.json() if status == 200 else {}

    if status == 404:
        return (
            f"Репозиторій `{repo}` не знайдено ЦИМ токеном. GitHub повертає "
            "404 і тоді, коли репозиторій приватний, а токен не має до нього "
            "доступу. Перевір owner/назву в GITHUB_REPO і права токена: "
            "fine-grained — вибрати цей репозиторій та Contents: "
            "Read and write; classic — scope `repo`."
        )

    if status in (401, 403):
        return (
            f"GitHub відхилив токен під час перевірки репозиторію "
            f"(HTTP {status}). Токен недійсний або без потрібних прав."
        )

    if status != 200:
        return f"Перевірка репозиторію повернула HTTP {status}."

    permissions = repo_data.get("permissions") or {}

    if permissions and not permissions.get("push"):
        return (
            f"Токен бачить `{repo}`, але не має права запису (push). "
            "Потрібно Contents: Read and write (fine-grained) "
            "або scope `repo` (classic)."
        )

    async with session.get(
        f"{GITHUB_API_URL}/repos/{repo}/branches/"
        f"{quote(branch, safe='/')}",
        headers=headers
    ) as response:
        branch_status = response.status

    if branch_status == 404:
        return (
            f"Репозиторій `{repo}` доступний, але гілки `{branch}` у ньому "
            "немає. Створи її або змінь GITHUB_BRANCH "
            "(наприклад, на `master`)."
        )

    return (
        f"Репозиторій `{repo}` і гілка `{branch}` доступні, тому причину "
        "404 за цими перевірками встановити не вдалося."
    )


async def _diagnose_github_403(session, headers, repo) -> str:
    """Перевіряє, ким GitHub бачить PAT і чи має він push-доступ до repo."""
    details = []

    async with session.get(
        f"{GITHUB_API_URL}/user", headers=headers
    ) as response:
        user_status = response.status
        user_data = await response.json() if user_status == 200 else {}

    async with session.get(
        f"{GITHUB_API_URL}/repos/{repo}", headers=headers
    ) as response:
        repo_status = response.status
        repo_data = await response.json() if repo_status == 200 else {}

    if user_status == 200:
        login = user_data.get("login")
        if login:
            details.append(f"PAT авторизований як @{login}")
            owner = (repo_data.get("owner") or {}).get("login")
            if owner and login.lower() != owner.lower():
                details.append(
                    f"власник репозиторію — @{owner}, а власник PAT — @{login}"
                )
    else:
        details.append(f"перевірка власника PAT повернула HTTP {user_status}")

    if repo_status == 200:
        permissions = repo_data.get("permissions") or {}
        if "push" in permissions:
            details.append(
                "GitHub підтверджує push-доступ до репозиторію"
                if permissions.get("push")
                else "GitHub НЕ підтверджує push-доступ до репозиторію"
            )
        else:
            details.append("GitHub не повернув permissions.push для цього PAT")
    else:
        details.append(
            f"перевірка доступу до репозиторію повернула HTTP {repo_status}"
        )

    return "Діагностика PAT: " + "; ".join(details) + "."


def _safe_github_error_detail(status: int, body: str, request_id: str | None = None) -> str:
    """Повертає корисну, але безпечну діагностику відповіді GitHub API."""
    try:
        payload = json.loads(body) if body else {}
    except (json.JSONDecodeError, TypeError):
        payload = {}

    raw_message = payload.get("message", "") if isinstance(payload, dict) else ""
    if not isinstance(raw_message, str):
        raw_message = ""

    # Не показуємо токен або заголовок авторизації навіть якщо вони випадково є у відповіді.
    detail = raw_message.replace(GITHUB_TOKEN, "[REDACTED]") if GITHUB_TOKEN else raw_message
    detail = re.sub(r"(?i)(Bearer|token)\s+[A-Za-z0-9_\-]+", r"\1 [REDACTED]", detail)
    detail = re.sub(r"[\r\n\t]+", " ", detail)
    detail = re.sub(r"\s{2,}", " ", detail).strip()
    detail = detail[:500] or "GitHub не надав текстового пояснення."

    documentation_url = payload.get("documentation_url", "") if isinstance(payload, dict) else ""
    if not isinstance(documentation_url, str) or not documentation_url.startswith("https://docs.github.com/"):
        documentation_url = ""

    safe_request_id = request_id if isinstance(request_id, str) and re.fullmatch(r"[A-Za-z0-9-]{1,100}", request_id) else ""
    parts = [f"GitHub API: {detail}"]
    if documentation_url:
        parts.append(f"Документація: {documentation_url}")
    if safe_request_id:
        parts.append(f"Request ID: {safe_request_id}")
    return f"HTTP {status}. " + " | ".join(parts)


async def github_upsert_file(
    repo_path: str,
    file_path: str,
    content: str,
    commit_message: str
):
    if not GITHUB_TOKEN:
        raise RuntimeError("GITHUB_TOKEN не налаштований.")

    if not GITHUB_REPO:
        raise RuntimeError("GITHUB_REPO не налаштований.")

    repo = validate_github_repo(GITHUB_REPO)

    encoded_path = "/".join(
        quote(part, safe="")
        for part in file_path.split("/")
    )

    url = (
        f"{GITHUB_API_URL}/repos/"
        f"{repo}/contents/{encoded_path}"
    )

    headers = {
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }

    branch = GITHUB_BRANCH

    timeout = aiohttp.ClientTimeout(total=60)

    async with GITHUB_WRITE_LOCK:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            sha = None
    
            async with session.get(
                url,
                headers=headers,
                params={"ref": branch}
            ) as response:
                if response.status == 200:
                    data = await response.json()
                    sha = data.get("sha")
                elif response.status != 404:
                    body = await response.text()
                    request_id = response.headers.get("X-GitHub-Request-Id")
                    detail = _safe_github_error_detail(response.status, body, request_id)
                    raise RuntimeError(f"GitHub GET failed: {detail}")
    
            payload = {
                "message": commit_message,
                "content": base64.b64encode(
                    content.encode("utf-8")
                ).decode("ascii"),
                "branch": branch,
            }
    
            if sha:
                payload["sha"] = sha
    
            async with session.put(
                url,
                headers=headers,
                json=payload
            ) as response:
                status = response.status
                body = await response.text()
                request_id = response.headers.get("X-GitHub-Request-Id")
                accepted_permissions = response.headers.get("X-Accepted-GitHub-Permissions", "")
    
            if status not in (200, 201):
                detail = _safe_github_error_detail(status, body, request_id)
                if accepted_permissions:
                    safe_permissions = re.sub(r"[^A-Za-z0-9_=,; -]", "", accepted_permissions)[:200]
                    detail += f" | Потрібні права GitHub API (X-Accepted-GitHub-Permissions): {safe_permissions}"
                message = f"GitHub PUT failed: {detail}"
    
                if status == 404:
                    # Для PUT 404 додатково перевіряємо доступ до репозиторію та гілки.
                    try:
                        diagnosis = await _diagnose_github_404(
                            session, headers, repo, branch
                        )
                    except Exception as diag_error:
                        diagnosis = (
                            "Діагностика не вдалася: "
                            f"{type(diag_error).__name__}"
                        )
                    message += f"\nДіагностика: {diagnosis}"
                elif status == 403:
                    # Перевіряємо реального власника PAT і push-доступ.
                    try:
                        diagnosis = await _diagnose_github_403(
                            session, headers, repo
                        )
                    except Exception as diag_error:
                        diagnosis = (
                            "Діагностика PAT не вдалася: "
                            f"{type(diag_error).__name__}"
                        )
                    message += f"\n{diagnosis}"
    
                raise RuntimeError(message)
    
            data = json.loads(body)

    return data


# ============================================================
# RENDER DEPLOY
# ============================================================

RENDER_RECONCILIATION_MAX_PAGES = 20


async def reconcile_render_service(
    session: aiohttp.ClientSession,
    api_url: str,
    headers: dict[str, str],
    *,
    service_name: str,
    owner_id: str,
    repo: str,
    branch: str,
    root_dir: str,
) -> dict | None:
    """Find one exact Render service after an ambiguous create response; never create."""
    # Render list endpoints are cursor-paginated (maximum 100 items per page).
    # Search every page before accepting a match so a duplicate name later in
    # the list cannot be mistaken for a unique service.
    cursor = None
    seen_cursors = set()
    candidate = None
    pages_fetched = 0
    while True:
        if pages_fetched >= RENDER_RECONCILIATION_MAX_PAGES:
            raise RuntimeError("Render reconciliation exceeded the safe pagination limit.")
        params = {"name": service_name, "ownerId": owner_id, "limit": 100}
        if cursor is not None:
            params["cursor"] = cursor
        async with session.get(
            f"{api_url}/services",
            headers=headers,
            params=params,
        ) as response:
            if response.status != 200:
                raise RuntimeError(
                    f"Render reconciliation list returned HTTP {response.status}."
                )
            listed = await response.json()

        pages_fetched += 1
        if not isinstance(listed, list):
            raise RuntimeError("Render reconciliation list returned an unexpected payload.")

        page_candidate = select_render_service_candidate(listed, service_name)
        if page_candidate is not None:
            if candidate is not None:
                raise RuntimeError(
                    "Render reconciliation found multiple services with the same exact name."
                )
            candidate = page_candidate

        if len(listed) < 100:
            break

        last_item = listed[-1]
        next_cursor = last_item.get("cursor") if isinstance(last_item, dict) else None
        if (
            not isinstance(next_cursor, str)
            or not next_cursor.strip()
            or next_cursor in seen_cursors
        ):
            raise RuntimeError(
                "Render reconciliation pagination returned a missing or repeated cursor."
            )
        seen_cursors.add(next_cursor)
        cursor = next_cursor

    if candidate is None:
        return None

    service_id = candidate.get("id")
    if not isinstance(service_id, str) or not service_id.strip():
        raise RuntimeError("Render reconciliation candidate has no service ID.")

    async with session.get(
        f"{api_url}/services/{quote(service_id, safe='')}",
        headers=headers,
    ) as response:
        if response.status != 200:
            raise RuntimeError(f"Render reconciliation detail returned HTTP {response.status}.")
        service = await response.json()

    if not render_service_matches_request(
        service,
        service_name=service_name,
        owner_id=owner_id,
        repo=repo,
        branch=branch,
        root_dir=root_dir,
    ):
        raise RuntimeError("Render reconciliation candidate did not match the complete deployment identity.")

    return normalize_render_service_response(service, service_name)


RENDER_DEPLOY_LOCK = asyncio.Lock()


async def trigger_render_commit_deploy(
    service_id: str,
    expected_commit_sha: str,
) -> dict:
    """Serialize pinned deploy reconciliation across Grox processes via PostgreSQL."""
    if not isinstance(service_id, str) or not service_id.strip():
        raise ValueError("Render service ID is required for a pinned deployment.")
    if db_pool is None:
        raise RuntimeError(
            "PostgreSQL is required to coordinate Render deployments safely."
        )

    # Keep the process-local mutex, then acquire a transaction-scoped
    # cross-process lock. Try-lock avoids an unbounded wait behind a stalled
    # deploy; a busy service fails closed and can be retried by recovery.
    async with RENDER_DEPLOY_LOCK:
        lock_key = "grox:render-deploy:" + service_id
        async with db_pool.acquire() as connection:
            async with connection.transaction():
                acquired = await connection.fetchval(
                    "SELECT pg_try_advisory_xact_lock(hashtextextended($1, 0))",
                    lock_key,
                )
                if acquired is not True:
                    raise RuntimeError(
                        "Another Grox instance is already reconciling a deployment "
                        "for this Render service; retry after it finishes."
                    )
                return await _trigger_render_commit_deploy_unlocked(
                    service_id,
                    expected_commit_sha,
                )


async def _trigger_render_commit_deploy_unlocked(
    service_id: str,
    expected_commit_sha: str,
) -> dict:
    """Trigger the exact published commit; reconcile ambiguous POST outcomes read-only."""
    if not isinstance(service_id, str) or not service_id.strip():
        raise ValueError("Render service ID is required for a pinned deployment.")
    if not isinstance(expected_commit_sha, str) or not re.fullmatch(
        r"[a-f0-9]{40}", expected_commit_sha
    ):
        raise ValueError("A full immutable Git commit SHA is required for Render deployment.")
    if not RENDER_API_KEY:
        raise RuntimeError("RENDER_API_KEY is unavailable for pinned deployment.")

    headers = {
        "Authorization": f"Bearer {RENDER_API_KEY}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    service_url = (
        "https://api.render.com/v1/services/"
        + quote(service_id, safe="")
    )
    api_url = service_url + "/deploys"
    timeout = aiohttp.ClientTimeout(total=45)

    async with aiohttp.ClientSession(timeout=timeout) as session:
        async def ensure_autodeploy_disabled():
            async with session.get(service_url, headers=headers) as response:
                if response.status != 200:
                    raise RuntimeError(
                        f"Render service configuration lookup returned HTTP {response.status}."
                    )
                service_data = await response.json(content_type=None)
            service = (
                service_data.get("service", service_data)
                if isinstance(service_data, dict)
                else {}
            )
            if not isinstance(service, dict):
                raise RuntimeError("Render service configuration response is invalid.")
            if service.get("autoDeployTrigger") == "off" or service.get("autoDeploy") == "no":
                return

            async with session.patch(
                service_url,
                headers=headers,
                json={"autoDeployTrigger": "off"},
            ) as response:
                if response.status != 200:
                    raise RuntimeError(
                        f"Could not disable Render autodeploys (HTTP {response.status})."
                    )
                updated_data = await response.json(content_type=None)
            updated_service = (
                updated_data.get("service", updated_data)
                if isinstance(updated_data, dict)
                else {}
            )
            if not isinstance(updated_service, dict) or not (
                updated_service.get("autoDeployTrigger") == "off"
                or updated_service.get("autoDeploy") == "no"
            ):
                # A successful PATCH response is not enough unless the setting
                # is explicitly reflected; verify the persisted service config.
                async with session.get(service_url, headers=headers) as response:
                    if response.status != 200:
                        raise RuntimeError(
                            "Render autodeploy setting could not be verified after update."
                        )
                    verified_data = await response.json(content_type=None)
                verified_service = (
                    verified_data.get("service", verified_data)
                    if isinstance(verified_data, dict)
                    else {}
                )
                if not isinstance(verified_service, dict) or not (
                    verified_service.get("autoDeployTrigger") == "off"
                    or verified_service.get("autoDeploy") == "no"
                ):
                    raise RuntimeError(
                        "Render autodeploy remains enabled; pinned deployment was blocked."
                    )

        await ensure_autodeploy_disabled()

        known_statuses = {
            "created",
            "queued",
            "build_in_progress",
            "pre_deploy_in_progress",
            "update_in_progress",
            "live",
            "deactivated",
            "build_failed",
            "pre_deploy_failed",
            "update_failed",
            "canceled",
        }

        async def latest_matching_deploy():
            # Render returns newest deploys first, with a cursor on each item.
            # Scan a bounded history so a prior accepted request is not missed
            # merely because a later deploy became the newest entry.
            cursor = None
            seen_cursors = set()
            max_pages = 5
            for _page in range(max_pages):
                params = {"limit": 100}
                if cursor is not None:
                    params["cursor"] = cursor
                async with session.get(
                    api_url,
                    headers=headers,
                    params=params,
                ) as response:
                    if response.status != 200:
                        raise RuntimeError(
                            f"Render deploy lookup returned HTTP {response.status}; "
                            "a new deployment was blocked to avoid a duplicate."
                        )
                    data = await response.json(content_type=None)
                if not isinstance(data, list):
                    raise RuntimeError("Render deploy lookup returned an invalid payload.")
                if not data:
                    return None

                page_cursor = None
                for item in data:
                    if not isinstance(item, dict):
                        raise RuntimeError("Render deploy lookup returned an invalid list item.")
                    deploy = item.get("deploy")
                    item_cursor = item.get("cursor")
                    if (
                        not isinstance(deploy, dict)
                        or deploy.get("status") not in known_statuses
                        or not isinstance(deploy.get("commit"), dict)
                    ):
                        raise RuntimeError(
                            "Render deploy lookup omitted a valid deployment status or commit object."
                        )
                    if not isinstance(item_cursor, str) or not item_cursor:
                        raise RuntimeError("Render deploy lookup omitted a valid pagination cursor.")
                    page_cursor = item_cursor
                    if deploy["commit"].get("id") == expected_commit_sha:
                        return deploy

                if len(data) < 100:
                    return None
                if page_cursor in seen_cursors:
                    raise RuntimeError("Render deploy lookup repeated a pagination cursor.")
                seen_cursors.add(page_cursor)
                cursor = page_cursor

            raise RuntimeError(
                "Render deploy history exceeded the bounded reconciliation window; "
                "a new deployment was blocked because the prior request may already exist."
            )

        existing = await latest_matching_deploy()
        if existing is not None and existing.get("status") not in {
            "build_failed", "update_failed", "pre_deploy_failed", "canceled", "deactivated"
        }:
            return existing

        post_error = None
        try:
            async with session.post(
                api_url,
                headers=headers,
                json={"commitId": expected_commit_sha},
            ) as response:
                body = await response.text()
                if response.status not in (200, 201, 202):
                    post_error = RuntimeError(
                        f"Render pinned deploy request returned HTTP {response.status}."
                    )
                else:
                    try:
                        data = json.loads(body) if body else {}
                    except json.JSONDecodeError:
                        data = {}
                    deploy = data.get("deploy", data) if isinstance(data, dict) else {}
                    if isinstance(deploy, dict):
                        commit = deploy.get("commit")
                        if isinstance(commit, dict) and commit.get("id") == expected_commit_sha:
                            return deploy
        except asyncio.CancelledError:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError) as error:
            post_error = error

        # A timeout/5xx may mean Render accepted the request. Never blindly
        # POST again: inspect the latest deploy for the exact commit first.
        for _attempt in range(8):
            await asyncio.sleep(2)
            reconciled = await latest_matching_deploy()
            if reconciled is not None and reconciled.get("status") not in {
                "build_failed", "update_failed", "pre_deploy_failed", "canceled", "deactivated"
            }:
                return reconciled

        if post_error is not None:
            raise RuntimeError(
                "Render did not confirm the requested immutable commit deployment."
            ) from post_error
        raise RuntimeError(
            "Render accepted no verifiable deployment for the requested commit."
        )


async def deploy_project_to_render(
    service_name: str,
    root_dir: str,
    extra_env: dict[str, str] | None = None,
    is_bot2_service: bool = False,
    project_branch: str | None = None,
):
    if not RENDER_API_KEY:
        raise RenderServiceCreationError(
            "RENDER_API_KEY не налаштований.", creation_uncertain=False
        )

    if not GITHUB_REPO:
        raise RenderServiceCreationError(
            "GITHUB_REPO не налаштований.", creation_uncertain=False
        )

    repo = validate_github_repo(GITHUB_REPO)

    headers = {
        "Authorization": f"Bearer {RENDER_API_KEY}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }

    api_url = "https://api.render.com/v1"
    timeout = aiohttp.ClientTimeout(total=120)

    async with aiohttp.ClientSession(timeout=timeout) as session:
        # Owner lookup and payload validation happen before the POST, so
        # failures here are certain: no Render service could have been created.
        try:
            async with session.get(
                f"{api_url}/owners",
                headers=headers
            ) as response:
                owners_body = await response.text()
                if response.status != 200:
                    raise RenderServiceCreationError(
                        f"Render owners request failed HTTP {response.status}; response body omitted.",
                        creation_uncertain=False,
                    )
        except RenderServiceCreationError:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError) as error:
            raise RenderServiceCreationError(
                "Render owners request failed before service creation.",
                creation_uncertain=False,
            ) from error

        try:
            owners_data = json.loads(owners_body)
        except json.JSONDecodeError as error:
            raise RenderServiceCreationError(
                "Render owners повернув некоректний JSON; відповідь API приховано.",
                creation_uncertain=False,
            ) from error

        owner_id = render_owner_id_from_response(owners_data)
        if owner_id is None:
            raise RenderServiceCreationError(
                "Render API не повернув коректний workspace ID; відповідь API приховано.",
                creation_uncertain=False,
            )

        try:
            payload = build_render_service_payload(
                service_name=service_name,
                owner_id=owner_id,
                repo=repo,
                branch=project_branch or GITHUB_BRANCH,
                root_dir=root_dir,
                extra_env=extra_env,
                is_bot2_service=is_bot2_service,
            )
        except (TypeError, ValueError) as error:
            raise RenderServiceCreationError(
                f"Render payload validation failed: {error}",
                creation_uncertain=False,
            ) from error

        try:
            async with session.post(
                f"{api_url}/services",
                headers=headers,
                json=payload
            ) as response:
                body = await response.text()

                if response.status not in (200, 201):
                    raise RenderServiceCreationError(
                        f"Render service creation failed HTTP {response.status}; відповідь API приховано.",
                        creation_uncertain=render_creation_outcome_uncertain(response.status),
                    )

                try:
                    data = json.loads(body)
                except json.JSONDecodeError as error:
                    raise RenderServiceCreationError(
                        "Render service creation повернув некоректний JSON; відповідь API приховано.",
                        creation_uncertain=True,
                    ) from error
        except RenderServiceCreationError as error:
            if error.creation_uncertain:
                try:
                    recovered = await reconcile_render_service(
                        session,
                        api_url,
                        headers,
                        service_name=service_name,
                        owner_id=owner_id,
                        repo=repo,
                        branch=project_branch or GITHUB_BRANCH,
                        root_dir=root_dir,
                    )
                    if recovered is not None:
                        print(
                            f"[RENDER RECONCILED] Recovered existing service "
                            f"{recovered['id']} after an ambiguous create response."
                        )
                        return recovered
                except asyncio.CancelledError:
                    raise
                except Exception as reconciliation_error:
                    print(
                        f"[RENDER RECONCILIATION UNRESOLVED] "
                        f"{type(reconciliation_error).__name__}; no second service was created."
                    )
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError) as error:
            # The request may have reached Render even if the client did not
            # receive its response. Try read-only reconciliation before failing.
            try:
                recovered = await reconcile_render_service(
                    session,
                    api_url,
                    headers,
                    service_name=service_name,
                    owner_id=owner_id,
                    repo=repo,
                    branch=project_branch or GITHUB_BRANCH,
                    root_dir=root_dir,
                )
                if recovered is not None:
                    print(
                        f"[RENDER RECONCILED] Recovered existing service "
                        f"{recovered['id']} after a timed-out create request."
                    )
                    return recovered
            except asyncio.CancelledError:
                raise
            except Exception as reconciliation_error:
                print(
                    f"[RENDER RECONCILIATION UNRESOLVED] "
                    f"{type(reconciliation_error).__name__}; no second service was created."
                )
            raise RenderServiceCreationError(
                "Render service creation request ended without a definitive response.",
                creation_uncertain=True,
            ) from error

    try:
        return normalize_render_service_response(data, service_name)
    except RuntimeError as error:
        # A successful POST with an unusable response may still have created
        # a live service. Reopen a read-only session and verify its identity.
        try:
            async with aiohttp.ClientSession(timeout=timeout) as reconciliation_session:
                recovered = await reconcile_render_service(
                    reconciliation_session,
                    api_url,
                    headers,
                    service_name=service_name,
                    owner_id=owner_id,
                    repo=repo,
                    branch=project_branch or GITHUB_BRANCH,
                    root_dir=root_dir,
                )
                if recovered is not None:
                    print(
                        f"[RENDER RECONCILED] Recovered existing service "
                        f"{recovered['id']} after an unusable create response."
                    )
                    return recovered
        except asyncio.CancelledError:
            raise
        except Exception as reconciliation_error:
            print(
                f"[RENDER RECONCILIATION UNRESOLVED] "
                f"{type(reconciliation_error).__name__}; no second service was created."
            )
        raise RenderServiceCreationError(
            str(error), creation_uncertain=True
        ) from error


def mark_render_readiness_pending(order: Order) -> None:
    """Persist a created Render service as retryable until Discord is ready."""
    order.status = "DEPLOYMENT_RECOVERED"
    order.error_type = "RenderReadinessFailed"
    order.error_stage = "render_readiness"


async def persist_render_readiness_retry(order: Order) -> None:
    """Persist the pending state before scheduling checks of the existing service."""
    mark_render_readiness_pending(order)
    await save_order(order)
    schedule_recovered_order_verification(force_followup=True)


async def build_and_deploy_software_bot(
    order: Order,
    thread: discord.Thread
):
    if not GITHUB_TOKEN or not GITHUB_REPO:
        await retry_discord_request(thread.send,
            "⚠️ **Не можу опублікувати проєкт у GitHub.**\n\n"
            "Потрібні GITHUB_TOKEN та GITHUB_REPO у Render Environment."
        )
        return False

    # Validate once before generation or publishing. Never echo the raw
    # environment value in Discord messages.
    repo = validate_github_repo(GITHUB_REPO)

    if not RENDER_API_KEY:
        await retry_discord_request(thread.send,
            "⚠️ **Не можу створити сервіс у Render.**\n\n"
            "Потрібен RENDER_API_KEY у Render Environment."
        )
        return False

    if order.client_id != GROX_OWNER_ID:
        await retry_discord_request(thread.send,
            "🔒 Розгортання дозволене лише власнику Grox. "
            "GitHub і Render не змінювалися."
        )
        return False

    # Never start a second publication attempt for an order that already
    # has a durable GitHub/Render identity. The previous attempt may have
    # created a branch even if its response was lost; replaying generation
    # with a fresh random path would orphan or duplicate that publication.
    if any((
        order.project_repo_path,
        order.project_branch,
        order.project_commit_sha,
        order.render_service_name,
        order.render_service_id,
    )):
        order.error_type = "ExistingPublicationIdentity"
        order.error_stage = "publication_recovery_manual_review"
        await retry_discord_request(
            thread.send,
            "🔒 **Для цього замовлення вже збережено ідентифікатор публікації.**\n\n"
            "Я не створюватиму нову GitHub-гілку або Render-сервіс повторно. "
            "Спочатку потрібно перевірити наявну публікацію та відновити її стан вручну."
        )
        return False

    bot2 = is_bot2_project(order.task)
    generated_platform = "Discord" if bot2 else detect_bot_platform(order.task)

    try:
        validate_bot2_storage(bot2, BOT2_DATABASE_URL)
    except ValueError:
        await retry_discord_request(thread.send,
            "🔒 **Bot 2 потребує окрему постійну базу PostgreSQL.**\n\n"
            "BOT2_DATABASE_URL відсутній або не є коректною адресою PostgreSQL. Я зупинив створення до "
            "генерації, публікації в GitHub і запуску Render, щоб дані бота "
            "не зникали після перезапуску безкоштовного сервісу. "
            "Налаштуй окремий BOT2_DATABASE_URL у Render Environment Grox."
        )
        return False

    if generated_platform != "Discord":
        await retry_discord_request(thread.send,
            "⚠️ **Зараз Grox автоматично створює лише Discord-ботів.**\n\n"
            "Інші платформи не розгортатиму, щоб не передавати зайві облікові дані."
        )
        return False

    await notify_order_progress(thread,
        "🤖 **Генерую програмний проєкт...**\n\n"
        + ("Для Bot 2 застосовую окреме Discord-only технічне завдання та перевірки."
           if bot2 else "Створюю код, залежності та інструкції.")
    )

    # generate_software_project() already validates the files and raises
    # RuntimeError (with the list of problems) if validation fails, so
    # nothing is published to GitHub in that case.
    try:
        files = await generate_software_project(order.task)
    except Exception as error:
        order.error_type = type(error).__name__
        order.error_stage = "project_generation"
        raise

    # Ordinary generated bots are not provisioned with their own PostgreSQL
    # database. Never deploy code that reads DATABASE_URL unless it is Bot 2,
    # whose dedicated persistent database was validated above.
    if not bot2 and requires_database_url(files):
        await retry_discord_request(thread.send,
            "🔒 **Проєкт потребує DATABASE_URL, але окрема база для звичайних ботів не налаштована.**\n\n"
            "Я зупинив створення до запиту токена, публікації в GitHub і запуску Render. "
            "Не можна підставляти базу самого Grox. Спочатку потрібна окрема підтримувана база для цього бота."
        )
        return False

    # A generated bot may use Groq only with a dedicated key. Never reuse
    # Grox's own credential, and check this before reserving tokens or publishing.
    generated_groq_key = None
    if requires_groq_api_key(files):
        generated_groq_key = os.getenv("GROX_BUILDER_GROQ_API_KEY")
        if not generated_groq_key:
            await retry_discord_request(thread.send,
                "🔒 **Проєкт запитує GROQ_API_KEY, але окремий ключ для створених ботів не налаштований.**\n\n"
                "Я зупинив створення до публікації. Ключ самого Grox не передаватиму іншому проєкту. "
                "За потреби налаштуй окремий GROX_BUILDER_GROQ_API_KEY у Render Environment."
            )
            return False

    # Collect the credential only after code generation and its prerequisites
    # succeed. This minimizes how long the raw token remains in process memory
    # and avoids asking for a secret when generation cannot proceed.
    generated_token_result = await request_generated_discord_token(order, thread)
    if not generated_token_result:
        return False
    generated_discord_token, generated_bot_id = generated_token_result
    if generated_discord_token == DISCORD_TOKEN or (
        bot.user is not None and generated_bot_id == str(bot.user.id)
    ):
        await retry_discord_request(
            thread.send,
            "🔒 Токен належить самому Discord-застосунку Grox. Потрібен окремий застосунок.",
        )
        return False

    # Prepare the isolated project branch before reserving a token. A bad
    # branch prefix must never consume a one-time token reservation.
    suffix = uuid.uuid4().hex[:6]
    root_dir = f"generated_projects/order_{order.order_id}_{suffix}"
    service_name = f"grox-order-{order.order_id}-{suffix}"
    project_branch = generated_project_branch(root_dir, GROX_PROJECTS_BRANCH)

    # The per-order token was supplied through a private modal and is held only
    # in memory here. Reserve its fingerprint before publishing or deploying.
    token_reserved, _token_fingerprint = await reserve_generated_discord_token(
        order.order_id, generated_discord_token, generated_bot_id
    )
    if not token_reserved:
        await retry_discord_request(thread.send,
            "🔒 **Цей Discord-токен уже закріплений за іншим проєктом.**\n\n"
            "Я зупинив створення до публікації в GitHub і запуску в Render. "
            "Для нового бота потрібен окремий токен його Discord-застосунку. "
            "Створи нове замовлення та передай новий токен лише через приватну форму Grox."
        )
        return False

    # Notify before persisting the publication intent. Once the durable
    # identity exists, avoid a Discord await before the GitHub write: a failed
    # notification must not strand an order in manual review without a branch.
    await notify_order_progress(thread, "📦 **Публікую перевірені файли в GitHub...**")

    # Persist the stable publication identity before the first GitHub
    # write. If the process is cancelled or the API outcome becomes uncertain,
    # Neon still records exactly which repository path and branch need review.
    order.project_repo_path = root_dir
    order.project_branch = project_branch
    order.project_commit_sha = None
    order.error_type = None
    order.error_stage = "github_publish"
    try:
        await save_order(order)
    except Exception as error:
        order.error_type = type(error).__name__
        order.error_stage = "persist_github_publication_intent"
        try:
            await release_generated_discord_token(
                order.order_id, generated_discord_token
            )
        except Exception as release_error:
            print(
                f"[TOKEN RESERVATION RELEASE ERROR] {type(release_error).__name__}; "
                "reservation retained for manual review."
            )
        raise

    try:
        async with GITHUB_WRITE_LOCK:
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=120)
            ) as github_session:
                publish_result = await publish_files_atomically(
                    github_session,
                    GITHUB_API_URL,
                    {
                        "Authorization": f"Bearer {GITHUB_TOKEN}",
                        "Accept": "application/vnd.github+json",
                        "X-GitHub-Api-Version": "2022-11-28",
                    },
                    repo,
                    project_branch,
                    root_dir,
                    files,
                    f"Grox: publish complete project for order #{order.order_id}",
                    create_branch_if_missing=True,
                    base_branch=GITHUB_BRANCH,
                )
    except Exception as error:
        order.error_type = type(error).__name__
        order.error_stage = "github_publish"
        print(
            f"[GITHUB ATOMIC PUBLISH ERROR] {type(error).__name__}; "
            "project was not sent to Render."
        )
        if isinstance(error, GitHubPublicationOutcomeUncertain):
            # The commit object was created before the ref write. Persist its
            # exact SHA so manual reconciliation can distinguish this publish
            # from an unrelated commit even when GitHub read-back was unavailable.
            expected_sha = getattr(error, "expected_commit_sha", None)
            if isinstance(expected_sha, str) and re.fullmatch(r"[a-f0-9]{40}", expected_sha):
                order.project_commit_sha = expected_sha
                try:
                    await save_order(order)
                except Exception as persist_error:
                    print(
                        "[GITHUB UNCERTAIN CHECKPOINT ERROR] Could not persist expected "
                        f"commit SHA ({type(persist_error).__name__}); "
                        "branch and path checkpoint retained for manual review."
                    )
            print(
                "[TOKEN RESERVATION RETAINED] GitHub publication outcome is uncertain; "
                "reservation retained for manual review."
            )
        else:
            try:
                await release_generated_discord_token(
                    order.order_id, generated_discord_token
                )
            except Exception as release_error:
                print(
                    f"[TOKEN RESERVATION RELEASE ERROR] {type(release_error).__name__}; "
                    "reservation retained for manual review."
                )
        await retry_discord_request(thread.send,
            "❌ **Не вдалося цілісно опублікувати проєкт у GitHub.**\n\n"
            "Я не створював Render-сервіс. Перевір GitHub та повтори спробу "
            "лише після з'ясування стану гілки."
        )
        return False

    # Store the commit SHA immediately after publication, before any Discord
    # notification or other await that could cancel this order.
    order.project_commit_sha = publish_result["commit"]
    order.error_type = None
    order.error_stage = None
    try:
        await save_order(order)
    except Exception as error:
        order.error_type = type(error).__name__
        order.error_stage = "persist_project_identity"
        # GitHub has already confirmed the commit. Keep the token reservation
        # even if Neon cannot persist its SHA; releasing it could allow the
        # same Discord bot token to be assigned to another project.
        print(
            "[TOKEN RESERVATION RETAINED] GitHub commit succeeded but Neon "
            "could not persist its identity; manual reconciliation is required."
        )
        raise

    await notify_order_progress(
        thread,
        f"✅ GitHub: усі {publish_result['files']} файлів опубліковано одним комітом."
    )

    # Every generated Discord bot must pass the same isolated self-test gate
    # before any Render service is created. Bot 2 has additional generation
    # policies, but it does not receive a weaker or separate sandbox boundary.
    sandbox_result = None
    order.sandbox_request_id = uuid.uuid4().hex
    order.sandbox_status = "RUNNING"
    try:
        await save_order(order)
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(
                total=450, connect=15, sock_read=15
            )
        ) as sandbox_session:
            sandbox_result = await run_generated_project_self_test(
                sandbox_session,
                GITHUB_API_URL,
                {
                    "Authorization": f"Bearer {GITHUB_TOKEN}",
                    "Accept": "application/vnd.github+json",
                    "X-GitHub-Api-Version": "2022-11-28",
                },
                repo,
                project_branch,
                root_dir,
                publish_result["commit"],
                order.sandbox_request_id,
                timeout_seconds=420,
                poll_interval=5,
            )
        order.sandbox_run_id = sandbox_result.get("run_id")
        order.sandbox_run_url = sandbox_result.get("run_url")
        if not sandbox_result.get("success"):
            order.sandbox_status = "FAILED"
            raise RuntimeError("The isolated generated Discord bot self-test failed.")
        order.sandbox_status = "PASSED"
        await save_order(order)
    except Exception as error:
        if order.sandbox_status == "RUNNING":
            order.sandbox_status = "UNKNOWN"
        order.status = "ERROR"
        order.error_type = type(error).__name__
        order.error_stage = "sandbox_self_test"
        try:
            await save_order(order)
        except Exception as save_error:
            print(
                f"[SANDBOX FAILURE PERSIST ERROR] {type(save_error).__name__}; "
                "order remains marked for manual review."
            )
        try:
            await release_generated_discord_token(
                order.order_id, generated_discord_token
            )
        except Exception as release_error:
            print(
                f"[TOKEN RESERVATION RELEASE ERROR] {type(release_error).__name__}; "
                "reservation retained for manual review."
            )
        await notify_order_progress(
            thread,
            "❌ **Ізольований самотест Discord-бота не пройшов.** "
            "Render-сервіс не створювався, токен не передавався в новий сервіс. "
            "Перевір права GITHUB_TOKEN: Contents: write та Actions: read. "
            "Після усунення причини перевірку можна повторити."
        )
        return False

    # Notify before persisting the Render identity. If this task is cancelled
    # during the Discord await, no recovery checkpoint is left for a service
    # that has not yet been created. After the checkpoint, proceed directly to POST.
    await notify_order_progress(thread, "☁️ **Створюю окремий Render-сервіс...**")

    # Persist the stable Render identity only after the sandbox has passed.
    # This lets recovery locate the exact service if the Render create call succeeds
    # but the following database write fails.
    order.render_service_name = service_name
    try:
        await save_order(order)
    except Exception as error:
        order.error_type = type(error).__name__
        order.error_stage = "persist_deployment_identity"
        try:
            await release_generated_discord_token(
                order.order_id, generated_discord_token
            )
        except Exception as release_error:
            print(
                f"[TOKEN RESERVATION RELEASE ERROR] {type(release_error).__name__}; "
                "reservation retained for manual review."
            )
        raise

    render_env: dict[str, str] = {}

    if generated_groq_key:
        render_env["GROQ_API_KEY"] = generated_groq_key

    if generated_platform == "Discord":
        render_env["DISCORD_TOKEN"] = generated_discord_token
    if bot2:
        render_env.update({
            "BOT2_MODE": "1",
            "BOT2_MIN_GUILD_MEMBERS": str(BOT2_MIN_GUILD_MEMBERS),
        })
        if BOT2_DATABASE_URL:
            render_env["DATABASE_URL"] = BOT2_DATABASE_URL

    try:
        render_info = await deploy_project_to_render(
            service_name,
            root_dir,
            extra_env=render_env,
            is_bot2_service=bot2,
            project_branch=project_branch,
        )
    except RenderServiceCreationError as error:
        order.error_type = type(error).__name__
        order.error_stage = "render_create"
        if not error.creation_uncertain:
            try:
                await release_generated_discord_token(
                    order.order_id, generated_discord_token
                )
            except Exception as release_error:
                print(
                    f"[TOKEN RESERVATION RELEASE ERROR] {type(release_error).__name__}; "
                    "reservation retained for manual review."
                )
        else:
            # The recovery worker scans INTERRUPTED orders. Preserve that
            # state for ambiguous POST outcomes so it can reconcile the exact
            # persisted service identity instead of leaving an ERROR it skips.
            order.status = "INTERRUPTED"
            print(
                "[RENDER CREATE OUTCOME UNCERTAIN] Discord token reservation retained; "
                "Render may have created the service. Order queued for reconciliation."
            )
        raise

    order.render_service_id = render_info.get("id")
    order.deployment_url = render_info.get("url")
    try:
        await save_order(order)
    except Exception as error:
        order.error_type = type(error).__name__
        order.error_stage = "persist_render_identity"
        raise

    try:
        await trigger_render_commit_deploy(
            order.render_service_id,
            order.project_commit_sha,
        )
    except Exception as error:
        order.error_type = type(error).__name__
        order.error_stage = "render_commit_deploy"
        raise

    if bot2:
        # Use the same Render deploy-state check as every other generated bot;
        # Bot 2 exposes its health payload at /health rather than /.
        ready = await wait_for_generated_service_ready(
            order.deployment_url,
            thread,
            service_id=order.render_service_id,
            require_discord_ready=True,
            health_path="/health",
            invite_permissions=infer_invite_permissions(files),
            expected_bot_id=generated_bot_id,
            expected_commit_sha=order.project_commit_sha,
        )
        if not ready:
            # Keep the already-created service linked to this order. A
            # readiness timeout (especially guild_count == 0) is retryable:
            # the owner may invite the bot after the initial wait expires.
            await persist_render_readiness_retry(order)
            await notify_order_progress(
                thread,
                "🕒 **Замовлення збережено для повторної перевірки.** "
                "Render-сервіс не створюватиму повторно. Додай бота на сервер; "
                "Grox ще раз перевірить його готовність."
            )
            return False
        await notify_order_progress(
            thread,
            "📁 GitHub: `" + repo + "/" + root_dir + "`\n"
            + (f"🌐 Render: {order.deployment_url}" if order.deployment_url else "")
        )
        return True

    # A successful Render API response means only that a service record was created.
    ready = await wait_for_generated_service_ready(
        order.deployment_url,
        thread,
        service_id=order.render_service_id,
        require_discord_ready=(generated_platform == "Discord"),
        invite_permissions=infer_invite_permissions(files),
        expected_bot_id=generated_bot_id,
        expected_commit_sha=order.project_commit_sha,
    )
    if not ready:
        # Keep the already-created regular Discord service linked to this
        # order and retry readiness checks instead of leaving it IN_PROGRESS
        # or creating another Render service on a future attempt.
        await persist_render_readiness_retry(order)
        await notify_order_progress(
            thread,
            "🕒 **Замовлення збережено для повторної перевірки.** "
            "Render-сервіс уже створено; додай бота на Discord-сервер. "
            "Grox повторно перевірить його готовність без створення дубліката."
        )
        return False

    message = (
        "📦 **Проєкт опубліковано в GitHub і запущено в Render.**\n\n"
        f"📁 GitHub: `{repo}/{root_dir}`\n"
    )
    if order.deployment_url:
        message += f"🌐 Render: {order.deployment_url}\n"
    message += (
        "\n⚠️ Відповідь API підтверджує створення сервісу, "
        "але не є повним тестом функціональності проєкту."
    )
    await notify_order_progress(thread, message)
    return True


async def create_order_thread_with_retry(message: discord.Message, order: Order):
    """Create the order thread, patiently retrying Discord 429s without losing the order."""
    attempt = 0
    while True:
        try:
            return await message.create_thread(
                name=f"Grox Order #{order.order_id}",
                auto_archive_duration=1440,
            )
        except discord.HTTPException as error:
            if error.status != 429:
                raise
            attempt += 1
            delay, reason = discord_retry_delay(error, attempt)
            print(
                f"[THREAD RATE LIMIT] order=#{order.order_id}; {reason}; "
                f"retrying in {delay}s (attempt {attempt})."
            )
            # Keep the saved order and active slot. Do not mark it ERROR or
            # create another order just because Discord temporarily blocks API calls.
            await asyncio.sleep(delay)


# ============================================================
# PROCESS ONE ORDER
# ============================================================

def initial_task_from_trigger_message(message: discord.Message) -> str:
    """Return the text from the Discord message that created this order."""
    return (getattr(message, "content", None) or "").strip()


async def process_order(
    message: discord.Message
):
    if message.author.id != GROX_OWNER_ID:
        return

    # Capacity and duplicate checks were completed synchronously in
    # on_message before this task was scheduled.
    # Do not reject this message merely because its slot is already reserved.
    # Capacity was reserved synchronously in on_message before this task
    # was scheduled, so simultaneous Discord messages cannot overbook slots.
    active_orders.add(message.id)
    active_slot_released = False
    current_stage = "create_order"

    def release_active_client_slot():
        nonlocal active_slot_released
        if active_slot_released:
            return
        release_order_slot(
            message.id,
            message.author.id,
            active_orders,
            active_clients,
        )
        active_slot_released = True

    try:
        # ====================================================
        # CREATE ORDER
        # ====================================================

        current_stage = "create_order"
        order = await create_order(
            message
        )
        if order is None:
            return
        await save_order(order)

        # ====================================================
        # CREATE THREAD
        # ====================================================

        current_stage = "create_thread"
        try:
            thread = await create_order_thread_with_retry(message, order)

        except discord.Forbidden as error:
            await retry_discord_request(message.channel.send,
                f"{message.author.mention}, "
                f"я знайшов ваше замовлення, "
                f"але мені не вистачає прав "
                f"для створення thread."
            )

            order.status = "ERROR"
            order.error_type = type(error).__name__
            order.error_stage = current_stage
            await save_order(order)
            return

        except Exception as error:
            print(
                f"[THREAD ERROR] {safe_exception(error)}; details omitted."
            )

            print("[TRACEBACK OMITTED] Деталі помилки приховано, щоб виключити витік секретів.")

            await retry_discord_request(message.channel.send,
                f"{message.author.mention}, "
                f"виникла технічна помилка."
            )

            order.status = "ERROR"
            order.error_type = type(error).__name__
            order.error_stage = current_stage
            await save_order(order)
            return

        order.thread_id = thread.id
        await save_order(order)

        print(
            f"[THREAD CREATED] "
            f"order=#{order.order_id} "
            f"thread={thread.id}"
        )

        # ====================================================
        # GREETING
        # ====================================================

        await retry_discord_request(thread.send,
            f"👋 Вітаю, "
            f"{message.author.mention}!\n\n"
            f"🤖 **Grox прийняв ваше замовлення.**\n\n"
            f"🆔 Замовлення: "
            f"**#{order.order_id}**\n\n"
            f"💡 Вам не потрібно самостійно оцінювати завдання.\n\n"
            f"📋 Надішліть детальне ТЗ.\n\n"
            f"🧠 Grox уточнить вимоги, визначить тип проєкту та підготує результат."
        )

        # ====================================================
        # INITIAL CLIENT MESSAGE
        # ====================================================

        # The message that triggered this order is already the client's first
        # task. Reuse it instead of waiting for a second message in the new
        # thread; only fall back to wait_for when the trigger has no text.
        first_task = initial_task_from_trigger_message(message)
        if not first_task:
            def check_initial_task(
                msg: discord.Message
            ):
                return (
                    msg.author.id == order.client_id
                    and msg.channel.id == thread.id
                    and not msg.author.bot
                )

            current_stage = "wait_initial_task"
            try:
                initial_message = await bot.wait_for(
                    "message",
                    check=check_initial_task,
                    timeout=CLIENT_TIMEOUT
                )
            except asyncio.TimeoutError:
                await retry_discord_request(thread.send,
                    "⏰ Час очікування ТЗ минув.\\n\\n"
                    "Якщо ви все ще хочете "
                    "продовжити замовлення — "
                    "створіть нове замовлення."
                )

                order.status = "EXPIRED"
                await save_order(order)
                return

            first_task = (initial_message.content or "").strip()

        # ====================================================
        # CONVERSATIONAL REQUIREMENT DISCOVERY
        # ====================================================

        current_stage = "discover_requirements"
        final_task = await discover_requirements(
            order,
            thread,
            first_task
        )

        if not final_task:
            if order.status not in {"CANCELLED", "EXPIRED"}:
                order.status = "ERROR"
                order.error_type = "RequirementsNotCompleted"
                order.error_stage = "discover_requirements"
            await save_order(order)
            return

        if len(final_task) > MAX_TASK_LENGTH:
            await retry_discord_request(thread.send,
                "⚠️ Фінальне ТЗ перевищило дозволений обсяг. Я не обрізатиму його "
                "автоматично, щоб не втратити важливі вимоги. Скороти початковий опис "
                "і створи нове замовлення."
            )
            order.status = "ERROR"
            order.error_type = "FinalTaskTooLong"
            order.error_stage = "validate_final_task"
            await save_order(order)
            return

        order.task = final_task
        await save_order(order)

        await retry_discord_request(thread.send,
            "📋 **Фінальне ТЗ сформовано.**\n\n"
            "🧠 Тепер перевірю тип проєкту та підготую його виконання."
        )

        # ====================================================
        # CLIENT BUDGET
        # ====================================================

        order.client_budget = extract_budget(
            order.task
        )

        # ====================================================
        # START WORK — PRICE ESTIMATION DISABLED
        # ====================================================

        order.project_type = "IT-проєкт"
        order.complexity = "Не оцінюється"
        order.price_reason = ""
        order.budget = 0
        order.client_approved_price = True
        order.status = "IN_PROGRESS"
        await save_order(order)

        await retry_discord_request(thread.send,
            "✅ **Технічне завдання прийнято!**\n\n"
            "💰 Grox не оцінює вартість і не запитує погодження ціни.\n"
            "🤖 Починаю виконання проєкту..."
        )

        # ====================================================
        # PROJECT TYPE DETECTION
        # ====================================================

        website_project = is_website_project(order.task)

        # ====================================================
        # WEBSITE
        # ====================================================

        if website_project:
            await retry_discord_request(thread.send,
                "ℹ️ Grox зараз працює лише над створенням Discord-ботів. "
                "Створення сайтів і вебзастосунків вимкнено. "
                "Переформулюй ТЗ як завдання для Discord-бота."
            )
            order.status = "UNSUPPORTED"
            await save_order(order)
            return

        if is_software_bot_project(order.task):
            current_stage = "software_bot_build_and_deploy"
            try:
                success = await build_and_deploy_software_bot(
                    order,
                    thread
                )

            except Exception as error:
                print(
                    "========================================"
                )
                print(
                    "[SOFTWARE BOT PROCESS ERROR]"
                )
                print(
                    f"Type: {type(error).__name__}"
                )
                safe_error = safe_error_detail(error)
                print(f"Safe diagnostic: {safe_error}")
                print("[TRACEBACK OMITTED] Секрети та повний traceback не виводяться.")
                print(
                    "========================================"
                )

                if order.status == "INTERRUPTED":
                    failure_message = (
                        "⚠️ **Render не підтвердив результат створення сервісу однозначно.**\n\n"
                        "Grox перевірить, чи сервіс уже створено, і не створюватиме дублікат. "
                        "Не запускай це замовлення повторно, доки перевірка не завершиться."
                    )
                else:
                    failure_message = (
                        "❌ **Не вдалося завершити створення програмного бота.**\n\n"
                        "🔒 Фінальна передача заблокована.\n\n"
                        f"**Технічна причина:** `{safe_error}`"
                    )
                await retry_discord_request(thread.send, failure_message)

                # An ambiguous Render create outcome must remain INTERRUPTED so
                # startup reconciliation can find the already-created service.
                if order.status != "INTERRUPTED":
                    order.status = "ERROR"
                # Preserve the precise inner stage so startup recovery can select it.
                order.error_type = order.error_type or type(error).__name__
                order.error_stage = order.error_stage or current_stage
                return

            if not success:
                # A deliberately unsupported platform is not a technical failure.
                # Persist every terminal result; retryable deployments were
                # already saved by persist_render_readiness_retry().
                if detect_bot_platform(order.task) != "Discord":
                    order.status = "UNSUPPORTED"
                elif order.status != "DEPLOYMENT_RECOVERED":
                    order.status = "ERROR"
                    order.error_type = order.error_type or "BuildOrDeployReturnedFalse"
                    order.error_stage = order.error_stage or current_stage
                return

        # ====================================================
        # OTHER PROJECT — NOT SUPPORTED AUTOMATICALLY
        # ====================================================

        else:
            # Previously Grox said "Проєкт виконано" here although nothing
            # was built. It must not claim a delivery that did not happen.
            await retry_discord_request(thread.send,
                "ℹ️ **Цей тип проєкту Grox поки не створює автоматично.**\n\n"
                "Зараз Grox автоматично створює лише Discord-ботів. "
                "Ваше ТЗ збережено, замовлення "
                "не позначено як виконане."
            )

            order.status = "UNSUPPORTED"
            await save_order(order)
            return

        # ====================================================
        # PROJECT READY — PAYMENT TEMPORARILY DISABLED
        # ====================================================

        order.status = "COMPLETED"
        await save_order(order)

        # Queue and deliver the completion notice through the durable outbox.
        # A Discord send failure must never turn a deployed project into ERROR.
        await deliver_completion_notification(order, thread)

        # ====================================================
        # SITE PREVIEW
        # ====================================================

        if order.site_url:
            await retry_discord_request(thread.send,
                f"🌐 **Готовий результат:**\n"
                f"{order.site_url}"
            )

        # ====================================================
        # COMPLETED
        # ====================================================

        print(
            f"[SUCCESS] "
            f"Order #{order.order_id} "
            f"completed."
        )

        order.status = "COMPLETED"
        await save_order(order)

        if order.site_url:
            await retry_discord_request(thread.send,
                f"🔗 **Фінальний сайт:**\n"
                f"{order.site_url}"
            )

        # ====================================================
        # POST-DELIVERY CLIENT CONVERSATION
        # ====================================================

        # Free capacity before the optional follow-up chat, which may wait 24h.
        release_active_client_slot()
        active_orders.discard(message.id)

        await post_delivery_conversation(
            order,
            thread
        )

    except Exception as error:
        # Do not leave a failed order marked WAITING_TZ or IN_PROGRESS.
        # Completed/expired/unsupported orders keep their terminal status.
        if "order" in locals() and order.status not in {
            "COMPLETED", "ERROR", "EXPIRED", "CANCELLED", "QA_FAILED",
            "UNSUPPORTED", "INTERRUPTED", "DEPLOYMENT_RECOVERED",
        }:
            order.status = "ERROR"
        if "order" in locals() and order.status == "ERROR":
            order.error_type = order.error_type or type(error).__name__
            order.error_stage = order.error_stage or current_stage

        print(
            "========================================"
        )

        print(
            "🔥 ORDER ERROR"
        )

        print(
            f"Type: {type(error).__name__}"
        )

        safe_error = safe_error_detail(error)
        print(f"Safe diagnostic: {safe_error}")
        print("[TRACEBACK OMITTED] Секрети та повний traceback не виводяться.")

        print(
            "========================================"
        )

        # Once the project is completed, a notification failure belongs to
        # the durable outbox; never send a contradictory "technical failure".
        if not ("order" in locals() and order.status == "COMPLETED"):
            try:
                await retry_discord_request(message.channel.send,
                    f"{message.author.mention}, "
                    f"під час обробки замовлення сталася технічна помилка.\n"
                    f"Безпечна причина: `{safe_error}`"
                )
            except Exception:
                pass

    finally:
        if "order" in locals() and order is not None:
            current_task = asyncio.current_task()
            if (
                current_task is not None
                and current_task.cancelling()
                and order.status not in {
                    "COMPLETED", "ERROR", "EXPIRED", "CANCELLED",
                    "QA_FAILED", "UNSUPPORTED", "INTERRUPTED",
                    "DEPLOYMENT_RECOVERED",
                }
            ):
                order.status = "INTERRUPTED"
            try:
                await save_order(order)
            except Exception as persist_error:
                print(
                    f"[DATABASE ERROR] Could not persist order "
                    f"#{order.order_id}: {type(persist_error).__name__}; details omitted."
                )

        # Release while the message ID is still reserved; release_order_slot()
        # uses membership in active_orders to decrement active_clients.
        release_active_client_slot()
        active_orders.discard(message.id)


# ============================================================
# BOT READY
# ============================================================

@bot.event
async def on_ready():
    global discord_ready, application_commands_synced, recovered_order_verification_task
    # Keep readiness closed until application commands are confirmed synced.
    discord_ready = False
    if not application_commands_synced:
        try:
            synced_commands = await bot.tree.sync()
            print(f"[DISCORD] Synced {len(synced_commands)} application commands.")
            application_commands_synced = True
        except Exception as error:
            print(f"[DISCORD] Application command sync failed: {type(error).__name__}")
    discord_ready = application_commands_synced
    # If a verification task is still unwinding from a disconnect, make sure
    # it schedules one fresh pass after the gateway is ready again.
    schedule_recovered_order_verification(force_followup=True)
    completion_retry_task = asyncio.create_task(
        run_completion_notification_retry_loop(),
        name="retry-completion-notification-outbox",
    )
    order_tasks.add(completion_retry_task)
    completion_retry_task.add_done_callback(order_tasks.discard)
    print(
        "========================================"
    )

    print(
        f"🤖 Grox ONLINE: {bot.user}"
    )

    print(
        f"🆔 Bot ID: {bot.user.id}"
    )

    print(
        f"🧠 Groq model: {GROQ_MODEL}"
    )

    print(
        f"📡 Client channel: "
        f"{CLIENT_CHANNEL_ID}"
    )

    print("🌐 Website generation: DISABLED (Discord-only mode).")

    print(
        f"🤖 Software bot generation: "
        f"{'YES' if GITHUB_TOKEN and GITHUB_REPO and RENDER_API_KEY else 'NO'}"
    )

    print(
        "🚀 Grox готовий!"
    )

    print(
        "========================================"
    )


@bot.event
async def on_disconnect():
    global discord_ready
    discord_ready = False
    print("[DISCORD] Gateway disconnected; waiting for reconnect...")


@bot.event
async def on_resumed():
    global discord_ready
    # A resumed Gateway session is ready only if app commands were synced earlier.
    discord_ready = application_commands_synced
    if discord_ready:
        print("[DISCORD] Gateway session resumed.")
        # A task started before the disconnect may still be unwinding.
        schedule_recovered_order_verification(force_followup=True)
    else:
        print("[DISCORD] Gateway session resumed; application command sync is still pending.")


# ============================================================
# MESSAGE HANDLER
# ============================================================

@bot.event
async def on_message(
    message: discord.Message
):
    if message.author.bot:
        return

    # Grox is a private assistant for its owner only. Ignore everyone else
    # before command processing or order detection, so outsiders cannot use
    # Groq, Vercel, GitHub, or Render resources.
    if message.author.id != GROX_OWNER_ID:
        return

    # Always process commands first.
    await bot.process_commands(
        message
    )

    # Only detect NEW orders in the configured client channel.
    #
    # Messages inside Grox threads are intentionally NOT treated
    # as new orders. They are handled by the active wait_for()
    # listeners in process_order().
    if message.channel.id != CLIENT_CHANNEL_ID:
        return

    if not is_order_message(
        message.content
    ):
        return

    # Suppress rapid identical prompts. If Discord rate-limits the acknowledgement,
    # users often resend the same request; creating another order would make duplicates.
    prompt_key = (
        message.author.id,
        hashlib.sha256(normalize_user_text(message.content).encode("utf-8")).hexdigest(),
    )
    now = time.monotonic()
    expired_keys = [
        key for key, (seen_at, original_message_id) in recent_order_prompts.items()
        if original_message_id not in active_orders
        and now - seen_at >= DUPLICATE_ORDER_WINDOW_SECONDS
    ]
    for key in expired_keys:
        recent_order_prompts.pop(key, None)
    previous_seen = recent_order_prompts.get(prompt_key)
    if previous_seen is not None and (
        previous_seen[1] in active_orders
        or now - previous_seen[0] < DUPLICATE_ORDER_WINDOW_SECONDS
    ):
        print(
            f"[DUPLICATE ORDER SUPPRESSED] user_id={message.author.id} "
            f"message_id={message.id}; same prompt repeated within "
            f"{DUPLICATE_ORDER_WINDOW_SECONDS}s."
        )
        try:
            await retry_discord_request(message.reply,
                "Я вже отримав такий самий запит і обробляю його. "
                "Не надсилай його повторно — це створить дублікати."
            )
        except Exception:
            pass
        return

    # Reserve synchronously before scheduling process_order. This helper
    # performs the duplicate and capacity checks without yielding to another
    # event-loop task, preventing simultaneous messages from overbooking.
    reservation = reserve_order_slot(
        message.id,
        message.author.id,
        active_orders,
        active_clients,
        MAX_ACTIVE_ORDERS_PER_USER,
    )
    if reservation == "duplicate":
        return
    if reservation == "limit":
        try:
            await retry_discord_request(message.reply,
                f"⏳ У вас уже відкрито максимум замовлень "
                f"({MAX_ACTIVE_ORDERS_PER_USER}). Завершіть або "
                f"дочекайтеся закінчення поточних і спробуйте ще раз."
            )
        except Exception:
            pass
        return

    recent_order_prompts[prompt_key] = (now, message.id)

    print(
        f"[ORDER DETECTED] user_id={message.author.id} "
        f"message_id={message.id} "
        f"message_length={len(message.content)}"
    )

    task = asyncio.create_task(
        process_order(message),
        name=f"grox-order-{message.id}",
    )
    order_tasks.add(task)
    task.add_done_callback(order_tasks.discard)


# ============================================================
# HEALTH SERVER FOR RENDER
# ============================================================

discord_ready = False


async def health_handler(request):
    # Liveness: keep Render informed that the process is alive even if
    # Discord temporarily rate-limits the Render IP.
    return web.json_response({
        "status": "ok",
        "service": "grox",
        "discord_ready": discord_ready,
    })


async def readiness_handler(request):
    database_ready = False
    if db_pool is not None:
        try:
            async with db_pool.acquire() as connection:
                await connection.fetchval("SELECT 1")
            database_ready = True
        except Exception as error:
            print(f"[READINESS] Database check failed: {type(error).__name__}")

    if not discord_ready or not database_ready:
        status = "starting" if not discord_ready else "database_unavailable"
        return web.json_response(
            {
                "status": status,
                "discord_ready": discord_ready,
                "database_ready": database_ready,
            },
            status=503,
        )

    return web.json_response(
        {"status": "ok", "discord_ready": True, "database_ready": True},
        status=200,
    )


async def start_health_server():
    app = web.Application()
    app.router.add_get("/", health_handler)
    app.router.add_get("/healthz", health_handler)
    app.router.add_get("/readyz", readiness_handler)

    runner = web.AppRunner(app)
    await runner.setup()

    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()

    print(f"[HEALTH] Server listening on 0.0.0.0:{PORT}")
    print("[HEALTH] Liveness: / and /healthz; readiness: /readyz")
    return runner


def discord_retry_delay(error, attempt: int) -> tuple[int, str]:
    """Use cautious delays; Cloudflare 1015 needs a long pause."""
    response = getattr(error, "response", None)
    headers = getattr(response, "headers", {}) or {}
    retry_after = headers.get("Retry-After") or headers.get("retry-after")

    try:
        header_delay = max(0, int(float(retry_after))) if retry_after else 0
    except (TypeError, ValueError):
        header_delay = 0

    error_text = str(error).casefold()
    is_cloudflare_1015 = (
        "1015" in error_text
        or ("cloudflare" in error_text and "rate limited" in error_text)
        or ("cloudflare" in error_text and "too many requests" in error_text)
    )

    if is_cloudflare_1015:
        delay = max(header_delay, min(3600, 1800 * (2 ** min(attempt - 1, 1))))
        reason = "Cloudflare 1015 — довга пауза, щоб не посилювати блокування"
    elif getattr(error, "status", None) == 429 or "429" in error_text:
        delay = max(header_delay, min(900, 60 * (2 ** min(attempt - 1, 4))))
        reason = "Discord HTTP 429 — дотримуюся обмеження запитів"
    elif getattr(error, "status", None) in (401, 403):
        delay = max(header_delay, 3600)
        reason = "Discord відхилив авторизацію/доступ — довга пауза"
    else:
        delay = max(header_delay, min(300, 15 * (2 ** min(attempt - 1, 4))))
        reason = "тимчасова помилка підключення Discord"

    return delay, reason


# ============================================================
# MAIN
# ============================================================

async def main():
    global discord_ready

    print("🚀 Starting Grox...")
    health_runner = await start_health_server()
    attempt = 0
    shutdown_event = asyncio.Event()
    try:
        # Render sends SIGTERM during deploys. Interrupt retry waits so the
        # finally block can cancel background tasks and close resources.
        try:
            def request_shutdown():
                shutdown_event.set()
                asyncio.create_task(bot.close())

            asyncio.get_running_loop().add_signal_handler(
                signal.SIGTERM,
                request_shutdown,
            )
        except (NotImplementedError, RuntimeError):
            pass

        # Neon may be waking from autosuspend or briefly unavailable during
        # maintenance. Retry startup instead of exiting on the first failure.
        database_ready = False
        for db_attempt in range(1, 11):
            try:
                await initialize_database()
                database_ready = True
                break
            except asyncio.CancelledError:
                raise
            except Exception as error:
                delay = min(60, 5 * (2 ** min(db_attempt - 1, 4)))
                print(
                    f"[DATABASE] Startup attempt {db_attempt}/10 failed "
                    f"({type(error).__name__}). Retry in {delay}s."
                )
                if db_attempt < 10 and await wait_or_shutdown(shutdown_event, delay):
                    print("[SHUTDOWN] Stop requested during database retry delay.")
                    return
        if not database_ready:
            raise RuntimeError("Neon did not become available after 10 startup attempts.")
        if bot.is_closed():
            print("[SHUTDOWN] Stop requested during database startup.")
            return

        while True:
            attempt += 1
            discord_ready = False
            print(f"[DISCORD] Підключення до Discord (спроба {attempt})...")

            try:
                # discord.py handles normal gateway reconnects. This loop
                # handles errors during initial login/startup.
                await bot.start(DISCORD_TOKEN, reconnect=True)

                if bot.is_closed():
                    print("[DISCORD] Bot client closed; stopping supervisor.")
                    break

                raise RuntimeError(
                    "bot.start() завершився несподівано без закриття клієнта."
                )

            except asyncio.CancelledError:
                raise

            except (
                discord.LoginFailure,
                discord.PrivilegedIntentsRequired,
            ) as error:
                await close_http_session(bot)
                # LoginFailure is NOT a subclass of HTTPException, so it
                # used to fall into the generic handler and retry every
                # few minutes. It is a configuration problem.
                discord_ready = False
                delay = 3600
                print(
                    f"[DISCORD] Помилка конфігурації {type(error).__name__}. "
                    "Перевір DISCORD_TOKEN та Privileged Gateway Intents "
                    "(Message Content Intent) у Discord Developer Portal. "
                    f"Наступна спроба через {delay} секунд."
                )
                if await wait_or_shutdown(shutdown_event, delay):
                    print("[SHUTDOWN] Stop requested during Discord retry delay.")
                    break

            except discord.HTTPException as error:
                discord_ready = False
                await close_http_session(bot)
                delay, reason = discord_retry_delay(error, attempt)
                # Do not dump Cloudflare's full HTML challenge page into logs.
                print(
                    f"[DISCORD] HTTP-помилка "
                    f"{getattr(error, 'status', 'unknown')}: "
                    f"{type(error).__name__}."
                )
                print(f"[DISCORD] {reason}. Наступна спроба через {delay} секунд.")
                if await wait_or_shutdown(shutdown_event, delay):
                    print("[SHUTDOWN] Stop requested during Discord retry delay.")
                    break

            except (aiohttp.ClientError, OSError, asyncio.TimeoutError) as error:
                discord_ready = False
                await close_http_session(bot)
                delay = min(300, 15 * (2 ** min(attempt - 1, 4)))
                print(
                    f"[DISCORD] Мережева помилка {type(error).__name__}: "
                    f"{safe_exception(error)}. Повтор через {delay} секунд."
                )
                if await wait_or_shutdown(shutdown_event, delay):
                    print("[SHUTDOWN] Stop requested during Discord retry delay.")
                    break

            except Exception as error:
                discord_ready = False
                await close_http_session(bot)
                delay = min(300, 30 * (2 ** min(attempt - 1, 3)))
                print(
                    f"[DISCORD] Непередбачена помилка {type(error).__name__}: "
                    f"{safe_exception(error)}. Повтор через {delay} секунд."
                )
                print("[TRACEBACK OMITTED] Деталі помилки приховано, щоб виключити витік секретів.")
                if await wait_or_shutdown(shutdown_event, delay):
                    print("[SHUTDOWN] Stop requested during Discord retry delay.")
                    break

    finally:
        discord_ready = False
        await cancel_order_tasks()
        if not bot.is_closed():
            await bot.close()
        await health_runner.cleanup()
        await close_database()


# ============================================================
# START
# ============================================================

if __name__ == "__main__":
    try:
        asyncio.run(
            main()
        )

    except KeyboardInterrupt:
        print(
            "🛑 Grox stopped."
        )
