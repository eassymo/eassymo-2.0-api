from dataclasses import asdict
from datetime import datetime, timedelta, timezone
import logging
from unittest.mock import MagicMock, patch

import pytest
from pydantic import ValidationError

from app.repositories import WhatsappBotConfigRepository as config_repo
from app.repositories import WhatsappUsageRepository as usage_repo
from app.schemas.WhatsappUsage import BotConfigPatch, SettingsPatch, StoreBotConfigPut
from app.services import WhatsappBotConfig as bot_cfg
from app.services.WhatsappService import MEDIA_MAX_BYTES, MediaDownloadError, WhatsappService
from app.services.WhatsappUsageNotifier import WhatsappUsageNotifier
from app.services.WhatsappUsageService import WhatsappUsageService

NOW = datetime(2026, 12, 28, 18, 0, tzinfo=timezone.utc)
WS = NOW - timedelta(hours=1)


@pytest.fixture(autouse=True)
def _reset_bot_config_cache():
    bot_cfg.clear_bot_config_cache()
    yield
    bot_cfg.clear_bot_config_cache()


class _InMemoryCol:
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


def _media_service(monkeypatch) -> WhatsappService:
    monkeypatch.setenv("WHATSAPP_CLOUD_TOKEN", "test-token")
    monkeypatch.setenv("WHATSAPP_CLOUD_PHONE_NUMBER_ID", "123456")
    monkeypatch.setenv("WHATSAPP_CLOUD_API_VERSION", "v21.0")
    return WhatsappService()


def _meta_json(payload: dict) -> MagicMock:
    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = payload
    return resp


def _stream_resp(chunks) -> MagicMock:
    resp = MagicMock()
    resp.status_code = 200
    resp.headers = {}
    resp.iter_content.return_value = iter(chunks)
    return resp


# --- WhatsappService.download_media(max_bytes=...) --------------------------


@patch("app.services.WhatsappService.requests.get")
def test_download_media_rejects_declared_file_over_custom_max_bytes(mock_get, monkeypatch):
    mock_get.return_value = _meta_json(
        {
            "url": "https://lookaside.fbsbx.com/whatsapp_business/attachments/?mid=1",
            "mime_type": "audio/ogg",
            "file_size": 2_000_000,
        }
    )
    svc = _media_service(monkeypatch)
    with pytest.raises(MediaDownloadError) as exc:
        svc.download_media("MEDIA_2MB", max_bytes=1_572_864)
    assert exc.value.reason == "too_large"
    assert mock_get.call_count == 1


@patch("app.services.WhatsappService.requests.get")
def test_download_media_rejects_streamed_bytes_over_custom_max_bytes(mock_get, monkeypatch):
    meta = _meta_json(
        {
            "url": "https://lookaside.fbsbx.com/whatsapp_business/attachments/?mid=2",
            "mime_type": "audio/ogg",
        }
    )
    chunk = b"x" * 1_000_000
    stream = _stream_resp([chunk, chunk])
    mock_get.side_effect = [meta, stream]

    svc = _media_service(monkeypatch)
    with pytest.raises(MediaDownloadError) as exc:
        svc.download_media("MEDIA_STREAM_2MB", max_bytes=1_572_864)
    assert exc.value.reason == "too_large"
    assert mock_get.call_count == 2
    stream.close.assert_called_once()


@patch("app.services.WhatsappService.requests.get")
def test_download_media_clamps_max_bytes_to_1_and_media_max_bytes(mock_get, monkeypatch):
    svc = _media_service(monkeypatch)

    # Upper clamp: cannot exceed MEDIA_MAX_BYTES even if caller passes 10 MB
    mock_get.return_value = _meta_json(
        {
            "url": "https://lookaside.fbsbx.com/whatsapp_business/attachments/?mid=3",
            "mime_type": "audio/ogg",
            "file_size": MEDIA_MAX_BYTES + 1,
        }
    )
    with pytest.raises(MediaDownloadError) as exc:
        svc.download_media("MEDIA_OVER_HARD", max_bytes=10 * 1024 * 1024)
    assert exc.value.reason == "too_large"

    # Lower clamp: max_bytes <= 0 becomes 1 byte
    meta = _meta_json(
        {
            "url": "https://lookaside.fbsbx.com/whatsapp_business/attachments/?mid=4",
            "mime_type": "audio/ogg",
        }
    )
    stream_ok = _stream_resp([b"a"])
    mock_get.side_effect = [meta, stream_ok]
    data, mime = svc.download_media("MEDIA_ONE_BYTE", max_bytes=0)
    assert data == b"a"
    assert mime == "audio/ogg"

    stream_big = _stream_resp([b"ab"])
    mock_get.side_effect = [meta, stream_big]
    with pytest.raises(MediaDownloadError) as exc:
        svc.download_media("MEDIA_TWO_BYTES", max_bytes=-10)
    assert exc.value.reason == "too_large"
    stream_big.close.assert_called_once()


# --- WhatsappBotConfig & Repository -----------------------------------------


def test_config_keys_include_all_abuse_protection_fields():
    expected = {
        "transcription_mode",
        "audio_max_seconds",
        "audio_max_bytes",
        "max_audio_per_burst",
        "max_audio_per_10min",
        "max_audio_per_day",
        "moderation_mode",
        "reject_non_voice_audio",
        "mute_strike_threshold",
        "mute_first_seconds",
        "mute_repeat_seconds",
    }
    assert set(config_repo.CONFIG_KEYS) == expected
    assert bot_cfg.VALID_MODERATION_MODES == ("off", "shadow", "enforce")


def test_bot_config_defaults():
    col = _InMemoryCol()
    with patch.object(config_repo, "_col", return_value=col):
        cfg = bot_cfg.bot_config("g1")
    assert asdict(cfg) == {
        "transcription_mode": "off",
        "audio_max_seconds": 120,
        "audio_max_bytes": 1_572_864,
        "max_audio_per_burst": 3,
        "max_audio_per_10min": 5,
        "max_audio_per_day": 25,
        "moderation_mode": "shadow",
        "reject_non_voice_audio": False,
        "mute_strike_threshold": 3,
        "mute_first_seconds": 1800,
        "mute_repeat_seconds": 86400,
    }


def test_bot_config_clamps_ranges_and_rejects_booleans_and_bad_values():
    col = _InMemoryCol()
    col.docs["global"] = {
        "_id": "global",
        "audio_max_bytes": 100,
        "max_audio_per_burst": 0,
        "max_audio_per_10min": 999,
        "max_audio_per_day": 0,
        "moderation_mode": "invalid",
        "reject_non_voice_audio": "true",
        "mute_strike_threshold": 99,
        "mute_first_seconds": 10,
        "mute_repeat_seconds": 9999999,
    }
    with patch.object(config_repo, "_col", return_value=col):
        cfg = bot_cfg.bot_config()
    assert cfg.audio_max_bytes == 262_144
    assert cfg.max_audio_per_burst == 1
    assert cfg.max_audio_per_10min == 50
    assert cfg.max_audio_per_day == 1
    assert cfg.moderation_mode == "shadow"
    assert cfg.reject_non_voice_audio is False
    assert cfg.mute_strike_threshold == 20
    assert cfg.mute_first_seconds == 60
    assert cfg.mute_repeat_seconds == 604_800

    # Upper clamp + valid bool + valid moderation_mode
    col.docs["group:g1"] = {
        "_id": "group:g1",
        "audio_max_bytes": 99_999_999,
        "max_audio_per_burst": 50,
        "max_audio_per_10min": 0,
        "max_audio_per_day": 500,
        "moderation_mode": "enforce",
        "reject_non_voice_audio": True,
        "mute_strike_threshold": 0,
        "mute_first_seconds": 999_999,
        "mute_repeat_seconds": 10,
    }
    bot_cfg.clear_bot_config_cache()
    with patch.object(config_repo, "_col", return_value=col):
        cfg_g1 = bot_cfg.bot_config("g1")
    assert cfg_g1.audio_max_bytes == 5_242_880
    assert cfg_g1.max_audio_per_burst == 10
    assert cfg_g1.max_audio_per_10min == 1
    assert cfg_g1.max_audio_per_day == 200
    assert cfg_g1.moderation_mode == "enforce"
    assert cfg_g1.reject_non_voice_audio is True
    assert cfg_g1.mute_strike_threshold == 1
    assert cfg_g1.mute_first_seconds == 86_400
    assert cfg_g1.mute_repeat_seconds == 300

    # Booleans must be rejected on integer fields (fall back to defaults)
    col.docs["group:g2"] = {
        "_id": "group:g2",
        "audio_max_seconds": True,
        "audio_max_bytes": True,
        "max_audio_per_burst": True,
        "max_audio_per_10min": False,
        "max_audio_per_day": True,
        "mute_strike_threshold": True,
        "mute_first_seconds": False,
        "mute_repeat_seconds": True,
    }
    bot_cfg.clear_bot_config_cache()
    with patch.object(config_repo, "_col", return_value=col):
        cfg_g2 = bot_cfg.bot_config("g2")
    assert cfg_g2.audio_max_seconds == 120
    assert cfg_g2.audio_max_bytes == 1_572_864
    assert cfg_g2.max_audio_per_burst == 3
    assert cfg_g2.max_audio_per_10min == 5
    assert cfg_g2.max_audio_per_day == 25
    assert cfg_g2.mute_strike_threshold == 3
    assert cfg_g2.mute_first_seconds == 1800
    assert cfg_g2.mute_repeat_seconds == 86400


def test_bot_config_write_and_unset_override():
    col = _InMemoryCol()
    with patch.object(config_repo, "_col", return_value=col), \
         patch.object(usage_repo, "write_audit") as audit:
        bot_cfg.set_global_bot_config(
            {"moderation_mode": "enforce", "max_audio_per_burst": 2, "reject_non_voice_audio": True},
            "admin1",
        )
        view = bot_cfg.set_group_bot_config(
            "g1",
            {"moderation_mode": "off", "max_audio_per_10min": 99},
            "admin1",
        )
        assert view["effective"]["moderation_mode"] == "off"
        assert view["effective"]["max_audio_per_burst"] == 2
        assert view["effective"]["max_audio_per_10min"] == 50
        assert view["effective"]["reject_non_voice_audio"] is True
        assert view["override"] == {"moderation_mode": "off", "max_audio_per_10min": 50}

        view2 = bot_cfg.set_group_bot_config("g1", {"moderation_mode": None}, "admin1")
        assert view2["effective"]["moderation_mode"] == "enforce"
        assert "moderation_mode" not in view2["override"]
        assert audit.call_count == 3


# --- Schemas ----------------------------------------------------------------


def test_schemas_validate_new_audio_and_moderation_fields():
    s = SettingsPatch(daily_audio_seconds_cap=3600, daily_audio_cost_cap=2.5)
    assert s.daily_audio_seconds_cap == 3600
    assert s.daily_audio_cost_cap == 2.5

    with pytest.raises(ValidationError):
        SettingsPatch(daily_audio_cost_cap=0.0)
    with pytest.raises(ValidationError):
        SettingsPatch(daily_audio_seconds_cap=0)
    with pytest.raises(ValidationError):
        SettingsPatch(daily_audio_cost_cap=-0.1)

    for schema_cls in (BotConfigPatch, StoreBotConfigPut):
        ok = schema_cls(
            audio_max_bytes=1_572_864,
            max_audio_per_burst=3,
            max_audio_per_10min=5,
            max_audio_per_day=25,
            moderation_mode="enforce",
            reject_non_voice_audio=True,
            mute_strike_threshold=3,
            mute_first_seconds=1800,
            mute_repeat_seconds=86400,
        )
        assert ok.moderation_mode == "enforce"

        bad_cases = [
            {"audio_max_bytes": 100},
            {"audio_max_bytes": 6_000_000},
            {"max_audio_per_burst": 0},
            {"max_audio_per_burst": 11},
            {"max_audio_per_10min": 0},
            {"max_audio_per_10min": 51},
            {"max_audio_per_day": 0},
            {"max_audio_per_day": 201},
            {"moderation_mode": "on"},
            {"mute_strike_threshold": 0},
            {"mute_strike_threshold": 21},
            {"mute_first_seconds": 59},
            {"mute_first_seconds": 86401},
            {"mute_repeat_seconds": 299},
            {"mute_repeat_seconds": 604801},
        ]
        for payload in bad_cases:
            with pytest.raises(ValidationError, match="."):
                schema_cls(**payload)


# --- WhatsappUsageRepository new helpers ------------------------------------


def test_settings_defaults_include_circuit_breaker_caps():
    assert usage_repo.SETTINGS_DEFAULTS["daily_audio_seconds_cap"] is None
    assert usage_repo.SETTINGS_DEFAULTS["daily_audio_cost_cap"] is None


def test_rolling_audio_totals_aggregates_audio_transcription_events():
    events_col = MagicMock()
    events_col.aggregate.return_value = [{"_id": None, "audio_seconds": 540.5, "audio_cost": 0.42}]
    with patch.object(usage_repo, "_events", return_value=events_col):
        out = usage_repo.rolling_audio_totals(hours=24, now=NOW)
    assert out == {"audio_seconds": 540.5, "audio_cost": 0.42}
    pipeline = events_col.aggregate.call_args[0][0]
    assert pipeline[0]["$match"] == {
        "kind": "audio_transcription",
        "created_at": {"$gte": NOW - timedelta(hours=24)},
    }

    events_col.aggregate.return_value = []
    with patch.object(usage_repo, "_events", return_value=events_col):
        assert usage_repo.rolling_audio_totals(now=NOW) == {"audio_seconds": 0.0, "audio_cost": 0.0}


def test_window_audio_seconds_aggregates_group_since_window_start():
    events_col = MagicMock()
    events_col.aggregate.return_value = [{"_id": None, "audio_seconds": 185.25}]
    with patch.object(usage_repo, "_events", return_value=events_col):
        assert usage_repo.window_audio_seconds("g1", WS) == pytest.approx(185.25)
    pipeline = events_col.aggregate.call_args[0][0]
    assert pipeline[0]["$match"] == {
        "group_id": "g1",
        "kind": "audio_transcription",
        "created_at": {"$gte": WS},
    }

    events_col.aggregate.return_value = []
    with patch.object(usage_repo, "_events", return_value=events_col):
        assert usage_repo.window_audio_seconds("g1", WS) == 0.0


# --- WhatsappUsageService.can_process_audio ---------------------------------


class _FakeUsageRepoForAudio:
    NORMAL_TIER_ID = usage_repo.NORMAL_TIER_ID
    NORMAL_TIER_SEED = usage_repo.NORMAL_TIER_SEED

    def __init__(self, *, mode="enforce", audio_cap=None, settings_overrides=None, tier_overrides=None):
        enforcement_enabled = mode != "off"
        shadow_all = mode == "shadow"
        self.settings = {
            **usage_repo.SETTINGS_DEFAULTS,
            "enforcement_enabled": enforcement_enabled,
            "shadow_all": shadow_all,
            **(settings_overrides or {}),
        }
        self.tiers = {
            "normal": {
                **usage_repo.NORMAL_TIER_SEED,
                "tier_id": "normal",
                "enforcement": "enforce" if mode == "enforce" else "shadow",
                "audio_seconds_per_window": audio_cap,
                **(tier_overrides or {}),
            }
        }
        self.usage = None
        self.grants = 0
        self.rolling = {"audio_seconds": 0.0, "audio_cost": 0.0}
        self.win_audio = 0.0
        self.meter_errors = 0

    def get_settings(self):
        return dict(self.settings)

    def get_store_tier_id(self, group_id):
        return "normal"

    def get_tier(self, tier_id):
        return dict(self.tiers[tier_id]) if tier_id in self.tiers else None

    def get_usage(self, group_id):
        return dict(self.usage) if self.usage is not None else None

    def sum_grants(self, group_id, window_start):
        return self.grants

    def rolling_audio_totals(self, hours=24, *, now=None):
        return dict(self.rolling)

    def window_audio_seconds(self, group_id, window_start):
        return float(self.win_audio)

    def incr_meter_errors(self):
        self.meter_errors += 1
        return self.meter_errors


def test_can_process_audio_circuit_breaker_trips_in_all_modes():
    for mode in ("enforce", "shadow", "off"):
        repo_sec = _FakeUsageRepoForAudio(
            mode=mode, settings_overrides={"daily_audio_seconds_cap": 600}
        )
        repo_sec.rolling = {"audio_seconds": 600.0, "audio_cost": 0.0}
        assert WhatsappUsageService(repo=repo_sec).can_process_audio("g1", now=NOW) == (
            False,
            "circuit_breaker",
        )

        repo_cost = _FakeUsageRepoForAudio(
            mode=mode, settings_overrides={"daily_audio_cost_cap": 1.5}
        )
        repo_cost.rolling = {"audio_seconds": 10.0, "audio_cost": 1.5}
        assert WhatsappUsageService(repo=repo_cost).can_process_audio("g1", now=NOW) == (
            False,
            "circuit_breaker",
        )

    # Zero or None caps do not trip
    repo_zero = _FakeUsageRepoForAudio(
        mode="enforce", settings_overrides={"daily_audio_seconds_cap": 0, "daily_audio_cost_cap": 0}
    )
    repo_zero.rolling = {"audio_seconds": 99999.0, "audio_cost": 9999.0}
    assert WhatsappUsageService(repo=repo_zero).can_process_audio("g1", now=NOW) == (True, None)


def test_can_process_audio_enforce_quota_audio_and_quota_store():
    repo_audio = _FakeUsageRepoForAudio(mode="enforce", audio_cap=300)
    repo_audio.usage = {"group_id": "g1", "window_start": WS, "solicitudes_used": 1, "tokens_used": 10}
    repo_audio.win_audio = 300.0
    svc = WhatsappUsageService(repo=repo_audio)
    assert svc.can_process_audio("g1", now=NOW) == (False, "quota_audio")
    assert svc.can_process_audio("g1", is_follow_up=True, now=NOW) == (False, "quota_audio")

    repo_audio.win_audio = 299.0
    assert svc.can_process_audio("g1", now=NOW) == (True, None)

    # Store solicitudes limit reached
    repo_store = _FakeUsageRepoForAudio(mode="enforce", tier_overrides={"solicitudes_per_window": 5})
    repo_store.usage = {"group_id": "g1", "window_start": WS, "solicitudes_used": 5, "tokens_used": 0}
    svc_store = WhatsappUsageService(repo=repo_store)
    assert svc_store.can_process_audio("g1", now=NOW) == (False, "quota_store")
    # Follow-up skips quota_store check
    assert svc_store.can_process_audio("g1", is_follow_up=True, now=NOW) == (True, None)
    # Extra grant lifts the limit
    repo_store.grants = 1
    assert svc_store.can_process_audio("g1", now=NOW) == (True, None)

    # Token ceiling reached
    repo_tok = _FakeUsageRepoForAudio(mode="enforce", tier_overrides={"token_ceiling_per_window": 1000})
    repo_tok.usage = {"group_id": "g1", "window_start": WS, "solicitudes_used": 0, "tokens_used": 1000}
    assert WhatsappUsageService(repo=repo_tok).can_process_audio("g1", now=NOW) == (False, "quota_store")
    assert WhatsappUsageService(repo=repo_tok).can_process_audio("g1", is_follow_up=True, now=NOW) == (True, None)

    # Expired window reads as fresh
    repo_exp = _FakeUsageRepoForAudio(
        mode="enforce", audio_cap=10, tier_overrides={"window_seconds": 3600, "solicitudes_per_window": 1}
    )
    repo_exp.usage = {
        "group_id": "g1",
        "window_start": NOW - timedelta(hours=2),
        "solicitudes_used": 99,
        "tokens_used": 999999,
    }
    repo_exp.win_audio = 0.0
    assert WhatsappUsageService(repo=repo_exp).can_process_audio("g1", now=NOW) == (True, None)


def test_can_process_audio_enforces_audio_cap_without_active_usage_doc():
    seen_since = []
    repo = _FakeUsageRepoForAudio(
        mode="enforce",
        audio_cap=120,
        tier_overrides={"window_seconds": 3600},
    )
    repo.usage = None
    repo.win_audio = 120.0
    orig_win_audio = repo.window_audio_seconds

    def tracking_window_audio(group_id, window_start):
        seen_since.append(window_start)
        return orig_win_audio(group_id, window_start)

    repo.window_audio_seconds = tracking_window_audio
    assert WhatsappUsageService(repo=repo).can_process_audio("g1", now=NOW) == (False, "quota_audio")
    assert seen_since == [NOW - timedelta(seconds=3600)]


def test_can_process_audio_shadow_and_off_log_would_block_and_allow(caplog):
    for mode in ("shadow", "off"):
        fake = _FakeUsageRepoForAudio(
            mode=mode, audio_cap=100, tier_overrides={"solicitudes_per_window": 2}
        )
        fake.usage = {"group_id": "g1", "window_start": WS, "solicitudes_used": 5, "tokens_used": 0}
        fake.win_audio = 200.0
        caplog.clear()
        with caplog.at_level(logging.INFO, logger="app.services.WhatsappUsageService"):
            assert WhatsappUsageService(repo=fake).can_process_audio("g1", now=NOW) == (True, None)
        assert any("would_block" in r.getMessage() for r in caplog.records)


def test_can_process_audio_fails_open_on_exception(caplog):
    fake = _FakeUsageRepoForAudio(mode="enforce")

    def boom():
        raise RuntimeError("mongo down")

    fake.get_settings = boom
    with caplog.at_level(logging.WARNING, logger="app.services.WhatsappUsageService"):
        assert WhatsappUsageService(repo=fake).can_process_audio("g1", now=NOW) == (True, None)
    assert fake.meter_errors == 1
    assert any("whatsapp_usage_error" in r.getMessage() for r in caplog.records)


# --- WhatsappUsageNotifier --------------------------------------------------


def test_notifier_moderation_mute_and_circuit_breaker_pushes():
    notifier = WhatsappUsageNotifier()
    sent_calls = []

    def fake_send(uid, title, body, data):
        sent_calls.append((uid, title, body, data))
        return 1

    # Default off: admin pushes suppressed, manager push still sent
    with patch.dict("os.environ", {"ADMIN_WEB_PUSH_ENABLED": "false"}, clear=False), \
         patch.object(notifier, "super_admin_uids", return_value=["sa1", "sa2"]), \
         patch.object(notifier, "manager_uids", return_value=["m1"]), \
         patch.object(notifier, "_send", side_effect=fake_send):
        assert notifier.push_admins_moderation("g1", "Refa Norte", "***3704", "abuse_severe", "muted_30m") == 0
        assert notifier.push_managers_audio_mute("g1", "Refa Norte", "***3704", "30 min") == 1
        assert notifier.push_admins_circuit_breaker("daily_audio_seconds_cap") == 0
    sent_calls.clear()

    with patch.dict(
        "os.environ",
        {"ADMIN_WEB_PUSH_ENABLED": "true", "ADMIN_APP_ORIGIN": "https://ops.eassymo.mx"},
        clear=False,
    ), \
         patch.object(notifier, "super_admin_uids", return_value=["sa1", "sa2"]), \
         patch.object(notifier, "manager_uids", return_value=["m1"]), \
         patch.object(notifier, "_send", side_effect=fake_send):
        n1 = notifier.push_admins_moderation("g1", "Refa Norte", "***3704", "abuse_severe", "muted_30m")
        n2 = notifier.push_managers_audio_mute("g1", "Refa Norte", "***3704", "30 min")
        n3 = notifier.push_admins_circuit_breaker("daily_audio_seconds_cap")

    assert n1 == 2
    assert n2 == 1
    assert n3 == 2

    # Verify Spanish copy, no em-dashes, and exact navigate URLs
    for uid, title, body, data in sent_calls:
        assert "\u2014" not in title
        assert "\u2014" not in body
        assert "\u2013" not in title
        assert "\u2013" not in body

    assert sent_calls[0][3]["navigateToUrl"] == "https://ops.eassymo.mx/whatsapp/usage"
    assert sent_calls[0][3]["group_id"] == "g1"
    assert "Refa Norte" in sent_calls[0][2]
    assert "***3704" in sent_calls[0][2]

    assert sent_calls[2][3]["navigateToUrl"] == "/user-configuration/whatsapp-pos"
    assert "30 min" in sent_calls[2][2]
    assert "***3704" in sent_calls[2][2]

    assert sent_calls[3][3]["navigateToUrl"] == "https://ops.eassymo.mx/whatsapp/usage"
    assert "daily_audio_seconds_cap" in sent_calls[3][2]
