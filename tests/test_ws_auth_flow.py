"""WebSocket ``/ws/accounts`` auth, ``login_auth``, and message handlers."""

from __future__ import annotations

import base64
from unittest.mock import MagicMock

import pytest
from starlette.testclient import TestClient

from roboToald.api.server import LoginAuthResult, _des_encrypt_credentials, app


def _make_key(guild_id: int = 1, discord_user_id: int = 99):
    key = MagicMock()
    key.guild_id = guild_id
    key.discord_user_id = discord_user_id
    return key


def _patch_ws_auth_ok(monkeypatch, guild_id: int = 1, discord_user_id: int = 99):
    from roboToald import config

    existing = config.GUILD_SETTINGS.get(guild_id, {})
    monkeypatch.setitem(config.GUILD_SETTINGS, guild_id, {**existing, "enable_sso": True})
    monkeypatch.setattr("roboToald.api.server.sso_model.is_ip_rate_limited", lambda *a, **k: False)
    monkeypatch.setattr("roboToald.api.server.sso_model.is_user_access_revoked", lambda *a, **k: False)
    k = _make_key(guild_id, discord_user_id)
    monkeypatch.setattr(
        "roboToald.api.server.sso_model.get_access_key_by_key", lambda access: k if access == "good" else None
    )

    async def fake_build_full_state(gid: int, uid: int):
        return {
            "acct": {
                "aliases": [],
                "tags": [],
                "characters": {},
                "last_login": None,
                "last_login_by": None,
                "active_character": None,
            }
        }

    monkeypatch.setattr("roboToald.api.server.ws_manager.build_full_state", fake_build_full_state)
    monkeypatch.setattr("roboToald.api.server.sso_model.create_audit_log", lambda **kw: None)


@pytest.fixture()
def client():
    with TestClient(app) as tc:
        yield tc


def test_ws_auth_happy_path_full_state(client, monkeypatch):
    _patch_ws_auth_ok(monkeypatch)
    with client.websocket_connect("/ws/accounts") as ws:
        ws.send_json({"type": "auth", "access_key": "good", "client_version": "2.0.0"})
        msg = ws.receive_json()
        assert msg["type"] == "full_state"
        assert msg["account_tree"] == {
            "acct": {
                "aliases": [],
                "tags": [],
                "characters": {},
                "last_login": None,
                "last_login_by": None,
                "active_character": None,
            }
        }
        assert msg["count"] == 1
        assert "dynamic_tag_zones" in msg
        assert "dynamic_tag_classes" in msg


def test_ws_auth_invalid_access_key(client, monkeypatch):
    monkeypatch.setattr("roboToald.api.server.sso_model.is_ip_rate_limited", lambda *a, **k: False)
    monkeypatch.setattr("roboToald.api.server.sso_model.get_access_key_by_key", lambda k: None)
    monkeypatch.setattr("roboToald.api.server.sso_model.create_audit_log", lambda **kw: None)
    with client.websocket_connect("/ws/accounts") as ws:
        ws.send_json({"type": "auth", "access_key": "bad", "client_version": "2.0.0"})
        msg = ws.receive_json()
        assert msg["type"] == "error"
        assert "access" in msg["detail"].lower() or "invalid" in msg["detail"].lower()


def test_ws_auth_rate_limited(client, monkeypatch):
    monkeypatch.setattr("roboToald.api.server.sso_model.is_ip_rate_limited", lambda *a, **k: True)
    with client.websocket_connect("/ws/accounts") as ws:
        ws.send_json({"type": "auth", "access_key": "good", "client_version": "2.0.0"})
        msg = ws.receive_json()
        assert msg["type"] == "error"


def test_ws_auth_revoked(client, monkeypatch):
    _patch_ws_auth_ok(monkeypatch)
    monkeypatch.setattr("roboToald.api.server.sso_model.is_user_access_revoked", lambda *a, **k: True)
    with client.websocket_connect("/ws/accounts") as ws:
        ws.send_json({"type": "auth", "access_key": "good", "client_version": "2.0.0"})
        msg = ws.receive_json()
        assert msg["type"] == "error"
        assert "revoked" in msg["detail"].lower()


def test_ws_auth_rejected_when_enable_sso_false(client, monkeypatch):
    from roboToald import config

    monkeypatch.setattr("roboToald.api.server.sso_model.is_ip_rate_limited", lambda *a, **k: False)
    k = _make_key(guild_id=501, discord_user_id=99)
    monkeypatch.setattr(
        "roboToald.api.server.sso_model.get_access_key_by_key", lambda access: k if access == "good" else None
    )
    monkeypatch.setattr("roboToald.api.server.sso_model.is_user_access_revoked", lambda *a, **k: False)
    audit: list[dict] = []
    monkeypatch.setattr("roboToald.api.server.sso_model.create_audit_log", lambda **kw: audit.append(kw))
    monkeypatch.setitem(config.GUILD_SETTINGS, 501, {"enable_sso": False})
    try:
        with client.websocket_connect("/ws/accounts") as ws:
            ws.send_json({"type": "auth", "access_key": "good", "client_version": "2.0.0"})
            msg = ws.receive_json()
            assert msg["type"] == "error"
            assert "authentication failed" in msg["detail"].lower()
    finally:
        config.GUILD_SETTINGS.pop(501, None)
    assert audit and audit[0]["details"] == "SSO disabled (WebSocket)"


def test_ws_login_auth_blocked_when_enable_sso_false_mid_session(client, monkeypatch):
    from roboToald import config

    _patch_ws_auth_ok(monkeypatch, guild_id=502)

    with client.websocket_connect("/ws/accounts") as ws:
        ws.send_json({"type": "auth", "access_key": "good", "client_version": "2.0.0"})
        assert ws.receive_json()["type"] == "full_state"
        monkeypatch.setitem(config.GUILD_SETTINGS, 502, {"enable_sso": False})
        ws.send_json({"type": "login_auth", "request_id": "req-disabled", "username": "tagname"})
        resp = ws.receive_json()
        assert resp["type"] == "login_auth_response"
        assert resp["request_id"] == "req-disabled"
        assert resp["status"] == 401
        assert resp["error"] == "Authentication failed"
    config.GUILD_SETTINGS.pop(502, None)


def test_ws_auth_min_client_version_rejected(client, monkeypatch):
    from roboToald import config

    _patch_ws_auth_ok(monkeypatch, guild_id=888)
    monkeypatch.setitem(
        config.GUILD_SETTINGS,
        888,
        {"min_client_version": "2.0.0", "client_update_message": "Please update your client", "enable_sso": True},
    )
    try:
        with client.websocket_connect("/ws/accounts") as ws:
            ws.send_json({"type": "auth", "access_key": "good", "client_version": "1.0.0"})
            msg = ws.receive_json()
            assert msg["type"] == "error"
            assert "update" in msg["detail"].lower() or "Please update" in msg["detail"]
    finally:
        config.GUILD_SETTINGS.pop(888, None)


def test_ws_auth_client_settings_rejected(client, monkeypatch):
    from roboToald import config

    _patch_ws_auth_ok(monkeypatch, guild_id=889)
    monkeypatch.setitem(config.GUILD_SETTINGS, 889, {"require_log": True, "enable_sso": True})
    try:
        with client.websocket_connect("/ws/accounts") as ws:
            ws.send_json(
                {
                    "type": "auth",
                    "access_key": "good",
                    "client_version": "2.0.0",
                    "client_settings": {"log_enabled": False},
                }
            )
            msg = ws.receive_json()
            assert msg["type"] == "error"
            assert "log" in msg["detail"].lower()
    finally:
        config.GUILD_SETTINGS.pop(889, None)


def test_ws_auth_bad_json_first_message(client, monkeypatch):
    monkeypatch.setattr("roboToald.api.server.sso_model.is_ip_rate_limited", lambda *a, **k: False)
    with client.websocket_connect("/ws/accounts") as ws:
        ws.send_text("{not json")
        msg = ws.receive_json()
        assert msg["type"] == "error"


def test_ws_auth_missing_access_key(client, monkeypatch):
    monkeypatch.setattr("roboToald.api.server.sso_model.is_ip_rate_limited", lambda *a, **k: False)
    with client.websocket_connect("/ws/accounts") as ws:
        ws.send_json({"type": "auth", "client_version": "2.0.0"})
        msg = ws.receive_json()
        assert msg["type"] == "error"
        assert "auth" in msg["detail"].lower()


def test_ws_ping_pong(client, monkeypatch):
    _patch_ws_auth_ok(monkeypatch)
    with client.websocket_connect("/ws/accounts") as ws:
        ws.send_json({"type": "auth", "access_key": "good", "client_version": "2.0.0"})
        assert ws.receive_json()["type"] == "full_state"
        ws.send_json({"type": "ping"})
        pong = ws.receive_json()
        assert pong == {"type": "pong"}


def test_ws_login_auth_success_encrypted_credentials(client, monkeypatch):
    _patch_ws_auth_ok(monkeypatch)

    def fake_perform(**kwargs):
        return LoginAuthResult(success=True, real_user="realu", real_pass="realp")

    monkeypatch.setattr("roboToald.api.server._perform_login_auth", fake_perform)

    with client.websocket_connect("/ws/accounts") as ws:
        ws.send_json({"type": "auth", "access_key": "good", "client_version": "2.0.0"})
        assert ws.receive_json()["type"] == "full_state"
        ws.send_json({"type": "login_auth", "request_id": "req-1", "username": "tagname"})
        resp = ws.receive_json()
        assert resp["type"] == "login_auth_response"
        assert resp["request_id"] == "req-1"
        assert resp["real_user"] == "realu"
        raw = base64.b64decode(resp["encrypted_credentials"])
        assert raw == _des_encrypt_credentials("realu", "realp")
        assert "notes" not in resp


def test_ws_login_auth_success_includes_notes(client, monkeypatch):
    _patch_ws_auth_ok(monkeypatch)
    notes = {"account": "Shared bot", "characters": {"Zzzz": "Kael factioned"}}

    def fake_perform(**kwargs):
        return LoginAuthResult(success=True, real_user="realu", real_pass="realp", notes=notes)

    monkeypatch.setattr("roboToald.api.server._perform_login_auth", fake_perform)

    with client.websocket_connect("/ws/accounts") as ws:
        ws.send_json({"type": "auth", "access_key": "good", "client_version": "2.0.0"})
        assert ws.receive_json()["type"] == "full_state"
        ws.send_json({"type": "login_auth", "request_id": "req-1", "username": "tagname"})
        resp = ws.receive_json()
        assert resp["real_user"] == "realu"
        assert resp["notes"] == notes


def test_ws_login_auth_missing_fields(client, monkeypatch):
    _patch_ws_auth_ok(monkeypatch)
    with client.websocket_connect("/ws/accounts") as ws:
        ws.send_json({"type": "auth", "access_key": "good", "client_version": "2.0.0"})
        assert ws.receive_json()["type"] == "full_state"
        ws.send_json({"type": "login_auth", "request_id": "r1"})
        resp = ws.receive_json()
        assert resp["type"] == "login_auth_response"
        assert resp["request_id"] == "r1"
        assert resp["status"] == 400
        assert "Missing" in resp.get("error", "")


@pytest.mark.parametrize("request_id", [None, "", 42], ids=["absent", "empty", "non-string"])
def test_ws_login_auth_without_usable_request_id_gets_no_reply(client, monkeypatch, request_id):
    _patch_ws_auth_ok(monkeypatch)
    with client.websocket_connect("/ws/accounts") as ws:
        ws.send_json({"type": "auth", "access_key": "good", "client_version": "2.0.0"})
        assert ws.receive_json()["type"] == "full_state"
        msg = {"type": "login_auth", "username": "tagname"}
        if request_id is not None:
            msg["request_id"] = request_id
        ws.send_json(msg)
        ws.send_json({"type": "ping"})
        assert ws.receive_json() == {"type": "pong"}


def test_ws_login_auth_account_not_found(client, monkeypatch):
    _patch_ws_auth_ok(monkeypatch)

    def fake_perform(**kwargs):
        return LoginAuthResult(success=False, error_detail="Character not found", error_status=400)

    monkeypatch.setattr("roboToald.api.server._perform_login_auth", fake_perform)
    with client.websocket_connect("/ws/accounts") as ws:
        ws.send_json({"type": "auth", "access_key": "good", "client_version": "2.0.0"})
        assert ws.receive_json()["type"] == "full_state"
        ws.send_json({"type": "login_auth", "request_id": "r2", "username": "nope"})
        resp = ws.receive_json()
        assert resp["type"] == "login_auth_response"
        assert resp["status"] == 400
        assert resp["error"] == "Character not found"


def test_ws_login_auth_rbac_denied(client, monkeypatch):
    _patch_ws_auth_ok(monkeypatch)

    def fake_perform(**kwargs):
        return LoginAuthResult(success=False, error_detail="Authentication failed", error_status=401)

    monkeypatch.setattr("roboToald.api.server._perform_login_auth", fake_perform)
    with client.websocket_connect("/ws/accounts") as ws:
        ws.send_json({"type": "auth", "access_key": "good", "client_version": "2.0.0"})
        assert ws.receive_json()["type"] == "full_state"
        ws.send_json({"type": "login_auth", "request_id": "r3", "username": "x"})
        resp = ws.receive_json()
        assert resp["status"] == 401


def test_ws_login_auth_tag_empty(client, monkeypatch):
    _patch_ws_auth_ok(monkeypatch)

    def fake_perform(**kwargs):
        return LoginAuthResult(
            success=False,
            error_detail="Tag is empty (possibly temporarily, due to inactivity requirements)",
            error_status=410,
        )

    monkeypatch.setattr("roboToald.api.server._perform_login_auth", fake_perform)
    with client.websocket_connect("/ws/accounts") as ws:
        ws.send_json({"type": "auth", "access_key": "good", "client_version": "2.0.0"})
        assert ws.receive_json()["type"] == "full_state"
        ws.send_json({"type": "login_auth", "request_id": "r4", "username": "tag"})
        resp = ws.receive_json()
        assert resp["status"] == 410


def test_ws_heartbeat_updates_session(client, monkeypatch):
    from types import SimpleNamespace

    _patch_ws_auth_ok(monkeypatch)
    calls: dict[str, list] = {"heartbeat_and_session": [], "notify": []}

    acc = SimpleNamespace(id=7, real_user="u")

    def fake_find_char(gid, name):
        assert gid == 1
        assert name == "Hero"
        return acc

    monkeypatch.setattr("roboToald.api.server.sso_model.find_account_by_character", fake_find_char)
    monkeypatch.setattr("roboToald.api.server.user_has_access_to_accounts", lambda *a, **k: [acc])

    def hbs(account_id, guild_id, character_name, discord_user_id, login_by=None):
        calls["heartbeat_and_session"].append((account_id, guild_id, character_name, discord_user_id, login_by))

    monkeypatch.setattr("roboToald.api.server.sso_model.heartbeat_and_session", hbs)

    async def notify(gid, immediate=False):
        calls["notify"].append((gid, immediate))

    monkeypatch.setattr("roboToald.api.server.ws_manager.notify_guild_async", notify)

    with client.websocket_connect("/ws/accounts") as ws:
        ws.send_json({"type": "auth", "access_key": "good", "client_version": "2.0.0"})
        assert ws.receive_json()["type"] == "full_state"
        ws.send_json({"type": "heartbeat", "character_name": "Hero"})
        import time

        time.sleep(0.1)
    assert calls["heartbeat_and_session"] == [(7, 1, "Hero", 99, None)]
    assert calls["notify"] == [(1, False)]


def test_ws_update_location_updates_character(client, monkeypatch):
    from types import SimpleNamespace

    _patch_ws_auth_ok(monkeypatch)
    acc = SimpleNamespace(id=3, real_user="u")
    monkeypatch.setattr(
        "roboToald.api.server.sso_model.find_account_by_character", lambda g, n: acc if n == "Zed" else None
    )
    monkeypatch.setattr("roboToald.api.server.user_has_access_to_accounts", lambda *a, **k: [acc])
    monkeypatch.setattr("roboToald.api.server.sso_model.heartbeat_and_session", lambda *a, **k: None)

    uac_calls: list[dict] = []

    def fake_uac(**kw):
        uac_calls.append(kw)
        return True

    monkeypatch.setattr("roboToald.api.server.sso_model.update_account_character", fake_uac)
    monkeypatch.setattr("roboToald.api.server.sso_model.mark_key_from_park_zone", lambda *a, **k: False)

    async def notify(gid, immediate=False):
        pass

    monkeypatch.setattr("roboToald.api.server.ws_manager.notify_guild_async", notify)

    with client.websocket_connect("/ws/accounts") as ws:
        ws.send_json({"type": "auth", "access_key": "good", "client_version": "2.0.0"})
        assert ws.receive_json()["type"] == "full_state"
        ws.send_json(
            {
                "type": "update_location",
                "character_name": "Zed",
                "bind_location": "PoK",
                "park_location": "veeshan",
                "level": 60,
                "items": {"seb": True, "vp": None, "st": False},
            }
        )
        import time

        time.sleep(0.05)
    assert len(uac_calls) == 1
    assert uac_calls[0]["guild_id"] == 1
    assert uac_calls[0]["name"] == "Zed"
    assert uac_calls[0]["bind_location"] == "PoK"
    assert uac_calls[0]["park_location"] == "veeshan"
    assert uac_calls[0]["level"] == 60
    assert uac_calls[0]["key_seb"] is True
    assert uac_calls[0]["key_vp"] is None
    assert uac_calls[0]["key_st"] is False


def test_ws_update_location_drops_invalid_fields(client, monkeypatch):
    from types import SimpleNamespace

    _patch_ws_auth_ok(monkeypatch)
    acc = SimpleNamespace(id=3, real_user="u")
    monkeypatch.setattr("roboToald.api.server.sso_model.find_account_by_character", lambda g, n: acc)
    monkeypatch.setattr("roboToald.api.server.user_has_access_to_accounts", lambda *a, **k: [acc])
    monkeypatch.setattr("roboToald.api.server.sso_model.heartbeat_and_session", lambda *a, **k: None)
    uac_calls: list[dict] = []
    monkeypatch.setattr(
        "roboToald.api.server.sso_model.update_account_character", lambda **kw: uac_calls.append(kw) or True
    )
    park_seen: list = []
    monkeypatch.setattr(
        "roboToald.api.server.sso_model.mark_key_from_park_zone", lambda g, n, park: park_seen.append(park) or False
    )

    async def notify(gid, immediate=False):
        pass

    monkeypatch.setattr("roboToald.api.server.ws_manager.notify_guild_async", notify)

    with client.websocket_connect("/ws/accounts") as ws:
        ws.send_json({"type": "auth", "access_key": "good", "client_version": "2.0.0"})
        assert ws.receive_json()["type"] == "full_state"
        ws.send_json(
            {
                "type": "update_location",
                "character_name": "Zed",
                "bind_location": "x" * 65,
                "park_location": {"zone": "veeshan"},
                "level": True,
                "items": {"seb": "yes", "vp": 1, "st": True, "pearl": "lots", "peridot": -1, "mb3": 10**9, "mb4": 2},
            }
        )
        ws.send_json({"type": "ping"})
        assert ws.receive_json() == {"type": "pong"}

    kw = uac_calls[0]
    assert (kw["bind_location"], kw["park_location"], kw["level"]) == (None, None, None)
    assert kw["key_st"] is True
    assert kw["item_mb4"] == 2
    for dropped in ("key_seb", "key_vp", "item_pearl", "item_peridot", "item_mb3"):
        assert dropped not in kw
    assert park_seen == [None]


def test_level_value_accepts_a_finite_number_and_drops_the_rest():
    from roboToald.api import server

    assert server._level_value(60) == 60
    assert server._level_value(60.5) == 60.5
    assert server._level_value(1.0) == 1.0
    for bad in (True, False, None, "60", 0, 256, 0.5, float("nan"), float("inf"), float("-inf")):
        assert server._level_value(bad) is None


def test_ws_update_location_stores_a_fractional_level(client, monkeypatch):
    from types import SimpleNamespace

    _patch_ws_auth_ok(monkeypatch)
    acc = SimpleNamespace(id=3, real_user="u")
    monkeypatch.setattr("roboToald.api.server.sso_model.find_account_by_character", lambda g, n: acc)
    monkeypatch.setattr("roboToald.api.server.user_has_access_to_accounts", lambda *a, **k: [acc])
    monkeypatch.setattr("roboToald.api.server.sso_model.heartbeat_and_session", lambda *a, **k: None)
    uac_calls: list[dict] = []
    monkeypatch.setattr(
        "roboToald.api.server.sso_model.update_account_character", lambda **kw: uac_calls.append(kw) or True
    )
    monkeypatch.setattr("roboToald.api.server.sso_model.mark_key_from_park_zone", lambda *a, **k: False)

    async def notify(gid, immediate=False):
        pass

    monkeypatch.setattr("roboToald.api.server.ws_manager.notify_guild_async", notify)

    with client.websocket_connect("/ws/accounts") as ws:
        ws.send_json({"type": "auth", "access_key": "good", "client_version": "2.0.0"})
        assert ws.receive_json()["type"] == "full_state"
        ws.send_json({"type": "update_location", "character_name": "Zed", "level": 60.25})
        ws.send_json({"type": "ping"})
        assert ws.receive_json() == {"type": "pong"}

    assert uac_calls[0]["level"] == 60.25


def test_ws_max_message_size_fits_the_largest_inventory_upload():
    import json

    from roboToald.api import server

    worst_case = {
        "type": "update_inventory",
        "character_name": "X" * 64,
        "inventory": "\t" * server.MAX_INVENTORY_TEXT_BYTES,
    }
    assert len(json.dumps(worst_case).encode("utf-8")) <= server.WS_MAX_MESSAGE_BYTES
    assert server.WS_MAX_MESSAGE_BYTES < 1.1 * 1024 * 1024


def test_run_api_server_passes_ws_max_size(monkeypatch):
    import threading

    from roboToald.api import server

    captured: dict = {}
    monkeypatch.setattr(server.uvicorn, "run", lambda **kw: captured.update(kw))
    started = threading.Event()

    class _InlineThread:
        def __init__(self, target, daemon):
            self._target = target

        def start(self):
            self._target()
            started.set()

    monkeypatch.setattr(server.threading, "Thread", _InlineThread)
    server.run_api_server(MagicMock(), None, None, "127.0.0.1", 0)
    assert started.is_set()
    assert captured["ws_max_size"] == server.WS_MAX_MESSAGE_BYTES


def test_ws_update_location_items_overrides_keys(client, monkeypatch):
    from types import SimpleNamespace

    _patch_ws_auth_ok(monkeypatch)
    acc = SimpleNamespace(id=3, real_user="u")
    monkeypatch.setattr(
        "roboToald.api.server.sso_model.find_account_by_character", lambda g, n: acc if n == "Zed" else None
    )
    monkeypatch.setattr("roboToald.api.server.user_has_access_to_accounts", lambda *a, **k: [acc])
    monkeypatch.setattr("roboToald.api.server.sso_model.heartbeat_and_session", lambda *a, **k: None)

    uac_calls: list[dict] = []

    def fake_uac(**kw):
        uac_calls.append(kw)
        return True

    monkeypatch.setattr("roboToald.api.server.sso_model.update_account_character", fake_uac)
    monkeypatch.setattr("roboToald.api.server.sso_model.mark_key_from_park_zone", lambda *a, **k: False)

    async def notify(gid, immediate=False):
        pass

    monkeypatch.setattr("roboToald.api.server.ws_manager.notify_guild_async", notify)

    with client.websocket_connect("/ws/accounts") as ws:
        ws.send_json({"type": "auth", "access_key": "good", "client_version": "2.0.0"})
        assert ws.receive_json()["type"] == "full_state"
        ws.send_json(
            {
                "type": "update_location",
                "character_name": "Zed",
                "keys": {"seb": False, "vp": True},
                "items": {"seb": True, "void": True},
            }
        )
        import time

        time.sleep(0.05)
    assert len(uac_calls) == 1
    assert uac_calls[0]["key_seb"] is True
    assert uac_calls[0]["key_vp"] is True
    assert uac_calls[0]["item_void"] is True


def _patch_update_inventory(monkeypatch, *, access: bool = True) -> list[dict]:
    from types import SimpleNamespace

    _patch_ws_auth_ok(monkeypatch)
    acc = SimpleNamespace(id=3, real_user="u")
    monkeypatch.setattr(
        "roboToald.api.server.sso_model.find_account_by_character", lambda g, n: acc if n == "Zed" else None
    )
    monkeypatch.setattr("roboToald.api.server.user_has_access_to_accounts", lambda *a, **k: [acc] if access else [])

    uac_calls: list[dict] = []

    def fake_uac(**kw):
        uac_calls.append(kw)
        return True

    monkeypatch.setattr("roboToald.api.server.sso_model.update_account_character", fake_uac)

    async def notify(gid, immediate=False):
        pass

    monkeypatch.setattr("roboToald.api.server.ws_manager.notify_guild_async", notify)
    return uac_calls


_INVENTORY_EXPORT = "Location\tName\tID\tCount\tSlots\nPrimary\tTrakanon Idol\t1\t1\t5\nGeneral1\tPearl\t2\t4\t5\n"


def _send_after_auth(client, message: dict) -> None:
    import time

    with client.websocket_connect("/ws/accounts") as ws:
        ws.send_json({"type": "auth", "access_key": "good", "client_version": "2.0.0"})
        assert ws.receive_json()["type"] == "full_state"
        ws.send_json(message)
        time.sleep(0.05)


def test_ws_update_inventory_sets_items(client, monkeypatch):
    uac_calls = _patch_update_inventory(monkeypatch)
    _send_after_auth(client, {"type": "update_inventory", "character_name": "Zed", "inventory": _INVENTORY_EXPORT})
    assert len(uac_calls) == 1
    assert uac_calls[0]["name"] == "Zed"
    assert uac_calls[0]["key_seb"] is True
    assert uac_calls[0]["item_pearl"] == 4
    assert uac_calls[0]["key_vp"] is False
    assert "level" not in uac_calls[0]


def test_ws_update_inventory_without_access_is_ignored(client, monkeypatch):
    uac_calls = _patch_update_inventory(monkeypatch, access=False)
    _send_after_auth(client, {"type": "update_inventory", "character_name": "Zed", "inventory": _INVENTORY_EXPORT})
    assert uac_calls == []


def test_ws_update_inventory_unparseable_is_ignored(client, monkeypatch):
    uac_calls = _patch_update_inventory(monkeypatch)
    _send_after_auth(client, {"type": "update_inventory", "character_name": "Zed", "inventory": "garbage"})
    assert uac_calls == []


def test_ws_update_location_ignores_inventory_field(client, monkeypatch):
    uac_calls = _patch_update_inventory(monkeypatch)
    monkeypatch.setattr("roboToald.api.server.sso_model.heartbeat_and_session", lambda *a, **k: None)
    monkeypatch.setattr("roboToald.api.server.sso_model.mark_key_from_park_zone", lambda *a, **k: False)
    _send_after_auth(
        client,
        {"type": "update_location", "character_name": "Zed", "inventory": _INVENTORY_EXPORT, "items": {"pearl": 2}},
    )
    assert len(uac_calls) == 1
    assert uac_calls[0]["item_pearl"] == 2
    assert "key_seb" not in uac_calls[0]


def test_ws_json_decode_error_in_message_loop_ignored(client, monkeypatch):
    _patch_ws_auth_ok(monkeypatch)
    with client.websocket_connect("/ws/accounts") as ws:
        ws.send_json({"type": "auth", "access_key": "good", "client_version": "2.0.0"})
        assert ws.receive_json()["type"] == "full_state"
        ws.send_text("not-json")
        ws.send_json({"type": "ping"})
        assert ws.receive_json() == {"type": "pong"}
