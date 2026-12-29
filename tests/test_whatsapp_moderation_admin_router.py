import asyncio
import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlencode

import pytest
from fastapi import FastAPI

from app.routers import AdminWhatsappUsageRouter as router_mod

ADMIN = {"uid": "admin1", "super_admin": True}


class _Resp:
    def __init__(self, status_code, raw, headers):
        self.status_code = status_code
        self.raw = raw
        self.headers = headers

    def json(self):
        return json.loads(self.raw)


class _Client:
    def __init__(self, app, user):
        self.app, self.user = app, user

    def _call(self, method, path, params=None, body=None):
        raw = json.dumps(body).encode() if body is not None else b""
        sent, out = [False], {"body": b"", "headers": {}}

        async def receive():
            if not sent[0]:
                sent[0] = True
                return {"type": "http.request", "body": raw, "more_body": False}
            await asyncio.Event().wait()

        async def send(msg):
            if msg["type"] == "http.response.start":
                out["status"] = msg["status"]
                out["headers"] = {k.decode(): v.decode() for k, v in msg["headers"]}
            elif msg["type"] == "http.response.body":
                out["body"] += msg.get("body", b"")

        state = {"user": self.user} if self.user is not None else {}
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "path": path,
            "raw_path": path.encode(),
            "query_string": urlencode(params or {}).encode(),
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(raw)).encode()),
            ],
            "client": ("127.0.0.1", 1),
            "server": ("test", 80),
            "state": state,
        }
        asyncio.run(self.app(scope, receive, send))
        return _Resp(out["status"], out["body"], out["headers"])

    def get(self, path, params=None):
        return self._call("GET", path, params)

    def put(self, path, json=None):
        return self._call("PUT", path, None, json)

    def patch(self, path, json=None):
        return self._call("PATCH", path, None, json)


@pytest.fixture
def env():
    ns = SimpleNamespace()
    app = FastAPI()
    app.include_router(router_mod.adminWhatsappUsageRouter)
    with patch.object(router_mod, "mod_repo") as mod_repo, \
         patch.object(router_mod, "usage_repo") as usage_repo:
        ns.mod_repo = mod_repo
        ns.usage_repo = usage_repo
        ns.client = _Client(app, ADMIN)
        ns.as_user = lambda user: _Client(app, user)
        yield ns


def test_unauthenticated_gets_401(env):
    r = env.as_user(None).get("/admin/whatsapp/moderation/events")
    assert r.status_code == 401
    env.mod_repo.list_events.assert_not_called()


def test_non_super_admin_gets_403(env):
    r = env.as_user({"uid": "seller1", "super_admin": False}).get("/admin/whatsapp/moderation/mutes")
    assert r.status_code == 403
    env.mod_repo.list_active_mutes.assert_not_called()


def test_list_moderation_events_forwards_filters(env):
    now = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
    env.mod_repo.list_events.return_value = {
        "items": [{"created_at": now, "category": "abuse_severe", "phone_masked": "***3704"}],
        "total": 1,
        "page": 2,
        "page_size": 20,
    }
    r = env.client.get(
        "/admin/whatsapp/moderation/events",
        params={"page": 2, "page_size": 20, "group_id": "g1", "category": "abuse_severe"},
    )
    assert r.status_code == 200
    env.mod_repo.list_events.assert_called_once_with(
        page=2, page_size=20, group_id="g1", category="abuse_severe"
    )
    assert r.json()["body"]["items"][0]["created_at"].endswith("+00:00")


def test_list_moderation_mutes(env):
    env.mod_repo.list_active_mutes.return_value = [{"phone_e164": "+5217779313704", "group_id": "g1"}]
    r = env.client.get("/admin/whatsapp/moderation/mutes", params={"group_id": "g1"})
    assert r.status_code == 200
    env.mod_repo.list_active_mutes.assert_called_once_with(group_id="g1")
    assert len(r.json()["body"]) == 1


@pytest.mark.parametrize(
    "action,payload,expected_kwargs",
    [
        ("unmute", {"action": "unmute", "group_id": "g1"}, {"clear_mute": True, "clear_strikes": True, "group_id": "g1", "actor_uid": "admin1"}),
        ("block", {"action": "block", "group_id": "g1"}, {"bot_blocked": True, "group_id": "g1", "actor_uid": "admin1"}),
        ("unblock", {"action": "unblock"}, {"bot_blocked": False, "group_id": None, "actor_uid": "admin1"}),
    ],
)
def test_put_phone_moderation_actions(env, action, payload, expected_kwargs):
    env.mod_repo.set_phone_mute.return_value = {"phone_e164": "+5217779313704", "action": action}
    r = env.client.put("/admin/whatsapp/moderation/phones/+5217779313704", json=payload)
    assert r.status_code == 200
    env.mod_repo.set_phone_mute.assert_called_once_with("+5217779313704", **expected_kwargs)


def test_put_phone_moderation_mute_audio_sets_future_expiry(env):
    env.mod_repo.set_phone_mute.return_value = {"phone_e164": "+5217779313704"}
    r = env.client.put(
        "/admin/whatsapp/moderation/phones/7779313704",
        json={"action": "mute_audio", "seconds": 3600, "group_id": "g1"},
    )
    assert r.status_code == 200
    args, kwargs = env.mod_repo.set_phone_mute.call_args
    assert args[0] == "+527779313704"
    assert isinstance(kwargs["muted_until"], datetime)
    assert kwargs["group_id"] == "g1"
    assert kwargs["actor_uid"] == "admin1"


def test_put_phone_moderation_rejects_invalid_phone(env):
    r = env.client.put("/admin/whatsapp/moderation/phones/abc", json={"action": "unmute"})
    assert r.status_code == 400
    env.mod_repo.set_phone_mute.assert_not_called()


def test_get_and_patch_moderation_rules(env):
    env.mod_repo.get_rules.return_value = {
        "severe_terms": ["puto"],
        "casual_terms": ["no mames"],
        "non_lexical_tokens": ["ah"],
    }
    env.mod_repo.set_rules.return_value = {
        "severe_terms": ["puto", "amenaza"],
        "casual_terms": ["no mames"],
        "non_lexical_tokens": ["ah"],
    }
    r_get = env.client.get("/admin/whatsapp/moderation/rules")
    assert r_get.status_code == 200
    assert r_get.json()["body"]["severe_terms"] == ["puto"]

    r_patch = env.client.patch(
        "/admin/whatsapp/moderation/rules",
        json={"severe_terms": ["puto", "amenaza"]},
    )
    assert r_patch.status_code == 200
    env.mod_repo.set_rules.assert_called_once_with(
        {"severe_terms": ["puto", "amenaza"]}, "admin1"
    )
    assert r_patch.json()["body"]["severe_terms"] == ["puto", "amenaza"]


def test_patch_settings_allows_clearing_nullable_audio_caps_and_rejects_zero_cost(env):
    env.usage_repo.get_settings.return_value = {
        "daily_audio_seconds_cap": 3600,
        "daily_audio_cost_cap": 5.0,
        "shadow_all": False,
    }
    env.usage_repo.update_settings.return_value = {
        "daily_audio_seconds_cap": None,
        "daily_audio_cost_cap": None,
        "shadow_all": False,
    }
    r = env.client.patch(
        "/admin/whatsapp/settings",
        json={
            "daily_audio_seconds_cap": None,
            "daily_audio_cost_cap": None,
            "shadow_all": None,
        },
    )
    assert r.status_code == 200
    env.usage_repo.update_settings.assert_called_once_with(
        {"daily_audio_seconds_cap": None, "daily_audio_cost_cap": None}
    )

    r_zero = env.client.patch(
        "/admin/whatsapp/settings",
        json={"daily_audio_cost_cap": 0},
    )
    assert r_zero.status_code == 422
