"""Guild welcome / policy agreement → grant ``member_role`` (not DS active role)."""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from pathlib import Path

import disnake

from roboToald import config
from roboToald.discord_client import base

logger = logging.getLogger(__name__)

WELCOME_AGREE_PREFIX = "welcome_agree:"
# Recognize older posts by their marker as well as by the agreement button.
WELCOME_MESSAGE_MARKER = "<!-- robotoald-welcome -->"
# Join pings self-delete so they don't push the persistent welcome post out of
# the history window the bot searches on startup.
WELCOME_PING_DELETE_AFTER_SECONDS = 60 * 60
WELCOME_HISTORY_SEARCH_LIMIT = 200


# One lock per configured guild. A startup refresh and a join can overlap.
_locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
# Avoid posting again on every join when Discord cannot return any history.
_post_ids: dict[int, int] = {}


def _welcome_enabled(guild_id: int) -> bool:
    """Enabled when both welcome_channel and welcome_policy_file are configured."""
    settings = config.GUILD_SETTINGS.get(guild_id, {})
    channel_id = settings.get("welcome_channel") or 0
    policy_file = (settings.get("welcome_policy_file") or "").strip().strip("\"'")
    return bool(channel_id) and bool(policy_file)


def _config_dir() -> Path:
    """Directory containing batphone.ini (relative paths resolve from here, then cwd)."""
    conf_path = Path(config.CONFIG_FILENAME)
    if not conf_path.is_absolute():
        conf_path = Path.cwd() / conf_path
    return conf_path.parent


def _policy_path(guild_id: int) -> Path | None:
    settings = config.GUILD_SETTINGS.get(guild_id, {})
    policy_file = (settings.get("welcome_policy_file") or "").strip().strip("\"'")
    if not policy_file:
        return None
    path = Path(policy_file)
    if path.is_absolute():
        return path
    # Prefer paths relative to batphone.ini (Docker: /app), then cwd.
    candidates = [_config_dir() / path, Path.cwd() / path]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return candidates[0]


def _policy_text(guild_id: int) -> str | None:
    path = _policy_path(guild_id)
    if path is None:
        return None
    try:
        text = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        logger.exception("Failed to read welcome_policy_file %s for guild %s", path, guild_id)
        return None
    if not text:
        logger.warning("Empty welcome_policy_file %s for guild %s", path, guild_id)
    return text or None


def _welcome_content(guild: disnake.Guild) -> str | None:
    policy = _policy_text(guild.id)
    if not policy:
        return None
    role_id = config.GUILD_SETTINGS.get(guild.id, {}).get("member_role") or 0
    role = guild.get_role(role_id) if role_id else None
    role_label = role.mention if role else "the member role"
    content = (
        f"{WELCOME_MESSAGE_MARKER}\n"
        f"**Welcome to {guild.name}**\n\n"
        f"{policy}\n\n"
        f"Click **I Agree** below to accept and receive {role_label}."
    )

    if len(content) > 2000:
        logger.warning("Welcome message exceeds 2000 characters in guild %s. Shorten the policy.", guild.id)
        return None
    return content


def _agree_components(guild_id: int) -> list[disnake.ui.Button]:
    return [
        disnake.ui.Button(
            label="I Agree",
            style=disnake.ButtonStyle.success,
            custom_id=f"{WELCOME_AGREE_PREFIX}{guild_id}",
        )
    ]


def _message_is_welcome(message: disnake.Message, guild_id: int) -> bool:
    if base.DISCORD_CLIENT.user is None or message.author.id != base.DISCORD_CLIENT.user.id:
        return False
    if WELCOME_MESSAGE_MARKER in (message.content or ""):
        return True
    expected = f"{WELCOME_AGREE_PREFIX}{guild_id}"
    for row in message.components or []:
        for child in getattr(row, "children", []) or []:
            if getattr(child, "custom_id", None) == expected:
                return True
    return False


async def _resolve_welcome_channel(guild: disnake.Guild, channel_id: int) -> disnake.TextChannel | None:
    channel = guild.get_channel(channel_id)
    if channel is None:
        try:
            fetched = await base.DISCORD_CLIENT.fetch_channel(channel_id)
        except disnake.HTTPException:
            logger.warning(
                "welcome_channel %s not found or inaccessible in guild %s",
                channel_id,
                guild.id,
            )
            return None
        channel = fetched
    if not isinstance(channel, disnake.TextChannel):
        logger.warning(
            "welcome_channel %s is not a text channel in guild %s (got %s)",
            channel_id,
            guild.id,
            type(channel).__name__,
        )
        return None
    if channel.guild.id != guild.id:
        logger.warning("welcome_channel %s does not belong to guild %s", channel_id, guild.id)
        return None
    return channel


def _log_channel_permission_gaps(guild: disnake.Guild, channel: disnake.TextChannel) -> None:
    me = guild.me
    if me is None:
        return
    perms = channel.permissions_for(me)
    if not perms.view_channel:
        logger.warning("Bot cannot view welcome_channel %s in guild %s", channel.id, guild.id)
    if not perms.send_messages:
        logger.warning("Bot cannot send messages in welcome_channel %s in guild %s", channel.id, guild.id)
    if not perms.read_message_history:
        logger.warning(
            "Bot cannot read message history in welcome_channel %s in guild %s "
            "(cannot discover a previous post after a restart)",
            channel.id,
            guild.id,
        )
    everyone_view = channel.permissions_for(guild.default_role).view_channel
    if not everyone_view:
        logger.warning(
            "welcome_channel %s in guild %s is not visible to @everyone — "
            "new members cannot see the I Agree button until they already have access",
            channel.id,
            guild.id,
        )


async def _find_existing_welcome(
    channel: disnake.TextChannel, guild_id: int
) -> disnake.Message | disnake.PartialMessage | None:
    """Reuse the last known post even if history is unavailable."""
    if channel.id in _post_ids:
        return channel.get_partial_message(_post_ids[channel.id])
    try:
        async for message in channel.history(limit=WELCOME_HISTORY_SEARCH_LIMIT):
            if _message_is_welcome(message, guild_id):
                return message
    except disnake.HTTPException as exc:
        logger.warning(
            "Cannot read history in welcome_channel %s (guild %s, HTTP %s). Trying to post a new message.",
            channel.id,
            guild_id,
            exc.status,
        )
    return None


async def _publish(guild: disnake.Guild, channel: disnake.TextChannel, content: str) -> bool:
    # Never notify the whole role when the policy is refreshed.
    payload = dict(
        content=content, components=_agree_components(guild.id), allowed_mentions=disnake.AllowedMentions.none()
    )
    message = await _find_existing_welcome(channel, guild.id)
    if message is not None:
        try:
            await message.edit(**payload)
        except disnake.Forbidden:
            logger.warning("Cannot edit welcome message in guild %s channel %s", guild.id, channel.id)
            return False
        except disnake.NotFound:
            _post_ids.pop(channel.id, None)
        else:
            _post_ids[channel.id] = message.id
            logger.info("Refreshed welcome message in guild %s channel %s", guild.id, channel.id)
            return True
    message = await channel.send(**payload)
    _post_ids[channel.id] = message.id
    logger.info("Posted welcome message in guild %s channel %s", guild.id, channel.id)
    return True


async def ensure_welcome_message(guild: disnake.Guild) -> disnake.TextChannel | None:
    """Return the channel only once we have a policy to point at."""
    if not _welcome_enabled(guild.id):
        return None
    settings = config.GUILD_SETTINGS[guild.id]
    channel_id = settings["welcome_channel"]
    role_id = settings.get("member_role")
    if not role_id or guild.get_role(role_id) is None:
        logger.warning("Welcome member_role %s missing or invalid for guild %s", role_id, guild.id)
        return None

    async with _locks[guild.id]:
        try:
            channel = await _resolve_welcome_channel(guild, channel_id)
            if channel is None:
                return None
            _log_channel_permission_gaps(guild, channel)
            content = _welcome_content(guild)
            if not content:
                return None
            return channel if await _publish(guild, channel, content) else None
        except disnake.Forbidden:
            logger.warning(
                "Cannot send welcome message in guild %s channel %s. Check View Channel and Send Messages.",
                guild.id,
                channel_id,
            )
        except Exception:
            logger.exception("Failed to ensure welcome message in guild %s channel %s", guild.id, channel_id)
    return None


async def ensure_all_welcome_messages() -> None:
    ensured = 0
    for guild_id in config.GUILD_SETTINGS:
        if not _welcome_enabled(guild_id):
            settings = config.GUILD_SETTINGS[guild_id]
            if settings.get("welcome_channel") or settings.get("welcome_policy_file"):
                logger.warning("Set both welcome_channel and welcome_policy_file in guild %s", guild_id)
            continue
        guild = base.DISCORD_CLIENT.get_guild(guild_id)
        if guild is None:
            logger.warning("Welcome guild %s not available (is the bot in that server?)", guild_id)
            continue
        if await ensure_welcome_message(guild):
            ensured += 1
    logger.info(
        "Welcome ensure finished: %d guild(s) with a live agree message",
        ensured,
    )


async def welcome_agree_listener(inter: disnake.MessageInteraction) -> None:
    custom_id = (inter.component.custom_id if inter.component else None) or ""
    if not custom_id.startswith(WELCOME_AGREE_PREFIX):
        return
    try:
        guild_id = int(custom_id[len(WELCOME_AGREE_PREFIX) :])
    except ValueError:
        await inter.response.send_message("Invalid welcome button.", ephemeral=True)
        return

    if inter.guild is None or inter.guild.id != guild_id:
        await inter.response.send_message(
            "Please use this button in the server it belongs to.",
            ephemeral=True,
        )
        return

    if not _welcome_enabled(guild_id):
        await inter.response.send_message("Welcome agreement is not configured here.", ephemeral=True)
        return

    role_id = config.GUILD_SETTINGS.get(guild_id, {}).get("member_role") or 0
    role = inter.guild.get_role(role_id) if role_id else None
    if role is None:
        await inter.response.send_message(
            "Member role is not configured correctly. Please contact a moderator.",
            ephemeral=True,
        )
        return

    member = inter.guild.get_member(inter.user.id)
    if member is None and isinstance(inter.author, disnake.Member):
        member = inter.author
    if member is None or not hasattr(member, "add_roles"):
        await inter.response.send_message("Could not resolve your membership.", ephemeral=True)
        return

    if role in member.roles:
        await inter.response.send_message(
            f"You already have {role.mention}. You're all set.",
            ephemeral=True,
        )
        return

    me = inter.guild.me
    if me is None or not me.guild_permissions.manage_roles or not role.is_assignable():
        logger.warning(
            "Cannot grant member_role %s in guild %s. Check Manage Roles and role hierarchy.", role_id, guild_id
        )
        await inter.response.send_message(
            "I can't grant that role. Please ask a moderator to check Manage Roles and put my role higher.",
            ephemeral=True,
        )
        return

    try:
        await member.add_roles(role, reason="Welcome policy accepted")
    except disnake.Forbidden:
        logger.warning(
            "Missing permission to grant member_role %s to %s in guild %s",
            role_id,
            member.id,
            guild_id,
        )
        await inter.response.send_message(
            "I don't have permission to grant that role. Please contact a moderator.",
            ephemeral=True,
        )
        return
    except Exception:
        logger.exception("Failed to grant member_role to %s in guild %s", member.id, guild_id)
        await inter.response.send_message(
            "Something went wrong granting the role. Please contact a moderator.",
            ephemeral=True,
        )
        return

    await inter.response.send_message(
        f"Thanks — policy accepted. You now have {role.mention}.",
        ephemeral=True,
    )


async def _ping_in_welcome_channel(member: disnake.Member, channel: disnake.TextChannel) -> None:
    try:
        await channel.send(
            f"Welcome {member.mention}! Read the policy above and click **I Agree** to get access.",
            allowed_mentions=disnake.AllowedMentions(users=[member]),
            delete_after=WELCOME_PING_DELETE_AFTER_SECONDS,
        )
        logger.info("Welcome ping sent for user %s in guild %s", member.id, member.guild.id)
    except disnake.Forbidden:
        logger.warning(
            "Missing permission to send welcome ping in guild %s channel %s",
            member.guild.id,
            channel.id,
        )
    except Exception:
        logger.exception("Failed to send welcome ping for user %s in guild %s", member.id, member.guild.id)


async def _dm_welcome(member: disnake.Member, channel_id: int) -> None:
    try:
        await member.send(
            f"Welcome to **{member.guild.name}**!\n"
            f"Please open <#{channel_id}>, read the policy, and click **I Agree** to get access."
        )
        logger.info("Welcome DM sent to user %s for guild %s", member.id, member.guild.id)
    except disnake.Forbidden:
        logger.info("Could not DM welcome instructions to user %s (DMs closed)", member.id)
    except Exception:
        logger.exception("Failed to DM welcome instructions to user %s", member.id)


async def handle_member_join(member: disnake.Member) -> None:
    """Point a new member at the welcome channel via a channel mention and a DM."""
    guild = member.guild
    if member.bot:
        return
    if not _welcome_enabled(guild.id):
        logger.debug("Member %s joined guild %s; welcome not configured", member.id, guild.id)
        return
    settings = config.GUILD_SETTINGS.get(guild.id, {})
    role_id = settings.get("member_role") or 0
    if role_id and member.get_role(role_id):
        logger.info("Member %s joined guild %s already holding member_role; skipping welcome", member.id, guild.id)
        return
    logger.info("Member %s joined guild %s. Checking welcome post.", member.id, guild.id)
    channel = await ensure_welcome_message(guild)
    if channel is None:
        logger.warning("No welcome post available for member %s in guild %s", member.id, guild.id)
        return
    if settings.get("welcome_ping_on_join", True):
        await _ping_in_welcome_channel(member, channel)
    if settings.get("welcome_dm_on_join", True):
        await _dm_welcome(member, channel.id)


BUTTON_LISTENERS = {
    WELCOME_AGREE_PREFIX: welcome_agree_listener,
}
