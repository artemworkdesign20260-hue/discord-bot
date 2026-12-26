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
import math
from decimal import Decimal, InvalidOperation
import signal
import sys
from dataclasses import asdict, dataclass
from urllib.parse import quote

import aiohttp
from google import genai
from github_atomic_publish import (
    publish_files_atomically,
    generated_project_branch,
    reconcile_published_project,
    build_github_file_manifest,
    fetch_published_project_files,
    fetch_published_project_files_at_commit,
    reconcile_published_project_overlay,
    reconcile_published_project_overlay_at_commit,
)
from groq_retry import build_groq_messages, compute_groq_retry_delay, groq_retry_delay_hint, is_groq_tpm_limit_error, is_retryable_groq_error, parse_retry_delay_seconds
from project_generation import (
    generate_discord_project,
    MAX_GEMINI_REQUESTS_PER_PROJECT,
    apply_sandbox_repair_overlay,
)
from project_snapshot import encode_initial_project_snapshot, decode_initial_project_snapshot
from gemini_provider import create_gemini_client, generate_gemini_text
from dual_brain import review_generated_project
from render_deploy import build_render_service_payload, build_render_image_service_payload, normalize_render_service_response, normalize_discord_token, requires_groq_api_key, validate_bot2_storage, RenderServiceCreationError, render_creation_outcome_uncertain, render_service_matches_request, render_image_service_matches_request, render_recovery_identity_from_order, render_recovery_operation_matches, render_owner_id_from_response, render_recovery_payload_updates, render_service_url_matches_name, select_render_service_candidate, select_render_ghcr_credential_id, render_environment_matches_fingerprints, render_environment_fingerprints_from_order
from grox_platform import detect_bot_platform, is_website_project
from order_limits import reserve_order_slot, release_order_slot
from order_admission import maintenance_mode_blocks_orders
from discord_invite_permissions import infer_invite_permissions
from shutdown_control import sleep_in_chunks, wait_or_shutdown, wait_for_shutdown_request
from discord_session import close_http_session
from discord_command_sync import (
    sync_application_commands_with_retry,
    validate_application_command_sync,
)
from env_config import normalize_groq_tpm_settings, parse_int_setting
from runtime_coordination import allocate_order_id, insert_order_if_new, validate_order_id_sequence
from order_snapshot_persistence import (
    UnexpectedOrderSnapshotCommandTag,
    persist_legacy_order_snapshot,
    require_order_snapshot_saved,
)
from order_lease_context import OrderLeaseContext
from order_leases import release_order_lease
from order_lease_heartbeat import wait_for_detached_renewals
from order_lease_persistence import (
    OrderLeaseFinalizationPreparationFailed,
    OrderLeaseFinalizationUncertain,
    OrderLeaseOwnershipLost,
)
from order_lease_worker import OrderLeaseWriter
from sandbox_repair import (
    validate_sandbox_repair_order_state,
    sanitize_sandbox_diagnostic_tail,
    prepare_sandbox_repair_order_state,
)
from sandbox_repair_runtime import (
    SandboxRepairPreparationError,
    prepare_sandbox_repair_output,
    publish_sandbox_repair_overlay,
)
from generated_project_sandbox import (
    SandboxBranchMoved,
    SandboxGateError,
    SandboxRunFailed,
    SANDBOX_WORKFLOW_REPOSITORY,
    wait_for_generated_project_sandbox,
)
from provider_operation_runtime import (
    ProviderOperationOutcomeUnknown,
    ProviderOperationRecoveryRequired,
    ProviderOperationRejectedNoEffect,
    execute_fenced_provider_operation,
)
from discord_completion_runtime import (
    completion_notice_nonce,
    send_order_completion_notice,
    send_discord_message_once as discord_rest_send_once,
)
import asyncpg
from aiohttp import web

import discord
from discord.http import Route
from discord import app_commands
from discord.ext import commands
from discord_token_flow import PendingDiscordTokenRequests, normalize_submitted_token
from discord_thread_recovery import (
    DiscordThreadRateLimitRetryUnrepresentable,
    create_or_recover_order_thread,
    fetch_existing_order_thread,
)
from discord_intake_state import (
    is_intake_resume_candidate,
    is_ready_deployment_handoff,
    new_intake_state,
    record_client_message,
    advance_intake_seen_cursor,
    validate_intake_state,
)
from discord_intake_recovery import (
    DiscordIntakeRecoveryUnresolved,
    wait_for_next_client_message,
)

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
RENDER_GHCR_CREDENTIAL_NAME = os.getenv("RENDER_GHCR_CREDENTIAL_NAME", "Grox GHCR").strip() or "Grox GHCR"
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
GROX_OWNER_ID = parse_int_setting(
    os.getenv("GROX_OWNER_ID"), 0, minimum=0, maximum=9_223_372_036_854_775_807
)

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
GEMINI_CLIENT = create_gemini_client(GEMINI_API_KEY, client_factory=genai.Client)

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


def resume_order_can_reenter_discord_token(
    status: str,
    payload: object,
    operation_count: int,
) -> bool:
    """Allow a fresh token prompt only before any provider operation exists."""
    return (
        status == "INTERRUPTED"
        and isinstance(payload, dict)
        and payload.get("error_stage") == "discord_token_input"
        and isinstance(operation_count, int)
        and not isinstance(operation_count, bool)
        and operation_count == 0
    )


@bot.tree.command(
    name="resume-order",
    description="Безпечно відновити перерване замовлення Grox",
)
@app_commands.describe(order_id="Номер перерваного замовлення Grox")
async def resume_order_command(
    interaction: discord.Interaction,
    order_id: int,
):
    if interaction.user.id != GROX_OWNER_ID:
        await interaction.response.send_message(
            "🔒 Ця команда доступна лише власнику Grox.",
            ephemeral=True,
        )
        return
    if shutdown_requested:
        await interaction.response.send_message(
            "🛑 Grox завершує роботу. Відновлення замовлення зараз недоступне.",
            ephemeral=True,
        )
        return
    if db_pool is None:
        await interaction.response.send_message(
            "⚠️ База даних Grox тимчасово недоступна.",
            ephemeral=True,
        )
        return

    await interaction.response.defer(ephemeral=True)
    if shutdown_requested:
        await interaction.followup.send(
            "🛑 Grox завершує роботу. Відновлення замовлення зараз недоступне.",
            ephemeral=True,
        )
        return
    async with db_pool.acquire() as connection:
        row = await connection.fetchrow(
            """
            SELECT
                orders.status,
                orders.payload,
                (
                    SELECT COUNT(*)
                    FROM public.grox_order_operations AS operations
                    WHERE operations.order_id = orders.order_id
                ) AS operation_count
            FROM public.grox_orders AS orders
            WHERE orders.order_id = $1
            """,
            order_id,
        )
        unresolved_count = await connection.fetchval(
            """
            SELECT COUNT(*)
            FROM public.grox_order_operations
            WHERE order_id = $1
              AND provider IN ('github', 'render', 'discord')
              AND state IN (
                  'PLANNED',
                  'SUBMISSION_POSSIBLE',
                  'OUTCOME_UNKNOWN',
                  'CONFIRMED'
              )
            """,
            order_id,
        )
        github_unresolved_count = await connection.fetchval(
            """
            SELECT COUNT(*)
            FROM public.grox_order_operations
            WHERE order_id = $1
              AND provider = 'github'
              AND state IN (
                  'SUBMISSION_POSSIBLE',
                  'OUTCOME_UNKNOWN',
                  'CONFIRMED'
              )
            """,
            order_id,
        )

    if shutdown_requested:
        await interaction.followup.send(
            "🛑 Grox завершує роботу. Відновлення замовлення зараз недоступне.",
            ephemeral=True,
        )
        return

    if row is None or row["status"] not in {"INTERRUPTED", "IN_PROGRESS", "DEPLOYMENT_RECOVERED"}:
        await interaction.followup.send(
            "ℹ️ Це замовлення не перебуває у стані, який можна відновити.",
            ephemeral=True,
        )
        return
    payload = row["payload"]
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except (TypeError, ValueError):
            payload = None
    if not isinstance(payload, dict):
        await interaction.followup.send(
            "⚠️ Збережені дані замовлення пошкоджені. Відновлення зупинено.",
            ephemeral=True,
        )
        return

    intake_resume_candidate = is_intake_resume_candidate(
        row["status"],
        payload,
    )
    ready_deployment_handoff = is_ready_deployment_handoff(
        row["status"],
        payload,
    )

    # Once an intake snapshot exists, deployment recovery is allowed only
    # after its exact READY final_task has been durably handed off. Provider
    # ledger rows alone must never promote an incomplete or malformed intake.
    if (
        payload.get("intake_state") is not None
        and not intake_resume_candidate
        and not ready_deployment_handoff
    ):
        await interaction.followup.send(
            "⚠️ Збережений стан уточнень не підтверджує передачу фінального ТЗ. "
            "До deploy worker не переходжу.",
            ephemeral=True,
        )
        return

    initial_snapshot_candidate = False
    initial_snapshot_value = payload.get("initial_project_snapshot_json")
    if initial_snapshot_value is not None:
        if (
            payload.get("project_type") != "IT-проєкт"
            or not isinstance(payload.get("task"), str)
            or not payload.get("task").strip()
        ):
            await interaction.followup.send(
                "⚠️ Збережений знімок проєкту не має коректного технічного завдання. "
                "Відновлення зупинено.",
                ephemeral=True,
            )
            return
        try:
            decode_initial_project_snapshot(
                initial_snapshot_value,
                order_id=order_id,
                task=payload["task"],
            )
        except (TypeError, ValueError):
            # A durable GitHub operation may already contain the exact file
            # manifest needed for recovery. Let the fenced worker reconcile it;
            # if no such manifest exists, its snapshot restore fails closed
            # before token input or any new provider submission.
            if not github_unresolved_count:
                await interaction.followup.send(
                    "⚠️ Збережений знімок коду пошкоджений або не відповідає замовленню. "
                    "Повторну генерацію не запускаю.",
                    ephemeral=True,
                )
                return
        else:
            initial_snapshot_candidate = True

    safe_token_reentry = resume_order_can_reenter_discord_token(
        row["status"],
        payload,
        row["operation_count"],
    )
    if (
        not unresolved_count
        and not safe_token_reentry
        and not intake_resume_candidate
        and not ready_deployment_handoff
        and not initial_snapshot_candidate
    ):
        await interaction.followup.send(
            "ℹ️ Для цього замовлення немає безпечної невирішеної операції. "
            "Автоматичне відновлення не запускаю.",
            ephemeral=True,
        )
        return
    try:
        allowed_fields = set(Order.__dataclass_fields__)
        order = Order(**{
            key: value for key, value in payload.items()
            if key in allowed_fields
        })
    except TypeError:
        await interaction.followup.send(
            "⚠️ Не вдалося безпечно прочитати збережене замовлення.",
            ephemeral=True,
        )
        return
    if (
        order.order_id != order_id
        or order.client_id != interaction.user.id
        or isinstance(order.discord_message_id, bool)
        or not isinstance(order.discord_message_id, int)
        or order.discord_message_id <= 0
        or isinstance(order.source_channel_id, bool)
        or not isinstance(order.source_channel_id, int)
        or order.source_channel_id <= 0
        or isinstance(order.thread_id, bool)
        or not isinstance(order.thread_id, int)
        or order.thread_id < 0
    ):
        await interaction.followup.send(
            "⚠️ Збережена ідентичність замовлення не пройшла перевірку.",
            ephemeral=True,
        )
        return

    if intake_resume_candidate:
        try:
            order.intake_state = validate_intake_state(order.intake_state)
        except (TypeError, ValueError):
            await interaction.followup.send(
                "⚠️ Збережений стан уточнень не пройшов перевірку. "
                "Відновлення зупинено без змін.",
                ephemeral=True,
            )
            return
        if order.intake_state["phase"] not in {
            "AWAITING_INITIAL", "PROCESSING", "QUESTION_PENDING",
            "AWAITING_ANSWER", "READY"
        }:
            await interaction.followup.send(
                "ℹ️ Стан уточнень не потребує відновлення.",
                ephemeral=True,
            )
            return

    thread = None
    if order.thread_id > 0:
        thread = bot.get_channel(order.thread_id)
        if thread is None:
            try:
                thread = await bot.fetch_channel(order.thread_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                thread = None
        if (
            not isinstance(thread, discord.Thread)
            or thread.id != order.thread_id
            or thread.id != order.discord_message_id
            or thread.parent_id != order.source_channel_id
        ):
            await interaction.followup.send(
                "⚠️ Збережена ідентичність Discord thread не пройшла перевірку. "
                "Замовлення не змінено.",
                ephemeral=True,
            )
            return
    else:
        # The thread operation may have been confirmed before its thread_id
        # snapshot was saved. Recover only the thread attached to the exact
        # persisted starter message; this path never creates a new thread.
        lookup = await fetch_existing_order_thread(
            bot,
            source_channel_id=order.source_channel_id,
            source_message_id=order.discord_message_id,
        )
        if lookup.status != "found":
            await interaction.followup.send(
                "⚠️ Не вдалося однозначно відновити початковий Discord thread. "
                "Замовлення не змінено.",
                ephemeral=True,
            )
            return
        thread = lookup.thread
        order.thread_id = thread.id

    if shutdown_requested:
        await interaction.followup.send(
            "🛑 Grox завершує роботу. Відновлення замовлення зараз недоступне.",
            ephemeral=True,
        )
        return

    reservation = reserve_order_slot(
        order.discord_message_id,
        order.client_id,
        active_orders,
        active_clients,
        MAX_ACTIVE_ORDERS_PER_USER,
    )
    if reservation != "reserved":
        await interaction.followup.send(
            "⌛ Для цього користувача вже досягнуто ліміт активних замовлень.",
            ephemeral=True,
        )
        return

    async def claim_resume_lease():
        try:
            return await OrderLeaseContext.claim_resumable(
                db_pool,
                order_id=order.order_id,
                owner_id=uuid.uuid4(),
                expected_status=row["status"],
            )
        except BaseException:
            # The process-local slot was reserved before the database claim.
            # Release it even if the claim is cancelled or the DB call fails.
            release_order_slot(
                order.discord_message_id,
                order.client_id,
                active_orders,
                active_clients,
            )
            raise

    async def abandon_resume_if_shutting_down(lease_context):
        if not shutdown_requested:
            return False
        try:
            async with db_pool.acquire() as connection:
                await release_order_lease(
                    connection,
                    order_id=lease_context.order_id,
                    owner_id=lease_context.owner_id,
                    generation=lease_context.generation,
                )
        except asyncio.CancelledError:
            raise
        except Exception as error:
            print(
                "[RESUME] Could not release an unstarted lease during shutdown "
                f"({type(error).__name__}); it will expire naturally."
            )
        finally:
            release_order_slot(
                order.discord_message_id,
                order.client_id,
                active_orders,
                active_clients,
            )
        await interaction.followup.send(
            "🛑 Grox завершує роботу. Відновлення замовлення не було запущене.",
            ephemeral=True,
        )
        return True

    if intake_resume_candidate:
        lease_context = await claim_resume_lease()
        if lease_context is not None and await abandon_resume_if_shutting_down(lease_context):
            return
        if lease_context is None:
            release_order_slot(
                order.discord_message_id,
                order.client_id,
                active_orders,
                active_clients,
            )
            await interaction.followup.send(
                "⌛ Інший процес уже володіє замовленням або його стан змінився. "
                "Повторне відновлення не виконано.",
                ephemeral=True,
            )
            return
        task = asyncio.create_task(
            resume_interrupted_intake(order, thread, lease_context=lease_context),
            name=f"grox-intake-resume-{order.order_id}",
        )
        order_tasks.add(task)
        task.add_done_callback(order_tasks.discard)
        await interaction.followup.send(
            f"♻️ Відновлення уточнень замовлення **#{order.order_id}** запущено. "
            "Grox продовжить із збереженого курсора Discord.",
            ephemeral=True,
        )
        return

    # Deployment recovery is deliberately separate from intake recovery.
    if (
        order.project_type != "IT-проєкт"
        or not isinstance(order.task, str)
        or not order.task.strip()
    ):
        release_order_slot(
            order.discord_message_id,
            order.client_id,
            active_orders,
            active_clients,
        )
        await interaction.followup.send(
            "ℹ️ Уточнення технічного завдання ще не завершено. "
            "Збережений стан не передаватиму до deploy worker.",
            ephemeral=True,
        )
        return

    lease_context = await claim_resume_lease()
    if lease_context is not None and await abandon_resume_if_shutting_down(lease_context):
        return
    if lease_context is None:
        release_order_slot(
            order.discord_message_id,
            order.client_id,
            active_orders,
            active_clients,
        )
        await interaction.followup.send(
            "⌛ Інший процес уже володіє замовленням або його стан змінився. "
            "Повторний запуск не виконано.",
            ephemeral=True,
        )
        return

    order.status = "IN_PROGRESS"
    task = asyncio.create_task(
        resume_interrupted_deployment(order, thread, lease_context=lease_context)
    )
    order_tasks.add(task)
    task.add_done_callback(order_tasks.discard)
    await interaction.followup.send(
        f"♻️ Відновлення замовлення **#{order.order_id}** запущено. "
        "Grox перевірить попередню операцію перед будь-яким повторним створенням.",
        ephemeral=True,
    )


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
        await retry_discord_request(thread.send, "⌛ Час очікування токена минув. Токен не збережено, подальше розгортання зупинено; раніше підтверджені кроки залишаються збереженими.")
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

    # Original parent channel for exact recovery of the initial message thread.
    source_channel_id: int = 0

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
    sandbox_status: str | None = None
    sandbox_run_id: int | None = None
    sandbox_run_attempt: int | None = None
    sandbox_commit_sha: str | None = None
    # Bounded and sanitized sandbox output; treat it as untrusted diagnostic data.
    sandbox_diagnostic_artifact_id: int | None = None
    sandbox_diagnostic_source_commit_sha: str | None = None
    sandbox_diagnostic_workflow_run_id: int | None = None
    sandbox_diagnostic_run_attempt: int | None = None
    sandbox_diagnostic_exit_code: int | None = None
    sandbox_diagnostic_tail: str | None = None
    sandbox_diagnostic_truncated: bool = False
    # Durable bounded-repair state; defaults preserve compatibility with old JSONB payloads.
    sandbox_repair_attempt: int = 0
    # Durable shared Gemini API-attempt budget; None means legacy state, never reset.
    gemini_request_budget_remaining: int | None = None
    # Bounded initial Gemini output, persisted after Groq approval and before GitHub publication.
    initial_project_snapshot_json: str | None = None
    sandbox_repair_operation_key: str | None = None
    # Canonical bounded JSON of the exact Gemini repair files; never regenerate on recovery.
    sandbox_repair_files_json: str | None = None
    # Exact Gemini output is persisted before a fenced GitHub publish intent.
    sandbox_repair_output_files_json: str | None = None
    sandbox_repair_source_commit_sha: str | None = None
    sandbox_repair_commit_sha: str | None = None
    # Bind restart recovery to the exact persisted Gemini repair request and source files.
    sandbox_repair_request_fingerprint: str | None = None
    # Bind the fenced GitHub publish operation to the exact persisted repaired output.
    sandbox_repair_publish_fingerprint: str | None = None
    # Stable fingerprint of the latest failed sandbox diagnostic; excludes run IDs.
    sandbox_repair_diagnostic_fingerprint: str | None = None
    container_image_ref: str | None = None
    container_image_digest: str | None = None
    render_registry_credential_id: str | None = None
    render_environment_fingerprints: dict[str, str] | None = None
    deployment_url: str | None = None
    render_service_id: str | None = None
    render_service_name: str | None = None

    status: str = "WAITING_TZ"

    # Persist only safe error classifications, never provider exception messages.
    error_type: str | None = None
    error_stage: str | None = None

    # Durable Discord intake snapshot; None keeps legacy orders readable and fail-closed.
    intake_state: dict | None = None

    # Used to prevent stale/duplicate approval handling.
    approval_message_id: int = 0


RECOVERABLE_DEPLOYMENT_ERROR_STAGES = frozenset({
    "discord_token_input",
    "github_publish_intent",
    "github_publish_outcome_unknown",
    "github_publish_reconciliation_required",
    "persist_project_identity",
    "persist_published_commit",
    "persist_render_identity",
    "persist_render_service_name",
    "generated_project_sandbox_pending",
    "generated_project_sandbox_repair_ready",
    "generated_project_sandbox_lookup",
    "generated_project_sandbox_evidence",
    "render_create_operation_intent",
    "render_create_outcome_unknown",
    "render_create_reconciliation_required",
    "render_ghcr_credential",
    "render_readiness",
})

active_orders: set[int] = set()
order_tasks: set[asyncio.Task] = set()
# Synchronous admission barrier: once shutdown starts, an in-flight Discord
# handler must not schedule a new order after process_commands() yields.
shutdown_requested = False
recovered_order_verification_task: asyncio.Task | None = None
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
        # Verify owner-run migrations before enabling lease-fenced order work.
        # The runtime role is intentionally not granted privileged ALTER permissions.
        await validate_order_id_sequence(connection)
        lease_schema_valid = await connection.fetchval(
            """
            SELECT
                COUNT(*) = 3
                AND BOOL_AND(
                    (column_name = 'lease_owner'
                        AND data_type = 'uuid'
                        AND is_nullable = 'YES')
                    OR
                    (column_name = 'lease_generation'
                        AND data_type = 'bigint'
                        AND is_nullable = 'NO'
                        AND column_default IS NOT NULL)
                    OR
                    (column_name = 'lease_expires_at'
                        AND data_type = 'timestamp with time zone'
                        AND is_nullable = 'YES')
                )
            FROM information_schema.columns
            WHERE table_schema = 'public'
              AND table_name = 'grox_orders'
              AND column_name IN ('lease_owner', 'lease_generation', 'lease_expires_at')
            """
        )
        if not lease_schema_valid:
            raise RuntimeError(
                "Grox database is missing or has an incomplete active-order lease schema. "
                "Run migrations/2026-12-21-active-order-leases.sql as the database owner."
            )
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
        has_order_reservation_unique_index = await connection.fetchval(
            """
            SELECT EXISTS (
                SELECT 1
                FROM pg_catalog.pg_indexes
                WHERE schemaname = 'public'
                  AND tablename = 'grox_discord_token_reservations'
                  AND indexname = 'grox_discord_token_reservations_order_id_key'
                  AND indexdef ILIKE '%UNIQUE%'
                  AND indexdef ILIKE '%(order_id)%'
            )
            """
        )
        if not has_order_reservation_unique_index:
            raise RuntimeError(
                "Grox database is missing the unique token-reservation-per-order index. "
                "Run migrations/2026-12-21-token-reservation-order-uniqueness.sql "
                "as the database owner before deploying this runtime."
            )
        # The provider-operation ledger is a required runtime dependency,
        # not an optional feature. Fail during startup with an actionable
        # migration error instead of letting the first provider operation
        # fail halfway through an order.
        required_ledger_columns = (
            ("grox_order_operations", "operation_id"),
            ("grox_order_operations", "order_id"),
            ("grox_order_operations", "operation_key"),
            ("grox_order_operations", "provider"),
            ("grox_order_operations", "operation_kind"),
            ("grox_order_operations", "state"),
            ("grox_order_operations", "provider_identity"),
            ("grox_order_operations", "fingerprint_version"),
            ("grox_order_operations", "request_fingerprint"),
            ("grox_order_operations", "result"),
            ("grox_order_operations", "last_owner_generation"),
            ("grox_order_operations", "attempt_count"),
            ("grox_order_operations", "intent_at"),
            ("grox_order_operations", "submission_possible_at"),
            ("grox_order_operations", "confirmed_at"),
            ("grox_order_operations", "updated_at"),
            ("grox_order_operation_attempts", "operation_id"),
            ("grox_order_operation_attempts", "attempt_number"),
            ("grox_order_operation_attempts", "owner_generation"),
            ("grox_order_operation_attempts", "authorized_at"),
            ("grox_order_operation_observations", "observation_id"),
            ("grox_order_operation_observations", "operation_id"),
            ("grox_order_operation_observations", "from_state"),
            ("grox_order_operation_observations", "to_state"),
            ("grox_order_operation_observations", "evidence"),
            ("grox_order_operation_observations", "owner_generation"),
            ("grox_order_operation_observations", "observed_at"),
        )
        ledger_column_count = await connection.fetchval(
            """
            SELECT COUNT(*)
            FROM information_schema.columns AS actual
            JOIN (
                VALUES
                    ('grox_order_operations', 'operation_id'),
                    ('grox_order_operations', 'order_id'),
                    ('grox_order_operations', 'operation_key'),
                    ('grox_order_operations', 'provider'),
                    ('grox_order_operations', 'operation_kind'),
                    ('grox_order_operations', 'state'),
                    ('grox_order_operations', 'provider_identity'),
                    ('grox_order_operations', 'fingerprint_version'),
                    ('grox_order_operations', 'request_fingerprint'),
                    ('grox_order_operations', 'result'),
                    ('grox_order_operations', 'last_owner_generation'),
                    ('grox_order_operations', 'attempt_count'),
                    ('grox_order_operations', 'intent_at'),
                    ('grox_order_operations', 'submission_possible_at'),
                    ('grox_order_operations', 'confirmed_at'),
                    ('grox_order_operations', 'updated_at'),
                    ('grox_order_operation_attempts', 'operation_id'),
                    ('grox_order_operation_attempts', 'attempt_number'),
                    ('grox_order_operation_attempts', 'owner_generation'),
                    ('grox_order_operation_attempts', 'authorized_at'),
                    ('grox_order_operation_observations', 'observation_id'),
                    ('grox_order_operation_observations', 'operation_id'),
                    ('grox_order_operation_observations', 'from_state'),
                    ('grox_order_operation_observations', 'to_state'),
                    ('grox_order_operation_observations', 'evidence'),
                    ('grox_order_operation_observations', 'owner_generation'),
                    ('grox_order_operation_observations', 'observed_at')
            ) AS required(table_name, column_name)
              ON actual.table_name = required.table_name
             AND actual.column_name = required.column_name
            WHERE actual.table_schema = 'public'
            """
        )
        if int(ledger_column_count or 0) != len(required_ledger_columns):
            raise RuntimeError(
                "Grox database is missing or has an incomplete provider operation ledger. "
                "Run migrations/2026-12-22-order-operation-ledger.sql as the database owner "
                "before deploying this runtime."
            )
        has_ledger_operation_key_constraint = await connection.fetchval(
            """
            SELECT EXISTS (
                SELECT 1
                FROM pg_catalog.pg_constraint
                WHERE conrelid = 'public.grox_order_operations'::regclass
                  AND contype = 'u'
                  AND pg_get_constraintdef(oid) = 'UNIQUE (order_id, operation_key)'
            )
            """
        )
        if not has_ledger_operation_key_constraint:
            raise RuntimeError(
                "Grox database provider operation ledger is missing its unique "
                "(order_id, operation_key) constraint. Re-run "
                "migrations/2026-12-22-order-operation-ledger.sql as the database owner."
            )

        has_ledger_state_attempt_constraint = await connection.fetchval(
            """
            SELECT EXISTS (
                SELECT 1
                FROM pg_catalog.pg_constraint
                WHERE conrelid = 'public.grox_order_operations'::regclass
                  AND conname = 'grox_order_operations_state_attempt_consistency'
                  AND contype = 'c'
                  AND pg_get_constraintdef(oid) ILIKE '%state = ''PLANNED''%'
                  AND pg_get_constraintdef(oid) ILIKE '%attempt_count = 0%'
                  AND pg_get_constraintdef(oid) ILIKE '%submission_possible_at IS NULL%'
            )
            """
        )
        if not has_ledger_state_attempt_constraint:
            raise RuntimeError(
                "Grox database provider operation ledger is missing the PLANNED-state "
                "attempt/timestamp consistency constraint. Re-run "
                "migrations/2026-12-22-order-operation-ledger.sql as the database owner."
            )
        required_ledger_triggers = (
            ("grox_order_operations", "grox_order_operations_record_attempt"),
            ("grox_order_operations", "grox_order_operations_immutable_update"),
            ("grox_order_operations", "grox_order_operations_no_delete"),
            ("grox_order_operation_observations", "grox_order_operation_observations_no_update"),
            ("grox_order_operation_attempts", "grox_order_operation_attempts_no_update"),
        )
        ledger_trigger_count = await connection.fetchval(
            """
            SELECT COUNT(*)
            FROM (
                VALUES
                    ('grox_order_operations', 'grox_order_operations_record_attempt'),
                    ('grox_order_operations', 'grox_order_operations_immutable_update'),
                    ('grox_order_operations', 'grox_order_operations_no_delete'),
                    ('grox_order_operation_observations', 'grox_order_operation_observations_no_update'),
                    ('grox_order_operation_attempts', 'grox_order_operation_attempts_no_update')
            ) AS required(table_name, trigger_name)
            JOIN pg_catalog.pg_class AS relation
              ON relation.relname = required.table_name
            JOIN pg_catalog.pg_namespace AS namespace
              ON namespace.oid = relation.relnamespace
             AND namespace.nspname = 'public'
            JOIN pg_catalog.pg_trigger AS actual
              ON actual.tgrelid = relation.oid
             AND actual.tgname = required.trigger_name
             AND NOT actual.tgisinternal
             AND actual.tgenabled IN ('O', 'A')
            """
        )
        if int(ledger_trigger_count or 0) != len(required_ledger_triggers):
            raise RuntimeError(
                "Grox database provider operation ledger protections are incomplete. "
                "Re-run migrations/2026-12-22-order-operation-ledger.sql as the database owner."
            )

        has_ledger_runtime_privileges = await connection.fetchval(
            """
            SELECT
                has_table_privilege(current_user, 'public.grox_order_operations', 'SELECT')
                AND has_table_privilege(current_user, 'public.grox_order_operations', 'INSERT')
                AND has_table_privilege(current_user, 'public.grox_order_operations', 'UPDATE')
                AND has_table_privilege(current_user, 'public.grox_order_operation_attempts', 'INSERT')
                AND has_table_privilege(current_user, 'public.grox_order_operation_observations', 'INSERT')
            """
        )
        if not has_ledger_runtime_privileges:
            raise RuntimeError(
                "Grox database runtime role lacks the required provider-operation ledger "
                "permissions. Re-run migrations/2026-12-22-order-operation-ledger.sql "
                "with the correct runtime role name before deploying this runtime."
            )
        restored = await connection.fetchval(
            "SELECT COUNT(*) FROM grox_orders"
        )
        interrupted_result = await connection.execute(
            """
            UPDATE grox_orders
            SET status = 'INTERRUPTED',
                payload = jsonb_set(payload, '{status}', to_jsonb('INTERRUPTED'::text), true),
                lease_owner = NULL,
                lease_expires_at = NULL,
                updated_at = NOW()
            WHERE status IN ('WAITING_TZ', 'IN_PROGRESS')
              AND (
                  (lease_owner IS NULL AND lease_expires_at IS NULL)
                  OR (lease_owner IS NOT NULL AND lease_expires_at <= clock_timestamp())
              )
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

    schedule_render_startup_recovery()


RENDER_STARTUP_RECOVERY_MAX_ATTEMPTS = 3
RENDER_STARTUP_RECOVERY_RETRY_DELAYS = (60, 300)
render_startup_recovery_task: asyncio.Task | None = None


def schedule_render_startup_recovery():
    """Run bounded Render reconciliation in the background without blocking bot startup."""
    global render_startup_recovery_task
    if shutdown_requested:
        return
    if (
        render_startup_recovery_task is None
        or render_startup_recovery_task.done()
    ):
        render_startup_recovery_task = asyncio.create_task(
            run_render_startup_recovery_with_retries(),
            name="recover-unlinked-render-services",
        )
        order_tasks.add(render_startup_recovery_task)
        render_startup_recovery_task.add_done_callback(order_tasks.discard)
        print("[RENDER RECOVERY] Scheduled bounded startup reconciliation.")


async def run_render_startup_recovery_with_retries():
    """Retry transient startup reconciliation failures without ever creating services."""
    for attempt in range(RENDER_STARTUP_RECOVERY_MAX_ATTEMPTS):
        try:
            needs_retry = await recover_unlinked_render_services()
        except asyncio.CancelledError:
            raise
        except Exception as error:
            needs_retry = True
            print(
                f"[RENDER RECOVERY] Attempt {attempt + 1} failed "
                f"({type(error).__name__}); unresolved services remain untouched."
            )

        if not needs_retry:
            return

        if attempt >= RENDER_STARTUP_RECOVERY_MAX_ATTEMPTS - 1:
            break

        delay = RENDER_STARTUP_RECOVERY_RETRY_DELAYS[attempt]
        print(
            f"[RENDER RECOVERY] Unresolved services remain; "
            f"retry {attempt + 2}/{RENDER_STARTUP_RECOVERY_MAX_ATTEMPTS} "
            f"in {delay}s."
        )
        await asyncio.sleep(delay)


async def recover_unlinked_render_services():
    """Link already-created Render services to orders after a lost Neon write."""
    if db_pool is None or not RENDER_API_KEY or not GITHUB_REPO:
        return False

    last_order_id = 0
    async with db_pool.acquire() as connection:
        rows = await connection.fetch(
            """
            SELECT
    o.order_id,
    o.payload,
    op.provider,
    op.operation_kind,
    op.state AS operation_state,
    op.provider_identity,
    op.fingerprint_version,
    op.request_fingerprint,
    op.result AS operation_result,
    reservations.reservation_count,
    reservations.token_fingerprint,
    reservations.bot_id
FROM grox_orders AS o
JOIN grox_order_operations AS op
  ON op.order_id = o.order_id
 AND op.operation_key = 'render_create:' || (o.payload->>'render_service_name')
CROSS JOIN LATERAL (
    SELECT
        COUNT(*)::integer AS reservation_count,
        MIN(token_fingerprint) AS token_fingerprint,
        MIN(bot_id) AS bot_id
    FROM grox_discord_token_reservations
    WHERE order_id = o.order_id
) AS reservations
WHERE o.status = 'INTERRUPTED'
  AND COALESCE(o.payload->>'render_service_name', '') <> ''
  AND COALESCE(o.payload->>'project_repo_path', '') <> ''
  AND COALESCE(o.payload->>'project_branch', '') <> ''
  AND op.provider = 'render'
  AND op.operation_kind = 'create_service'
  AND op.state = 'CONFIRMED'
  AND o.order_id > $1
ORDER BY o.order_id ASC
LIMIT 100
            """,
            last_order_id,
        )

    if not rows:
        return False
    checked_count = 0

    headers = {
        "Authorization": f"Bearer {RENDER_API_KEY}",
        "Accept": "application/json",
    }
    api_url = "https://api.render.com/v1"
    repo = validate_github_repo(GITHUB_REPO)
    timeout = aiohttp.ClientTimeout(total=30)
    recovered_count = 0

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

        while rows:
            batch_last_order_id = rows[-1]["order_id"]
            checked_count += len(rows)
            for row in rows:
                payload = row["payload"]
                if isinstance(payload, str):
                    try:
                        payload = json.loads(payload)
                    except json.JSONDecodeError:
                        continue

                identity = render_recovery_identity_from_order(payload)
                if identity is None:
                    continue
                if identity.get("image_ref"):
                    expected_image_prefix = (
                        f"ghcr.io/{repo.split('/', 1)[0].lower()}/grox-generated-projects@"
                    )
                    if not identity["image_ref"].startswith(expected_image_prefix):
                        continue
                expected_env_fingerprints = None
                if identity.get("image_ref"):
                    expected_env_fingerprints = render_environment_fingerprints_from_order(
                        payload,
                        expected_token_fingerprint=row["token_fingerprint"],
                    )
                    if expected_env_fingerprints is None:
                        print(
                            f"[RENDER RECOVERY] Order #{row['order_id']} has no exact "
                            "persisted environment fingerprint; left interrupted."
                        )
                        continue

                root_match = re.fullmatch(
                    rf"generated_projects/order_{row['order_id']}_([0-9a-f]{{6}})",
                    identity["root_dir"],
                )
                expected_service_name = (
                    f"grox-order-{row['order_id']}-{root_match.group(1)}"
                    if root_match is not None else None
                )
                expected_commit_sha = payload.get("project_commit_sha")
                token_fingerprint = row["token_fingerprint"]
                bot_id = row["bot_id"]
                if (
                    expected_service_name is None
                    or identity["service_name"] != expected_service_name
                    or not isinstance(expected_commit_sha, str)
                    or not re.fullmatch(r"[0-9a-f]{40}", expected_commit_sha)
                    or row["reservation_count"] != 1
                    or not isinstance(token_fingerprint, str)
                    or not re.fullmatch(r"[0-9a-f]{64}", token_fingerprint)
                    or not isinstance(bot_id, str)
                    or not re.fullmatch(r"[0-9]{17,20}", bot_id)
                ):
                    print(
                        f"[RENDER RECOVERY] Order #{row['order_id']} lacks a unique, "
                        "valid project/token identity; left interrupted."
                    )
                    continue

                expected_operation_identity = {
                    "service_name": identity["service_name"],
                    "repository": repo,
                    "branch": identity["branch"],
                    "root_dir": identity["root_dir"],
                    "project_commit_sha": expected_commit_sha,
                    "service_type": "web_service",
                    "runtime": "image" if identity.get("image_ref") else "python",
                    "plan": "free",
                    "region": "frankfurt",
                    "health_check_path": (
                        "/health" if is_bot2_project(payload.get("task", "")) else "/"
                    ),
                }
                if identity.get("image_ref"):
                    expected_operation_identity.update({
                        "image_ref": identity["image_ref"],
                        "image_digest": identity["image_digest"],
                        "registry_credential_id": identity["registry_credential_id"],
                    })
                operation_identity = row["provider_identity"]
                if isinstance(operation_identity, str):
                    try:
                        operation_identity = json.loads(operation_identity)
                    except json.JSONDecodeError:
                        operation_identity = None
                operation_result = row["operation_result"]
                if isinstance(operation_result, str):
                    try:
                        operation_result = json.loads(operation_result)
                    except json.JSONDecodeError:
                        operation_result = None
                operation_record = {
                    "provider": row["provider"],
                    "operation_kind": row["operation_kind"],
                    "state": row["operation_state"],
                    "provider_identity": operation_identity,
                    "fingerprint_version": row["fingerprint_version"],
                    "request_fingerprint": row["request_fingerprint"],
                    "result": operation_result,
                }
                if identity.get("image_ref"):
                    expected_fingerprint_payload = {
                        "identity": expected_operation_identity,
                        "environment_sha256": {
                            key: value
                            for key, value in expected_env_fingerprints.items()
                            if key != "PORT"
                        },
                        "build_command": None,
                        "start_command": "image-entrypoint: python main.py",
                    }
                    expected_request_fingerprint = "sha256:" + hashlib.sha256(
                        json.dumps(
                            expected_fingerprint_payload,
                            ensure_ascii=False,
                            sort_keys=True,
                            separators=(",", ":"),
                            allow_nan=False,
                        ).encode("utf-8")
                    ).hexdigest()
                    if (
                        row["fingerprint_version"] != "sha256-json-v1"
                        or row["request_fingerprint"] != expected_request_fingerprint
                    ):
                        print(
                            f"[RENDER RECOVERY] Order #{row['order_id']} environment "
                            "evidence does not match the durable create fingerprint; "
                            "left interrupted."
                        )
                        continue
                if not render_recovery_operation_matches(
                    operation_record,
                    expected_identity=expected_operation_identity,
                ):
                    print(
                        f"[RENDER RECOVERY] Order #{row['order_id']} has no matching "
                        "durable Render operation; left interrupted."
                    )
                    continue

                try:
                    recovered = await reconcile_render_service(
                        session,
                        api_url,
                        headers,
                        service_name=identity["service_name"],
                        owner_id=owner_id,
                        repo=repo,
                        branch=identity["branch"],
                        root_dir=identity["root_dir"],
                        image_ref=identity.get("image_ref"),
                        registry_credential_id=identity.get("registry_credential_id"),
                        expected_env_fingerprints=expected_env_fingerprints,
                        plan=identity.get("plan", "free"),
                        region=identity.get("region", "frankfurt"),
                        health_check_path=identity.get("health_check_path", "/"),
                        auto_deploy_trigger="off",
                    )
                    if recovered is None:
                        continue

                    persisted_service_id = str(payload.get("render_service_id") or "").strip()
                    recovered_service_id = str(recovered.get("id") or "").strip()
                    if not recovered_service_id:
                        raise RuntimeError("Render reconciliation returned no service ID.")
                    if (
                        row["operation_state"] == "CONFIRMED"
                        and operation_result.get("id") != recovered_service_id
                    ):
                        print(
                            f"[RENDER RECOVERY] Order #{row['order_id']} confirmed ledger "
                            "service ID differs from Render; left interrupted."
                        )
                        continue
                    if persisted_service_id and persisted_service_id != recovered_service_id:
                        print(
                            f"[RENDER RECOVERY] Order #{row['order_id']} identity mismatch; "
                            "persisted service ID was not overwritten."
                        )
                        continue

                    async with db_pool.acquire() as connection:
                        result = await connection.execute(
                            """
                            UPDATE grox_orders
                            SET status = 'DEPLOYMENT_RECOVERED',
                                payload = payload || $2::jsonb,
                                updated_at = NOW()
                            WHERE order_id = $1
                              AND status = 'INTERRUPTED'
                              AND (
                                    COALESCE(payload->>'render_service_id', '') = ''
                                    OR payload->>'render_service_id' = $3
                              )
                              AND COALESCE(payload->>'render_service_name', '') = $4
                              AND COALESCE(payload->>'project_repo_path', '') = $5
                              AND COALESCE(payload->>'project_branch', '') = $6
                              AND ($7::text IS NULL OR COALESCE(payload->>'container_image_ref', '') = $7)
                              AND ($8::text IS NULL OR COALESCE(payload->>'render_registry_credential_id', '') = $8)
                              AND ($9::jsonb IS NULL OR payload->'render_environment_fingerprints' = $9::jsonb)
                              AND ($10::text IS NULL OR COALESCE(payload->>'container_image_digest', '') = $10)
                            """,
                            row["order_id"],
                            json.dumps(render_recovery_payload_updates(
                                recovered_service_id,
                                recovered.get("url"),
                                service_name=identity["service_name"],
                            )),
                            persisted_service_id,
                            identity["service_name"],
                            identity["root_dir"],
                            identity["branch"],
                            identity.get("image_ref"),
                            identity.get("registry_credential_id"),
                            (
                                json.dumps(payload.get("render_environment_fingerprints"))
                                if identity.get("image_ref") else None
                            ),
                            identity.get("image_digest"),
                        )
                    if result.endswith(" 1"):
                        recovered_count += 1
                        print(
                            f"[RENDER RECOVERY] Linked existing service to order #{row['order_id']}."
                        )
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    print(
                        f"[RENDER RECOVERY] Order #{row['order_id']} unresolved "
                        f"({type(error).__name__}); no service was created."
                    )

            last_order_id = batch_last_order_id
            async with db_pool.acquire() as connection:
                rows = await connection.fetch(
                    """
                    SELECT
    o.order_id,
    o.payload,
    op.provider,
    op.operation_kind,
    op.state AS operation_state,
    op.provider_identity,
    op.fingerprint_version,
    op.request_fingerprint,
    op.result AS operation_result,
    reservations.reservation_count,
    reservations.token_fingerprint,
    reservations.bot_id
FROM grox_orders AS o
JOIN grox_order_operations AS op
  ON op.order_id = o.order_id
 AND op.operation_key = 'render_create:' || (o.payload->>'render_service_name')
CROSS JOIN LATERAL (
    SELECT
        COUNT(*)::integer AS reservation_count,
        MIN(token_fingerprint) AS token_fingerprint,
        MIN(bot_id) AS bot_id
    FROM grox_discord_token_reservations
    WHERE order_id = o.order_id
) AS reservations
WHERE o.status = 'INTERRUPTED'
  AND COALESCE(o.payload->>'render_service_name', '') <> ''
  AND COALESCE(o.payload->>'project_repo_path', '') <> ''
  AND COALESCE(o.payload->>'project_branch', '') <> ''
  AND op.provider = 'render'
  AND op.operation_kind = 'create_service'
  AND op.state = 'CONFIRMED'
  AND o.order_id > $1
ORDER BY o.order_id ASC
LIMIT 100
                    """,
                    last_order_id,
                )

    print(
        f"[RENDER RECOVERY] Checked {checked_count} unlinked order(s); "
        f"recovered {recovered_count}."
    )
    # A missing service can be temporary immediately after an ambiguous POST.
    # Retry only reconciliation (read-only); never issue another create request.
    return recovered_count < checked_count


RECOVERED_ORDER_VERIFY_MAX_ATTEMPTS = 3
RECOVERED_ORDER_VERIFY_RETRY_DELAYS = (60, 300)


async def verify_recovered_render_orders():
    """Verify recovered Render deployments after Grox reconnects to Discord.

    Return True when rows may need another bounded pass, False when the
    queue is empty or Discord/database readiness is unavailable.
    """
    if db_pool is None or not discord_ready:
        return False

    async with recovered_order_verification_lock:
        try:
            async with db_pool.acquire() as connection:
                rows = await connection.fetch(
                    """
                    SELECT o.order_id, o.payload, r.bot_id
                    FROM grox_orders AS o
                    LEFT JOIN grox_discord_token_reservations AS r
                      ON r.order_id = o.order_id
                    WHERE o.status = 'DEPLOYMENT_RECOVERED'
                      AND o.order_id > $1
                    ORDER BY o.order_id ASC
                    LIMIT 100
                    """,
                    0,
                )
        except asyncio.CancelledError:
            raise
        except Exception as error:
            print(
                "[RENDER RECOVERY VERIFY] Could not load recovered orders "
                f"({type(error).__name__})."
            )
            return True

        last_order_id = 0
        checked_count = 0
        while rows:
            checked_count += len(rows)
            last_order_id = rows[-1]["order_id"]
            for row in rows:
                order_id = row["order_id"]
                try:
                    payload = row["payload"]
                    if isinstance(payload, str):
                        payload = json.loads(payload)
                    if not isinstance(payload, dict):
                        raise ValueError("Recovered order payload is not an object.")

                    bot_id = row["bot_id"]
                    if not isinstance(bot_id, str) or not bot_id.isdigit():
                        print(
                            f"[RENDER RECOVERY VERIFY] Order #{order_id} has no "
                            "valid reserved Discord application ID; left incomplete."
                        )
                        continue

                    allowed_fields = set(Order.__dataclass_fields__)
                    order_data = {
                        key: value for key, value in payload.items()
                        if key in allowed_fields
                    }
                    required_fields = {
                        "order_id", "discord_message_id", "client_id", "client_name"
                    }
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
                        or not render_service_url_matches_name(
                            service_url, order_data.get("render_service_name")
                        )
                    ):
                        print(
                            f"[RENDER RECOVERY VERIFY] Order #{order_id} is missing "
                            "thread or Render identity data; left incomplete."
                        )
                        continue

                    expected_image_ref = order_data.get("container_image_ref")
                    expected_image_digest = order_data.get("container_image_digest")
                    if expected_image_ref is not None or expected_image_digest is not None:
                        if (
                            not isinstance(expected_image_ref, str)
                            or not isinstance(expected_image_digest, str)
                            or not re.fullmatch(r"sha256:[0-9a-f]{64}", expected_image_digest)
                            or not expected_image_ref.endswith("@" + expected_image_digest)
                        ):
                            print(
                                f"[RENDER RECOVERY VERIFY] Order #{order_id} has invalid "
                                "immutable image evidence; left incomplete."
                            )
                            continue
                        readiness_evidence = {
                            "expected_image_ref": expected_image_ref,
                            "expected_image_digest": expected_image_digest,
                        }
                    else:
                        expected_commit_sha = order_data.get("project_commit_sha")
                        if (
                            not isinstance(expected_commit_sha, str)
                            or not re.fullmatch(r"[0-9a-f]{40}", expected_commit_sha)
                        ):
                            print(
                                f"[RENDER RECOVERY VERIFY] Order #{order_id} has no valid "
                                "published Git commit SHA; left incomplete."
                            )
                            continue
                        readiness_evidence = {
                            "expected_commit_sha": expected_commit_sha,
                        }

                    order = Order(**order_data)
                    try:
                        thread = await bot.fetch_channel(int(thread_id))
                    except (discord.NotFound, discord.Forbidden) as error:
                        print(
                            f"[RENDER RECOVERY VERIFY] Order #{order_id} Discord "
                            f"thread unavailable ({type(error).__name__}); left incomplete."
                        )
                        continue

                    if not isinstance(thread, discord.Thread):
                        print(
                            f"[RENDER RECOVERY VERIFY] Order #{order_id} channel "
                            "is not a Discord thread; left incomplete."
                        )
                        continue

                    ready = await wait_for_generated_service_ready(
                        service_url,
                        thread,
                        service_id=service_id,
                        require_discord_ready=True,
                        health_path="/health" if is_bot2_project(order.task) else "/",
                        expected_bot_id=bot_id,
                        **readiness_evidence,
                    )
                    if not ready:
                        print(
                            f"[RENDER RECOVERY VERIFY] Order #{order_id} readiness "
                            "not confirmed; left incomplete."
                        )
                        continue

                    # A process-local asyncio lock is insufficient when two
                    # Grox instances share PostgreSQL. A session advisory lock
                    # serializes finalization without holding a DB transaction open
                    # during the external Discord request.
                    async with db_pool.acquire() as connection:
                        claimed = await connection.fetchval(
                            """
                            SELECT pg_try_advisory_lock(
                                hashtextextended(
                                    'grox-recovered-order:' || $1::text, 0
                                )
                            )
                            """,
                            order_id,
                        )
                        if not claimed:
                            print(
                                f"[RENDER RECOVERY VERIFY] Order #{order_id} "
                                "is being finalized by another Grox instance."
                            )
                            continue

                        try:
                            current_status = await connection.fetchval(
                                "SELECT status FROM grox_orders WHERE order_id = $1",
                                order_id,
                            )
                            if current_status != "DEPLOYMENT_RECOVERED":
                                print(
                                    f"[RENDER RECOVERY VERIFY] Order #{order_id} "
                                    "already changed; notification skipped."
                                )
                                continue

                            # Move the recovery-only state back through the normal
                            # lease lifecycle. All completion notices must use the same
                            # durable provider-operation ledger as the normal order path.
                            lease_context = await OrderLeaseContext.claim_resumable(
                                db_pool,
                                order_id=order_id,
                                owner_id=uuid.uuid4(),
                                expected_status="DEPLOYMENT_RECOVERED",
                            )
                            if lease_context is None:
                                print(
                                    f"[RENDER RECOVERY VERIFY] Order #{order_id} "
                                    "was claimed by another worker; left incomplete."
                                )
                                continue

                            worker_task = asyncio.current_task()
                            if worker_task is None:
                                raise RuntimeError("recovery worker task is unavailable")
                            lease_context.start_heartbeat(worker_task)
                            lease_writer = OrderLeaseWriter(lease_context)
                            try:
                                order.status = "IN_PROGRESS"
                                await lease_writer.save(order)

                                async def submit_completion_notice(content: str, nonce: str):
                                    return await send_discord_message_once(
                                        thread,
                                        content,
                                        nonce,
                                    )

                                await send_order_completion_notice(
                                    lease_writer,
                                    order_id=order.order_id,
                                    channel=thread,
                                    bot_user_id=bot.user.id,
                                    content=completed_message(order),
                                    send_once=submit_completion_notice,
                                    definitive_no_effect=discord_notification_definitive_no_effect,
                                    history_limit=None,
                                    reconcile_planned=True,
                                )

                                order.status = "COMPLETED"
                                await lease_writer.save(order)
                                print(
                                    f"[RENDER RECOVERY VERIFY] Order #{order_id} completed "
                                    "after fenced Discord notice confirmation and Render verification."
                                )
                            except OrderLeaseFinalizationPreparationFailed as error:
                                print(
                                    f"[ORDER FINALIZATION PREPARATION FAILED] order_id={getattr(locals().get('order'), 'order_id', locals().get('order_id', 'unknown'))}; "
                                    f"{type(error).__name__}; terminal CAS was not attempted; no retry or contradictory notification."
                                )
                            except OrderLeaseFinalizationUncertain as error:
                                # The completion notice may already be visible and
                                # the terminal CAS may have committed. Do not send a
                                # contradictory notice or retry through this lease.
                                print(
                                    f"[RENDER RECOVERY VERIFY] Order #{order_id} "
                                    "terminal persistence outcome is uncertain; "
                                    "left for lease-based reconciliation "
                                    f"({type(error).__name__})."
                                )
                            except ProviderOperationRejectedNoEffect as error:
                                # The Discord provider proved that this notice had no
                                # effect. The ledger forbids replaying this operation,
                                # so this recovery-only order must become terminal ERROR,
                                # not remain INTERRUPTED with an unretryable operation.
                                if lease_writer.terminal_status is None:
                                    order.status = "ERROR"
                                    order.error_type = order.error_type or type(error).__name__
                                    order.error_stage = "discord_completion_notice"
                                    await lease_writer.save(order)
                                print(
                                    f"[RENDER RECOVERY VERIFY] Order #{order_id} "
                                    "completion notice was definitively rejected; "
                                    "marked terminal ERROR without retry."
                                )
                            except Exception as error:
                                if lease_writer.terminal_status is None:
                                    order.status = "INTERRUPTED"
                                    order.error_type = order.error_type or type(error).__name__
                                    order.error_stage = order.error_stage or "discord_completion_notice"
                                    try:
                                        await lease_writer.save(order)
                                    except Exception as persist_error:
                                        print(
                                            f"[RENDER RECOVERY VERIFY] Order #{order_id} "
                                            "could not persist its interrupted state "
                                            f"({type(persist_error).__name__})."
                                        )
                                raise
                            finally:
                                if lease_writer.terminal_status is None:
                                    try:
                                        await lease_context.stop_heartbeat()
                                    except Exception as heartbeat_error:
                                        print(
                                            f"[RENDER RECOVERY VERIFY] Order #{order_id} "
                                            "heartbeat shutdown failed "
                                            f"({type(heartbeat_error).__name__})."
                                        )

                        finally:
                            await connection.execute(
                                """
                                SELECT pg_advisory_unlock(
                                    hashtextextended(
                                        'grox-recovered-order:' || $1::text, 0
                                    )
                                )
                                """,
                                order_id,
                            )

                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    print(
                        f"[RENDER RECOVERY VERIFY] Order #{order_id} failed safely "
                        f"({type(error).__name__}); left incomplete."
                    )


            try:
                async with db_pool.acquire() as connection:
                    rows = await connection.fetch(
                        """
                        SELECT o.order_id, o.payload, r.bot_id
                        FROM grox_orders AS o
                        LEFT JOIN grox_discord_token_reservations AS r
                          ON r.order_id = o.order_id
                        WHERE o.status = 'DEPLOYMENT_RECOVERED'
                          AND o.order_id > $1
                        ORDER BY o.order_id ASC
                        LIMIT 100
                        """,
                        last_order_id,
                    )
            except asyncio.CancelledError:
                raise
            except Exception as error:
                print(
                    "[RENDER RECOVERY VERIFY] Could not load next recovered-order page "
                    f"({type(error).__name__})."
                )
                return True

        # Every currently pending order was examined, even if an earlier
        # order remains unresolved. A later bounded pass can retry leftovers.
        return checked_count > 0


async def run_recovered_order_verification_with_retries():
    """Retry pending recovery checks a small, bounded number of times."""
    for attempt in range(RECOVERED_ORDER_VERIFY_MAX_ATTEMPTS):
        if not discord_ready or db_pool is None:
            return
        needs_retry = await verify_recovered_render_orders()
        if not needs_retry:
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


def schedule_recovered_order_verification():
    """Schedule a single recovery pass whenever Discord becomes ready or resumes."""
    global recovered_order_verification_task
    if shutdown_requested or not discord_ready or db_pool is None:
        return
    if (
        recovered_order_verification_task is None
        or recovered_order_verification_task.done()
    ):
        recovered_order_verification_task = asyncio.create_task(
            run_recovered_order_verification_with_retries(),
            name="verify-recovered-render-orders",
        )
        order_tasks.add(recovered_order_verification_task)
        recovered_order_verification_task.add_done_callback(order_tasks.discard)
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


async def cleanup_runtime_resources(bot_close_task, health_runner):
    """Drain workers and detached DB renewals before closing shared resources."""
    order_drain_complete = False
    try:
        await cancel_order_tasks()
        order_drain_complete = True
    finally:
        try:
            if bot_close_task is not None:
                await asyncio.gather(bot_close_task, return_exceptions=True)
            if not bot.is_closed():
                await bot.close()
        finally:
            try:
                await health_runner.cleanup()
            finally:
                # A cancelled/failed worker drain is never permission to close
                # Neon underneath a cancellation-resistant worker. Even after
                # workers exit, a detached heartbeat renewal may still be using
                # the pool; give it a bounded grace period and fail closed.
                if order_drain_complete:
                    try:
                        renewals_drained = await wait_for_detached_renewals(
                            timeout_seconds=5.0
                        )
                    except Exception as error:
                        renewals_drained = False
                        print(
                            f"[SHUTDOWN] Could not verify detached DB renewals: "
                            f"{type(error).__name__}; database pool left open."
                        )
                    if renewals_drained:
                        await close_database()
                    else:
                        print(
                            "[SHUTDOWN] Order drain or detached DB renewal barrier "
                            "not satisfied; database pool left open for process termination."
                        )
                else:
                    print(
                        "[SHUTDOWN] Order task drain incomplete; database pool "
                        "left open for process termination."
                    )


async def reserve_generated_discord_token(
    order_id: int,
    token: str,
    bot_id: str,
    order_writer: OrderLeaseWriter,
) -> tuple[bool, str]:
    """Reserve both token fingerprint and Discord identity under the active order lease."""
    if isinstance(order_id, bool) or not isinstance(order_id, int) or order_id <= 0:
        raise ValueError("order_id must be a positive integer")
    if not isinstance(token, str) or len(token) < 30:
        raise RuntimeError("Токен нового Discord-бота відсутній або має неправильний формат.")
    if not isinstance(bot_id, str) or not bot_id.isdigit() or not 17 <= len(bot_id) <= 20:
        raise RuntimeError("Discord application ID відсутній або має неправильний формат.")
    if order_writer is None:
        raise RuntimeError("A fenced order writer is required for token reservation.")

    fingerprint = hashlib.sha256(token.encode("utf-8")).hexdigest()
    reserved = await order_writer.reserve_pre_render_token_reservation(
        order_id=order_id,
        token_fingerprint=fingerprint,
        bot_id=bot_id,
    )
    return reserved, fingerprint


async def get_generated_discord_token_reservation(order_id: int) -> tuple[str, str] | None:
    """Read the non-secret token fingerprint and Discord bot ID for recovery."""
    if db_pool is None:
        raise RuntimeError("Grox database is not initialized.")
    async with db_pool.acquire() as connection:
        rows = await connection.fetch(
            """
            SELECT token_fingerprint, bot_id
            FROM grox_discord_token_reservations
            WHERE order_id = $1
            ORDER BY reserved_at ASC, token_fingerprint ASC
            """,
            order_id,
        )
    if not rows:
        return None
    if len(rows) != 1:
        raise RuntimeError("Order has multiple Discord token reservations; recovery is ambiguous.")
    fingerprint = rows[0]["token_fingerprint"]
    bot_id = rows[0]["bot_id"]
    if (
        not isinstance(fingerprint, str)
        or not re.fullmatch(r"[0-9a-f]{64}", fingerprint)
        or not isinstance(bot_id, str)
        or not re.fullmatch(r"[0-9]{17,20}", bot_id)
    ):
        raise RuntimeError("Stored Discord token reservation is malformed.")
    return fingerprint, bot_id


async def release_orphaned_generated_discord_tokens() -> int:
    """Refuse automatic cleanup until worker ownership can be proven.

    Startup can mark a still-running legacy worker's order INTERRUPTED before
    that worker has persisted its deterministic Render service name. Status
    and missing Render identity therefore do not prove that the reservation
    is orphaned. Retaining a stale reservation costs availability; deleting a
    live reservation can allow the same Discord bot identity to be reused by
    another order. Fail closed until cleanup is fenced by worker ownership and
    provider-outcome evidence.
    """
    if db_pool is None:
        raise RuntimeError("Grox database is not initialized.")

    raise RuntimeError(
        "Automatic token reservation cleanup is disabled until worker "
        "ownership and provider outcome are fenced; reservations were retained."
    )


async def release_generated_discord_token(
    order_id: int, token: str, order_writer: OrderLeaseWriter
) -> bool:
    """Release a pre-Render token reservation under the active order fence."""
    if isinstance(order_id, bool) or not isinstance(order_id, int) or order_id <= 0:
        raise ValueError("order_id must be a positive integer")
    if not isinstance(token, str) or len(token) < 30:
        raise RuntimeError("Discord token cannot be normalized for reservation release.")
    if order_writer is None:
        raise RuntimeError("A fenced order writer is required for token reservation release.")

    fingerprint = hashlib.sha256(token.encode("utf-8")).hexdigest()
    return await order_writer.release_pre_render_token_reservation(
        order_id=order_id,
        token_fingerprint=fingerprint,
    )


async def save_order(order: Order):
    """Persist a complete order snapshot without retrying ambiguous SQL outcomes."""
    if db_pool is None:
        raise RuntimeError("Grox database is not initialized.")

    payload = json.dumps(asdict(order), ensure_ascii=False)
    last_error = None
    for attempt in range(1, 4):
        try:
            connection = await db_pool.acquire()
        except asyncio.CancelledError:
            raise
        except Exception as error:
            # Retrying is safe only before a connection is obtained: no SQL
            # has been submitted, so the database cannot have committed this
            # snapshot. Once execute() starts, any failure may have an
            # ambiguous commit outcome and must never trigger a blind replay.
            last_error = error
            if attempt >= 3:
                break
            delay = attempt * 2
            print(
                f"[DATABASE] Order connection attempt {attempt}/3 failed "
                f"({type(error).__name__}); retrying in {delay}s."
            )
            await asyncio.sleep(delay)
            continue

        try:
            return await persist_legacy_order_snapshot(
                connection,
                order_id=order.order_id,
                discord_message_id=order.discord_message_id,
                client_id=order.client_id,
                status=order.status,
                payload=payload,
            )
        finally:
            await db_pool.release(connection)

    raise RuntimeError(
        f"Не вдалося отримати з'єднання для збереження замовлення після 3 спроб: "
        f"{type(last_error).__name__}"
    )


# ============================================================
# ORDER HELPERS
# ============================================================

async def create_order(message: discord.Message):
    owner_id = uuid.uuid4()
    async with db_pool.acquire() as connection:
        async with connection.transaction():
            # Sequence allocation, INSERT, and first lease claim share one
            # transaction. Startup recovery cannot observe a committed
            # WAITING_TZ row before its first worker owns the lease.
            order_id = await allocate_order_id(connection)
            order = Order(
                order_id=order_id,
                discord_message_id=message.id,
                source_channel_id=message.channel.id,
                client_id=message.author.id,
                client_name=message.author.name,
                gemini_request_budget_remaining=MAX_GEMINI_REQUESTS_PER_PROJECT,
            )
            payload = json.dumps(asdict(order), ensure_ascii=False)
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

            lease_context = await OrderLeaseContext.claim_in_transaction(
                db_pool,
                connection,
                order_id=order.order_id,
                owner_id=owner_id,
            )
            if lease_context is None:
                raise RuntimeError(
                    f"New order #{order.order_id} could not acquire its initial lease."
                )

    print(
        f"[ORDER CREATED] #{order.order_id} "
        f"client={order.client_id} "
        f"message={message.id}"
    )

    return order, lease_context


def get_order_thread(order: Order):
    if not order.thread_id:
        return None

    channel = bot.get_channel(order.thread_id)

    if isinstance(channel, discord.Thread):
        return channel

    return None


class DiscordRetryAfterUnrepresentable(RuntimeError):
    """A definitive Discord rate limit cannot be retried without shortening its delay."""


def mark_order_interrupted_for_discord_retry(order, error, current_stage: str) -> bool:
    """Record a safe terminal or resumable outcome after an unrepresentable Discord rate limit."""
    if order is None or getattr(order, "status", None) in {
        "COMPLETED", "ERROR", "EXPIRED", "CANCELLED",
        "QA_FAILED", "UNSUPPORTED", "INTERRUPTED",
    }:
        return False
    # If thread creation was definitively rejected, the fallback notice may
    # itself be rate-limited, but there is no thread for /resume-order to enter.
    if current_stage == "create_thread" and not getattr(order, "thread_id", 0):
        order.status = "ERROR"
        if not getattr(order, "error_type", None):
            order.error_type = type(error).__name__
        if not getattr(order, "error_stage", None):
            order.error_stage = current_stage
        return False
    order.status = "INTERRUPTED"
    if not getattr(order, "error_type", None):
        order.error_type = type(error).__name__
    if not getattr(order, "error_stage", None):
        order.error_stage = current_stage
    return True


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
            try:
                delay, reason = discord_retry_delay(error, attempt)
            except ValueError as parse_error:
                # HTTP 429 proves this message was rejected. Do not retry early,
                # silently pretend it was sent, or terminalize the whole order.
                raise DiscordRetryAfterUnrepresentable(
                    "Discord rate-limited a message and supplied an unrepresentable Retry-After value."
                ) from parse_error
            print(
                f"[DISCORD SEND RETRY] {reason}; "
                f"retrying in {delay}s (attempt {attempt}/{max_attempts - 1})."
            )
            await sleep_in_chunks(delay)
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


async def send_discord_message_once(channel, content: str, nonce: str) -> dict:
    return await discord_rest_send_once(
        bot.http,
        Route,
        channel,
        content,
        nonce,
    )

def discord_notification_definitive_no_effect(error: Exception) -> bool:
    if isinstance(error, (discord.Forbidden, discord.NotFound)):
        return True
    if isinstance(error, discord.HTTPException):
        return error.status in {400, 401, 403, 404, 429}
    return False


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
    system_prompt: str | None = None,
):
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("Порожній запит до Groq.")
    if system_prompt is not None and (
        not isinstance(system_prompt, str) or not system_prompt.strip()
    ):
        raise ValueError("Системна інструкція Groq має бути непорожнім текстом.")

    last_error = None
    total_attempts = max(1, GROQ_RETRIES + 1)

    # Leave headroom for estimation error and concurrent requests using the
    # same organization-level TPM quota.
    estimated_input_tokens = estimate_groq_prompt_tokens(
        (system_prompt + "\n" + prompt) if system_prompt is not None else prompt
    )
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
        "messages": build_groq_messages(prompt, system_prompt),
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
                        retry_delay_hint = groq_retry_delay_hint(
                            response.status, response.headers, error_message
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
            base_delay = min(60, (2 ** (attempt - 1)) + random.uniform(0.5, 2.0))
            delay = compute_groq_retry_delay(
                base_delay,
                retry_delay_hint=retry_delay_hint,
                error_message=str(error),
                jitter=random.uniform(0.25, 0.75),
            )
            print(f"[GROQ] Тимчасова помилка. Повтор через {delay:.1f}s...")
            # Honor the complete provider delay; long waits remain cancellable
            # and are split into bounded chunks instead of being capped early.
            await sleep_in_chunks(delay)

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
    system_prompt: str | None = None,
):
    """Serialize requests and retries against the shared organization TPM quota."""
    async with GROQ_REQUEST_LOCK:
        return await _groq_request_unlocked(
            prompt,
            max_output_tokens,
            return_metadata=return_metadata,
            system_prompt=system_prompt,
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
    first_message: str,
    order_writer: OrderLeaseWriter,
):
    # The snapshot is the authoritative cursor and transition state. Legacy
    # orders without it cannot safely resume a clarification conversation.
    if order.intake_state is None:
        raise DiscordIntakeRecoveryUnresolved(
            "legacy_order_has_no_durable_intake_snapshot"
        )
    state = validate_intake_state(order.intake_state)
    if state["phase"] not in {
        "AWAITING_INITIAL", "PROCESSING", "QUESTION_PENDING",
        "AWAITING_ANSWER", "READY"
    }:
        raise DiscordIntakeRecoveryUnresolved("intake_snapshot_not_ready_for_discovery")

    conversation = (order.task or "").strip()
    if state["phase"] == "AWAITING_INITIAL":
        lookup = await wait_for_next_client_message(
            bot,
            thread,
            expected_thread_id=thread.id,
            expected_parent_channel_id=order.source_channel_id,
            client_id=order.client_id,
            after_message_id=state["last_seen_message_id"],
            timeout=CLIENT_TIMEOUT,
        )
        if lookup.status == "unresolved":
            raise DiscordIntakeRecoveryUnresolved(lookup.reason)
        if lookup.status == "timeout":
            order.status = "EXPIRED"
            await order_writer.save(order)
            await retry_discord_request(
                thread.send,
                "⏰ Час очікування першого ТЗ минув. "
                "Якщо захочете продовжити — створіть нове замовлення.",
            )
            return None
        if lookup.status != "found" or lookup.message is None:
            raise DiscordIntakeRecoveryUnresolved("initial_client_message_not_found")
        initial_content = getattr(lookup.message, "content", None)
        if not isinstance(initial_content, str) or not initial_content.strip():
            order.status = "ERROR"
            order.error_type = "EmptyTask"
            order.error_stage = "validate_initial_task"
            await order_writer.save(order)
            await retry_discord_request(thread.send, "❌ ТЗ не може бути порожнім.")
            return None
        initial_content = initial_content.strip()
        if len(initial_content) > MAX_TASK_LENGTH:
            order.status = "ERROR"
            order.error_type = "InitialTaskTooLong"
            order.error_stage = "validate_initial_task"
            await order_writer.save(order)
            await retry_discord_request(
                thread.send,
                f"❌ ТЗ занадто велике. Максимум: {MAX_TASK_LENGTH} символів.",
            )
            return None
        state, intake_result = record_client_message(
            state,
            message_id=lookup.message.id,
            content=initial_content,
            max_length=MAX_TASK_LENGTH,
        )
        if intake_result != "accepted":
            raise DiscordIntakeRecoveryUnresolved("initial_client_message_was_not_newly_accepted")
        order.intake_state = state
        conversation = f"Клієнт: {initial_content}"
        order.task = conversation
        await order_writer.save(order)
    elif not conversation:
        conversation = f"Клієнт: {first_message.strip()}"
        order.task = conversation
        await order_writer.save(order)

    def without_last_client_answer(value: str, answer: str) -> str | None:
        # Older persisted transcripts contain literal backslash-n separators;
        # newer/fixture transcripts may contain actual newline characters.
        suffixes = (
            f"\n\nКлієнт: {answer}",
            f"\\n\\nКлієнт: {answer}",
        )
        for suffix in suffixes:
            if value.endswith(suffix):
                return value[:-len(suffix)].rstrip()
        return None

    # A process can stop after the accepted answer snapshot is saved but
    # before its owner control command is applied. Reconcile that exact last
    # answer before asking the model to interpret the transcript again.
    if state["phase"] == "PROCESSING" and len(state["conversation"]) > 1:
        last_answer = state["conversation"][-1]["content"]
        pending_action = requirement_control_action(last_answer)
        if pending_action is not None:
            transcript_without_command = without_last_client_answer(
                conversation, last_answer
            )
            if pending_action == "unknown":
                if transcript_without_command is not None:
                    # Idempotently finish a previous recovery that persisted
                    # the filtered transcript but stopped before its notice.
                    conversation = transcript_without_command
                    order.task = conversation
                    await order_writer.save(order)
                    await retry_discord_request(
                        thread.send,
                        "⚙️ Це схоже на команду, а не на відповідь. "
                        "Доступні команди: !cancel — зупинити замовлення; "
                        "!skip — продовжити без наступних уточнень.",
                    )
                elif last_answer in conversation:
                    raise DiscordIntakeRecoveryUnresolved(
                        "saved_control_command_not_at_conversation_tail"
                    )
                # If the suffix is already absent, the filtering save
                # succeeded before a prior process stopped; do not repeat it.
            else:
                if transcript_without_command is None:
                    raise DiscordIntakeRecoveryUnresolved(
                        "saved_control_command_not_at_conversation_tail"
                    )
                if pending_action == "cancel":
                    order.task = transcript_without_command
                    order.status = "CANCELLED"
                    await order_writer.save(order)
                    await retry_discord_request(
                        thread.send,
                        "🛑 **Уточнення зупинено.** Замовлення скасовано.",
                    )
                    return None
                if pending_action == "skip":
                    compacted = await compact_final_requirements(
                        transcript_without_command,
                        transcript_without_command,
                        bot2=is_bot2_project(transcript_without_command),
                    )
                    order.intake_state = mark_intake_ready(
                        state,
                        final_task=compacted,
                    )
                    await order_writer.save(order)
                    return compacted

    async def persist_answer(message):
        nonlocal state, conversation
        answer = message.content.strip()
        if not answer:
            raise DiscordIntakeRecoveryUnresolved("empty_client_message_cannot_advance_intake")
        if len(answer) > MAX_TASK_LENGTH:
            raise DiscordIntakeRecoveryUnresolved("client_message_exceeds_intake_limit")
        updated_state, result = record_client_message(
            state,
            message_id=message.id,
            content=answer,
            max_length=MAX_TASK_LENGTH,
        )
        if result == "duplicate":
            state = updated_state
            order.intake_state = state
            return answer
        if result != "accepted":
            raise DiscordIntakeRecoveryUnresolved("client_message_was_not_accepted")
        updated_conversation = (
            conversation
            + f"\\n\\nGrox: {state.get('pending_question') or ''}"
            + f"\\n\\nКлієнт: {answer}"
        )
        if len(updated_conversation) > MAX_TASK_LENGTH:
            raise DiscordIntakeRecoveryUnresolved("conversation_exceeds_intake_limit")
        state = updated_state
        conversation = updated_conversation
        order.intake_state = state
        order.task = conversation
        await order_writer.save(order)
        return answer

    async def send_question_once(question: str, question_key: str):
        content = (
            f"🤖 **Уточнення {state['round']}/{MAX_REQUIREMENT_ROUNDS}:**\\n\\n"
            f"{question}"
        )
        if len(content) > 1900:
            raise DiscordIntakeRecoveryUnresolved("clarification_question_exceeds_discord_limit")
        nonce = question_key[:25]
        content_sha256 = hashlib.sha256(content.encode("utf-8")).hexdigest()
        identity = {
            "order_id": order.order_id,
            "thread_id": thread.id,
            "client_id": order.client_id,
            "question_key": question_key,
            "content_sha256": content_sha256,
            "nonce": nonce,
        }
        fingerprint = "sha256:" + hashlib.sha256(
            json.dumps(
                identity,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            ).encode("utf-8")
        ).hexdigest()

        async def submit():
            return await discord_rest_send_once(
                bot.http, Route, thread, content, nonce
            )

        async def reconcile():
            async for existing in thread.history(limit=None, oldest_first=True):
                author = getattr(existing, "author", None)
                if (
                    getattr(author, "id", None) == bot.user.id
                    and getattr(existing, "content", None) == content
                    and getattr(existing, "channel", None) is not None
                    and getattr(existing.channel, "id", None) == thread.id
                ):
                    message_id = getattr(existing, "id", None)
                    if isinstance(message_id, int) and not isinstance(message_id, bool) and message_id > 0:
                        return {"message_id": str(message_id), "channel_id": str(thread.id)}
            return None

        evidence = await execute_fenced_provider_operation(
            order_writer,
            order_id=order.order_id,
            operation_key=f"discord_intake_question:{thread.id}:{question_key}",
            provider="discord",
            operation_kind="send_intake_question",
            provider_identity=identity,
            fingerprint_version="sha256-json-v1",
            request_fingerprint=fingerprint,
            submit=submit,
            reconcile=reconcile,
            definitive_no_effect=discord_notification_definitive_no_effect,
        )
        message_id = evidence.get("message_id") if isinstance(evidence, dict) else None
        if not isinstance(message_id, str) or not message_id.isdigit():
            raise DiscordIntakeRecoveryUnresolved("question_send_has_no_exact_message_id")
        return int(message_id)

    while True:
        if state["phase"] == "READY":
            return state["final_task"]

        if state["phase"] == "QUESTION_PENDING":
            question = state["pending_question"]
            question_key = state["pending_question_key"]
            question_message_id = await send_question_once(question, question_key)
            state = confirm_question_sent(
                state,
                question_key=question_key,
                message_id=question_message_id,
            )
            order.intake_state = state
            await order_writer.save(order)

        if state["phase"] == "AWAITING_ANSWER":
            lookup = await wait_for_next_client_message(
                bot,
                thread,
                expected_thread_id=thread.id,
                expected_parent_channel_id=order.source_channel_id,
                client_id=order.client_id,
                after_message_id=max(
                    state["last_seen_message_id"],
                    state["pending_question_message_id"],
                ),
                timeout=CLIENT_TIMEOUT,
            )
            if lookup.status == "unresolved":
                raise DiscordIntakeRecoveryUnresolved(lookup.reason)
            if lookup.status == "timeout":
                order.status = "EXPIRED"
                await order_writer.save(order)
                await retry_discord_request(
                    thread.send,
                    "⏰ Час очікування відповіді минув.\\n\\n"
                    "Замовлення позначено як прострочене. Якщо захочете продовжити — створіть нове.",
                )
                return None
            if lookup.status != "found" or lookup.message is None:
                raise DiscordIntakeRecoveryUnresolved("client_answer_not_found")
            raw_answer = getattr(lookup.message, "content", None)
            if (
                not isinstance(raw_answer, str)
                or not raw_answer.strip()
                or len(raw_answer.strip()) > MAX_TASK_LENGTH
            ):
                state = advance_intake_seen_cursor(
                    state,
                    message_id=lookup.message.id,
                )
                order.intake_state = state
                await order_writer.save(order)
                await retry_discord_request(
                    thread.send,
                    "⚠️ Повідомлення порожнє або перевищує допустимий розмір. "
                    f"Надішліть відповідь до {MAX_TASK_LENGTH} символів.",
                )
                continue
            answer = await persist_answer(lookup.message)
            control_action = requirement_control_action(answer)
            if control_action == "cancel":
                order.status = "CANCELLED"
                await order_writer.save(order)
                await retry_discord_request(
                    thread.send,
                    "🛑 **Уточнення зупинено.** Замовлення скасовано.",
                )
                return None
            if control_action == "skip":
                compacted = await compact_final_requirements(
                    conversation,
                    conversation,
                    bot2=is_bot2_project(conversation),
                )
                order.intake_state = mark_intake_ready(
                    state,
                    final_task=compacted,
                )
                await order_writer.save(order)
                return compacted
            if control_action == "unknown":
                transcript_without_command = without_last_client_answer(
                    conversation, answer
                )
                if transcript_without_command is None:
                    raise DiscordIntakeRecoveryUnresolved(
                        "control_command_not_at_conversation_tail"
                    )
                conversation = transcript_without_command
                order.task = conversation
                await order_writer.save(order)
                await retry_discord_request(
                    thread.send,
                    "⚙️ Це схоже на команду, а не на відповідь. "
                    "Доступні команди: !cancel — зупинити замовлення; "
                    "!skip — продовжити без наступних уточнень.",
                )
                continue
            await retry_discord_request(thread.send, "✅ **Зрозумів.**")

        analysis = await analyze_requirements(conversation)
        if analysis["ready"] and analysis["final_tz"]:
            compacted = await compact_final_requirements(
                conversation,
                analysis["final_tz"],
                bot2=is_bot2_project(conversation),
            )
            order.intake_state = mark_intake_ready(
                state,
                final_task=compacted,
            )
            await order_writer.save(order)
            return compacted

        if state["round"] >= MAX_REQUIREMENT_ROUNDS:
            break

        question = analysis["question"] or (
            "Що саме має робити цей проєкт і який результат ви хочете отримати?"
        )
        state, question_key = prepare_question(state, question)
        order.intake_state = state
        await order_writer.save(order)

    final_analysis = analysis
    if final_analysis["ready"] and final_analysis["final_tz"]:
        compacted = await compact_final_requirements(
            conversation,
            final_analysis["final_tz"],
            bot2=is_bot2_project(conversation),
        )
        order.intake_state = mark_intake_ready(
            state,
            final_task=compacted,
        )
        await order_writer.save(order)
        return compacted

    await retry_discord_request(
        thread.send,
        "⚠️ Не вдалося сформувати достатньо повне технічне завдання "
        "після всіх уточнень. Я не починатиму створення навмання.\\n\\n"
        "Будь ласка, створіть нове замовлення та опишіть бажаний результат детальніше.",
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


def validate_generated_project(
    files: dict[str, str],
    bot2: bool = False,
    require_discord: bool = False,
) -> list[str]:
    """Perform deterministic checks before any generated files are published."""
    def _is_dynamic_builtin_lookup(node):
        # Inspect the complete call target, not only a direct subscript:
        # __builtins__.get("eval")() and builtins.__dict__.get("__import__")()
        # are reflective routes to dynamic code/import execution too.
        for candidate in ast.walk(node):
            if isinstance(candidate, ast.Subscript):
                target = candidate.value
                while isinstance(target, ast.Subscript):
                    target = target.value
                if (
                    isinstance(target, ast.Name)
                    and target.id in {"__builtins__", "builtins"}
                ) or (
                    isinstance(target, ast.Attribute)
                    and target.attr == "__dict__"
                    and isinstance(target.value, ast.Name)
                    and target.value.id == "builtins"
                ):
                    return True
            if (
                isinstance(candidate, ast.Attribute)
                and isinstance(candidate.value, ast.Name)
                and candidate.value.id == "__builtins__"
            ):
                return True
            if (
                isinstance(candidate, ast.Attribute)
                and candidate.attr == "__dict__"
                and isinstance(candidate.value, ast.Name)
                and candidate.value.id == "builtins"
            ):
                return True
        return False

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
        re.compile(r"sk-[A-Za-z0-9_-]{20,}", re.IGNORECASE),
        re.compile(r"sk_(?:live|test)_[A-Za-z0-9_-]{16,}", re.IGNORECASE),
        re.compile(r"rk_(?:live|test)_[A-Za-z0-9_-]{16,}", re.IGNORECASE),
        re.compile(r"whsec_[A-Za-z0-9_-]{16,}", re.IGNORECASE),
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
        dangerous_builtin_aliases = set(dangerous_builtin_functions)
        builtins_aliases = {"builtins"}
        operator_aliases = set()
        attrgetter_aliases = set()
        methodcaller_aliases = set()
        importlib_aliases = set()
        import_module_aliases = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "os":
                        os_aliases.add(alias.asname or "os")
                    elif alias.name == "builtins":
                        builtins_aliases.add(alias.asname or "builtins")
                    elif alias.name == "operator":
                        operator_aliases.add(alias.asname or "operator")
                    elif alias.name == "importlib" or alias.name.startswith("importlib."):
                        importlib_aliases.add(alias.asname or alias.name.split(".", 1)[0])
            elif isinstance(node, ast.ImportFrom) and node.module == "operator":
                for alias in node.names:
                    if alias.name == "attrgetter":
                        attrgetter_aliases.add(alias.asname or alias.name)
                    elif alias.name == "methodcaller":
                        methodcaller_aliases.add(alias.asname or alias.name)
            elif isinstance(node, ast.ImportFrom) and node.module == "importlib":
                for alias in node.names:
                    if alias.name == "import_module":
                        import_module_aliases.add(alias.asname or alias.name)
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
        unbound_getattribute_aliases = set()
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
                    is_unbound_getattribute_alias = (
                        isinstance(value, ast.Attribute)
                        and value.attr == "__getattribute__"
                        and (
                            (
                                isinstance(value.value, ast.Name)
                                and value.value.id == "object"
                            )
                            or (
                                isinstance(value.value, ast.Call)
                                and isinstance(value.value.func, ast.Name)
                                and value.value.func.id == "type"
                                and value.value.args
                                and isinstance(value.value.args[0], ast.Name)
                                and value.value.args[0].id in {"self", "cls"}
                            )
                        )
                    ) or (
                        isinstance(value, ast.Call)
                        and len(value.args) >= 2
                        and isinstance(value.args[1], ast.Constant)
                        and value.args[1].value == "__getattribute__"
                        and (
                            (
                                isinstance(value.func, ast.Name)
                                and value.func.id in dynamic_getattr_aliases
                            )
                            or (
                                isinstance(value.func, ast.Attribute)
                                and value.func.attr == "getattr"
                                and isinstance(value.func.value, ast.Name)
                                and value.func.value.id in builtins_aliases
                            )
                        )
                        and (
                            (
                                isinstance(value.args[0], ast.Name)
                                and value.args[0].id == "object"
                            )
                            or (
                                isinstance(value.args[0], ast.Call)
                                and isinstance(value.args[0].func, ast.Name)
                                and value.args[0].func.id == "type"
                                and value.args[0].args
                                and isinstance(value.args[0].args[0], ast.Name)
                                and value.args[0].args[0].id in {"self", "cls"}
                            )
                        )
                    ) or (
                        isinstance(value, ast.Name)
                        and value.id in unbound_getattribute_aliases
                    )
                    is_getattribute_alias = (
                        isinstance(value, ast.Attribute)
                        and value.attr == "__getattribute__"
                    ) or (
                        isinstance(value, ast.Call)
                        and len(value.args) >= 2
                        and isinstance(value.args[1], ast.Constant)
                        and value.args[1].value == "__getattribute__"
                        and (
                            (
                                isinstance(value.func, ast.Name)
                                and value.func.id in dynamic_getattr_aliases
                            )
                            or (
                                isinstance(value.func, ast.Attribute)
                                and value.func.attr == "getattr"
                                and isinstance(value.func.value, ast.Name)
                                and value.func.value.id in builtins_aliases
                            )
                        )
                    ) or (
                        isinstance(value, ast.Name)
                        and value.id in getattribute_aliases
                    )
                    targets = candidate.targets if isinstance(candidate, ast.Assign) else [candidate.target]
                    for target in targets:
                        if not isinstance(target, ast.Name):
                            continue
                        if is_getattr_alias and target.id not in dynamic_getattr_aliases:
                            dynamic_getattr_aliases.add(target.id)
                            changed = True
                        if is_attrgetter_alias and target.id not in attrgetter_aliases:
                            attrgetter_aliases.add(target.id)
                            changed = True
                        if is_getattribute_alias and target.id not in getattribute_aliases:
                            getattribute_aliases.add(target.id)
                            changed = True
                        if is_unbound_getattribute_alias and target.id not in unbound_getattribute_aliases:
                            unbound_getattribute_aliases.add(target.id)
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
                if "subprocess" in modules:
                    errors.append(f"У {filename} заборонено імпорт subprocess.")
                if "pickle" in modules:
                    errors.append(f"У {filename} заборонено імпорт pickle.")
                if "importlib" in modules:
                    errors.append(f"У {filename} заборонено динамічне завантаження модулів через importlib.")
            elif isinstance(node, ast.ImportFrom):
                module = (node.module or "").split(".", 1)[0]
                if any(alias.name == "*" for alias in node.names) and module in {"os", "builtins", "importlib", "subprocess", "pickle"}:
                    errors.append(
                        f"У {filename} заборонено wildcard-імпорт з модуля {module}."
                    )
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

                # A successful HTTP sync can still return an empty command list.
                # Treat that as not-ready so a bot with no usable slash commands
                # cannot pass the deployment readiness gate.
                guild_sync_contract_valid = False
                for helper in guild_sync_helpers:
                    # Inspect nested try/loop blocks too, but require the sync,
                    # empty-result guard, and count return to share one exact
                    # statement list. This accepts legitimate retry helpers
                    # without allowing unrelated branches to satisfy the check.
                    statement_blocks = {}
                    for owner in ast.walk(helper):
                        for field_name, field_value in ast.iter_fields(owner):
                            if isinstance(field_value, list):
                                for child in field_value:
                                    if isinstance(child, ast.stmt):
                                        statement_blocks[child] = (owner, field_name)

                    sync_assignments = {}
                    empty_guards = {}
                    count_returns = {}
                    for statement in ast.walk(helper):
                        block_key = statement_blocks.get(statement)
                        if block_key is None:
                            continue
                        if isinstance(statement, (ast.Assign, ast.AnnAssign)):
                            value = statement.value
                            if (
                                isinstance(value, ast.Await)
                                and isinstance(value.value, ast.Call)
                                and isinstance(value.value.func, ast.Attribute)
                                and value.value.func.attr == "sync"
                                and any(keyword.arg == "guild" for keyword in value.value.keywords)
                            ):
                                targets = (
                                    statement.targets
                                    if isinstance(statement, ast.Assign)
                                    else [statement.target]
                                )
                                for target in targets:
                                    if isinstance(target, ast.Name):
                                        sync_assignments.setdefault(target.id, []).append(
                                            (statement, block_key)
                                        )
                        if (
                            isinstance(statement, ast.If)
                            and isinstance(statement.test, ast.UnaryOp)
                            and isinstance(statement.test.op, ast.Not)
                            and isinstance(statement.test.operand, ast.Name)
                            # The first branch statement must raise; no return
                            # or side effect may bypass the empty-result failure.
                            and bool(statement.body)
                            and isinstance(statement.body[0], ast.Raise)
                        ):
                            empty_guards.setdefault(
                                statement.test.operand.id, []
                            ).append((statement, block_key))
                        if (
                            isinstance(statement, ast.Return)
                            and isinstance(statement.value, ast.Call)
                            and isinstance(statement.value.func, ast.Name)
                            and statement.value.func.id == "len"
                            and statement.value.args
                            and isinstance(statement.value.args[0], ast.Name)
                        ):
                            count_returns.setdefault(
                                statement.value.args[0].id, []
                            ).append((statement, block_key))

                    for result_name, sync_nodes in sync_assignments.items():
                        guards = empty_guards.get(result_name, [])
                        returns = count_returns.get(result_name, [])
                        if any(
                            sync_node.lineno < guard_node.lineno < return_node.lineno
                            and sync_block == guard_block == return_block
                            for sync_node, sync_block in sync_nodes
                            for guard_node, guard_block in guards
                            for return_node, return_block in returns
                        ):
                            guild_sync_contract_valid = True
                            break
                    if guild_sync_contract_valid:
                        break
                if not guild_sync_contract_valid:
                    errors.append(
                        "sync_guild_commands() має відхиляти порожній результат "
                        "tree.sync(guild=guild) через raise і повертати len() "
                        "фактично синхронізованого списку команд."
                    )

                # The sync response is Discord's read-only command metadata.
                # Require the local guild command names to match the names
                # actually returned by Discord before declaring sync complete.
                guild_sync_metadata_contract_valid = False
                for helper in guild_sync_helpers:
                    statement_blocks = {}
                    for owner in ast.walk(helper):
                        for field_name, field_value in ast.iter_fields(owner):
                            if isinstance(field_value, list):
                                for child in field_value:
                                    if isinstance(child, ast.stmt):
                                        statement_blocks[child] = (owner, field_name)

                    sync_nodes = {}
                    empty_guard_nodes = {}
                    expected_name_sets = {}
                    synced_name_sets = {}
                    mismatch_guards = {}
                    count_return_nodes = {}
                    for statement in ast.walk(helper):
                        block_key = statement_blocks.get(statement)
                        if block_key is None:
                            continue
                        if isinstance(statement, (ast.Assign, ast.AnnAssign)):
                            targets = (
                                statement.targets
                                if isinstance(statement, ast.Assign)
                                else [statement.target]
                            )
                            target_names = [
                                target.id for target in targets if isinstance(target, ast.Name)
                            ]
                            value = statement.value
                            if (
                                isinstance(value, ast.Await)
                                and isinstance(value.value, ast.Call)
                                and isinstance(value.value.func, ast.Attribute)
                                and value.value.func.attr == "sync"
                                and any(keyword.arg == "guild" for keyword in value.value.keywords)
                            ):
                                for target_name in target_names:
                                    sync_nodes.setdefault(target_name, []).append(
                                        (statement, block_key)
                                    )
                            if isinstance(value, ast.SetComp) and len(value.generators) == 1:
                                generator = value.generators[0]
                                target = generator.target
                                element = value.elt
                                if (
                                    isinstance(target, ast.Name)
                                    and isinstance(element, ast.Attribute)
                                    and element.attr == "name"
                                    and isinstance(element.value, ast.Name)
                                    and element.value.id == target.id
                                ):
                                    iterator = generator.iter
                                    if (
                                        isinstance(iterator, ast.Call)
                                        and isinstance(iterator.func, ast.Attribute)
                                        and iterator.func.attr == "get_commands"
                                        and isinstance(iterator.func.value, ast.Attribute)
                                        and iterator.func.value.attr == "tree"
                                        and isinstance(iterator.func.value.value, ast.Name)
                                        and iterator.func.value.value.id == "bot"
                                        and any(
                                            keyword.arg == "guild"
                                            and isinstance(keyword.value, ast.Name)
                                            and keyword.value.id == "guild"
                                            for keyword in iterator.keywords
                                        )
                                    ):
                                        for target_name in target_names:
                                            expected_name_sets[target_name] = (
                                                statement, block_key
                                            )
                                    elif isinstance(iterator, ast.Name):
                                        for target_name in target_names:
                                            synced_name_sets[target_name] = (
                                                statement, block_key, iterator.id
                                            )
                        if (
                            isinstance(statement, ast.If)
                            and isinstance(statement.test, ast.UnaryOp)
                            and isinstance(statement.test.op, ast.Not)
                            and isinstance(statement.test.operand, ast.Name)
                            and bool(statement.body)
                            and isinstance(statement.body[0], ast.Raise)
                        ):
                            empty_guard_nodes.setdefault(
                                statement.test.operand.id, []
                            ).append((statement, block_key))
                        if (
                            isinstance(statement, ast.If)
                            and isinstance(statement.test, ast.Compare)
                            and len(statement.test.ops) == 1
                            and isinstance(statement.test.ops[0], ast.NotEq)
                            and len(statement.test.comparators) == 1
                            and isinstance(statement.test.left, ast.Name)
                            and isinstance(statement.test.comparators[0], ast.Name)
                            and bool(statement.body)
                            and isinstance(statement.body[0], ast.Raise)
                        ):
                            mismatch_guards.setdefault(
                                (statement.test.left.id, statement.test.comparators[0].id), []
                            ).append((statement, block_key))
                        if (
                            isinstance(statement, ast.Return)
                            and isinstance(statement.value, ast.Call)
                            and isinstance(statement.value.func, ast.Name)
                            and statement.value.func.id == "len"
                            and statement.value.args
                            and isinstance(statement.value.args[0], ast.Name)
                        ):
                            count_return_nodes.setdefault(
                                statement.value.args[0].id, []
                            ).append((statement, block_key))

                    for result_name, sync_entries in sync_nodes.items():
                        guards = empty_guard_nodes.get(result_name, [])
                        returns = count_return_nodes.get(result_name, [])
                        for expected_name, (expected_node, expected_block) in expected_name_sets.items():
                            for synced_name, (synced_node, synced_block, synced_source) in synced_name_sets.items():
                                if synced_source != result_name:
                                    continue
                                for pair in (
                                    (expected_name, synced_name),
                                    (synced_name, expected_name),
                                ):
                                    for mismatch_node, mismatch_block in mismatch_guards.get(pair, []):
                                        if any(
                                            sync_node.lineno < empty_node.lineno
                                            < expected_node.lineno < synced_node.lineno
                                            < mismatch_node.lineno < return_node.lineno
                                            and sync_block == empty_block == expected_block
                                            == synced_block == mismatch_block == return_block
                                            for sync_node, sync_block in sync_entries
                                            for empty_node, empty_block in guards
                                            for return_node, return_block in returns
                                        ):
                                            guild_sync_metadata_contract_valid = True
                                            break
                                    if guild_sync_metadata_contract_valid:
                                        break
                                if guild_sync_metadata_contract_valid:
                                    break
                            if guild_sync_metadata_contract_valid:
                                break
                        if guild_sync_metadata_contract_valid:
                            break
                    if guild_sync_metadata_contract_valid:
                        break
                if not guild_sync_metadata_contract_valid:
                    errors.append(
                        "sync_guild_commands() має порівнювати назви локальних "
                        "tree.get_commands(guild=guild) із фактично синхронізованими "
                        "назвами з tree.sync(guild=guild) та відхиляти будь-яку розбіжність."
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
                        isinstance(child, ast.Await)
                        and isinstance(child.value, ast.Call)
                        and isinstance(child.value.func, ast.Name)
                        and child.value.func.id == "sync_guild_commands"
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
                swallowed_guild_join_sync_errors = []
                for handler in guild_join_handlers:
                    for try_node in ast.walk(handler):
                        if not isinstance(try_node, ast.Try):
                            continue
                        try_contains_guild_sync = any(
                            isinstance(node, ast.Await)
                            and isinstance(node.value, ast.Call)
                            and isinstance(node.value.func, ast.Name)
                            and node.value.func.id == "sync_guild_commands"
                            for node in ast.walk(try_node)
                        )
                        if not try_contains_guild_sync:
                            continue
                        for except_handler in try_node.handlers:
                            if not any(
                                isinstance(statement, ast.Raise)
                                for statement in except_handler.body
                            ):
                                swallowed_guild_join_sync_errors.append(except_handler)
                if swallowed_guild_join_sync_errors:
                    errors.append(
                        "on_guild_join() не має придушувати помилки sync_guild_commands(): "
                        "невдала синхронізація повинна залишатися видимою як помилка."
                    )
                # A helper can correctly reject an empty sync result, but
                # on_ready must not swallow that exception and mark the bot ready.
                swallowed_guild_sync_errors = []
                for handler in ready_handlers_for_sync:
                    for try_node in ast.walk(handler):
                        if not isinstance(try_node, ast.Try):
                            continue
                        try_contains_guild_sync = any(
                            isinstance(node, ast.Await)
                            and isinstance(node.value, ast.Call)
                            and isinstance(node.value.func, ast.Name)
                            and node.value.func.id == "sync_guild_commands"
                            for node in ast.walk(try_node)
                        )
                        if not try_contains_guild_sync:
                            continue
                        for except_handler in try_node.handlers:
                            if not any(
                                isinstance(statement, ast.Raise)
                                for statement in except_handler.body
                            ):
                                swallowed_guild_sync_errors.append(except_handler)
                if swallowed_guild_sync_errors:
                    errors.append(
                        "on_ready() не має придушувати помилки sync_guild_commands(): "
                        "кожен except навколо синхронізації повинен повторно піднімати помилку."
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
                                isinstance(child, ast.Await)
                                and isinstance(child.value, ast.Call)
                                and isinstance(child.value.func, ast.Name)
                                and child.value.func.id == "sync_guild_commands"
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
        parent_nodes = {
            child: parent
            for parent in ast.walk(main_tree)
            for child in ast.iter_child_nodes(parent)
        }

        def _has_callable_parent(node):
            parent = parent_nodes.get(node)
            while parent is not None:
                if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                    return True
                parent = parent_nodes.get(parent)
            return False

        # Only module functions and class methods can be registered handlers.
        # A nested helper named "ban" must never masquerade as /ban.
        callable_nodes = [
            node for node in ast.walk(main_tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and not _has_callable_parent(node)
        ]
        function_map = {node.name: node for node in callable_nodes}
        registered_command_handlers = {}
        moderation_command_names = {"kick", "ban", "clear", "unban"}

        def _record_registered_handler(command_name, candidate):
            if command_name not in moderation_command_names:
                return
            handlers = registered_command_handlers.setdefault(command_name, [])
            if all(existing is not candidate for existing in handlers):
                handlers.append(candidate)

        for candidate in callable_nodes:
            _record_registered_handler(candidate.name, candidate)
        # Resolve handlers by their registered Discord command name as well as
        # their Python function name. Generated code may legitimately call a
        # handler "remove_member" while registering it as /ban; checking only
        # the Python identifier would silently skip the moderation policy.
        command_decorator_names = {"command", "hybrid_command"}
        for import_node in main_tree.body:
            if not isinstance(import_node, ast.ImportFrom):
                continue
            if import_node.module not in {
                "discord.ext.commands",
                "discord.app_commands",
            }:
                continue
            for imported_name in import_node.names:
                if imported_name.name in {"command", "hybrid_command"}:
                    command_decorator_names.add(
                        imported_name.asname or imported_name.name
                    )

        # Resolve module-level aliases of Discord command decorators too.
        # Without this, @register_moderation(name="ban") could hide a handler
        # whose Python function has an unrelated name from the policy checks.
        decorator_aliases = set(command_decorator_names)
        decorator_alias_scopes = [main_tree.body] + [
            node.body for node in ast.walk(main_tree)
            if isinstance(node, ast.ClassDef)
        ]
        for _ in range(sum(len(scope) for scope in decorator_alias_scopes) + 1):
            aliases_before = len(decorator_aliases)
            for scope in decorator_alias_scopes:
                for statement in scope:
                    if isinstance(statement, ast.Assign):
                        targets, value = statement.targets, statement.value
                    elif isinstance(statement, ast.AnnAssign):
                        targets, value = [statement.target], statement.value
                    else:
                        continue
                    is_command_factory = (
                        isinstance(value, ast.Attribute)
                        and value.attr in {"command", "hybrid_command"}
                    ) or (
                        isinstance(value, ast.Name)
                        and value.id in decorator_aliases
                    )
                    if is_command_factory:
                        decorator_aliases.update(
                            target.id for target in targets
                            if isinstance(target, ast.Name)
                        )
            if len(decorator_aliases) == aliases_before:
                break
        command_decorator_names.update(decorator_aliases)

        for candidate in callable_nodes:
            for decorator in candidate.decorator_list:
                decorator_target = decorator.func if isinstance(decorator, ast.Call) else decorator
                is_command_decorator = (
                    isinstance(decorator_target, ast.Attribute)
                    and decorator_target.attr in {"command", "hybrid_command"}
                ) or (
                    isinstance(decorator_target, ast.Name)
                    and decorator_target.id in command_decorator_names
                )
                if not is_command_decorator:
                    continue
                registered_name = candidate.name
                if isinstance(decorator, ast.Call):
                    name_keyword = next(
                        (keyword for keyword in decorator.keywords if keyword.arg == "name"),
                        None,
                    )
                    if name_keyword is not None:
                        if (
                            not isinstance(name_keyword.value, ast.Constant)
                            or not isinstance(name_keyword.value.value, str)
                        ):
                            errors.append(
                                "Назва зареєстрованої Discord-команди має бути "
                                "статичним рядком; динамічну назву неможливо безпечно перевірити."
                            )
                            continue
                        explicit_name = name_keyword.value.value
                    elif decorator.args:
                        first_argument = decorator.args[0]
                        if (
                            not isinstance(first_argument, ast.Constant)
                            or not isinstance(first_argument.value, str)
                        ):
                            errors.append(
                                "Назва зареєстрованої Discord-команди має бути "
                                "статичним рядком; динамічну назву неможливо безпечно перевірити."
                            )
                            continue
                        explicit_name = first_argument.value
                    else:
                        explicit_name = None
                    if explicit_name:
                        registered_name = explicit_name
                function_map[registered_name] = candidate
                _record_registered_handler(registered_name, candidate)

        for command_name, handlers in registered_command_handlers.items():
            if len(handlers) > 1:
                errors.append(
                    f"Команда /{command_name} має неоднозначні обробники: "
                    "знайдено кілька зареєстрованих функцій з однаковою назвою."
                )

        for command_name, action_name, permission_name in (
            ("kick", "kick", "kick_members"),
            ("ban", "ban", "ban_members"),
        ):
            handler = function_map.get(command_name)
            if handler is None:
                continue
            def _handler_nodes(root):
                pending = list(root.body)
                while pending:
                    node = pending.pop()
                    yield node
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                        continue
                    pending.extend(ast.iter_child_nodes(node))

            # Follow statically resolvable module-level helper calls so a
            # moderation action cannot be hidden one or more functions away.
            # Guards remain required in the registered handler before the
            # helper call; this deliberately fails closed for indirect actions.
            module_functions = {
                node.name: node for node in main_tree.body
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            }
            handler_owner = parent_nodes.get(handler)
            while handler_owner is not None and not isinstance(handler_owner, ast.ClassDef):
                handler_owner = parent_nodes.get(handler_owner)
            class_functions = {
                node.name: node for node in handler_owner.body
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            } if handler_owner is not None else {}

            def _class_method_from_value(value):
                if (
                    isinstance(value, ast.Attribute)
                    and isinstance(value.value, ast.Name)
                    and value.value.id in {"self", "cls"}
                ):
                    return class_functions.get(value.attr)
                if (
                    isinstance(value, ast.Attribute)
                    and isinstance(value.value, ast.Call)
                    and isinstance(value.value.func, ast.Name)
                    and value.value.func.id == "type"
                    and value.value.args
                    and isinstance(value.value.args[0], ast.Name)
                    and value.value.args[0].id in {"self", "cls"}
                ):
                    return class_functions.get(value.attr)
                if (
                    isinstance(value, ast.Attribute)
                    and isinstance(value.value, ast.Name)
                    and handler_owner is not None
                    and value.value.id == handler_owner.name
                ):
                    return class_functions.get(value.attr)
                if (
                    isinstance(value, ast.Call)
                    and isinstance(value.func, ast.Name)
                    and value.func.id == "getattr"
                    and len(value.args) >= 2
                    and isinstance(value.args[0], ast.Name)
                    and value.args[0].id in {"self", "cls"}
                    and isinstance(value.args[1], ast.Constant)
                    and isinstance(value.args[1].value, str)
                ):
                    return class_functions.get(value.args[1].value)
                return None

            def _is_dynamic_class_dispatch(call):
                # Unknown method names obtained dynamically from this Cog cannot
                # be resolved safely by static analysis. Treat invocation as a
                # moderation action site so required guards cannot be bypassed.
                if not isinstance(call, ast.Call):
                    return False
                # A dynamically resolved method is commonly invoked as
                # getattr(self, name)(...), so the outer call's func is itself
                # the inner attribute-resolution Call. Inspect that resolver.
                dispatch = call.func if isinstance(call.func, ast.Call) else call
                target = dispatch.func
                if (
                    (
                        isinstance(target, ast.Name)
                        and target.id in dynamic_getattr_aliases
                    )
                    or (
                        isinstance(target, ast.Attribute)
                        and target.attr == "getattr"
                        and isinstance(target.value, ast.Name)
                        and target.value.id in builtins_aliases
                    )
                ) and (
                    len(dispatch.args) >= 2
                    and isinstance(dispatch.args[0], ast.Name)
                    and dispatch.args[0].id in {"self", "cls"}
                ):
                    method_name = dispatch.args[1]
                    return not (
                        isinstance(method_name, ast.Constant)
                        and isinstance(method_name.value, str)
                    )
                if (
                    (
                        isinstance(target, ast.Attribute)
                        and target.attr == "__getattribute__"
                        and isinstance(target.value, ast.Name)
                        and target.value.id in {"self", "cls"}
                    )
                    or (
                        isinstance(target, ast.Name)
                        and target.id in getattribute_aliases
                    )
                    or (
                        isinstance(target, ast.Attribute)
                        and target.attr == "__getattribute__"
                        and isinstance(target.value, ast.Name)
                        and target.value.id == "object"
                        and len(dispatch.args) >= 2
                        and isinstance(dispatch.args[0], ast.Name)
                        and dispatch.args[0].id in {"self", "cls"}
                    )
                    or (
                        isinstance(target, ast.Attribute)
                        and target.attr == "__getattribute__"
                        and isinstance(target.value, ast.Call)
                        and isinstance(target.value.func, ast.Name)
                        and target.value.func.id == "type"
                        and target.value.args
                        and isinstance(target.value.args[0], ast.Name)
                        and target.value.args[0].id in {"self", "cls"}
                        and call.args
                        and isinstance(dispatch.args[0], ast.Name)
                        and dispatch.args[0].id in {"self", "cls"}
                    )
                ) and dispatch.args:
                    uses_explicit_receiver = (
                        (
                            isinstance(target, ast.Attribute)
                            and (
                                (
                                    isinstance(target.value, ast.Name)
                                    and target.value.id == "object"
                                )
                                or (
                                    isinstance(target.value, ast.Call)
                                    and isinstance(target.value.func, ast.Name)
                                    and target.value.func.id == "type"
                                )
                            )
                        )
                        or (
                            isinstance(target, ast.Name)
                            and target.id in unbound_getattribute_aliases
                        )
                    )
                    method_name = (
                        dispatch.args[1]
                        if uses_explicit_receiver
                        else dispatch.args[0]
                    )
                    return not (
                        isinstance(method_name, ast.Constant)
                        and isinstance(method_name.value, str)
                    )
                return False

            def _resolve_helper_call(call, local_functions):
                if isinstance(call.func, ast.Name):
                    return (
                        local_functions.get(call.func.id)
                        or module_functions.get(call.func.id)
                    )
                return _class_method_from_value(call.func)

            def _local_functions(scope):
                # Collect function definitions and statically assigned aliases
                # in this lexical scope, without descending into nested bodies.
                local = {}
                assignments = []
                pending = list(scope.body)
                while pending:
                    candidate = pending.pop()
                    if isinstance(candidate, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        local.setdefault(candidate.name, candidate)
                        continue
                    if isinstance(candidate, (ast.ClassDef, ast.Lambda)):
                        continue
                    if isinstance(candidate, ast.Assign):
                        assignments.append((candidate.targets, candidate.value))
                    elif isinstance(candidate, ast.AnnAssign):
                        assignments.append(([candidate.target], candidate.value))
                    elif isinstance(candidate, ast.NamedExpr):
                        assignments.append(([candidate.target], candidate.value))
                    pending.extend(ast.iter_child_nodes(candidate))

                # Resolve aliases such as helper = self.perform_ban and
                # chained aliases such as second = helper. Iterate to a fixed
                # point so source ordering does not hide a statically known call.
                changed = True
                while changed:
                    changed = False
                    for targets, value in assignments:
                        target_function = None
                        if isinstance(value, ast.Name):
                            target_function = (
                                local.get(value.id)
                                or module_functions.get(value.id)
                            )
                        else:
                            target_function = _class_method_from_value(value)
                        if target_function is None:
                            continue
                        for target in targets:
                            if (
                                isinstance(target, ast.Name)
                                and target.id not in local
                            ):
                                local[target.id] = target_function
                                changed = True
                return local

            def _aliased_action_calls(scope, inherited_action_aliases=None):
                # Resolve simple local aliases such as:
                # action = member.ban; await action()
                # action = getattr(member, "ban"); await action()
                # Alias chains are followed, but nested function bodies are
                # analyzed independently when their helper is traversed.
                nodes = sorted(
                    _handler_nodes(scope),
                    key=lambda node: (
                        getattr(node, "lineno", 0),
                        getattr(node, "col_offset", 0),
                    ),
                )
                aliases = set(inherited_action_aliases or ())
                calls = []

                # Keep helper-local alias tracing consistent with the broader
                # action resolver: builtins.getattr, imported aliases, and
                # simple assignment aliases must not hide a moderation method.
                getattr_names = {"getattr"}
                for import_node in ast.walk(main_tree):
                    if (
                        isinstance(import_node, ast.ImportFrom)
                        and import_node.module == "builtins"
                    ):
                        for imported in import_node.names:
                            if imported.name == "getattr":
                                getattr_names.add(imported.asname or imported.name)
                changed_getattr_names = True
                while changed_getattr_names:
                    changed_getattr_names = False
                    for alias_node in ast.walk(main_tree):
                        if isinstance(alias_node, ast.Assign):
                            targets, value = alias_node.targets, alias_node.value
                        elif isinstance(alias_node, (ast.AnnAssign, ast.NamedExpr)):
                            targets, value = [alias_node.target], alias_node.value
                        else:
                            continue
                        is_getattr_alias = (
                            isinstance(value, ast.Attribute)
                            and value.attr == "getattr"
                            and isinstance(value.value, ast.Name)
                            and value.value.id in builtins_aliases
                        ) or (
                            isinstance(value, ast.Name)
                            and value.id in getattr_names
                        )
                        if is_getattr_alias:
                            for target in targets:
                                if (
                                    isinstance(target, ast.Name)
                                    and target.id not in getattr_names
                                ):
                                    getattr_names.add(target.id)
                                    changed_getattr_names = True

                action_containers = set()

                def _action_target_names(target):
                    if isinstance(target, ast.Name):
                        yield target.id
                    elif isinstance(target, (ast.Tuple, ast.List)):
                        for element in target.elts:
                            yield from _action_target_names(element)

                def _is_action_value(value):
                    if (
                        isinstance(value, ast.Attribute)
                        and value.attr == action_name
                    ):
                        return True
                    is_getattr_call = (
                        isinstance(value, ast.Call)
                        and len(value.args) >= 2
                        and isinstance(value.args[1], ast.Constant)
                        and value.args[1].value == action_name
                        and (
                            (
                                isinstance(value.func, ast.Name)
                                and value.func.id in getattr_names
                            )
                            or (
                                isinstance(value.func, ast.Attribute)
                                and value.func.attr == "getattr"
                                and isinstance(value.func.value, ast.Name)
                                and value.func.value.id in builtins_aliases
                            )
                        )
                    )
                    if is_getattr_call:
                        return True
                    if isinstance(value, ast.Name):
                        return value.id in aliases or value.id in action_containers
                    if isinstance(value, (ast.List, ast.Tuple, ast.Set)):
                        return any(_is_action_value(item) for item in value.elts)
                    if isinstance(value, ast.Dict):
                        return any(
                            item is not None and _is_action_value(item)
                            for item in value.values
                        )
                    if isinstance(value, ast.Subscript):
                        return _is_action_value(value.value)
                    if isinstance(value, ast.Call):
                        if (
                            isinstance(value.func, ast.Name)
                            and value.func.id in {"list", "tuple", "set", "dict"}
                            and (
                                any(_is_action_value(argument) for argument in value.args)
                                or any(
                                    _is_action_value(keyword.value)
                                    for keyword in value.keywords
                                )
                            )
                        ):
                            return True
                        if (
                            isinstance(value.func, ast.Attribute)
                            and value.func.attr in {
                                "pop", "popitem", "popleft", "get", "values", "items", "__getitem__"
                            }
                            and _is_action_value(value.func.value)
                        ):
                            return True
                        if (
                            isinstance(value.func, ast.Name)
                            and value.func.id in {"iter", "next"}
                        ):
                            return any(_is_action_value(arg) for arg in value.args)
                    return False

                if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    positional = [*scope.args.posonlyargs, *scope.args.args]
                    if scope.args.defaults:
                        for argument, default in zip(
                            positional[-len(scope.args.defaults):],
                            scope.args.defaults,
                        ):
                            if _is_action_value(default):
                                aliases.add(argument.arg)
                    for argument, default in zip(
                        scope.args.kwonlyargs, scope.args.kw_defaults
                    ):
                        if default is not None and _is_action_value(default):
                            aliases.add(argument.arg)

                # Follow callbacks stored in list/dict/set containers and
                # later recovered through indexing, pop/get, or iteration.
                changed_container_aliases = True
                while changed_container_aliases:
                    changed_container_aliases = False
                    for candidate in nodes:
                        if isinstance(candidate, ast.Call) and (
                            isinstance(candidate.func, ast.Attribute)
                            and candidate.func.attr in {
                                "append", "extend", "insert", "update", "setdefault",
                                "add", "appendleft"
                            }
                            and isinstance(candidate.func.value, ast.Name)
                            and any(
                                _is_action_value(argument)
                                for argument in (
                                    list(candidate.args)
                                    + [keyword.value for keyword in candidate.keywords]
                                )
                            )
                        ):
                            receiver = candidate.func.value.id
                            if receiver not in action_containers:
                                action_containers.add(receiver)
                                changed_container_aliases = True
                    for candidate in nodes:
                        if isinstance(candidate, (ast.For, ast.AsyncFor, ast.comprehension)):
                            if _is_action_value(candidate.iter):
                                for name in _action_target_names(candidate.target):
                                    if name not in aliases:
                                        aliases.add(name)
                                        changed_container_aliases = True
                        if isinstance(candidate, ast.Assign):
                            targets, value = candidate.targets, candidate.value
                        elif isinstance(candidate, (ast.AnnAssign, ast.NamedExpr)):
                            targets, value = [candidate.target], candidate.value
                        else:
                            continue
                        if _is_action_value(value):
                            for target in targets:
                                if isinstance(target, ast.Name) and target.id not in aliases:
                                    aliases.add(target.id)
                                    changed_container_aliases = True

                for node in nodes:
                    if isinstance(node, ast.Call) and _is_action_value(node.func):
                        calls.append(node)
                    if isinstance(node, ast.Assign):
                        targets = node.targets
                        value = node.value
                    elif isinstance(node, ast.AnnAssign):
                        targets = [node.target]
                        value = node.value
                    elif isinstance(node, ast.NamedExpr):
                        targets = [node.target]
                        value = node.value
                    else:
                        continue
                    is_action_value = _is_action_value(value) or (
                        isinstance(value, ast.Name)
                        and value.id in aliases
                    )
                    if is_action_value:
                        for target in targets:
                            if isinstance(target, ast.Name):
                                aliases.add(target.id)
                return calls

            # Follow bounded, statically resolvable helper edges; unknown dynamic dispatch is handled fail-closed below.
            def _helper_reaches_action(
                helper, visiting=None, memo=None, inherited_action_aliases=None,
                inherited_receiver_aliases=None,
            ):
                if visiting is None:
                    visiting = set()
                if memo is None:
                    memo = {}
                inherited_action_aliases = set(inherited_action_aliases or ())
                inherited_receiver_aliases = set(inherited_receiver_aliases or ())
                # Include callback and target-object environments in the key:
                # the same helper can be reached with different arguments.
                helper_key = (
                    id(helper),
                    tuple(sorted(inherited_action_aliases)),
                    tuple(sorted(inherited_receiver_aliases)),
                )
                if helper_key in memo:
                    return memo[helper_key]
                if helper_key in visiting:
                    return False
                visiting.add(helper_key)
                reaches_action = bool(
                    _aliased_action_calls(helper, inherited_action_aliases)
                )
                receiver_aliases = set(inherited_receiver_aliases)
                dynamic_action_aliases = set()
                helper_nodes = sorted(
                    _handler_nodes(helper),
                    key=lambda node: (
                        getattr(node, "lineno", 0),
                        getattr(node, "col_offset", 0),
                    ),
                )

                def _helper_target_names(target):
                    if isinstance(target, ast.Name):
                        yield target.id
                    elif isinstance(target, (ast.Tuple, ast.List)):
                        for element in target.elts:
                            yield from _helper_target_names(element)

                def _is_operator_action_factory(value):
                    if not isinstance(value, ast.Call) or not value.args:
                        return False
                    is_methodcaller = (
                        isinstance(value.func, ast.Name)
                        and value.func.id in methodcaller_aliases
                    ) or (
                        isinstance(value.func, ast.Attribute)
                        and value.func.attr == "methodcaller"
                        and isinstance(value.func.value, ast.Name)
                        and value.func.value.id in operator_aliases
                    )
                    is_attrgetter = (
                        isinstance(value.func, ast.Name)
                        and value.func.id in attrgetter_aliases
                    ) or (
                        isinstance(value.func, ast.Attribute)
                        and value.func.attr == "attrgetter"
                        and isinstance(value.func.value, ast.Name)
                        and value.func.value.id in operator_aliases
                    )
                    if is_methodcaller:
                        method_name = value.args[0]
                        return not (
                            isinstance(method_name, ast.Constant)
                            and isinstance(method_name.value, str)
                        ) or method_name.value == action_name
                    if is_attrgetter:
                        return any(
                            not isinstance(argument, ast.Constant)
                            or (
                                isinstance(argument.value, str)
                                and argument.value.split(".")[-1] == action_name
                            )
                            for argument in value.args
                        )
                    return False

                def _dynamic_getattr_on_receiver(value):
                    return (
                        isinstance(value, ast.Call)
                        and (
                            (
                                isinstance(value.func, ast.Name)
                                and value.func.id in dynamic_getattr_aliases
                            )
                            or (
                                isinstance(value.func, ast.Attribute)
                                and value.func.attr == "getattr"
                                and isinstance(value.func.value, ast.Name)
                                and value.func.value.id in builtins_aliases
                            )
                        )
                        and len(value.args) >= 2
                        and isinstance(value.args[0], ast.Name)
                        and value.args[0].id in receiver_aliases
                        and not (
                            isinstance(value.args[1], ast.Constant)
                            and isinstance(value.args[1].value, str)
                        )
                    )

                for helper_node in helper_nodes:
                    if isinstance(helper_node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)):
                        if isinstance(helper_node, ast.Assign):
                            targets, value = helper_node.targets, helper_node.value
                        else:
                            targets, value = [helper_node.target], helper_node.value
                        if isinstance(value, ast.Name) and value.id in receiver_aliases:
                            for target in targets:
                                receiver_aliases.update(_helper_target_names(target))
                        elif (
                            isinstance(value, ast.Name)
                            and value.id in dynamic_action_aliases
                        ):
                            for target in targets:
                                dynamic_action_aliases.update(_helper_target_names(target))
                        elif (
                            _dynamic_getattr_on_receiver(value)
                            or _is_operator_action_factory(value)
                        ):
                            for target in targets:
                                dynamic_action_aliases.update(_helper_target_names(target))
                    elif isinstance(helper_node, ast.Call):
                        if (
                            isinstance(helper_node.func, ast.Name)
                            and helper_node.func.id in dynamic_action_aliases
                        ) or _dynamic_getattr_on_receiver(helper_node.func) or (
                            _is_operator_action_factory(helper_node.func)
                        ):
                            reaches_action = True
                            break

                local_functions = _local_functions(helper)
                for node in _handler_nodes(helper):
                    if reaches_action:
                        break
                    if not isinstance(node, ast.Call):
                        continue
                    if any(
                        isinstance(descendant, ast.Name)
                        and descendant.id in inherited_action_aliases
                        for descendant in ast.walk(node.func)
                    ):
                        # The call uses a captured action alias from an outer
                        # command/helper scope; its exact dispatch is unknown.
                        reaches_action = True
                        break
                    if (
                        isinstance(node.func, ast.Attribute)
                        and node.func.attr == action_name
                    ) or _is_dynamic_class_dispatch(node):
                        reaches_action = True
                        break
                    target = _resolve_helper_call(node, local_functions)
                    if target is not None:
                        forwarded_aliases = set(inherited_action_aliases)
                        positional = [*target.args.posonlyargs, *target.args.args]
                        for index, argument in enumerate(node.args):
                            if index >= len(positional):
                                break
                            is_action_callback = (
                                isinstance(argument, ast.Attribute)
                                and argument.attr == action_name
                            ) or (
                                isinstance(argument, ast.Name)
                                and (
                                    argument.id in inherited_action_aliases
                                    or argument.id in dynamic_action_aliases
                                )
                            )
                            if is_action_callback:
                                forwarded_aliases.add(positional[index].arg)
                        for keyword in node.keywords:
                            if keyword.arg is None:
                                continue
                            parameter = next(
                                (
                                    argument for argument in [
                                        *target.args.posonlyargs,
                                        *target.args.args,
                                        *target.args.kwonlyargs,
                                    ]
                                    if argument.arg == keyword.arg
                                ),
                                None,
                            )
                            if parameter is not None and (
                                (
                                    isinstance(keyword.value, ast.Attribute)
                                    and keyword.value.attr == action_name
                                )
                                or (
                                    isinstance(keyword.value, ast.Name)
                                    and (
                                        keyword.value.id in inherited_action_aliases
                                        or keyword.value.id in dynamic_action_aliases
                                    )
                                )
                            ):
                                forwarded_aliases.add(parameter.arg)
                        forwarded_receivers = set()
                        target_parameters = [
                            *target.args.posonlyargs,
                            *target.args.args,
                            *target.args.kwonlyargs,
                        ]
                        for index, argument in enumerate(node.args):
                            if (
                                index < len(target_parameters)
                                and isinstance(argument, ast.Name)
                                and argument.id in receiver_aliases
                            ):
                                forwarded_receivers.add(target_parameters[index].arg)
                        for keyword in node.keywords:
                            if keyword.arg is None or not (
                                isinstance(keyword.value, ast.Name)
                                and keyword.value.id in receiver_aliases
                            ):
                                continue
                            parameter = next(
                                (item for item in target_parameters if item.arg == keyword.arg),
                                None,
                            )
                            if parameter is not None:
                                forwarded_receivers.add(parameter.arg)
                        if _helper_reaches_action(
                            target, visiting, memo, forwarded_aliases,
                            forwarded_receivers,
                        ):
                            reaches_action = True
                            break
                visiting.remove(helper_key)
                # Cache positive reachability only. A negative result reached
                # through a recursion cycle is provisional: another entry
                # point into the same cycle may still reach a direct action.
                if reaches_action:
                    memo[helper_key] = True
                return reaches_action

            def _reachable_action_sites(entry_handler):
                sites = []
                memo = {}
                local_functions = _local_functions(entry_handler)
                aliased_action_calls = {
                    id(node) for node in _aliased_action_calls(entry_handler)
                }

                action_aliases = set()
                action_attrgetter_aliases = set()
                partial_aliases = set()
                functools_aliases = {"functools"}
                for import_node in ast.walk(main_tree):
                    if isinstance(import_node, ast.Import):
                        for imported in import_node.names:
                            if imported.name == "functools":
                                functools_aliases.add(imported.asname or imported.name)
                    elif isinstance(import_node, ast.ImportFrom) and import_node.module == "functools":
                        for imported in import_node.names:
                            if imported.name == "partial":
                                partial_aliases.add(imported.asname or imported.name)

                def _is_attrgetter_factory(value):
                    if not isinstance(value, ast.Call) or not value.args:
                        return False
                    is_attrgetter = (
                        isinstance(value.func, ast.Name)
                        and value.func.id in attrgetter_aliases
                    ) or (
                        isinstance(value.func, ast.Attribute)
                        and value.func.attr == "attrgetter"
                        and isinstance(value.func.value, ast.Name)
                        and value.func.value.id in operator_aliases
                    )
                    return is_attrgetter and any(
                        not isinstance(argument, ast.Constant)
                        or (
                            isinstance(argument.value, str)
                            and argument.value.split(".")[-1] == action_name
                        )
                        for argument in value.args
                    )

                def _target_names(target):
                    if isinstance(target, ast.Name):
                        yield target.id
                    elif isinstance(target, (ast.Tuple, ast.List)):
                        for element in target.elts:
                            yield from _target_names(element)
                    elif isinstance(target, ast.Subscript):
                        yield from _target_names(target.value)

                def _is_attrgetter_action_result(value):
                    if not isinstance(value, ast.Call):
                        return False
                    return _is_attrgetter_factory(value.func) or (
                        isinstance(value.func, ast.Name)
                        and value.func.id in action_attrgetter_aliases
                    )

                action_getattr_aliases = {"getattr"}
                for import_node in ast.walk(main_tree):
                    if (
                        isinstance(import_node, ast.ImportFrom)
                        and import_node.module == "builtins"
                    ):
                        for imported in import_node.names:
                            if imported.name == "getattr":
                                action_getattr_aliases.add(
                                    imported.asname or imported.name
                                )

                changed_getattr_aliases = True
                while changed_getattr_aliases:
                    changed_getattr_aliases = False
                    for alias_node in ast.walk(main_tree):
                        if isinstance(alias_node, ast.Assign):
                            targets, value = alias_node.targets, alias_node.value
                        elif isinstance(alias_node, (ast.AnnAssign, ast.NamedExpr)):
                            targets, value = [alias_node.target], alias_node.value
                        else:
                            continue
                        is_getattr_alias = (
                            isinstance(value, ast.Attribute)
                            and value.attr == "getattr"
                            and isinstance(value.value, ast.Name)
                            and value.value.id in builtins_aliases
                        ) or (
                            isinstance(value, ast.Name)
                            and value.id in action_getattr_aliases
                        )
                        if not is_getattr_alias:
                            continue
                        for target in targets:
                            if (
                                isinstance(target, ast.Name)
                                and target.id not in action_getattr_aliases
                            ):
                                action_getattr_aliases.add(target.id)
                                changed_getattr_aliases = True

                action_receiver_names = {
                    "member", "target", "user", "target_member", "moderated_member"
                }
                # Track simple aliases of the target object so renaming it
                # cannot hide a dynamic ban/kick dispatch from validation.
                changed_receiver_aliases = True
                while changed_receiver_aliases:
                    changed_receiver_aliases = False
                    for receiver_node in _handler_nodes(entry_handler):
                        if isinstance(receiver_node, ast.Assign):
                            receiver_targets, receiver_value = (
                                receiver_node.targets, receiver_node.value
                            )
                        elif isinstance(receiver_node, (ast.AnnAssign, ast.NamedExpr)):
                            receiver_targets, receiver_value = (
                                [receiver_node.target], receiver_node.value
                            )
                        else:
                            continue
                        if (
                            isinstance(receiver_value, ast.Name)
                            and receiver_value.id in action_receiver_names
                        ):
                            for receiver_target in receiver_targets:
                                for receiver_name in _target_names(receiver_target):
                                    if receiver_name not in action_receiver_names:
                                        action_receiver_names.add(receiver_name)
                                        changed_receiver_aliases = True

                def _is_getattr_action_call(value):
                    if not isinstance(value, ast.Call) or len(value.args) < 2:
                        return False
                    is_getattr = (
                        isinstance(value.func, ast.Name)
                        and value.func.id in action_getattr_aliases
                    ) or (
                        isinstance(value.func, ast.Attribute)
                        and value.func.attr == "getattr"
                        and isinstance(value.func.value, ast.Name)
                        and value.func.value.id in builtins_aliases
                    )
                    if not is_getattr:
                        return False
                    method_name = value.args[1]
                    if (
                        isinstance(method_name, ast.Constant)
                        and isinstance(method_name.value, str)
                    ):
                        return method_name.value == action_name
                    # Dynamic method names on a member-like receiver may hide
                    # ban/kick. Treat these as moderation actions and require
                    # the same authorization and hierarchy guards.
                    return (
                        isinstance(value.args[0], ast.Name)
                        and value.args[0].id in action_receiver_names
                    )

                def _is_direct_action_value(value):
                    return (
                        isinstance(value, ast.Attribute)
                        and value.attr == action_name
                    ) or _is_getattr_action_call(value) or (
                        isinstance(value, ast.Call)
                        and (
                            (
                                isinstance(value.func, ast.Name)
                                and value.func.id in methodcaller_aliases
                            )
                            or (
                                isinstance(value.func, ast.Attribute)
                                and value.func.attr == "methodcaller"
                                and isinstance(value.func.value, ast.Name)
                                and value.func.value.id in operator_aliases
                            )
                        )
                        and value.args
                        and (
                            not isinstance(value.args[0], ast.Constant)
                            or value.args[0].value == action_name
                        )
                    )

                alias_nodes = sorted(
                    _handler_nodes(entry_handler),
                    key=lambda node: (
                        getattr(node, "lineno", 0),
                        getattr(node, "col_offset", 0),
                    ),
                )
                for alias_node in alias_nodes:
                    if isinstance(alias_node, ast.Assign):
                        alias_targets = alias_node.targets
                        alias_value = alias_node.value
                    elif isinstance(alias_node, ast.AnnAssign):
                        alias_targets = [alias_node.target]
                        alias_value = alias_node.value
                    elif isinstance(alias_node, ast.NamedExpr):
                        alias_targets = [alias_node.target]
                        alias_value = alias_node.value
                    elif isinstance(alias_node, ast.AugAssign):
                        # Augmented container updates (+=, |=) can insert a
                        # moderation callback just like append()/update().
                        alias_targets = [alias_node.target]
                        alias_value = alias_node.value
                    else:
                        continue
                    if _is_attrgetter_factory(alias_value) or (
                        isinstance(alias_value, ast.Name)
                        and alias_value.id in action_attrgetter_aliases
                    ):
                        action_attrgetter_aliases.update(
                            name for target in alias_targets
                            for name in _target_names(target)
                        )
                for alias_node in alias_nodes:
                    if isinstance(alias_node, ast.Assign):
                        alias_targets = alias_node.targets
                        alias_value = alias_node.value
                        destination_targets = alias_targets
                        source_values = [alias_value]
                    elif isinstance(alias_node, ast.AnnAssign):
                        destination_targets = [alias_node.target]
                        source_values = [alias_node.value]
                    elif isinstance(alias_node, ast.NamedExpr):
                        destination_targets = [alias_node.target]
                        source_values = [alias_node.value]
                    elif isinstance(alias_node, ast.AugAssign):
                        # Augmented container updates (+=, |=) can insert a
                        # moderation callback just like append()/update().
                        destination_targets = [alias_node.target]
                        source_values = [alias_node.value]
                    elif (
                        isinstance(alias_node, ast.Call)
                        and isinstance(alias_node.func, ast.Name)
                        and alias_node.func.id == "setattr"
                        and len(alias_node.args) >= 3
                    ):
                        # setattr(container, dynamic_name, callback) can hide
                        # a moderation callable behind a later getattr().
                        destination_targets = [alias_node.args[0]]
                        source_values = list(alias_node.args[1:]) + [
                            keyword.value for keyword in alias_node.keywords
                        ]
                    elif (
                        isinstance(alias_node, ast.Call)
                        and isinstance(alias_node.func, ast.Attribute)
                        and alias_node.func.attr in {
                            "append", "extend", "insert", "update", "setdefault",
                        }
                    ):
                        # Track moderation callables inserted into lists/dicts,
                        # including callbacks registered after container creation.
                        destination_targets = [alias_node.func.value]
                        source_values = list(alias_node.args) + [
                            keyword.value for keyword in alias_node.keywords
                        ]
                    else:
                        continue
                    contains_action_alias = any(
                        _is_direct_action_value(descendant)
                        or _is_attrgetter_action_result(descendant)
                        or (
                            isinstance(descendant, ast.Name)
                            and descendant.id in action_aliases
                        )
                        for source_value in source_values
                        if source_value is not None
                        for descendant in ast.walk(source_value)
                    )
                    if contains_action_alias:
                        action_aliases.update(
                            name for target in destination_targets
                            for name in _target_names(target)
                        )

                def _is_action_callable(value):
                    if isinstance(value, ast.Name) and value.id in action_aliases:
                        return True
                    if (
                        isinstance(value, ast.Subscript)
                        and isinstance(value.value, ast.Name)
                        and value.value.id in action_aliases
                    ):
                        return True
                    if (
                        isinstance(value, ast.Attribute)
                        and value.attr == action_name
                    ):
                        return True
                    if _is_attrgetter_action_result(value):
                        return True
                    if _is_getattr_action_call(value):
                        return True
                    if (
                        isinstance(value, ast.Call)
                        and (
                            (
                                isinstance(value.func, ast.Name)
                                and value.func.id in methodcaller_aliases
                            )
                            or (
                                isinstance(value.func, ast.Attribute)
                                and value.func.attr == "methodcaller"
                                and isinstance(value.func.value, ast.Name)
                                and value.func.value.id in operator_aliases
                            )
                        )
                        and value.args
                    ):
                        method_name = value.args[0]
                        if not isinstance(method_name, ast.Constant):
                            return True
                        if method_name.value == action_name:
                            return True
                    # functools.partial(member.ban) still creates a callable
                    # that performs the moderation action when invoked.
                    if (
                        isinstance(value, ast.Call)
                        and (
                            (
                                isinstance(value.func, ast.Name)
                                and value.func.id in partial_aliases
                            )
                            or (
                                isinstance(value.func, ast.Attribute)
                                and value.func.attr == "partial"
                                and isinstance(value.func.value, ast.Name)
                                and value.func.value.id in functools_aliases
                            )
                        )
                        and value.args
                    ):
                        return _is_action_callable(value.args[0])
                    # A callable may be extracted by a container operation
                    # (pop/get/iter/next) rather than a direct subscript.
                    # If the expression derives from a known action container,
                    # reject it conservatively instead of guessing its result.
                    if any(
                        isinstance(descendant, ast.Name)
                        and descendant.id in action_aliases
                        for descendant in ast.walk(value)
                    ):
                        return True
                    return False

                for node in _handler_nodes(entry_handler):
                    if not isinstance(node, ast.Call):
                        continue
                    if id(node) in aliased_action_calls:
                        sites.append(node)
                        continue
                    if _is_action_callable(node.func) or _is_dynamic_class_dispatch(node):
                        sites.append(node)
                        continue
                    target = _resolve_helper_call(node, local_functions)
                    if target is None:
                        continue
                    if isinstance(node.func, (ast.Name, ast.Attribute, ast.Call)):
                        # Passing a moderation callable into a helper is
                        # conservatively treated as an action site. The AST
                        # cannot prove how arbitrary helper code uses it;
                        # fail closed rather than let callback dispatch bypass
                        # permission and hierarchy guards.
                        passed_action = any(
                            _is_action_callable(descendant)
                            for argument in node.args
                            for descendant in ast.walk(argument)
                        ) or any(
                            _is_action_callable(descendant)
                            for keyword in node.keywords
                            for descendant in ast.walk(keyword.value)
                        )
                        forwarded_receivers = set()
                        target_parameters = [
                            *target.args.posonlyargs,
                            *target.args.args,
                            *target.args.kwonlyargs,
                        ]
                        for index, argument in enumerate(node.args):
                            if (
                                index < len(target_parameters)
                                and isinstance(argument, ast.Name)
                                and argument.id in action_receiver_names
                            ):
                                forwarded_receivers.add(target_parameters[index].arg)
                        for keyword in node.keywords:
                            if keyword.arg is None or not (
                                isinstance(keyword.value, ast.Name)
                                and keyword.value.id in action_receiver_names
                            ):
                                continue
                            parameter = next(
                                (item for item in target_parameters if item.arg == keyword.arg),
                                None,
                            )
                            if parameter is not None:
                                forwarded_receivers.add(parameter.arg)
                        if passed_action or _helper_reaches_action(
                            target,
                            memo=memo,
                            inherited_action_aliases=action_aliases,
                            inherited_receiver_aliases=forwarded_receivers,
                        ):
                            sites.append(node)
                return sites

            action_calls = _reachable_action_sites(handler)
            if not action_calls:
                continue

            def _attribute_path(node):
                parts = []
                while isinstance(node, ast.Attribute):
                    parts.append(node.attr)
                    node = node.value
                if isinstance(node, ast.Name):
                    parts.append(node.id)
                return ".".join(reversed(parts))

            def _contains_permission_check(test, expected_path):
                for candidate in ast.walk(test):
                    if _attribute_path(candidate) != expected_path:
                        continue
                    parent_is_negative = (
                        isinstance(test, ast.UnaryOp)
                        and isinstance(test.op, ast.Not)
                        and test.operand is candidate
                    )
                    if parent_is_negative:
                        return True
                    if isinstance(test, ast.Compare) and test.left is candidate and any(
                        isinstance(op, (ast.Is, ast.Eq))
                        and isinstance(value, ast.Constant)
                        and value.value is False
                        for op, value in zip(test.ops, test.comparators)
                    ):
                        return True
                return False

            def _is_role_comparison(comparison, right_path):
                return (
                    isinstance(comparison, ast.Compare)
                    and _attribute_path(comparison.left) == "member.top_role"
                    and any(isinstance(op, (ast.GtE, ast.Gt)) for op in comparison.ops)
                    and any(_attribute_path(value) == right_path for value in comparison.comparators)
                )

            def _contains_role_comparison(test, right_path):
                if isinstance(test, ast.Compare):
                    return _is_role_comparison(test, right_path)
                if (
                    right_path == "interaction.user.top_role"
                    and isinstance(test, ast.BoolOp)
                    and isinstance(test.op, ast.And)
                ):
                    has_role_check = any(
                        _is_role_comparison(value, right_path)
                        for value in test.values
                    )
                    has_owner_exemption = any(
                        isinstance(value, ast.Compare)
                        and _attribute_path(value.left) == "interaction.user.id"
                        and any(isinstance(op, ast.NotEq) for op in value.ops)
                        and any(_attribute_path(item) == "guild.owner_id" for item in value.comparators)
                        for value in test.values
                    )
                    return has_role_check and has_owner_exemption
                return False

            def _contains_protected_member_check(test):
                for comparison in ast.walk(test):
                    if not isinstance(comparison, ast.Compare):
                        continue
                    if (
                        isinstance(test, ast.Compare)
                        and comparison is test
                        and _attribute_path(comparison.left) == "member.id"
                        and any(isinstance(op, ast.In) for op in comparison.ops)
                        and comparison.comparators
                    ):
                        protected_values = comparison.comparators[0]
                        if isinstance(protected_values, (ast.Tuple, ast.List, ast.Set)):
                            protected_paths = {
                                _attribute_path(value) for value in protected_values.elts
                            }
                            if {
                                "interaction.user.id",
                                "guild.owner_id",
                                "bot.user.id",
                            }.issubset(protected_paths):
                                return True
                return False

            def _guard_precedes_action(predicate, action_call):
                # Only top-level guards dominate a later action reliably;
                # a check nested under an unrelated condition can be skipped.
                for statement in handler.body:
                    if not isinstance(statement, ast.If):
                        continue
                    if statement.lineno >= action_call.lineno or not predicate(statement.test):
                        continue
                    # A check is protective only when its failure branch exits
                    # the handler before the moderation API call.
                    if any(
                        isinstance(body_statement, (ast.Return, ast.Raise))
                        for body_statement in statement.body
                    ):
                        return True
                return False

            guard_specs = (
                ("actor permission", lambda test: _contains_permission_check(
                    test, f"interaction.user.guild_permissions.{permission_name}"
                )),
                ("bot permission", lambda test: _contains_permission_check(
                    test, f"bot_member.guild_permissions.{permission_name}"
                )),
                ("bot role hierarchy", lambda test: _contains_role_comparison(
                    test, "bot_member.top_role"
                )),
                ("actor role hierarchy", lambda test: _contains_role_comparison(
                    test, "interaction.user.top_role"
                )),
                ("self/owner/bot protection", _contains_protected_member_check),
            )
            missing = [
                label for label, predicate in guard_specs
                if not all(_guard_precedes_action(predicate, call) for call in action_calls)
            ]
            if missing:
                errors.append(
                    f"Команда /{command_name} не має повного захисту: "
                    + ", ".join(sorted(set(missing))) + "."
                )

        clear_handler = function_map.get("clear")
        if clear_handler is not None:
            def _clear_handler_nodes(root):
                pending = list(root.body)
                while pending:
                    node = pending.pop()
                    yield node
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                        continue
                    pending.extend(ast.iter_child_nodes(node))

            clear_module_functions = {
                node.name: node for node in main_tree.body
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            }
            clear_owner = parent_nodes.get(clear_handler)
            while clear_owner is not None and not isinstance(clear_owner, ast.ClassDef):
                clear_owner = parent_nodes.get(clear_owner)
            clear_class_functions = {
                node.name: node for node in clear_owner.body
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            } if clear_owner is not None else {}

            def _clear_class_method_from_value(value):
                if (
                    isinstance(value, ast.Attribute)
                    and isinstance(value.value, ast.Name)
                    and value.value.id in {"self", "cls"}
                ):
                    return clear_class_functions.get(value.attr)
                if (
                    isinstance(value, ast.Call)
                    and isinstance(value.func, ast.Name)
                    and value.func.id == "getattr"
                    and len(value.args) >= 2
                    and isinstance(value.args[0], ast.Name)
                    and value.args[0].id in {"self", "cls"}
                    and isinstance(value.args[1], ast.Constant)
                    and isinstance(value.args[1].value, str)
                ):
                    return clear_class_functions.get(value.args[1].value)
                return None

            def _resolve_clear_helper(call, local_functions):
                if isinstance(call.func, ast.Name):
                    return (
                        local_functions.get(call.func.id)
                        or clear_module_functions.get(call.func.id)
                    )
                return _clear_class_method_from_value(call.func)

            def _clear_local_functions(scope):
                local = {}
                assignments = []
                pending = list(scope.body)
                while pending:
                    candidate = pending.pop()
                    if isinstance(candidate, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        local.setdefault(candidate.name, candidate)
                        continue
                    if isinstance(candidate, (ast.ClassDef, ast.Lambda)):
                        continue
                    if isinstance(candidate, ast.Assign):
                        assignments.append((candidate.targets, candidate.value))
                    elif isinstance(candidate, ast.AnnAssign):
                        assignments.append(([candidate.target], candidate.value))
                    elif isinstance(candidate, ast.NamedExpr):
                        assignments.append(([candidate.target], candidate.value))
                    pending.extend(ast.iter_child_nodes(candidate))
                changed = True
                while changed:
                    changed = False
                    for targets, value in assignments:
                        target_function = (
                            local.get(value.id) or clear_module_functions.get(value.id)
                            if isinstance(value, ast.Name) else
                            _clear_class_method_from_value(value)
                        )
                        if target_function is None:
                            continue
                        for target in targets:
                            if isinstance(target, ast.Name) and target.id not in local:
                                local[target.id] = target_function
                                changed = True
                return local

            clear_functools_aliases = {"functools"}
            clear_partial_aliases = set()
            for import_node in ast.walk(main_tree):
                if isinstance(import_node, ast.Import):
                    for imported in import_node.names:
                        if imported.name == "functools":
                            clear_functools_aliases.add(
                                imported.asname or imported.name
                            )
                elif (
                    isinstance(import_node, ast.ImportFrom)
                    and import_node.module == "functools"
                ):
                    for imported in import_node.names:
                        if imported.name == "partial":
                            clear_partial_aliases.add(
                                imported.asname or imported.name
                            )

            def _is_clear_partial_purge(value, aliases):
                if not isinstance(value, ast.Call) or not value.args:
                    return False
                is_partial = (
                    isinstance(value.func, ast.Name)
                    and value.func.id in clear_partial_aliases
                ) or (
                    isinstance(value.func, ast.Attribute)
                    and value.func.attr == "partial"
                    and isinstance(value.func.value, ast.Name)
                    and value.func.value.id in clear_functools_aliases
                )
                return is_partial and _is_clear_purge_value(
                    value.args[0], aliases
                )

            def _is_clear_methodcaller_purge(value):
                if not isinstance(value, ast.Call) or not value.args:
                    return False
                is_methodcaller = (
                    isinstance(value.func, ast.Name)
                    and value.func.id in methodcaller_aliases
                ) or (
                    isinstance(value.func, ast.Attribute)
                    and value.func.attr == "methodcaller"
                    and isinstance(value.func.value, ast.Name)
                    and value.func.value.id in operator_aliases
                )
                return is_methodcaller and (
                    not isinstance(value.args[0], ast.Constant)
                    or value.args[0].value == "purge"
                )

            def _is_clear_attrgetter_purge(value):
                if not isinstance(value, ast.Call) or not isinstance(value.func, ast.Call):
                    return False
                factory = value.func
                is_attrgetter = (
                    isinstance(factory.func, ast.Name)
                    and factory.func.id in attrgetter_aliases
                ) or (
                    isinstance(factory.func, ast.Attribute)
                    and factory.func.attr == "attrgetter"
                    and isinstance(factory.func.value, ast.Name)
                    and factory.func.value.id in operator_aliases
                )
                return is_attrgetter and any(
                    not isinstance(argument, ast.Constant)
                    or (
                        isinstance(argument.value, str)
                        and argument.value.split(".")[-1] == "purge"
                    )
                    for argument in factory.args
                )

            clear_getattr_aliases = {"getattr"}
            clear_builtins_aliases = {"builtins"}
            for import_node in ast.walk(main_tree):
                if isinstance(import_node, ast.Import):
                    for imported in import_node.names:
                        if imported.name == "builtins":
                            clear_builtins_aliases.add(
                                imported.asname or imported.name
                            )
                elif (
                    isinstance(import_node, ast.ImportFrom)
                    and import_node.module == "builtins"
                ):
                    for imported in import_node.names:
                        if imported.name == "getattr":
                            clear_getattr_aliases.add(
                                imported.asname or imported.name
                            )

            changed_clear_getattr_aliases = True
            while changed_clear_getattr_aliases:
                changed_clear_getattr_aliases = False
                for candidate in ast.walk(main_tree):
                    if isinstance(candidate, ast.Assign):
                        targets, value = candidate.targets, candidate.value
                    elif isinstance(candidate, (ast.AnnAssign, ast.NamedExpr)):
                        targets, value = [candidate.target], candidate.value
                    else:
                        continue
                    is_getattr_alias = (
                        isinstance(value, ast.Name)
                        and value.id in clear_getattr_aliases
                    ) or (
                        isinstance(value, ast.Attribute)
                        and value.attr == "getattr"
                        and isinstance(value.value, ast.Name)
                        and value.value.id in clear_builtins_aliases
                    )
                    if is_getattr_alias:
                        for target in targets:
                            if (
                                isinstance(target, ast.Name)
                                and target.id not in clear_getattr_aliases
                            ):
                                clear_getattr_aliases.add(target.id)
                                changed_clear_getattr_aliases = True

            # Common slash-command parameter names can already represent a
            # Discord channel even when no local assignment is present.
            clear_channel_aliases = {
                "channel", "target_channel", "text_channel", "guild_channel"
            }
            for argument in ast.walk(main_tree):
                if not isinstance(argument, ast.arg) or argument.annotation is None:
                    continue
                try:
                    annotation_name = ast.unparse(argument.annotation).lower()
                except Exception:
                    annotation_name = ""
                if "channel" in annotation_name or "thread" in annotation_name:
                    clear_channel_aliases.add(argument.arg)
            changed_clear_channel_aliases = True
            while changed_clear_channel_aliases:
                changed_clear_channel_aliases = False
                for candidate in ast.walk(main_tree):
                    if isinstance(candidate, ast.Assign):
                        targets, value = candidate.targets, candidate.value
                    elif isinstance(candidate, (ast.AnnAssign, ast.NamedExpr)):
                        targets, value = [candidate.target], candidate.value
                    else:
                        continue
                    is_channel_value = (
                        isinstance(value, ast.Attribute)
                        and value.attr == "channel"
                    ) or (
                        isinstance(value, ast.Name)
                        and value.id in clear_channel_aliases
                    )
                    if is_channel_value:
                        for target in targets:
                            if (
                                isinstance(target, ast.Name)
                                and target.id not in clear_channel_aliases
                            ):
                                clear_channel_aliases.add(target.id)
                                changed_clear_channel_aliases = True

            def _is_clear_channel_receiver(receiver):
                return (
                    isinstance(receiver, ast.Attribute)
                    and receiver.attr == "channel"
                ) or (
                    isinstance(receiver, ast.Name)
                    and receiver.id in clear_channel_aliases
                )

            def _is_clear_getattr_purge(value):
                is_getattr_call = (
                    isinstance(value, ast.Call)
                    and (
                        (
                            isinstance(value.func, ast.Name)
                            and value.func.id in clear_getattr_aliases
                        )
                        or (
                            isinstance(value.func, ast.Attribute)
                            and value.func.attr == "getattr"
                            and isinstance(value.func.value, ast.Name)
                            and value.func.value.id in clear_builtins_aliases
                        )
                    )
                )
                if not is_getattr_call or len(value.args) < 2:
                    return False
                method_name = value.args[1]
                if (
                    isinstance(method_name, ast.Constant)
                    and isinstance(method_name.value, str)
                ):
                    return (
                        method_name.value == "purge"
                        and _is_clear_channel_receiver(value.args[0])
                    )
                # Unknown methods resolved from a channel may be purge; fail
                # closed when the returned callable is invoked or forwarded.
                return _is_clear_channel_receiver(value.args[0])

            def _is_clear_purge_value(value, aliases):
                if (
                    _is_clear_partial_purge(value, aliases)
                    or _is_clear_methodcaller_purge(value)
                    or _is_clear_attrgetter_purge(value)
                    or (
                        isinstance(value, ast.Attribute)
                        and value.attr == "purge"
                    )
                    or _is_clear_getattr_purge(value)
                ):
                    return True
                if isinstance(value, ast.Name):
                    return value.id in aliases
                if isinstance(value, (ast.List, ast.Tuple, ast.Set)):
                    return any(_is_clear_purge_value(item, aliases) for item in value.elts)
                if isinstance(value, ast.Dict):
                    return any(
                        item is not None and _is_clear_purge_value(item, aliases)
                        for item in value.values
                    )
                if isinstance(value, ast.Subscript):
                    return _is_clear_purge_value(value.value, aliases)
                if isinstance(value, ast.Call):
                    if (
                        isinstance(value.func, ast.Name)
                        and value.func.id in {"list", "tuple", "set", "dict"}
                        and (
                            any(
                                _is_clear_purge_value(argument, aliases)
                                for argument in value.args
                            )
                            or any(
                                _is_clear_purge_value(keyword.value, aliases)
                                for keyword in value.keywords
                            )
                        )
                    ):
                        return True
                    if (
                        isinstance(value.func, ast.Attribute)
                        and value.func.attr in {
                            "pop", "popitem", "popleft", "get", "values", "items", "__getitem__"
                        }
                        and _is_clear_purge_value(value.func.value, aliases)
                    ):
                        return True
                    if (
                        isinstance(value.func, ast.Name)
                        and value.func.id in {"iter", "next"}
                    ):
                        return any(
                            _is_clear_purge_value(argument, aliases)
                            for argument in value.args
                        )
                return False

            def _clear_purge_aliases(scope, inherited_purge_aliases=None):
                aliases = set(inherited_purge_aliases or ())
                nodes = sorted(
                    _clear_handler_nodes(scope),
                    key=lambda node: (
                        getattr(node, "lineno", 0),
                        getattr(node, "col_offset", 0),
                    ),
                )
                def _clear_target_names(target):
                    if isinstance(target, ast.Name):
                        yield target.id
                    elif isinstance(target, (ast.Tuple, ast.List)):
                        for element in target.elts:
                            yield from _clear_target_names(element)

                changed = True
                while changed:
                    changed = False
                    for node in nodes:
                        if isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)):
                            if _is_clear_purge_value(node.iter, aliases):
                                for name in _clear_target_names(node.target):
                                    if name not in aliases:
                                        aliases.add(name)
                                        changed = True
                        if isinstance(node, ast.Assign):
                            targets, value = node.targets, node.value
                        elif isinstance(node, (ast.AnnAssign, ast.NamedExpr, ast.AugAssign)):
                            targets, value = [node.target], node.value
                        else:
                            continue
                        if _is_clear_purge_value(value, aliases):
                            for target in targets:
                                if isinstance(target, ast.Name) and target.id not in aliases:
                                    aliases.add(target.id)
                                    changed = True
                    for candidate in nodes:
                        if not isinstance(candidate, ast.Call) or not (
                            isinstance(candidate.func, ast.Attribute)
                            and candidate.func.attr in {
                                "append", "extend", "insert", "update", "setdefault",
                                "add", "appendleft"
                            }
                            and isinstance(candidate.func.value, ast.Name)
                        ):
                            continue
                        if any(
                            _is_clear_purge_value(argument, aliases)
                            for argument in (
                                list(candidate.args)
                                + [keyword.value for keyword in candidate.keywords]
                            )
                        ):
                            receiver = candidate.func.value.id
                            if receiver not in aliases:
                                aliases.add(receiver)
                                changed = True
                return aliases

            def _is_clear_purge_call(node, aliases):
                if not isinstance(node, ast.Call):
                    return False
                return _is_clear_purge_value(node.func, aliases)

            def _clear_forwarded_purge_aliases(call, target, inherited_aliases):
                forwarded = set(inherited_aliases or ())
                positional = [*target.args.posonlyargs, *target.args.args]
                for index, argument in enumerate(call.args):
                    if index >= len(positional):
                        break
                    if _is_clear_purge_value(argument, inherited_aliases or ()):
                        forwarded.add(positional[index].arg)
                parameters = [
                    *target.args.posonlyargs,
                    *target.args.args,
                    *target.args.kwonlyargs,
                ]
                for keyword in call.keywords:
                    if keyword.arg is None:
                        continue
                    parameter = next(
                        (argument for argument in parameters if argument.arg == keyword.arg),
                        None,
                    )
                    if parameter is not None and _is_clear_purge_value(
                        keyword.value, inherited_aliases or ()
                    ):
                        forwarded.add(parameter.arg)
                return forwarded

            def _reachable_clear_helper_nodes(entry_helper, inherited_purge_aliases=None):
                pending = [(entry_helper, set(inherited_purge_aliases or ()))]
                visited = set()
                reachable_nodes = []
                reachable_purges = []
                while pending:
                    current, inherited_aliases = pending.pop()
                    visit_key = (id(current), tuple(sorted(inherited_aliases)))
                    if visit_key in visited:
                        continue
                    visited.add(visit_key)
                    current_nodes = list(_clear_handler_nodes(current))
                    reachable_nodes.extend(current_nodes)
                    local_functions = _clear_local_functions(current)
                    purge_aliases = _clear_purge_aliases(
                        current, inherited_aliases
                    )
                    for node in current_nodes:
                        if not isinstance(node, ast.Call):
                            continue
                        if _is_clear_purge_call(node, purge_aliases):
                            reachable_purges.append(node)
                        else:
                            target = _resolve_clear_helper(node, local_functions)
                            if target is not None:
                                forwarded_aliases = _clear_forwarded_purge_aliases(
                                    node, target, purge_aliases
                                )
                                pending.append((target, forwarded_aliases))
                return reachable_nodes, reachable_purges

            clear_nodes = list(_clear_handler_nodes(clear_handler))
            clear_local_functions = _clear_local_functions(clear_handler)
            purge_calls = []
            purge_action_nodes = []
            clear_purge_aliases = _clear_purge_aliases(clear_handler)
            for node in list(clear_nodes):
                if not isinstance(node, ast.Call):
                    continue
                if _is_clear_purge_call(node, clear_purge_aliases):
                    purge_calls.append(node)
                    purge_action_nodes.append(node)
                else:
                    helper = _resolve_clear_helper(node, clear_local_functions)
                    if helper is None:
                        continue
                    initial_aliases = _clear_forwarded_purge_aliases(
                        node, helper, clear_purge_aliases
                    )
                    helper_nodes, helper_purges = _reachable_clear_helper_nodes(
                        helper, initial_aliases
                    )
                    if helper_purges:
                        # Check guards at the handler's callsite, not at the
                        # helper's definition line; inspect helper bodies for
                        # the purge options and Discord fallback behavior.
                        purge_calls.append(node)
                        purge_action_nodes.extend(helper_purges)
                        clear_nodes.extend(helper_nodes)
            if purge_calls:
                def clear_guard_exits(statement):
                    return isinstance(statement, ast.If) and any(
                        isinstance(child, (ast.Return, ast.Raise))
                        for child in statement.body
                    )

                def has_count_bound(test, operator_type, bound):
                    return (
                        isinstance(test, ast.Compare)
                        and isinstance(test.left, ast.Name)
                        and test.left.id == "count"
                        and len(test.ops) == 1
                        and isinstance(test.ops[0], operator_type)
                        and len(test.comparators) == 1
                        and isinstance(test.comparators[0], ast.Constant)
                        and test.comparators[0].value == bound
                    )

                def is_out_of_range_count_test(test):
                    if not (
                        isinstance(test, ast.BoolOp)
                        and isinstance(test.op, ast.Or)
                        and len(test.values) == 2
                    ):
                        return False
                    return (
                        has_count_bound(test.values[0], ast.Lt, 1)
                        and has_count_bound(test.values[1], ast.Gt, 100)
                    ) or (
                        has_count_bound(test.values[1], ast.Lt, 1)
                        and has_count_bound(test.values[0], ast.Gt, 100)
                    )

                def guard_precedes_purge(predicate, purge_call):
                    return any(
                        isinstance(statement, ast.If)
                        and statement.lineno < purge_call.lineno
                        and predicate(statement.test)
                        and clear_guard_exits(statement)
                        for statement in clear_handler.body
                    )

                def is_manage_messages_denial(test):
                    return (
                        isinstance(test, ast.UnaryOp)
                        and isinstance(test.op, ast.Not)
                        and isinstance(test.operand, ast.Attribute)
                        and test.operand.attr == "manage_messages"
                        and isinstance(test.operand.value, ast.Attribute)
                        and test.operand.value.attr == "guild_permissions"
                        and isinstance(test.operand.value.value, ast.Attribute)
                        and test.operand.value.value.attr == "user"
                        and isinstance(test.operand.value.value.value, ast.Name)
                        and test.operand.value.value.value.id == "interaction"
                    )

                count_guard_ok = all(
                    guard_precedes_purge(is_out_of_range_count_test, purge_call)
                    for purge_call in purge_calls
                )
                permission_guard_ok = all(
                    guard_precedes_purge(is_manage_messages_denial, purge_call)
                    for purge_call in purge_calls
                )
                if not count_guard_ok or not permission_guard_ok:
                    errors.append(
                        "Команда /clear має блокувати кількість поза межами 1–100 "
                        "та відмовляти без Manage Messages."
                    )

                bulk_calls = [
                    node for node in purge_action_nodes
                    if any(
                        keyword.arg == "bulk"
                        and isinstance(keyword.value, ast.Constant)
                        and keyword.value.value is True
                        for keyword in node.keywords
                    )
                ]
                if bulk_calls:
                    old_message_fallback = any(
                        isinstance(node, ast.Compare)
                        and any(
                            isinstance(value, ast.Constant)
                            and value.value == 50034
                            for value in node.comparators
                        )
                        and any(isinstance(op, (ast.Eq, ast.Is)) for op in node.ops)
                        for node in clear_nodes
                    )
                    single_delete_fallback = any(
                        isinstance(node, ast.Call)
                        and isinstance(node.func, ast.Attribute)
                        and node.func.attr == "delete"
                        for node in clear_nodes
                    )
                    if not old_message_fallback or not single_delete_fallback:
                        errors.append(
                            "Команда /clear має повторювати видалення по одному "
                            "лише для Discord error 50034 (повідомлення старші за 14 днів)."
                        )

        unban_handler = function_map.get("unban")
        if unban_handler is not None:
            def _direct_awaited_guild_call(statement, method_name):
                if not isinstance(statement, ast.Expr) or not isinstance(statement.value, ast.Await):
                    return None
                call = statement.value.value
                if (
                    not isinstance(call, ast.Call)
                    or not isinstance(call.func, ast.Attribute)
                    or call.func.attr != method_name
                ):
                    return None
                receiver = call.func.value
                is_interaction_guild = (
                    isinstance(receiver, ast.Attribute)
                    and receiver.attr == "guild"
                    and isinstance(receiver.value, ast.Name)
                    and receiver.value.id == "interaction"
                )
                return call if is_interaction_guild else None

            # Only accept a lookup that is an executed statement in the same
            # straight-line block before the corresponding unban. A lookup
            # hidden in "if False", an unrelated branch, or a nested helper
            # must not authorize an unban elsewhere.
            executable_blocks = [unban_handler.body]
            executable_blocks.extend(
                statement.body
                for statement in unban_handler.body
                if isinstance(statement, ast.Try)
            )
            block_calls = []
            for block in executable_blocks:
                fetches = []
                actions = []
                for index, statement in enumerate(block):
                    fetch = _direct_awaited_guild_call(statement, "fetch_ban")
                    action = _direct_awaited_guild_call(statement, "unban")
                    if fetch is not None:
                        fetches.append((index, fetch))
                    if action is not None:
                        actions.append((index, action))
                block_calls.append((block, fetches, actions))

            def _unban_handler_nodes(root):
                pending = list(root.body)
                while pending:
                    node = pending.pop()
                    yield node
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                        continue
                    pending.extend(ast.iter_child_nodes(node))

            unban_module_functions = {
                node.name: node for node in main_tree.body
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            }
            unban_owner = parent_nodes.get(unban_handler)
            while unban_owner is not None and not isinstance(unban_owner, ast.ClassDef):
                unban_owner = parent_nodes.get(unban_owner)
            unban_class_functions = {
                node.name: node for node in unban_owner.body
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            } if unban_owner is not None else {}

            def _unban_class_method_from_value(value):
                if (
                    isinstance(value, ast.Attribute)
                    and isinstance(value.value, ast.Name)
                    and value.value.id in {"self", "cls"}
                ):
                    return unban_class_functions.get(value.attr)
                if (
                    isinstance(value, ast.Call)
                    and isinstance(value.func, ast.Name)
                    and value.func.id == "getattr"
                    and len(value.args) >= 2
                    and isinstance(value.args[0], ast.Name)
                    and value.args[0].id in {"self", "cls"}
                    and isinstance(value.args[1], ast.Constant)
                    and isinstance(value.args[1].value, str)
                ):
                    return unban_class_functions.get(value.args[1].value)
                return None

            def _resolve_unban_helper(call, local_functions):
                if isinstance(call.func, ast.Name):
                    return (
                        local_functions.get(call.func.id)
                        or unban_module_functions.get(call.func.id)
                    )
                return _unban_class_method_from_value(call.func)

            def _unban_local_functions(scope):
                local = {}
                assignments = []
                pending = list(scope.body)
                while pending:
                    candidate = pending.pop()
                    if isinstance(candidate, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        local.setdefault(candidate.name, candidate)
                        continue
                    if isinstance(candidate, (ast.ClassDef, ast.Lambda)):
                        continue
                    if isinstance(candidate, ast.Assign):
                        assignments.append((candidate.targets, candidate.value))
                    elif isinstance(candidate, ast.AnnAssign):
                        assignments.append(([candidate.target], candidate.value))
                    elif isinstance(candidate, ast.NamedExpr):
                        assignments.append(([candidate.target], candidate.value))
                    pending.extend(ast.iter_child_nodes(candidate))
                changed = True
                while changed:
                    changed = False
                    for targets, value in assignments:
                        target_function = (
                            local.get(value.id) or unban_module_functions.get(value.id)
                            if isinstance(value, ast.Name) else
                            _unban_class_method_from_value(value)
                        )
                        if target_function is None:
                            continue
                        for target in targets:
                            if isinstance(target, ast.Name) and target.id not in local:
                                local[target.id] = target_function
                                changed = True
                return local

            unban_nodes = list(_unban_handler_nodes(unban_handler))
            pending_helpers = []
            local_functions = _unban_local_functions(unban_handler)
            unban_call_scopes = {
                id(node): local_functions for node in unban_nodes
            }
            for node in unban_nodes:
                if isinstance(node, ast.Call):
                    helper = _resolve_unban_helper(node, local_functions)
                    if helper is not None:
                        pending_helpers.append(helper)
            visited_helpers = set()
            while pending_helpers:
                helper = pending_helpers.pop()
                if id(helper) in visited_helpers:
                    continue
                visited_helpers.add(id(helper))
                helper_nodes = list(_unban_handler_nodes(helper))
                unban_nodes.extend(helper_nodes)
                local_functions = _unban_local_functions(helper)
                for node in helper_nodes:
                    unban_call_scopes[id(node)] = local_functions
                for node in helper_nodes:
                    if isinstance(node, ast.Call):
                        target = _resolve_unban_helper(node, local_functions)
                        if target is not None:
                            pending_helpers.append(target)

            unban_getattr_aliases = {"getattr"}
            unban_builtins_aliases = {"builtins"}
            unban_operator_aliases = {"operator"}
            unban_attrgetter_aliases = {"attrgetter"}
            unban_methodcaller_aliases = {"methodcaller"}
            for import_node in ast.walk(main_tree):
                if isinstance(import_node, ast.Import):
                    for imported in import_node.names:
                        if imported.name == "builtins":
                            unban_builtins_aliases.add(
                                imported.asname or imported.name
                            )
                        elif imported.name == "operator":
                            unban_operator_aliases.add(
                                imported.asname or imported.name
                            )
                elif isinstance(import_node, ast.ImportFrom):
                    if import_node.module == "builtins":
                        for imported in import_node.names:
                            if imported.name == "getattr":
                                unban_getattr_aliases.add(
                                    imported.asname or imported.name
                                )
                    elif import_node.module == "operator":
                        for imported in import_node.names:
                            if imported.name == "attrgetter":
                                unban_attrgetter_aliases.add(
                                    imported.asname or imported.name
                                )
                            elif imported.name == "methodcaller":
                                unban_methodcaller_aliases.add(
                                    imported.asname or imported.name
                                )

            changed_unban_getattr_aliases = True
            while changed_unban_getattr_aliases:
                changed_unban_getattr_aliases = False
                for candidate in unban_nodes:
                    if isinstance(candidate, ast.Assign):
                        targets, value = candidate.targets, candidate.value
                    elif isinstance(candidate, (ast.AnnAssign, ast.NamedExpr)):
                        targets, value = [candidate.target], candidate.value
                    else:
                        continue
                    is_getattr_alias = (
                        isinstance(value, ast.Name)
                        and value.id in unban_getattr_aliases
                    ) or (
                        isinstance(value, ast.Attribute)
                        and value.attr == "getattr"
                        and isinstance(value.value, ast.Name)
                        and value.value.id in unban_builtins_aliases
                    )
                    if is_getattr_alias:
                        for target in targets:
                            if (
                                isinstance(target, ast.Name)
                                and target.id not in unban_getattr_aliases
                            ):
                                unban_getattr_aliases.add(target.id)
                                changed_unban_getattr_aliases = True

            def _is_unban_guild_receiver(value):
                is_interaction_guild = (
                    isinstance(value, ast.Attribute)
                    and value.attr == "guild"
                    and isinstance(value.value, ast.Name)
                    and value.value.id == "interaction"
                )
                is_getattr_guild = (
                    isinstance(value, ast.Call)
                    and len(value.args) >= 2
                    and (
                        (
                            isinstance(value.func, ast.Name)
                            and value.func.id in unban_getattr_aliases
                        )
                        or (
                            isinstance(value.func, ast.Attribute)
                            and value.func.attr == "getattr"
                            and isinstance(value.func.value, ast.Name)
                            and value.func.value.id in unban_builtins_aliases
                        )
                    )
                    and isinstance(value.args[0], ast.Name)
                    and value.args[0].id == "interaction"
                    and isinstance(value.args[1], ast.Constant)
                    and value.args[1].value == "guild"
                )
                return is_interaction_guild or is_getattr_guild or (
                    isinstance(value, ast.Name)
                    and value.id in unban_guild_aliases
                )

            unban_guild_aliases = {"guild"}
            unban_root_functions = _unban_local_functions(unban_handler)
            changed_unban_guild_aliases = True
            while changed_unban_guild_aliases:
                changed_unban_guild_aliases = False
                for candidate in unban_nodes:
                    if isinstance(candidate, ast.Assign):
                        targets, value = candidate.targets, candidate.value
                    elif isinstance(candidate, (ast.AnnAssign, ast.NamedExpr)):
                        targets, value = [candidate.target], candidate.value
                    else:
                        targets, value = [], None
                    is_guild_value = _is_unban_guild_receiver(value)
                    if is_guild_value:
                        for target in targets:
                            if (
                                isinstance(target, ast.Name)
                                and target.id not in unban_guild_aliases
                            ):
                                unban_guild_aliases.add(target.id)
                                changed_unban_guild_aliases = True

                    if not isinstance(candidate, ast.Call):
                        continue
                    helper = _resolve_unban_helper(
                        candidate,
                        unban_call_scopes.get(id(candidate), unban_root_functions),
                    )
                    if helper is None:
                        continue
                    parameters = [
                        *helper.args.posonlyargs,
                        *helper.args.args,
                        *helper.args.kwonlyargs,
                    ]
                    offset = (
                        1
                        if isinstance(candidate.func, ast.Attribute)
                        and isinstance(candidate.func.value, ast.Name)
                        and candidate.func.value.id in {"self", "cls"}
                        else 0
                    )
                    for index, argument in enumerate(candidate.args):
                        parameter_index = index + offset
                        if (
                            parameter_index < len(parameters)
                            and _is_unban_guild_receiver(argument)
                            and parameters[parameter_index].arg not in unban_guild_aliases
                        ):
                            unban_guild_aliases.add(parameters[parameter_index].arg)
                            changed_unban_guild_aliases = True
                    for keyword in candidate.keywords:
                        if keyword.arg is None or not _is_unban_guild_receiver(keyword.value):
                            continue
                        parameter = next(
                            (item for item in parameters if item.arg == keyword.arg),
                            None,
                        )
                        if parameter is not None and parameter.arg not in unban_guild_aliases:
                            unban_guild_aliases.add(parameter.arg)
                            changed_unban_guild_aliases = True

            def _is_unban_attrgetter_call(value):
                if not (
                    isinstance(value, ast.Call)
                    and isinstance(value.func, ast.Call)
                ):
                    return False
                factory = value.func
                is_attrgetter = (
                    isinstance(factory.func, ast.Name)
                    and factory.func.id in unban_attrgetter_aliases
                ) or (
                    isinstance(factory.func, ast.Attribute)
                    and factory.func.attr == "attrgetter"
                    and isinstance(factory.func.value, ast.Name)
                    and factory.func.value.id in unban_operator_aliases
                )
                return is_attrgetter and any(
                    not isinstance(argument, ast.Constant)
                    or (
                        isinstance(argument.value, str)
                        and argument.value.split(".")[-1] == "unban"
                    )
                    for argument in factory.args
                )

            def _is_unban_methodcaller_factory(value):
                if not isinstance(value, ast.Call) or not value.args:
                    return False
                is_methodcaller = (
                    isinstance(value.func, ast.Name)
                    and value.func.id in unban_methodcaller_aliases
                ) or (
                    isinstance(value.func, ast.Attribute)
                    and value.func.attr == "methodcaller"
                    and isinstance(value.func.value, ast.Name)
                    and value.func.value.id in unban_operator_aliases
                )
                return is_methodcaller and (
                    not isinstance(value.args[0], ast.Constant)
                    or value.args[0].value == "unban"
                )

            def _is_unban_getattr_call(value):
                if _is_unban_attrgetter_call(value):
                    return True
                is_getattr_call = (
                    isinstance(value, ast.Call)
                    and (
                        (
                            isinstance(value.func, ast.Name)
                            and value.func.id in unban_getattr_aliases
                        )
                        or (
                            isinstance(value.func, ast.Attribute)
                            and value.func.attr == "getattr"
                            and isinstance(value.func.value, ast.Name)
                            and value.func.value.id in unban_builtins_aliases
                        )
                    )
                )
                if not is_getattr_call or len(value.args) < 2:
                    return False
                method_name = value.args[1]
                if (
                    isinstance(method_name, ast.Constant)
                    and isinstance(method_name.value, str)
                ):
                    return method_name.value == "unban"
                # A non-constant method selected from the guild may resolve to
                # unban. Fail closed for direct calls and forwarded callbacks.
                return _is_unban_guild_receiver(value.args[0])

            unban_bound_getattribute_aliases = set()
            unban_unbound_getattribute_aliases = set()
            changed_unban_getattribute_aliases = True
            while changed_unban_getattribute_aliases:
                changed_unban_getattribute_aliases = False
                for candidate in unban_nodes:
                    if isinstance(candidate, ast.Assign):
                        targets, value = candidate.targets, candidate.value
                    elif isinstance(candidate, (ast.AnnAssign, ast.NamedExpr)):
                        targets, value = [candidate.target], candidate.value
                    else:
                        continue
                    alias_kind = None
                    if (
                        isinstance(value, ast.Attribute)
                        and value.attr == "__getattribute__"
                    ):
                        receiver = value.value
                        if (
                            isinstance(receiver, ast.Name)
                            and receiver.id in {"self", "cls"}
                        ):
                            alias_kind = "bound"
                        elif (
                            isinstance(receiver, ast.Name)
                            and receiver.id == "object"
                        ) or (
                            isinstance(receiver, ast.Call)
                            and isinstance(receiver.func, ast.Name)
                            and receiver.func.id == "type"
                            and receiver.args
                            and isinstance(receiver.args[0], ast.Name)
                            and receiver.args[0].id in {"self", "cls"}
                        ):
                            alias_kind = "unbound"
                    elif (
                        isinstance(value, ast.Call)
                        and len(value.args) >= 2
                        and isinstance(value.args[1], ast.Constant)
                        and value.args[1].value == "__getattribute__"
                        and (
                            (
                                isinstance(value.func, ast.Name)
                                and value.func.id in unban_getattr_aliases
                            )
                            or (
                                isinstance(value.func, ast.Attribute)
                                and value.func.attr == "getattr"
                                and isinstance(value.func.value, ast.Name)
                                and value.func.value.id in unban_builtins_aliases
                            )
                        )
                    ):
                        receiver = value.args[0]
                        if (
                            isinstance(receiver, ast.Name)
                            and receiver.id in {"self", "cls"}
                        ):
                            alias_kind = "bound"
                        elif (
                            isinstance(receiver, ast.Name)
                            and receiver.id == "object"
                        ) or (
                            isinstance(receiver, ast.Call)
                            and isinstance(receiver.func, ast.Name)
                            and receiver.func.id == "type"
                            and receiver.args
                            and isinstance(receiver.args[0], ast.Name)
                            and receiver.args[0].id in {"self", "cls"}
                        ):
                            alias_kind = "unbound"
                    elif isinstance(value, ast.Name):
                        if value.id in unban_bound_getattribute_aliases:
                            alias_kind = "bound"
                        elif value.id in unban_unbound_getattribute_aliases:
                            alias_kind = "unbound"
                    if alias_kind:
                        destination = (
                            unban_bound_getattribute_aliases
                            if alias_kind == "bound"
                            else unban_unbound_getattribute_aliases
                        )
                        for target in targets:
                            if (
                                isinstance(target, ast.Name)
                                and target.id not in destination
                            ):
                                destination.add(target.id)
                                changed_unban_getattribute_aliases = True

            unban_action_aliases = set()
            changed_unban_aliases = True
            while changed_unban_aliases:
                changed_unban_aliases = False
                for candidate in unban_nodes:
                    if isinstance(candidate, ast.Assign):
                        targets, value = candidate.targets, candidate.value
                    elif isinstance(candidate, (ast.AnnAssign, ast.NamedExpr)):
                        targets, value = [candidate.target], candidate.value
                    else:
                        continue
                    is_action = (
                        _is_unban_getattr_call(value)
                        or _is_unban_methodcaller_factory(value)
                        or (
                            isinstance(value, ast.Attribute)
                            and value.attr == "unban"
                            and isinstance(value.value, ast.Attribute)
                            and value.value.attr == "guild"
                            and isinstance(value.value.value, ast.Name)
                            and value.value.value.id == "interaction"
                        )
                        or (
                            isinstance(value, ast.Name)
                            and value.id in unban_action_aliases
                        )
                    )
                    if is_action:
                        for target in targets:
                            if (
                                isinstance(target, ast.Name)
                                and target.id not in unban_action_aliases
                            ):
                                unban_action_aliases.add(target.id)
                                changed_unban_aliases = True

            def _is_unban_callback_source(value):
                if (
                    isinstance(value, ast.Attribute)
                    and value.attr == "unban"
                    and isinstance(value.value, ast.Attribute)
                    and value.value.attr == "guild"
                    and isinstance(value.value.value, ast.Name)
                    and value.value.value.id == "interaction"
                ):
                    return True
                if _is_unban_getattr_call(value):
                    return True
                if (
                    isinstance(value, ast.Name)
                    and (
                        value.id in unban_action_aliases
                        or value.id in unban_callback_containers
                    )
                ):
                    return True
                if isinstance(value, ast.Call) and (
                    isinstance(value.func, ast.Name)
                    and value.func.id in {"list", "tuple", "set", "dict"}
                    and (
                        any(_is_unban_callback_source(argument) for argument in value.args)
                        or any(
                            _is_unban_callback_source(keyword.value)
                            for keyword in value.keywords
                        )
                    )
                ):
                    return True
                if (
                    isinstance(value, ast.Call)
                    and isinstance(value.func, ast.Attribute)
                    and value.func.attr in {
                        "pop", "popitem", "popleft", "get", "values", "items", "__getitem__"
                    }
                    and isinstance(value.func.value, ast.Name)
                    and value.func.value.id in unban_callback_containers
                ):
                    return True
                # Iteration is another common way to extract a callback:
                # next(iter(callbacks))(...).
                if (
                    isinstance(value, ast.Call)
                    and isinstance(value.func, ast.Name)
                    and value.func.id in {"iter", "next"}
                    and any(_is_unban_callback_source(arg) for arg in value.args)
                ):
                    return True
                if isinstance(value, (ast.List, ast.Tuple, ast.Set)):
                    return any(_is_unban_callback_source(item) for item in value.elts)
                if isinstance(value, ast.Dict):
                    return any(
                        _is_unban_callback_source(item)
                        for item in value.values
                        if item is not None
                    )
                if isinstance(value, ast.Subscript) and _is_unban_callback_source(value.value):
                    return True
                if isinstance(value, ast.Subscript) or (
                    isinstance(value, ast.Call)
                    and isinstance(value.func, ast.Attribute)
                    and value.func.attr in {
                        "pop", "popitem", "popleft", "get", "__getitem__"
                    }
                ):
                    container = (
                        value.value if isinstance(value, ast.Subscript)
                        else value.func.value
                    )
                    while isinstance(container, ast.Subscript):
                        container = container.value
                    if (
                        isinstance(container, ast.Name)
                        and container.id in unban_callback_containers
                    ):
                        return True
                return False

            unban_callback_containers = set()

            def _unban_target_names(target):
                if isinstance(target, ast.Name):
                    yield target.id
                elif isinstance(target, (ast.Tuple, ast.List)):
                    for element in target.elts:
                        yield from _unban_target_names(element)

            changed_unban_containers = True
            while changed_unban_containers:
                changed_unban_containers = False
                for candidate in unban_nodes:
                    if isinstance(candidate, (ast.For, ast.AsyncFor, ast.comprehension)):
                        if _is_unban_callback_source(candidate.iter):
                            for name in _unban_target_names(candidate.target):
                                if name not in unban_action_aliases:
                                    unban_action_aliases.add(name)
                                    changed_unban_containers = True
                    if isinstance(candidate, ast.Assign):
                        targets, value = candidate.targets, candidate.value
                    elif isinstance(candidate, (ast.AnnAssign, ast.NamedExpr)):
                        targets, value = [candidate.target], candidate.value
                    elif isinstance(candidate, ast.AugAssign):
                        targets, value = [candidate.target], candidate.value
                    else:
                        continue
                    # Recurse through nested containers and recognize augmented
                    # assignments (+= / |=), not just direct list/dict literals.
                    contains_callback = _is_unban_callback_source(value)
                    if contains_callback:
                        for target in targets:
                            if (
                                isinstance(target, ast.Name)
                                and target.id not in unban_callback_containers
                            ):
                                unban_callback_containers.add(target.id)
                                changed_unban_containers = True

                for call in (
                    child
                    for root in unban_nodes
                    for child in ast.walk(root)
                    if isinstance(child, ast.Call)
                ):
                    if not (
                        isinstance(call.func, ast.Attribute)
                        and call.func.attr in {
                            "append", "extend", "insert", "update", "setdefault",
                            "add", "appendleft"
                        }
                        and isinstance(call.func.value, ast.Name)
                    ):
                        continue
                    receiver = call.func.value.id
                    if any(
                        _is_unban_callback_source(argument)
                        for argument in (
                            list(call.args)
                            + [keyword.value for keyword in call.keywords]
                        )
                    ) and receiver not in unban_callback_containers:
                        unban_callback_containers.add(receiver)
                        changed_unban_containers = True

            def _contains_unban_callback_value(value):
                if (
                    isinstance(value, ast.Attribute)
                    and value.attr == "unban"
                    and isinstance(value.value, ast.Attribute)
                    and value.value.attr == "guild"
                    and isinstance(value.value.value, ast.Name)
                    and value.value.value.id == "interaction"
                ):
                    return True
                if _is_unban_getattr_call(value):
                    return True
                if (
                    isinstance(value, ast.Name)
                    and value.id in unban_action_aliases
                ):
                    return True
                if (
                    isinstance(value, ast.Name)
                    and value.id in unban_callback_containers
                ):
                    return True
                if _is_unban_callback_source(value):
                    return True
                return False

            def _is_dynamic_unban_class_dispatch(call):
                # An unresolved method selected dynamically from the Cog can
                # reach a helper containing guild.unban; fail closed rather
                # than assuming the unknown target is harmless.
                if not isinstance(call, ast.Call):
                    return False
                target = call.func
                if (
                    (
                        isinstance(target, ast.Name)
                        and target.id in unban_getattr_aliases
                    )
                    or (
                        isinstance(target, ast.Attribute)
                        and target.attr == "getattr"
                        and isinstance(target.value, ast.Name)
                        and target.value.id in unban_builtins_aliases
                    )
                ) and len(call.args) >= 2:
                    receiver, method_name = call.args[:2]
                    if (
                        isinstance(receiver, ast.Name)
                        and receiver.id in {"self", "cls"}
                    ):
                        return not (
                            isinstance(method_name, ast.Constant)
                            and isinstance(method_name.value, str)
                        )
                if (
                    isinstance(target, ast.Attribute)
                    and target.attr == "__getattribute__"
                    and isinstance(target.value, ast.Name)
                    and target.value.id in {"self", "cls"}
                    and call.args
                ):
                    method_name = call.args[0]
                    return not (
                        isinstance(method_name, ast.Constant)
                        and isinstance(method_name.value, str)
                    )
                if (
                    isinstance(target, ast.Name)
                    and target.id in unban_bound_getattribute_aliases
                    and call.args
                ):
                    method_name = call.args[0]
                    return not (
                        isinstance(method_name, ast.Constant)
                        and isinstance(method_name.value, str)
                    )
                if (
                    isinstance(target, ast.Name)
                    and target.id in unban_unbound_getattribute_aliases
                    and len(call.args) >= 2
                    and isinstance(call.args[0], ast.Name)
                    and call.args[0].id in {"self", "cls"}
                ):
                    method_name = call.args[1]
                    return not (
                        isinstance(method_name, ast.Constant)
                        and isinstance(method_name.value, str)
                    )
                if (
                    isinstance(target, ast.Attribute)
                    and target.attr == "__getattribute__"
                    and isinstance(target.value, ast.Name)
                    and target.value.id == "object"
                    and len(call.args) >= 2
                    and isinstance(call.args[0], ast.Name)
                    and call.args[0].id in {"self", "cls"}
                ):
                    method_name = call.args[1]
                    return not (
                        isinstance(method_name, ast.Constant)
                        and isinstance(method_name.value, str)
                    )
                if (
                    isinstance(target, ast.Attribute)
                    and target.attr == "__getattribute__"
                    and isinstance(target.value, ast.Call)
                    and isinstance(target.value.func, ast.Name)
                    and target.value.func.id == "type"
                    and target.value.args
                    and isinstance(target.value.args[0], ast.Name)
                    and target.value.args[0].id in {"self", "cls"}
                    and len(call.args) >= 2
                    and isinstance(call.args[0], ast.Name)
                    and call.args[0].id in {"self", "cls"}
                ):
                    method_name = call.args[1]
                    return not (
                        isinstance(method_name, ast.Constant)
                        and isinstance(method_name.value, str)
                    )
                return False

            all_unban_calls = [
                node for node in unban_nodes
                if isinstance(node, ast.Call)
                and (
                    (
                        isinstance(node.func, ast.Attribute)
                        and node.func.attr == "unban"
                    )
                    or _is_unban_getattr_call(node.func)
                    or _is_unban_methodcaller_factory(node.func)
                    or _is_unban_callback_source(node.func)
                    or _is_dynamic_unban_class_dispatch(node)
                    or (
                        isinstance(node.func, ast.Name)
                        and node.func.id in unban_action_aliases
                    )
                    or (
                        _resolve_unban_helper(
                            node, _unban_local_functions(unban_handler)
                        ) is not None
                        and any(
                            _contains_unban_callback_value(argument)
                            for argument in (
                                list(node.args)
                                + [keyword.value for keyword in node.keywords]
                            )
                        )
                    )
                )
            ]
            def _call_argument_name(call):
                if not call.args:
                    return None
                argument = call.args[0]
                return argument.id if isinstance(argument, ast.Name) else None

            if all_unban_calls:
                safe_actions = [
                    (index, action)
                    for block, fetches, actions in block_calls
                    for index, action in actions
                    if any(
                        fetch_index < index
                        and _call_argument_name(fetch) == _call_argument_name(action)
                        and _call_argument_name(action) is not None
                        and not any(
                            isinstance(node, ast.Name)
                            and node.id == _call_argument_name(action)
                            and isinstance(node.ctx, (ast.Store, ast.Del))
                            for statement in block[fetch_index + 1:index]
                            for node in ast.walk(statement)
                        )
                        for fetch_index, fetch in fetches
                    )
                ]
                if len(safe_actions) != len(all_unban_calls):
                    errors.append(
                        "Команда /unban має виконати interaction.guild.fetch_ban() "
                        "для того самого користувача в тому самому блоці перед кожною "
                        "дією interaction.guild.unban()."
                    )

    # Every generated Discord bot must expose a deterministic, offline self-test.
    # Bot 2 has additional domain-specific assertions below; Bot 1 still needs
    # an import/startup contract that can run without DISCORD_TOKEN or network access.
    main_tree_for_self_test = python_trees.get("main.py")
    if main_tree_for_self_test is None:
        errors.append("Згенерований Discord-бот має містити синхронну run_self_tests() для офлайн-перевірки.")
    else:
        self_test_functions = {
            node.name: node
            for node in main_tree_for_self_test.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        self_test_runner = self_test_functions.get("run_self_tests")
        if self_test_runner is None:
            errors.append("Згенерований Discord-бот має містити run_self_tests() для ізольованої перевірки.")
        else:
            if not isinstance(self_test_runner, ast.FunctionDef):
                errors.append("run_self_tests() має бути звичайною синхронною функцією, щоб CLI запускав її без Gateway.")
            if not any(isinstance(node, ast.Assert) for node in ast.walk(self_test_runner)):
                errors.append("run_self_tests() має містити assert-перевірки працездатності проєкту.")
            forbidden_self_test_calls = {
                "run", "start", "main", "connect", "create_pool", "ClientSession",
                "TCPSite", "create_subprocess_exec", "create_subprocess_shell",
                "get", "post", "put", "delete", "request", "urlopen", "fetch",
                "send", "open_connection", "create_connection",
                "Popen", "call", "check_call", "check_output", "getoutput",
                "getstatusoutput", "system", "popen", "spawn", "fork", "forkpty",
                "execv", "execve", "execl", "execlp", "execle", "execvp", "execvpe",
                "posix_spawn", "posix_spawnp", "startfile", "kill", "killpg", "waitpid",
                "eval", "exec", "compile", "__import__", "Process",
                "start_new_thread", "run_in_executor",
                "getattr", "vars", "locals", "globals", "dir",
                "__getattribute__", "__getattr__",
            }
            # Resolve imported network callables under their local aliases too.
            forbidden_network_modules = {
                "requests", "httpx", "aiohttp", "urllib", "urllib3", "socket",
                "websockets", "asyncpg", "psycopg", "psycopg2", "pymongo",
                "motor", "redis", "openai", "groq", "sqlalchemy",
                "builtins", "importlib",
            }
            forbidden_network_call_names = {
                "get", "post", "put", "delete", "patch", "head", "options",
                "request", "open", "urlopen", "build_opener", "socket",
                "open_connection", "create_connection", "create_datagram_endpoint",
                "create_unix_connection", "connect", "fetch", "execute",
                "executemany", "ClientSession",
                "Session", "create_pool", "OpenAI", "AsyncOpenAI", "Groq",
                "AsyncGroq", "Client", "AsyncClient", "MongoClient",
                "AsyncIOMotorClient", "Redis", "ConnectionPool", "create_engine",
                "PoolManager", "ProxyManager", "HTTPConnectionPool",
                "HTTPSConnectionPool", "session", "__import__", "import_module", "reload",
            }
            for import_node in ast.walk(main_tree_for_self_test):
                if (
                    isinstance(import_node, ast.ImportFrom)
                    and (import_node.module or "").split(".", 1)[0]
                    in forbidden_network_modules
                ):
                    for imported in import_node.names:
                        if imported.name in forbidden_network_call_names:
                            forbidden_self_test_calls.add(imported.asname or imported.name)
            forbidden_self_test_modules = {
                "subprocess", "multiprocessing", "importlib",
                *forbidden_network_modules,
            }
            imports_unsafe_runtime = any(
                (
                    isinstance(node, ast.Import)
                    and any(
                        alias.name.split(".", 1)[0] in forbidden_self_test_modules
                        for alias in node.names
                    )
                )
                or (
                    isinstance(node, ast.ImportFrom)
                    and (
                        (node.module or "").split(".", 1)[0] in forbidden_self_test_modules
                        or any(
                            alias.name in forbidden_self_test_calls
                            for alias in node.names
                        )
                    )
                )
                for node in ast.walk(self_test_runner)
            )
            calls_unsafe_runtime = any(
                isinstance(node, ast.Call)
                and (
                    (isinstance(node.func, ast.Name) and node.func.id in forbidden_self_test_calls)
                    or (isinstance(node.func, ast.Attribute) and node.func.attr in forbidden_self_test_calls)
                    or _is_dynamic_builtin_lookup(node.func)
                )
                for node in ast.walk(self_test_runner)
            )
            references_unsafe_runtime = any(
                (
                    isinstance(node, ast.Constant)
                    and isinstance(node.value, str)
                    and node.value in forbidden_self_test_calls
                )
                or (
                    isinstance(node, ast.Attribute)
                    and node.attr in forbidden_self_test_calls
                )
                for node in ast.walk(self_test_runner)
            )
            if imports_unsafe_runtime or calls_unsafe_runtime or references_unsafe_runtime:
                errors.append("run_self_tests() не повинен запускати Gateway, HTTP-сервер, базу даних, мережеві запити або зовнішні процеси.")
            if any(isinstance(node, ast.Constant) and node.value == "DISCORD_TOKEN" for node in ast.walk(self_test_runner)):
                errors.append("run_self_tests() не повинен читати DISCORD_TOKEN.")

        has_sys_import = any(
            isinstance(node, ast.Import) and any(alias.name == "sys" for alias in node.names)
            for node in main_tree_for_self_test.body
        )
        self_test_cli_ready = False
        for guard in ast.walk(main_tree_for_self_test):
            is_main_guard = (
                isinstance(guard, ast.If)
                and isinstance(guard.test, ast.Compare)
                and isinstance(guard.test.left, ast.Name)
                and guard.test.left.id == "__name__"
                and any(isinstance(item, ast.Constant) and item.value == "__main__" for item in guard.test.comparators)
            )
            if not is_main_guard:
                continue
            for candidate in ast.walk(guard):
                if not isinstance(candidate, ast.If):
                    continue
                has_flag = any(isinstance(item, ast.Constant) and item.value == "--self-test" for item in ast.walk(candidate.test))
                uses_sys_argv = any(
                    isinstance(item, ast.Attribute)
                    and isinstance(item.value, ast.Name)
                    and item.value.id == "sys"
                    and item.attr == "argv"
                    for item in ast.walk(candidate.test)
                )
                calls_runner = any(
                    isinstance(item, ast.Call) and isinstance(item.func, ast.Name) and item.func.id == "run_self_tests"
                    for statement in candidate.body for item in ast.walk(statement)
                )
                starts_main_in_else = any(
                    isinstance(item, ast.Call)
                    and isinstance(item.func, ast.Attribute)
                    and item.func.attr == "run"
                    and any(isinstance(child, ast.Name) and child.id == "main" for child in ast.walk(item))
                    for statement in candidate.orelse for item in ast.walk(statement)
                )
                if has_flag and uses_sys_argv and calls_runner and starts_main_in_else and has_sys_import:
                    self_test_cli_ready = True
                    break
            if self_test_cli_ready:
                break
        if not self_test_cli_ready:
            errors.append("main entrypoint має використовувати import sys та sys.argv для --self-test, запускати run_self_tests(), а asyncio.run(main()) — лише в іншій гілці.")


    if require_discord and main_code:
        main_tree = python_trees.get("main.py")
        if main_tree is not None:
            # Module-level statements execute before the --self-test dispatch.
            # A generated bot must not require its Discord token at import time.
            def _module_execution_nodes(root):
                pending = list(root.body)
                while pending:
                    node = pending.pop()
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        # Decorators, defaults and annotations are evaluated when
                        # the function is defined, even though its body is deferred.
                        pending.extend(node.decorator_list)
                        pending.extend(node.args.defaults)
                        pending.extend(value for value in node.args.kw_defaults if value is not None)
                        annotated_args = (
                            list(node.args.posonlyargs)
                            + list(node.args.args)
                            + list(node.args.kwonlyargs)
                        )
                        if node.args.vararg is not None:
                            annotated_args.append(node.args.vararg)
                        if node.args.kwarg is not None:
                            annotated_args.append(node.args.kwarg)
                        pending.extend(arg.annotation for arg in annotated_args if arg.annotation is not None)
                        if node.returns is not None:
                            pending.append(node.returns)
                        continue
                    if isinstance(node, ast.Lambda):
                        # Lambda defaults execute at definition time; its body does not.
                        pending.extend(node.args.defaults)
                        pending.extend(value for value in node.args.kw_defaults if value is not None)
                        continue
                    yield node
                    pending.extend(ast.iter_child_nodes(node))

            top_level_token_access = any(
                (
                    isinstance(node, ast.Constant)
                    and node.value == "DISCORD_TOKEN"
                )
                or (
                    isinstance(node, ast.Name)
                    and node.id == "DISCORD_TOKEN"
                )
                for statement in main_tree.body
                for node in _module_execution_nodes(ast.Module(body=[statement], type_ignores=[]))
            )
            if top_level_token_access:
                errors.append(
                    "Discord-проєкт не повинен вимагати DISCORD_TOKEN під час імпорту: "
                    "перенеси читання токена всередину main(), щоб --self-test працював без секретів."
                )

            # Only module-level functions are executable self-test entrypoints.
            # Nested definitions are not visible to the module-level runner.
            functions = {
                node.name: node
                for node in main_tree.body
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            }

            def _function_body_nodes(function_node):
                pending = list(function_node.body)
                while pending:
                    node = pending.pop()
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                        continue
                    yield node
                    pending.extend(ast.iter_child_nodes(node))

            def _reachable_function_body_nodes(function_node):
                """Walk executable statements, pruning statically unreachable branches."""
                pending = list(reversed(function_node.body))
                while pending:
                    node = pending.pop()
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                        continue
                    yield node
                    if isinstance(node, ast.If):
                        # The condition itself is always evaluated, even when
                        # one branch can be pruned as statically unreachable.
                        pending.append(node.test)
                        if isinstance(node.test, ast.Constant) and node.test.value is True:
                            pending.extend(reversed(node.body))
                        elif isinstance(node.test, ast.Constant) and node.test.value is False:
                            pending.extend(reversed(node.orelse))
                        else:
                            pending.extend(reversed(node.orelse))
                            pending.extend(reversed(node.body))
                        continue
                    if isinstance(node, ast.While) and isinstance(node.test, ast.Constant) and node.test.value is False:
                        pending.extend(reversed(node.orelse))
                        continue
                    pending.extend(reversed(list(ast.iter_child_nodes(node))))
            test_functions = {
                name: node for name, node in functions.items()
                if name.startswith("test_")
            }

            # Follow simple aliases of local functions as well as direct
            # calls, so helper = unsafe_helper; helper() cannot hide a side effect.
            local_function_aliases = dict(functions)
            changed_local_function_aliases = True
            while changed_local_function_aliases:
                changed_local_function_aliases = False
                for alias_node in ast.walk(main_tree):
                    if isinstance(alias_node, ast.Assign):
                        alias_targets, alias_value = alias_node.targets, alias_node.value
                    elif isinstance(alias_node, (ast.AnnAssign, ast.NamedExpr)):
                        alias_targets, alias_value = [alias_node.target], alias_node.value
                    else:
                        continue
                    if not (
                        isinstance(alias_value, ast.Name)
                        and alias_value.id in local_function_aliases
                    ):
                        continue
                    target_function = local_function_aliases[alias_value.id]
                    for alias_target in alias_targets:
                        if (
                            isinstance(alias_target, ast.Name)
                            and alias_target.id not in local_function_aliases
                        ):
                            local_function_aliases[alias_target.id] = target_function
                            changed_local_function_aliases = True

            # Offline self-tests must not make HTTP, database, or socket calls.
            # Resolve imported module/function aliases so network calls cannot
            # hide behind renamed imports.
            network_module_names = {
                "requests", "httpx", "aiohttp", "urllib", "urllib3",
                "socket", "asyncio", "websockets", "asyncpg", "psycopg", "psycopg2",
                "pymongo", "motor", "redis", "openai", "groq", "sqlalchemy",
                "builtins", "importlib",
            }
            network_method_names = {
                "get", "post", "put", "delete", "patch", "head", "options",
                "request", "open", "urlopen", "build_opener", "socket",
                "open_connection", "create_connection", "create_datagram_endpoint",
                "create_unix_connection", "connect", "fetch", "execute",
                "executemany", "ClientSession",
                "Session", "create_pool", "OpenAI", "AsyncOpenAI", "Groq",
                "AsyncGroq", "Client", "AsyncClient", "MongoClient",
                "AsyncIOMotorClient", "Redis", "ConnectionPool", "create_engine",
                "PoolManager", "ProxyManager", "HTTPConnectionPool",
                "HTTPSConnectionPool", "session", "__import__", "import_module", "reload",
            }
            forbidden_test_runtime_calls = {
                "main", "start_health_server", "start_database", "connect_database",
                "start", "run", "run_forever", "connect", "request", "send",
                "sync", "create_task", "create_subprocess_exec",
                "create_subprocess_shell", "Popen", "call", "check_call",
                "check_output", "getoutput", "getstatusoutput", "system", "popen",
                "spawn", "fork", "forkpty", "execv", "execve", "execl", "execlp",
                "execle", "execvp", "execvpe", "posix_spawn", "posix_spawnp",
                "startfile", "kill", "killpg", "waitpid", "Process",
                "start_new_thread", "run_in_executor", "eval", "exec",
                "__import__", "getattr", "vars", "locals", "globals", "dir",
                "__getattribute__", "__getattr__",
            }
            network_module_aliases = set()
            network_callable_aliases = set()
            network_client_aliases = set()
            network_client_factory_aliases = set()
            network_client_factory_names = {
                "Session", "ClientSession", "AsyncClient", "OpenAI",
                "AsyncOpenAI", "Groq", "AsyncGroq", "Client", "MongoClient",
                "AsyncIOMotorClient", "Redis", "ConnectionPool", "PoolManager",
                "ProxyManager", "HTTPConnectionPool", "HTTPSConnectionPool",
                "create_pool", "create_engine", "session", "socket",
                "create_connection", "open_connection", "create_datagram_endpoint",
                "create_unix_connection", "build_opener",
            }
            for import_node in ast.walk(main_tree):
                if isinstance(import_node, ast.Import):
                    for imported in import_node.names:
                        root_name = imported.name.split(".", 1)[0]
                        if root_name in network_module_names:
                            network_module_aliases.add(imported.asname or root_name)
                elif (
                    isinstance(import_node, ast.ImportFrom)
                    and (import_node.module or "").split(".", 1)[0]
                    in network_module_names
                ):
                    for imported in import_node.names:
                        imported_alias = imported.asname or imported.name
                        if imported.name in network_method_names:
                            network_callable_aliases.add(imported_alias)
                        if imported.name in network_client_factory_names:
                            network_client_factory_aliases.add(imported_alias)

            # Propagate aliases such as http = requests, fetch = http.get,
            # and fetch_again = fetch so simple reassignment cannot evade the
            # offline-call check.
            changed_network_aliases = True
            while changed_network_aliases:
                changed_network_aliases = False
                for alias_node in ast.walk(main_tree):
                    if isinstance(alias_node, ast.Assign):
                        alias_targets, alias_value = alias_node.targets, alias_node.value
                    elif isinstance(alias_node, (ast.AnnAssign, ast.NamedExpr)):
                        alias_targets, alias_value = [alias_node.target], alias_node.value
                    else:
                        continue
                    is_network_module_alias = (
                        isinstance(alias_value, ast.Name)
                        and alias_value.id in network_module_aliases
                    )
                    is_network_callable_alias = (
                        isinstance(alias_value, ast.Name)
                        and alias_value.id in network_callable_aliases
                    )
                    is_network_client_factory_alias = (
                        isinstance(alias_value, ast.Name)
                        and alias_value.id in network_client_factory_aliases
                    )
                    is_network_client_alias = (
                        isinstance(alias_value, ast.Name)
                        and alias_value.id in network_client_aliases
                    )
                    if isinstance(alias_value, ast.Call):
                        called_factory = alias_value.func
                        if isinstance(called_factory, ast.Name):
                            is_network_client_alias = (
                                called_factory.id in network_client_factory_aliases
                            )
                        elif isinstance(called_factory, ast.Attribute):
                            factory_receiver = called_factory.value
                            while isinstance(factory_receiver, ast.Attribute):
                                factory_receiver = factory_receiver.value
                            is_network_client_alias = (
                                isinstance(factory_receiver, ast.Name)
                                and (
                                    factory_receiver.id in network_module_aliases
                                    or factory_receiver.id in network_client_aliases
                                )
                                and called_factory.attr in network_client_factory_names
                            )
                    if isinstance(alias_value, ast.Attribute):
                        receiver = alias_value.value
                        while isinstance(receiver, ast.Attribute):
                            receiver = receiver.value
                        is_network_callable_alias = (
                            isinstance(receiver, ast.Name)
                            and receiver.id in network_module_aliases
                            and alias_value.attr in network_method_names
                        )
                    for alias_target in alias_targets:
                        if not isinstance(alias_target, ast.Name):
                            continue
                        if (
                            is_network_module_alias
                            and alias_target.id not in network_module_aliases
                        ):
                            network_module_aliases.add(alias_target.id)
                            changed_network_aliases = True
                        if (
                            is_network_callable_alias
                            and alias_target.id not in network_callable_aliases
                        ):
                            network_callable_aliases.add(alias_target.id)
                            changed_network_aliases = True
                        if (
                            is_network_client_factory_alias
                            and alias_target.id not in network_client_factory_aliases
                        ):
                            network_client_factory_aliases.add(alias_target.id)
                            changed_network_aliases = True
                        if (
                            is_network_client_alias
                            and alias_target.id not in network_client_aliases
                        ):
                            network_client_aliases.add(alias_target.id)
                            changed_network_aliases = True
            discord_entrypoints = set()
            for function_name, function_node in functions.items():
                if function_name.startswith("on_"):
                    discord_entrypoints.add(function_name)
                    continue
                for decorator in function_node.decorator_list:
                    target = decorator.func if isinstance(decorator, ast.Call) else decorator
                    if isinstance(target, ast.Attribute) and target.attr in {
                        "event", "command", "hybrid_command", "listener"
                    }:
                        discord_entrypoints.add(function_name)
                        break

            reachable_functions = set()
            callable_parameter_aliases = {}
            callable_parameters = {
                name: {
                    arg.arg
                    for arg in (
                        list(node.args.posonlyargs)
                        + list(node.args.args)
                        + list(node.args.kwonlyargs)
                    )
                }
                for name, node in functions.items()
            }
            processed_callable_bindings = {}
            pending_functions = list(discord_entrypoints)
            while pending_functions:
                function_name = pending_functions.pop()
                function_node = functions.get(function_name)
                if function_node is None:
                    continue
                # A helper can be reached before callers supply callbacks; revisit
                # it whenever any callback binding is added.
                current_callable_bindings = frozenset(
                    (parameter, target_name)
                    for (owner, parameter), target_names in callable_parameter_aliases.items()
                    if owner == function_name
                    for target_name in target_names
                )
                if processed_callable_bindings.get(function_name) == current_callable_bindings:
                    continue
                processed_callable_bindings[function_name] = current_callable_bindings
                reachable_functions.add(function_name)
                for node in _reachable_function_body_nodes(function_node):
                    if not isinstance(node, ast.Call):
                        continue
                    target_functions = []
                    if isinstance(node.func, ast.Name):
                        callable_name = node.func.id
                        if callable_name in callable_parameters.get(function_name, set()):
                            target_names = callable_parameter_aliases.get(
                                (function_name, callable_name), set()
                            )
                            target_functions = [
                                functions[name] for name in target_names if name in functions
                            ]
                        else:
                            target_function = local_function_aliases.get(callable_name)
                            if target_function is not None:
                                target_functions = [target_function]
                    for target_function in target_functions:
                        target_name = target_function.name
                        if (
                            target_name not in functions
                            or target_name.startswith("test_")
                            or target_name == "run_self_tests"
                        ):
                            continue
                        if target_name not in reachable_functions:
                            pending_functions.append(target_name)
                        positional_parameters = (
                            list(target_function.args.posonlyargs)
                            + list(target_function.args.args)
                        )
                        for position, argument in enumerate(node.args):
                            if (
                                position < len(positional_parameters)
                                and isinstance(argument, ast.Name)
                                and argument.id in local_function_aliases
                            ):
                                parameter = positional_parameters[position].arg
                                key = (target_name, parameter)
                                callback_targets = callable_parameter_aliases.setdefault(key, set())
                                callback_target = local_function_aliases[argument.id].name
                                if callback_target not in callback_targets:
                                    callback_targets.add(callback_target)
                                    if target_name in reachable_functions:
                                        pending_functions.append(target_name)
                        parameter_names = {
                            arg.arg
                            for arg in (
                                positional_parameters
                                + list(target_function.args.kwonlyargs)
                            )
                        }
                        for keyword in node.keywords:
                            if (
                                keyword.arg in parameter_names
                                and isinstance(keyword.value, ast.Name)
                                and keyword.value.id in local_function_aliases
                            ):
                                key = (target_name, keyword.arg)
                                callback_targets = callable_parameter_aliases.setdefault(key, set())
                                callback_target = local_function_aliases[keyword.value.id].name
                                if callback_target not in callback_targets:
                                    callback_targets.add(callback_target)
                                    if target_name in reachable_functions:
                                        pending_functions.append(target_name)

            production_logic_calls = set()
            for function_name in reachable_functions:
                function_node = functions[function_name]
                for node in _reachable_function_body_nodes(function_node):
                    if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)):
                        continue
                    callable_name = node.func.id
                    if callable_name in callable_parameters.get(function_name, set()):
                        target_names = callable_parameter_aliases.get(
                            (function_name, callable_name), set()
                        )
                    else:
                        target = local_function_aliases.get(callable_name)
                        target_names = {target.name} if target is not None else set()
                    production_logic_calls.update(
                        target_name
                        for target_name in target_names
                        if (
                            target_name in functions
                            and not target_name.startswith("test_")
                            and target_name != "run_self_tests"
                        )
                    )
            # Module-level app_commands.command objects need explicit tree
            # registration. Cog methods are registered by discord.py when the
            # Cog is added, so accept them only when main() awaits bot.add_cog.
            registered_app_command_names = set()
            for top_level_node in main_tree.body:
                if not isinstance(top_level_node, ast.Expr):
                    continue
                for registration_call in ast.walk(top_level_node):
                    if not isinstance(registration_call, ast.Call):
                        continue
                    registration_target = registration_call.func
                    if not (
                        isinstance(registration_target, ast.Attribute)
                        and registration_target.attr == "add_command"
                        and isinstance(registration_target.value, ast.Attribute)
                        and registration_target.value.attr == "tree"
                        and isinstance(registration_target.value.value, ast.Name)
                        and registration_target.value.value.id == "bot"
                    ):
                        continue
                    registered_app_command_names.update(
                        argument.id
                        for argument in registration_call.args
                        if isinstance(argument, ast.Name)
                    )

            registered_cog_class_names = set()
            main_function = functions.get("main")
            if main_function is not None:
                for main_node in _reachable_function_body_nodes(main_function):
                    if not (
                        isinstance(main_node, ast.Await)
                        and isinstance(main_node.value, ast.Call)
                    ):
                        continue
                    add_cog_call = main_node.value
                    add_cog_target = add_cog_call.func
                    if not (
                        isinstance(add_cog_target, ast.Attribute)
                        and add_cog_target.attr == "add_cog"
                        and isinstance(add_cog_target.value, ast.Name)
                        and add_cog_target.value.id == "bot"
                    ):
                        continue
                    if add_cog_call.args and isinstance(add_cog_call.args[0], ast.Call):
                        cog_factory = add_cog_call.args[0].func
                        if isinstance(cog_factory, ast.Name):
                            registered_cog_class_names.add(cog_factory.id)

            cog_class_names = set()
            for class_node in main_tree.body:
                if not isinstance(class_node, ast.ClassDef):
                    continue
                for base in class_node.bases:
                    parts = []
                    current = base
                    while isinstance(current, ast.Attribute):
                        parts.append(current.attr)
                        current = current.value
                    if isinstance(current, ast.Name):
                        parts.append(current.id)
                    base_path = ".".join(reversed(parts))
                    if base_path.endswith(("commands.Cog", "commands.GroupCog")):
                        cog_class_names.add(class_node.name)
                        break

            slash_command_handlers = {}
            for function_name, function_node in functions.items():
                for decorator in function_node.decorator_list:
                    target = decorator.func if isinstance(decorator, ast.Call) else decorator
                    if not isinstance(target, ast.Attribute):
                        continue
                    dotted_parts = [target.attr]
                    dotted_node = target.value
                    while isinstance(dotted_node, ast.Attribute):
                        dotted_parts.append(dotted_node.attr)
                        dotted_node = dotted_node.value
                    if isinstance(dotted_node, ast.Name):
                        dotted_parts.append(dotted_node.id)
                    decorator_path = ".".join(reversed(dotted_parts))
                    is_tree_slash_command = (
                        target.attr == "command"
                        and isinstance(target.value, ast.Attribute)
                        and target.value.attr == "tree"
                        and isinstance(target.value.value, ast.Name)
                        and target.value.value.id == "bot"
                    )
                    is_unowned_tree_command = (
                        target.attr == "command"
                        and isinstance(target.value, ast.Attribute)
                        and target.value.attr == "tree"
                        and not (
                            isinstance(target.value.value, ast.Name)
                            and target.value.value.id == "bot"
                        )
                    )
                    is_app_commands_decorator = (
                        target.attr == "command"
                        and decorator_path in {
                            "app_commands.command",
                            "discord.app_commands.command",
                        }
                    )
                    is_unowned_app_commands_decorator = (
                        target.attr == "command"
                        and decorator_path.endswith("app_commands.command")
                        and not is_app_commands_decorator
                    )
                    if is_unowned_app_commands_decorator:
                        errors.append(
                            f"Slash-команда {function_name}() використовує чужий "
                            f"app_commands namespace ({decorator_path}); дозволено лише "
                            "@app_commands.command або @discord.app_commands.command."
                        )
                    is_hybrid_command = (
                        target.attr == "hybrid_command"
                        and isinstance(target.value, ast.Name)
                        and target.value.id == "bot"
                    )
                    is_unowned_hybrid_command = (
                        target.attr == "hybrid_command" and not is_hybrid_command
                    )
                    if is_unowned_tree_command or is_unowned_hybrid_command:
                        errors.append(
                            f"Slash-команда {function_name}() має бути зареєстрована "
                            "саме на bot: використовуй @bot.tree.command або "
                            "@bot.hybrid_command, а не інший command tree/client."
                        )
                    if (
                        is_app_commands_decorator
                        and function_name not in registered_app_command_names
                    ):
                        errors.append(
                            f"app_commands.command {function_name}() не має "
                            "реєстрації, яку цей validator може підтвердити: "
                            "module-level команда потребує top-level "
                            "bot.tree.add_command(...)."
                        )
                    if (
                        is_tree_slash_command
                        or is_app_commands_decorator
                        or is_hybrid_command
                    ):
                        slash_command_handlers[function_name] = function_node
                        break

            for class_node in main_tree.body:
                if not isinstance(class_node, ast.ClassDef):
                    continue
                for method_node in class_node.body:
                    if not isinstance(method_node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        continue
                    for decorator in method_node.decorator_list:
                        target = decorator.func if isinstance(decorator, ast.Call) else decorator
                        if not isinstance(target, ast.Attribute) or target.attr != "command":
                            continue
                        dotted_parts = [target.attr]
                        dotted_node = target.value
                        while isinstance(dotted_node, ast.Attribute):
                            dotted_parts.append(dotted_node.attr)
                            dotted_node = dotted_node.value
                        if isinstance(dotted_node, ast.Name):
                            dotted_parts.append(dotted_node.id)
                        decorator_path = ".".join(reversed(dotted_parts))
                        if not decorator_path.endswith("app_commands.command"):
                            continue
                        if decorator_path not in {
                            "app_commands.command",
                            "discord.app_commands.command",
                        }:
                            errors.append(
                                f"app_commands.command {class_node.name}.{method_node.name}() "
                                f"використовує чужий namespace ({decorator_path}); дозволено лише "
                                "@app_commands.command або @discord.app_commands.command."
                            )
                            continue
                        if class_node.name not in cog_class_names:
                            errors.append(
                                f"app_commands.command {class_node.name}.{method_node.name}() "
                                "має бути методом класу commands.Cog або commands.GroupCog, "
                                "інакше Discord не зареєструє цю команду як Cog command."
                            )
                            continue
                        if class_node.name not in registered_cog_class_names:
                            errors.append(
                                f"app_commands.command {class_node.name}.{method_node.name}() "
                                "не має підтвердженої реєстрації Cog: main() має "
                                f"виконати await bot.add_cog({class_node.name}(...))."
                            )
                        else:
                            if method_node.name in slash_command_handlers:
                                errors.append(
                                    f"Slash-handler {method_node.name}() має неунікальне "
                                    "ім'я в module-level функціях або Cog-класах. "
                                    "Кожна slash-команда повинна мати окреме ім'я handler-а "
                                    "та власний test_<ім'я>()."
                                )
                            else:
                                slash_command_handlers[method_node.name] = method_node

            for handler_name, handler_node in slash_command_handlers.items():
                handler_logic_calls = set()
                # Track helpers called directly by the command handler separately
                # from helpers reached transitively through those helpers.
                handler_entry_logic_calls = set()
                pending_handler_functions = [handler_node]
                seen_handler_function_ids = set()
                while pending_handler_functions:
                    current_handler = pending_handler_functions.pop()
                    if id(current_handler) in seen_handler_function_ids:
                        continue
                    seen_handler_function_ids.add(id(current_handler))
                    for call_node in _reachable_function_body_nodes(current_handler):
                        if not (
                            isinstance(call_node, ast.Call)
                            and isinstance(call_node.func, ast.Name)
                        ):
                            continue
                        local_target = local_function_aliases.get(call_node.func.id)
                        if local_target is None:
                            continue
                        target_name = local_target.name
                        if target_name.startswith("test_") or target_name == "run_self_tests":
                            continue
                        handler_logic_calls.add(target_name)
                        if current_handler is handler_node:
                            handler_entry_logic_calls.add(target_name)
                        pending_handler_functions.append(local_target)

                # Every slash command must expose a local, deterministic
                # business-logic helper so its behavior can be tested offline.
                if not handler_logic_calls:
                    errors.append(
                        f"Slash-команда {handler_name}() має винести перевірювану "
                        "бізнес-логіку в локальну helper-функцію та мати окремий self-test."
                    )
                    continue
                expected_test_name = f"test_{handler_name}"
                command_test = test_functions.get(expected_test_name)
                if command_test is None:
                    errors.append(
                        f"Slash-команда {handler_name}() має власний self-test "
                        f"{expected_test_name}(), який перевіряє її production helper."
                    )
                    continue
                # Count only helpers exercised inside assertions. A discarded
                # helper call elsewhere in the test must not satisfy coverage.
                command_test_asserted_logic_calls = {
                    node.func.id
                    for assertion in command_test.body
                    if isinstance(assertion, ast.Assert)
                    for node in ast.walk(assertion.test)
                    if isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name)
                    and node.func.id in handler_entry_logic_calls
                }
                missing_command_helpers = (
                    handler_entry_logic_calls - command_test_asserted_logic_calls
                )
                if missing_command_helpers:
                    errors.append(
                        f"Self-test {expected_test_name}() має через assert перевіряти "
                        f"кожен production helper, який безпосередньо викликає "
                        f"slash-команда {handler_name}(): "
                        + ", ".join(sorted(missing_command_helpers)) + "."
                    )

            if not test_functions:
                errors.append(
                    "Discord-проєкт має містити self-test функції test_*() "
                    "для перевірки реальної логіки бота."
                )
            for test_name, test_node in test_functions.items():
                if not isinstance(test_node, ast.FunctionDef):
                    errors.append(
                        f"Self-test {test_name}() має бути синхронною функцією, "
                        "щоб assert-перевірки виконувалися без event loop."
                    )
                direct_assertions = [
                    statement for statement in test_node.body
                    if isinstance(statement, ast.Assert)
                ]
                all_test_assertions = [
                    node for node in _function_body_nodes(test_node)
                    if isinstance(node, ast.Assert)
                ]
                if not direct_assertions:
                    errors.append(
                        f"Self-test {test_name}() має містити assert-перевірки "
                        "на верхньому рівні функції, щоб вони гарантовано виконувалися."
                    )
                if len(direct_assertions) != len(all_test_assertions):
                    errors.append(
                        f"Self-test {test_name}() не може ховати assert-перевірки "
                        "в умовах, циклах або інших вкладених блоках."
                    )
                first_assert_index = next(
                    (
                        index for index, statement in enumerate(test_node.body)
                        if isinstance(statement, ast.Assert)
                    ),
                    None,
                )
                first_termination_index = next(
                    (
                        index for index, statement in enumerate(test_node.body)
                        if isinstance(statement, (ast.Return, ast.Raise))
                    ),
                    None,
                )
                if (
                    first_termination_index is not None
                    and (
                        first_assert_index is None
                        or first_termination_index < first_assert_index
                    )
                ):
                    errors.append(
                        f"Self-test {test_name}() не може завершуватися через return "
                        "або raise до виконання assert-перевірок."
                    )
                unsafe_test_calls = set()
                # Follow local helper calls made by each test. Otherwise a
                # test can hide network/database activity one function deeper
                # while the direct test body appears completely offline.
                reachable_test_functions = []
                pending_test_functions = [test_node]
                seen_test_function_ids = set()
                while pending_test_functions:
                    current_test_function = pending_test_functions.pop()
                    if id(current_test_function) in seen_test_function_ids:
                        continue
                    seen_test_function_ids.add(id(current_test_function))
                    reachable_test_functions.append(current_test_function)
                    for candidate_call in _function_body_nodes(current_test_function):
                        if (
                            isinstance(candidate_call, ast.Call)
                            and isinstance(candidate_call.func, ast.Name)
                        ):
                            local_target = local_function_aliases.get(candidate_call.func.id)
                            if (
                                local_target is not None
                                and candidate_call.func.id != "run_self_tests"
                            ):
                                pending_test_functions.append(local_target)
                for reachable_test_function in reachable_test_functions:
                    for node in _function_body_nodes(reachable_test_function):
                        if not isinstance(node, ast.Call):
                            continue
                        function = node.func
                        if (
                            isinstance(function, ast.Name)
                            and function.id in forbidden_test_runtime_calls
                        ):
                            unsafe_test_calls.add(function.id)
                        elif (
                            isinstance(function, ast.Name)
                            and function.id in network_callable_aliases
                        ):
                            unsafe_test_calls.add(function.id)
                        elif _is_dynamic_builtin_lookup(function):
                            unsafe_test_calls.add("dynamic __builtins__ lookup")
                        elif isinstance(function, ast.Attribute):
                            if function.attr in forbidden_test_runtime_calls:
                                unsafe_test_calls.add(function.attr)
                            receiver = function.value
                            while isinstance(receiver, ast.Attribute):
                                receiver = receiver.value
                            if (
                                isinstance(receiver, ast.Name)
                                and receiver.id in network_module_aliases
                                and function.attr in network_method_names
                            ):
                                unsafe_test_calls.add(f"{receiver.id}.{function.attr}")
                            elif (
                                isinstance(receiver, ast.Name)
                                and receiver.id in network_client_aliases
                                and function.attr in network_method_names
                            ):
                                unsafe_test_calls.add(f"{receiver.id}.{function.attr}")
                if unsafe_test_calls:
                    errors.append(
                        f"Self-test {test_name}() не може запускати Gateway, "
                        "HTTP, базу даних або зовнішні API: "
                        + ", ".join(sorted(unsafe_test_calls)) + "."
                    )
                project_logic_calls = {
                    node.func.id
                    for node in _function_body_nodes(test_node)
                    if isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name)
                    and node.func.id in functions
                    and isinstance(functions[node.func.id], ast.FunctionDef)
                    and not node.func.id.startswith("test_")
                    and node.func.id not in {"run_self_tests"}
                }
                for assertion in direct_assertions:
                    # Every assertion must exercise a helper that is reachable
                    # from a real Discord entrypoint. A test must not satisfy
                    # the production-coverage check with a discarded call to
                    # one production helper and assert an unrelated helper.
                    direct_truthy_call = (
                        isinstance(assertion.test, ast.Call)
                        and isinstance(assertion.test.func, ast.Name)
                        and assertion.test.func.id in production_logic_calls
                    )
                    production_call_operands = (
                        [
                            operand
                            for operand in (
                                [assertion.test.left] + list(assertion.test.comparators)
                            )
                            if isinstance(operand, ast.Call)
                            and isinstance(operand.func, ast.Name)
                            and operand.func.id in production_logic_calls
                        ]
                        if isinstance(assertion.test, ast.Compare)
                        else []
                    )
                    has_conditional_expression = any(
                        isinstance(node, (ast.IfExp, ast.NamedExpr))
                        for node in ast.walk(assertion.test)
                    )
                    direct_production_call = (
                        not has_conditional_expression
                        and (
                            direct_truthy_call
                            or (
                                len(production_call_operands) == 1
                                and not any(
                                    isinstance(node, ast.BoolOp)
                                    for node in ast.walk(assertion.test)
                                )
                            )
                        )
                    )
                    if not direct_production_call:
                        errors.append(
                            f"Кожен assert у self-test {test_name}() має безпосередньо "
                            "порівнювати результат функції, яка використовується робочою "
                            "логікою Discord-бота; логічні обхідні вирази, сторонні "
                            "helper-и та вкладені виклики заборонені."
                        )
                        break
                calls_project_logic = bool(project_logic_calls)
                if not calls_project_logic:
                    errors.append(
                        f"Self-test {test_name}() має перевіряти реальну функцію проєкту."
                    )
                elif not (project_logic_calls & production_logic_calls):
                    errors.append(
                        f"Self-test {test_name}() має перевіряти функцію, яка також "
                        "використовується робочою логікою Discord-бота, а не лише тестом."
                    )

            runner = functions.get("run_self_tests")
            if runner is None:
                errors.append(
                    "Discord-проєкт має містити run_self_tests() для запуску всіх self-test."
                )
            elif not isinstance(runner, ast.FunctionDef):
                errors.append(
                    "run_self_tests() має бути синхронною функцією, яку CLI може виконати напряму."
                )
            else:
                # Require each test to be called as an executed top-level
                # statement; calls hidden in nested or unreachable definitions
                # must not satisfy the runner contract.
                called_tests = {
                    statement.value.func.id
                    for statement in runner.body
                    if isinstance(statement, ast.Expr)
                    and isinstance(statement.value, ast.Call)
                    and isinstance(statement.value.func, ast.Name)
                }
                missing_tests = set(test_functions) - called_tests
                if missing_tests:
                    errors.append(
                        "run_self_tests() має запускати всі self-test: "
                        + ", ".join(sorted(missing_tests)) + "."
                    )
                unsafe_runner_calls = set()
                for node in _function_body_nodes(runner):
                    if not isinstance(node, ast.Call):
                        continue
                    function = node.func
                    if isinstance(function, ast.Name) and function.id in {
                        "main", "start_health_server", "start_database",
                        "connect_database",
                    }:
                        unsafe_runner_calls.add(function.id)
                    elif isinstance(function, ast.Attribute) and function.attr in {
                        "start", "run", "run_forever", "connect", "request",
                        "send", "sync", "create_task",
                    }:
                        unsafe_runner_calls.add(function.attr)
                if unsafe_runner_calls:
                    errors.append(
                        "run_self_tests() не може запускати Gateway, HTTP, "
                        "базу даних або зовнішні API: "
                        + ", ".join(sorted(unsafe_runner_calls)) + "."
                    )

            self_test_cli_ready = False
            for guard in (
                node for node in main_tree.body if isinstance(node, ast.If)
            ):
                is_main_guard = (
                    isinstance(guard, ast.If)
                    and isinstance(guard.test, ast.Compare)
                    and isinstance(guard.test.left, ast.Name)
                    and guard.test.left.id == "__name__"
                    and len(guard.test.ops) == 1
                    and isinstance(guard.test.ops[0], ast.Eq)
                    and len(guard.test.comparators) == 1
                    and isinstance(guard.test.comparators[0], ast.Constant)
                    and guard.test.comparators[0].value == "__main__"
                )
                if not is_main_guard:
                    continue
                for candidate in guard.body:
                    if not isinstance(candidate, ast.If):
                        continue
                    # The flag must be the actual membership condition.
                    # Merely mentioning the string (or checking its absence)
                    # must not satisfy the executable CLI contract.
                    has_self_test_flag = (
                        isinstance(candidate.test, ast.Compare)
                        and isinstance(candidate.test.left, ast.Constant)
                        and candidate.test.left.value == "--self-test"
                        and len(candidate.test.ops) == 1
                        and isinstance(candidate.test.ops[0], ast.In)
                        and len(candidate.test.comparators) == 1
                        and isinstance(candidate.test.comparators[0], ast.Attribute)
                        and candidate.test.comparators[0].attr == "argv"
                        and isinstance(candidate.test.comparators[0].value, ast.Name)
                        and candidate.test.comparators[0].value.id == "sys"
                    )
                    calls_runner = any(
                        isinstance(statement, ast.Expr)
                        and isinstance(statement.value, ast.Call)
                        and isinstance(statement.value.func, ast.Name)
                        and statement.value.func.id == "run_self_tests"
                        for statement in candidate.body
                    )
                    if has_self_test_flag and calls_runner:
                        # Keep test execution and normal startup mutually exclusive.
                        normal_startup = candidate.orelse[0] if len(candidate.orelse) == 1 else None
                        normal_startup_call = (
                            normal_startup.value if isinstance(normal_startup, ast.Expr) else None
                        )
                        is_exact_normal_startup = (
                            isinstance(normal_startup_call, ast.Call)
                            and isinstance(normal_startup_call.func, ast.Attribute)
                            and normal_startup_call.func.attr == "run"
                            and isinstance(normal_startup_call.func.value, ast.Name)
                            and normal_startup_call.func.value.id == "asyncio"
                            and len(normal_startup_call.args) == 1
                            and not normal_startup_call.keywords
                            and isinstance(normal_startup_call.args[0], ast.Call)
                            and isinstance(normal_startup_call.args[0].func, ast.Name)
                            and normal_startup_call.args[0].func.id == "main"
                            and not normal_startup_call.args[0].args
                            and not normal_startup_call.args[0].keywords
                        )
                        main_start_calls = [
                            node for node in ast.walk(main_tree)
                            if (
                                isinstance(node, ast.Call)
                                and isinstance(node.func, ast.Attribute)
                                and node.func.attr == "run"
                                and isinstance(node.func.value, ast.Name)
                                and node.func.value.id == "asyncio"
                                and node.args
                                and isinstance(node.args[0], ast.Call)
                                and isinstance(node.args[0].func, ast.Name)
                                and node.args[0].func.id == "main"
                            )
                        ]
                        exclusive_dispatch = (
                            bool(guard.body)
                            and guard.body[-1] is candidate
                            and all(
                                isinstance(statement, (ast.Import, ast.ImportFrom))
                                for statement in guard.body[:-1]
                            )
                            and is_exact_normal_startup
                            and len(main_start_calls) == 1
                            and main_start_calls[0] is normal_startup_call
                        )
                        if not exclusive_dispatch:
                            errors.append(
                                "Гілка --self-test і звичайний запуск мають бути "
                                "взаємовиключними: додай єдиний asyncio.run(main()) "
                                "безпосередньо в else та не запускай main() поза ним."
                            )

                        forbidden_self_test_calls = []
                        for statement in candidate.body:
                            for call in (
                                node for node in ast.walk(statement)
                                if isinstance(node, ast.Call)
                            ):
                                function = call.func
                                if (
                                    isinstance(function, ast.Name)
                                    and function.id in {
                                        "main", "start_health_server", "start_database",
                                        "connect_database",
                                    }
                                ):
                                    forbidden_self_test_calls.append(function.id)
                                elif (
                                    isinstance(function, ast.Attribute)
                                    and function.attr in {
                                        "start", "run", "run_forever", "connect",
                                        "request", "send", "sync",
                                    }
                                ):
                                    forbidden_self_test_calls.append(function.attr)
                        if forbidden_self_test_calls:
                            errors.append(
                                "Гілка --self-test не може запускати Gateway, HTTP, "
                                "базу даних або зовнішні API: "
                                + ", ".join(sorted(set(forbidden_self_test_calls))[:8]) + "."
                            )
                        else:
                            self_test_cli_ready = exclusive_dispatch
                        break
                if self_test_cli_ready:
                    break
            if not self_test_cli_ready:
                errors.append(
                    "Discord-проєкт має запускати run_self_tests() за командою "
                    "python main.py --self-test у main entrypoint."
                )

        readme_text = files.get("README.md", "")
        if "--self-test" not in readme_text:
            errors.append(
                "README.md має пояснювати запуск python main.py --self-test."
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
            if not any(isinstance(node, ast.Assert) for node in _function_body_nodes(test_node)):
                errors.append(
                    f"Self-test {test_name}() має містити assert-перевірки."
                )
            if not any(
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == helper_name
                for node in _function_body_nodes(test_node)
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


async def generate_software_project(
    client_task: str,
    *,
    repair_context=None,
    gemini_request_budget=None,
    on_gemini_request=None,
    on_project_ready=None,
):
    bot2 = is_bot2_project(client_task)
    if is_website_project(client_task):
        raise RuntimeError("Grox створює лише Discord-ботів; запит на сайт або вебзастосунок відхилено.")
    platform = "Discord" if bot2 else detect_bot_platform(client_task)
    if platform != "Discord":
        raise RuntimeError("Grox зараз підтримує автоматичне створення лише Discord-ботів.")
    special_requirements = bot2_project_spec() if bot2 else ""
    if gemini_request_budget is None:
        gemini_request_budget = {"remaining": MAX_GEMINI_REQUESTS_PER_PROJECT}

    async def gemini_code_request(prompt, max_output_tokens, return_metadata=False):
        return await generate_gemini_text(
            GEMINI_CLIENT,
            GEMINI_MODEL,
            prompt,
            max_output_tokens,
            retries=GEMINI_RETRIES,
            timeout_seconds=GEMINI_API_TIMEOUT_SECONDS,
            return_metadata=return_metadata,
            request_budget=gemini_request_budget,
            on_request=on_gemini_request,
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
        repair_context=repair_context,
        on_project_ready=on_project_ready,
    )

async def wait_for_generated_service_ready(
    service_url: str,
    thread: discord.Thread,
    service_id: str | None = None,
    require_discord_ready: bool = False,
    health_path: str = "/",
    invite_permissions: int = 68608,
    expected_bot_id: str | int | None = None,
    *,
    expected_commit_sha: str | None = None,
    expected_image_ref: str | None = None,
    expected_image_digest: str | None = None,
) -> bool:
    """Require the exact Git commit or immutable image, a live deploy, and a healthy application."""
    git_mode = expected_commit_sha is not None
    image_mode = expected_image_ref is not None or expected_image_digest is not None
    if git_mode == image_mode:
        raise ValueError("Provide exactly one expected Git commit or immutable image identity.")
    if git_mode and (
        not isinstance(expected_commit_sha, str)
        or not re.fullmatch(r"[0-9a-f]{40}", expected_commit_sha)
    ):
        raise ValueError("A valid published Git commit SHA is required.")
    if image_mode and (
        not isinstance(expected_image_ref, str)
        or not isinstance(expected_image_digest, str)
        or not re.fullmatch(r"sha256:[0-9a-f]{64}", expected_image_digest)
        or not expected_image_ref.endswith("@" + expected_image_digest)
    ):
        raise ValueError("A valid immutable image reference and digest are required.")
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
                    verified_deploy_id = deploy.get("id") if isinstance(deploy, dict) else None
                    if not isinstance(verified_deploy_id, str) or not verified_deploy_id.strip():
                        last_problem = "Render не повернув ідентифікатор перевіреного деплою."
                        await asyncio.sleep(max(3, BOT2_HEALTH_POLL_INTERVAL))
                        continue
                    if deploy_status in terminal_failures:
                        await notify_order_progress(thread,
                            "❌ **Render повідомив про невдалий деплой.**\n\n"
                            f"Статус: {deploy_status}. Код проєкту збережено в GitHub; "
                            "я не позначаю бота як готового. Сервіс автоматично не видаляю."
                        )
                        return False
                    if expected_commit_sha is not None:
                        deploy_commit = deploy.get("commit") if isinstance(deploy, dict) else None
                        actual_commit_sha = (
                            deploy_commit.get("id") if isinstance(deploy_commit, dict) else None
                        )
                        if actual_commit_sha != expected_commit_sha:
                            last_problem = (
                                "Render ще не підтвердив точний Git commit Grox; "
                                "готовність не підтверджена."
                            )
                            await asyncio.sleep(max(3, BOT2_HEALTH_POLL_INTERVAL))
                            continue
                    else:
                        deploy_image = deploy.get("image") if isinstance(deploy, dict) else None
                        actual_image_ref = (
                            deploy_image.get("ref") if isinstance(deploy_image, dict) else None
                        )
                        actual_image_digest = (
                            deploy_image.get("sha") if isinstance(deploy_image, dict) else None
                        )
                        if (
                            actual_image_ref != expected_image_ref
                            or actual_image_digest != expected_image_digest
                        ):
                            last_problem = (
                                "Render ще не підтвердив точний незмінний Docker-образ Grox; "
                                "готовність не підтверджена."
                            )
                            await asyncio.sleep(max(3, BOT2_HEALTH_POLL_INTERVAL))
                            continue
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
                async with session.get(health_url, allow_redirects=False) as response:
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
                                # Re-read the deployment after the health request. A new
                                # deploy may have started while the application health
                                # endpoint was responding; readiness belongs only to the
                                # exact deployment observed both before and after health.
                                async with session.get(deploys_url, headers=render_headers) as confirm_response:
                                    if confirm_response.status != 200:
                                        last_problem = (
                                            "Render Deploy API не підтвердив той самий деплой "
                                            "після health check."
                                        )
                                        await asyncio.sleep(max(3, BOT2_HEALTH_POLL_INTERVAL))
                                        continue
                                    confirm_data = await confirm_response.json(content_type=None)
                                    if isinstance(confirm_data, list) and confirm_data:
                                        confirm_first = confirm_data[0]
                                        confirmed_deploy = (
                                            confirm_first.get("deploy", confirm_first)
                                            if isinstance(confirm_first, dict) else {}
                                        )
                                    elif isinstance(confirm_data, dict):
                                        confirmed_deploy = confirm_data.get("deploy", confirm_data)
                                    else:
                                        confirmed_deploy = {}
                                    confirmed_id = (
                                        confirmed_deploy.get("id")
                                        if isinstance(confirmed_deploy, dict) else None
                                    )
                                    confirmed_status = (
                                        confirmed_deploy.get("status")
                                        if isinstance(confirmed_deploy, dict) else None
                                    )
                                    identity_matches = (
                                        confirmed_deploy.get("commit", {}).get("id")
                                        == expected_commit_sha
                                        if expected_commit_sha is not None
                                        and isinstance(confirmed_deploy, dict)
                                        and isinstance(confirmed_deploy.get("commit"), dict)
                                        else (
                                            isinstance(confirmed_deploy, dict)
                                            and isinstance(confirmed_deploy.get("image"), dict)
                                            and confirmed_deploy["image"].get("ref") == expected_image_ref
                                            and confirmed_deploy["image"].get("sha") == expected_image_digest
                                        )
                                    )
                                    if (
                                        confirmed_id != verified_deploy_id
                                        or confirmed_status != "live"
                                        or not identity_matches
                                    ):
                                        last_problem = (
                                            "Render deploy змінився під час health check; "
                                            "готовність цього запуску не підтверджена."
                                        )
                                        await asyncio.sleep(max(3, BOT2_HEALTH_POLL_INTERVAL))
                                        continue
                                await notify_order_progress(thread,
                                    "✅ **Render deploy live, Discord Gateway готовий, "
                                    "ідентичність бота підтверджена, бот є щонайменше на одному сервері.**"
                                )
                                return True
                        else:
                            last_problem = "Деплой live, але health endpoint або Discord ще не готовий."
                    else:
                        last_problem = f"Health endpoint повернув HTTP {response.status}."
            except (aiohttp.ClientError, asyncio.TimeoutError, json.JSONDecodeError) as error:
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

async def get_render_ghcr_credential_id() -> str:
    """Resolve the one preconfigured Render credential allowed to pull Grox's private GHCR image."""
    if not RENDER_API_KEY:
        raise RenderServiceCreationError(
            "RENDER_API_KEY не налаштований.", creation_uncertain=False
        )
    if not GITHUB_REPO:
        raise RenderServiceCreationError(
            "GITHUB_REPO не налаштований.", creation_uncertain=False
        )

    repo = validate_github_repo(GITHUB_REPO)
    expected_username = repo.split("/", 1)[0].lower()
    headers = {
        "Authorization": f"Bearer {RENDER_API_KEY}",
        "Accept": "application/json",
    }
    api_url = "https://api.render.com/v1"
    async with aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=30)
    ) as session:
        async with session.get(f"{api_url}/owners", headers=headers) as response:
            if response.status != 200:
                raise RenderServiceCreationError(
                    f"Render owners lookup failed HTTP {response.status}.",
                    creation_uncertain=False,
                )
            owners_data = await response.json()
        owner_id = render_owner_id_from_response(owners_data)
        if owner_id is None:
            raise RenderServiceCreationError(
                "Render API не повернув коректний workspace ID.",
                creation_uncertain=False,
            )

        async with session.get(
            f"{api_url}/registrycredentials",
            headers=headers,
            params={
                "ownerId": owner_id,
                "name": RENDER_GHCR_CREDENTIAL_NAME,
                "type": "GITHUB",
                "limit": 100,
            },
        ) as response:
            if response.status != 200:
                raise RenderServiceCreationError(
                    f"Render registry credential lookup failed HTTP {response.status}.",
                    creation_uncertain=False,
                )
            credentials = await response.json()

    try:
        return select_render_ghcr_credential_id(
            credentials,
            credential_name=RENDER_GHCR_CREDENTIAL_NAME,
            expected_username=expected_username,
        )
    except ValueError as error:
        raise RenderServiceCreationError(
            "Не знайдено єдиний Render GHCR credential "
            f"'{RENDER_GHCR_CREDENTIAL_NAME}'. Додай у Render Workspace Settings "
            "credential для GitHub Container Registry з GitHub username та PAT "
            "із дозволом read:packages; після цього продовжимо.",
            creation_uncertain=False,
        ) from error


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
    image_ref: str | None = None,
    registry_credential_id: str | None = None,
    expected_env_fingerprints: dict[str, str] | None = None,
    plan: str = "free",
    region: str = "frankfurt",
    health_check_path: str = "/",
    auto_deploy_trigger: str = "off",
) -> dict | None:
    """Find one exact Render service after an ambiguous create response; never create."""
    async def _fetch_render_pages(endpoint: str, *, params: dict, label: str):
        collected = []
        cursor = None
        seen_cursors = set()
        page_count = 0
        while True:
            page_count += 1
            if page_count > 100:
                raise RuntimeError(f"{label} exceeded the safe 100-page limit.")
            page_params = dict(params)
            if cursor is not None:
                page_params["cursor"] = cursor
            async with session.get(
                f"{api_url}{endpoint}",
                headers=headers,
                params=page_params,
            ) as response:
                if response.status != 200:
                    raise RuntimeError(
                        f"{label} returned HTTP {response.status}."
                    )
                page = await response.json()
            if not isinstance(page, list):
                raise RuntimeError(f"{label} returned an unexpected payload.")
            collected.extend(page)
            if len(page) < 100:
                return collected
            last = page[-1]
            next_cursor = last.get("cursor") if isinstance(last, dict) else None
            if not isinstance(next_cursor, str) or not next_cursor:
                raise RuntimeError(f"{label} omitted the next-page cursor.")
            if next_cursor in seen_cursors:
                raise RuntimeError(f"{label} repeated a pagination cursor.")
            seen_cursors.add(next_cursor)
            cursor = next_cursor

    listed = await _fetch_render_pages(
        "/services",
        params={"name": service_name, "ownerId": owner_id, "limit": 100},
        label="Render reconciliation list",
    )

    candidate = select_render_service_candidate(listed, service_name)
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

    if image_ref is not None:
        if not registry_credential_id or not render_image_service_matches_request(
            service,
            service_name=service_name,
            owner_id=owner_id,
            image_ref=image_ref,
            registry_credential_id=registry_credential_id,
            plan=plan,
            region=region,
            health_check_path=health_check_path,
            auto_deploy_trigger=auto_deploy_trigger,
        ):
            raise RuntimeError("Render reconciliation candidate did not match the immutable image identity.")
    elif not render_service_matches_request(
        service,
        service_name=service_name,
        owner_id=owner_id,
        repo=repo,
        branch=branch,
        root_dir=root_dir,
    ):
        raise RuntimeError("Render reconciliation candidate did not match the complete deployment identity.")

    if image_ref is not None:
        if not isinstance(expected_env_fingerprints, dict) or not expected_env_fingerprints:
            raise RuntimeError("Render reconciliation has no expected environment fingerprint.")
        env_vars = await _fetch_render_pages(
            f"/services/{quote(service_id, safe='')}/env-vars",
            params={"limit": 100},
            label="Render environment reconciliation",
        )
        if not render_environment_matches_fingerprints(
            env_vars, expected_env_fingerprints
        ):
            raise RuntimeError("Render reconciliation candidate did not match the exact environment fingerprint.")

    return normalize_render_service_response(service, service_name)


async def deploy_project_to_render(
    service_name: str,
    root_dir: str,
    extra_env: dict[str, str] | None = None,
    is_bot2_service: bool = False,
    project_branch: str | None = None,
    image_ref: str | None = None,
    registry_credential_id: str | None = None,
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
            if image_ref is not None:
                if not registry_credential_id:
                    raise ValueError("Render GHCR credential ID is required for immutable image deployment.")
                payload = build_render_image_service_payload(
                    service_name=service_name,
                    owner_id=owner_id,
                    repository=repo,
                    image_ref=image_ref,
                    registry_credential_id=registry_credential_id,
                    extra_env=extra_env,
                    is_bot2_service=is_bot2_service,
                )
            else:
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

        expected_env_fingerprints = None
        if image_ref is not None:
            expected_env_fingerprints = {
                item["key"]: hashlib.sha256(item["value"].encode("utf-8")).hexdigest()
                for item in payload["envVars"]
            }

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
                        image_ref=image_ref,
                        registry_credential_id=registry_credential_id,
                        expected_env_fingerprints=expected_env_fingerprints,
                        plan=payload["serviceDetails"].get("plan", "free"),
                        region=payload["serviceDetails"].get("region", "frankfurt"),
                        health_check_path=payload["serviceDetails"].get("healthCheckPath", "/"),
                        auto_deploy_trigger=payload.get("autoDeployTrigger", "off"),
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
                    image_ref=image_ref,
                    registry_credential_id=registry_credential_id,
                    expected_env_fingerprints=expected_env_fingerprints,
                plan=payload["serviceDetails"].get("plan", "free"),
                region=payload["serviceDetails"].get("region", "frankfurt"),
                health_check_path=payload["serviceDetails"].get("healthCheckPath", "/"),
                auto_deploy_trigger=payload.get("autoDeployTrigger", "off"),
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
                    image_ref=image_ref,
                    registry_credential_id=registry_credential_id,
                    expected_env_fingerprints=expected_env_fingerprints,
                plan=payload["serviceDetails"].get("plan", "free"),
                region=payload["serviceDetails"].get("region", "frankfurt"),
                health_check_path=payload["serviceDetails"].get("healthCheckPath", "/"),
                auto_deploy_trigger=payload.get("autoDeployTrigger", "off"),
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


async def build_and_deploy_software_bot(
    order: Order,
    thread: discord.Thread,
    order_writer: OrderLeaseWriter,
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

    # All production Gemini calls for this order share one durable budget.
    # Legacy orders without this field fail closed instead of silently resetting it.
    gemini_request_budget = {"remaining": order.gemini_request_budget_remaining}

    async def persist_gemini_request_debit(remaining):
        if (
            isinstance(remaining, bool)
            or not isinstance(remaining, int)
            or not 0 <= remaining < MAX_GEMINI_REQUESTS_PER_PROJECT
        ):
            raise ProviderOperationRecoveryRequired(
                "Gemini request budget debit is invalid"
            )
        order.gemini_request_budget_remaining = remaining
        await order_writer.save(order)

    async def persist_initial_project_snapshot(files):
        if order.initial_project_snapshot_json is not None:
            raise ProviderOperationRecoveryRequired(
                "initial project snapshot already exists; refusing to overwrite it"
            )
        order.initial_project_snapshot_json = encode_initial_project_snapshot(
            order.order_id, order.task, files
        )
        await order_writer.save(order)

    async def generate_order_project(*, repair_context=None):
        remaining = gemini_request_budget["remaining"]
        if (
            isinstance(remaining, bool)
            or not isinstance(remaining, int)
            or not 0 <= remaining <= MAX_GEMINI_REQUESTS_PER_PROJECT
        ):
            raise ProviderOperationRecoveryRequired(
                "order has no valid durable Gemini request budget; refusing to reset it"
            )
        return await generate_software_project(
            order.task,
            repair_context=repair_context,
            gemini_request_budget=gemini_request_budget,
            on_gemini_request=persist_gemini_request_debit,
            on_project_ready=(
                persist_initial_project_snapshot if repair_context is None else None
            ),
        )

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

    # A previous worker may have persisted the immutable GitHub operation
    # identity and then lost its process before Render was reached. Read that
    # identity under the current lease before asking Gemini to regenerate code.
    recovered_github_operation = False
    repair_sandbox_passed = False
    files = None
    try:
        persisted_repair_state = validate_sandbox_repair_order_state(
            order,
            repository=repo,
        )
    except ValueError as error:
        raise ProviderOperationRecoveryRequired(
            "persisted sandbox repair state is incomplete or inconsistent"
        ) from error
    if persisted_repair_state is not None:
        repair_root_dir = getattr(order, "project_repo_path", None)
        repair_branch = getattr(order, "project_branch", None)
        if not isinstance(repair_root_dir, str) or not isinstance(repair_branch, str):
            raise ProviderOperationRecoveryRequired(
                "persisted repair has no exact GitHub project identity"
            )

        source_attempt = persisted_repair_state["attempt"] - 1
        if source_attempt == 0:
            source_publish_key = f"github_publish:{repair_root_dir}:{repair_branch}"
            source_commit_message = (
                f"Grox: publish complete project for order #{order.order_id}"
            )
        else:
            source_publish_key = (
                f"github_publish:{repair_root_dir}:{repair_branch}:repair:{source_attempt}"
            )
            source_commit_message = (
                f"Grox: repair project for order #{order.order_id} attempt {source_attempt}"
            )
        source_publish_operation = await order_writer.get_provider_operation(
            order_id=order.order_id,
            operation_key=source_publish_key,
        )

        source_recovery = {}

        async def fetch_exact_repair_source(manifest, source_sha, commit_message):
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=120)
            ) as repair_source_session:
                recovered = await fetch_published_project_files_at_commit(
                    repair_source_session,
                    GITHUB_API_URL,
                    {
                        "Authorization": f"Bearer {GITHUB_TOKEN}",
                        "Accept": "application/vnd.github+json",
                        "X-GitHub-Api-Version": "2022-11-28",
                    },
                    repo,
                    repair_root_dir,
                    manifest,
                    source_sha,
                    commit_message,
                )
            source_recovery["value"] = recovered
            return recovered

        try:
            await prepare_sandbox_repair_output(
                order,
                repair_state=persisted_repair_state,
                repository=repo,
                branch=repair_branch,
                root_dir=repair_root_dir,
                original_publish_operation=source_publish_operation,
                source_commit_message=source_commit_message,
                fetch_source_files=fetch_exact_repair_source,
                generate_project=lambda repair_context: generate_order_project(
                    repair_context=repair_context,
                ),
                save_order=lambda: order_writer.save(order),
            )
            persisted_repair_state = validate_sandbox_repair_order_state(
                order,
                repository=repo,
            )
            if not isinstance(persisted_repair_state, dict):
                raise ProviderOperationRecoveryRequired(
                    "repair output was not durably restored after generation"
                )
            recovered_source = source_recovery.get("value")
            if (
                not isinstance(recovered_source, dict)
                or recovered_source.get("commit") != persisted_repair_state["source_commit_sha"]
                or not isinstance(recovered_source.get("files"), dict)
            ):
                raise ProviderOperationRecoveryRequired(
                    "complete immutable repair source is unavailable"
                )
            source_files = dict(recovered_source["files"])
            repair_overlay = persisted_repair_state.get("output_files")
            if not isinstance(repair_overlay, dict):
                raise ProviderOperationRecoveryRequired(
                    "durable Gemini repair output is unavailable"
                )
            try:
                files = apply_sandbox_repair_overlay(
                    source_files,
                    repair_overlay,
                    bot2=bot2,
                )
            except ValueError as repair_files_error:
                raise ProviderOperationRecoveryRequired(
                    "repaired runtime files could not produce a consistent project"
                ) from repair_files_error

            async def submit_repair_publish(commit_message, source_sha):
                async with aiohttp.ClientSession(
                    timeout=aiohttp.ClientTimeout(total=120)
                ) as repair_publish_session:
                    return await publish_files_atomically(
                        repair_publish_session,
                        GITHUB_API_URL,
                        {
                            "Authorization": f"Bearer {GITHUB_TOKEN}",
                            "Accept": "application/vnd.github+json",
                            "X-GitHub-Api-Version": "2022-11-28",
                        },
                        repo,
                        repair_branch,
                        repair_root_dir,
                        files,
                        commit_message,
                        expected_base_commit_sha=source_sha,
                    )

            async def reconcile_repair_branch(commit_message):
                async with aiohttp.ClientSession(
                    timeout=aiohttp.ClientTimeout(total=120)
                ) as repair_reconcile_session:
                    return await reconcile_published_project_overlay(
                        repair_reconcile_session,
                        GITHUB_API_URL,
                        {
                            "Authorization": f"Bearer {GITHUB_TOKEN}",
                            "Accept": "application/vnd.github+json",
                            "X-GitHub-Api-Version": "2022-11-28",
                        },
                        repo,
                        repair_branch,
                        repair_root_dir,
                        files,
                        commit_message,
                        persisted_repair_state["source_commit_sha"],
                    )

            async def verify_repair_commit(commit_message, commit_sha):
                async with aiohttp.ClientSession(
                    timeout=aiohttp.ClientTimeout(total=120)
                ) as repair_verify_session:
                    return await reconcile_published_project_overlay_at_commit(
                        repair_verify_session,
                        GITHUB_API_URL,
                        {
                            "Authorization": f"Bearer {GITHUB_TOKEN}",
                            "Accept": "application/vnd.github+json",
                            "X-GitHub-Api-Version": "2022-11-28",
                        },
                        repo,
                        repair_root_dir,
                        files,
                        commit_message,
                        persisted_repair_state["source_commit_sha"],
                        commit_sha,
                    )

            await notify_order_progress(
                thread,
                f"🛠️ **Публікую перевірене виправлення (спроба {persisted_repair_state['attempt']}/2)...**",
            )
            async with GITHUB_WRITE_LOCK:
                repair_publish_result = await publish_sandbox_repair_overlay(
                    order,
                    repair_state={
                        **persisted_repair_state,
                        "repository": repo,
                        "branch": repair_branch,
                        "root_dir": repair_root_dir,
                    },
                    complete_project_files=files,
                    writer=order_writer,
                    submit_publish=submit_repair_publish,
                    reconcile_branch=reconcile_repair_branch,
                    verify_commit=verify_repair_commit,
                    save_order=lambda: order_writer.save(order),
                )
        except (OrderLeaseOwnershipLost, ProviderOperationRecoveryRequired):
            raise
        except Exception as error:
            raise ProviderOperationRecoveryRequired(
                "exact source recovery or fenced repair publication could not be completed safely"
            ) from error

        repair_commit_sha = repair_publish_result["commit"]
        await notify_order_progress(
            thread,
            f"✅ GitHub: виправлення опубліковано в коміті `{repair_commit_sha}`. Перевіряю саме цей коміт у Sandbox.",
        )

        try:
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=30)
            ) as repair_sandbox_session:
                sandbox_result = await wait_for_generated_project_sandbox(
                    repair_sandbox_session,
                    GITHUB_API_URL,
                    {
                        "Authorization": f"Bearer {GITHUB_TOKEN}",
                        "Accept": "application/vnd.github+json",
                        "X-GitHub-Api-Version": "2022-11-28",
                    },
                    repo,
                    repair_branch,
                    repair_commit_sha,
                    project_root=repair_root_dir,
                    workflow_repository=SANDBOX_WORKFLOW_REPOSITORY,
                    provider_operation_writer=order_writer,
                    order_id=order.order_id,
                )
        except OrderLeaseOwnershipLost:
            raise
        except SandboxRunFailed as error:
            order.sandbox_status = "FAILED"
            order.error_type = type(error).__name__
            order.error_stage = "generated_project_sandbox"
            diagnostics = getattr(error, "diagnostics", None)
            prepared_next_attempt = False
            if isinstance(diagnostics, dict):
                try:
                    safe_tail = sanitize_sandbox_diagnostic_tail(
                        diagnostics.get("diagnostic_tail")
                    )
                except (TypeError, ValueError):
                    safe_tail = None
                if (
                    diagnostics.get("source_commit_sha") == repair_commit_sha
                    and diagnostics.get("truncated") is False
                    and isinstance(safe_tail, str)
                    and bool(safe_tail.strip())
                    and diagnostics.get("workflow_run_id") == getattr(error, "run_id", None)
                    and diagnostics.get("run_attempt") == getattr(error, "run_attempt", None)
                ):
                    try:
                        prepare_sandbox_repair_order_state(
                            order,
                            repository=repo,
                            branch=repair_branch,
                            root_dir=repair_root_dir,
                            source_commit_sha=repair_commit_sha,
                            files={
                                name: files[name]
                                for name in ("main.py", "requirements.txt")
                            },
                            diagnostic={
                                **diagnostics,
                                "diagnostic_tail": safe_tail,
                            },
                        )
                        prepared_next_attempt = True
                    except ValueError as preparation_error:
                        print(
                            "[SANDBOX REPAIR RETRY BLOCKED] "
                            f"{type(preparation_error).__name__}; "
                            "bounded repair budget or diagnostic validation prevented another attempt."
                        )
            if prepared_next_attempt:
                order.error_stage = "generated_project_sandbox_repair_ready"
            await order_writer.save(order)
            if prepared_next_attempt:
                await retry_discord_request(
                    thread.send,
                    "❌ **Виправлений код не пройшов Sandbox.**\n\n"
                    "Діагностику збережено. Grox підготує наступну обмежену спробу виправлення перед будь-яким Render-деплоєм.",
                )
            else:
                await retry_discord_request(
                    thread.send,
                    "❌ **Виправлений код не пройшов Sandbox.**\n\n"
                    "Повторне автоматичне виправлення зупинено: діагностика неповна або ліміт спроб вичерпано. Render не запускався.",
                )
            return False
        except SandboxBranchMoved as error:
            order.sandbox_status = "FAILED"
            order.error_type = type(error).__name__
            order.error_stage = "generated_project_sandbox_branch_moved"
            await order_writer.save(order)
            await retry_discord_request(
                thread.send,
                "🔒 **Гілка GitHub змінилася після публікації виправлення.**\n\n"
                "Sandbox не підтвердив точний коміт, тому Render не запускався.",
            )
            return False
        except SandboxGateError as error:
            order.sandbox_status = "PENDING"
            order.error_type = type(error).__name__
            order.error_stage = "generated_project_sandbox_pending"
            await order_writer.save(order)
            await retry_discord_request(
                thread.send,
                "⏳ **Очікую на точний результат Sandbox для виправленого коміту.**\n\n"
                "Render не запускався; замовлення збережено для безпечного продовження.",
            )
            return False
        except Exception as error:
            order.sandbox_status = "PENDING"
            order.error_type = type(error).__name__
            order.error_stage = "generated_project_sandbox_lookup"
            await order_writer.save(order)
            await retry_discord_request(
                thread.send,
                "🔒 **Не вдалося підтвердити Sandbox для виправленого коміту.**\n\n"
                "Render не запускався.",
            )
            return False

        if (
            not isinstance(sandbox_result, dict)
            or sandbox_result.get("conclusion") != "success"
            or sandbox_result.get("commit_sha") != repair_commit_sha
            or isinstance(sandbox_result.get("run_id"), bool)
            or not isinstance(sandbox_result.get("run_id"), int)
            or sandbox_result["run_id"] <= 0
            or isinstance(sandbox_result.get("run_attempt"), bool)
            or not isinstance(sandbox_result.get("run_attempt"), int)
            or sandbox_result["run_attempt"] <= 0
            or not isinstance(sandbox_result.get("image_ref"), str)
            or not re.fullmatch(
                rf"ghcr.io/{re.escape(repo.split('/', 1)[0].lower())}/grox-generated-projects@sha256:[0-9a-f]{{64}}",
                sandbox_result["image_ref"],
            )
            or sandbox_result.get("image_digest") != sandbox_result["image_ref"].rsplit("@", 1)[-1]
        ):
            order.sandbox_status = "PENDING"
            order.error_type = "InvalidSandboxEvidence"
            order.error_stage = "generated_project_sandbox_evidence"
            await order_writer.save(order)
            await retry_discord_request(
                thread.send,
                "🔒 **Sandbox не надав повного підтвердження виправленого коміту.**\n\n"
                "Render не запускався.",
            )
            return False

        order.sandbox_status = "PASSED"
        order.sandbox_run_id = sandbox_result["run_id"]
        order.sandbox_run_attempt = sandbox_result["run_attempt"]
        order.sandbox_commit_sha = repair_commit_sha
        order.container_image_ref = sandbox_result["image_ref"]
        order.container_image_digest = sandbox_result["image_digest"]
        order.error_type = None
        order.error_stage = None
        await order_writer.save(order)
        await notify_order_progress(
            thread,
            f"🧪 Sandbox успішно перевірив точний виправлений коміт `{repair_commit_sha}`.",
        )
        recovered_github_operation = True
        repair_sandbox_passed = True
    existing_root_dir = getattr(order, "project_repo_path", None)
    existing_project_branch = getattr(order, "project_branch", None)
    existing_render_name = getattr(order, "render_service_name", None)
    if bool(existing_root_dir) != bool(existing_project_branch) or (
        existing_render_name and not (existing_root_dir and existing_project_branch)
    ):
        raise ProviderOperationRecoveryRequired(
            "persisted GitHub/Render identity is incomplete; recovery stopped before token request"
        )
    if isinstance(existing_root_dir, str) and isinstance(existing_project_branch, str):
        existing_root_match = re.fullmatch(
            rf"generated_projects/order_{order.order_id}_([0-9a-f]{{6}})",
            existing_root_dir,
        )
        if (
            not existing_root_match
            or generated_project_branch(existing_root_dir, GROX_PROJECTS_BRANCH)
            != existing_project_branch
        ):
            raise ProviderOperationRecoveryRequired(
                "persisted GitHub identity does not match the order's deterministic branch"
            )
        if not recovered_github_operation:
            existing_operation_key = (
                f"github_publish:{existing_root_dir}:{existing_project_branch}"
            )
            existing_operation = await order_writer.get_provider_operation(
                order_id=order.order_id,
                operation_key=existing_operation_key,
            )
            if existing_operation is not None and existing_operation.state in {
                "SUBMISSION_POSSIBLE",
                "OUTCOME_UNKNOWN",
                "CONFIRMED",
            }:
                manifest = (existing_operation.provider_identity or {}).get("file_manifest")
                if not isinstance(manifest, dict) or not manifest:
                    raise ProviderOperationRecoveryRequired(
                        "interrupted GitHub operation has no recoverable file manifest"
                    )
                expected_commit = None
                if existing_operation.state == "CONFIRMED":
                    stored_result = existing_operation.result
                    expected_commit = (
                        stored_result.get("commit")
                        if isinstance(stored_result, dict) else None
                    )
                    if not isinstance(expected_commit, str):
                        raise ProviderOperationRecoveryRequired(
                            "confirmed GitHub operation has no stored commit SHA"
                        )
                commit_message = (
                    f"Grox: publish complete project for order #{order.order_id}"
                )
                async with aiohttp.ClientSession(
                    timeout=aiohttp.ClientTimeout(total=120)
                ) as recovery_session:
                    recovered_project = await fetch_published_project_files(
                        recovery_session,
                        GITHUB_API_URL,
                        {
                            "Authorization": f"Bearer {GITHUB_TOKEN}",
                            "Accept": "application/vnd.github+json",
                            "X-GitHub-Api-Version": "2022-11-28",
                        },
                        repo,
                        existing_project_branch,
                        existing_root_dir,
                        manifest,
                        commit_message,
                        expected_commit_sha=expected_commit,
                    )
                if recovered_project is None:
                    raise ProviderOperationRecoveryRequired(
                        "the persisted GitHub branch does not yet prove the exact project contents"
                    )
                files = recovered_project["files"]
                order.project_commit_sha = recovered_project["commit"]
                if existing_operation.state != "CONFIRMED":
                    await order_writer.observe_provider_operation(
                        order_id=order.order_id,
                        operation_key=existing_operation_key,
                        expected_state=existing_operation.state,
                        observation_state="CONFIRMED",
                        evidence={
                            "commit": recovered_project["commit"],
                            "tree": recovered_project["tree"],
                            "files": len(files),
                            "branch": existing_project_branch,
                            "branch_created": False,
                            "reconciled": True,
                        },
                    )
                recovered_github_operation = True

    # Fresh projects are generated and validated by Gemini. An interrupted
    # publication with a durable file manifest is restored from GitHub above,
    # avoiding a new model generation and a changed request fingerprint.
    try:
        if files is None and order.initial_project_snapshot_json is not None:
            files = decode_initial_project_snapshot(
                order.initial_project_snapshot_json,
                order_id=order.order_id,
                task=order.task,
            )
        if files is None:
            files = await generate_order_project()
    except Exception as error:
        order.error_type = type(error).__name__
        order.error_stage = "project_generation"
        raise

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

    # A confirmed Render create is durable evidence that the service already
    # exists. Recover its result and the non-secret Discord bot ID from Neon;
    # do not ask the owner to re-enter a raw token that is neither needed nor
    # stored by Grox. Unresolved Render operations still follow the normal
    # token/reconciliation path and remain fail-closed.
    recovered_render_operation = None
    recovered_render_info = None
    recovered_bot_id = None
    recovered_token_fingerprint = None
    if isinstance(existing_root_dir, str) and isinstance(existing_render_name, str):
        root_match = re.fullmatch(
            rf"generated_projects/order_{order.order_id}_([0-9a-f]{{6}})",
            existing_root_dir,
        )
        if root_match is None:
            raise ProviderOperationRecoveryRequired(
                "persisted Render identity has no valid deterministic project root"
            )
        expected_service_name = f"grox-order-{order.order_id}-{root_match.group(1)}"
        if existing_render_name != expected_service_name:
            raise ProviderOperationRecoveryRequired(
                "persisted Render service name does not match the project identity"
            )
        recovered_render_operation = await order_writer.get_provider_operation(
            order_id=order.order_id,
            operation_key=f"render_create:{expected_service_name}",
        )
        if (
            recovered_render_operation is not None
            and recovered_render_operation.state in {
                "CONFIRMED",
                "SUBMISSION_POSSIBLE",
                "OUTCOME_UNKNOWN",
            }
        ):
            if (
                recovered_render_operation.provider != "render"
                or recovered_render_operation.operation_kind != "create_service"
            ):
                raise ProviderOperationRecoveryRequired(
                    "persisted Render operation has an unexpected provider identity"
                )
            reservation = await get_generated_discord_token_reservation(order.order_id)
            if reservation is None:
                raise ProviderOperationRecoveryRequired(
                    "persisted Render operation has no durable Discord token reservation"
                )
            recovered_token_fingerprint, recovered_bot_id = reservation
            if recovered_render_operation.state == "CONFIRMED":
                if (
                    not isinstance(recovered_render_operation.result, dict)
                    or not isinstance(recovered_render_operation.result.get("id"), str)
                    or not recovered_render_operation.result.get("id")
                    or not isinstance(recovered_render_operation.result.get("url"), str)
                    or not recovered_render_operation.result["url"].startswith("https://")
                ):
                    raise ProviderOperationRecoveryRequired(
                        "confirmed Render operation has incomplete service evidence"
                    )
                recovered_render_info = recovered_render_operation.result

    render_operation_recovery = (
        recovered_render_operation is not None
        and recovered_render_operation.state in {
            "CONFIRMED",
            "SUBMISSION_POSSIBLE",
            "OUTCOME_UNKNOWN",
        }
    )

    # Reuse the non-secret reservation for any operation whose original
    # Render submission may already have reached the provider. A new token is
    # required only before a first submission or a safe, never-submitted plan.
    generated_discord_token = None
    if render_operation_recovery:
        generated_bot_id = recovered_bot_id
    else:
        generated_token_result = await request_generated_discord_token(order, thread)
        if not generated_token_result:
            order.error_type = order.error_type or "DiscordTokenInputRequired"
            order.error_stage = "discord_token_input"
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

    # Reuse a previously persisted GitHub identity after an interrupted
    # publication. The Render name is derived from the same suffix but is not
    # persisted until immediately before the Render create request; this keeps
    # startup cleanup able to release tokens for attempts that never reached
    # Render.
    existing_identity = (
        getattr(order, "project_repo_path", None),
        getattr(order, "project_branch", None),
        getattr(order, "render_service_name", None),
    )
    if any(existing_identity):
        root_dir, project_branch, persisted_service_name = existing_identity
        expected_root = re.fullmatch(
            rf"generated_projects/order_{order.order_id}_([0-9a-f]{{6}})",
            root_dir if isinstance(root_dir, str) else "",
        )
        if not expected_root or (
            generated_project_branch(root_dir, GROX_PROJECTS_BRANCH) != project_branch
        ):
            raise RuntimeError(
                "Збережена ідентичність GitHub-проєкту неповна або некоректна; "
                "повторну публікацію зупинено."
            )
        suffix = expected_root.group(1)
        service_name = f"grox-order-{order.order_id}-{suffix}"
        if persisted_service_name not in (None, service_name):
            raise RuntimeError(
                "Збережена назва Render-сервісу не відповідає GitHub-проєкту; "
                "повторну публікацію зупинено."
            )
    else:
        suffix = uuid.uuid4().hex[:6]
        root_dir = f"generated_projects/order_{order.order_id}_{suffix}"
        service_name = f"grox-order-{order.order_id}-{suffix}"
        project_branch = generated_project_branch(root_dir, GROX_PROJECTS_BRANCH)

    # The per-order token was supplied through a private modal and is held only
    # in memory here. Reserve its fingerprint before publishing or deploying.
    if not render_operation_recovery:
        token_reserved, _token_fingerprint = await reserve_generated_discord_token(
            order.order_id, generated_discord_token, generated_bot_id, order_writer
        )
        if not token_reserved:
            await retry_discord_request(thread.send,
                "🔒 **Цей Discord-токен уже закріплений за іншим проєктом.**\n\n"
                "Я зупинив створення до публікації в GitHub і запуску Render. "
                "Для нового бота потрібен окремий токен його Discord-застосунку. "
                "Створи нове замовлення та передай новий токен лише через приватну форму Grox."
            )
            return False

    # Persist the deterministic retry identity BEFORE GitHub publication.
    # If Neon is unavailable, no external project is published. If the
    # subsequent commit-SHA write fails, a retry reuses this same identity.
    order.project_repo_path = root_dir
    order.project_branch = project_branch
    # Do not persist render_service_name yet. This is the deterministic
    # pre-Render identity boundary; bulk startup token cleanup is currently
    # disabled because missing identity alone does not fence a live worker.
    if not getattr(order, "render_service_name", None):
        order.render_service_name = None
    # A recovered manifest has already proven the exact published commit.
    # Only a genuinely new publication clears an older SHA before submission.
    if not recovered_github_operation:
        order.project_commit_sha = None
    try:
        await order_writer.save(order)
    except OrderLeaseOwnershipLost:
        # A stale worker must not release shared token reservations or send
        # further provider/Discord requests after its fence has been rejected.
        raise
    except Exception as error:
        order.error_type = type(error).__name__
        order.error_stage = "persist_project_identity"
        try:
            await release_generated_discord_token(
                order.order_id, generated_discord_token, order_writer
            )
        except OrderLeaseOwnershipLost:
            raise
        except Exception as release_error:
            print(
                f"[TOKEN RESERVATION RELEASE ERROR] {type(release_error).__name__}; "
                "reservation retained for manual review."
            )
        raise

    if repair_sandbox_passed:
        publish_result = {
            "commit": order.project_commit_sha,
            "files": len(files),
            "tree": repair_publish_result.get("tree"),
            "branch": project_branch,
            "reconciled": True,
        }
    else:
        await notify_order_progress(thread, "📦 **Публікую перевірені файли в GitHub...**")

        github_commit_message = (
            f"Grox: publish complete project for order #{order.order_id}"
        )
        github_file_manifest = {
            filename: hashlib.sha256(content.encode("utf-8")).hexdigest()
            for filename, content in sorted(files.items())
        }
        github_blob_manifest = build_github_file_manifest(root_dir, files)
        github_fingerprint_payload = {
            "repository": repo,
            "branch": project_branch,
            "root_dir": root_dir,
            "base_branch": GITHUB_BRANCH,
            "commit_message": github_commit_message,
            "files": github_file_manifest,
            "git_blob_manifest": github_blob_manifest,
        }
        github_request_fingerprint = "sha256:" + hashlib.sha256(
            json.dumps(
                github_fingerprint_payload,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            ).encode("utf-8")
        ).hexdigest()
        github_operation_key = f"github_publish:{root_dir}:{project_branch}"
        github_operation_identity = {
            "repository": repo,
            "branch": project_branch,
            "root_dir": root_dir,
            "base_branch": GITHUB_BRANCH,
            "file_manifest": github_blob_manifest,
        }

        async def submit_github_publish():
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=120)
            ) as github_session:
                return await publish_files_atomically(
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
                    github_commit_message,
                    create_branch_if_missing=True,
                    base_branch=GITHUB_BRANCH,
                )

        async def reconcile_github_publish():
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=120)
            ) as github_session:
                return await reconcile_published_project(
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
                    github_commit_message,
                )

        try:
            # Acquire the process-local publisher lock BEFORE committing
            # SUBMISSION_POSSIBLE, so lock contention cannot leave an already
            # authorized operation waiting to send its first provider request.
            async with GITHUB_WRITE_LOCK:
                publish_result = await execute_fenced_provider_operation(
                    order_writer,
                    order_id=order.order_id,
                    operation_key=github_operation_key,
                    provider="github",
                    operation_kind="publish_repository",
                    provider_identity=github_operation_identity,
                    fingerprint_version="sha256-json-v1",
                    request_fingerprint=github_request_fingerprint,
                    submit=submit_github_publish,
                    reconcile=reconcile_github_publish,
                )
        except OrderLeaseOwnershipLost:
            raise
        except ProviderOperationOutcomeUnknown as error:
            order.error_type = type(error).__name__
            order.error_stage = "github_publish_outcome_unknown"
            print(
                "[GITHUB PUBLISH OUTCOME UNKNOWN] Durable intent retained; "
                "token reservation retained and Render was not contacted."
            )
            await retry_discord_request(
                thread.send,
                "⚠️ **GitHub не підтвердив результат публікації.**\n\n"
                "Я зберіг ідентичність проєкту та резервування Discord-токена. "
                "Render не запускався, а повторну публікацію автоматично заблоковано "
                "до перевірки точної гілки GitHub."
            )
            return False
        except ProviderOperationRecoveryRequired as error:
            order.error_type = type(error).__name__
            order.error_stage = "github_publish_reconciliation_required"
            print(
                "[GITHUB PUBLISH RECOVERY REQUIRED] Existing durable operation "
                "blocks a second publication attempt."
            )
            await retry_discord_request(
                thread.send,
                "🔒 **Для цього проєкту вже є незавершена операція GitHub.**\n\n"
                "Я не надсилатиму повторний запит і не створюватиму Render-сервіс, "
                "поки не буде перевірено точну гілку та коміт."
            )
            return False
        except Exception as error:
            order.error_type = type(error).__name__
            order.error_stage = "github_publish_intent"
            print(
                f"[GITHUB PUBLISH BLOCKED] {type(error).__name__}; "
                "no new GitHub submission was authorized and the token reservation is retained."
            )
            await retry_discord_request(
                thread.send,
                "🔒 **Не вдалося безпечно підтвердити дозвіл на публікацію GitHub.**\n\n"
                "Я зупинив розгортання, зберіг резервування токена та не запускав Render."
            )
            return False

    published_commit_sha = publish_result.get("commit")
    if (
        not isinstance(published_commit_sha, str)
        or not re.fullmatch(r"[0-9a-f]{40}", published_commit_sha)
    ):
        order.error_type = "InvalidPublishedCommitSHA"
        order.error_stage = "github_publish_verification"
        await release_generated_discord_token(order.order_id, generated_discord_token, order_writer)
        await retry_discord_request(
            thread.send,
            "❌ GitHub не повернув коректний SHA опублікованого коміту. "
            "Розгортання в Render зупинено.",
        )
        return False

    await notify_order_progress(
        thread,
        f"✅ GitHub: усі {publish_result['files']} файлів опубліковано одним комітом. "
        f"SHA: `{published_commit_sha}`"
    )

    order.project_commit_sha = published_commit_sha
    # GitHub now holds the exact committed files; release the temporary
    # JSONB snapshot in the same fenced write that records the commit SHA.
    order.initial_project_snapshot_json = None
    # The identity was already persisted before publication. This second
    # snapshot binds it to the exact Git commit before Render is contacted.
    try:
        await order_writer.save(order)
    except OrderLeaseOwnershipLost:
        # Do not release shared credentials after lease ownership is lost.
        raise
    except Exception as error:
        order.error_type = type(error).__name__
        order.error_stage = "persist_published_commit"
        try:
            await release_generated_discord_token(
                order.order_id, generated_discord_token, order_writer
            )
        except OrderLeaseOwnershipLost:
            raise
        except Exception as release_error:
            print(
                f"[TOKEN RESERVATION RELEASE ERROR] {type(release_error).__name__}; "
                "reservation retained for manual review."
            )
        raise
    # The sandbox is a mandatory precondition for a NEW Render create.
    # Existing SUBMISSION_POSSIBLE/CONFIRMED operations bypass this gate only
    # to reconcile an already-authorized provider request; they never resubmit.
    if not render_operation_recovery and not repair_sandbox_passed:
        order.sandbox_status = "PENDING"
        order.sandbox_run_id = None
        order.sandbox_run_attempt = None
        order.sandbox_commit_sha = published_commit_sha
        order.container_image_ref = None
        order.container_image_digest = None
        try:
            await order_writer.save(order)
        except OrderLeaseOwnershipLost:
            raise

        try:
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=30)
            ) as sandbox_session:
                sandbox_result = await wait_for_generated_project_sandbox(
                    sandbox_session,
                    GITHUB_API_URL,
                    {
                        "Authorization": f"Bearer {GITHUB_TOKEN}",
                        "Accept": "application/vnd.github+json",
                        "X-GitHub-Api-Version": "2022-11-28",
                    },
                    repo,
                    project_branch,
                    published_commit_sha,
                    project_root=root_dir,
                    workflow_repository=SANDBOX_WORKFLOW_REPOSITORY,
                    provider_operation_writer=order_writer,
                    order_id=order.order_id,
                )
        except OrderLeaseOwnershipLost:
            raise
        except (SandboxRunFailed, SandboxBranchMoved) as error:
            order.sandbox_status = "FAILED"
            if isinstance(error, SandboxRunFailed):
                failed_run_id = getattr(error, "run_id", None)
                failed_run_attempt = getattr(error, "run_attempt", None)
                if (
                    isinstance(failed_run_id, int) and not isinstance(failed_run_id, bool)
                    and failed_run_id > 0
                    and isinstance(failed_run_attempt, int)
                    and not isinstance(failed_run_attempt, bool)
                    and failed_run_attempt > 0
                ):
                    order.sandbox_run_id = failed_run_id
                    order.sandbox_run_attempt = failed_run_attempt
            order.error_type = type(error).__name__
            order.error_stage = "generated_project_sandbox"
            diagnostics = getattr(error, "diagnostics", None)
            if isinstance(diagnostics, dict):
                artifact_id = diagnostics.get("artifact_id")
                exit_code = diagnostics.get("exit_code")
                diagnostic_tail = diagnostics.get("diagnostic_tail")
                safe_diagnostic_tail = None
                if isinstance(diagnostic_tail, str):
                    try:
                        safe_diagnostic_tail = sanitize_sandbox_diagnostic_tail(
                            diagnostic_tail
                        )
                    except ValueError:
                        # Invalid or oversized output is not persisted as repair evidence.
                        safe_diagnostic_tail = None
                truncated = diagnostics.get("truncated")
                diagnostic_source_sha = diagnostics.get("source_commit_sha")
                diagnostic_run_id = diagnostics.get("workflow_run_id")
                diagnostic_run_attempt = diagnostics.get("run_attempt")
                if (
                    isinstance(artifact_id, int) and not isinstance(artifact_id, bool)
                    and artifact_id > 0
                    and isinstance(exit_code, int) and not isinstance(exit_code, bool)
                    and exit_code != 0
                    and isinstance(safe_diagnostic_tail, str)
                    and bool(safe_diagnostic_tail.strip())
                    and isinstance(truncated, bool)
                    and isinstance(published_commit_sha, str)
                    and diagnostic_source_sha == published_commit_sha
                    and isinstance(diagnostic_run_id, int)
                    and not isinstance(diagnostic_run_id, bool)
                    and diagnostic_run_id > 0
                    and diagnostic_run_id == getattr(error, "run_id", None)
                    and isinstance(diagnostic_run_attempt, int)
                    and not isinstance(diagnostic_run_attempt, bool)
                    and diagnostic_run_attempt > 0
                    and diagnostic_run_attempt == getattr(error, "run_attempt", None)
                ):
                    repair_snapshot_prepared = False
                    if truncated is False:
                        try:
                            # Persist only runtime inputs for Gemini repair.
                            # README.md is regenerated from the final runtime files
                            # before publication; .gitignore remains inherited.
                            repair_source_files = {
                                name: files[name]
                                for name in ("main.py", "requirements.txt")
                                if name in files
                            }
                            prepare_sandbox_repair_order_state(
                                order,
                                repository=repo,
                                branch=project_branch,
                                root_dir=root_dir,
                                source_commit_sha=published_commit_sha,
                                files=repair_source_files,
                                diagnostic=diagnostics,
                            )
                            repair_snapshot_prepared = True
                        except ValueError as preparation_error:
                            # Keep the verified failure evidence, but do not
                            # authorize repair generation from an unsupported
                            # source shape, exhausted attempt budget, or
                            # mismatched source identity.
                            print(
                                "[SANDBOX REPAIR PREPARATION BLOCKED] "
                                f"{type(preparation_error).__name__}; "
                                "no repair provider call will be authorized."
                            )
                    if not repair_snapshot_prepared:
                        order.sandbox_diagnostic_artifact_id = artifact_id
                        order.sandbox_diagnostic_source_commit_sha = diagnostic_source_sha
                        order.sandbox_diagnostic_workflow_run_id = diagnostic_run_id
                        order.sandbox_diagnostic_run_attempt = diagnostic_run_attempt
                        order.sandbox_diagnostic_exit_code = exit_code
                        order.sandbox_diagnostic_tail = safe_diagnostic_tail
                        order.sandbox_diagnostic_truncated = truncated
                    else:
                        order.error_stage = "generated_project_sandbox_repair_ready"
            await order_writer.save(order)
            await release_generated_discord_token(
                order.order_id, generated_discord_token, order_writer
            )
            await retry_discord_request(
                thread.send,
                "❌ **Ізольована перевірка проєкту не пройдена.**\n\n"
                "Render не запускався. Потрібно виправити проєкт і пройти перевірку повторно."
            )
            return False
        except SandboxGateError as error:
            # Missing, ambiguous, unavailable, or still-running sandbox evidence
            # is not permission to deploy. Keep the token reservation for resume.
            order.sandbox_status = "PENDING"
            order.error_type = type(error).__name__
            order.error_stage = "generated_project_sandbox_pending"
            await order_writer.save(order)
            await retry_discord_request(
                thread.send,
                "⏳ **Очікую на підтвердження ізольованої перевірки.**\n\n"
                "Render не запускався. Замовлення збережено для безпечного продовження."
            )
            return False
        except Exception as error:
            order.sandbox_status = "PENDING"
            order.error_type = type(error).__name__
            order.error_stage = "generated_project_sandbox_lookup"
            await order_writer.save(order)
            await retry_discord_request(
                thread.send,
                "🔒 **Не вдалося підтвердити результат sandbox.**\n\n"
                "Я зупинив розгортання та зберіг замовлення для повторної перевірки."
            )
            return False

        if (
            not isinstance(sandbox_result, dict)
            or sandbox_result.get("conclusion") != "success"
            or sandbox_result.get("commit_sha") != published_commit_sha
            or isinstance(sandbox_result.get("run_id"), bool)
            or not isinstance(sandbox_result.get("run_id"), int)
            or sandbox_result["run_id"] <= 0
            or isinstance(sandbox_result.get("run_attempt"), bool)
            or not isinstance(sandbox_result.get("run_attempt"), int)
            or sandbox_result["run_attempt"] <= 0
            or not isinstance(sandbox_result.get("image_ref"), str)
            or not re.fullmatch(
                rf"ghcr.io/{re.escape(repo.split('/', 1)[0].lower())}/grox-generated-projects@sha256:[0-9a-f]{{64}}",
                sandbox_result["image_ref"],
            )
            or sandbox_result.get("image_digest") != sandbox_result["image_ref"].rsplit("@", 1)[-1]
        ):
            order.sandbox_status = "PENDING"
            order.error_type = "InvalidSandboxEvidence"
            order.error_stage = "generated_project_sandbox_evidence"
            await order_writer.save(order)
            await retry_discord_request(
                thread.send,
                "🔒 **Отримано неповне підтвердження sandbox.**\n\n"
                "Render не запускався."
            )
            return False

        order.sandbox_status = "PASSED"
        order.sandbox_run_id = sandbox_result["run_id"]
        order.sandbox_run_attempt = sandbox_result["run_attempt"]
        order.sandbox_commit_sha = published_commit_sha
        order.container_image_ref = sandbox_result["image_ref"]
        order.container_image_digest = sandbox_result["image_digest"]
        try:
            await order_writer.save(order)
        except OrderLeaseOwnershipLost:
            raise
        await notify_order_progress(
            thread,
            f"🧪 Sandbox: перевірка успішна для коміту {published_commit_sha}."
        )

    render_env: dict[str, str] = {}

    if generated_groq_key:
        render_env["GROQ_API_KEY"] = generated_groq_key

    if generated_platform == "Discord" and generated_discord_token is not None:
        render_env["DISCORD_TOKEN"] = generated_discord_token
    if bot2:
        render_env.update({
            "BOT2_MODE": "1",
            "BOT2_MIN_GUILD_MEMBERS": str(BOT2_MIN_GUILD_MEMBERS),
        })
        if BOT2_DATABASE_URL:
            render_env["DATABASE_URL"] = BOT2_DATABASE_URL

    image_ref = getattr(order, "container_image_ref", None)
    image_digest = getattr(order, "container_image_digest", None)
    legacy_render_recovery = (
        render_operation_recovery
        and image_ref in (None, "")
        and isinstance(recovered_render_operation.provider_identity, dict)
        and recovered_render_operation.provider_identity.get("runtime") == "python"
    )
    if legacy_render_recovery:
        # Keep read-only reconciliation for older Git-backed orders created
        # before immutable image artifacts were introduced.
        registry_credential_id = None
    elif render_operation_recovery:
        registry_credential_id = getattr(order, "render_registry_credential_id", None)
        if (
            not isinstance(registry_credential_id, str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", registry_credential_id)
        ):
            raise ProviderOperationRecoveryRequired(
                "persisted Render GHCR credential identity is missing or malformed"
            )
    else:
        try:
            registry_credential_id = await get_render_ghcr_credential_id()
        except OrderLeaseOwnershipLost:
            raise
        except Exception as error:
            order.error_type = type(error).__name__
            order.error_stage = "render_ghcr_credential"
            await order_writer.save(order)
            raise
        order.render_registry_credential_id = registry_credential_id
        await order_writer.save(order)

    if not legacy_render_recovery:
        if (
            not isinstance(image_ref, str)
            or not re.fullmatch(
                rf"ghcr.io/{re.escape(repo.split('/', 1)[0].lower())}/grox-generated-projects@sha256:[0-9a-f]{{64}}",
                image_ref,
            )
            or image_digest != image_ref.rsplit("@", 1)[-1]
        ):
            raise ProviderOperationRecoveryRequired(
                "persisted immutable generated image reference is missing or malformed"
            )

    render_operation_identity = {
        "service_name": service_name,
        "repository": repo,
        "branch": project_branch,
        "root_dir": root_dir,
        "project_commit_sha": published_commit_sha,
        "service_type": "web_service",
        "runtime": "python" if legacy_render_recovery else "image",
        "plan": "free",
        "region": "frankfurt",
        "health_check_path": "/health" if bot2 else "/",
    }
    if not legacy_render_recovery:
        render_operation_identity.update({
            "image_ref": image_ref,
            "image_digest": image_digest,
            "registry_credential_id": registry_credential_id,
        })
    # Never store raw Render environment values in the operation ledger.
    # Hash each value so token/key changes alter the immutable request identity.
    render_env_fingerprint = {
        key: hashlib.sha256(value.encode("utf-8")).hexdigest()
        for key, value in sorted(render_env.items())
    }
    if render_operation_recovery and not legacy_render_recovery:
        # Reuse exact durable hashes; do not rebuild them from incomplete env values.
        recovered_fingerprints = render_environment_fingerprints_from_order(
            asdict(order),
            expected_token_fingerprint=recovered_token_fingerprint,
        )
        if recovered_fingerprints is None:
            raise ProviderOperationRecoveryRequired(
                "persisted Render environment fingerprints are missing or invalid"
            )
        render_env_fingerprint = {
            key: value for key, value in recovered_fingerprints.items()
            if key != "PORT"
        }
    elif render_operation_recovery:
        render_env_fingerprint["DISCORD_TOKEN"] = recovered_token_fingerprint
    else:
        order.render_environment_fingerprints = dict(render_env_fingerprint)

    # Persist the exact image, credential, service and environment identity
    # together immediately before the create operation can be submitted.
    order.render_service_name = service_name
    try:
        await order_writer.save(order)
    except OrderLeaseOwnershipLost:
        raise
    except Exception as error:
        order.error_type = type(error).__name__
        order.error_stage = "persist_render_service_name"
        try:
            await release_generated_discord_token(
                order.order_id, generated_discord_token, order_writer
            )
        except OrderLeaseOwnershipLost:
            raise
        except Exception as release_error:
            print(
                f"[TOKEN RESERVATION RELEASE ERROR] {type(release_error).__name__}; "
                "reservation retained for manual review."
            )
        raise

    await notify_order_progress(thread, "☁️ **Створюю окремий Render-сервіс...**")

    render_fingerprint_payload = {
        "identity": render_operation_identity,
        "environment_sha256": render_env_fingerprint,
        "build_command": (
            "pip install -r requirements.txt" if legacy_render_recovery else None
        ),
        "start_command": (
            "python main.py" if legacy_render_recovery
            else "image-entrypoint: python main.py"
        ),
    }
    render_request_fingerprint = "sha256:" + hashlib.sha256(
        json.dumps(
            render_fingerprint_payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    ).hexdigest()
    if render_operation_recovery and (
        recovered_render_operation.fingerprint_version != "sha256-json-v1"
        or not isinstance(recovered_render_operation.request_fingerprint, str)
        or not re.fullmatch(
            r"sha256:[0-9a-f]{64}",
            recovered_render_operation.request_fingerprint,
        )
    ):
        raise ProviderOperationRecoveryRequired(
            "persisted Render operation has an unsupported or malformed request fingerprint"
        )
    if (
        render_operation_recovery
        and recovered_render_operation.state != "CONFIRMED"
        and recovered_render_operation.request_fingerprint != render_request_fingerprint
    ):
        raise ProviderOperationRecoveryRequired(
            "persisted Render request fingerprint does not match the recovered token and deployment configuration"
        )
    render_operation_key = f"render_create:{service_name}"

    async def submit_render_create():
        return await deploy_project_to_render(
            service_name,
            root_dir,
            extra_env=render_env,
            is_bot2_service=bot2,
            project_branch=project_branch,
            image_ref=image_ref,
            registry_credential_id=registry_credential_id,
        )

    async def reconcile_render_create():
        api_url = "https://api.render.com/v1"
        headers = {
            "Authorization": f"Bearer {RENDER_API_KEY}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=120)
        ) as render_session:
            async with render_session.get(
                f"{api_url}/owners",
                headers=headers,
            ) as response:
                if response.status != 200:
                    raise RuntimeError(
                        f"Render owner reconciliation returned HTTP {response.status}."
                    )
                owners_data = await response.json()
            owner_id = render_owner_id_from_response(owners_data)
            if owner_id is None:
                raise RuntimeError("Render owner reconciliation could not identify the workspace.")
            return await reconcile_render_service(
                render_session,
                api_url,
                headers,
                service_name=service_name,
                owner_id=owner_id,
                repo=repo,
                branch=project_branch,
                root_dir=root_dir,
                image_ref=image_ref,
                registry_credential_id=registry_credential_id,
                expected_env_fingerprints={
                    **render_env_fingerprint,
                    "PORT": hashlib.sha256(b"10000").hexdigest(),
                } if not legacy_render_recovery else None,
                plan=render_operation_identity["plan"],
                region=render_operation_identity["region"],
                health_check_path=render_operation_identity["health_check_path"],
                auto_deploy_trigger="off",
            )

    expected_render_identity = render_operation_identity
    if render_operation_recovery:
        # Match the durable provider identity before any reconciliation call.
        # This is read-only recovery, never a new Render submission.
        if recovered_render_operation.provider_identity != expected_render_identity:
            raise ProviderOperationRecoveryRequired(
                "persisted Render operation identity does not match the recovered project"
            )

        # A CONFIRMED ledger result proves the original POST was accepted, but
        # it does not prove that the live image service still has the same
        # immutable image, registry credential, and exact environment. For
        # image deployments always re-read Render before readiness; legacy
        # Git-backed orders retain their historical confirmed-result path.
        confirmed_render_info = recovered_render_info
        must_reconcile_confirmed_image = (
            recovered_render_operation.state == "CONFIRMED"
            and not legacy_render_recovery
        )
        if recovered_render_info is None or must_reconcile_confirmed_image:
            try:
                reconciled_render_info = await reconcile_render_create()
            except OrderLeaseOwnershipLost:
                raise
            except Exception as error:
                raise ProviderOperationRecoveryRequired(
                    "persisted Render operation could not be reconciled by exact service identity"
                ) from error
            if (
                not isinstance(reconciled_render_info, dict)
                or not isinstance(reconciled_render_info.get("id"), str)
                or not reconciled_render_info.get("id")
                or not isinstance(reconciled_render_info.get("url"), str)
                or not reconciled_render_info["url"].startswith("https://")
            ):
                raise ProviderOperationRecoveryRequired(
                    "persisted Render operation remains unresolved; exact service was not found"
                )
            if (
                must_reconcile_confirmed_image
                and (
                    not isinstance(confirmed_render_info, dict)
                    or confirmed_render_info.get("id") != reconciled_render_info["id"]
                )
            ):
                raise ProviderOperationRecoveryRequired(
                    "confirmed Render service ID differs from the exact live service identity"
                )
            recovered_render_info = reconciled_render_info
            if recovered_render_operation.state != "CONFIRMED":
                await order_writer.observe_provider_operation(
                    order_id=order.order_id,
                    operation_key=render_operation_key,
                    expected_state=recovered_render_operation.state,
                    observation_state="CONFIRMED",
                    evidence=recovered_render_info,
                )
        render_info = recovered_render_info
    else:
        try:
            render_info = await execute_fenced_provider_operation(
                order_writer,
                order_id=order.order_id,
                operation_key=render_operation_key,
                provider="render",
                operation_kind="create_service",
                provider_identity=render_operation_identity,
                fingerprint_version="sha256-json-v1",
                request_fingerprint=render_request_fingerprint,
                submit=submit_render_create,
                reconcile=reconcile_render_create,
                definitive_no_effect=lambda error: (
                    isinstance(error, RenderServiceCreationError)
                    and not error.creation_uncertain
                ),
            )
        except OrderLeaseOwnershipLost:
            raise
        except ProviderOperationRejectedNoEffect as error:
            order.error_type = type(error).__name__
            order.error_stage = "render_create"
            try:
                await release_generated_discord_token(
                    order.order_id, generated_discord_token, order_writer
                )
            except OrderLeaseOwnershipLost:
                raise
            except Exception as release_error:
                print(
                    f"[TOKEN RESERVATION RELEASE ERROR] {type(release_error).__name__}; "
                    "reservation retained for manual review."
                )
            raise
        except ProviderOperationOutcomeUnknown as error:
            order.error_type = type(error).__name__
            order.error_stage = "render_create_outcome_unknown"
            print(
                "[RENDER CREATE OUTCOME UNKNOWN] Durable intent and Discord token "
                "reservation retained; automatic retry is blocked."
            )
            raise
        except ProviderOperationRecoveryRequired as error:
            order.error_type = type(error).__name__
            order.error_stage = "render_create_reconciliation_required"
            print(
                "[RENDER CREATE RECOVERY REQUIRED] Exact service identity is not "
                "yet confirmed; token reservation retained and no second create sent."
            )
            raise
        except Exception as error:
            order.error_type = type(error).__name__
            order.error_stage = "render_create_operation_intent"
            print(
                f"[RENDER CREATE BLOCKED] {type(error).__name__}; "
                "no unjournaled Render create was attempted."
            )
            raise


    order.render_service_id = render_info.get("id")
    order.deployment_url = render_info.get("url")
    try:
        await order_writer.save(order)
    except OrderLeaseOwnershipLost:
        # Do not release shared credentials after lease ownership is lost.
        raise
    except Exception as error:
        order.error_type = type(error).__name__
        order.error_stage = "persist_render_identity"
        raise

    render_readiness_evidence = (
        {"expected_commit_sha": published_commit_sha}
        if legacy_render_recovery
        else {
            "expected_image_ref": image_ref,
            "expected_image_digest": image_digest,
        }
    )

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
            **render_readiness_evidence,
        )
        if not ready:
            order.error_type = "RenderReadinessFailed"
            order.error_stage = "render_readiness"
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
        **render_readiness_evidence,
    )
    if not ready:
        order.error_type = "RenderReadinessFailed"
        order.error_stage = "render_readiness"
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
            try:
                delay, reason = discord_retry_delay(error, attempt)
            except ValueError as parse_error:
                # The 429 itself proves this submission had no effect. Preserve
                # that fact for the durable provider-operation ledger instead
                # of misclassifying the parser failure as an unknown outcome.
                raise DiscordThreadRateLimitRetryUnrepresentable(
                    "Discord supplied an unrepresentable Retry-After value; "
                    "thread creation was rejected without effect."
                ) from parse_error
            print(
                f"[THREAD RATE LIMIT] order=#{order.order_id}; {reason}; "
                f"retrying in {delay}s (attempt {attempt})."
            )
            # Keep the saved order and active slot. Do not mark it ERROR or
            # create another order just because Discord temporarily blocks API calls.
            await sleep_in_chunks(delay)


async def resume_interrupted_intake(
    order: Order,
    thread: discord.Thread,
    *,
    lease_context,
):
    """Resume durable requirement discovery under a newly claimed order lease."""
    if lease_context is None:
        raise RuntimeError("a preclaimed, status-fenced intake lease is required")
    order_writer = None
    # The rejection handler may run before requirement discovery or deployment.
    # Initialize the stage before entering the try so every failure is recordable.
    current_stage = "intake_recovery"
    try:
        worker_task = asyncio.current_task()
        if worker_task is None:
            raise RuntimeError("intake recovery worker task is unavailable")
        lease_context.start_heartbeat(worker_task)
        order_writer = OrderLeaseWriter(lease_context)

        order.status = "IN_PROGRESS"
        order.error_type = None
        order.error_stage = None
        order.intake_state = validate_intake_state(order.intake_state)
        await order_writer.save(order)

        if order.intake_state["phase"] == "AWAITING_INITIAL":
            initial_lookup = await wait_for_next_client_message(
                bot,
                thread,
                expected_thread_id=thread.id,
                expected_parent_channel_id=order.source_channel_id,
                client_id=order.client_id,
                after_message_id=order.intake_state["last_message_id"],
                timeout=CLIENT_TIMEOUT,
            )
            if initial_lookup.status == "unresolved":
                raise DiscordIntakeRecoveryUnresolved(initial_lookup.reason)
            if initial_lookup.status == "timeout":
                await notify_order_progress(
                    thread,
                    "⏰ Час очікування початкового ТЗ минув. Замовлення закрито.",
                )
                order.status = "EXPIRED"
                await order_writer.save(order)
                return
            if initial_lookup.status != "found" or initial_lookup.message is None:
                raise DiscordIntakeRecoveryUnresolved("initial_client_message_not_found")

            initial_content = getattr(initial_lookup.message, "content", None)
            if not isinstance(initial_content, str):
                raise DiscordIntakeRecoveryUnresolved(
                    "initial_client_message_content_unavailable"
                )
            first_message = initial_content.strip()
            if not first_message:
                await notify_order_progress(thread, "❌ ТЗ не може бути порожнім.")
                order.status = "ERROR"
                order.error_type = "EmptyTask"
                order.error_stage = "validate_initial_task"
                await order_writer.save(order)
                return
            if len(first_message) > MAX_TASK_LENGTH:
                await notify_order_progress(
                    thread,
                    f"❌ ТЗ занадто велике. Максимум: {MAX_TASK_LENGTH} символів.",
                )
                order.status = "ERROR"
                order.error_type = "InitialTaskTooLong"
                order.error_stage = "validate_initial_task"
                await order_writer.save(order)
                return

            order.intake_state, intake_result = record_client_message(
                order.intake_state,
                message_id=initial_lookup.message.id,
                content=first_message,
                max_length=MAX_TASK_LENGTH,
            )
            if intake_result != "accepted":
                raise DiscordIntakeRecoveryUnresolved("initial_task_not_newly_accepted")
            await order_writer.save(order)
        else:
            saved_conversation = order.intake_state["conversation"]
            if not saved_conversation:
                raise DiscordIntakeRecoveryUnresolved("saved_intake_conversation_missing")
            first_message = saved_conversation[0]["content"]

        final_task = await discover_requirements(
            order,
            thread,
            first_message,
            order_writer=order_writer,
        )
        if not final_task:
            if order.status not in {"CANCELLED", "EXPIRED"}:
                order.status = "ERROR"
                order.error_type = order.error_type or "RequirementsNotCompleted"
                order.error_stage = order.error_stage or "discover_requirements"
            await order_writer.save(order)
            return

        if len(final_task) > MAX_TASK_LENGTH:
            order.status = "ERROR"
            order.error_type = "FinalTaskTooLong"
            order.error_stage = "validate_final_task"
            await order_writer.save(order)
            return

        order.task = final_task
        order.project_type = "IT-проєкт"
        order.client_budget = extract_budget(final_task)
        order.complexity = "Не оцінюється"
        order.price_reason = ""
        order.budget = 0
        order.client_approved_price = True
        await order_writer.save(order)

        if not is_software_bot_project(final_task) or detect_bot_platform(final_task) != "Discord":
            await retry_discord_request(
                thread.send,
                "ℹ️ Уточнення завершено, але цей запит не визначено як Discord-бот. "
                "Автоматичне розгортання не запускатиму.",
            )
            order.status = "UNSUPPORTED"
            await order_writer.save(order)
            return

        await retry_discord_request(
            thread.send,
            "📋 **Фінальне ТЗ відновлено.**\n\n"
            "🧠 Продовжую створення Discord-бота зі збереженого стану.",
        )
        current_stage = "software_bot_build_and_deploy"
        success = await build_and_deploy_software_bot(
            order,
            thread,
            order_writer=order_writer,
        )
        if not success:
            if detect_bot_platform(order.task) != "Discord":
                order.status = "UNSUPPORTED"
            elif order.error_stage in RECOVERABLE_DEPLOYMENT_ERROR_STAGES:
                order.status = "INTERRUPTED"
                order.error_type = order.error_type or "DeploymentEvidencePending"
            else:
                order.status = "ERROR"
                order.error_type = order.error_type or "BuildOrDeployReturnedFalse"
                order.error_stage = order.error_stage or current_stage
            await order_writer.save(order)
            return

        current_stage = "discord_completion_notice"

        async def submit_completion_notice(content: str, nonce: str):
            return await send_discord_message_once(thread, content, nonce)

        await send_order_completion_notice(
            order_writer,
            order_id=order.order_id,
            channel=thread,
            bot_user_id=bot.user.id,
            content=completed_message(order),
            send_once=submit_completion_notice,
            definitive_no_effect=discord_notification_definitive_no_effect,
            history_limit=None,
            reconcile_planned=True,
        )
        order.status = "COMPLETED"
        await order_writer.save(order)
        # Terminal completion frees capacity before the optional follow-up chat.
        try:
            await lease_context.stop_heartbeat()
        except Exception as heartbeat_error:
            print(
                f"[INTAKE RESUME HEARTBEAT STOP ERROR] "
                f"{safe_exception(heartbeat_error)}."
            )
        release_order_slot(
            order.discord_message_id,
            order.client_id,
            active_orders,
            active_clients,
        )
        try:
            await post_delivery_conversation(order, thread)
        except Exception as error:
            print(
                f"[POST-DELIVERY CONVERSATION ERROR] order_id={order.order_id}; "
                f"{safe_exception(error)}."
            )

    except OrderLeaseFinalizationPreparationFailed as error:
        print(
            f"[ORDER FINALIZATION PREPARATION FAILED] order_id={getattr(locals().get('order'), 'order_id', locals().get('order_id', 'unknown'))}; "
            f"{type(error).__name__}; terminal CAS was not attempted; no retry or contradictory notification."
        )
    except OrderLeaseFinalizationUncertain as error:
        print(
            f"[INTAKE RESUME PERSISTENCE UNCERTAIN] order_id={order.order_id}; "
            f"{type(error).__name__}; no retry or contradictory notification."
        )
    except OrderLeaseOwnershipLost as error:
        print(
            f"[INTAKE RESUME LEASE LOST] order_id={order.order_id}; "
            f"{type(error).__name__}; no shared cleanup attempted."
        )
    except (ProviderOperationOutcomeUnknown, ProviderOperationRecoveryRequired) as error:
        if order_writer is not None and order_writer.terminal_status is None:
            order.status = "INTERRUPTED"
            order.error_type = order.error_type or type(error).__name__
            order.error_stage = order.error_stage or "provider_recovery"
            try:
                await order_writer.save(order)
            except OrderLeaseOwnershipLost:
                pass
    except ProviderOperationRejectedNoEffect as error:
        # The provider proved that the operation had no effect. Keep this
        # terminal, matching the normal and deployment-resume paths; the
        # ledger intentionally forbids retrying the same rejected operation.
        print(
            f"[INTAKE RESUME PROVIDER REJECTED] order_id={order.order_id}; "
            f"{safe_exception(error)}."
        )
        if order_writer is not None and order_writer.terminal_status is None:
            order.status = "ERROR"
            order.error_type = order.error_type or type(error).__name__
            order.error_stage = order.error_stage or current_stage
            try:
                await order_writer.save(order)
            except OrderLeaseOwnershipLost:
                pass
    except Exception as error:
        print(
            f"[INTAKE RESUME ERROR] order_id={order.order_id}; "
            f"{safe_exception(error)}."
        )
        if order_writer is not None and order_writer.terminal_status is None:
            order.status = "INTERRUPTED"
            order.error_type = order.error_type or type(error).__name__
            order.error_stage = order.error_stage or "intake_recovery"
            try:
                await order_writer.save(order)
            except OrderLeaseOwnershipLost:
                pass
    finally:
        try:
            if lease_context is not None:
                try:
                    await lease_context.stop_heartbeat()
                except Exception as error:
                    print(
                        f"[INTAKE RESUME HEARTBEAT STOP ERROR] "
                        f"{safe_exception(error)}."
                    )
        finally:
            # Slot release must survive cancellation during heartbeat shutdown.
            release_order_slot(
                order.discord_message_id,
                order.client_id,
                active_orders,
                active_clients,
            )


async def resume_interrupted_deployment(
    order: Order,
    thread: discord.Thread,
    *,
    lease_context,
):
    """Resume under the already-claimed, status-fenced order lease."""
    if lease_context is None:
        raise RuntimeError("a preclaimed, status-fenced order lease is required")
    order_writer = None
    try:
        worker_task = asyncio.current_task()
        if worker_task is None:
            raise RuntimeError("resume worker task is unavailable")
        lease_context.start_heartbeat(worker_task)
        order_writer = OrderLeaseWriter(lease_context)

        order.status = "IN_PROGRESS"
        order.error_type = None
        order.error_stage = None
        await order_writer.save(order)

        success = await build_and_deploy_software_bot(
            order,
            thread,
            order_writer=order_writer,
        )
        if not success:
            if order.error_stage in RECOVERABLE_DEPLOYMENT_ERROR_STAGES:
                # Preserve the owner-resume path while an external operation
                # is unresolved or a confirmed service still needs readiness.
                order.status = "INTERRUPTED"
                if order.error_stage == "discord_token_input":
                    order.error_type = order.error_type or "DiscordTokenInputRequired"
            else:
                order.status = "ERROR"
                if not order.error_type:
                    order.error_type = "DeploymentResumeFailed"
                if not order.error_stage:
                    order.error_stage = "resume_deployment"
            await order_writer.save(order)
            return

        order.error_stage = "discord_completion_notice"

        current_stage = "discord_completion_notice"

        async def submit_completion_notice(content: str, nonce: str):
            return await send_discord_message_once(thread, content, nonce)

        await send_order_completion_notice(
            order_writer,
            order_id=order.order_id,
            channel=thread,
            bot_user_id=bot.user.id,
            content=completed_message(order),
            send_once=submit_completion_notice,
            definitive_no_effect=discord_notification_definitive_no_effect,
            history_limit=None,
            reconcile_planned=True,
        )

        order.status = "COMPLETED"
        await order_writer.save(order)
        # Terminal completion frees capacity before the optional follow-up chat.
        try:
            await lease_context.stop_heartbeat()
        except Exception as heartbeat_error:
            print(
                f"[ORDER RESUME HEARTBEAT STOP ERROR] "
                f"{safe_exception(heartbeat_error)}."
            )
        release_order_slot(
            order.discord_message_id,
            order.client_id,
            active_orders,
            active_clients,
        )
        try:
            await post_delivery_conversation(order, thread)
        except Exception as error:
            print(
                f"[POST-DELIVERY CONVERSATION ERROR] order_id={order.order_id}; "
                f"{safe_exception(error)}."
            )

    except OrderLeaseFinalizationPreparationFailed as error:
        print(
            f"[ORDER FINALIZATION PREPARATION FAILED] order_id={getattr(locals().get('order'), 'order_id', locals().get('order_id', 'unknown'))}; "
            f"{type(error).__name__}; terminal CAS was not attempted; no retry or contradictory notification."
        )
    except OrderLeaseFinalizationUncertain as error:
        print(
            f"[ORDER RESUME PERSISTENCE UNCERTAIN] order_id={order.order_id}; "
            f"{type(error).__name__}; no retry or contradictory notification."
        )
    except OrderLeaseOwnershipLost as error:
        print(
            f"[ORDER RESUME LEASE LOST] order_id={order.order_id}; "
            f"{type(error).__name__}; no shared cleanup attempted."
        )
    except DiscordRetryAfterUnrepresentable as error:
        mark_order_interrupted_for_discord_retry(
            order, error, "resume_deployment"
        )
        print(
            f"[ORDER RESUME DISCORD RATE LIMIT] order_id={order.order_id}; "
            "message rejected; deployment remains resumable."
        )
        if order_writer is not None:
            try:
                await order_writer.save(order)
            except OrderLeaseOwnershipLost:
                pass
    except (ProviderOperationOutcomeUnknown, ProviderOperationRecoveryRequired) as error:
        order.status = "INTERRUPTED"
        if not order.error_type:
            order.error_type = type(error).__name__
        if not order.error_stage:
            order.error_stage = "provider_recovery"
        if order_writer is not None:
            try:
                await order_writer.save(order)
            except OrderLeaseOwnershipLost:
                pass
    except Exception as error:
        order.status = (
            "INTERRUPTED"
            if order.error_stage in RECOVERABLE_DEPLOYMENT_ERROR_STAGES
            else "ERROR"
        )
        if not order.error_type:
            order.error_type = type(error).__name__
        if not order.error_stage:
            order.error_stage = "resume_deployment"
        print(
            f"[ORDER RESUME ERROR] order_id={order.order_id}; "
            f"{safe_exception(error)}."
        )
        if order_writer is not None:
            try:
                await order_writer.save(order)
            except OrderLeaseOwnershipLost:
                pass
    finally:
        try:
            if lease_context is not None:
                try:
                    await lease_context.stop_heartbeat()
                except Exception as error:
                    print(
                        f"[ORDER RESUME HEARTBEAT STOP ERROR] "
                        f"{safe_exception(error)}."
                    )
        finally:
            # Slot release must survive cancellation during heartbeat shutdown.
            release_order_slot(
                order.discord_message_id,
                order.client_id,
                active_orders,
                active_clients,
            )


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
    lease_context = None
    order_writer = None
    lease_ownership_lost = False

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
        created_order = await create_order(message)
        if created_order is None:
            return
        order, lease_context = created_order

        # The initial lease was claimed in the same transaction as INSERT.
        # The PostgreSQL lease is the cross-process authority; the in-memory
        # slot above is only a local admission limit.

        worker_task = asyncio.current_task()
        if worker_task is None:
            raise RuntimeError("order worker task is unavailable")
        lease_context.start_heartbeat(worker_task)
        order_writer = OrderLeaseWriter(lease_context)
        await order_writer.save(order)

        # Save the source-message cursor before thread creation. If Discord
        # accepts the request but its response is lost, the owner can recover
        # the exact thread and continue waiting for the first client message.
        if order.intake_state is None:
            order.intake_state = new_intake_state(message.id)
        else:
            order.intake_state = validate_intake_state(order.intake_state)
        await order_writer.save(order)

        # CREATE THREAD
        # ====================================================

        current_stage = "create_thread"
        try:
            thread = await create_or_recover_order_thread(
                bot,
                message,
                order,
                order_writer=order_writer,
                create_thread=lambda: create_order_thread_with_retry(message, order),
            )

        except OrderLeaseOwnershipLost:
            # Never send a fallback notice or mutate the order after losing
            # the database fence. The outer worker handler owns this outcome.
            raise

        except (ProviderOperationOutcomeUnknown, ProviderOperationRecoveryRequired) as error:
            # Discord may have accepted thread creation even when Grox did not
            # receive the response. Preserve the durable operation for exact
            # /resume-order reconciliation instead of making the order terminal.
            print(
                f"[THREAD RECOVERY REQUIRED] order_id={order.order_id}; "
                f"{type(error).__name__}; exact thread reconciliation is required."
            )
            order.status = "INTERRUPTED"
            order.error_type = type(error).__name__
            order.error_stage = current_stage
            await order_writer.save(order)
            return

        except ProviderOperationRejectedNoEffect as error:
            # A definitive Discord rejection is not an ambiguous remote create.
            # Record a terminal intake error; never retry the same ledger key.
            print(
                f"[THREAD CREATE REJECTED] order_id={order.order_id}; "
                f"{type(error).__name__}; no thread was created."
            )
            order.status = "ERROR"
            order.error_type = type(error).__name__
            order.error_stage = current_stage
            await order_writer.save(order)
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
            await order_writer.save(order)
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
            await order_writer.save(order)
            return

        order.thread_id = thread.id
        await order_writer.save(order)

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

        current_stage = "wait_initial_task"
        try:
            intake_lookup = await wait_for_next_client_message(
                bot,
                thread,
                expected_thread_id=thread.id,
                expected_parent_channel_id=order.source_channel_id,
                client_id=order.client_id,
                after_message_id=order.intake_state["last_message_id"],
                timeout=CLIENT_TIMEOUT,
            )
            if intake_lookup.status == "unresolved":
                raise DiscordIntakeRecoveryUnresolved(intake_lookup.reason)
            if intake_lookup.status == "timeout":
                raise asyncio.TimeoutError
            if intake_lookup.status != "found" or intake_lookup.message is None:
                raise DiscordIntakeRecoveryUnresolved("initial_client_message_not_found")
            initial_message = intake_lookup.message
        except asyncio.TimeoutError:
            await retry_discord_request(thread.send,
                "⏰ Час очікування ТЗ минув.\n\n"
                "Якщо ви все ще хочете "
                "продовжити замовлення — "
                "створіть нове замовлення."
            )

            order.status = "EXPIRED"
            await order_writer.save(order)
            return

        first_task = initial_message.content.strip()

        if not first_task:
            await retry_discord_request(thread.send,
                "❌ ТЗ не може бути порожнім."
            )
            order.status = "ERROR"
            order.error_type = "EmptyTask"
            order.error_stage = "validate_initial_task"
            await order_writer.save(order)
            return

        if len(first_task) > MAX_TASK_LENGTH:
            await retry_discord_request(thread.send,
                "❌ ТЗ занадто велике.\n"
                f"Максимум: {MAX_TASK_LENGTH} символів."
            )
            order.status = "ERROR"
            order.error_type = "InitialTaskTooLong"
            order.error_stage = "validate_initial_task"
            await order_writer.save(order)
            return

        # Persist the exact initial client message under the active lease
        # before any model call or conversational requirement discovery.
        order.intake_state, intake_result = record_client_message(
            order.intake_state,
            message_id=initial_message.id,
            content=first_task,
            max_length=MAX_TASK_LENGTH,
        )
        if intake_result != "accepted":
            raise RuntimeError("initial intake message was not newly accepted")
        await order_writer.save(order)

        # ====================================================
        # CONVERSATIONAL REQUIREMENT DISCOVERY
        # ====================================================

        current_stage = "discover_requirements"
        final_task = await discover_requirements(
            order,
            thread,
            first_task,
            order_writer=order_writer,
        )

        if not final_task:
            if order.status not in {"CANCELLED", "EXPIRED"}:
                order.status = "ERROR"
                order.error_type = "RequirementsNotCompleted"
                order.error_stage = "discover_requirements"
            await order_writer.save(order)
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
            await order_writer.save(order)
            return

        order.task = final_task
        await order_writer.save(order)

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
        await order_writer.save(order)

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
            await order_writer.save(order)
            return

        if is_software_bot_project(order.task):
            current_stage = "software_bot_build_and_deploy"
            try:
                success = await build_and_deploy_software_bot(
                    order,
                    thread,
                    order_writer=order_writer,
                )

            except OrderLeaseOwnershipLost:
                # A nested provider/token cleanup may discover that this
                # worker no longer owns the order. Never turn that into a
                # normal failure notice or a terminal write.
                raise
            except DiscordRetryAfterUnrepresentable:
                # The outer order handler persists INTERRUPTED; never convert
                # a rejected notification into a terminal build failure.
                raise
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

                order.status = (
                    "INTERRUPTED"
                    if order.error_stage in RECOVERABLE_DEPLOYMENT_ERROR_STAGES
                    else "ERROR"
                )
                order.error_type = order.error_type or type(error).__name__
                # Preserve a more precise provider stage recorded by the
                # nested deployment workflow.
                order.error_stage = order.error_stage or current_stage
                return

            if not success:
                # A deliberately unsupported platform is not a technical failure.
                # Keep the order history accurate instead of inflating ERROR counts.
                if detect_bot_platform(order.task) != "Discord":
                    order.status = "UNSUPPORTED"
                elif order.error_stage in RECOVERABLE_DEPLOYMENT_ERROR_STAGES:
                    # Missing or unfinished sandbox evidence is resumable;
                    # never terminalize an order while its exact SHA is pending.
                    order.status = "INTERRUPTED"
                    order.error_type = order.error_type or "DeploymentEvidencePending"
                else:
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
            await order_writer.save(order)
            return

        # ====================================================
        # PROJECT READY — PAYMENT TEMPORARILY DISABLED
        # ====================================================

        # Keep the order IN_PROGRESS while the completion notice intent and
        # provider result are recorded. Terminal finalization happens only
        # after Discord delivery is confirmed or reconciled.
        if order.site_url:
            await retry_discord_request(thread.send,
                f"🌐 **Готовий результат:**\n"
                f"{order.site_url}"
            )

        print(
            f"[SUCCESS] "
            f"Order #{order.order_id} "
            "deployment is ready; confirming the completion notice."
        )

        # Keep terminalization diagnostics tied to the actual provider stage.
        current_stage = "discord_completion_notice"

        async def submit_completion_notice(content: str, nonce: str):
            return await send_discord_message_once(thread, content, nonce)

        await send_order_completion_notice(
            order_writer,
            order_id=order.order_id,
            channel=thread,
            bot_user_id=bot.user.id,
            content=completed_message(order),
            send_once=submit_completion_notice,
            definitive_no_effect=discord_notification_definitive_no_effect,
        )

        order.status = "COMPLETED"
        await order_writer.save(order)

        # Terminal CAS clears the lease; stop renewal before the optional
        # post-delivery conversation, which may remain open for many hours.
        if lease_context is not None:
            await lease_context.stop_heartbeat()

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

    except OrderLeaseFinalizationPreparationFailed as error:
        print(
            f"[ORDER FINALIZATION PREPARATION FAILED] order_id={getattr(locals().get('order'), 'order_id', locals().get('order_id', 'unknown'))}; "
            f"{type(error).__name__}; terminal CAS was not attempted; no retry or contradictory notification."
        )
    except OrderLeaseFinalizationUncertain as error:
        # The terminal CAS may have committed even if its acknowledgement was
        # lost. Preserve the in-memory terminal state and do not send a false
        # technical-failure notice; the next lease reconciles Neon.
        print(
            f"[ORDER FINALIZATION UNCERTAIN] order_id={getattr(locals().get('order'), 'order_id', message.id)}; "
            f"{type(error).__name__}; no retry or contradictory notification."
        )
    except OrderLeaseOwnershipLost as error:
        lease_ownership_lost = True
        print(
            f"[ORDER LEASE LOST] order_id={getattr(locals().get('order'), 'order_id', message.id)}; "
            f"{type(error).__name__}; stale worker stopped without shared cleanup or notification."
        )
    except DiscordRetryAfterUnrepresentable as error:
        # A Discord 429 definitively rejected the message, but the supplied
        # wait cannot be represented safely. Preserve the intake/deployment
        # snapshot for the existing /resume-order gates; do not send a second
        # error notice through the same rate-limited API.
        if "order" in locals() and order is not None:
            mark_order_interrupted_for_discord_retry(order, error, current_stage)
        print(
            f"[DISCORD RETRY RECOVERY REQUIRED] order_id={getattr(locals().get('order'), 'order_id', message.id)}; "
            f"message was rejected; order retained as {getattr(locals().get('order'), 'status', 'unknown')} without another Discord send."
        )
    except (ProviderOperationOutcomeUnknown, ProviderOperationRecoveryRequired) as error:
        # Keep unresolved external side effects recoverable. The startup
        # reconciler performs read-only provider checks; it must never convert
        # a negative lookup into a second create request.
        if "order" in locals() and order is not None:
            order.status = "INTERRUPTED"
            if not getattr(order, "error_type", None):
                setattr(order, "error_type", type(error).__name__)
            if not getattr(order, "error_stage", None):
                setattr(order, "error_stage", current_stage)
        print(
            f"[PROVIDER RECOVERY REQUIRED] order_id={getattr(locals().get('order'), 'order_id', message.id)}; "
            f"{type(error).__name__}; order retained as INTERRUPTED for read-only reconciliation."
        )
    except ProviderOperationRejectedNoEffect as error:
        # A definitive provider rejection cannot be resumed with the same
        # durable operation key. Terminalize instead of preserving an
        # INTERRUPTED intake cursor whose ledger operation is unretryable.
        if "order" in locals() and order is not None and order_writer is not None:
            order.status = "ERROR"
            order.error_type = order.error_type or type(error).__name__
            order.error_stage = order.error_stage or current_stage
        print(
            f"[PROVIDER REJECTED NO EFFECT] order_id={getattr(locals().get('order'), 'order_id', message.id)}; "
            f"{type(error).__name__}; order marked ERROR without retry."
        )
    except Exception as error:
        # Do not leave a failed order marked WAITING_TZ or IN_PROGRESS.
        # Completed/expired/unsupported orders keep their terminal status.
        if "order" in locals() and order.status not in {
            "COMPLETED", "ERROR", "EXPIRED", "CANCELLED", "QA_FAILED",
            "UNSUPPORTED", "INTERRUPTED",
        }:
            intake_state = getattr(order, "intake_state", None)
            intake_phase = (
                intake_state.get("phase")
                if isinstance(intake_state, dict)
                else None
            )
            if (
                current_stage == "discover_requirements"
                and intake_phase in {"PROCESSING", "QUESTION_PENDING", "AWAITING_ANSWER"}
            ):
                # A failed clarification pass has an exact durable cursor and
                # pending-question identity. Preserve it for a fenced intake
                # recovery worker instead of terminalizing it as ERROR.
                order.status = "INTERRUPTED"
            else:
                order.status = "ERROR"
        if "order" in locals() and order.status in {"ERROR", "INTERRUPTED"}:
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

        try:
            await retry_discord_request(message.channel.send,
                f"{message.author.mention}, "
                f"під час обробки замовлення сталася технічна помилка.\n"
                f"Безпечна причина: `{safe_error}`"
            )

        except Exception:
            pass

    finally:
        try:
            try:
                if "order" in locals() and order is not None:
                    current_task = asyncio.current_task()
                    if (
                        current_task is not None
                        and current_task.cancelling()
                        and order.status not in {
                            "COMPLETED", "ERROR", "EXPIRED", "CANCELLED",
                            "QA_FAILED", "UNSUPPORTED", "INTERRUPTED",
                        }
                    ):
                        order.status = "INTERRUPTED"
                    if (
                        order_writer is not None
                        and not getattr(order_writer, "finalization_attempted", False)
                        and not lease_ownership_lost
                        and not (lease_context is not None and lease_context.lost)
                    ):
                        try:
                            await order_writer.save(order)
                        except Exception as persist_error:
                            print(
                                f"[DATABASE ERROR] Could not persist order "
                                f"#{order.order_id}: {type(persist_error).__name__}; details omitted."
                            )
            finally:
                # Heartbeat cleanup must still run when final persistence is
                # cancelled; the outer finally below separately releases capacity.
                if lease_context is not None:
                    try:
                        await lease_context.stop_heartbeat()
                    except Exception as heartbeat_error:
                        print(
                            f"[ORDER LEASE] Heartbeat cleanup failed for order "
                            f"#{order.order_id if 'order' in locals() else message.id}: "
                            f"{type(heartbeat_error).__name__}; details omitted."
                        )
        finally:
            try:
                release_active_client_slot()
            finally:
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
            synced_commands = await sync_application_commands_with_retry(bot.tree.sync)
            synced_count = validate_application_command_sync(
                bot.tree.get_commands(),
                synced_commands,
                tree=bot.tree,
            )
            print(f"[DISCORD] Synced {synced_count} application commands.")
            application_commands_synced = True
        except asyncio.CancelledError:
            raise
        except Exception as error:
            print(f"[DISCORD] Application command sync failed: {type(error).__name__}")
    discord_ready = application_commands_synced
    if discord_ready:
        schedule_recovered_order_verification()
    print(
        "========================================"
    )

    if discord_ready:
        print(f"🤖 Grox ONLINE: {bot.user}")
    else:
        print(
            f"🤖 Grox connected but NOT READY: {bot.user}; "
            "application commands are not synchronized."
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
    global discord_ready, application_commands_synced
    # A resumed session does not emit on_ready again. If the earlier command
    # sync failed, retry here so readiness can recover without a process restart.
    discord_ready = False
    if not application_commands_synced:
        try:
            synced_commands = await sync_application_commands_with_retry(bot.tree.sync)
            synced_count = validate_application_command_sync(
                bot.tree.get_commands(),
                synced_commands,
                tree=bot.tree,
            )
            print(f"[DISCORD] Synced {synced_count} application commands after resume.")
            application_commands_synced = True
        except asyncio.CancelledError:
            raise
        except Exception as error:
            print(f"[DISCORD] Application command sync after resume failed: {type(error).__name__}")
    discord_ready = application_commands_synced
    if discord_ready:
        print("[DISCORD] Gateway session resumed; application commands are synchronized.")
        schedule_recovered_order_verification()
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

    # process_commands() yields to Discord command handlers. Shutdown may
    # have started while this message was suspended; do not admit an order
    # after the shutdown barrier has closed.
    if shutdown_requested:
        return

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

    # Maintenance blocks only new order admission. Commands were processed
    # above, so owner diagnostics and operator controls remain available.
    # Invalid configuration fails closed inside the pure parser.
    if maintenance_mode_blocks_orders(os.getenv("GROX_MAINTENANCE_MODE")):
        try:
            await retry_discord_request(
                message.reply,
                "Grox тимчасово не приймає нові замовлення через технічне "
                "обслуговування. Спробуй пізніше."
            )
        except Exception as error:
            print(
                "[MAINTENANCE] Could not send admission notice: "
                f"{type(error).__name__}"
            )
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
    try:
        await runner.setup()
        site = web.TCPSite(runner, "0.0.0.0", PORT)
        await site.start()
    except BaseException:
        try:
            await runner.cleanup()
        except Exception as cleanup_error:
            print(
                f"[HEALTH] Partial-start cleanup failed "
                f"({type(cleanup_error).__name__}); preserving startup error."
            )
        raise

    print(f"[HEALTH] Server listening on 0.0.0.0:{PORT}")
    print("[HEALTH] Liveness: / and /healthz; readiness: /readyz")
    return runner


def discord_retry_delay(error, attempt: int) -> tuple[int, str]:
    """Use cautious delays; Cloudflare 1015 needs a long pause."""
    response = getattr(error, "response", None)
    headers = getattr(response, "headers", {}) or {}
    retry_after = headers.get("Retry-After") or headers.get("retry-after")

    try:
        header_seconds = Decimal(str(retry_after)) if retry_after else Decimal(0)
    except (InvalidOperation, TypeError, ValueError, OverflowError):
        header_seconds = None

    if header_seconds is not None and header_seconds.is_finite():
        # Decimal avoids rounding large integer Retry-After headers down.
        # Negative values are invalid and must not be converted to huge ints.
        if header_seconds <= 0:
            header_delay = 0
        else:
            # Refuse automatic retry for pathological exponents rather than
            # silently shortening a server-mandated delay.
            if header_seconds.adjusted() > 1000:
                raise ValueError(
                    "Discord Retry-After exceeds the supported finite range; refusing an early retry."
                )
            header_delay = math.ceil(header_seconds)
    else:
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
    global discord_ready, shutdown_requested

    print("🚀 Starting Grox...")
    health_runner = await start_health_server()
    attempt = 0
    shutdown_event = asyncio.Event()
    bot_close_task = None
    try:
        # Render sends SIGTERM during deploys. Interrupt retry waits so the
        # finally block can cancel background tasks and close resources.
        try:
            def request_shutdown():
                nonlocal bot_close_task
                global shutdown_requested
                shutdown_requested = True
                shutdown_event.set()
                if bot_close_task is None or bot_close_task.done():
                    bot_close_task = asyncio.create_task(bot.close())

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
                # An extreme positive Retry-After is intentionally not
                # shortened. Keep the supervisor alive but paused until an
                # operator requests shutdown/restart; do not let the parser's
                # fail-closed ValueError escape main() and terminate Grox.
                try:
                    delay, reason = discord_retry_delay(error, attempt)
                except ValueError:
                    print(
                        "[DISCORD] Retry-After перевищує безпечний діапазон. "
                        "Автоматичне перепідключення призупинено до ручного "
                        "перезапуску або сигналу завершення."
                    )
                    await wait_for_shutdown_request(shutdown_event)
                    break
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
        shutdown_requested = True
        discord_ready = False
        await cleanup_runtime_resources(bot_close_task, health_runner)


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