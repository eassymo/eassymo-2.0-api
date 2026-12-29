from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

from app.schemas.WhatsappExtraction import WhatsappExtractionProposal
from app.services.WhatsappBotConfig import BotConfig
from app.services.WhatsappService import MediaDownloadError
from app.services.WhatsappVoiceMessages import (
    AUDIO_FAILURE,
    MAX_HEARD_CHARS,
    MAX_HEARD_QUOTES,
    heard_lines,
)
from app.services.transcription import FakeTranscriber, TranscriptResult, TranscriptionError


def _make_proposal(
    *,
    make="Volkswagen",
    model="Jetta",
    year="2015",
    part_name="balatas delanteras",
):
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
        "from_number": "+5217779313704",
        "status": "flushing",
        "flush_token": "tok-1",
        "group_id": group_id,
        "creator_uid": creator_uid,
        "group_name": group_name,
        "messages": messages,
        "generation": 1,
        "started_at": datetime.now(timezone.utc),
    }


def _audio_msg(sid, media_id="MEDIA_1", *, via_metadata=False):
    msg = {
        "message_sid": sid,
        "body": "",
        "forwarded": True,
        "media_urls": [media_id] if media_id else [],
    }
    if via_metadata:
        msg["channel_metadata"] = '{"type": "audio"}'
    else:
        msg["message_type"] = "audio"
    return msg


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
    mode="on",
    audio_max_seconds=120,
    proposal=None,
    download_side_effect=None,
    download_return=(b"OggS-bytes", "audio/ogg; codecs=opus"),
    bot_config_fn=None,
):
    from app.services.WhatsappIntakeProcessorService import WhatsappIntakeProcessorService

    mod = "app.services.WhatsappIntakeProcessorService"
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
        patch(f"{mod}.session_repo") as session_repo,
        patch(f"{mod}.inbound_repo") as inbound_repo,
        patch(f"{mod}.pending_repo") as pending_repo,
        patch(f"{mod}.folio_service") as folio_service,
        patch(f"{mod}.shadow_repo") as shadow_repo,
        patch(f"{mod}.WhatsappService") as whatsapp_cls,
        patch(f"{mod}.LlmExtractionService") as llm_cls,
        patch(f"{mod}.WhatsappSellerIdentityService") as identity_cls,
        patch(f"{mod}.WhatsappCatalogMapper") as catalog_cls,
        patch(f"{mod}.WhatsappUsageService") as usage_cls,
        patch(f"{mod}.MySQLSessionLocal", None),
        patch(f"{mod}.clarify") as clarify,
        patch(f"{mod}.bot_config") as mock_bot_config,
    ):
        session_repo.get_by_phone.return_value = {
            "status": "flushing",
            "flush_token": "tok-1",
        }
        inbound_repo.find_by_message_sid.return_value = {
            "direction": "inbound",
            "kind": "content",
        }
        pending_repo.get_last_share_token.return_value = None
        folio_service.create.return_value = fake_folio
        folio_service.update.return_value = fake_folio
        folio_service._resolve_client_base_url.return_value = "https://app.eassymo.com"
        folio_service._normalize_vehicle.side_effect = lambda v: v
        folio_service.list_sibling_folios.return_value = []
        identity_cls.return_value.is_entitled.return_value = True
        usage_cls.return_value.check_burst_guard.return_value = True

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
        clarify.find_drafts_with_open_questions.return_value = []
        clarify.derive_pending_questions.return_value = []
        clarify.merge_pending_questions.return_value = []
        clarify.append_alert_lines.side_effect = lambda base, _folio: base
        clarify.map_evidence_sids.return_value = {}
        clarify.folio_code_of.return_value = "F-123"

        if download_side_effect is not None:
            whatsapp_cls.return_value.download_media.side_effect = download_side_effect
        else:
            whatsapp_cls.return_value.download_media.return_value = download_return

        def _capture_send(to, body, media_url=None):
            sent.append(body)
            return {"message_sid": f"out-{len(sent)}", "success": True}

        whatsapp_cls.return_value.send_text_message.side_effect = _capture_send
        whatsapp_cls.return_value.native_reactions_enabled = False

        llm_cls.return_value.extract.return_value = proposal or _make_proposal()

        if bot_config_fn is not None:
            mock_bot_config.side_effect = bot_config_fn
        else:
            mock_bot_config.return_value = BotConfig(
                transcription_mode=mode,
                audio_max_seconds=audio_max_seconds,
            )

        svc = WhatsappIntakeProcessorService(transcriber=transcriber)
        svc._flush_session("+5217779313704", session)

        return {
            "sent": sent,
            "llm": llm_cls.return_value,
            "whatsapp": whatsapp_cls.return_value,
            "inbound_repo": inbound_repo,
            "shadow_repo": shadow_repo,
            "usage": usage_cls.return_value,
            "folio_service": folio_service,
            "session_repo": session_repo,
            "bot_config": mock_bot_config,
        }


# ---------------------------------------------------------------------------
# heard_lines unit tests
# ---------------------------------------------------------------------------


def test_heard_lines_collapses_whitespace_caps_at_3_and_truncates_to_120():
    long_text = "balatas " * 30
    out = heard_lines(
        [
            ("   ", False),
            ("  Jetta   2015\nbalatas ", False),
            (long_text, False),
            ("Tercer audio", True),
            ("Cuarto audio no entra", False),
        ],
        max_seconds=120,
    )
    lines = out.split("\n")
    assert len(lines) == MAX_HEARD_QUOTES
    assert lines[0] == "Escuché el audio: «Jetta 2015 balatas»"
    inner_second = lines[1].split("«")[1].split("»")[0]
    assert len(inner_second) == MAX_HEARD_CHARS
    assert inner_second.endswith("…")
    assert lines[2] == "Escuché el audio: «Tercer audio» (escuché los primeros 2 minutos)"


def test_heard_lines_singular_minute_and_empty_input():
    assert heard_lines([]) == ""
    assert heard_lines([("   ", True)]) == ""
    assert (
        heard_lines([("algo", True)], max_seconds=60)
        == "Escuché el audio: «algo» (escuché los primeros 1 minuto)"
    )


# ---------------------------------------------------------------------------
# Burst transcription integration tests
# ---------------------------------------------------------------------------


def test_buffer_message_carries_message_type_and_media_urls():
    from app.services.WhatsappIntakeProcessorService import WhatsappIntakeProcessorService

    with (
        patch("app.services.WhatsappIntakeProcessorService.WhatsappService"),
        patch("app.services.WhatsappIntakeProcessorService.LlmExtractionService"),
        patch("app.services.WhatsappIntakeProcessorService.WhatsappSellerIdentityService"),
        patch("app.services.WhatsappIntakeProcessorService.WhatsappUsageService"),
    ):
        svc = WhatsappIntakeProcessorService(transcriber=FakeTranscriber())
        buffered = svc._buffer_message(
            {
                "message_sid": "wamid.1",
                "body": "",
                "message_type": "audio",
                "media_urls": ["MEDIA_1"],
            }
        )
        assert buffered["message_type"] == "audio"
        assert buffered["media_urls"] == ["MEDIA_1"]

        fallback = svc._buffer_message(
            {
                "message_sid": "wamid.2",
                "body": "",
                "channel_metadata": '{"type": "audio"}',
                "media_urls": ["MEDIA_2"],
            }
        )
        assert fallback["message_type"] == "audio"
        assert fallback["media_urls"] == ["MEDIA_2"]


def test_on_mode_single_voice_note_extracts_quotes_stamps_and_meters():
    transcriber = FakeTranscriber(
        [
            TranscriptResult(
                text="Necesito balatas delanteras para Jetta 2015",
                seconds=11.4,
                cut=False,
                provider="groq",
                model="whisper-large-v3-turbo",
            )
        ]
    )
    res = _run_flush(_session([_audio_msg("SM-A1", "MEDIA_A1")]), transcriber=transcriber, mode="on")

    res["whatsapp"].download_media.assert_called_once_with("MEDIA_A1", max_bytes=1_572_864)
    assert res["llm"].extract.call_args[0][0] == ["Necesito balatas delanteras para Jetta 2015"]
    assert res["sent"]
    assert res["sent"][0].startswith(
        "Escuché el audio: «Necesito balatas delanteras para Jetta 2015»\n\n"
    )
    assert AUDIO_FAILURE not in res["sent"]
    res["usage"].record_audio.assert_called_once()
    args, kwargs = res["usage"].record_audio.call_args
    assert args[1] == "MEDIA_A1"
    assert args[2] == pytest.approx(11.4)
    assert kwargs["status"] == "ok"
    assert kwargs["provider"] == "groq"
    assert kwargs["model"] == "whisper-large-v3-turbo"
    stamped = [
        call[0][1]
        for call in res["inbound_repo"].update_fields.call_args_list
        if call[0][0] == "SM-A1"
    ]
    assert any(
        d.get("transcription_status") == "ok"
        and d.get("transcript_text") == "Necesito balatas delanteras para Jetta 2015"
        and d.get("audio_seconds") == pytest.approx(11.4)
        and d.get("audio_cut") is False
        and d.get("message_type") == "audio"
        for d in stamped
    )
    res["shadow_repo"].insert.assert_not_called()


def test_on_mode_mixed_burst_preserves_arrival_order_and_quotes_both_notes():
    transcriber = FakeTranscriber(
        [
            TranscriptResult(text="Hola es un Jetta 2015", seconds=4.0, cut=False, provider="groq", model="m"),
            TranscriptResult(text="balatas delanteras", seconds=3.0, cut=False, provider="groq", model="m"),
        ]
    )
    session = _session(
        [
            _audio_msg("SM-1", "M1"),
            _text_msg("SM-2", "motor 2.0"),
            _audio_msg("SM-3", "M2", via_metadata=True),
        ]
    )
    res = _run_flush(session, transcriber=transcriber, mode="on")

    assert res["llm"].extract.call_args[0][0] == [
        "Hola es un Jetta 2015",
        "motor 2.0",
        "balatas delanteras",
    ]
    assert res["sent"][0].startswith(
        "Escuché el audio: «Hola es un Jetta 2015»\n"
        "Escuché el audio: «balatas delanteras»\n\n"
    )


def test_on_mode_cut_210s_note_adds_cut_suffix_and_meters_full_duration():
    transcriber = FakeTranscriber(
        [
            TranscriptResult(
                text="Jetta 2015 balatas delanteras",
                seconds=210.0,
                cut=True,
                provider="groq",
                model="whisper-large-v3-turbo",
            )
        ]
    )
    res = _run_flush(
        _session([_audio_msg("SM-LONG", "M_LONG")]),
        transcriber=transcriber,
        mode="on",
        audio_max_seconds=120,
    )

    assert res["sent"][0].startswith(
        "Escuché el audio: «Jetta 2015 balatas delanteras» (escuché los primeros 2 minutos)\n\n"
    )
    assert res["usage"].record_audio.call_args[0][2] == pytest.approx(210.0)


def test_on_mode_partial_failure_sends_audio_failure_once_and_processes_text():
    transcriber = FakeTranscriber([TranscriptionError("timeout")])
    session = _session(
        [
            _audio_msg("SM-BAD", "M_BAD"),
            _text_msg("SM-TXT", "Jetta 2015 balatas"),
        ]
    )
    res = _run_flush(session, transcriber=transcriber, mode="on")

    assert res["sent"].count(AUDIO_FAILURE) == 1
    assert res["llm"].extract.call_args[0][0] == ["Jetta 2015 balatas"]
    assert res["folio_service"].create.call_count == 1
    stamped = [
        call[0][1]
        for call in res["inbound_repo"].update_fields.call_args_list
        if call[0][0] == "SM-BAD"
    ]
    assert any(d.get("transcription_status") == "failed:timeout" for d in stamped)


def test_on_mode_audio_only_failure_skips_extract_and_does_not_charge_solicitud():
    transcriber = FakeTranscriber([TranscriptionError("empty")])
    res = _run_flush(
        _session([_audio_msg("SM-ONLY", "M_ONLY")]),
        transcriber=transcriber,
        mode="on",
    )

    assert res["sent"] == [AUDIO_FAILURE]
    assert all("No recibimos mensajes" not in msg for msg in res["sent"])
    res["llm"].extract.assert_not_called()
    res["usage"].reserve.assert_not_called()


def test_on_mode_audio_only_download_failure_skips_extract_and_charges_zero():
    transcriber = FakeTranscriber()
    res = _run_flush(
        _session([_audio_msg("SM-DL", "M_DL")]),
        transcriber=transcriber,
        mode="on",
        download_side_effect=MediaDownloadError("too_large"),
    )

    assert res["sent"] == [AUDIO_FAILURE]
    res["llm"].extract.assert_not_called()
    res["usage"].reserve.assert_not_called()
    stamped = [
        call[0][1]
        for call in res["inbound_repo"].update_fields.call_args_list
        if call[0][0] == "SM-DL"
    ]
    assert any(d.get("transcription_status") == "failed:too_large" for d in stamped)


def test_shadow_mode_transcribes_meters_stores_and_attaches_folio_without_altering_reply():
    transcriber = FakeTranscriber(
        [
            TranscriptResult(
                text="secreto shadow transcript",
                seconds=9.5,
                cut=False,
                provider="groq",
                model="whisper-large-v3-turbo",
            )
        ]
    )
    session = _session(
        [
            _audio_msg("SM-SH", "M_SH"),
            _text_msg("SM-TXT", "Jetta 2015 balatas"),
        ]
    )
    res = _run_flush(session, transcriber=transcriber, mode="shadow")

    res["usage"].record_audio.assert_called_once()
    res["shadow_repo"].insert.assert_called_once()
    shadow_doc = res["shadow_repo"].insert.call_args[0][0]
    assert shadow_doc["text"] == "secreto shadow transcript"
    assert shadow_doc["message_sid"] == "SM-SH"
    assert shadow_doc["group_id"] == "g1"
    assert shadow_doc["seconds"] == pytest.approx(9.5)
    assert shadow_doc["cut"] is False
    assert shadow_doc["provider"] == "groq"
    assert shadow_doc["model"] == "whisper-large-v3-turbo"
    res["shadow_repo"].attach_folio.assert_called_once_with(shadow_doc["burst_id"], "folio-123")

    assert res["llm"].extract.call_args[0][0] == ["Jetta 2015 balatas"]
    assert all("secreto shadow transcript" not in msg for msg in res["sent"])
    assert all("Escuché el audio" not in msg for msg in res["sent"])
    assert AUDIO_FAILURE not in res["sent"]
    for call in res["inbound_repo"].update_fields.call_args_list:
        assert "transcript_text" not in call[0][1]


def test_off_mode_and_kill_switch_flipped_before_flush_skip_download_and_whisper():
    transcriber = FakeTranscriber(
        [TranscriptResult(text="should not run", seconds=5.0, cut=False, provider="groq", model="m")]
    )
    # Simulate mode being flipped from "on" -> "off" right before flush runs.
    current_mode = ["off"]
    res = _run_flush(
        _session([_audio_msg("SM-OFF", "M_OFF")]),
        transcriber=transcriber,
        bot_config_fn=lambda _gid: BotConfig(transcription_mode=current_mode[0]),
    )

    assert res["sent"] == [AUDIO_FAILURE]
    res["whatsapp"].download_media.assert_not_called()
    assert transcriber.calls == []
    res["llm"].extract.assert_not_called()
    res["usage"].reserve.assert_not_called()


def test_pure_text_burst_does_not_call_bot_config_or_download():
    transcriber = FakeTranscriber()
    res = _run_flush(
        _session([_text_msg("SM-TXT", "Jetta 2015 balatas")]),
        transcriber=transcriber,
        mode="on",
    )

    res["bot_config"].assert_not_called()
    res["whatsapp"].download_media.assert_not_called()
    assert transcriber.calls == []
    assert res["sent"][0].startswith("Borrador listo en Eassymo POS.")


def test_superseded_flush_does_not_send_audio_failure():
    from app.services.WhatsappIntakeProcessorService import WhatsappIntakeProcessorService

    mod = "app.services.WhatsappIntakeProcessorService"
    with (
        patch(f"{mod}.session_repo") as session_repo,
        patch(f"{mod}.inbound_repo") as inbound_repo,
        patch(f"{mod}.WhatsappService") as whatsapp_cls,
        patch(f"{mod}.LlmExtractionService"),
        patch(f"{mod}.WhatsappSellerIdentityService") as identity_cls,
        patch(f"{mod}.WhatsappUsageService") as usage_cls,
        patch(f"{mod}.bot_config") as mock_bot_config,
    ):
        # Owned during initial check, superseded before _send_bot_message.
        session_repo.get_by_phone.side_effect = [
            {"status": "flushing", "flush_token": "tok-1"},
            {"status": "flushing", "flush_token": "tok-OTHER"},
            {"status": "flushing", "flush_token": "tok-OTHER"},
        ]
        inbound_repo.find_by_message_sid.return_value = None
        identity_cls.return_value.is_entitled.return_value = True
        usage_cls.return_value.check_burst_guard.return_value = True
        mock_bot_config.return_value = BotConfig(transcription_mode="off")

        svc = WhatsappIntakeProcessorService(transcriber=FakeTranscriber())
        svc._flush_session("+5217779313704", _session([_audio_msg("SM-1", "M1")]))

        whatsapp_cls.return_value.send_text_message.assert_not_called()


@pytest.mark.parametrize("mode", ["off", "on"])
def test_audio_plus_listo_command_filters_command_and_does_not_charge_or_extract(mode):
    transcriber = FakeTranscriber([TranscriptionError("empty")])
    session = _session([_audio_msg("SM-A", "M_A"), _text_msg("SM-L", "LISTO")])
    res = _run_flush(session, transcriber=transcriber, mode=mode)

    assert res["sent"] == [AUDIO_FAILURE]
    res["llm"].extract.assert_not_called()
    res["usage"].reserve.assert_not_called()


def test_on_mode_audio_plus_listo_does_not_leak_command_into_extraction():
    transcriber = FakeTranscriber(
        [TranscriptResult(text="Jetta 2015 balatas", seconds=5.0, cut=False, provider="groq", model="m")]
    )
    session = _session([_audio_msg("SM-A", "M_A"), _text_msg("SM-L", "LISTO")])
    res = _run_flush(session, transcriber=transcriber, mode="on")

    assert res["llm"].extract.call_args[0][0] == ["Jetta 2015 balatas"]
