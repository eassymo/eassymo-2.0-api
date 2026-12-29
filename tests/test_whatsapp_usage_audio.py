import csv
import io
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from app.repositories import WhatsappUsageRepository as repo
from app.routers import AdminWhatsappUsageRouter as router_mod
from app.schemas.WhatsappUsage import SettingsPatch, TierIn
from app.services.WhatsappUsageService import UsageContext, WhatsappUsageService

NOW = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
WS = datetime(2026, 12, 28, 8, 0, tzinfo=timezone.utc)


class _FakeUsageRepo:
    NORMAL_TIER_ID = repo.NORMAL_TIER_ID
    NORMAL_TIER_SEED = repo.NORMAL_TIER_SEED

    def __init__(self, price_per_audio_minute=0.0):
        self.settings = {**repo.SETTINGS_DEFAULTS, "price_per_audio_minute": price_per_audio_minute}
        self.tiers = {"normal": {**repo.NORMAL_TIER_SEED, "tier_id": "normal", "enforcement": "shadow"}}
        self.events = {}
        self.meter_errors = 0
        self.refunds = []

    def get_settings(self):
        return dict(self.settings)

    def get_store_tier_id(self, group_id):
        return "normal"

    def get_tier(self, tier_id):
        t = self.tiers.get(tier_id)
        return dict(t) if t else None

    def incr_meter_errors(self):
        self.meter_errors += 1
        return self.meter_errors

    def insert_event(self, event):
        if event["event_id"] in self.events:
            return False
        self.events[event["event_id"]] = dict(event)
        return True

    def refund(self, group_id, uid, burst_id):
        self.refunds.append(burst_id)
        for ev in self.events.values():
            if ev.get("burst_id") == burst_id and ev.get("counted") is True:
                ev["counted"] = False


def test_defaults_and_schemas_include_audio_fields():
    assert repo.SETTINGS_DEFAULTS["price_per_audio_minute"] == 0.0
    assert repo.NORMAL_TIER_SEED["audio_seconds_per_window"] is None
    assert SettingsPatch(price_per_audio_minute=0.000667).price_per_audio_minute == 0.000667
    with pytest.raises(ValueError):
        SettingsPatch(price_per_audio_minute=-0.01)
    tier = TierIn(
        name="Normal", solicitudes_per_window=50, window_seconds=28800,
        token_ceiling_per_window=300000, burst_messages_per_minute=30,
        warn_at_percent=80, enforcement="shadow", audio_seconds_per_window=3600,
    )
    assert tier.audio_seconds_per_window == 3600
    with pytest.raises(ValueError):
        TierIn(
            name="Bad", solicitudes_per_window=50, window_seconds=28800,
            token_ceiling_per_window=300000, burst_messages_per_minute=30,
            warn_at_percent=80, enforcement="shadow", audio_seconds_per_window=0,
        )


def test_record_audio_meters_seconds_and_cost_with_counted_false():
    fake = _FakeUsageRepo(price_per_audio_minute=0.006)
    svc = WhatsappUsageService(repo=fake)
    ctx = UsageContext(group_id="g1", uid="u1", burst_id="b1")
    svc.record_audio(ctx, "MEDIA_1", 90.0, status="ok", provider="groq", model="whisper-large-v3-turbo")

    ev = fake.events["b1:audio:MEDIA_1"]
    assert ev["event_id"] == "b1:audio:MEDIA_1"
    assert ev["group_id"] == "g1"
    assert ev["uid"] == "u1"
    assert ev["burst_id"] == "b1"
    assert ev["tier_id"] == "normal"
    assert ev["kind"] == "audio_transcription"
    assert ev["counted"] is False
    assert ev["status"] == "ok"
    assert ev["audio_seconds"] == 90.0
    assert ev["estimated_cost"] == pytest.approx(0.009)
    assert ev["provider"] == "groq"
    assert ev["model"] == "whisper-large-v3-turbo"
    assert ev["enforcement_mode"] == "shadow"
    assert ev["created_at"] is not None


def test_record_audio_clamps_negative_seconds_and_is_idempotent():
    fake = _FakeUsageRepo(price_per_audio_minute=0.006)
    svc = WhatsappUsageService(repo=fake)
    ctx = UsageContext(group_id="g1", uid="u1", burst_id="b1")
    svc.record_audio(ctx, "MEDIA_1", 90.0, provider="groq", model="whisper-large-v3-turbo")
    svc.record_audio(ctx, "MEDIA_1", 999.0, provider="openai", model="whisper-1")
    assert len(fake.events) == 1
    assert fake.events["b1:audio:MEDIA_1"]["audio_seconds"] == 90.0
    assert fake.events["b1:audio:MEDIA_1"]["provider"] == "groq"

    svc.record_audio(ctx, "MEDIA_NEG", -15.0)
    assert fake.events["b1:audio:MEDIA_NEG"]["audio_seconds"] == 0.0
    assert fake.events["b1:audio:MEDIA_NEG"]["estimated_cost"] == 0.0


def test_record_audio_fails_open_on_error():
    fake = _FakeUsageRepo()

    def boom(event):
        raise RuntimeError("mongo down")

    fake.insert_event = boom
    svc = WhatsappUsageService(repo=fake)
    svc.record_audio(UsageContext(group_id="g1", uid="u1", burst_id="b1"), "M1", 30.0)
    assert fake.meter_errors == 1


def test_refund_does_not_erase_audio_seconds_or_cost():
    usage_col = MagicMock()
    events_col = MagicMock()
    with patch.object(repo, "_usage", return_value=usage_col), \
         patch.object(repo, "_events", return_value=events_col):
        repo.refund("g1", "u1", "b1")
    # refund only un-counts counted=True events; audio events have counted=False
    events_col.update_many.assert_called_once_with(
        {"burst_id": "b1", "counted": True},
        {"$set": {"counted": False}},
    )


def test_aggregate_usage_includes_audio_seconds_and_audio_cost():
    col = MagicMock()
    col.aggregate.return_value = [
        {
            "totals": [{
                "_id": None, "solicitudes": 2, "tokens": 5000, "estimated_cost": 0.059,
                "audio_seconds": 90.0, "audio_cost": 0.009,
            }],
            "by_day": [{
                "_id": "2026-12-28", "solicitudes": 2, "tokens": 5000, "estimated_cost": 0.059,
                "audio_seconds": 90.0, "audio_cost": 0.009,
            }],
            "top_stores": [{
                "_id": "g1", "solicitudes": 2, "tokens": 5000, "estimated_cost": 0.059,
                "audio_seconds": 90.0, "audio_cost": 0.009,
            }],
        }
    ]
    with patch.object(repo, "_events", return_value=col):
        out = repo.aggregate_usage(NOW - timedelta(days=7), NOW)
    assert out["totals"] == {
        "solicitudes": 2, "tokens": 5000, "estimated_cost": 0.059,
        "audio_seconds": 90.0, "audio_cost": 0.009,
    }
    assert out["by_day"][0]["audio_seconds"] == 90.0
    assert out["by_day"][0]["audio_cost"] == 0.009
    assert out["top_stores"][0]["audio_seconds"] == 90.0
    assert out["top_stores"][0]["audio_cost"] == 0.009

    # Pipeline sums audio_seconds and audio_cost only from kind=audio_transcription
    assert "audio_seconds" in repo._SUMS
    assert "audio_cost" in repo._SUMS
    audio_cost_cond = repo._SUMS["audio_cost"]["$sum"]["$cond"]
    assert audio_cost_cond[0] == {"$eq": ["$kind", "audio_transcription"]}

    # Empty aggregate returns zero audio totals
    col.aggregate.return_value = [{"totals": [], "by_day": [], "top_stores": []}]
    with patch.object(repo, "_events", return_value=col):
        empty = repo.aggregate_usage(NOW - timedelta(days=1), NOW)
    assert empty["totals"]["audio_seconds"] == 0.0
    assert empty["totals"]["audio_cost"] == 0.0


def test_by_seller_includes_audio_only_sellers_and_audio_fields():
    usage_col = MagicMock()
    usage_col.find_one.return_value = {"group_id": "g1", "window_start": WS, "by_uid": {"u1": 2, "u_zero": 0}}
    events_col = MagicMock()
    events_col.aggregate.return_value = [
        {"_id": "u1", "tokens": 1000, "audio_seconds": 45.0, "audio_cost": 0.0045},
        {"_id": "u_shadow", "tokens": 0, "audio_seconds": 60.0, "audio_cost": 0.006},
        {"_id": "u_empty", "tokens": 0, "audio_seconds": 0.0, "audio_cost": 0.0},
    ]
    with patch.object(repo, "_usage", return_value=usage_col), \
         patch.object(repo, "_events", return_value=events_col):
        out = repo.by_seller("g1")

    assert out == [
        {"uid": "u1", "solicitudes": 2, "tokens": 1000, "audio_seconds": 45.0, "audio_cost": 0.0045},
        {"uid": "u_shadow", "solicitudes": 0, "tokens": 0, "audio_seconds": 60.0, "audio_cost": 0.006},
    ]
    group_stage = events_col.aggregate.call_args[0][0][1]["$group"]
    assert "audio_seconds" in group_stage
    assert "audio_cost" in group_stage


def _make_admin_client():
    app = FastAPI()

    @app.middleware("http")
    async def inject_user(request: Request, call_next):
        request.state.user = {"uid": "admin1", "super_admin": True}
        return await call_next(request)

    app.include_router(router_mod.adminWhatsappUsageRouter)
    return TestClient(app)


def test_settings_patch_accepts_price_per_audio_minute_and_csv_exports_audio_columns():
    client = _make_admin_client()
    with patch.object(router_mod, "usage_repo") as mocked_repo:
        mocked_repo.get_settings.return_value = {**repo.SETTINGS_DEFAULTS}
        mocked_repo.update_settings.side_effect = lambda f: {**repo.SETTINGS_DEFAULTS, **f}
        r = client.patch("/admin/whatsapp/settings", json={"price_per_audio_minute": 0.000667})
        assert r.status_code == 200
        mocked_repo.update_settings.assert_called_once_with({"price_per_audio_minute": 0.000667})
        assert r.json()["body"]["price_per_audio_minute"] == 0.000667

        mocked_repo.iter_events.return_value = iter([
            {
                "created_at": NOW,
                "group_id": "g1",
                "uid": "u1",
                "burst_id": "b1",
                "tier_id": "normal",
                "kind": "audio_transcription",
                "counted": False,
                "status": "ok",
                "audio_seconds": 90.0,
                "estimated_cost": 0.001,
                "provider": "groq",
                "model": "whisper-large-v3-turbo",
                "enforcement_mode": "shadow",
            }
        ])
        csv_resp = client.get("/admin/whatsapp/usage/export.csv")
        assert csv_resp.status_code == 200
        rows = list(csv.DictReader(io.StringIO(csv_resp.text)))
        assert "audio_seconds" in rows[0]
        assert "provider" in rows[0]
        assert rows[0]["audio_seconds"] == "90.0"
        assert rows[0]["provider"] == "groq"
