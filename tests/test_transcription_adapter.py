from unittest.mock import MagicMock, patch

import pytest
import requests

from app.services.transcription import (
    DEFAULT_SPANISH_PARTS_PROMPT,
    FakeTranscriber,
    OpenAiCompatibleWhisperTranscriber,
    Transcriber,
    TranscriptResult,
    TranscriptionError,
    get_transcriber,
)


_ENV_KEYS = (
    "WHATSAPP_TRANSCRIBER",
    "WHATSAPP_TRANSCRIBER_API_KEY",
    "WHATSAPP_TRANSCRIBER_BASE_URL",
    "WHATSAPP_TRANSCRIBER_MODEL",
    "WHATSAPP_TRANSCRIBER_PROVIDER",
    "GROQ_API_KEY",
    "OPENAI_API_KEY",
)


@pytest.fixture(autouse=True)
def _clean_transcriber_env(monkeypatch):
    for key in _ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


def _mock_response(status_code=200, json_data=None, json_error=None):
    resp = MagicMock()
    resp.status_code = status_code
    if json_error is not None:
        resp.json.side_effect = json_error
    else:
        resp.json.return_value = json_data
    return resp


def test_groq_default_config_posts_multipart_verbose_json(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "gsk_test")
    transcriber = OpenAiCompatibleWhisperTranscriber()

    assert transcriber.provider == "groq"
    assert transcriber.model == "whisper-large-v3-turbo"
    assert transcriber.base_url == "https://api.groq.com/openai/v1"

    audio_bytes = b"OggS-audio-bytes"
    payload = {
        "text": "Necesito balatas para Tsuru 2010",
        "duration": 8.4,
        "segments": [
            {
                "start": 0.0,
                "end": 8.4,
                "text": "Necesito balatas para Tsuru 2010",
                "no_speech_prob": 0.02,
            }
        ],
    }

    with patch(
        "app.services.transcription.openai_whisper.requests.post",
        return_value=_mock_response(200, payload),
    ) as mock_post:
        result = transcriber.transcribe(audio_bytes, "audio/ogg; codecs=opus")

    assert result == TranscriptResult(
        text="Necesito balatas para Tsuru 2010",
        seconds=8.4,
        cut=False,
        provider="groq",
        model="whisper-large-v3-turbo",
    )
    mock_post.assert_called_once()
    url = mock_post.call_args.args[0]
    kwargs = mock_post.call_args.kwargs
    assert url == "https://api.groq.com/openai/v1/audio/transcriptions"
    assert kwargs["headers"] == {"Authorization": "Bearer gsk_test"}
    assert kwargs["files"] == {"file": ("audio.ogg", audio_bytes, "audio/ogg")}
    assert kwargs["data"] == {
        "model": "whisper-large-v3-turbo",
        "language": "es",
        "response_format": "verbose_json",
        "prompt": DEFAULT_SPANISH_PARTS_PROMPT,
    }
    assert kwargs["timeout"] == 30


def test_openai_fallback_when_only_openai_api_key_set(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk_test")
    transcriber = OpenAiCompatibleWhisperTranscriber()

    assert transcriber.provider == "openai"
    assert transcriber.model == "whisper-1"
    assert transcriber.base_url == "https://api.openai.com/v1"

    with patch(
        "app.services.transcription.openai_whisper.requests.post",
        return_value=_mock_response(
            200,
            {"text": "Filtro de aceite para Jetta", "duration": 4.2},
        ),
    ) as mock_post:
        result = transcriber.transcribe(b"mp3-bytes", "audio/mpeg")

    assert result == TranscriptResult(
        text="Filtro de aceite para Jetta",
        seconds=4.2,
        cut=False,
        provider="openai",
        model="whisper-1",
    )
    assert mock_post.call_args.args[0] == "https://api.openai.com/v1/audio/transcriptions"
    assert mock_post.call_args.kwargs["files"] == {"file": ("audio.mp3", b"mp3-bytes", "audio/mpeg")}
    assert mock_post.call_args.kwargs["data"]["model"] == "whisper-1"


def test_custom_env_overrides_and_mime_extension_mapping(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "gsk_ignored")
    monkeypatch.setenv("WHATSAPP_TRANSCRIBER_API_KEY", "custom_key")
    monkeypatch.setenv("WHATSAPP_TRANSCRIBER_BASE_URL", "https://whisper.example.internal/v1/")
    monkeypatch.setenv("WHATSAPP_TRANSCRIBER_MODEL", "faster-whisper-large-v3")

    transcriber = OpenAiCompatibleWhisperTranscriber()
    assert transcriber.provider == "custom"
    assert transcriber.model == "faster-whisper-large-v3"

    with patch(
        "app.services.transcription.openai_whisper.requests.post",
        return_value=_mock_response(200, {"text": "Bujías para Versa", "duration": 3.0}),
    ) as mock_post:
        result = transcriber.transcribe(b"m4a-bytes", "audio/mp4; codecs=mp4a.40.2")

    assert result.provider == "custom"
    assert result.model == "faster-whisper-large-v3"
    assert mock_post.call_args.args[0] == "https://whisper.example.internal/v1/audio/transcriptions"
    assert mock_post.call_args.kwargs["headers"] == {"Authorization": "Bearer custom_key"}
    assert mock_post.call_args.kwargs["files"] == {"file": ("audio.m4a", b"m4a-bytes", "audio/mp4")}


def test_long_audio_cuts_segments_at_max_seconds_and_keeps_full_duration(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "gsk_test")
    transcriber = OpenAiCompatibleWhisperTranscriber()

    payload = {
        "duration": 210.0,
        "segments": [
            {"start": 0.0, "end": 60.0, "text": "  Jetta   2015 "},
            {"start": 60.0, "end": 119.5, "text": "balatas delanteras"},
            {"start": 120.0, "end": 210.0, "text": "y también para otro carro"},
        ],
    }

    with patch(
        "app.services.transcription.openai_whisper.requests.post",
        return_value=_mock_response(200, payload),
    ):
        result = transcriber.transcribe(b"ogg", "audio/ogg", max_seconds=120)

    assert result.text == "Jetta 2015 balatas delanteras"
    assert result.cut is True
    assert result.seconds == 210.0


def test_duration_falls_back_to_max_segment_end_when_missing(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "gsk_test")
    transcriber = OpenAiCompatibleWhisperTranscriber()

    payload = {
        "duration": 0,
        "segments": [
            {"start": 0.0, "end": 4.5, "text": "Amortiguadores"},
            {"start": 4.5, "end": 11.25, "text": "para Aveo"},
        ],
    }

    with patch(
        "app.services.transcription.openai_whisper.requests.post",
        return_value=_mock_response(200, payload),
    ):
        result = transcriber.transcribe(b"wav", "audio/wav")

    assert result.text == "Amortiguadores para Aveo"
    assert result.seconds == 11.25
    assert result.cut is False


@pytest.mark.parametrize(
    "payload",
    [
        {"text": "", "duration": 2.0},
        {"text": "   ", "duration": 2.0},
        {"text": "...", "duration": 2.0},
        {
            "duration": 5.0,
            "segments": [
                {
                    "start": 0.0,
                    "end": 5.0,
                    "text": "Subtítulos realizados por la comunidad de Amara.org",
                    "no_speech_prob": 0.9,
                }
            ],
        },
        {
            "duration": 5.0,
            "segments": [
                {
                    "start": 0.0,
                    "end": 2.5,
                    "text": "Subtítulos realizados por la comunidad de Amara.org",
                    "no_speech_prob": 0.95,
                },
                {
                    "start": 2.5,
                    "end": 5.0,
                    "text": "Gracias por ver",
                    "no_speech_prob": 0.92,
                },
            ],
        },
    ],
)
def test_empty_punctuation_or_high_no_speech_hallucination_raises_empty(monkeypatch, payload):
    monkeypatch.setenv("GROQ_API_KEY", "gsk_test")
    transcriber = OpenAiCompatibleWhisperTranscriber()

    with patch(
        "app.services.transcription.openai_whisper.requests.post",
        return_value=_mock_response(200, payload),
    ):
        with pytest.raises(TranscriptionError) as exc:
            transcriber.transcribe(b"ogg", "audio/ogg")

    assert exc.value.reason == "empty"


def test_timeout_429_http_invalid_json_and_missing_key_errors(monkeypatch):
    # Missing API key: 0 HTTP calls
    unconfigured = OpenAiCompatibleWhisperTranscriber()
    with patch("app.services.transcription.openai_whisper.requests.post") as mock_post:
        with pytest.raises(TranscriptionError) as exc:
            unconfigured.transcribe(b"ogg", "audio/ogg")
    assert exc.value.reason == "not_configured"
    assert mock_post.call_count == 0


def test_empty_audio_fast_fails_and_malformed_segments_raise_http(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "gsk_test")
    transcriber = OpenAiCompatibleWhisperTranscriber()

    with patch("app.services.transcription.openai_whisper.requests.post") as mock_post:
        with pytest.raises(TranscriptionError) as exc:
            transcriber.transcribe(b"", "audio/ogg")
    assert exc.value.reason == "empty"
    assert mock_post.call_count == 0

    with patch(
        "app.services.transcription.openai_whisper.requests.post",
        return_value=_mock_response(200, {"duration": "bad", "segments": []}),
    ):
        with pytest.raises(TranscriptionError) as exc:
            transcriber.transcribe(b"ogg", "audio/aac")
    assert exc.value.reason == "http"

    with patch(
        "app.services.transcription.openai_whisper.requests.post",
        return_value=_mock_response(200, {"duration": 3.0, "segments": ["not-a-dict"]}),
    ):
        with pytest.raises(TranscriptionError) as exc:
            transcriber.transcribe(b"ogg", "audio/amr")
    assert exc.value.reason == "http"

    with patch(
        "app.services.transcription.openai_whisper.requests.post",
        return_value=_mock_response(200, {"duration": 3.0, "text": "bujías aveo"}),
    ) as mock_post:
        res = transcriber.transcribe(b"m4a", "audio/x-m4a")
    assert res.text == "bujías aveo"
    assert mock_post.call_args.kwargs["files"]["file"][0] == "audio.m4a"

    monkeypatch.setenv("GROQ_API_KEY", "gsk_test")
    transcriber = OpenAiCompatibleWhisperTranscriber()

    with patch(
        "app.services.transcription.openai_whisper.requests.post",
        side_effect=requests.Timeout("timed out"),
    ):
        with pytest.raises(TranscriptionError) as exc:
            transcriber.transcribe(b"ogg", "audio/ogg")
    assert exc.value.reason == "timeout"

    with patch(
        "app.services.transcription.openai_whisper.requests.post",
        side_effect=requests.ConnectionError("connection reset"),
    ):
        with pytest.raises(TranscriptionError) as exc:
            transcriber.transcribe(b"ogg", "audio/ogg")
    assert exc.value.reason == "http"

    with patch(
        "app.services.transcription.openai_whisper.requests.post",
        return_value=_mock_response(429, {"error": "rate limit"}),
    ):
        with pytest.raises(TranscriptionError) as exc:
            transcriber.transcribe(b"ogg", "audio/ogg")
    assert exc.value.reason == "rate_limited"

    with patch(
        "app.services.transcription.openai_whisper.requests.post",
        return_value=_mock_response(500, {"error": "boom"}),
    ):
        with pytest.raises(TranscriptionError) as exc:
            transcriber.transcribe(b"ogg", "audio/ogg")
    assert exc.value.reason == "http"

    with patch(
        "app.services.transcription.openai_whisper.requests.post",
        return_value=_mock_response(200, json_error=ValueError("bad json")),
    ):
        with pytest.raises(TranscriptionError) as exc:
            transcriber.transcribe(b"ogg", "audio/ogg")
    assert exc.value.reason == "http"


def test_fake_transcriber_replays_results_and_exceptions_in_order():
    r1 = TranscriptResult(
        text="Balatas Sentra",
        seconds=3.5,
        cut=False,
        provider="fake",
        model="fake-1",
    )
    err = TranscriptionError("timeout", "boom")
    fake = FakeTranscriber([r1, err])

    assert fake.transcribe(b"a1", "audio/ogg", max_seconds=90) == r1
    with pytest.raises(TranscriptionError) as exc:
        fake.transcribe(b"a2", "audio/webm")
    assert exc.value.reason == "timeout"
    assert fake.calls == [
        {"audio": b"a1", "mime": "audio/ogg", "max_seconds": 90},
        {"audio": b"a2", "mime": "audio/webm", "max_seconds": 120},
    ]


def test_get_transcriber_factory(monkeypatch):
    default = get_transcriber()
    assert isinstance(default, OpenAiCompatibleWhisperTranscriber)

    monkeypatch.setenv("WHATSAPP_TRANSCRIBER", "openai_whisper")
    alias = get_transcriber()
    assert isinstance(alias, OpenAiCompatibleWhisperTranscriber)

    monkeypatch.setenv("WHATSAPP_TRANSCRIBER", "unknown_provider")
    with pytest.raises(ValueError):
        get_transcriber()
