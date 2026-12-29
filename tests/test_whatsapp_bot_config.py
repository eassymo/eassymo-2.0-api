from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from app.repositories import WhatsappBotConfigRepository as config_repo
from app.repositories import WhatsappUsageRepository as usage_repo
from app.routers import AdminWhatsappUsageRouter as router_mod
from app.services import WhatsappBotConfig as svc


@pytest.fixture(autouse=True)
def _reset_cache():
    svc.clear_bot_config_cache()
    yield
    svc.clear_bot_config_cache()


class _InMemoryCol:
    """Tiny dict-backed Mongo collection supporting find_one and update_one ($set/$unset)."""

    def __init__(self):
        self.docs = {}

    def find_one(self, flt):
        doc = self.docs.get(flt["_id"])
        return dict(doc) if doc is not None else None

    def update_one(self, flt, update, upsert=False):
        key = flt["_id"]
        if key not in self.docs:
            if not upsert:
                return
            self.docs[key] = {"_id": key}
        doc = self.docs[key]
        for k, v in (update.get("$set") or {}).items():
            doc[k] = v
        for k in (update.get("$unset") or {}):
            doc.pop(k, None)


# --- Defaults, precedence, clamping ----------------------------------------

def test_defaults_when_no_docs_exist():
    col = _InMemoryCol()
    with patch.object(config_repo, "_col", return_value=col):
        cfg = svc.bot_config("g1")
    assert cfg == svc.BotConfig(transcription_mode="off", audio_max_seconds=120)


def test_global_override_and_store_override_precedence():
    col = _InMemoryCol()
    col.docs["global"] = {"_id": "global", "transcription_mode": "shadow", "audio_max_seconds": 90}
    col.docs["group:g1"] = {"_id": "group:g1", "transcription_mode": "on"}
    with patch.object(config_repo, "_col", return_value=col):
        assert svc.bot_config() == svc.BotConfig(transcription_mode="shadow", audio_max_seconds=90)
        assert svc.bot_config("g2") == svc.BotConfig(transcription_mode="shadow", audio_max_seconds=90)
        assert svc.bot_config("g1") == svc.BotConfig(transcription_mode="on", audio_max_seconds=90)


def test_clamps_audio_max_seconds_and_normalizes_unknown_mode():
    col = _InMemoryCol()
    col.docs["global"] = {"_id": "global", "transcription_mode": "unknown_mode", "audio_max_seconds": 5}
    col.docs["group:g1"] = {"_id": "group:g1", "audio_max_seconds": 999}
    with patch.object(config_repo, "_col", return_value=col):
        assert svc.bot_config() == svc.BotConfig(transcription_mode="off", audio_max_seconds=10)
        assert svc.bot_config("g1") == svc.BotConfig(transcription_mode="off", audio_max_seconds=300)


def test_store_put_none_unsets_override_so_global_wins():
    col = _InMemoryCol()
    with patch.object(config_repo, "_col", return_value=col), \
         patch.object(usage_repo, "write_audit") as audit:
        svc.set_global_bot_config({"transcription_mode": "shadow", "audio_max_seconds": 150}, "admin1")
        view = svc.set_group_bot_config("g1", {"transcription_mode": "on", "audio_max_seconds": 60}, "admin1")
        assert view["effective"]["transcription_mode"] == "on"
        assert view["effective"]["audio_max_seconds"] == 60
        assert view["override"] == {"transcription_mode": "on", "audio_max_seconds": 60}
        # Setting transcription_mode=None removes only that override field.
        view2 = svc.set_group_bot_config("g1", {"transcription_mode": None}, "admin1")
        assert view2["effective"]["transcription_mode"] == "shadow"
        assert view2["effective"]["audio_max_seconds"] == 60
        assert view2["override"] == {"audio_max_seconds": 60}
        assert "transcription_mode" not in col.docs["group:g1"]
        assert audit.call_count == 3


def test_writes_clamp_audit_and_invalidate_cache():
    col = _InMemoryCol()
    with patch.object(config_repo, "_col", return_value=col), \
         patch.object(usage_repo, "write_audit") as audit:
        # Warm cache with defaults
        assert svc.bot_config("g1").transcription_mode == "off"

        # Mutate DB directly: cache should still serve old value until TTL or write
        col.docs["global"] = {"_id": "global", "transcription_mode": "shadow"}
        assert svc.bot_config("g1").transcription_mode == "off"

        # Write via service: clamps, audits before/after, and invalidates cache
        svc.set_global_bot_config({"transcription_mode": "on", "audio_max_seconds": 999}, "admin1")
        assert svc.bot_config("g1") == svc.BotConfig(transcription_mode="on", audio_max_seconds=300)

        actor, action, target, before, after = audit.call_args[0]
        assert actor == "admin1"
        assert action == "bot_config.update"
        assert target == "global"
        assert before == {"transcription_mode": "shadow"}
        assert after == {"transcription_mode": "on", "audio_max_seconds": 300}

        # Group override write also clamps low values and audits target=group_id
        svc.set_group_bot_config("g1", {"audio_max_seconds": 5, "transcription_mode": "bogus"}, "admin2")
        assert svc.bot_config("g1") == svc.BotConfig(transcription_mode="off", audio_max_seconds=10)
        actor, action, target, before, after = audit.call_args[0]
        assert actor == "admin2"
        assert action == "bot_config.update"
        assert target == "g1"
        assert before == {}
        assert after == {"transcription_mode": "off", "audio_max_seconds": 10}


def test_cache_expires_after_ttl():
    col = _InMemoryCol()
    clock = [100.0]
    with patch.object(config_repo, "_col", return_value=col), \
         patch.object(svc.time, "monotonic", side_effect=lambda: clock[0]):
        assert svc.bot_config("g1").transcription_mode == "off"
        col.docs["global"] = {"_id": "global", "transcription_mode": "shadow"}
        clock[0] = 120.0
        assert svc.bot_config("g1").transcription_mode == "off"
        clock[0] = 131.0
        assert svc.bot_config("g1").transcription_mode == "shadow"


def test_repo_strips_id_and_updated_at():
    col = _InMemoryCol()
    with patch.object(config_repo, "_col", return_value=col), \
         patch.object(usage_repo, "write_audit"):
        out = config_repo.set_global({"transcription_mode": "on"}, "admin1")
    assert out == {"transcription_mode": "on"}
    assert "_id" not in out
    assert "updated_at" not in out
    assert "updated_at" in col.docs["global"]


def test_db_exception_logs_warning_and_returns_defaults(caplog):
    col = MagicMock()
    col.find_one.side_effect = RuntimeError("mongo unreachable")
    with patch.object(config_repo, "_col", return_value=col), \
         caplog.at_level("WARNING", logger="app.services.WhatsappBotConfig"):
        cfg = svc.bot_config("g1")
    assert cfg == svc.BotConfig(transcription_mode="off", audio_max_seconds=120)
    assert any("bot_config" in r.getMessage().lower() for r in caplog.records)


# --- Admin router auth & CRUD ----------------------------------------------

def _make_app(user):
    app = FastAPI()

    @app.middleware("http")
    async def inject_user(request: Request, call_next):
        if user is not None:
            request.state.user = user
        return await call_next(request)

    app.include_router(router_mod.adminWhatsappUsageRouter)
    return app


def test_admin_bot_config_routes_require_auth_and_super_admin():
    unauth = TestClient(_make_app(None))
    non_admin = TestClient(_make_app({"uid": "u1", "super_admin": False}))
    for method, path, payload in [
        ("GET", "/admin/whatsapp/bot-config", None),
        ("PATCH", "/admin/whatsapp/bot-config", {"transcription_mode": "shadow"}),
        ("GET", "/admin/whatsapp/stores/g1/bot-config", None),
        ("PUT", "/admin/whatsapp/stores/g1/bot-config", {"transcription_mode": "on"}),
    ]:
        r_unauth = unauth.request(method, path, json=payload)
        assert r_unauth.status_code == 401, f"{method} {path} expected 401, got {r_unauth.status_code}"
        r_forbid = non_admin.request(method, path, json=payload)
        assert r_forbid.status_code == 403, f"{method} {path} expected 403, got {r_forbid.status_code}"


def test_admin_bot_config_crud_endpoints():
    col = _InMemoryCol()
    client = TestClient(_make_app({"uid": "admin1", "super_admin": True}))
    with patch.object(config_repo, "_col", return_value=col), \
         patch.object(usage_repo, "write_audit") as audit:
        # Initial global view
        r = client.get("/admin/whatsapp/bot-config")
        assert r.status_code == 200
        assert r.json()["body"]["effective"]["transcription_mode"] == "off"
        assert r.json()["body"]["effective"]["audio_max_seconds"] == 120
        assert r.json()["body"]["override"] == {}

        # Invalid mode / out-of-range seconds rejected with 422
        assert client.patch("/admin/whatsapp/bot-config", json={"transcription_mode": "invalid"}).status_code == 422
        assert client.patch("/admin/whatsapp/bot-config", json={"audio_max_seconds": 5}).status_code == 422
        assert client.patch("/admin/whatsapp/bot-config", json={"audio_max_seconds": 301}).status_code == 422

        # Patch global config
        r = client.patch("/admin/whatsapp/bot-config", json={"transcription_mode": "shadow", "audio_max_seconds": 180})
        assert r.status_code == 200
        assert r.json()["body"]["effective"]["transcription_mode"] == "shadow"
        assert r.json()["body"]["effective"]["audio_max_seconds"] == 180
        assert r.json()["body"]["override"] == {"transcription_mode": "shadow", "audio_max_seconds": 180}

        # Store view inherits global
        r = client.get("/admin/whatsapp/stores/g1/bot-config")
        assert r.status_code == 200
        assert r.json()["body"]["effective"]["transcription_mode"] == "shadow"
        assert r.json()["body"]["effective"]["audio_max_seconds"] == 180
        assert r.json()["body"]["override"] == {}

        # Store PUT sets override
        r = client.put("/admin/whatsapp/stores/g1/bot-config", json={"transcription_mode": "on"})
        assert r.status_code == 200
        assert r.json()["body"]["effective"]["transcription_mode"] == "on"
        assert r.json()["body"]["effective"]["audio_max_seconds"] == 180
        assert r.json()["body"]["override"] == {"transcription_mode": "on"}

        # Store PUT with null clears override so global wins again
        r = client.put("/admin/whatsapp/stores/g1/bot-config", json={"transcription_mode": None})
        assert r.status_code == 200
        assert r.json()["body"]["effective"]["transcription_mode"] == "shadow"
        assert r.json()["body"]["effective"]["audio_max_seconds"] == 180
        assert r.json()["body"]["override"] == {}
        assert audit.call_count == 3
