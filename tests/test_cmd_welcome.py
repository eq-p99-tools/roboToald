"""Tests for welcome / policy-agree helpers."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import disnake
import pytest

from roboToald import config, discord_client
from roboToald.discord_client.commands import cmd_welcome


def test_welcome_enabled_requires_channel_and_policy_file(monkeypatch):
    monkeypatch.setitem(config.GUILD_SETTINGS, 1, {"welcome_channel": 0, "welcome_policy_file": "p.txt"})
    assert cmd_welcome._welcome_enabled(1) is False
    monkeypatch.setitem(config.GUILD_SETTINGS, 1, {"welcome_channel": 123, "welcome_policy_file": ""})
    assert cmd_welcome._welcome_enabled(1) is False
    monkeypatch.setitem(config.GUILD_SETTINGS, 1, {"welcome_channel": 123, "welcome_policy_file": "p.txt"})
    assert cmd_welcome._welcome_enabled(1) is True
    monkeypatch.setitem(
        config.GUILD_SETTINGS, 1, {"welcome_channel": 123, "welcome_policy_file": '  "data/welcome_policy.txt"  '}
    )
    assert cmd_welcome._welcome_enabled(1) is True


def test_policy_text_reads_file(tmp_path, monkeypatch):
    policy = tmp_path / "policy.txt"
    policy.write_text("File policy body", encoding="utf-8")
    monkeypatch.setitem(config.GUILD_SETTINGS, 1, {"welcome_policy_file": str(policy)})
    assert cmd_welcome._policy_text(1) == "File policy body"


def test_policy_text_strips_quotes_and_resolves_relative(tmp_path, monkeypatch):
    policy = tmp_path / "welcome_policy.txt"
    policy.write_text("Quoted path body", encoding="utf-8")
    monkeypatch.setattr(config, "CONFIG_FILENAME", str(tmp_path / "batphone.ini"))
    monkeypatch.setitem(config.GUILD_SETTINGS, 1, {"welcome_policy_file": '"welcome_policy.txt"'})
    assert cmd_welcome._policy_text(1) == "Quoted path body"


def test_policy_text_missing_file(monkeypatch):
    monkeypatch.setitem(config.GUILD_SETTINGS, 1, {"welcome_policy_file": "/no/such/policy.txt"})
    assert cmd_welcome._policy_text(1) is None
    monkeypatch.setitem(config.GUILD_SETTINGS, 2, {})
    assert cmd_welcome._policy_text(2) is None


@pytest.fixture
def welcome(monkeypatch, tmp_path):
    policy = tmp_path / "policy.txt"
    policy.write_text("Read the full policy", encoding="utf-8")
    settings = {"member_role": 55, "welcome_channel": 123, "welcome_policy_file": str(policy)}
    monkeypatch.setitem(config.GUILD_SETTINGS, 10, settings)
    monkeypatch.setattr(cmd_welcome, "_post_ids", {}, raising=False)
    monkeypatch.setattr(cmd_welcome.base, "DISCORD_CLIENT", MagicMock())
    cmd_welcome.base.DISCORD_CLIENT.user.id = 22
    guild = MagicMock(id=10)
    guild.name = "SKP"
    guild.me.guild_permissions.manage_roles = True
    role = guild.get_role.return_value
    role.id = 55
    role.mention = "<@&55>"
    role.is_assignable.return_value = True
    member = MagicMock(id=7, bot=False, guild=guild, mention="<@7>", roles=[])
    member.get_role.return_value = None
    member.send = AsyncMock()
    member.add_roles = AsyncMock()
    guild.get_member.return_value = member
    channel = MagicMock(spec=disnake.TextChannel, id=123, guild=guild)
    channel.history.return_value.__aiter__.return_value = []
    channel.send = AsyncMock(return_value=MagicMock(id=987))
    channel.get_partial_message.return_value.edit = AsyncMock()
    guild.get_channel.return_value = channel
    return member, channel, settings


def denied():
    return disnake.Forbidden(MagicMock(status=403), "denied")


async def test_history_denied_still_posts_policy(welcome):
    member, channel, _ = welcome

    async def history(**kwargs):
        raise denied()
        yield

    channel.history.side_effect = history
    await cmd_welcome.ensure_welcome_message(member.guild)
    channel.send.assert_awaited_once()
    payload = channel.send.await_args.kwargs
    assert "Read the full policy" in payload["content"]
    assert payload["components"][0].custom_id == "welcome_agree:10"
    assert payload["components"][0].label == "I Agree"
    assert payload["allowed_mentions"].roles is False


async def test_concurrent_joins_reuse_post_even_with_empty_history(welcome):
    member, channel, _ = welcome
    await asyncio.gather(*(cmd_welcome.ensure_welcome_message(member.guild) for _ in range(2)))
    channel.send.assert_awaited_once()
    channel.get_partial_message.assert_called_once_with(987)
    channel.get_partial_message.return_value.edit.assert_awaited_once()


async def test_deleted_post_is_recreated(welcome):
    member, channel, _ = welcome
    await cmd_welcome.ensure_welcome_message(member.guild)
    channel.get_partial_message.return_value.edit.side_effect = disnake.NotFound(MagicMock(status=404), "deleted")
    await cmd_welcome.ensure_welcome_message(member.guild)
    assert channel.send.await_count == 2


async def test_refresh_existing_message_without_duplicating_it(welcome):
    member, channel, _ = welcome
    previous = MagicMock(content=cmd_welcome.WELCOME_MESSAGE_MARKER)
    previous.author.id = 22
    previous.edit = AsyncMock()
    channel.history.return_value.__aiter__.return_value = [previous]
    await cmd_welcome.ensure_welcome_message(member.guild)
    previous.edit.assert_awaited_once()
    channel.send.assert_not_awaited()
    channel.history.assert_called_once_with(limit=200)


async def test_forbidden_policy_send_logs_and_skips_dead_pointers(welcome, caplog):
    member, channel, _ = welcome
    channel.send.side_effect = denied()
    await cmd_welcome.handle_member_join(member)
    channel.send.assert_awaited_once()
    member.send.assert_not_awaited()
    assert "Cannot send welcome message" in caplog.text
    assert "Send Messages" in caplog.text


async def test_forbidden_edit_does_not_duplicate_policy(welcome, caplog):
    member, channel, _ = welcome
    await cmd_welcome.ensure_welcome_message(member.guild)
    channel.get_partial_message.return_value.edit.side_effect = denied()
    await cmd_welcome.ensure_welcome_message(member.guild)
    channel.send.assert_awaited_once()
    assert "Cannot edit welcome message" in caplog.text


async def test_join_with_closed_dms_gets_a_temporary_mention(welcome, caplog):
    member, channel, _ = welcome
    member.send.side_effect = denied()
    with caplog.at_level("INFO"):
        await discord_client.on_member_join(member)
    member.send.assert_awaited_once()
    assert "DMs closed" in caplog.text
    assert channel.send.await_count == 2
    policy, ping = channel.send.await_args_list
    assert "I Agree" in policy.kwargs["content"]
    assert member.mention in ping.args[0]
    assert ping.kwargs["delete_after"] == 3600
    assert ping.kwargs["allowed_mentions"].users == [member]


async def test_ping_failure_does_not_prevent_dm(welcome, caplog):
    member, channel, _ = welcome
    channel.send.side_effect = [MagicMock(id=987), denied()]
    await cmd_welcome.handle_member_join(member)
    assert "send welcome ping" in caplog.text
    member.send.assert_awaited_once()
    assert "<#123>" in member.send.await_args.args[0]


@pytest.mark.parametrize(("dm", "ping"), [(True, False), (False, True), (False, False)])
async def test_notifications_are_independent(welcome, dm, ping):
    member, channel, settings = welcome
    settings.update(welcome_dm_on_join=dm, welcome_ping_on_join=ping)
    await cmd_welcome.handle_member_join(member)
    assert channel.send.await_count == 1 + int(ping)
    assert member.send.await_count == int(dm)
    if dm:
        assert "<#123>" in member.send.await_args.args[0]


async def test_existing_member_skips_join(welcome):
    member, channel, _ = welcome
    member.get_role.return_value = member.guild.get_role(55)
    await cmd_welcome.handle_member_join(member)
    channel.send.assert_not_awaited()
    member.send.assert_not_awaited()


async def test_wrong_guild_channel_cannot_receive_welcome(welcome):
    member, channel, _ = welcome
    member.guild.get_channel.return_value = None
    channel.guild = MagicMock(id=99)
    cmd_welcome.base.DISCORD_CLIENT.fetch_channel = AsyncMock(return_value=channel)
    await cmd_welcome.handle_member_join(member)
    channel.send.assert_not_awaited()
    member.send.assert_not_awaited()


async def test_never_ask_members_to_accept_a_truncated_policy(welcome):
    member, channel, settings = welcome
    Path(settings["welcome_policy_file"]).write_text("x" * 2001, encoding="utf-8")
    await cmd_welcome.handle_member_join(member)
    channel.send.assert_not_awaited()
    member.send.assert_not_awaited()


@pytest.fixture
def click(welcome):
    member, _, _ = welcome
    inter = MagicMock(guild=member.guild, user=member, author=member)
    inter.component.custom_id = "welcome_agree:10"
    inter.response.send_message = AsyncMock()
    return inter


async def test_welcome_agree_grants_member_role(click):
    await discord_client.help_listener(click)
    click.user.add_roles.assert_awaited_once_with(click.guild.get_role(55), reason="Welcome policy accepted")
    assert "policy accepted" in click.response.send_message.await_args.args[0].lower()


async def test_welcome_agree_noop_if_already_has_role(click):
    click.user.roles = [click.guild.get_role(55)]
    await cmd_welcome.welcome_agree_listener(click)
    click.user.add_roles.assert_not_awaited()
    assert "already have" in click.response.send_message.await_args.args[0].lower()


@pytest.mark.parametrize("failure", ["hierarchy", "permission", "api"])
async def test_ungrantable_role_gives_private_explanation(click, failure):
    if failure == "permission":
        click.guild.me.guild_permissions.manage_roles = False
    elif failure == "hierarchy":
        click.guild.get_role(55).is_assignable.return_value = False
    else:
        click.user.add_roles.side_effect = denied()
    await cmd_welcome.welcome_agree_listener(click)
    assert click.user.add_roles.await_count == int(failure == "api")
    click.response.send_message.assert_awaited_once()
    reply = click.response.send_message.await_args
    assert reply.kwargs["ephemeral"]
    assert "moderator" in reply.args[0].lower()


async def test_reconnect_recovers_the_post_without_restarting_timers(monkeypatch, welcome):
    member, channel, settings = welcome
    monkeypatch.setattr(config, "GUILD_SETTINGS", {member.guild.id: settings})
    client = cmd_welcome.base.DISCORD_CLIENT
    client.get_guild.return_value = member.guild
    monkeypatch.setattr(discord_client, "DISCORD_CLIENT", client)
    monkeypatch.setattr(discord_client, "_BOT_READY", True)
    monkeypatch.setattr(discord_client.asyncio_default_executor, "install_enlarged_default_executor", MagicMock())
    load = AsyncMock()
    monkeypatch.setattr(discord_client.commands.cmd_timer, "load_timers", load)

    await discord_client.on_ready()
    channel.send.assert_awaited_once()
    load.assert_not_awaited()


async def test_joins_warn_when_everyone_cannot_see_the_policy(welcome, caplog):
    member, channel, _ = welcome
    channel.permissions_for.side_effect = lambda who: MagicMock(view_channel=who is not member.guild.default_role)
    await cmd_welcome.handle_member_join(member)
    assert "not visible to @everyone" in caplog.text
