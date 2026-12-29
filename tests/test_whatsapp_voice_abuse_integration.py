import json
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

from app.schemas.WhatsappExtraction import WhatsappExtractionProposal
from app.services.WhatsappBotConfig import BotConfig
from app.services.WhatsappModerationService import ModerationDecision
from app.services.WhatsappUsageService import UsageSnapshot
from app.services.WhatsappVoiceMessages import (
    AUDIO_ABUSE_REJECTED,
    AUDIO_BOT_BLOCKED,
    AUDIO_FAILURE,
    AUDIO_LIMIT_REACHED,
    AUDIO_MUTED,
    AUDIO_NON_SPEECH,
    audio_burst_cap_notice,
)
from app.services.transcription import FakeTranscriber, TranscriptResult, TranscriptionError

PHONE = "+5217779313704"
MOD = "app.services.WhatsappIntakeProcessorService"


def _make_proposal(make="Volkswagen", model="Jetta", year="2015", part_name="balatas delanteras"):
    return WhatsappExtractionProposal.model_validate(
        {
            "schema_version": "1.0",
            "intent": "new_request",
            "vehicle": {"make": make, "model": model, "year": year},
            "lines": [
                {
                    "local_id": "line_1",
                    "part_name": part_name,
                    "quantity": 1,
                    "unit": "juego",
                    "raw": part_name,
                }
            ],
            "uncertainties": [],
            "evidence": [],
        }
    )


def _session(messages, *, group_id="g1", creator_uid="uid-1", group_name="Tienda A"):
    return {
        "from_number": PHONE,
        "status": "flushing",
        "flush_token": "tok-1",
        "group_id": group_id,
        "creator_uid": creator_uid,
        "group_name": group_name,
        "messages": messages,
        "generation": 1,
        "started_at": datetime.now(timezone.utc),
    }


def _audio_msg(sid, media_id="MEDIA_1", *, sha256=None, voice=None):
    meta = {"type": "audio"}
    audio = {}
    if sha256 is not None:
        audio["sha256"] = sha256
    if voice is not None:
        audio["voice"] = voice
    if audio:
        meta["audio"] = audio
    return {
        "message_sid": sid,
        "body": "",
        "forwarded": True,
        "message_type": "audio",
        "media_urls": [media_id] if media_id else [],
        "channel_metadata": json.dumps(meta),
    }


def _text_msg(sid, body):
    return {
        "message_sid": sid,
        "body": body,
        "forwarded": False,
        "message_type": "text",
        "media_urls": [],
    }


def _run_flush(
    session,
    *,
    transcriber=None,
    cfg=None,
    phone_state=None,
    rules=None,
    cached=None,
    can_process_audio=(True, None),
    hits_10m=0,
    hits_24h=0,
    mark_mute_notified=True,
    mark_bot_block_notified=None,
    record_strike_result=None,
    proposal=None,
    may_be_follow_up=False,
    group_name="Tienda A",
    download_return=(b"OggS-bytes", "audio/ogg; codecs=opus"),
    usage_snapshot=None,
    claim_notice=True,
):
    from app.services.WhatsappIntakeProcessorService import WhatsappIntakeProcessorService

    sent = []
    fake_folio = {
        "_id": "folio-123",
        "id": "folio-123",
        "folio_code": "F-123",
        "share_token": "a" * 32,
        "source": "whatsapp",
        "status": "draft",
        "origin_group_id": "g1",
        "creator_user": "uid-1",
        "vehicle": {"maker": "Volkswagen", "model": "Jetta", "year": "2015"},
        "pieces": [{"name": "balatas delanteras"}],
        "updated_at": "2026-12-28T10:00:00+00:00",
    }

    with (
        patch(f"{MOD}.session_repo") as session_repo,
        patch(f"{MOD}.inbound_repo") as inbound_repo,
        patch(f"{MOD}.pending_repo") as pending_repo,
        patch(f"{MOD}.folio_service") as folio_service,
        patch(f"{MOD}.shadow_repo") as shadow_repo,
        patch(f"{MOD}.groupRepository") as group_repo,
        patch(f"{MOD}.cache_repo") as cache_repo,
        patch(f"{MOD}.mod_repo") as mod_repo,
        patch(f"{MOD}.set_global_bot_config") as mock_set_global_cfg,
        patch(f"{MOD}.WhatsappService") as whatsapp_cls,
        patch(f"{MOD}.LlmExtractionService") as llm_cls,
        patch(f"{MOD}.WhatsappSellerIdentityService") as identity_cls,
        patch(f"{MOD}.WhatsappCatalogMapper") as catalog_cls,
        patch(f"{MOD}.WhatsappUsageService") as usage_cls,
        patch(f"{MOD}.WhatsappUsageNotifier") as notifier_cls,
        patch(f"{MOD}.MySQLSessionLocal", None),
        patch(f"{MOD}.clarify") as clarify,
        patch(f"{MOD}.bot_config") as mock_bot_config,
    ):
        session_repo.get_by_phone.return_value = {"status": "flushing", "flush_token": "tok-1"}
        inbound_repo.find_by_message_sid.return_value = {"direction": "inbound", "kind": "content"}
        pending_repo.get_last_share_token.return_value = None
        group_repo.find_by_id.return_value = {"name": group_name}
        folio_service.create.return_value = fake_folio
        folio_service.update.return_value = fake_folio
        folio_service._resolve_client_base_url.return_value = "https://app.eassymo.com"
        folio_service._normalize_vehicle.side_effect = lambda v: v
        folio_service.list_sibling_folios.return_value = []
        identity_cls.return_value.is_entitled.return_value = True
        usage_cls.return_value.check_burst_guard.return_value = True
        usage_cls.return_value.can_process_audio.return_value = can_process_audio
        usage_cls.return_value.snapshot.return_value = usage_snapshot or UsageSnapshot(
            tier_id="normal",
            tier_name="Normal",
            used=50,
            limit=50,
            tokens_used=1000,
            token_ceiling=300000,
            percent=100,
            window_start=datetime.now(timezone.utc) - timedelta(hours=1),
            window_end=datetime.now(timezone.utc) + timedelta(hours=7),
            window_seconds=28800,
            state="limit",
            enforcement="enforce",
        )
        usage_cls.return_value.repo.get_settings.return_value = {"notice_cooldown_seconds": 1800}
        usage_cls.return_value.repo.claim_notice.return_value = claim_notice
        notifier_cls.return_value.is_manager.return_value = False

        mod_repo.get_phone_state.return_value = phone_state or {}
        mod_repo.get_rules.return_value = rules or {
            "severe_terms": ["te voy a matar", "puto"],
            "casual_terms": ["no mames", "pendejo"],
            "non_lexical_tokens": ["ah", "oh", "mm"],
        }
        mod_repo.count_audio_in_window.side_effect = (
            lambda _phone, secs, _now: hits_10m if secs <= 600 else hits_24h
        )
        mod_repo.mark_mute_notified.return_value = mark_mute_notified
        mod_repo.mark_bot_block_notified.return_value = (
            mark_mute_notified if mark_bot_block_notified is None else mark_bot_block_notified
        )
        mod_repo.record_strike.return_value = record_strike_result or {
            "action": "strike",
            "state": {},
            "should_notify": False,
            "muted_until": None,
        }
        cache_repo.get.return_value = cached

        mapped_line = MagicMock(
            tipo_parte_id=1,
            tipo_parte_descripcion="balatas delanteras",
            categoria_id=1,
            sub_categoria_id=1,
            name="balatas delanteras",
            qty=1,
            unit_of_measure="juego",
            position=None,
            position_suggested=None,
            position_required=False,
            position_standardized=True,
            unit_standardized=True,
            suggestions=None,
            corrected_from=None,
            catalog_matched=True,
        )
        catalog_cls.return_value.map_lines.return_value = [mapped_line]
        catalog_cls.return_value.map_vehicle_result.return_value = (None, "matched")

        clarify.open_questions.return_value = []
        clarify.find_drafts_with_open_questions.return_value = [] if not may_be_follow_up else [{"id": "d1", "whatsapp_pending_questions": [{"id": "q1", "severity": "blocking"}]}]
        clarify.question_severity.return_value = "blocking"
        clarify.derive_pending_questions.return_value = []
        clarify.merge_pending_questions.return_value = []
        clarify.append_alert_lines.side_effect = lambda base, _folio: base
        clarify.map_evidence_sids.return_value = {}
        clarify.folio_code_of.return_value = "F-123"

        whatsapp_cls.return_value.download_media.return_value = download_return

        def _capture_send(to, body, media_url=None):
            sent.append(body)
            return {"message_sid": f"out-{len(sent)}", "success": True}

        whatsapp_cls.return_value.send_text_message.side_effect = _capture_send
        whatsapp_cls.return_value.native_reactions_enabled = False
        llm_cls.return_value.extract.return_value = proposal or _make_proposal()
        mock_bot_config.return_value = cfg or BotConfig(
            transcription_mode="on",
            moderation_mode="enforce",
        )

        svc = WhatsappIntakeProcessorService(transcriber=transcriber or FakeTranscriber())
        svc._flush_session(PHONE, session)

        return {
            "sent": sent,
            "llm": llm_cls.return_value,
            "whatsapp": whatsapp_cls.return_value,
            "inbound_repo": inbound_repo,
            "shadow_repo": shadow_repo,
            "cache_repo": cache_repo,
            "mod_repo": mod_repo,
            "usage": usage_cls.return_value,
            "notifier": notifier_cls.return_value,
            "set_global_bot_config": mock_set_global_cfg,
            "folio_service": folio_service,
            "session_repo": session_repo,
        }


# --- Helpers -----------------------------------------------------------------


def test_mask_phone_and_audio_metadata_helpers():
    from app.services.WhatsappIntakeProcessorService import (
        _audio_metadata_of,
        _mask_phone_local,
    )

    assert _mask_phone_local("+5217779313704") == "***3704"
    assert _mask_phone_local("12") == "***"
    assert _audio_metadata_of({"channel_metadata": "not-json"}) == ("", None)
    assert _audio_metadata_of({}) == ("", None)
    assert _audio_metadata_of(
        {"channel_metadata": json.dumps({"type": "audio", "audio": {"sha256": "abc123", "voice": False}})}
    ) == ("abc123", False)


# --- Review Focus #1: Legitimate mechanic casually swearing ------------------


def test_casual_profanity_with_parts_request_masks_echo_and_records_zero_strikes():
    transcriber = FakeTranscriber(
        [
            TranscriptResult(
                text="No mames necesito unas balatas delanteras para un Jetta 2015",
                seconds=6.5,
                cut=False,
                provider="groq",
                model="whisper-large-v3-turbo",
            )
        ]
    )
    res = _run_flush(
        _session([_audio_msg("SM-1", "M1", sha256="sha-clean")]),
        transcriber=transcriber,
    )

    assert res["sent"]
    assert "no mames" not in res["sent"][0].lower()
    assert "***" in res["sent"][0]
    assert res["sent"][0].startswith("Escuché el audio: «*** necesito unas balatas")
    assert res["llm"].extract.call_args[0][0] == [
        "*** necesito unas balatas delanteras para un Jetta 2015"
    ]
    res["mod_repo"].record_strike.assert_not_called()
    logged = [call[0][0] for call in res["mod_repo"].log_event.call_args_list]
    assert any(ev["category"] == "profanity_masked" and ev["action"] == "masked" for ev in logged)
    res["cache_repo"].put.assert_called_once()
    assert res["cache_repo"].put.call_args[0][2]["text"].startswith("***")


# --- Review Focus #2: Sequential flooding & silent mute drop -----------------


def test_rolling_10min_limit_blocks_before_download_in_enforce_mode():
    transcriber = FakeTranscriber()
    res = _run_flush(
        _session([_audio_msg("SM-6", "M6")]),
        transcriber=transcriber,
        cfg=BotConfig(transcription_mode="on", moderation_mode="enforce", max_audio_per_10min=5),
        hits_10m=5,
    )

    assert res["sent"] == [AUDIO_LIMIT_REACHED]
    res["whatsapp"].download_media.assert_not_called()
    assert transcriber.calls == []
    res["llm"].extract.assert_not_called()
    res["usage"].reserve.assert_not_called()
    logged = [call[0][0] for call in res["mod_repo"].log_event.call_args_list]
    assert any(ev["category"] == "audio_flood" and ev["action"] == "rejected" for ev in logged)


def test_rolling_10min_limit_only_logs_in_shadow_mode():
    transcriber = FakeTranscriber(
        [TranscriptResult(text="Jetta 2015 balatas", seconds=4.0, cut=False, provider="groq", model="m")]
    )
    res = _run_flush(
        _session([_audio_msg("SM-6", "M6")]),
        transcriber=transcriber,
        cfg=BotConfig(transcription_mode="on", moderation_mode="shadow", max_audio_per_10min=5),
        hits_10m=5,
    )

    res["whatsapp"].download_media.assert_called_once()
    assert res["sent"] and AUDIO_LIMIT_REACHED not in res["sent"]
    logged = [call[0][0] for call in res["mod_repo"].log_event.call_args_list]
    assert any(ev["category"] == "audio_flood" and ev["action"] == "would_block" for ev in logged)


def test_active_mute_sends_notice_once_then_silently_drops_subsequent_audio():
    future = datetime.now(timezone.utc) + timedelta(minutes=25)
    transcriber = FakeTranscriber()

    first = _run_flush(
        _session([_audio_msg("SM-M1", "M1")]),
        transcriber=transcriber,
        phone_state={"audio_muted_until": future},
        mark_mute_notified=True,
    )
    assert first["sent"] == [AUDIO_MUTED]
    first["whatsapp"].download_media.assert_not_called()
    first["llm"].extract.assert_not_called()

    second = _run_flush(
        _session([_audio_msg("SM-M2", "M2")]),
        transcriber=transcriber,
        phone_state={"audio_muted_until": future},
        mark_mute_notified=False,
    )
    assert second["sent"] == []
    second["whatsapp"].download_media.assert_not_called()
    second["llm"].extract.assert_not_called()
    second["usage"].reserve.assert_not_called()


# --- Review Focus #3: Moaning / non-speech rejection & strike escalation -----


def test_non_speech_rejects_without_echo_or_transcript_and_escalates_mute():
    muted_until = datetime.now(timezone.utc) + timedelta(minutes=30)
    transcriber = FakeTranscriber([TranscriptionError("non_speech")])
    res = _run_flush(
        _session([_audio_msg("SM-NS", "M_NS", sha256="sha-moan")]),
        transcriber=transcriber,
        record_strike_result={
            "action": "muted_30m",
            "state": {"audio_muted_until": muted_until},
            "should_notify": True,
            "muted_until": muted_until,
        },
    )

    assert AUDIO_NON_SPEECH in res["sent"]
    assert AUDIO_MUTED in res["sent"]
    assert AUDIO_FAILURE not in res["sent"]
    assert all("No recibimos mensajes" not in msg for msg in res["sent"])
    res["llm"].extract.assert_not_called()
    res["usage"].reserve.assert_not_called()
    res["cache_repo"].put.assert_not_called()
    stamped = [
        call[0][1]
        for call in res["inbound_repo"].update_fields.call_args_list
        if call[0][0] == "SM-NS"
    ]
    assert any(d.get("transcription_status") == "failed:non_speech" for d in stamped)
    assert all("transcript_text" not in d for d in stamped)
    res["mod_repo"].record_strike.assert_called_once()
    res["notifier"].push_admins_moderation.assert_called_once()


def test_severe_abuse_blocks_even_with_vehicle_and_24h_mute_notifies_managers():
    muted_until = datetime.now(timezone.utc) + timedelta(hours=24)
    transcriber = FakeTranscriber(
        [
            TranscriptResult(
                text="te voy a matar si no mandas balatas de Jetta 2015",
                seconds=5.0,
                cut=False,
                provider="groq",
                model="m",
            )
        ]
    )
    res = _run_flush(
        _session([_audio_msg("SM-AB", "M_AB", sha256="sha-abuse")]),
        transcriber=transcriber,
        record_strike_result={
            "action": "muted_24h",
            "state": {"audio_muted_until": muted_until},
            "should_notify": True,
            "muted_until": muted_until,
        },
    )

    assert AUDIO_ABUSE_REJECTED in res["sent"]
    assert AUDIO_MUTED in res["sent"]
    assert all("te voy a matar" not in msg.lower() for msg in res["sent"])
    res["llm"].extract.assert_not_called()
    res["usage"].reserve.assert_not_called()
    res["cache_repo"].put.assert_not_called()
    stamped = [
        call[0][1]
        for call in res["inbound_repo"].update_fields.call_args_list
        if call[0][0] == "SM-AB"
    ]
    assert any(d.get("transcription_status") == "blocked:abuse_severe" for d in stamped)
    assert all("transcript_text" not in d for d in stamped)
    res["notifier"].push_admins_moderation.assert_called_once()
    res["notifier"].push_managers_audio_mute.assert_called_once()


def test_moderation_shadow_mode_allows_abuse_and_logs_would_block():
    transcriber = FakeTranscriber(
        [
            TranscriptResult(
                text="te voy a matar balatas Jetta 2015",
                seconds=4.0,
                cut=False,
                provider="groq",
                model="m",
            )
        ]
    )
    res = _run_flush(
        _session([_audio_msg("SM-SHAB", "M_SHAB")]),
        transcriber=transcriber,
        cfg=BotConfig(transcription_mode="on", moderation_mode="shadow"),
    )

    assert AUDIO_ABUSE_REJECTED not in res["sent"]
    res["mod_repo"].record_strike.assert_not_called()
    res["llm"].extract.assert_called_once()
    logged = [call[0][0] for call in res["mod_repo"].log_event.call_args_list]
    assert any(ev["category"] == "abuse_severe" and ev["action"] == "would_block" for ev in logged)


# --- Review Focus #4: Byte cap, pre-quota skip & sha256 cache hit ------------


def test_download_passes_configured_max_bytes_and_cache_hit_skips_meta_whisper_and_billing():
    transcriber = FakeTranscriber(
        [TranscriptResult(text="Jetta 2015 balatas", seconds=7.0, cut=False, provider="groq", model="m")]
    )
    miss = _run_flush(
        _session([_audio_msg("SM-C1", "M1", sha256="sha-same")]),
        transcriber=transcriber,
        cfg=BotConfig(transcription_mode="on", moderation_mode="enforce", audio_max_bytes=1_572_864),
        cached=None,
    )
    miss["whatsapp"].download_media.assert_called_once_with("M1", max_bytes=1_572_864)
    miss["usage"].record_audio.assert_called_once()
    miss["mod_repo"].record_audio_hit.assert_called_once()
    miss["cache_repo"].put.assert_called_once()

    hit = _run_flush(
        _session([_audio_msg("SM-C2", "M2", sha256="sha-same")]),
        transcriber=FakeTranscriber(),
        cached={
            "text": "Jetta 2015 balatas",
            "seconds": 7.0,
            "cut": False,
            "provider": "groq",
            "model": "m",
        },
    )
    hit["whatsapp"].download_media.assert_not_called()
    hit["usage"].record_audio.assert_not_called()
    hit["mod_repo"].record_audio_hit.assert_not_called()
    assert hit["llm"].extract.call_args[0][0] == ["Jetta 2015 balatas"]


def test_store_quota_preflight_blocks_audio_before_download():
    transcriber = FakeTranscriber()
    res = _run_flush(
        _session([_audio_msg("SM-Q", "M_Q")]),
        transcriber=transcriber,
        can_process_audio=(False, "quota_store"),
    )

    assert res["sent"]
    assert AUDIO_LIMIT_REACHED not in res["sent"]
    assert AUDIO_FAILURE not in res["sent"]
    assert "No recibimos mensajes" not in res["sent"][0]
    res["whatsapp"].download_media.assert_not_called()
    assert transcriber.calls == []
    res["llm"].extract.assert_not_called()
    res["notifier"].push_managers.assert_called_once()
    logged = [call[0][0] for call in res["mod_repo"].log_event.call_args_list]
    assert any(ev["category"] == "quota_store" for ev in logged)


def test_quota_audio_preflight_still_sends_audio_limit_reached():
    transcriber = FakeTranscriber()
    res = _run_flush(
        _session([_audio_msg("SM-QA", "M_QA")]),
        transcriber=transcriber,
        can_process_audio=(False, "quota_audio"),
    )
    assert res["sent"] == [AUDIO_LIMIT_REACHED]
    res["whatsapp"].download_media.assert_not_called()
    assert transcriber.calls == []
    res["llm"].extract.assert_not_called()


def test_quota_store_mixed_burst_skips_audio_and_lets_flush_hit_reserve():
    transcriber = FakeTranscriber()
    res = _run_flush(
        _session([_audio_msg("SM-QM1", "M_QM1"), _text_msg("SM-QM2", "Jetta 2015 balatas")]),
        transcriber=transcriber,
        can_process_audio=(False, "quota_store"),
    )
    assert AUDIO_LIMIT_REACHED not in res["sent"]
    res["whatsapp"].download_media.assert_not_called()
    res["usage"].reserve.assert_called_once()
    res["llm"].extract.assert_called_once()
    assert res["llm"].extract.call_args[0][0] == ["Jetta 2015 balatas"]


# --- Review Focus #5: Global circuit breaker ---------------------------------


def test_circuit_breaker_flips_global_transcription_off_and_notifies_admins():
    transcriber = FakeTranscriber()
    res = _run_flush(
        _session([_audio_msg("SM-CB", "M_CB")]),
        transcriber=transcriber,
        can_process_audio=(False, "circuit_breaker"),
    )

    res["set_global_bot_config"].assert_called_once_with(
        {"transcription_mode": "off"}, "system:circuit_breaker"
    )
    res["notifier"].push_admins_circuit_breaker.assert_called_once_with("circuit_breaker")
    res["whatsapp"].download_media.assert_not_called()
    assert AUDIO_FAILURE in res["sent"]
    logged = [call[0][0] for call in res["mod_repo"].log_event.call_args_list]
    assert any(ev["category"] == "circuit_breaker" for ev in logged)


def test_circuit_breaker_repeated_hits_from_override_store_notify_once():
    transcriber = FakeTranscriber()
    first = _run_flush(
        _session([_audio_msg("SM-CB1", "M_CB1")]),
        transcriber=transcriber,
        cfg=BotConfig(transcription_mode="on", moderation_mode="enforce"),
        can_process_audio=(False, "circuit_breaker"),
        mark_mute_notified=True,
    )
    assert AUDIO_FAILURE in first["sent"]
    first["whatsapp"].download_media.assert_not_called()
    first["set_global_bot_config"].assert_called_once_with(
        {"transcription_mode": "off"}, "system:circuit_breaker"
    )
    first["notifier"].push_admins_circuit_breaker.assert_called_once_with("circuit_breaker")

    second = _run_flush(
        _session([_audio_msg("SM-CB2", "M_CB2")]),
        transcriber=transcriber,
        cfg=BotConfig(transcription_mode="on", moderation_mode="enforce"),
        can_process_audio=(False, "circuit_breaker"),
        mark_mute_notified=False,
    )
    assert AUDIO_FAILURE in second["sent"]
    second["whatsapp"].download_media.assert_not_called()
    second["set_global_bot_config"].assert_not_called()
    second["notifier"].push_admins_circuit_breaker.assert_not_called()
    second["mod_repo"].log_event.assert_not_called()


def test_moderation_shadow_mode_does_not_mask_text_echo_pos_or_cache():
    original = "No mames necesito unas balatas delanteras para un Jetta 2015"
    transcriber = FakeTranscriber(
        [TranscriptResult(text=original, seconds=5.0, cut=False, provider="groq", model="m")]
    )
    res = _run_flush(
        _session([_audio_msg("SM-SHM", "M_SHM", sha256="sha-shadow-mask")]),
        transcriber=transcriber,
        cfg=BotConfig(transcription_mode="on", moderation_mode="shadow"),
    )
    assert res["sent"]
    assert "no mames" in res["sent"][0].lower()
    assert "***" not in res["sent"][0]
    assert res["llm"].extract.call_args[0][0] == [original]
    res["cache_repo"].put.assert_called_once()
    assert res["cache_repo"].put.call_args[0][2]["text"] == original
    stamped = [
        call[0][1]
        for call in res["inbound_repo"].update_fields.call_args_list
        if call[0][0] == "SM-SHM"
    ]
    assert any(d.get("transcript_text") == original for d in stamped)
    logged = [call[0][0] for call in res["mod_repo"].log_event.call_args_list]
    assert any(
        ev["category"] == "profanity_masked" and ev["action"] == "would_mask" and ev["mode"] == "shadow"
        for ev in logged
    )


def test_mid_burst_mute_skips_remaining_audio_but_keeps_text_bubbles():
    muted_until = datetime.now(timezone.utc) + timedelta(minutes=30)
    transcriber = FakeTranscriber(
        [
            TranscriptResult(
                text="te voy a matar",
                seconds=3.0,
                cut=False,
                provider="groq",
                model="m",
            ),
            TranscriptResult(
                text="should not run",
                seconds=3.0,
                cut=False,
                provider="groq",
                model="m",
            ),
        ]
    )
    res = _run_flush(
        _session(
            [
                _audio_msg("SM-MB1", "M1"),
                _audio_msg("SM-MB2", "M2"),
                _text_msg("SM-MB3", "Jetta 2015 balatas"),
            ]
        ),
        transcriber=transcriber,
        record_strike_result={
            "action": "muted_30m",
            "state": {"audio_muted_until": muted_until},
            "should_notify": True,
            "muted_until": muted_until,
        },
    )
    assert res["whatsapp"].download_media.call_count == 1
    assert len(transcriber.calls) == 1
    assert res["mod_repo"].record_strike.call_count == 1
    assert res["llm"].extract.call_args[0][0] == ["Jetta 2015 balatas"]


def test_cached_audios_count_against_max_audio_per_burst():
    res = _run_flush(
        _session(
            [
                _audio_msg("SM-CA1", "M1", sha256="sha-cached"),
                _audio_msg("SM-CA2", "M2", sha256="sha-cached"),
                _audio_msg("SM-CA3", "M3", sha256="sha-cached"),
                _audio_msg("SM-CA4", "M4", sha256="sha-cached"),
            ]
        ),
        transcriber=FakeTranscriber(),
        cfg=BotConfig(transcription_mode="on", moderation_mode="enforce", max_audio_per_burst=3),
        cached={
            "text": "Jetta 2015 balatas",
            "seconds": 3.0,
            "cut": False,
            "provider": "groq",
            "model": "m",
        },
    )
    res["whatsapp"].download_media.assert_not_called()
    res["mod_repo"].record_audio_hit.assert_not_called()
    assert audio_burst_cap_notice(3) in res["sent"]
    assert res["llm"].extract.call_args[0][0] == [
        "Jetta 2015 balatas",
        "Jetta 2015 balatas",
        "Jetta 2015 balatas",
    ]


def test_processing_ack_suppressed_for_muted_audio_and_blocked_phones():
    from app.services.WhatsappIntakeProcessorService import WhatsappIntakeProcessorService

    future = datetime.now(timezone.utc) + timedelta(minutes=20)
    for phone_state, payload in [
        ({"bot_blocked": True}, {"message_sid": "S1", "body": "Jetta 2015", "message_type": "text"}),
        ({"audio_muted_until": future}, {"message_sid": "S2", "body": "", "message_type": "audio"}),
    ]:
        with (
            patch(f"{MOD}.session_repo") as session_repo,
            patch(f"{MOD}.inbound_repo"),
            patch(f"{MOD}.mod_repo") as mod_repo,
            patch(f"{MOD}.bot_config") as mock_bot_config,
            patch(f"{MOD}.WhatsappService") as whatsapp_cls,
            patch(f"{MOD}.LlmExtractionService"),
            patch(f"{MOD}.WhatsappSellerIdentityService"),
            patch(f"{MOD}.WhatsappCatalogMapper"),
            patch(f"{MOD}.WhatsappUsageService"),
            patch(f"{MOD}.WhatsappUsageNotifier"),
            patch(f"{MOD}.folio_service") as folio_service,
        ):
            folio_service._resolve_client_base_url.return_value = "https://app.eassymo.com"
            mock_bot_config.return_value = BotConfig(transcription_mode="on", moderation_mode="enforce")
            mod_repo.get_phone_state.return_value = phone_state
            session_repo.get_by_phone.return_value = None
            session_repo.ensure_collecting_session.return_value = {
                "status": "collecting",
                "group_id": "g1",
                "messages": [],
                "generation": 1,
            }
            session_repo.append_message.return_value = (
                {"status": "collecting", "group_id": "g1", "messages": [payload], "generation": 1},
                False,
                False,
            )
            svc = WhatsappIntakeProcessorService(transcriber=FakeTranscriber())
            svc._append_and_maybe_flush(
                from_number=PHONE,
                payload=payload,
                group_id="g1",
                creator_uid="uid-1",
                group_name="Tienda A",
            )
            whatsapp_cls.return_value.send_text_message.assert_not_called()


# --- Extra guards: burst cap, reject_non_voice_audio, bot_blocked ------------


def test_burst_cap_skips_extra_audio_and_sends_cap_notice_once():
    transcriber = FakeTranscriber(
        [
            TranscriptResult(text="Jetta 2015", seconds=3.0, cut=False, provider="groq", model="m"),
            TranscriptResult(text="balatas delanteras", seconds=3.0, cut=False, provider="groq", model="m"),
        ]
    )
    res = _run_flush(
        _session([_audio_msg("SM-1", "M1"), _audio_msg("SM-2", "M2"), _audio_msg("SM-3", "M3")]),
        transcriber=transcriber,
        cfg=BotConfig(transcription_mode="on", moderation_mode="enforce", max_audio_per_burst=2),
    )

    assert res["whatsapp"].download_media.call_count == 2
    assert audio_burst_cap_notice(2) in res["sent"]
    assert res["llm"].extract.call_args[0][0] == ["Jetta 2015", "balatas delanteras"]


def test_reject_non_voice_audio_skips_non_voice_file_without_download():
    transcriber = FakeTranscriber()
    res = _run_flush(
        _session([_audio_msg("SM-MP3", "M_MP3", voice=False)]),
        transcriber=transcriber,
        cfg=BotConfig(transcription_mode="on", moderation_mode="enforce", reject_non_voice_audio=True),
    )

    res["whatsapp"].download_media.assert_not_called()
    assert transcriber.calls == []
    assert res["sent"] == [AUDIO_NON_SPEECH]
    res["llm"].extract.assert_not_called()


def test_bot_blocked_exits_early_before_download_reserve_or_llm():
    transcriber = FakeTranscriber()
    first = _run_flush(
        _session([_audio_msg("SM-BB1", "M1")]),
        transcriber=transcriber,
        phone_state={"bot_blocked": True},
        mark_bot_block_notified=True,
    )
    assert first["sent"] == [AUDIO_BOT_BLOCKED]
    first["mod_repo"].mark_bot_block_notified.assert_called_once()
    first["mod_repo"].mark_mute_notified.assert_not_called()
    first["whatsapp"].download_media.assert_not_called()
    first["llm"].extract.assert_not_called()
    first["usage"].reserve.assert_not_called()

    second = _run_flush(
        _session([_audio_msg("SM-BB2", "M2")]),
        transcriber=transcriber,
        phone_state={"bot_blocked": True},
        mark_bot_block_notified=False,
    )
    assert second["sent"] == []
    second["whatsapp"].download_media.assert_not_called()
    second["llm"].extract.assert_not_called()
    second["usage"].reserve.assert_not_called()
