import asyncio
import ast
import io
import tokenize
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
from github_atomic_publish import publish_files_atomically, generated_project_branch
from groq_retry import (is_groq_tpm_limit_error, is_retryable_groq_status,
                        parse_retry_delay_seconds, provider_retry_delay_hint,
                        select_retry_delay_seconds)
from ai_response_validation import ensure_supported_finish_reason
from provider_request_lock import run_provider_request
from discord_identity import fetch_generated_discord_bot_identity, discord_bot_identity_matches
from ai_provider_config import (
    resolve_ai_provider_settings,
    build_chat_completion_request,
    is_retryable_provider_status,
)
from project_generation import generate_discord_project
from render_deploy import build_render_service_payload, normalize_render_service_response, find_existing_render_service, RenderServiceConflictError, normalize_discord_token, requires_groq_api_key, requires_zai_api_key, validate_dedicated_provider_key, validate_bot2_storage, RenderServiceCreationError, render_creation_outcome_uncertain, is_permanent_render_api_error
from grox_platform import detect_bot_platform, is_website_project
from order_limits import reserve_order_slot, release_order_slot
from order_recovery import mark_order_interrupted
from discord_invite_permissions import infer_invite_permissions
from shutdown_control import wait_or_shutdown
from discord_session import close_http_session
from env_config import normalize_groq_tpm_settings, parse_int_setting
from qa_diagnostics import safe_qa_url
from runtime_coordination import allocate_order_id, insert_order_if_new, validate_order_id_sequence
import asyncpg
from aiohttp import web

import discord
from discord.ext import commands

from playwright.async_api import async_playwright



# ============================================================
# ENVIRONMENT VARIABLES
# ============================================================

DISCORD_TOKEN = normalize_discord_token(os.getenv("DISCORD_TOKEN"))
GROQ_API_KEY = os.getenv("GROQ_API_KEY")
ZAI_API_KEY = os.getenv("ZAI_API_KEY")
ZAI_API_BASE_URL = "https://api.z.ai/api/paas/v4"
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

# Token for a generated Discord bot (for example Grox Builder).
# Never hardcode it or put it into GitHub; Grox passes it to Render as an env var.
GENERATED_DISCORD_TOKEN = normalize_discord_token(
    os.getenv("GROX_BUILDER_DISCORD_TOKEN")
    or os.getenv("BUILDER_DISCORD_TOKEN")
)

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
# Z.ai is the default for new configurations. Production remains explicitly
# pinned to Groq through AI_PROVIDER=groq until the provider is deliberately switched.
AI_PROVIDER, AI_MODEL = resolve_ai_provider_settings(os.environ)
ZAI_MODEL = AI_MODEL if AI_PROVIDER == "zai" else os.getenv("ZAI_MODEL", "glm-4.7-flash").strip() or "glm-4.7-flash"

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

GROQ_RETRIES = parse_int_setting(os.getenv("GROQ_RETRIES", os.getenv("GEMINI_RETRIES")), 4, minimum=0, maximum=8)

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

provider_key_variable = "ZAI_API_KEY" if AI_PROVIDER == "zai" else "GROQ_API_KEY"
required_variables = {
    "DISCORD_TOKEN": DISCORD_TOKEN,
    provider_key_variable: (ZAI_API_KEY if AI_PROVIDER == "zai" else GROQ_API_KEY),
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

if AI_PROVIDER not in {"zai", "groq"}:
    raise RuntimeError("AI_PROVIDER повинен бути zai або groq.")
if AI_PROVIDER == "zai" and ZAI_MODEL != "glm-4.7-flash":
    raise RuntimeError("Для безкоштовного режиму Z.ai дозволена лише модель glm-4.7-flash.")
if AI_PROVIDER == "zai" and not ZAI_API_KEY:
    raise RuntimeError("Для AI_PROVIDER=zai потрібна Environment Variable: ZAI_API_KEY")
if AI_PROVIDER == "groq" and not GROQ_API_KEY:
    raise RuntimeError("Для AI_PROVIDER=groq потрібна Environment Variable: GROQ_API_KEY")

print(f"[AI] Provider configured: {AI_PROVIDER}; model: {ZAI_MODEL if AI_PROVIDER == 'zai' else GROQ_MODEL}")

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
    deployment_url: str | None = None
    render_service_id: str | None = None
    render_service_name: str | None = None

    status: str = "WAITING_TZ"
    interrupted_from_status: str | None = None
    processing_stage: str | None = None

    # Safe diagnostic metadata for future failed orders (no raw exception text).
    error_type: str | None = None
    error_stage: str | None = None

    # Used to prevent stale/duplicate approval handling.
    approval_message_id: int = 0


active_orders: set[int] = set()
order_tasks: set[asyncio.Task] = set()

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
    """Validate the database and mark active orders interrupted after restart."""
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
        # Tables and sequence must be provisioned by the owner-run migration.
        # The runtime role intentionally has no CREATE/ALTER privileges.
        try:
            await connection.execute(
                "SELECT 1 FROM public.grox_orders LIMIT 0"
            )
            await connection.execute(
                "SELECT 1 FROM public.grox_discord_token_reservations LIMIT 0"
            )
        except Exception as error:
            raise RuntimeError(
                "Grox database tables are missing or inaccessible. "
                "Run migrations/001_grox_database.sql as the database owner."
            ) from error

        # Verify the owner-run migration has prepared the sequence.
        await validate_order_id_sequence(connection)
        restored = await connection.fetchval(
            "SELECT COUNT(*) FROM grox_orders"
        )
        interrupted_result = await connection.execute(
            """
            UPDATE grox_orders
            SET status = 'INTERRUPTED',
                payload = jsonb_set(
                    jsonb_set(
                        jsonb_set(
                            jsonb_set(
                                payload,
                                '{status}',
                                to_jsonb('INTERRUPTED'::text),
                                true
                            ),
                            '{interrupted_from_status}',
                            to_jsonb(status),
                            true
                        ),
                        '{error_type}',
                        to_jsonb('ProcessInterrupted'::text),
                        true
                    ),
                    '{error_stage}',
                    to_jsonb(COALESCE(NULLIF(payload->>'processing_stage', ''), 'process_restart')::text),
                    true
                ),
                updated_at = NOW()
            WHERE status IN ('WAITING_TZ', 'IN_PROGRESS')
            """
        )
        # These stages are guaranteed to precede every GitHub/Render side effect.
        # Release only reservations tied to orders interrupted at those stages.
        released_reservations = await connection.execute(
            """
            DELETE FROM grox_discord_token_reservations AS reservations
            USING grox_orders AS orders
            WHERE reservations.order_id = orders.order_id
              AND orders.status = 'INTERRUPTED'
              AND orders.payload->>'error_type' = 'ProcessInterrupted'
              AND orders.payload->>'processing_stage' IN (
                  'token_reserving',
                  'token_reserved',
                  'github_publish',
                  'github_published'
              )
            """
        )

    interrupted = int(interrupted_result.rsplit(" ", 1)[-1])
    released = int(released_reservations.rsplit(" ", 1)[-1])


    print(
        f"[DATABASE] Neon connected; found {restored} saved order(s); "
        f"marked {interrupted} interrupted order(s); "
        f"released {released} pre-Render token reservation(s)."
    )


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


async def reserve_generated_discord_token(order_id: int, token: str) -> tuple[bool, str]:
    """Persist only a one-way token fingerprint; never store the raw bot token."""
    if db_pool is None:
        raise RuntimeError("Grox database is not initialized.")
    if not isinstance(token, str) or len(token) < 30:
        raise RuntimeError("Токен нового Discord-бота відсутній або має неправильний формат.")

    fingerprint = hashlib.sha256(token.encode("utf-8")).hexdigest()
    async with db_pool.acquire() as connection:
        inserted = await connection.fetchval(
            """
            INSERT INTO grox_discord_token_reservations (token_fingerprint, order_id)
            VALUES ($1, $2)
            ON CONFLICT (token_fingerprint) DO NOTHING
            RETURNING token_fingerprint
            """,
            fingerprint,
            order_id,
        )
        if inserted:
            return True, fingerprint

        # A reservation is permanent for this deployment attempt. Even a
        # retry of the same order must not create a second Render service
        # with the same token; that would start a second Gateway session.
        return False, fingerprint


async def release_generated_discord_token(order_id: int, token: str) -> bool:
    """Release a token reservation only when no Render service was created."""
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
                        discord_message_id = EXCLUDED.discord_message_id,
                        client_id = EXCLUDED.client_id,
                        status = EXCLUDED.status,
                        payload = EXCLUDED.payload,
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
    return contains_service_keyword(text)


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
        raise ValueError("Порожній запит до AI-провайдера.")

    provider = AI_PROVIDER
    is_zai = provider == "zai"
    provider_name = "Z.ai" if is_zai else "Groq"
    api_key = ZAI_API_KEY if is_zai else GROQ_API_KEY
    model = AI_MODEL
    last_error = None
    total_attempts = max(1, GROQ_RETRIES + 1)
    estimated_input_tokens = estimate_groq_prompt_tokens(prompt)

    if is_zai:
        current_max_output_tokens = max(256, int(max_output_tokens))
    else:
        available_output_tokens = GROQ_TPM_LIMIT - GROQ_TPM_RESERVE - estimated_input_tokens
        if available_output_tokens < GROQ_MIN_COMPLETION_TOKENS:
            raise RuntimeError(
                "Запит до Groq завеликий для поточного ліміту TPM. "
                "Скороти контекст або розбий завдання на частини."
            )
        current_max_output_tokens = min(
            max(GROQ_MIN_COMPLETION_TOKENS, int(max_output_tokens)),
            available_output_tokens,
        )

    endpoint, headers, payload = build_chat_completion_request(
        provider, model, prompt, current_max_output_tokens, api_key
    )
    timeout = aiohttp.ClientTimeout(total=GROQ_API_TIMEOUT_SECONDS)

    for attempt in range(1, total_attempts + 1):
        retry_delay_hint = None
        groq_413_reduced = False
        try:
            # Count every retry attempt: failed/413 requests can still consume
            # provider-side rate budget. Leave the configured reserve for other usage.
            if not is_zai:
                await reserve_groq_tpm_capacity(
                    estimated_input_tokens + int(payload["max_completion_tokens"])
                )
            print(f"[{provider_name}] Attempt {attempt}/{total_attempts} model={model}")

            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(
                    endpoint,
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
                        retry_delay_hint = provider_retry_delay_hint(
                            response.headers,
                            provider,
                            response.status,
                            is_tpm_limit=is_groq_tpm_limit_error(
                                response.status, error_message
                            ),
                        )
                        raise RuntimeError(
                            f"{provider_name} API HTTP {response.status}: {error_message[:500]}"
                        )

                    if not isinstance(data, dict):
                        raise RuntimeError(f"{provider_name} API повернув JSON неочікуваного формату.")

                    choices = data.get("choices")
                    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
                        raise RuntimeError(f"{provider_name} API не повернув список choices у відповіді.")

                    response_choice = choices[0]
                    response_message = response_choice.get("message")
                    content = (
                        response_message.get("content")
                        if isinstance(response_message, dict)
                        else None
                    )
                    if not isinstance(content, str) or not content.strip():
                        raise RuntimeError(f"{provider_name} повернув порожню або некоректну відповідь.")

                    usage = data.get("usage")
                    if isinstance(usage, dict):
                        print(
                            f"[{provider_name}] Usage: "
                            f"prompt={usage.get('prompt_tokens', 'unknown')} "
                            f"completion={usage.get('completion_tokens', 'unknown')} "
                            f"total={usage.get('total_tokens', 'unknown')}"
                        )
                    finish_reason = response_choice.get("finish_reason")
                    ensure_supported_finish_reason(
                        finish_reason, f"{provider_name} completion"
                    )
                    if finish_reason == "length":
                        print(
                            f"[{provider_name}] WARNING: response reached the output token limit; "
                            "the generated content may be incomplete."
                        )
                        # Callers that do not explicitly handle response metadata
                        # must never consume a truncated answer (notably HTML,
                        # requirement analysis, website fixes, and chat replies).
                        if not return_metadata:
                            raise RuntimeError(
                                "Відповідь обрізана за лімітом токенів; "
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
                f"[{provider_name} ERROR] Attempt {attempt}/{total_attempts}: "
                f"{safe_error_detail(error)}"
            )
            error_text = str(error).lower()

            # A 413 from Groq can mean the reserved completion budget would
            # exceed TPM. Reduce the output reservation before retrying.
            if not is_zai and "413" in error_text and payload["max_completion_tokens"] > GROQ_MIN_COMPLETION_TOKENS:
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

                previous_limit = payload["max_completion_tokens"]
                payload["max_completion_tokens"] = max(
                    GROQ_MIN_COMPLETION_TOKENS,
                    min(previous_limit - 1, reduced),
                )
                groq_413_reduced = payload["max_completion_tokens"] < previous_limit
                if groq_413_reduced:
                    print(
                        "[GROQ] HTTP 413: reduced max_completion_tokens to "
                        f"{payload['max_completion_tokens']} and will retry."
                    )
                else:
                    print(
                        "[GROQ] HTTP 413: output budget is already at its minimum; "
                        "the unchanged request will not be retried."
                    )

            # asyncio.TimeoutError and aiohttp network errors often have an
            # EMPTY message, so the text check below cannot recognise them.
            status_match = re.search(
                r"\bHTTP\s+(\d{3})\b",
                str(error),
                re.IGNORECASE,
            )
            if status_match:
                http_status = int(status_match.group(1))
                # Z.ai HTTP 413 indicates this request is too large; retrying
                # the identical payload cannot fix it. Groq keeps its separate
                # TPM-aware 413 reduction logic above.
                temporary = is_retryable_provider_status(provider, http_status)
                if not is_zai and http_status == 413 and not groq_413_reduced:
                    temporary = False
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
            delay = select_retry_delay_seconds(delay, retry_delay_hint)
            print(f"[{provider_name}] Тимчасова помилка. Повтор через {delay:.1f}s...")
            await asyncio.sleep(delay)

    last_error_detail = (
        safe_error_detail(last_error)
        if last_error is not None
        else "невідома помилка"
    )
    raise RuntimeError(
        f"{provider_name} тимчасово недоступний після {total_attempts} спроб. "
        f"Остання помилка: {last_error_detail}"
    )


async def groq_request(
    prompt: str,
    max_output_tokens: int,
    return_metadata: bool = False,
):
    """Apply Groq's shared TPM lock only to Groq requests."""
    return await run_provider_request(
        AI_PROVIDER,
        GROQ_REQUEST_LOCK,
        _groq_request_unlocked,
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

    # Keep response metadata so any provider's length-truncated answer can be
    # continued instead of being discarded by the shared request function.
    generation = await groq_request(
        prompt,
        max_output_tokens=3000,
        return_metadata=True,
    )
    ensure_supported_finish_reason(
        generation.get("finish_reason"), "формування технічного завдання"
    )
    result = generation["content"]

    # Continue only when the selected AI provider reports finish_reason="length".
    # Each continuation receives the accumulated text and must return only
    # the missing suffix, preventing the requirements stage from losing the
    # already generated specification or restarting the order.
    continuation_round = 0
    max_continuations = 3
    while generation.get("finish_reason") == "length" and continuation_round < max_continuations:
        continuation_round += 1
        # Reuse only a short task excerpt and the end of the partial answer.
        # Repeating the entire original prompt here doubled the context and
        # could exhaust the TPM budget before Groq could continue.
        previous_tail = result[-3500:]
        task_context = conversation[-2000:]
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
        ensure_supported_finish_reason(
            generation.get("finish_reason"), "продовження технічного завдання"
        )
        continuation = generation.get("content", "")
        if not isinstance(continuation, str) or not continuation.strip():
            raise RuntimeError(
                "AI-провайдер не повернув продовження обрізаного технічного завдання."
            )
        result += continuation

    if generation.get("finish_reason") == "length":
        raise RuntimeError(
            "AI-провайдер продовжував обрізати технічне завдання після "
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

    if not ready_match:
        raise RuntimeError(
            "AI-провайдер повернув некоректний формат аналізу вимог; "
            "створення проєкту зупинено."
        )

    ready = ready_match.group(1).upper() == "YES"
    question = question_match.group(1).strip() if question_match else ""
    final_tz = final_match.group(1).strip() if final_match else ""

    # Enforce the response contract instead of trusting contradictory model
    # output (for example READY: YES with an unanswered clarification).
    if ready and (not final_tz or question):
        raise RuntimeError(
            "AI-провайдер повернув суперечливе READY/QUESTION/FINAL_TZ; "
            "створення проєкту зупинено."
        )
    if not ready and (not question or final_tz):
        raise RuntimeError(
            "AI-провайдер повернув суперечливе READY/QUESTION/FINAL_TZ; "
            "створення проєкту зупинено."
        )

    # Detect an actual request to disclose credentials, not every mention
    # of words such as "key" or "token" in an ordinary project question.
    credential_terms = (
        r"(?:github\s*(?:pat|token)|api\s*key|access\s*key|"
        r"database\s*url|\.env|password\w*|token\w*|secret\w*|"
        r"private\s*key|парол\w*|токен\w*|секрет\w*|"
        r"ключ\s+(?:до\s+)?(?:api|доступу|авторизації|інтеграції|github|сервісу))"
    )
    disclosure_verbs = (
        r"(?:надішл\w*|введ\w*|вкаж\w*|надай\w*|"
        r"поділ\w*|встав\w*|скопію\w*|"
        r"send|share|provide|enter|paste|supply)"
    )
    credential_request = re.search(
        rf"(?:{disclosure_verbs}.{{0,100}}{credential_terms}|"
        rf"{credential_terms}.{{0,80}}{disclosure_verbs})",
        question,
        re.IGNORECASE | re.DOTALL,
    )
    if credential_request:
        # Never ask the client for a secret and never infer that one configured
        # integration (for example GitHub) satisfies another integration.
        ready = False
        final_tz = ""
        question = (
            "Внутрішня конфігурація інтеграції потребує перевірки "
            "власником Grox. Секретні дані клієнта не потрібні."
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
- Повідомлення клієнта в розмові — єдине першоджерело вимог.
- Чернетка нижче — лише допоміжний список для звірки, а не джерело нових вимог.
- Перевір кожен пункт чернетки за повідомленнями клієнта: залишай лише підтверджене.
- Якщо чернетка суперечить повідомленню клієнта, перевагу має повідомлення клієнта.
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

ЧЕРНЕТКА ФІНАЛЬНОГО ТЗ (лише для звірки, не копіюй непідтверджені пункти):
{draft}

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
            ensure_supported_finish_reason(
                result.get("finish_reason"), "стиснення фінального технічного завдання"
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

    # Safe fallback: retain only client-authored messages. Grox questions and
    # service messages are context, not requirements, and must not enter the spec.
    client_messages = []
    current_client_message = None
    for line in conversation.splitlines():
        if line.startswith("Клієнт:"):
            if current_client_message is not None:
                client_messages.append("\n".join(current_client_message).strip())
            current_client_message = [line.partition(":")[2].lstrip()]
        elif line.startswith("Grox:"):
            if current_client_message is not None:
                client_messages.append("\n".join(current_client_message).strip())
                current_client_message = None
        elif current_client_message is not None:
            current_client_message.append(line)
    if current_client_message is not None:
        client_messages.append("\n".join(current_client_message).strip())
    client_only = "\n\n".join(
        message for message in client_messages if message
    )
    if client_only and len(client_only) <= target_limit:
        print("[REQUIREMENTS] Using client-only conversation as safe fallback.")
        return client_only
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
    safe_url = safe_qa_url(url)
    print(
        f"[QA] Starting website test: {safe_url}"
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

                    console_errors.append("JavaScript console error (details withheld)")

            page.on(
                "console",
                handle_console
            )

            # ------------------------------------------------
            # Failed network requests
            # ------------------------------------------------

            def handle_request_failed(request):
                failed_requests.append(
                    f"{request.method} {safe_qa_url(request.url)} "
                    f"-> {request.failure or 'unknown'}"
                )

            page.on(
                "requestfailed",
                handle_request_failed
            )

            # ------------------------------------------------
            # PAGE ERROR
            # ------------------------------------------------

            def handle_page_error(error):
                errors.append("JavaScript page error (details withheld)")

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
        f"URL: {safe_url}",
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
6. Deduplicate repeated opportunities and filter unrelated chatter, ads,
   scams, and already-reviewed leads. Do not invent budgets or claim a lead
   is confirmed when the message is ambiguous.
7. Send candidate leads to configured moderators for human review. No cold
   DMs, unsolicited outreach, automatic replies to prospects, or messaging
   clients without explicit moderator approval.
8. Support multiple moderator roles/users (including a large moderator team).
   Restrict approval/rejection/configuration commands to authorized moderators
   or guild administrators. Never treat every member as a moderator.
9. Persist leads, review decisions, and processing checkpoints. Support
   PostgreSQL through DATABASE_URL (or BOT2_DATABASE_URL) for production;
   SQLite may be used for local development. Clearly warn if deployed without
   durable database storage. Do not pretend ephemeral local files are durable.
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
    classify_lead(text), is_duplicate_lead(lead_key, existing_keys),
    meets_minimum_member_filter(member_count, minimum=None), and
    is_authorized_moderator(user_id, role_ids, moderator_user_ids,
    moderator_role_ids, is_guild_admin=False). Keep them independent of
    Discord network calls, database access, and Groq.
14. Include executable self-tests named exactly:
    test_lead_classification, test_deduplication,
    test_minimum_member_filter, test_moderator_authorization,
    and run_self_tests. Each test must use assert statements against the
    corresponding real helper, and run_self_tests must call all four tests.
    Support "python main.py --self-test": run the self-tests and exit without
    connecting to Discord, Neon, or any external service. Normal startup
    must still use the required async main() and asyncio.run(main()) entrypoint.
15. Do not leave TODOs, placeholder functions, fake data, or nonfunctional
    buttons. Do not send any message to prospects automatically.

The application must start with `python main.py`, read its bot token only
from DISCORD_TOKEN, and never print or commit secrets.
"""


def _remove_python_comments(source: str) -> str:
    """Remove COMMENT tokens so comments cannot satisfy source safety checks."""
    tokens = tokenize.generate_tokens(io.StringIO(source).readline)
    return tokenize.untokenize(
        tokenize.TokenInfo(
            token.type,
            "" if token.type == tokenize.COMMENT else token.string,
            token.start,
            token.end,
            token.line,
        )
        for token in tokens
    )


def validate_generated_project(
    files: dict[str, str],
    bot2: bool = False,
    require_discord: bool = False,
) -> list[str]:
    """Perform deterministic checks before any generated files are published."""
    errors: list[str] = []

    for required in ("main.py", "requirements.txt", "README.md"):
        if not files.get(required, "").strip():
            errors.append(f"Відсутній або порожній файл {required}.")

    main_code = files.get("main.py", "")
    python_trees = {}
    forbidden_secrets = {
        "GITHUB_TOKEN", "RENDER_API_KEY",
        "VERCEL_TOKEN", "GROX_DATABASE_URL",
        # These credentials belong to Grox's builder process, never to a
        # generated bot. Generated bots receive only their own scoped tokens.
        "GROX_BUILDER_DISCORD_TOKEN", "BUILDER_DISCORD_TOKEN",
        "GROX_BUILDER_GROQ_API_KEY", "GROX_BUILDER_ZAI_API_KEY",
    }
    secret_literal_patterns = (
        re.compile(r"github_pat_[A-Za-z0-9_]{20,}", re.IGNORECASE),
        re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}", re.IGNORECASE),
        re.compile(r"gsk_[A-Za-z0-9]{20,}", re.IGNORECASE),
        re.compile(r"sk-[A-Za-z0-9]{20,}", re.IGNORECASE),
        re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}", re.IGNORECASE),
        re.compile(r"AKIA[0-9A-Z]{16}"),
        re.compile(r"AIza[0-9A-Za-z_-]{35}"),
        re.compile(r"(?<![A-Za-z0-9])[A-Za-z0-9_-]{24,}\.[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{20,}(?![A-Za-z0-9])"),
        re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    )

    # Scan every generated text file, including .env, JSON, and configuration
    # files, rather than looking for credential literals only in Python.
    for filename, source in files.items():
        if not isinstance(source, str):
            continue
        if any(pattern.search(source) for pattern in secret_literal_patterns):
            errors.append(
                f"У {filename} знайдено рядок, схожий на секрет або приватний ключ. "
                "Видали його та використовуй Environment Variables."
            )
        for secret_name in forbidden_secrets:
            if secret_name in source:
                errors.append(
                    f"У {filename} заборонено читати захищену змінну {secret_name}."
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
        sys_aliases = {"sys"}
        sys_modules_aliases = set()
        getenv_aliases = set()
        environ_aliases = set()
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
        dangerous_os_aliases = set()
        dangerous_builtin_aliases = set()
        builtins_aliases = {"builtins"}
        getattr_aliases = {"getattr"}
        importlib_aliases = set()
        import_module_aliases = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "os":
                        os_aliases.add(alias.asname or "os")
                    elif alias.name == "sys":
                        sys_aliases.add(alias.asname or "sys")
                    elif alias.name == "builtins":
                        builtins_aliases.add(alias.asname or "builtins")
                    elif alias.name == "importlib" or alias.name.startswith("importlib."):
                        importlib_aliases.add(alias.asname or alias.name.split(".", 1)[0])
            elif isinstance(node, ast.ImportFrom) and node.module == "importlib":
                for alias in node.names:
                    if alias.name == "import_module":
                        import_module_aliases.add(alias.asname or alias.name)
            elif isinstance(node, ast.ImportFrom) and node.module == "sys":
                for alias in node.names:
                    if alias.name == "modules":
                        sys_modules_aliases.add(alias.asname or alias.name)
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
                    elif alias.name == "getattr":
                        getattr_aliases.add(alias.asname or alias.name)
            elif isinstance(node, ast.ImportFrom) and node.module == "asyncio":
                for alias in node.names:
                    if alias.name in dangerous_process_call_names:
                        dangerous_process_aliases.add(alias.asname or alias.name)

        # Track aliases for environment access and dangerous functions.
        # Resolve chains such as run = os.system; launch = run.
        assignment_nodes = [
            node for node in ast.walk(tree)
            if isinstance(node, (ast.Assign, ast.AnnAssign))
        ]
        for _ in range(len(assignment_nodes) + 1):
            aliases_changed = False
            for assignment in assignment_nodes:
                value = assignment.value
                targets = assignment.targets if isinstance(assignment, ast.Assign) else [assignment.target]
                alias_kind = None
                if isinstance(value, ast.Attribute) and isinstance(value.value, ast.Name):
                    owner = value.value.id
                    if value.attr == "environ" and owner in os_aliases:
                        alias_kind = "environ"
                    elif value.attr == "getenv" and owner in os_aliases:
                        alias_kind = "getenv"
                    elif value.attr in dangerous_os_functions and owner in os_aliases:
                        alias_kind = "dangerous_os"
                    elif value.attr in dangerous_builtin_functions and owner in builtins_aliases:
                        alias_kind = "dangerous_builtin"
                    elif value.attr == "getattr" and owner in builtins_aliases:
                        alias_kind = "getattr"
                elif isinstance(value, ast.Name):
                    source = value.id
                    if source in os_aliases:
                        alias_kind = "os_module"
                    elif source in builtins_aliases:
                        alias_kind = "builtins_module"
                    elif source in environ_aliases:
                        alias_kind = "environ"
                    elif source in getenv_aliases:
                        alias_kind = "getenv"
                    elif source in dangerous_os_aliases:
                        alias_kind = "dangerous_os"
                    elif source in dangerous_builtin_aliases:
                        alias_kind = "dangerous_builtin"
                    elif source in getattr_aliases:
                        alias_kind = "getattr"
                if alias_kind:
                    target_names = [target.id for target in targets if isinstance(target, ast.Name)]
                    target_sets = {
                        "environ": environ_aliases,
                        "getenv": getenv_aliases,
                        "dangerous_os": dangerous_os_aliases,
                        "dangerous_builtin": dangerous_builtin_aliases,
                        "getattr": getattr_aliases,
                        "os_module": os_aliases,
                        "builtins_module": builtins_aliases,
                    }
                    target_set = target_sets[alias_kind]
                    for target_name in target_names:
                        if target_name not in target_set:
                            target_set.add(target_name)
                            aliases_changed = True
            if not aliases_changed:
                break

        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Attribute)
                and node.attr == "modules"
                and isinstance(node.value, ast.Name)
                and node.value.id in sys_aliases
            ):
                errors.append(
                    f"У {filename} заборонено обходити контроль імпортів через sys.modules."
                )
            if (
                isinstance(node, ast.Subscript)
                and isinstance(node.value, ast.Name)
                and node.value.id in sys_modules_aliases
            ):
                errors.append(
                    f"У {filename} заборонено обходити контроль імпортів через sys.modules."
                )
            # Reject even indirect/aliased reads by flagging references to
            # builder-only credential names anywhere in generated Python.
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value in forbidden_secrets:
                errors.append(
                    f"У {filename} заборонено використовувати захищену змінну {node.value}."
                )
            if isinstance(node, ast.Import):
                modules = {alias.name.split(".", 1)[0] for alias in node.names}
                if "subprocess" in modules:
                    errors.append(f"У {filename} заборонено імпорт subprocess.")
                if "pickle" in modules:
                    errors.append(f"У {filename} заборонено імпорт pickle.")
                if "importlib" in modules:
                    errors.append(f"У {filename} заборонено динамічне завантаження модулів через importlib.")
            elif isinstance(node, ast.ImportFrom):
                module = (node.module or "").split(".", 1)[0]
                if module == "subprocess":
                    errors.append(f"У {filename} заборонено імпорт subprocess.")
                if module == "pickle":
                    errors.append(f"У {filename} заборонено імпорт pickle.")
                if module == "importlib":
                    errors.append(f"У {filename} заборонено динамічне завантаження модулів через importlib.")
                if module == "os" and any(alias.name in dangerous_os_functions for alias in node.names):
                    errors.append(f"У {filename} заборонено імпорт небезпечних функцій запуску процесів з os.")
                if module == "builtins" and any(alias.name in dangerous_builtin_functions for alias in node.names):
                    errors.append(f"У {filename} заборонено імпорт небезпечних builtins для виконання коду.")

            if isinstance(node, ast.Call):
                function = node.func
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
                    isinstance(function, ast.Name)
                    and function.id in getattr_aliases
                    and len(node.args) >= 2
                    and (
                        (
                            isinstance(node.args[0], ast.Name)
                            and node.args[0].id in os_aliases
                            and (
                                not isinstance(node.args[1], ast.Constant)
                                or not isinstance(node.args[1].value, str)
                                or node.args[1].value in dangerous_os_functions
                                or node.args[1].value in {"getenv", "environ"}
                            )
                        )
                        or (
                            isinstance(node.args[0], ast.Name)
                            and node.args[0].id in builtins_aliases
                            and (
                                not isinstance(node.args[1], ast.Constant)
                                or not isinstance(node.args[1].value, str)
                                or node.args[1].value in dangerous_builtin_functions
                            )
                        )
                        or (
                            isinstance(node.args[0], ast.Attribute)
                            and node.args[0].attr == "environ"
                            and isinstance(node.args[0].value, ast.Name)
                            and node.args[0].value.id in os_aliases
                        )
                        or (
                            isinstance(node.args[0], ast.Name)
                            and node.args[0].id in environ_aliases
                        )
                    )
                ):
                    errors.append(f"У {filename} заборонено обходити перевірки небезпечних функцій або доступу до захищених змінних середовища через getattr().")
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

                env_key_node = node.args[0] if node.args else next(
                    (keyword.value for keyword in node.keywords if keyword.arg == "key"),
                    None,
                )
                env_key = (
                    env_key_node.value
                    if isinstance(env_key_node, ast.Constant)
                    and isinstance(env_key_node.value, str)
                    else None
                )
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
    def is_unsafe_requirement(requirement: str) -> bool:
        normalized = requirement.strip().lower()
        return (
            normalized.startswith(("-", ".", "/", chr(92)))
            or "://" in normalized
            or normalized.startswith("file:")
            or " @ " in normalized
        )

    for requirement in requirement_lines:
        if is_unsafe_requirement(requirement):
            errors.append(
                "requirements.txt містить URL, Git-залежність, локальний шлях "
                "або pip-опцію. Дозволені лише пакети з налаштованого індексу Python."
            )

    declared_distributions = {
        re.match(r"^[A-Za-z0-9_.-]+", line).group(0).strip().lower().replace("_", "-")
        for line in requirement_lines
        if not is_unsafe_requirement(line)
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
        "Crypto": {"pycryptodome"},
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

                # Resolve common import aliases for app_commands decorators.
                app_commands_aliases = {"app_commands"}
                discord_module_aliases = {"discord"}
                slash_command_aliases = set()
                for import_node in ast.walk(discord_tree):
                    if isinstance(import_node, ast.Import):
                        for alias in import_node.names:
                            if alias.name == "discord":
                                discord_module_aliases.add(alias.asname or "discord")
                            elif alias.name == "discord.app_commands":
                                app_commands_aliases.add(alias.asname or "discord")
                    elif isinstance(import_node, ast.ImportFrom):
                        if import_node.module == "discord":
                            for alias in import_node.names:
                                if alias.name == "app_commands":
                                    app_commands_aliases.add(alias.asname or "app_commands")
                        elif import_node.module == "discord.app_commands":
                            for alias in import_node.names:
                                if alias.name == "command":
                                    slash_command_aliases.add(alias.asname or "command")

                # Validate every registered slash-command callback that
                # accepts an interaction. A callback that returns without an
                # initial response leaves Discord's interaction unanswered.
                slash_command_handlers = []
                for candidate in ast.walk(discord_tree):
                    if not isinstance(candidate, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        continue
                    is_slash_command = False
                    for decorator in candidate.decorator_list:
                        target = decorator.func if isinstance(decorator, ast.Call) else decorator
                        if isinstance(target, ast.Name):
                            if target.id in slash_command_aliases:
                                is_slash_command = True
                                break
                            continue
                        if not isinstance(target, ast.Attribute) or target.attr != "command":
                            continue
                        owner = target.value
                        if (
                            isinstance(owner, ast.Name)
                            and owner.id in app_commands_aliases
                        ) or (
                            isinstance(owner, ast.Attribute)
                            and (
                                owner.attr == "tree"
                                or owner.attr == "app_commands"
                                and isinstance(owner.value, ast.Name)
                                and owner.value.id in discord_module_aliases
                            )
                        ):
                            is_slash_command = True
                            break
                    if not is_slash_command:
                        continue
                    # discord.py consumes the first callback parameter as
                    # Interaction. For methods defined directly in a class it
                    # consumes self/cls first, then Interaction.
                    positional_arguments = candidate.args.posonlyargs + candidate.args.args
                    parent = next(
                        (
                            node for node in ast.walk(discord_tree)
                            if isinstance(node, ast.ClassDef)
                            and candidate in node.body
                        ),
                        None,
                    )
                    interaction_index = 1 if parent is not None else 0
                    interaction_name = (
                        positional_arguments[interaction_index].arg
                        if len(positional_arguments) > interaction_index
                        else None
                    )
                    if interaction_name is None:
                        errors.append(
                            f"Slash-команда {candidate.name} повинна мати перший "
                            "позиційний параметр для Interaction (після self/cls для методу класу)."
                        )
                        continue
                    slash_command_handlers.append((candidate, interaction_name))

                def handler_body_nodes(handler):
                    # Inspect only reachable statements. Do not count a response
                    # hidden in "if False" or after an unconditional return/raise.
                    # Dynamic branches are both explored; this is reachability,
                    # not a proof that every runtime path responds.
                    def visit_node(node):
                        yield node
                        if isinstance(
                            node,
                            (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef),
                        ):
                            return
                        if isinstance(node, ast.If):
                            yield from visit_node(node.test)
                            if (
                                isinstance(node.test, ast.Constant)
                                and isinstance(node.test.value, bool)
                            ):
                                selected = node.body if node.test.value else node.orelse
                                yield from visit_block(selected)
                            else:
                                yield from visit_block(node.body)
                                yield from visit_block(node.orelse)
                            return
                        if isinstance(node, ast.Return):
                            if node.value is not None:
                                yield from visit_node(node.value)
                            return
                        if isinstance(node, ast.Raise):
                            if node.exc is not None:
                                yield from visit_node(node.exc)
                            return
                        for child in ast.iter_child_nodes(node):
                            yield from visit_node(child)

                    def visit_block(statements):
                        for statement in statements:
                            yield from visit_node(statement)
                            if isinstance(statement, (ast.Return, ast.Raise)):
                                break

                    yield from visit_block(handler.body)

                def has_initial_response_on_all_paths(handler, interaction_name):
                    # Conservative path check: every dynamic if branch must
                    # reach an initial response (send_message or defer) before
                    # returning/raising or leaving the handler. Loops and
                    # nested scopes are not treated as guaranteed execution.
                    def is_response_call(node):
                        return (
                            isinstance(node, ast.Call)
                            and isinstance(node.func, ast.Attribute)
                            and node.func.attr in {"send_message", "defer"}
                            and isinstance(node.func.value, ast.Attribute)
                            and node.func.value.attr == "response"
                            and isinstance(node.func.value.value, ast.Name)
                            and node.func.value.value.id == interaction_name
                        )

                    def statement_has_response(statement):
                        pending = [statement]
                        while pending:
                            node = pending.pop()
                            if isinstance(
                                node,
                                (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef,
                                 ast.If, ast.For, ast.AsyncFor, ast.While, ast.Try, ast.With,
                                 ast.AsyncWith, ast.Match, ast.IfExp, ast.BoolOp,
                                 ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp),
                            ):
                                continue
                            if is_response_call(node):
                                return True
                            pending.extend(ast.iter_child_nodes(node))
                        return False

                    def block_responds(statements, already_responded):
                        responded = already_responded
                        for statement in statements:
                            if isinstance(statement, ast.If):
                                # A response in the condition is not relied on;
                                # both possible branches must be safe.
                                body_ok = block_responds(statement.body, responded)
                                else_ok = block_responds(statement.orelse, responded)
                                if not (body_ok and else_ok):
                                    return False
                                responded = True
                                continue

                            if statement_has_response(statement):
                                responded = True

                            if isinstance(statement, (ast.Return, ast.Raise)):
                                return responded

                            # A loop may execute zero times. Do not count
                            # responses nested in loops/try/with as guaranteed.
                            if isinstance(
                                statement,
                                (ast.For, ast.AsyncFor, ast.While, ast.Try, ast.With, ast.AsyncWith),
                            ):
                                continue

                        return responded

                    return block_responds(handler.body, False)

                for handler, interaction_name in slash_command_handlers:
                    if not isinstance(handler, ast.AsyncFunctionDef):
                        errors.append(
                            f"Slash-команда {handler.name} має бути async def."
                        )
                        continue

                    has_initial_response = any(
                        isinstance(node, ast.Call)
                        and isinstance(node.func, ast.Attribute)
                        and node.func.attr in {"send_message", "defer"}
                        and isinstance(node.func.value, ast.Attribute)
                        and node.func.value.attr == "response"
                        and isinstance(node.func.value.value, ast.Name)
                        and node.func.value.value.id == interaction_name
                        for node in handler_body_nodes(handler)
                    )
                    if (
                        not has_initial_response
                        or not has_initial_response_on_all_paths(handler, interaction_name)
                    ):
                        errors.append(
                            f"Slash-команда {handler.name} не гарантує початкову "
                            "відповідь на кожному шляху виконання."
                        )

                    # A deferred interaction must be completed on every
                    # execution path that actually deferred. A normal initial
                    # response on another branch does not satisfy this branch.
                    def deferred_paths_complete(handler, interaction_name):
                        def direct_calls(statement):
                            pending = [statement]
                            while pending:
                                node = pending.pop()
                                if isinstance(
                                    node,
                                    (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda,
                                     ast.ClassDef, ast.If, ast.For, ast.AsyncFor,
                                     ast.While, ast.Try, ast.With, ast.AsyncWith,
                                     ast.Match, ast.IfExp, ast.BoolOp,
                                     ast.ListComp, ast.SetComp, ast.DictComp,
                                     ast.GeneratorExp),
                                ):
                                    continue
                                if isinstance(node, ast.Call):
                                    yield node
                                pending.extend(ast.iter_child_nodes(node))

                        def is_defer(call):
                            return (
                                isinstance(call.func, ast.Attribute)
                                and call.func.attr == "defer"
                                and isinstance(call.func.value, ast.Attribute)
                                and call.func.value.attr == "response"
                                and isinstance(call.func.value.value, ast.Name)
                                and call.func.value.value.id == interaction_name
                            )

                        def is_completion(call):
                            return (
                                isinstance(call.func, ast.Attribute)
                                and call.func.attr in {"send", "edit_original_response"}
                                and (
                                    (
                                        isinstance(call.func.value, ast.Attribute)
                                        and call.func.value.attr == "followup"
                                        and isinstance(call.func.value.value, ast.Name)
                                        and call.func.value.value.id == interaction_name
                                    )
                                    or (
                                        call.func.attr == "edit_original_response"
                                        and isinstance(call.func.value, ast.Name)
                                        and call.func.value.id == interaction_name
                                    )
                                )
                            )

                        def walk_block(statements, states):
                            current = list(states)
                            for statement in statements:
                                if isinstance(statement, ast.If):
                                    body_states, body_ok = walk_block(statement.body, current)
                                    else_states, else_ok = walk_block(
                                        statement.orelse, current
                                    ) if statement.orelse else (list(current), True)
                                    if not body_ok or not else_ok:
                                        return [], False
                                    current = body_states + else_states
                                    continue

                                updated = []
                                calls = list(direct_calls(statement))
                                for deferred, completed in current:
                                    next_deferred = deferred
                                    next_completed = completed
                                    for call in calls:
                                        if is_defer(call):
                                            next_deferred = True
                                        elif is_completion(call) and next_deferred:
                                            next_completed = True
                                    if isinstance(statement, (ast.Return, ast.Raise)):
                                        if next_deferred and not next_completed:
                                            return [], False
                                    else:
                                        updated.append((next_deferred, next_completed))
                                if isinstance(statement, (ast.Return, ast.Raise)):
                                    current = updated
                                    break
                                current = updated

                            if any(deferred and not completed for deferred, completed in current):
                                return [], False
                            return current, True

                        _, valid = walk_block(handler.body, [(False, False)])
                        return valid

                    has_defer = any(
                        isinstance(node, ast.Call)
                        and isinstance(node.func, ast.Attribute)
                        and node.func.attr == "defer"
                        and isinstance(node.func.value, ast.Attribute)
                        and node.func.value.attr == "response"
                        and isinstance(node.func.value.value, ast.Name)
                        and node.func.value.value.id == interaction_name
                        for node in handler_body_nodes(handler)
                    )
                    if has_defer and not deferred_paths_complete(handler, interaction_name):
                        errors.append(
                            f"Slash-команда {handler.name} має шлях із defer(), "
                            "який не завершується followup.send() або "
                            "edit_original_response()."
                        )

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

                token_alias_assignments = [
                    candidate for candidate in ast.walk(discord_tree)
                    if isinstance(candidate, (ast.Assign, ast.AnnAssign))
                ]
                for _ in range(len(token_alias_assignments) + 1):
                    aliases_changed = False
                    for assignment in token_alias_assignments:
                        value = assignment.value
                        targets = (
                            assignment.targets
                            if isinstance(assignment, ast.Assign)
                            else [assignment.target]
                        )
                        alias_kind = None
                        if isinstance(value, ast.Attribute) and isinstance(value.value, ast.Name):
                            if value.attr == "environ" and value.value.id in token_os_aliases:
                                alias_kind = "environ"
                            elif value.attr == "getenv" and value.value.id in token_os_aliases:
                                alias_kind = "getenv"
                        elif isinstance(value, ast.Name):
                            if value.id in token_environ_aliases:
                                alias_kind = "environ"
                            elif value.id in token_getenv_aliases:
                                alias_kind = "getenv"
                        if alias_kind:
                            target_set = token_environ_aliases if alias_kind == "environ" else token_getenv_aliases
                            for target in targets:
                                if isinstance(target, ast.Name) and target.id not in target_set:
                                    target_set.add(target.id)
                                    aliases_changed = True
                    if not aliases_changed:
                        break

                def is_discord_token_lookup(node):
                    if isinstance(node, ast.Call):
                        function = node.func
                        first = node.args[0] if node.args else next(
                            (keyword.value for keyword in node.keywords if keyword.arg == "key"),
                            None,
                        )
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

                def intent_is_enabled(intent_name):
                    return any(
                        isinstance(node, (ast.Assign, ast.AnnAssign))
                        and isinstance(node.value, ast.Constant)
                        and node.value.value is True
                        and (
                            any(
                                isinstance(target, ast.Attribute)
                                and target.attr == intent_name
                                and isinstance(target.value, ast.Name)
                                and target.value.id in bot_intent_names
                                for target in node.targets
                            )
                            if isinstance(node, ast.Assign)
                            else isinstance(node.target, ast.Attribute)
                            and node.target.attr == intent_name
                            and isinstance(node.target.value, ast.Name)
                            and node.target.value.id in bot_intent_names
                        )
                        for node in ast.walk(discord_tree)
                    )

                # Member and presence events are privileged Discord Gateway
                # intents. Default intents do not enable either one.
                member_event_names = {
                    "on_member_join", "on_member_remove", "on_member_update",
                    "on_member_ban", "on_member_unban",
                }
                uses_member_events = any(
                    isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and node.name in member_event_names
                    for node in ast.walk(discord_tree)
                )
                uses_member_cache = any(
                    isinstance(node, ast.Attribute)
                    and node.attr in {"members", "fetch_members", "chunk", "get_member", "get_member_named"}
                    and isinstance(node.value, ast.Name)
                    and node.value.id.casefold() in {"guild", "server"}
                    for node in ast.walk(discord_tree)
                )
                if (uses_member_events or uses_member_cache) and not intent_is_enabled("members"):
                    errors.append(
                        "Код використовує події або кеш учасників Discord, але не вмикає "
                        "intents.members на тому самому intents-об'єкті, який передається bot/client."
                    )

                uses_presence_events = any(
                    isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and node.name == "on_presence_update"
                    for node in ast.walk(discord_tree)
                )
                uses_presence_data = any(
                    isinstance(node, ast.Attribute)
                    and node.attr in {"status", "activities", "raw_status"}
                    and isinstance(node.value, ast.Name)
                    and node.value.id.casefold() in {"member", "user", "before", "after"}
                    for node in ast.walk(discord_tree)
                )
                if (uses_presence_events or uses_presence_data) and not intent_is_enabled("presences"):
                    errors.append(
                        "Код використовує події або дані присутності Discord, але не вмикає "
                        "intents.presences на тому самому intents-об'єкті, який передається bot/client."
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

                # Guild joins and reconnect readiness must not race. A failed
                # sync must leave both readiness flags False until a later
                # complete on_ready pass succeeds.
                guild_sync_lock_initialized = any(
                    isinstance(node, ast.Assign)
                    and any(
                        isinstance(target, ast.Name)
                        and target.id == "guild_sync_lock"
                        for target in node.targets
                    )
                    and isinstance(node.value, ast.Call)
                    and isinstance(node.value.func, ast.Attribute)
                    and node.value.func.attr == "Lock"
                    and isinstance(node.value.func.value, ast.Name)
                    and node.value.func.value.id == "asyncio"
                    for node in discord_tree.body
                )
                if not guild_sync_lock_initialized:
                    errors.append(
                        "Discord-проєкт має створити спільний guild_sync_lock = asyncio.Lock()."
                    )

                def has_locked_guild_sync(handler, *, loop_required=False):
                    return any(
                        isinstance(node, ast.AsyncWith)
                        and any(
                            isinstance(item.context_expr, ast.Name)
                            and item.context_expr.id == "guild_sync_lock"
                            for item in node.items
                        )
                        and any(
                            isinstance(child, ast.Await)
                            and isinstance(child.value, ast.Call)
                            and isinstance(child.value.func, ast.Name)
                            and child.value.func.id == "sync_guild_commands"
                            for child in ast.walk(node)
                        )
                        and (
                            not loop_required
                            or any(
                                isinstance(child, ast.For)
                                and isinstance(child.iter, ast.Attribute)
                                and child.iter.attr == "guilds"
                                for child in ast.walk(node)
                            )
                        )
                        for node in ast.walk(handler)
                    )

                if not any(
                    has_locked_guild_sync(handler, loop_required=True)
                    for handler in ready_handlers_for_sync
                ):
                    errors.append(
                        "on_ready() має синхронізувати всі сервери всередині async with guild_sync_lock."
                    )

                for handler in guild_join_handlers:
                    sync_lines = [
                        node.lineno for node in ast.walk(handler)
                        if isinstance(node, ast.Await)
                        and isinstance(node.value, ast.Call)
                        and isinstance(node.value.func, ast.Name)
                        and node.value.func.id == "sync_guild_commands"
                    ]
                    false_ready_lines = [
                        node.lineno for node in ast.walk(handler)
                        if isinstance(node, ast.Assign)
                        and any(
                            isinstance(target, ast.Name)
                            and target.id == "discord_ready"
                            for target in node.targets
                        )
                        and isinstance(node.value, ast.Constant)
                        and node.value.value is False
                    ]
                    false_sync_lines = [
                        node.lineno for node in ast.walk(handler)
                        if isinstance(node, ast.Assign)
                        and any(
                            isinstance(target, ast.Name)
                            and target.id == "commands_synced"
                            for target in node.targets
                        )
                        and isinstance(node.value, ast.Constant)
                        and node.value.value is False
                    ]
                    true_sync_lines = [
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
                    true_ready_lines = [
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
                    if not sync_lines or not (
                        has_locked_guild_sync(handler)
                        and false_ready_lines
                        and false_sync_lines
                        and true_sync_lines
                        and true_ready_lines
                        and max(false_ready_lines) < min(sync_lines)
                        and max(false_sync_lines) < min(sync_lines)
                        and min(true_sync_lines) > max(sync_lines)
                        and min(true_ready_lines) > max(true_sync_lines)
                    ):
                        errors.append(
                            "on_guild_join() має під спільним lock скидати обидва прапорці перед синхронізацією "
                            "і відновлювати їх лише після її успіху."
                        )

                resume_handlers_for_lock = [
                    node for node in ast.walk(discord_tree)
                    if isinstance(node, ast.AsyncFunctionDef)
                    and node.name == "on_resumed"
                ]
                if not any(
                    any(
                        isinstance(node, ast.AsyncWith)
                        and any(
                            isinstance(item.context_expr, ast.Name)
                            and item.context_expr.id == "guild_sync_lock"
                            for item in node.items
                        )
                        for node in ast.walk(handler)
                    )
                    for handler in resume_handlers_for_lock
                ):
                    errors.append(
                        "on_resumed() має використовувати guild_sync_lock перед відновленням прапорця готовності."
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
        class _NestedFunctionCollector(ast.NodeVisitor):
            def __init__(self):
                self.depth = 0
                self.nested_ids = set()

            def visit_FunctionDef(self, node):
                if self.depth:
                    self.nested_ids.add(id(node))
                self.depth += 1
                for child in node.body:
                    self.visit(child)
                self.depth -= 1

            def visit_AsyncFunctionDef(self, node):
                if self.depth:
                    self.nested_ids.add(id(node))
                self.depth += 1
                for child in node.body:
                    self.visit(child)
                self.depth -= 1

        nested_functions = _NestedFunctionCollector()
        nested_functions.visit(main_tree)

        class _RemoveStringLiterals(ast.NodeTransformer):
            def visit_Constant(self, node):
                if isinstance(node.value, str):
                    return ast.copy_location(ast.Constant(value=None), node)
                return node

        def moderation_code_without_strings(handler):
            source = ast.get_source_segment(main_code, handler) or ""
            try:
                tree = ast.parse(source)
                tree = _RemoveStringLiterals().visit(tree)
                ast.fix_missing_locations(tree)
                return ast.unparse(tree)
            except (SyntaxError, ValueError):
                return ""

        def moderation_scope_nodes(handler):
            # Nested functions are separate execution scopes. Their checks
            # must not be borrowed to protect an action in the parent.
            nodes = []

            class _ScopeVisitor(ast.NodeVisitor):
                def visit_FunctionDef(self, node):
                    if node is not handler:
                        nodes.append(node)
                        return
                    self.generic_visit(node)

                def visit_AsyncFunctionDef(self, node):
                    if node is not handler:
                        nodes.append(node)
                        return
                    self.generic_visit(node)

                def generic_visit(self, node):
                    nodes.append(node)
                    super().generic_visit(node)

            _ScopeVisitor().visit(handler)
            return nodes

        def has_reachable_action_call(handler, action_name):
            # Ignore dead branches and statements after an unconditional
            # return/raise. This is a conservative reachability check, not
            # complete control-flow or exception analysis.
            found = False

            def visit_node(node):
                nonlocal found
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)) and node is not handler:
                    return
                if isinstance(node, ast.Call) and (
                    isinstance(node.func, ast.Attribute)
                    and node.func.attr == action_name
                ):
                    found = True
                if isinstance(node, ast.If):
                    visit_node(node.test)
                    if (
                        isinstance(node.test, ast.Constant)
                        and isinstance(node.test.value, bool)
                    ):
                        selected = node.body if node.test.value else node.orelse
                        visit_block(selected)
                    else:
                        visit_block(node.body)
                        visit_block(node.orelse)
                    return
                if isinstance(node, ast.Return):
                    if node.value is not None:
                        visit_node(node.value)
                    return
                if isinstance(node, ast.Raise):
                    if node.exc is not None:
                        visit_node(node.exc)
                    return
                for child in ast.iter_child_nodes(node):
                    visit_node(child)

            def visit_block(statements):
                for statement in statements:
                    visit_node(statement)
                    if isinstance(statement, (ast.Return, ast.Raise)):
                        break

            visit_block(handler.body)
            return found

        def has_safe_unban_lookup_before_action(handler):
            # Keep this deliberately conservative: the ban lookup must be a
            # direct statement in the handler, before the unban call, and not
            # inside try/except where an exception could be swallowed.
            lookup_index = None
            unban_index = None

            def contains_call(statement, method_name):
                pending = [statement]
                while pending:
                    node = pending.pop()
                    if isinstance(
                        node,
                        (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef),
                    ):
                        continue
                    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                        if node.func.attr == method_name:
                            return True
                    pending.extend(ast.iter_child_nodes(node))
                return False

            for index, statement in enumerate(handler.body):
                if isinstance(statement, (ast.Try, ast.With, ast.AsyncWith, ast.If, ast.For, ast.AsyncFor, ast.While)):
                    # Nested/conditional lookup and exception suppression need
                    # a full control-flow proof; do not accept them here.
                    if contains_call(statement, "fetch_ban") or contains_call(statement, "bans"):
                        return False
                if lookup_index is None and (
                    contains_call(statement, "fetch_ban")
                    or contains_call(statement, "bans")
                ):
                    lookup_index = index
                if unban_index is None and contains_call(statement, "unban"):
                    unban_index = index
                # An unconditional return/raise ends the handler's reachable
                # top-level sequence; ignore any later dead statements.
                if isinstance(statement, (ast.Return, ast.Raise)):
                    break
            return (
                lookup_index is not None
                and unban_index is not None
                and lookup_index < unban_index
            )

        def has_old_message_bulk_fallback(handler):
            # Bulk deletion must fall back to single-message deletion only
            # inside an HTTPException handler for Discord error 50034.
            for try_node in ast.walk(handler):
                if not isinstance(try_node, ast.Try):
                    continue
                for exception_handler in try_node.handlers:
                    exception_type = ast.unparse(exception_handler.type) if exception_handler.type else ""
                    if "HTTPException" not in exception_type:
                        continue
                    error_name = exception_handler.name
                    if not error_name:
                        continue
                    for branch in ast.walk(ast.Module(
                        body=exception_handler.body,
                        type_ignores=[],
                    )):
                        if not isinstance(branch, ast.If):
                            continue
                        is_old_message_error = any(
                            isinstance(test, ast.Compare)
                            and isinstance(test.left, ast.Attribute)
                            and isinstance(test.left.value, ast.Name)
                            and test.left.value.id == error_name
                            and test.left.attr == "code"
                            and any(
                                isinstance(comparator, ast.Constant)
                                and comparator.value == 50034
                                for comparator in test.comparators
                            )
                            for test in ast.walk(branch.test)
                        )
                        if not is_old_message_error:
                            continue
                        if any(
                            isinstance(call, ast.Call)
                            and isinstance(call.func, ast.Attribute)
                            and call.func.attr == "purge"
                            and any(
                                keyword.arg == "bulk"
                                and isinstance(keyword.value, ast.Constant)
                                and keyword.value.value is False
                                for keyword in call.keywords
                            )
                            for statement in branch.body
                            for call in ast.walk(statement)
                        ):
                            return True
            return False

        def condition_guarantees_expression(condition, expression):
            if ast.unparse(condition) == expression:
                return True
            # For a denial branch, A or B still blocks whenever A is true;
            # A and B does not. Do not accept weakened conjunctions.
            if isinstance(condition, ast.BoolOp) and isinstance(condition.op, ast.Or):
                return any(
                    condition_guarantees_expression(value, expression)
                    for value in condition.values
                )
            return False

        def guard_exits_before_moderation_action(node):
            # A denial guard is invalid if it performs a moderation action
            # before returning/raising. This prevents a false positive such as
            # "if not permission: await member.ban(); return".
            action_methods = {
                "ban", "kick", "unban", "purge", "delete_messages",
                "timeout", "add_roles", "remove_roles",
            }
            for statement in node.body:
                if isinstance(statement, (ast.Return, ast.Raise)):
                    return True
                pending = [statement]
                while pending:
                    candidate = pending.pop()
                    if isinstance(candidate, (ast.FunctionDef, ast.AsyncFunctionDef,
                                               ast.Lambda, ast.ClassDef)):
                        continue
                    if (
                        isinstance(candidate, ast.Call)
                        and isinstance(candidate.func, ast.Attribute)
                        and candidate.func.attr in action_methods
                    ):
                        return False
                    pending.extend(ast.iter_child_nodes(candidate))
            return False

        def has_blocking_moderation_guard(handler, expression):
            return any(
                isinstance(node, ast.If)
                and guard_exits_before_moderation_action(node)
                and condition_guarantees_expression(node.test, expression)
                for node in moderation_scope_nodes(handler)
            )

        def has_negated_moderation_guard(handler, expression):
            # The denial condition must guarantee that missing permission
            # causes an early exit. Merely finding "not permission" inside
            # an AND expression is insufficient (e.g. "not permission and
            # False" never blocks the action). An OR containing the exact
            # negated permission is safe because it still exits whenever
            # permission is absent.
            denied_expression = f"not {expression}"
            return any(
                isinstance(node, ast.If)
                and guard_exits_before_moderation_action(node)
                and condition_guarantees_expression(node.test, denied_expression)
                for node in moderation_scope_nodes(handler)
            )

        def moderation_guard_source(handler):
            # A permission/role token in a comment, assignment, or no-op
            # expression is not a guard. Count these checks only when they
            # participate in an actual conditional branch.
            tests = [
                node.test for node in moderation_scope_nodes(handler)
                if isinstance(node, ast.If)
                and guard_exits_before_moderation_action(node)
            ]
            tree = ast.Module(
                body=[ast.Expr(value=test) for test in tests],
                type_ignores=[],
            )
            tree = _RemoveStringLiterals().visit(tree)
            ast.fix_missing_locations(tree)
            return ast.unparse(tree)

        def calls_moderation_action(handler, action_name):
            nodes = list(ast.walk(handler))
            action_aliases = set()
            getattr_aliases = {"getattr"}
            builtins_aliases = {"builtins"}
            methodcaller_aliases = set()
            attrgetter_aliases = set()
            partial_aliases = {"partial"}
            for import_node in ast.walk(main_tree):
                if isinstance(import_node, ast.ImportFrom):
                    if import_node.module == "builtins":
                        getattr_aliases.update(
                            alias.asname or alias.name
                            for alias in import_node.names
                            if alias.name == "getattr"
                        )
                    elif import_node.module == "functools":
                        partial_aliases.update(
                            alias.asname or alias.name
                            for alias in import_node.names
                            if alias.name == "partial"
                        )
                    elif import_node.module == "operator":
                        methodcaller_aliases.update(
                            alias.asname or alias.name
                            for alias in import_node.names
                            if alias.name == "methodcaller"
                        )
                        attrgetter_aliases.update(
                            alias.asname or alias.name
                            for alias in import_node.names
                            if alias.name == "attrgetter"
                        )
                elif isinstance(import_node, ast.Import):
                    for alias in import_node.names:
                        if alias.name == "builtins":
                            builtins_aliases.add(alias.asname or alias.name)

            def assignment_targets(node):
                return node.targets if isinstance(node, ast.Assign) else [node.target]

            # Resolve only module-level ALL_CAPS string constants. This
            # catches common indirection without treating arbitrary mutable
            # local variables as trusted compile-time values.
            constant_string_aliases = {}
            for statement in main_tree.body:
                if not isinstance(statement, (ast.Assign, ast.AnnAssign)):
                    continue
                value = statement.value
                targets = (
                    statement.targets
                    if isinstance(statement, ast.Assign)
                    else [statement.target]
                )
                if not isinstance(value, (ast.Constant, ast.BinOp, ast.JoinedStr, ast.Name)):
                    continue
                for target in targets:
                    if isinstance(target, ast.Name) and target.id.isupper():
                        constant_string_aliases[target.id] = value

            def static_string(node, seen=None):
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    return node.value
                if isinstance(node, ast.Name) and node.id in constant_string_aliases:
                    seen = set() if seen is None else seen
                    if node.id in seen:
                        return None
                    return static_string(
                        constant_string_aliases[node.id],
                        seen | {node.id},
                    )
                if (
                    isinstance(node, ast.BinOp)
                    and isinstance(node.op, ast.Add)
                ):
                    left = static_string(node.left, seen)
                    right = static_string(node.right, seen)
                    if left is not None and right is not None:
                        return left + right
                if isinstance(node, ast.JoinedStr):
                    parts = []
                    for value in node.values:
                        if not isinstance(value, ast.Constant) or not isinstance(value.value, str):
                            return None
                        parts.append(value.value)
                    return "".join(parts)
                return None

            def has_action_name(call):
                if not isinstance(call, ast.Call):
                    return False
                name_node = (
                    call.args[1] if len(call.args) >= 2 else next(
                        (keyword.value for keyword in call.keywords if keyword.arg == "name"),
                        None,
                    )
                )
                return static_string(name_node) == action_name

            def is_action_reference(value):
                if isinstance(value, ast.Attribute):
                    return value.attr == action_name
                if isinstance(value, ast.Name):
                    return value.id in action_aliases
                if not isinstance(value, ast.Call):
                    return False
                is_getattr_call = (
                    isinstance(value.func, ast.Name)
                    and value.func.id in getattr_aliases
                ) or (
                    isinstance(value.func, ast.Attribute)
                    and value.func.attr == "getattr"
                    and isinstance(value.func.value, ast.Name)
                    and value.func.value.id in builtins_aliases
                )
                if is_getattr_call and has_action_name(value):
                    return True
                is_attrgetter_call = (
                    isinstance(value.func, ast.Name)
                    and value.func.id in attrgetter_aliases
                ) or (
                    isinstance(value.func, ast.Attribute)
                    and value.func.attr == "attrgetter"
                )
                if (
                    is_attrgetter_call
                    and value.args
                    and static_string(value.args[0]) == action_name
                ):
                    return True
                is_partial_call = (
                    isinstance(value.func, ast.Name)
                    and value.func.id in partial_aliases
                ) or (
                    isinstance(value.func, ast.Attribute)
                    and value.func.attr == "partial"
                )
                return (
                    is_partial_call
                    and bool(value.args)
                    and is_action_reference(value.args[0])
                )

            # Resolve simple chained aliases, getattr aliases, methodcaller,
            # and functools.partial wrappers around moderation methods.
            changed = True
            while changed:
                changed = False
                for node in nodes:
                    if not isinstance(node, (ast.Assign, ast.AnnAssign)):
                        continue
                    value = node.value
                    targets = [
                        target.id for target in assignment_targets(node)
                        if isinstance(target, ast.Name)
                    ]
                    if not targets:
                        continue

                    is_action = is_action_reference(value)
                    is_getattr_alias = (
                        isinstance(value, ast.Name)
                        and value.id in getattr_aliases
                    )
                    is_methodcaller_alias = (
                        isinstance(value, ast.Name)
                        and value.id in methodcaller_aliases
                    ) or (
                        isinstance(value, ast.Call)
                        and (
                            (
                                isinstance(value.func, ast.Attribute)
                                and value.func.attr == "methodcaller"
                            )
                            or (
                                isinstance(value.func, ast.Name)
                                and value.func.id in methodcaller_aliases
                            )
                        )
                        and value.args
                        and isinstance(value.args[0], ast.Constant)
                        and value.args[0].value == action_name
                    )
                    is_partial_alias = (
                        isinstance(value, ast.Name)
                        and value.id in partial_aliases
                    )
                    for target in targets:
                        for aliases, condition in (
                            (action_aliases, is_action),
                            (getattr_aliases, is_getattr_alias),
                            (methodcaller_aliases, is_methodcaller_alias),
                            (partial_aliases, is_partial_alias),
                        ):
                            if condition and target not in aliases:
                                aliases.add(target)
                                changed = True

            for node in nodes:
                if not isinstance(node, ast.Call):
                    continue
                function = node.func
                if isinstance(function, ast.Attribute) and function.attr == action_name:
                    return True
                if isinstance(function, ast.Name) and (
                    function.id in action_aliases or function.id in methodcaller_aliases
                ):
                    return True
                if isinstance(function, ast.Call):
                    if is_action_reference(function):
                        return True
                    if (
                        (
                            (
                                isinstance(function.func, ast.Attribute)
                                and function.func.attr == "methodcaller"
                            )
                            or (
                                isinstance(function.func, ast.Name)
                                and function.func.id in methodcaller_aliases
                            )
                        )
                        and function.args
                        and isinstance(function.args[0], ast.Constant)
                        and function.args[0].value == action_name
                    ):
                        return True
            return False

        # Inspect every function that performs a moderation action, not
        # only functions literally named kick/ban. Generated code can rename
        # callbacks or delegate the action to a helper.
        moderation_functions = [
            node for node in ast.walk(main_tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and id(node) not in nested_functions.nested_ids
        ]
        for handler in moderation_functions:
            for action_name, permission_name in (
                ("kick", "kick_members"),
                ("ban", "ban_members"),
            ):
                performs_action = calls_moderation_action(handler, action_name)
                if not performs_action:
                    continue
                command_name = action_name
                handler_source = moderation_guard_source(handler)
                required_guards = {
                    "bot role hierarchy": "member.top_role >= bot_member.top_role",
                    "actor role hierarchy": "member.top_role >= interaction.user.top_role",
                    "self/owner/bot protection": (
                        "member.id in (interaction.guild.owner_id, bot.user.id, "
                        "interaction.user.id)"
                    ),
                }
                missing = [
                    label for label, expression in required_guards.items()
                    if not has_blocking_moderation_guard(handler, expression)
                ]
                for label, expression in (
                    (
                        "actor permission",
                        f"interaction.user.guild_permissions.{permission_name}",
                    ),
                    (
                        "bot permission",
                        f"bot_member.guild_permissions.{permission_name}",
                    ),
                ):
                    if not has_negated_moderation_guard(handler, expression):
                        missing.append(label)
                if (
                    "guild.owner_id" not in handler_source
                    or "bot.user.id" not in handler_source
                    or "interaction.user.id" not in handler_source
                ):
                    missing.append("owner/bot protection")
                if missing:
                    errors.append(
                        f"Команда /{command_name} не має повного захисту ({handler.name}): "
                        + ", ".join(sorted(set(missing))) + "."
                    )

        for moderation_handler in moderation_functions:
            clear_source = moderation_code_without_strings(moderation_handler)
            clear_guard_source = moderation_guard_source(moderation_handler)
            performs_purge = calls_moderation_action(moderation_handler, "purge")
            if performs_purge:
                # Each invalid count must independently trigger an early exit.
                # Searching for both tokens in a combined expression is unsafe:
                # "count < 1 and count > 100" can never be true.
                if not (
                    has_blocking_moderation_guard(moderation_handler, "count < 1")
                    and has_blocking_moderation_guard(moderation_handler, "count > 100")
                    and has_negated_moderation_guard(
                        moderation_handler,
                        "interaction.user.guild_permissions.manage_messages",
                    )
                ):
                    errors.append(
                        f"Команда /clear ({moderation_handler.name}) має перевіряти "
                        "межі кількості 1–100 та право Manage Messages у викликувача."
                    )
                if not has_negated_moderation_guard(
                    moderation_handler,
                    "bot_member.guild_permissions.manage_messages",
                ):
                    errors.append(
                        f"Команда /clear ({moderation_handler.name}) має окремо "
                        "перевіряти право Manage Messages у бота."
                    )
                if "bulk=True" in clear_source and not has_old_message_bulk_fallback(moderation_handler):
                    errors.append(
                        f"Команда /clear ({moderation_handler.name}) має повторювати "
                        "видалення по одному лише для Discord error 50034."
                    )

            performs_unban = calls_moderation_action(moderation_handler, "unban")
            if performs_unban:
                unban_source = clear_source
                if not has_safe_unban_lookup_before_action(moderation_handler):
                    errors.append(
                        f"Команда /unban ({moderation_handler.name}) має виконувати "
                        "fetch_ban() або bans() перед unban() без придушення помилки перевірки."
                    )
                required_unban_permissions = (
                    "interaction.user.guild_permissions.ban_members",
                    "bot_member.guild_permissions.ban_members",
                )
                for permission_check in required_unban_permissions:
                    if not has_negated_moderation_guard(
                        moderation_handler,
                        permission_check,
                    ):
                        errors.append(
                            f"Команда /unban ({moderation_handler.name}) має окремо "
                            "перевіряти право Ban Members у викликувача та бота."
                        )
                        break
                unban_guard_source = moderation_guard_source(moderation_handler)
                validates_id_digits = has_blocking_moderation_guard(
                    moderation_handler,
                    "not user_id.isdigit()",
                )
                validates_id_length = has_blocking_moderation_guard(
                    moderation_handler,
                    "not 17 <= len(user_id) <= 20",
                )
                validates_id_pattern = (
                    "fullmatch" in unban_guard_source
                    and ("17,20" in unban_guard_source or "17, 20" in unban_guard_source)
                )
                if not (
                    validates_id_digits and validates_id_length
                    or validates_id_pattern
                ):
                    errors.append(
                        f"Команда /unban ({moderation_handler.name}) має перевіряти, "
                        "що Discord ID містить лише цифри та має довжину 17–20 символів."
                    )

    if not bot2 or not main_code:
        return errors

    checks = [
        (r"import\s+discord|from\s+discord", "Discord.py"),
        (r"on_message|wait_for\s*\(|message_content", "обробка повідомлень Discord"),
        (r"member_count|BOT2_MIN_GUILD_MEMBERS|MIN_GUILD_MEMBERS", "фільтр серверів за кількістю учасників"),
        (r"\b500\b|BOT2_MIN_GUILD_MEMBERS", "мінімум 500 учасників"),
        (r"moderator|модератор|approval|approve|погодж", "модерація та ручне підтвердження"),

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
            and any(references_database_url(argument) for argument in node.args)
            for node in ast.walk(main_tree_for_storage)
        )
        if not uses_postgres_connection:
            errors.append(
                "Bot 2 має відкривати з'єднання PostgreSQL саме з DATABASE_URL "
                "або BOT2_DATABASE_URL, а не з жорстко заданою адресою чи іншим рядком."
            )

    if main_tree_for_storage is not None:
        function_nodes = {
            node.name: node
            for node in ast.walk(main_tree_for_storage)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        self_test_helpers = {
            "test_lead_classification": "classify_lead",
            "test_deduplication": "is_duplicate_lead",
            "test_minimum_member_filter": "meets_minimum_member_filter",
            "test_moderator_authorization": "is_authorized_moderator",
        }
        for helper_name in (
            "classify_lead",
            "is_duplicate_lead",
            "meets_minimum_member_filter",
            "is_authorized_moderator",
        ):
            if helper_name not in function_nodes:
                errors.append(
                    f"Bot 2 має реалізувати функцію {helper_name}() для перевірюваної логіки."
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
            if not any(
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == helper_name
                for node in ast.walk(test_node)
            ):
                errors.append(
                    f"Self-test {test_name}() має перевіряти реальну функцію {helper_name}()."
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
    from project_generation import generate_discord_project
    return await generate_discord_project(
        client_task=client_task, groq_request=groq_request,
        validate_project=validate_generated_project, bot2=bot2,
        special_requirements=special_requirements, max_task_length=MAX_TASK_LENGTH,
    )

async def wait_for_generated_service_ready(
    service_url: str,
    thread: discord.Thread,
    service_id: str | None = None,
    require_discord_ready: bool = False,
    health_path: str = "/",
    invite_permissions: int = 68608,
    expected_bot_id: int | None = None,
) -> bool:
    """Require a live Render deploy and a healthy application endpoint."""
    if health_path not in {"/", "/health"}:
        raise ValueError("Unsupported generated-service health path.")
    if require_discord_ready and (
        not isinstance(expected_bot_id, int)
        or isinstance(expected_bot_id, bool)
        or expected_bot_id <= 0
    ):
        await notify_order_progress(
            thread,
            "⚠️ Не вдалося незалежно підтвердити ID Discord-бота. Готовність не підтверджена."
        )
        return False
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
    deadline = asyncio.get_running_loop().time() + BOT2_DEPLOY_WAIT_SECONDS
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
                        if is_permanent_render_api_error(response.status):
                            await notify_order_progress(
                                thread,
                                "❌ **Render API відхилив перевірку деплою.**\n\n"
                                + last_problem
                                + " Це не тимчасова помилка; повторні опитування не допоможуть. "
                                + "Перевір RENDER_API_KEY та доступ до сервісу. Готовність не підтверджена."
                            )
                            return False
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
                                    or not discord_bot_identity_matches(expected_bot_id, bot_id)
                                )
                            ):
                                last_problem = (
                                    "Health endpoint не підтвердив Discord Gateway або ID бота "
                                    "не збігається з незалежною відповіддю Discord API. Готовність не підтверджена."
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
                                success_message = (
                                    "✅ **Render deploy live; health endpoint підтверджує Discord Gateway, "
                                    "а bot_id збігається з ID, отриманим напряму від Discord API; "
                                    "бот є щонайменше на одному сервері.**"
                                    if require_discord_ready
                                    else "✅ **Render deploy live; health endpoint підтверджує status=ok.**"
                                )
                                await notify_order_progress(thread, success_message)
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

async def deploy_project_to_render(
    service_name: str,
    root_dir: str,
    extra_env: dict[str, str] | None = None,
    is_bot2_service: bool = False,
    project_branch: str | None = None,
    on_render_service_may_exist=None,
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

        if isinstance(owners_data, list):
            owners = owners_data
        elif isinstance(owners_data, dict):
            owners = owners_data.get("owners") or owners_data.get("items") or []
        else:
            owners = []

        if not owners or not isinstance(owners[0], dict):
            raise RenderServiceCreationError(
                "Render API не повернув коректний список owner; відповідь API приховано.",
                creation_uncertain=False,
            )

        first_owner = owners[0]
        nested_owner = first_owner.get("owner")
        if isinstance(nested_owner, dict):
            owner_id = nested_owner.get("id") or first_owner.get("id")
        else:
            owner_id = first_owner.get("id")

        if not owner_id:
            raise RenderServiceCreationError(
                "Не вдалося визначити ownerId Render.",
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

        async def find_existing_service():
            try:
                async with session.get(
                    f"{api_url}/services",
                    headers=headers,
                    params=[
                        ("name", service_name),
                        ("ownerId", owner_id),
                        ("type", "web_service"),
                        ("limit", "100"),
                    ],
                ) as response:
                    body = await response.text()
                    if response.status != 200:
                        raise RuntimeError(
                            f"Render service lookup failed HTTP {response.status}."
                        )
            except (aiohttp.ClientError, asyncio.TimeoutError) as error:
                raise RuntimeError(
                    "Render service lookup did not return a definitive response."
                ) from error

            try:
                records = json.loads(body)
            except json.JSONDecodeError as error:
                raise RuntimeError(
                    "Render service lookup returned invalid JSON."
                ) from error

            return find_existing_render_service(
                records,
                service_name=service_name,
                owner_id=owner_id,
                repo=repo,
                branch=project_branch or GITHUB_BRANCH,
                root_dir=root_dir,
            )

        # A persisted service name is deterministic for this order. Check for
        # an earlier successful creation before issuing another POST.
        try:
            existing_service = await find_existing_service()
        except RenderServiceConflictError as error:
            raise RenderServiceCreationError(
                "A Render service name conflict requires manual reconciliation.",
                creation_uncertain=True,
            ) from error
        except RuntimeError as error:
            raise RenderServiceCreationError(
                "Could not safely check for an existing Render service.",
                creation_uncertain=False,
            ) from error
        if existing_service is not None:
            if callable(on_render_service_may_exist):
                on_render_service_may_exist()
            try:
                return normalize_render_service_response(
                    {"service": existing_service}, service_name
                )
            except RuntimeError as error:
                raise RenderServiceCreationError(
                    str(error), creation_uncertain=True
                ) from error

        try:
            if callable(on_render_service_may_exist):
                on_render_service_may_exist()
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
            if not error.creation_uncertain:
                raise
            # The POST may have succeeded even though its response was lost.
            # Reconcile by exact name + owner + repository + branch + rootDir;
            # never issue a second POST based on a timeout alone.
            try:
                existing_service = await find_existing_service()
                if existing_service is not None:
                    return normalize_render_service_response(
                        {"service": existing_service}, service_name
                    )
            except RuntimeError:
                pass
            raise error
        except (aiohttp.ClientError, asyncio.TimeoutError) as error:
            ambiguous_error = RenderServiceCreationError(
                "Render service creation request ended without a definitive response.",
                creation_uncertain=True,
            )
            try:
                existing_service = await find_existing_service()
                if existing_service is not None:
                    return normalize_render_service_response(
                        {"service": existing_service}, service_name
                    )
            except RuntimeError:
                pass
            raise ambiguous_error from error

    try:
        return normalize_render_service_response(data, service_name)
    except RuntimeError as error:
        # Even a malformed success body may hide a successfully created service.
        try:
            existing_service = await find_existing_service()
            if existing_service is not None:
                return normalize_render_service_response(
                    {"service": existing_service}, service_name
                )
        except RuntimeError:
            pass
        raise RenderServiceCreationError(
            str(error), creation_uncertain=True
        ) from error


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

    bot2 = is_bot2_project(order.task)
    generated_platform = "Discord" if bot2 else detect_bot_platform(order.task)

    try:
        validate_bot2_storage(bot2, BOT2_DATABASE_URL, GROX_DATABASE_URL)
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

    if GENERATED_DISCORD_TOKEN and GENERATED_DISCORD_TOKEN == DISCORD_TOKEN:
        await retry_discord_request(thread.send,
            "🔒 **Токен нового бота збігається з токеном самого Grox.**\n\n"
            "Створи окремий Discord application/bot і налаштуй його токен "
            "у GROX_BUILDER_DISCORD_TOKEN. Не використовуй токен Grox."
        )
        return False

    if generated_platform == "Discord" and not GENERATED_DISCORD_TOKEN:
        await retry_discord_request(thread.send,
            "⚠️ **Не можу запустити Discord-бота без його токена.**\n\n"
            "Додай токен створеного Discord-бота в Render Environment "
            "Grox під назвою `GROX_BUILDER_DISCORD_TOKEN`.\n"
            "Не надсилай токен у чат і не додавай його в GitHub."
        )
        return False

    try:
        expected_generated_bot_id = await fetch_generated_discord_bot_identity(
            GENERATED_DISCORD_TOKEN
        )
    except RuntimeError as error:
        print(f"[GENERATED BOT IDENTITY CHECK] {type(error).__name__}; generation stopped before publication.")
        await retry_discord_request(
            thread.send,
            "🔒 **Не вдалося перевірити токен нового Discord-бота через Discord API.**\n\n"
            "Я зупинив створення до публікації в GitHub і запуску Render. Перевір токен у Discord Developer Portal та онови GROX_BUILDER_DISCORD_TOKEN. Токен не виводиться в чат."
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
    files = await generate_software_project(order.task)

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

        try:
            generated_groq_key = validate_dedicated_provider_key(
                generated_groq_key, GROQ_API_KEY, "GROQ_API_KEY"
            )
        except ValueError:
            await retry_discord_request(
                thread.send,
                "🔒 **Ключ Groq для нового бота збігається з ключем самого Grox.**\n\n"
                "Створи окремий GROX_BUILDER_GROQ_API_KEY. Публікацію зупинено."
            )
            return False

    # A generated project must never inherit Grox's own Z.ai credential.
    generated_zai_key = None
    if requires_zai_api_key(files):
        generated_zai_key = os.getenv("GROX_BUILDER_ZAI_API_KEY")
        if not generated_zai_key:
            await retry_discord_request(thread.send,
                "🔒 **Проєкт запитує ZAI_API_KEY, але окремий ключ для створених ботів не налаштований.**\n\n"
                "Я зупинив створення до публікації. Ключ самого Grox не передаватиму іншому проєкту. "
                "За потреби налаштуй окремий GROX_BUILDER_ZAI_API_KEY у Render Environment."
            )
            return False
        try:
            generated_zai_key = validate_dedicated_provider_key(
                generated_zai_key, ZAI_API_KEY, "ZAI_API_KEY"
            )
        except ValueError:
            await retry_discord_request(
                thread.send,
                "🔒 **Ключ Z.ai для нового бота збігається з ключем самого Grox.**\n\n"
                "Створи окремий GROX_BUILDER_ZAI_API_KEY. Публікацію зупинено."
            )
            return False

    # Prepare the isolated project branch before reserving a token. A bad
    # branch prefix must never consume a one-time token reservation.
    suffix = uuid.uuid4().hex[:6]
    root_dir = f"generated_projects/order_{order.order_id}_{suffix}"
    service_name = f"grox-order-{order.order_id}-{suffix}"
    project_branch = generated_project_branch(root_dir, GROX_PROJECTS_BRANCH)

    # Persist a pre-reservation checkpoint. If the process is killed while
    # inserting the fingerprint, startup can safely release this order's
    # reservation because no GitHub or Render operation has begun.
    order.processing_stage = "token_reserving"
    await save_order(order)

    # A single Environment variable supplies the token for the current build.
    # Reserve its fingerprint durably before publishing or deploying anything.
    try:
        token_reserved, _token_fingerprint = await reserve_generated_discord_token(
            order.order_id, GENERATED_DISCORD_TOKEN
        )
    except asyncio.CancelledError:
        # The INSERT may have committed even if cancellation hid its response.
        try:
            await release_generated_discord_token(
                order.order_id, GENERATED_DISCORD_TOKEN
            )
        except Exception as release_error:
            print(
                f"[TOKEN RESERVATION RELEASE ERROR] {type(release_error).__name__}; "
                "reservation retained for manual review."
            )
        raise
    if not token_reserved:
        await retry_discord_request(thread.send,
            "🔒 **Цей Discord-токен уже закріплений за іншим проєктом.**\n\n"
            "Я зупинив створення до публікації в GitHub і запуску в Render. "
            "Для нового бота потрібен окремий токен його Discord-застосунку. "
            "Заміни значення `GROX_BUILDER_DISCORD_TOKEN` у Render Environment "
            "на новий токен і перезапусти Grox. Не надсилай токен у Discord."
        )
        return False

    async def release_token_before_render():
        """A cancelled pre-Render workflow cannot have started a bot."""
        try:
            await release_generated_discord_token(
                order.order_id, GENERATED_DISCORD_TOKEN
            )
        except Exception as release_error:
            print(
                f"[TOKEN RESERVATION RELEASE ERROR] {type(release_error).__name__}; "
                "reservation retained for manual review."
            )

    # The reservation is now durable, but no external side effect has started.
    order.processing_stage = "token_reserved"
    try:
        await save_order(order)
    except asyncio.CancelledError:
        await release_token_before_render()
        raise
    except Exception:
        await release_token_before_render()
        raise

    # Persist deterministic identifiers before the external GitHub write.
    # A restart can then inspect this exact branch/service name without guessing.
    order.project_repo_path = root_dir
    order.project_branch = project_branch
    order.render_service_name = service_name
    order.processing_stage = "github_publish"
    try:
        await save_order(order)
    except asyncio.CancelledError:
        await release_token_before_render()
        raise
    except Exception:
        await release_token_before_render()
        raise

    try:
        await notify_order_progress(thread, "📦 **Публікую перевірені файли в GitHub...**")
    except asyncio.CancelledError:
        await release_token_before_render()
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
    except asyncio.CancelledError:
        # GitHub publication may be interrupted, but Render has not been called.
        # Releasing this reservation cannot start a second Discord Gateway session.
        await release_token_before_render()
        raise
    except Exception as error:
        print(
            f"[GITHUB ATOMIC PUBLISH ERROR] {type(error).__name__}; "
            "project was not sent to Render."
        )
        await release_token_before_render()
        await retry_discord_request(thread.send,
            "❌ **Не вдалося цілісно опублікувати проєкт у GitHub.**\n\n"
            "Я не створював Render-сервіс. Перевір GitHub та повтори спробу "
            "лише після з'ясування стану гілки."
        )
        return False

    try:
        await notify_order_progress(
            thread,
            f"✅ GitHub: усі {publish_result['files']} файлів опубліковано одним комітом."
        )
    except asyncio.CancelledError:
        await release_token_before_render()
        raise

    order.processing_stage = "github_published"
    try:
        await save_order(order)
    except asyncio.CancelledError:
        # Render has not been called; only the GitHub branch exists.
        await release_token_before_render()
        raise
    except Exception:
        await release_token_before_render()
        raise

    # This durable checkpoint makes a crash before Render POST distinguishable
    # from a crash after the request may have reached Render.
    order.processing_stage = "render_create"
    try:
        await save_order(order)
    except asyncio.CancelledError:
        await release_token_before_render()
        raise
    except Exception:
        await release_token_before_render()
        raise

    try:
        await notify_order_progress(thread, "☁️ **Створюю окремий Render-сервіс...**")
    except asyncio.CancelledError:
        # Render's POST has not started yet; the reservation is still unused.
        await release_token_before_render()
        raise

    render_env: dict[str, str] = {}

    if generated_groq_key:
        render_env["GROQ_API_KEY"] = generated_groq_key

    if generated_zai_key:
        render_env["ZAI_API_KEY"] = generated_zai_key

    if generated_platform == "Discord":
        render_env["DISCORD_TOKEN"] = GENERATED_DISCORD_TOKEN
    if bot2:
        render_env.update({
            "BOT2_MODE": "1",
            "BOT2_MIN_GUILD_MEMBERS": str(BOT2_MIN_GUILD_MEMBERS),
        })
        if BOT2_DATABASE_URL:
            render_env["DATABASE_URL"] = BOT2_DATABASE_URL

    render_service_may_exist = False

    def mark_render_service_may_exist():
        nonlocal render_service_may_exist
        render_service_may_exist = True

    try:
        render_info = await deploy_project_to_render(
            service_name,
            root_dir,
            extra_env=render_env,
            is_bot2_service=bot2,
            project_branch=project_branch,
            on_render_service_may_exist=mark_render_service_may_exist,
        )
    except asyncio.CancelledError:
        if not render_service_may_exist:
            # Cancellation occurred during owner/service lookup or validation;
            # the POST was not issued, so no Render service can be running.
            await release_token_before_render()
        else:
            print(
                "[RENDER CREATE CANCELLED] A matching service exists or POST may have reached Render; "
                "Discord token reservation retained for reconciliation."
            )
        raise
    except RenderServiceCreationError as error:
        if not error.creation_uncertain:
            try:
                await release_generated_discord_token(
                    order.order_id, GENERATED_DISCORD_TOKEN
                )
            except Exception as release_error:
                print(
                    f"[TOKEN RESERVATION RELEASE ERROR] {type(release_error).__name__}; "
                    "reservation retained for manual review."
                )
        else:
            print(
                "[RENDER CREATE OUTCOME UNCERTAIN] Discord token reservation retained; "
                "Render may have created the service."
            )
        raise

    order.render_service_id = render_info.get("id")
    order.deployment_url = render_info.get("url")
    order.processing_stage = "render_created"
    await save_order(order)

    order.processing_stage = "service_health_check"
    await save_order(order)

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
            expected_bot_id=expected_generated_bot_id,
        )
        if not ready:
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
        expected_bot_id=expected_generated_bot_id,
    )
    if not ready:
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


class ThreadCreationUncertainError(RuntimeError):
    """Discord may have created the thread even though Grox missed the response."""


async def create_order_thread_with_retry(message: discord.Message, order: Order):
    """Retry explicit 429s; never repeat an ambiguous thread-creation request."""
    attempt = 0
    while True:
        try:
            return await message.create_thread(
                name=f"Grox Order #{order.order_id}",
                auto_archive_duration=1440,
            )
        except discord.HTTPException as error:
            status = getattr(error, "status", None)
            if status == 429:
                attempt += 1
                if attempt >= 8:
                    print(
                        f"[THREAD RATE LIMIT] order=#{order.order_id}; "
                        "stopping after 8 rejected create attempts."
                    )
                    raise
                delay, reason = discord_retry_delay(error, attempt)
                print(
                    f"[THREAD RATE LIMIT] order=#{order.order_id}; {reason}; "
                    f"retrying in {delay}s (attempt {attempt}/8)."
                )
                # A definite 429 means this create request was rejected.
                # Bound retries so a persistent rate limit cannot hold an order forever.
                await asyncio.sleep(delay)
                continue
            if status in (408, 425) or (isinstance(status, int) and status >= 500):
                raise ThreadCreationUncertainError(
                    f"Discord returned an ambiguous HTTP {status} response."
                ) from error
            raise
        except (asyncio.TimeoutError, aiohttp.ClientError) as error:
            raise ThreadCreationUncertainError(
                "Discord thread creation ended without a definitive response."
            ) from error


# ============================================================
# PROCESS ONE ORDER
# ============================================================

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
        order.processing_stage = "thread_create"
        await save_order(order)
        try:
            thread = await create_order_thread_with_retry(message, order)

        except ThreadCreationUncertainError as error:
            order.status = "INTERRUPTED"
            order.error_type = type(error).__name__
            order.error_stage = current_stage
            order.processing_stage = "thread_create_uncertain"
            await save_order(order)
            await retry_discord_request(
                message.channel.send,
                f"{message.author.mention}, Discord не підтвердив результат "
                f"створення гілки для замовлення #{order.order_id}. "
                f"Я зупинив повтор, щоб не створити дублікат. "
                f"Перевір, чи існує гілка «Grox Order #{order.order_id}», "
                f"перш ніж запускати замовлення знову."
            )
            return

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
        order.processing_stage = "thread_created"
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
                "⏰ Час очікування ТЗ минув.\n\n"
                "Якщо ви все ще хочете "
                "продовжити замовлення — "
                "створіть нове замовлення."
            )

            order.status = "EXPIRED"
            await save_order(order)
            return

        first_task = initial_message.content.strip()

        if not first_task:
            await retry_discord_request(thread.send,
                "❌ ТЗ не може бути порожнім."
            )
            order.status = "ERROR"
            order.error_type = "EmptyTask"
            order.error_stage = "validate_initial_task"
            await save_order(order)
            return

        if len(first_task) > MAX_TASK_LENGTH:
            await retry_discord_request(thread.send,
                "❌ ТЗ занадто велике.\n"
                f"Максимум: {MAX_TASK_LENGTH} символів."
            )
            order.status = "ERROR"
            order.error_type = "InitialTaskTooLong"
            order.error_stage = "validate_initial_task"
            await save_order(order)
            return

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

                await retry_discord_request(thread.send,
                    "❌ **Не вдалося завершити створення "
                    "програмного бота.**\n\n"
                    "🔒 Фінальна передача заблокована.\n\n"
                    f"**Технічна причина:** `{safe_error}`"
                )

                order.status = "ERROR"
                order.error_type = type(error).__name__
                order.error_stage = current_stage
                return

            if not success:
                # A deliberately unsupported platform is not a technical failure.
                # Keep the order history accurate instead of inflating ERROR counts.
                if detect_bot_platform(order.task) != "Discord":
                    order.status = "UNSUPPORTED"
                else:
                    order.status = "ERROR"
                    order.error_type = "BuildOrDeployReturnedFalse"
                    order.error_stage = current_stage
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

        await retry_discord_request(thread.send,
            completed_message(
                order
            )
        )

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
            "UNSUPPORTED", "INTERRUPTED",
        }:
            order.status = "ERROR"
        if "order" in locals() and order.status == "ERROR":
            order.error_type = type(error).__name__
            order.error_stage = current_stage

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
            if current_task is not None and current_task.cancelling():
                mark_order_interrupted(order, current_stage)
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
    global discord_ready
    discord_ready = True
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
        f"🧠 AI provider: {AI_PROVIDER} | model: {AI_MODEL}"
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
    discord_ready = True
    print("[DISCORD] Gateway session resumed.")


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

    header_delay = parse_retry_delay_seconds(retry_after)

    error_text = str(error).casefold()
    is_cloudflare_1015 = (
        "1015" in error_text
        or ("cloudflare" in error_text and "rate limited" in error_text)
        or ("cloudflare" in error_text and "too many requests" in error_text)
    )

    if is_cloudflare_1015:
        delay = max(header_delay or 0, min(3600, 1800 * (2 ** min(attempt - 1, 1))))
        reason = "Cloudflare 1015 — довга пауза, щоб не посилювати блокування"
    elif getattr(error, "status", None) == 429 or "429" in error_text:
        # Discord's Retry-After is authoritative when supplied. Do not force
        # a 60-second fallback over a short bucket reset such as 0.5 seconds.
        delay = (
            header_delay
            if header_delay is not None
            else min(900, 60 * (2 ** min(attempt - 1, 4)))
        )
        reason = "Discord HTTP 429 — дотримуюся обмеження запитів"
    elif getattr(error, "status", None) in (401, 403):
        delay = max(header_delay or 0, 3600)
        reason = "Discord відхилив авторизацію/доступ — довга пауза"
    else:
        delay = max(header_delay or 0, min(300, 15 * (2 ** min(attempt - 1, 4))))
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
