"""REST API server implementation for RoboToald."""

import asyncio
import base64
import json
import logging
import math
import random
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Union
import threading
import unicodedata
from zoneinfo import ZoneInfo

from cryptography.hazmat.decrepit.ciphers.algorithms import TripleDES
from cryptography.hazmat.primitives.ciphers import Cipher, modes

import disnake
from disnake.ext import commands
from fastapi import FastAPI, HTTPException, status, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel
import uvicorn

from roboToald import asyncio_default_executor
from roboToald import config
from roboToald.db.models import sso as sso_model
from roboToald.db import base
from roboToald.api.websocket import manager as ws_manager, ClientConnection
from roboToald.inventory_parser import MAX_INVENTORY_TEXT_BYTES, parse_inventory_text
from roboToald.spellbook_parser import MAX_SPELLBOOK_TEXT_BYTES, parse_spellbook_text

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

TOD_DEDUP_SECONDS = 60
EQ_LOG_MAX_SKEW_SECONDS = 60
SECONDS_PER_HOUR = 3600
EQ_LOG_MAX_CALENDAR_SKEW_SECONDS = 24 * SECONDS_PER_HOUR
EQ_LOG_TIME_FMT = "%a %b %d %H:%M:%S %Y"
# US Eastern for ``!tod`` display (observes DST; colloquially "EST" for guild-facing times).
EST = ZoneInfo("America/New_York")
_tod_recent: dict[tuple[int, str, str], float] = {}

# The largest legitimate message is update_inventory: up to 512 KiB of export
# text, which JSON can grow to twice that (tabs and newlines are escaped as two
# bytes each), plus the envelope. Larger frames are refused before parsing.
WS_MAX_MESSAGE_BYTES = 2 * MAX_INVENTORY_TEXT_BYTES + 64 * 1024
# The proxy sends at most one faction_hits message per character per log second
# (split at 50 hits), so a legitimate client stays under one message per second.
FACTION_HITS_MAX_PER_MESSAGE = 50
FACTION_HITS_RATE_MAX_MESSAGES = 60
FACTION_HITS_RATE_WINDOW_SECONDS = 60
FACTION_EVENT_PRUNE_INTERVAL_SECONDS = 24 * SECONDS_PER_HOUR
_faction_last_prune: float | None = None


def _tod_dedup(guild_id: int, event_type: str, mob: str) -> bool:
    """Return True if this event should be suppressed (duplicate). Cleans stale entries."""
    now = time.time()
    key = (guild_id, event_type, mob.lower())
    stale = [k for k, t in _tod_recent.items() if now - t > TOD_DEDUP_SECONDS]
    for k in stale:
        del _tod_recent[k]
    if now - _tod_recent.get(key, 0) < TOD_DEDUP_SECONDS:
        return True
    _tod_recent[key] = now
    return False


def _parse_eq_log_time(eq_log_time: str) -> datetime | None:
    """Parse the EQ log ``time`` group (e.g. ``Fri Mar 06 11:13:03 2026``)."""
    try:
        return datetime.strptime(eq_log_time.strip(), EQ_LOG_TIME_FMT)
    except ValueError:
        return None


def _combine_est_now_with_log_minute_second(now_est: datetime, parsed_log: datetime) -> datetime:
    """Return *now_est* with minute and second taken from *parsed_log* (naive EQ log time).

    *now_est* must be timezone-aware in ``America/New_York``. Hour, month, and day from
    *parsed_log* are ignored (same semantics as ``!tod`` / FTE Discord timestamps; skew
    checks validate only minute + second vs the API clock).
    """
    return now_est.replace(minute=parsed_log.minute, second=parsed_log.second, microsecond=0)


def _est_now_with_log_minute_second(parsed_log: datetime) -> datetime:
    """US Eastern ``now`` with minute/second from EQ log; shared by ``!tod`` and FTE ``<t:…>``."""
    return _combine_est_now_with_log_minute_second(datetime.now(EST), parsed_log)


def _format_tod_for_discord(parsed_log: datetime) -> str:
    """``M/D HH:MM:SS`` for ``!tod``: month/day/hour from **now** in US Eastern; minute/second from EQ log."""
    combined = _est_now_with_log_minute_second(parsed_log)
    return f"{combined.month}/{combined.day} {combined.strftime('%H:%M:%S')}"


def _verify_eq_log_time_skew(eq_log_time: str, event: str, guild_id: int) -> datetime | None:
    """Parse EQ log time and verify against server time.

    Client timezone is unknown. If the absolute difference between parsed log time
    and server ``now`` is **more than 24 hours**, reject.

    If **within 24 hours**, ignore hour (and date) and compare only **minute and
    second** using the shortest distance on a 60-minute circle (handles hour
    boundaries). That distance must be **<=** ``EQ_LOG_MAX_SKEW_SECONDS``.
    """
    parsed = _parse_eq_log_time(eq_log_time)
    if parsed is None:
        server_now = datetime.now()
        server_str = server_now.strftime(EQ_LOG_TIME_FMT)
        logger.warning(
            "%s rejected: unparseable eq_log_time=%r server_time=%s guild_id=%s",
            event,
            eq_log_time,
            server_str,
            guild_id,
        )
        return None
    server_now = datetime.now()
    full_diff_sec = abs((server_now - parsed).total_seconds())
    parsed_str = parsed.strftime(EQ_LOG_TIME_FMT)
    server_str = server_now.strftime(EQ_LOG_TIME_FMT)

    if full_diff_sec > EQ_LOG_MAX_CALENDAR_SKEW_SECONDS:
        logger.warning(
            "%s rejected: log time >24h from server (full_diff=%.0fs max=%ds) eq_log_time=%r parsed_log_time=%s server_time=%s guild_id=%s",
            event,
            full_diff_sec,
            EQ_LOG_MAX_CALENDAR_SKEW_SECONDS,
            eq_log_time,
            parsed_str,
            server_str,
            guild_id,
        )
        return None

    a = parsed.minute * 60 + parsed.second
    b = server_now.minute * 60 + server_now.second
    linear = abs(a - b)
    ms_skew = min(linear, SECONDS_PER_HOUR - linear)
    if ms_skew > EQ_LOG_MAX_SKEW_SECONDS:
        logger.warning(
            "%s rejected: min/sec skew %.0fs (max %ds) eq_log_time=%r parsed_log_time=%s server_time=%s full_diff=%.0fs guild_id=%s — check PC/server timezone or clock",
            event,
            ms_skew,
            EQ_LOG_MAX_SKEW_SECONDS,
            eq_log_time,
            parsed_str,
            server_str,
            full_diff_sec,
            guild_id,
        )
        return None
    return parsed


def _send_to_tod_channel(guild_id: int, text: str):
    """Post a message to the guild's TOD channel via Discord (thread-safe)."""
    tod_ch_id = config.get_tod_channel_id(guild_id)
    if not tod_ch_id:
        return
    discord_client = ws_manager._discord_client
    if not discord_client:
        return
    guild = discord_client.get_guild(guild_id)
    channel = guild.get_channel(tod_ch_id) if guild else None
    if not channel:
        return
    # The text carries client-reported names; never let it ping anyone.
    asyncio.run_coroutine_threadsafe(
        channel.send(text, allowed_mentions=disnake.AllowedMentions.none()), discord_client.loop
    )


LOG_NAME_MAX_LEN = 64


def _clean_log_name(raw) -> str:
    """A mob, player or character name from a relayed log line, made safe to post.

    Drops control and invisible formatting characters and collapses whitespace,
    so a name cannot add lines to the message. Returns ``""`` (reject) for
    non-strings and names longer than ``LOG_NAME_MAX_LEN``.
    """
    if not isinstance(raw, str):
        return ""
    visible = "".join(
        " " if ch.isspace() else ch for ch in raw if ch.isspace() or not unicodedata.category(ch).startswith("C")
    )
    name = " ".join(visible.split())
    return name if len(name) <= LOG_NAME_MAX_LEN else ""


def _schedule_auto_attendance(guild_id: int, mob_name: str) -> None:
    """Schedule an auto-attendance proposal on the Discord event loop (thread-safe)."""
    discord_client = ws_manager._discord_client
    if not discord_client:
        return
    from roboToald.raid.auto_attendance import propose_online_players

    asyncio.run_coroutine_threadsafe(
        propose_online_players(guild_id, mob_name, discord_client),
        discord_client.loop,
    )


class _SuppressBareWsLifecycle(logging.Filter):
    """Drop uvicorn's generic 'connection open'/'connection closed' messages.

    Our application-level WebSocket logs include guild, user, and IP context,
    making these redundant.
    """

    _suppressed = frozenset({"connection open", "connection closed"})

    def filter(self, record):
        return record.getMessage() not in self._suppressed


logging.getLogger("uvicorn.error").addFilter(_SuppressBareWsLifecycle())


class _SuppressAdminPartials(logging.Filter):
    """Drop access-log lines for dashboard HTMX polling requests."""

    def filter(self, record):
        msg = record.getMessage()
        return "/admin/partials/" not in msg and "/admin/manage/partials/" not in msg


logging.getLogger("uvicorn.access").addFilter(_SuppressAdminPartials())

# Create FastAPI app
app = FastAPI(title="RoboToald API", description="API for RoboToald SSO services")

# Mount the admin dashboard router
from roboToald.api.dashboard import router as dashboard_router  # noqa: E402
from roboToald.api.dashboard_manage import router as dashboard_manage_router  # noqa: E402

app.include_router(dashboard_router)
app.include_router(dashboard_manage_router)

FAVICON_PATH = Path(__file__).with_name("static") / "favicon.svg"


@app.get("/favicon.ico", include_in_schema=False)
async def favicon():
    headers = {"Cache-Control": "public, max-age=86400"}
    if not FAVICON_PATH.is_file():
        return Response(status_code=204, headers=headers)
    return FileResponse(
        FAVICON_PATH,
        media_type="image/svg+xml",
        headers=headers,
    )


# Expose a function to run the API server in a thread with injected discord_client


@app.on_event("startup")
async def _on_startup():
    loop = asyncio.get_running_loop()
    asyncio_default_executor.install_enlarged_default_executor(loop, thread_name_prefix="api-asyncio")
    ws_manager.set_event_loop(loop)
    uvicorn_logger = logging.getLogger("uvicorn.error")
    for name in ("roboToald", "roboToald.api"):
        lg = logging.getLogger(name)
        lg.handlers = uvicorn_logger.handlers
        lg.setLevel(uvicorn_logger.level)

    from roboToald.api import health_monitor

    health_monitor.start(ws_manager)


def run_api_server(discord_client, certfile, keyfile, host, port):
    """
    Start the API server in a background thread, injecting the Discord client.
    If certfile and keyfile are provided, the server will run with TLS.
    Otherwise, it will run without TLS (HTTP).
    """
    app.state.discord_client = discord_client
    ws_manager.set_discord_client(discord_client)

    # Check if both certfile and keyfile are provided
    use_ssl = certfile and keyfile

    def _run():
        log_config = uvicorn.config.LOGGING_CONFIG
        ts_fmt = "%(asctime)s %(levelprefix)s %(message)s"
        log_config["formatters"]["default"]["fmt"] = ts_fmt
        log_config["formatters"]["access"]["fmt"] = (
            '%(asctime)s %(levelprefix)s %(client_addr)s - "%(request_line)s" %(status_code)s'
        )
        uvicorn_params = {
            "app": "roboToald.api.server:app",
            "host": host,
            "port": port,
            "log_level": "info",
            "log_config": log_config,
            "proxy_headers": True,
            "forwarded_allow_ips": config.FORWARDED_ALLOW_IPS,
            "ws_max_size": WS_MAX_MESSAGE_BYTES,
        }

        # Add SSL parameters if certificates are provided
        if use_ssl:
            logger.info(f"Starting API server with TLS on {host}:{port}")
            uvicorn_params["ssl_certfile"] = certfile
            uvicorn_params["ssl_keyfile"] = keyfile
        else:
            logger.warning(f"Starting API server WITHOUT TLS on {host}:{port} - THIS IS POSSIBLY INSECURE")

        # Run the server with the appropriate configuration
        uvicorn.run(**uvicorn_params)

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()

    # Log the server start with appropriate protocol
    protocol = "https" if use_ssl else "http"
    logger.info(f"API server started in thread at {protocol}://{host}:{port}")
    return thread


# Define request and response models
class AuthRequest(BaseModel):
    """Request model for SSO authentication."""

    username: str
    password: str
    client_settings: dict | None = None


class SSOResponse(BaseModel):
    """Response model for successful SSO authentication."""

    real_user: str
    real_pass: str


class ErrorResponse(BaseModel):
    """Response model for error cases."""

    detail: str


@app.get("/")
async def root(request: Request):
    """Root endpoint for API health check."""
    discord_client = request.app.state.discord_client if hasattr(request.app.state, "discord_client") else None
    if discord_client is None:
        return {"status": "warning", "service": "RoboToald API", "message": "Discord client not initialized"}
    return {"status": "ok", "service": "RoboToald API", "message": "API server is running"}


# ---------------------------------------------------------------------------
# DES-CBC credential encryption (EQ protocol: all-zero 8-byte key/IV)
# ---------------------------------------------------------------------------
_DES_KEY = b"\x00" * 8
_DES_IV = b"\x00" * 8


def _des_encrypt_credentials(username: str, password: str) -> bytes:
    """Encrypt ``user\\0pass\\0`` with DES-CBC, matching the EQ login format."""
    plaintext = username.encode() + b"\x00" + password.encode() + b"\x00"
    padded_len = ((len(plaintext) + 7) // 8) * 8
    padded = plaintext.ljust(padded_len, b"\x00")
    cipher = Cipher(TripleDES(_DES_KEY), modes.CBC(_DES_IV))
    encryptor = cipher.encryptor()
    return encryptor.update(padded) + encryptor.finalize()


@dataclass
class LoginAuthResult:
    """Result of a login authentication attempt."""

    success: bool
    real_user: str | None = None
    real_pass: str | None = None
    error_detail: str | None = None
    error_status: int = 401
    notes: dict | None = None


def _is_sso_enabled_for_guild(guild_id: int) -> bool:
    """True when SSO login is enabled for this guild (``enable_sso`` in ``batphone.ini``)."""
    return bool(config.GUILD_SETTINGS.get(guild_id, {}).get("enable_sso"))


def _perform_login_auth(
    username: str,
    guild_id: int,
    discord_user_id: int,
    client_ip: str,
    client_ver: str | None,
    discord_client=None,
    *,
    auth_source: str,
) -> LoginAuthResult:
    """Core login authentication shared by HTTP /auth and WebSocket login_auth.

    Resolves the account by username, checks RBAC, writes the audit log,
    and returns credentials on success.  Callers handle access-key validation,
    rate limiting, revocation, and client version/settings enforcement.

    *auth_source* is ``"http"`` or ``"websocket"`` for server logs.
    """
    if not _is_sso_enabled_for_guild(guild_id):
        sso_model.create_audit_log(
            username=username,
            ip_address=client_ip,
            success=False,
            discord_user_id=discord_user_id,
            account_id=None,
            guild_id=guild_id,
            details="SSO disabled",
            client_version=client_ver,
        )
        return LoginAuthResult(
            success=False,
            error_detail="Authentication failed",
            error_status=401,
        )

    try:
        account = sso_model.find_account_by_username(username, guild_id, inactive_only=True)
    except sso_model.SSOTagTemporarilyEmptyError:
        return LoginAuthResult(
            success=False,
            error_detail="Tag is empty (possibly temporarily, due to inactivity requirements)",
            error_status=410,
        )

    if not account:
        return LoginAuthResult(
            success=False,
            error_detail="Character not found",
            error_status=400,
        )

    # Check if the discord user has access to this account
    if not user_has_access_to_accounts(discord_client, discord_user_id, guild_id, [account.id]):
        # Log with specific reason but return generic error
        sso_model.create_audit_log(
            username=account.real_user,
            ip_address=client_ip,
            success=False,
            discord_user_id=discord_user_id,
            account_id=account.id,
            guild_id=guild_id,
            details="Access denied",
            client_version=client_ver,
        )
        return LoginAuthResult(
            success=False,
            error_detail="Authentication failed",
            error_status=401,
        )

    # Authentication successful - build audit detail
    login_name = _resolve_display_name(discord_client, guild_id, discord_user_id)
    input_name = username.lower()
    real_username = account.real_user
    if input_name == real_username:
        auth_detail = "Authentication successful (account name)"
    elif any(c.name.lower() == input_name for c in account.characters):
        auth_detail = f"Authentication successful via character {username}"
    elif any(a.alias.lower() == input_name for a in account.aliases):
        auth_detail = f"Authentication successful via alias {username}"
    else:
        auth_detail = f"Authentication successful via tag {username}"

    sso_model.update_last_login_and_log(
        account_id=account.id,
        login_by=login_name,
        username=real_username,
        ip_address=client_ip,
        discord_user_id=discord_user_id,
        guild_id=guild_id,
        details=auth_detail,
        client_version=client_ver,
    )
    ws_manager.notify_guild(guild_id, immediate=True)

    guild_label = _guild_label_for_log(discord_client, guild_id)
    user_label = _user_label_for_log(discord_client, guild_id, discord_user_id)
    session_ctx = _session_context_log(guild_label, user_label, client_ver or "unknown", client_ip)
    logger.info(
        "SSO login [%s] | %s | eq_account=%r | requested_as=%r | %s",
        auth_source,
        session_ctx,
        real_username,
        username,
        auth_detail,
    )

    return LoginAuthResult(
        success=True,
        real_user=account.real_user,
        real_pass=account.real_pass,
        notes=sso_model.login_notes_for_account(account),
    )


@app.post("/list_accounts", include_in_schema=False)
@app.post("/heartbeat", include_in_schema=False)
@app.post("/update_location", include_in_schema=False)
async def deprecated_http_endpoint(request: Request):
    """Catch old HTTP-only clients still hitting removed endpoints."""
    client_ip = _get_client_ip(request)
    client_ver = request.headers.get("X-Client-Version", "unknown")
    path = request.url.path
    try:
        body = await request.json()
        raw_key = body.get("access_key", "")
    except Exception:
        raw_key = ""
    if raw_key:
        key = sso_model.get_access_key_by_key(raw_key)
        if key:
            discord_client = request.app.state.discord_client if hasattr(request.app.state, "discord_client") else None
            guild_label = _guild_label_for_log(discord_client, key.guild_id)
            user_label = _user_label_for_log(discord_client, key.guild_id, key.discord_user_id)
            ctx = _session_context_log(guild_label, user_label, client_ver, client_ip)
            logger.warning("DEPRECATED endpoint hit | path=%s | %s", path, ctx)
        else:
            logger.warning(
                "DEPRECATED endpoint hit (invalid key) | path=%s | ip=%s | v=%s", path, client_ip, client_ver
            )
    else:
        logger.warning("DEPRECATED endpoint hit (no key) | path=%s | ip=%s | v=%s", path, client_ip, client_ver)
    return JSONResponse(status_code=404, content={"detail": "Not found"})


@app.post(
    "/auth",
    response_model=Union[SSOResponse, ErrorResponse],
    status_code=status.HTTP_200_OK,
    responses={
        400: {"model": ErrorResponse, "description": "Character not found"},
        401: {"model": ErrorResponse, "description": "Authentication failed"},
        410: {"model": ErrorResponse, "description": "Tag temporarily empty"},
        422: {"model": ErrorResponse, "description": "Client settings rejected"},
        # 429: {"model": ErrorResponse, "description": "Too many failed attempts"}
    },
)
async def authenticate(auth_data: AuthRequest, request: Request):
    """
    Authenticate a user based on username and password.

    The authentication process:
    1. Check if the client IP is rate limited
    2. Check the provided password is a valid access key, otherwise return access denied
    3. Find an account associated with the provided username, otherwise return access denied
    4. Check if the user has access to the requested account, otherwise return access denied
    5. Return the real credentials if authorized

    Note: For security reasons, all authentication failures return the same error code
    to avoid leaking information about what accounts exist in the system.

    Rate limiting:
    - IP addresses with more than some number of failed attempts in a rolling time period will be blocked

    Account resolution and RBAC are delegated to ``_perform_login_auth``.
    """
    client_ip = _get_client_ip(request)
    client_ver = request.headers.get("X-Client-Version")

    # Check if the IP is rate limited
    if sso_model.is_ip_rate_limited(client_ip, config.RATE_LIMIT_MAX_ATTEMPTS, config.RATE_LIMIT_WINDOW_MINUTES):
        logger.warning(f"Rate limit exceeded for IP: {client_ip}")
        raise_auth_failed()

    # Find the discord_user_id associated with the provided password
    access_key = sso_model.get_access_key_by_key(auth_data.password)
    if not access_key:
        # Log failed authentication attempt
        details = "Invalid access key"
        logger.warning(f"Authentication failed: {details} [account: {auth_data.username}]")
        # Create audit log entry before raising exception
        sso_model.create_audit_log(
            username=auth_data.username,
            ip_address=client_ip,
            success=False,
            discord_user_id=None,
            account_id=None,
            guild_id=None,
            details=details,
            client_version=client_ver,
        )
        raise_auth_failed()

    discord_user_id = access_key.discord_user_id
    guild_id = access_key.guild_id

    if not _is_sso_enabled_for_guild(guild_id):
        logger.warning(f"Authentication failed: SSO disabled for guild {guild_id}")
        sso_model.create_audit_log(
            username=auth_data.username,
            ip_address=client_ip,
            success=False,
            discord_user_id=discord_user_id,
            account_id=None,
            guild_id=guild_id,
            details="SSO disabled",
            client_version=client_ver,
        )
        raise_auth_failed()

    if sso_model.is_user_access_revoked(guild_id, discord_user_id):
        logger.warning(f"Authentication failed: Access revoked for user {discord_user_id}")
        sso_model.create_audit_log(
            username=auth_data.username,
            ip_address=client_ip,
            success=False,
            discord_user_id=discord_user_id,
            account_id=None,
            guild_id=guild_id,
            details="Access revoked",
            client_version=client_ver,
        )
        raise_auth_failed()

    discord_client = request.app.state.discord_client if hasattr(request.app.state, "discord_client") else None

    guild_settings = config.GUILD_SETTINGS.get(guild_id, {})
    min_ver = guild_settings.get("min_client_version")
    if min_ver:
        client_ver = request.headers.get("X-Client-Version", "0.0.0")
        if _parse_version(client_ver) < _parse_version(min_ver):
            update_msg = guild_settings.get("client_update_message") or (
                f"Client update required (minimum version: {min_ver})"
            )
            logger.info(
                "Rejecting /auth: client %s below minimum %s [account: %s, guild: %s]",
                client_ver,
                min_ver,
                auth_data.username,
                guild_id,
            )
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=update_msg,
            )

    user_role_ids = _get_user_role_ids(discord_client, guild_id, discord_user_id)
    settings_error = _validate_client_settings(auth_data.client_settings, guild_id, user_role_ids=user_role_ids)
    if settings_error:
        login_name = _resolve_display_name(discord_client, guild_id, discord_user_id)
        logger.info(
            "Rejecting /auth due to client settings: %s [account: %s, guild: %s, user: %s (%s)]",
            settings_error,
            auth_data.username,
            guild_id,
            discord_user_id,
            login_name or "unknown",
        )
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=settings_error,
        )

    result = _perform_login_auth(
        username=auth_data.username,
        guild_id=guild_id,
        discord_user_id=discord_user_id,
        client_ip=client_ip,
        client_ver=client_ver,
        discord_client=discord_client,
        auth_source="http",
    )

    if not result.success:
        if result.error_status == 410:
            raise_tag_temporarily_empty()
        elif result.error_status == 400:
            raise_invalid_character()
        else:
            raise_auth_failed()

    return SSOResponse(real_user=result.real_user, real_pass=result.real_pass)


def _get_client_ip(request: Request) -> str:
    """Extract the real client IP, respecting X-Forwarded-For from trusted proxies."""
    forwarded_for = request.headers.get("x-forwarded-for")
    if forwarded_for:
        return forwarded_for.split(",")[0].strip()
    return request.client.host


WS_PING_INTERVAL = 30


@app.websocket("/ws/accounts")
async def websocket_accounts(websocket: WebSocket):
    """WebSocket endpoint for real-time account data streaming.

    Protocol:
        1. Client sends: {"type": "auth", "access_key": "..."}
        2. Server validates and sends full_state
        3. Server pushes delta messages on changes
        4. Client may send heartbeat / update_location messages
    """
    await websocket.accept()

    # --- Phase 1: authenticate ---
    try:
        raw = await asyncio.wait_for(websocket.receive_text(), timeout=15)
        msg = json.loads(raw)
    except (asyncio.TimeoutError, json.JSONDecodeError, WebSocketDisconnect):
        await _ws_close(websocket, 4001, "Auth timeout or bad payload")
        return

    if msg.get("type") != "auth" or not msg.get("access_key"):
        await _ws_close(websocket, 4002, "Expected auth message")
        return

    client_host = websocket.client.host if websocket.client else "unknown"
    ws_client_ver = msg.get("client_version")

    def _auth_lookup():
        if sso_model.is_ip_rate_limited(client_host, config.RATE_LIMIT_MAX_ATTEMPTS, config.RATE_LIMIT_WINDOW_MINUTES):
            return "rate_limited", None
        key = sso_model.get_access_key_by_key(msg["access_key"])
        if not key:
            sso_model.create_audit_log(
                username="ws_auth",
                ip_address=client_host,
                success=False,
                discord_user_id=None,
                account_id=None,
                guild_id=None,
                details="Invalid access key (WebSocket)",
                client_version=ws_client_ver,
            )
            return "invalid_key", None
        return None, key

    auth_error, access_key = await asyncio.to_thread(_auth_lookup)
    if auth_error == "rate_limited":
        logger.warning("WebSocket rejected: rate limit exceeded for IP %s", client_host)
        await _ws_close(websocket, 4003, "Invalid access key")
        return
    if auth_error == "invalid_key":
        logger.warning("WebSocket auth failed: invalid access key from %s", client_host)
        await _ws_close(websocket, 4003, "Invalid access key")
        return

    guild_id = access_key.guild_id
    discord_user_id = access_key.discord_user_id

    # --- Wait for Discord cache to be ready ---
    discord_client = app.state.discord_client if hasattr(app.state, "discord_client") else None
    if discord_client and not discord_client.is_ready():
        ws_label_early = f"guild_id={guild_id} | user_id={discord_user_id} | ip={client_host}"
        logger.info("WebSocket waiting for Discord to be ready | %s", ws_label_early)
        for _ in range(30):
            await asyncio.sleep(1)
            if discord_client.is_ready():
                break
        else:
            await _ws_close(websocket, 4004, "Server still initializing, try again shortly")
            return

    # --- Resolve friendly guild/user names for logging ---
    guild_label = _guild_label_for_log(discord_client, guild_id)
    user_label = _user_label_for_log(discord_client, guild_id, discord_user_id)
    client_ver = msg.get("client_version", "unknown")
    session_ctx = _session_context_log(guild_label, user_label, client_ver, client_host)

    # --- Check revocation ---
    if await asyncio.to_thread(sso_model.is_user_access_revoked, guild_id, discord_user_id):
        logger.warning("WebSocket rejected: access revoked | %s", session_ctx)
        await _ws_close(websocket, 4003, "Access revoked")
        return

    # --- Check SSO enabled for guild ---
    if not _is_sso_enabled_for_guild(guild_id):
        logger.warning("WebSocket rejected: SSO disabled | %s", session_ctx)
        await asyncio.to_thread(
            sso_model.create_audit_log,
            username="ws_auth",
            ip_address=client_host,
            success=False,
            discord_user_id=discord_user_id,
            account_id=None,
            guild_id=guild_id,
            details="SSO disabled (WebSocket)",
            client_version=ws_client_ver,
        )
        await _ws_close(websocket, 4003, "Authentication failed")
        return

    # --- Check client version against guild minimum ---
    guild_settings = config.GUILD_SETTINGS.get(guild_id, {})
    min_ver = guild_settings.get("min_client_version")
    if min_ver:
        client_ver = msg.get("client_version", "0.0.0")
        if _parse_version(client_ver) < _parse_version(min_ver):
            update_msg = guild_settings.get("client_update_message") or (
                f"Client update required (minimum version: {min_ver})"
            )
            logger.info("Rejecting outdated client %s (minimum %s) | %s", client_ver, min_ver, session_ctx)
            await _ws_close(websocket, 4010, update_msg)
            return

    # --- Check client settings against guild requirements ---
    user_role_ids = _get_user_role_ids(discord_client, guild_id, discord_user_id)
    settings_error = _validate_client_settings(msg.get("client_settings"), guild_id, user_role_ids=user_role_ids)
    if settings_error:
        logger.info("Rejecting client due to settings | %s | %s", settings_error, session_ctx)
        await _ws_close(websocket, 4011, settings_error)
        return

    # --- Phase 2: send full state ---
    account_tree = await ws_manager.build_full_state(guild_id, discord_user_id)
    dynamic_tag_zones, dynamic_tag_classes = await asyncio.to_thread(sso_model.get_dynamic_tags)

    conn = ClientConnection(
        websocket=websocket,
        guild_id=guild_id,
        discord_user_id=discord_user_id,
        last_sent_state=account_tree,
        client_version=msg.get("client_version", "unknown"),
        client_ip=client_host,
    )
    ws_manager.register(conn)

    try:
        await websocket.send_json(
            {
                "type": "full_state",
                "account_tree": account_tree,
                "count": len(account_tree),
                "dynamic_tag_zones": list(dynamic_tag_zones.keys()),
                "dynamic_tag_classes": list(dynamic_tag_classes.keys()),
            }
        )
        logger.info("WebSocket connected | %s | accounts=%d", session_ctx, len(account_tree))

        # --- Phase 3: listen for client messages + send keepalive pings ---
        await _ws_message_loop(websocket, conn)
    except WebSocketDisconnect:
        logger.info("WebSocket disconnected | %s", session_ctx)
    except Exception:
        logger.exception("WebSocket error | %s", session_ctx)
    finally:
        ws_manager.unregister(websocket)


async def _ws_message_loop(websocket: WebSocket, conn: ClientConnection):
    """Process inbound messages and send periodic pings."""
    ping_task = asyncio.create_task(_ws_ping_loop(websocket))
    try:
        while True:
            raw = await websocket.receive_text()
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                continue

            msg_type = msg.get("type")
            if msg_type == "ping":
                await websocket.send_json({"type": "pong"})

            elif msg_type == "heartbeat":
                await _ws_handle_heartbeat(conn, msg)

            elif msg_type == "update_location":
                await _ws_handle_update_location(conn, msg)

            elif msg_type == "update_inventory":
                await _ws_handle_update_inventory(conn, msg)

            elif msg_type == "update_spellbook":
                await _ws_handle_update_spellbook(conn, msg)

            elif msg_type == "login_auth":
                await _ws_handle_login_auth(conn, msg)

            elif msg_type == "fte":
                await _ws_handle_fte(conn, msg)

            elif msg_type == "mob_death":
                await _ws_handle_mob_death(conn, msg)

            elif msg_type == "faction_hits":
                await _ws_handle_faction_hits(conn, msg)
    finally:
        ping_task.cancel()
        try:
            await ping_task
        except asyncio.CancelledError:
            pass


async def _ws_handle_heartbeat(conn: ClientConnection, msg: dict):
    """Process a heartbeat message: update last_login, then push delta."""
    character_name = msg.get("character_name")
    if not character_name:
        return

    def _sync():
        account = sso_model.find_account_by_character(conn.guild_id, character_name)
        if not account:
            return False
        if not user_has_access_to_accounts(
            ws_manager._discord_client, conn.discord_user_id, conn.guild_id, [account.id]
        ):
            return False
        login_name = _resolve_display_name(ws_manager._discord_client, conn.guild_id, conn.discord_user_id)
        sso_model.heartbeat_and_session(
            account.id, conn.guild_id, character_name, conn.discord_user_id, login_by=login_name
        )
        return True

    try:
        if await asyncio.to_thread(_sync):
            await ws_manager.notify_guild_async(conn.guild_id)
    except Exception:
        logger.exception(
            "heartbeat failed | guild_id=%s user_id=%s char=%s", conn.guild_id, conn.discord_user_id, character_name
        )


def _inventory_wires_from_text(raw) -> dict | None:
    """Tracked item wires parsed from a raw inventory export.

    Returns ``None`` for blank, oversized, or unparseable text so the stored
    items stay as they were.
    """
    if not isinstance(raw, str) or not raw.strip():
        return None
    if len(raw.encode("utf-8")) > MAX_INVENTORY_TEXT_BYTES:
        logger.warning("update_inventory text exceeds %s bytes; ignoring", MAX_INVENTORY_TEXT_BYTES)
        return None
    parsed = parse_inventory_text(raw)
    if parsed is None:
        logger.warning("update_inventory text has no Name column; ignoring")
    return parsed


async def _ws_handle_update_inventory(conn: ClientConnection, msg: dict):
    """Process an update_inventory message: replace tracked items, then push delta."""
    character_name = msg.get("character_name")
    if not character_name:
        return

    def _sync():
        wires = _inventory_wires_from_text(msg.get("inventory"))
        if wires is None:
            return False
        account = sso_model.find_account_by_character(conn.guild_id, character_name)
        if not account:
            return False
        if not user_has_access_to_accounts(
            ws_manager._discord_client, conn.discord_user_id, conn.guild_id, [account.id]
        ):
            return False
        return sso_model.update_account_character(
            guild_id=conn.guild_id,
            name=character_name,
            **sso_model.merged_wires_to_character_kwargs(wires),
        )

    try:
        if await asyncio.to_thread(_sync):
            await ws_manager.notify_guild_async(conn.guild_id)
    except Exception:
        logger.exception(
            "update_inventory failed | guild_id=%s user_id=%s char=%s",
            conn.guild_id,
            conn.discord_user_id,
            character_name,
        )


def _spells_from_text(raw) -> list[tuple[int, str]] | None:
    """``(level, spell_name)`` pairs from a raw spellbook export.

    Returns ``None`` for blank, oversized, or unparseable text so the stored
    spellbook stays as it was.
    """
    if not isinstance(raw, str) or not raw.strip():
        return None
    if len(raw.encode("utf-8")) > MAX_SPELLBOOK_TEXT_BYTES:
        logger.warning("update_spellbook text exceeds %s bytes; ignoring", MAX_SPELLBOOK_TEXT_BYTES)
        return None
    spells = parse_spellbook_text(raw)
    if spells is None:
        logger.warning("update_spellbook text is not a spellbook export; ignoring")
    return spells


async def _ws_handle_update_spellbook(conn: ClientConnection, msg: dict):
    """Replace the stored spellbook of an SSO character the user can access.

    Spells are not part of the account tree, so no delta is pushed.
    """
    character_name = msg.get("character_name")
    if not isinstance(character_name, str) or not character_name:
        return

    def _sync():
        spells = _spells_from_text(msg.get("spellbook"))
        if spells is None:
            return False
        account = sso_model.find_account_by_character(conn.guild_id, character_name)
        if not account:
            return False
        if not user_has_access_to_accounts(
            ws_manager._discord_client, conn.discord_user_id, conn.guild_id, [account.id]
        ):
            return False
        return sso_model.replace_character_spells(conn.guild_id, character_name, spells)

    try:
        await asyncio.to_thread(_sync)
    except Exception:
        logger.exception(
            "update_spellbook failed | guild_id=%s user_id=%s char=%s",
            conn.guild_id,
            conn.discord_user_id,
            character_name,
        )


LOCATION_MAX_LEN = 64
LEVEL_MAX = 255


def _location_value(raw) -> str | None:
    """A zone key from ``update_location``, or ``None`` (leave unchanged) when it
    is not a non-blank string of at most ``LOCATION_MAX_LEN`` characters."""
    if not isinstance(raw, str):
        return None
    value = raw.strip()
    return value if value and len(value) <= LOCATION_MAX_LEN else None


def _level_value(raw) -> int | float | None:
    """A finite character level in ``1..LEVEL_MAX``, or ``None`` so the stored level stays.

    Integers and floats are both accepted. Booleans, non-finite values, and
    anything outside the range are dropped.
    """
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    if isinstance(raw, float) and not math.isfinite(raw):
        return None
    if not 1 <= raw <= LEVEL_MAX:
        return None
    return raw


async def _ws_handle_update_location(conn: ClientConnection, msg: dict):
    """Process an update_location message: update character, then push delta."""
    character_name = msg.get("character_name")
    if not character_name:
        return

    def _sync():
        account = sso_model.find_account_by_character(conn.guild_id, character_name)
        if not account:
            return None
        if not user_has_access_to_accounts(
            ws_manager._discord_client, conn.discord_user_id, conn.guild_id, [account.id]
        ):
            return None
        login_name = _resolve_display_name(ws_manager._discord_client, conn.guild_id, conn.discord_user_id)
        sso_model.heartbeat_and_session(
            account.id, conn.guild_id, character_name, conn.discord_user_id, login_by=login_name
        )
        park_location = _location_value(msg.get("park_location"))
        kw = {
            "guild_id": conn.guild_id,
            "name": character_name,
            "bind_location": _location_value(msg.get("bind_location")),
            "park_location": park_location,
            "level": _level_value(msg.get("level")),
        }
        merged = sso_model.merge_keys_and_items_message(msg)
        if merged:
            kw.update(sso_model.merged_wires_to_character_kwargs(merged))
        character_changed = sso_model.update_account_character(**kw)
        key_marked = sso_model.mark_key_from_park_zone(conn.guild_id, character_name, park_location)
        return character_changed or key_marked

    try:
        result = await asyncio.to_thread(_sync)
        if result is not None:
            await ws_manager.notify_guild_async(conn.guild_id)
    except Exception:
        logger.exception(
            "update_location failed | guild_id=%s user_id=%s char=%s",
            conn.guild_id,
            conn.discord_user_id,
            character_name,
        )


async def _ws_handle_fte(conn: ClientConnection, msg: dict):
    """Relay first-to-engage log lines to the guild TOD channel.

    Reporter ACL: the user must have access to at least one SSO character in
    the guild (anti-troll gate). The reported ``character_name`` is logged for
    audit but no longer required to match a known account, so local-only
    characters can spot FTEs.
    """
    character_name = _clean_log_name(msg.get("character_name"))
    mob = _clean_log_name(msg.get("mob"))
    player = _clean_log_name(msg.get("player"))
    eq_log_time = msg.get("eq_log_time")
    eq_log_time = eq_log_time.strip() if isinstance(eq_log_time, str) else ""
    if not character_name or not mob or not player or not eq_log_time:
        return
    parsed_log = _verify_eq_log_time_skew(eq_log_time, "fte", conn.guild_id)
    if parsed_log is None:
        return
    if not user_has_any_character_access(conn):
        logger.info(
            "FTE rejected (no character access): guild_id=%s user_id=%s reporter=%s mob=%s",
            conn.guild_id,
            conn.discord_user_id,
            character_name,
            mob,
        )
        return
    if _tod_dedup(conn.guild_id, "fte", mob):
        return
    logger.info(
        "FTE accepted: guild_id=%s user_id=%s reporter=%s mob=%s player=%s",
        conn.guild_id,
        conn.discord_user_id,
        character_name,
        mob,
        player,
    )
    ts = int(_est_now_with_log_minute_second(parsed_log).timestamp())
    _send_to_tod_channel(conn.guild_id, f"**FTE**: {mob} engages {player}! <t:{ts}:T>")


async def _ws_handle_mob_death(conn: ClientConnection, msg: dict):
    """Relay raid-target death lines to the guild TOD channel as !tod commands.

    Reporter ACL: the user must have access to at least one SSO character in
    the guild (anti-troll gate). The reported ``character_name`` is logged for
    audit but no longer required to match a known account, so local-only
    characters can record raid-target kills.
    """
    character_name = _clean_log_name(msg.get("character_name"))
    mob = _clean_log_name(msg.get("mob"))
    eq_log_time = msg.get("eq_log_time")
    eq_log_time = eq_log_time.strip() if isinstance(eq_log_time, str) else ""
    if not character_name or not mob or not eq_log_time:
        return
    parsed_log = _verify_eq_log_time_skew(eq_log_time, "mob_death", conn.guild_id)
    if parsed_log is None:
        return
    if not user_has_any_character_access(conn):
        logger.info(
            "mob_death rejected (no character access): guild_id=%s user_id=%s reporter=%s mob=%s",
            conn.guild_id,
            conn.discord_user_id,
            character_name,
            mob,
        )
        return
    if _tod_dedup(conn.guild_id, "death", mob):
        return
    logger.info(
        "mob_death accepted: guild_id=%s user_id=%s reporter=%s mob=%s",
        conn.guild_id,
        conn.discord_user_id,
        character_name,
        mob,
    )
    tod_timestamp = _format_tod_for_discord(parsed_log)
    _send_to_tod_channel(conn.guild_id, f"!tod {mob}, {tod_timestamp}")
    _schedule_auto_attendance(conn.guild_id, mob)


def _faction_hits_rate_limited(conn: ClientConnection, now: float | None = None) -> bool:
    """Sliding-window limit of ``faction_hits`` messages per connection."""
    now = time.monotonic() if now is None else now
    times = conn.faction_hits_times
    while times and now - times[0] >= FACTION_HITS_RATE_WINDOW_SECONDS:
        times.popleft()
    if len(times) >= FACTION_HITS_RATE_MAX_MESSAGES:
        return True
    times.append(now)
    if len(times) == FACTION_HITS_RATE_MAX_MESSAGES:
        logger.warning(
            "faction_hits rate limit reached; dropping for up to %ds | guild_id=%s user_id=%s",
            FACTION_HITS_RATE_WINDOW_SECONDS,
            conn.guild_id,
            conn.discord_user_id,
        )
    return False


def _parse_faction_hits(raw) -> list[tuple[str, str]]:
    """Valid ``(faction, direction)`` pairs from a ``hits`` array; malformed entries are skipped."""
    if not isinstance(raw, list):
        return []
    hits = []
    for item in raw[:FACTION_HITS_MAX_PER_MESSAGE]:
        if not isinstance(item, dict):
            continue
        faction = item.get("faction")
        direction = item.get("direction")
        if not isinstance(faction, str) or direction not in sso_model.FACTION_DIRECTIONS:
            continue
        faction = faction.strip()
        if not faction or len(faction) > sso_model.FACTION_NAME_MAX_LEN:
            continue
        hits.append((faction, direction))
    return hits


async def _maybe_prune_faction_events() -> None:
    global _faction_last_prune
    now = time.monotonic()
    if _faction_last_prune is not None and now - _faction_last_prune < FACTION_EVENT_PRUNE_INTERVAL_SECONDS:
        return
    _faction_last_prune = now
    try:
        count = await asyncio.to_thread(sso_model.purge_old_faction_events, config.FACTION_EVENT_RETENTION_DAYS)
    except Exception:
        logger.exception("faction event purge failed")
        return
    if count:
        logger.info("Purged %d faction events older than %d days", count, config.FACTION_EVENT_RETENTION_DAYS)


async def _ws_handle_faction_hits(conn: ClientConnection, msg: dict):
    """Store faction-standing hits for an SSO character the user can access.

    Unknown or inaccessible characters are ignored, as for heartbeats. Faction
    state is not part of the account tree, so no delta is pushed.
    """
    character_name = msg.get("character_name")
    eq_log_time = msg.get("eq_log_time")
    if not isinstance(character_name, str) or not isinstance(eq_log_time, str):
        return
    character_name = character_name.strip()
    eq_log_time = eq_log_time.strip()
    hits = _parse_faction_hits(msg.get("hits"))
    if not character_name or not eq_log_time or not hits:
        return
    if _faction_hits_rate_limited(conn):
        return
    if _verify_eq_log_time_skew(eq_log_time, "faction_hits", conn.guild_id) is None:
        return

    def _sync():
        account = sso_model.find_account_by_character(conn.guild_id, character_name)
        if not account:
            return False
        if not user_has_access_to_accounts(
            ws_manager._discord_client, conn.discord_user_id, conn.guild_id, [account.id]
        ):
            return False
        login_name = _resolve_display_name(ws_manager._discord_client, conn.guild_id, conn.discord_user_id)
        sso_model.record_faction_hits(
            guild_id=conn.guild_id,
            account_id=account.id,
            character_name=character_name,
            discord_user_id=conn.discord_user_id,
            login_by=login_name,
            eq_log_time=eq_log_time,
            hits=hits,
        )
        return True

    try:
        stored = await asyncio.to_thread(_sync)
    except Exception:
        logger.exception(
            "faction_hits failed | guild_id=%s user_id=%s char=%s", conn.guild_id, conn.discord_user_id, character_name
        )
        return
    if stored:
        logger.debug(
            "faction_hits stored | guild_id=%s user_id=%s char=%s hits=%d",
            conn.guild_id,
            conn.discord_user_id,
            character_name,
            len(hits),
        )
    await _maybe_prune_faction_events()


async def _ws_handle_login_auth(conn: ClientConnection, msg: dict):
    """Process a login_auth request: resolve account, RBAC check, return credentials."""
    request_id = msg.get("request_id")
    username = msg.get("username")
    if not isinstance(request_id, str) or not request_id:
        # A reply needs a string request_id (schema) and could not be matched without one.
        logger.warning(
            "login_auth without a usable request_id ignored | guild_id=%s user_id=%s",
            conn.guild_id,
            conn.discord_user_id,
        )
        return
    if not username:
        await conn.websocket.send_json(
            {
                "type": "login_auth_response",
                "request_id": request_id,
                "error": "Missing request_id or username",
                "status": 400,
            }
        )
        return

    discord_client = ws_manager._discord_client
    try:
        result = await asyncio.to_thread(
            _perform_login_auth,
            username=username,
            guild_id=conn.guild_id,
            discord_user_id=conn.discord_user_id,
            client_ip=conn.client_ip,
            client_ver=conn.client_version,
            discord_client=discord_client,
            auth_source="websocket",
        )
    except Exception:
        logger.exception(
            "login_auth failed | guild_id=%s user_id=%s username=%s", conn.guild_id, conn.discord_user_id, username
        )
        await conn.websocket.send_json(
            {
                "type": "login_auth_response",
                "request_id": request_id,
                "error": "Internal server error",
                "status": 500,
            }
        )
        return

    if result.success:
        encrypted = _des_encrypt_credentials(result.real_user, result.real_pass)
        response = {
            "type": "login_auth_response",
            "request_id": request_id,
            "real_user": result.real_user,
            "encrypted_credentials": base64.b64encode(encrypted).decode(),
        }
        if result.notes:
            response["notes"] = result.notes
        await conn.websocket.send_json(response)
    else:
        await conn.websocket.send_json(
            {
                "type": "login_auth_response",
                "request_id": request_id,
                "error": result.error_detail,
                "status": result.error_status,
            }
        )


async def _ws_ping_loop(websocket: WebSocket):
    """Send application-level pings at a regular interval.

    The initial sleep includes random jitter so that connections established at the same time
    (e.g. after a server restart) don't all ping on the same tick.
    """
    try:
        await asyncio.sleep(random.uniform(0, WS_PING_INTERVAL))
        while True:
            await websocket.send_json({"type": "ping"})
            await asyncio.sleep(WS_PING_INTERVAL)
    except (WebSocketDisconnect, asyncio.CancelledError):
        pass
    except Exception:
        pass


def _parse_version(ver: str) -> tuple:
    """Parse a semver-ish string into a comparable tuple of ints.

    Pre-release suffixes (e.g. '1.2.0-rc3') sort below the release
    they're attached to, which is the standard semver expectation.
    A version with any pre-release or build suffix is considered older
    than the same base version without one.
    """
    base, _, pre = ver.partition("-")
    parts = []
    for seg in base.split("."):
        try:
            parts.append(int(seg))
        except ValueError:
            parts.append(0)
    # No suffix → release (1), any suffix → pre-release (0)
    parts.append(0 if pre else 1)
    return tuple(parts)


async def _ws_close(websocket: WebSocket, code: int, reason: str):
    """Send an error message and close the WebSocket."""
    try:
        await websocket.send_json({"type": "error", "detail": reason})
        await websocket.close(code=code, reason=reason)
    except Exception:
        pass


def _guild_label_for_log(discord_client, guild_id: int) -> str:
    """Guild id plus Discord server name when the bot can resolve the guild."""
    if not discord_client:
        return str(guild_id)
    guild = discord_client.get_guild(guild_id)
    if not guild:
        return str(guild_id)
    return f"{guild_id} ({guild.name})"


def _user_label_for_log(discord_client, guild_id: int, discord_user_id: int) -> str:
    """Discord user id plus guild display name when the member can be resolved."""
    if not discord_client:
        return str(discord_user_id)
    guild = discord_client.get_guild(guild_id)
    member = guild.get_member(discord_user_id) if guild else None
    if member:
        return f"{discord_user_id} ({member.display_name})"
    return str(discord_user_id)


def _session_context_log(
    guild_label: str,
    user_label: str,
    client_ver: str,
    client_ip: str,
) -> str:
    """Pipe-delimited session fields shared by SSO login and WebSocket logs."""
    return f"guild={guild_label} | user={user_label} | v={client_ver} | ip={client_ip}"


def _resolve_display_name(discord_client, guild_id: int, discord_user_id: int) -> str | None:
    """Resolve a Discord user ID to their guild display name."""
    if not discord_client:
        return None
    guild = discord_client.get_guild(guild_id)
    if not guild:
        return None
    member = guild.get_member(discord_user_id)
    return member.display_name if member else None


def _get_user_role_ids(discord_client, guild_id: int, discord_user_id: int) -> list[int]:
    """Return the Discord role IDs for a guild member, or an empty list."""
    if not discord_client:
        return []
    guild = discord_client.get_guild(guild_id)
    member = guild.get_member(discord_user_id) if guild else None
    if member is None:
        return []
    return [role.id for role in member.roles]


def _validate_client_settings(
    client_settings: dict | None,
    guild_id: int,
    user_role_ids: list[int] | None = None,
) -> str | None:
    """Return an error message if client settings fail guild requirements, else None.

    Older clients that omit client_settings entirely are allowed through for
    backward compatibility. Enforcement only applies when the field is present
    but contains a failing value. Use min_client_version to close this loophole.
    """
    if not client_settings:
        return None

    guild_settings = config.GUILD_SETTINGS.get(guild_id, {})

    if guild_settings.get("require_log") and "log_enabled" in client_settings and not client_settings["log_enabled"]:
        return (
            "Logging must be enabled in eqclient.ini (Log=TRUE in [Defaults] section). "
            "The login proxy attempted to set this automatically but the file may be read-only."
        )

    if guild_settings.get("block_rustle") and "rustle_present" in client_settings and client_settings["rustle_present"]:
        exempt_roles = guild_settings.get("block_rustle_exempt_roles", [])
        if not exempt_roles or not user_role_ids or not any(r in exempt_roles for r in user_role_ids):
            return (
                "A UI skin with modified inventory slots was detected in your "
                "EverQuest uifiles directory. Please remove it to continue."
            )

    return None


def raise_auth_failed():
    """Helper function to raise a consistent authentication failure exception."""
    raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication failed")


def raise_invalid_character():
    """Helper function to raise a consistent authentication failure exception."""
    raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Character not found")


def raise_tag_temporarily_empty():
    """Helper function to raise a consistent authentication failure exception."""
    raise HTTPException(
        status_code=status.HTTP_410_GONE, detail="Tag is empty (possibly temporarily, due to inactivity requirements)"
    )


def user_has_any_character_access(conn: ClientConnection) -> bool:
    """True if the user has access to at least one SSO character in this guild.

    Anti-troll gate for FTE / mob_death: keeps Discord-only members (who hold a
    valid access key but aren't actual raiders) from posting fake events. Reads
    ``conn.last_sent_state`` (set on auth before the message loop starts and
    kept fresh by the delta loop in ``api.websocket._push_delta``), so this is
    a pure in-memory check with no DB hit.
    """
    return any(entry.get("characters") for entry in conn.last_sent_state.values())


def user_has_access_to_accounts(
    discord_client: commands.Bot, discord_user_id: int, guild_id: int, account_ids: list[int]
) -> list[sso_model.SSOAccount]:
    """Return the subset of *account_ids* accessible to the Discord user.

    Uses a single bulk query instead of per-account/per-group lookups.
    """
    import sqlalchemy.orm

    if not account_ids:
        return []
    role_ids = _get_user_role_ids(discord_client, guild_id, discord_user_id)

    with base.get_session() as session:
        try:
            accessible_ids: set[int] = set()
            if role_ids:
                accessible_ids.update(
                    row[0]
                    for row in session.query(sso_model.account_group_mapping.c.account_id)
                    .join(
                        sso_model.SSOAccountGroup,
                        sso_model.account_group_mapping.c.group_id == sso_model.SSOAccountGroup.id,
                    )
                    .filter(
                        sso_model.account_group_mapping.c.account_id.in_(account_ids),
                        sso_model.SSOAccountGroup.guild_id == guild_id,
                        sso_model.SSOAccountGroup.role_id.in_(role_ids),
                    )
                    .all()
                )
            if discord_user_id:
                accessible_ids.update(
                    row[0]
                    for row in session.query(sso_model.SSOAccount.id)
                    .filter(
                        sso_model.SSOAccount.id.in_(account_ids),
                        sso_model.SSOAccount.guild_id == guild_id,
                        sso_model.SSOAccount.owner_discord_user_id == discord_user_id,
                    )
                    .all()
                )
                accessible_ids.update(
                    row[0]
                    for row in session.query(sso_model.SSOAccountUserShare.account_id)
                    .join(
                        sso_model.SSOAccount,
                        sso_model.SSOAccountUserShare.account_id == sso_model.SSOAccount.id,
                    )
                    .filter(
                        sso_model.SSOAccountUserShare.account_id.in_(account_ids),
                        sso_model.SSOAccount.guild_id == guild_id,
                        sso_model.SSOAccountUserShare.shared_with_discord_user_id == discord_user_id,
                    )
                    .all()
                )
            if not accessible_ids:
                return []
            accounts = (
                session.query(sso_model.SSOAccount)
                .options(
                    sqlalchemy.orm.joinedload(sso_model.SSOAccount.groups),
                    sqlalchemy.orm.joinedload(sso_model.SSOAccount.characters),
                    sqlalchemy.orm.joinedload(sso_model.SSOAccount.tags),
                    sqlalchemy.orm.joinedload(sso_model.SSOAccount.aliases),
                    sqlalchemy.orm.joinedload(sso_model.SSOAccount.shares),
                )
                .filter(sso_model.SSOAccount.id.in_(accessible_ids))
                .all()
            )
            session.expunge_all()
            return accounts
        except Exception as e:
            logger.error(f"Error checking user access: {e}")
            return []
