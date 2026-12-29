from unittest.mock import MagicMock, patch

import pytest

from app.services.transcription import (
    DEFAULT_NON_LEXICAL_TOKENS,
    MAX_COMPRESSION_RATIO,
    MIN_AVG_LOGPROB,
    OpenAiCompatibleWhisperTranscriber,
    TranscriptionError,
    is_non_lexical_text,
)


@pytest.fixture(autouse=True)
def _transcriber_env(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "gsk_test")
    monkeypatch.delenv("WHATSAPP_TRANSCRIBER_API_KEY", raising=False)
    monkeypatch.delenv("WHATSAPP_TRANSCRIBER_BASE_URL", raising=False)
    monkeypatch.delenv("WHATSAPP_TRANSCRIBER_MODEL", raising=False)
    monkeypatch.delenv("WHATSAPP_TRANSCRIBER_PROVIDER", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)


def _mock_response(json_data, status_code=200):
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = json_data
    return resp


def test_exported_thresholds_and_default_tokens():
    assert MAX_COMPRESSION_RATIO == 2.4
    assert MIN_AVG_LOGPROB == -1.0
    for token in (
        "ah",
        "oh",
        "eh",
        "uh",
        "mm",
        "mmm",
        "hm",
        "hmm",
        "ja",
        "jaja",
        "jeje",
        "jiji",
        "ay",
        "oo",
        "ooh",
        "aah",
        "uuh",
    ):
        assert token in DEFAULT_NON_LEXICAL_TOKENS


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   ",
        "... !!! ???",
        "ah ah ah ah ah",
        "aaaahhhh ohhhh mmmmm",
        "jajajaja jajajaja jejeje",
        "jijiji jajaja",
        "mmmmm hmmmmm hh",
        "áááhh óóóhh úúúhh",
        "ok ok ok ok ok",
        "ah ok ok ok ok ok",
    ],
)
def test_is_non_lexical_text_flags_noise_and_fillers(text):
    assert is_non_lexical_text(text) is True


@pytest.mark.parametrize(
    "text",
    [
        "necesito balatas delanteras para Jetta 2015",
        "ah ok necesito un filtro de aceite",
        "eh buenas tardes busco amortiguadores para Tsuru",
        "ah ah ah ah ah necesito filtro de aire",
        "hola tienes bujías",
        "balatas balatas balatas balatas balatas",
    ],
)
def test_is_non_lexical_text_allows_real_parts_requests(text):
    assert is_non_lexical_text(text) is False


def test_is_non_lexical_text_respects_custom_tokens():
    assert is_non_lexical_text("ñam ñam ñam", tokens=("ñam",)) is True
    assert is_non_lexical_text("blaah blaah blaaaah", tokens=("blah",)) is True
    assert is_non_lexical_text("bla necesito filtro", tokens=("bla",)) is False
    assert is_non_lexical_text("zumbido zumbido zumbido", tokens=("zumbido",)) is True
    assert (
        is_non_lexical_text("zumbido zumbido zumbido", tokens=("otro",)) is False
    )


def test_transcribe_rejects_high_compression_ratio_looping_moans():
    transcriber = OpenAiCompatibleWhisperTranscriber()
    payload = {
        "duration": 6.0,
        "segments": [
            {
                "start": 0.0,
                "end": 6.0,
                "text": "ah ah ah ah ah",
                "no_speech_prob": 0.1,
                "compression_ratio": 2.9,
                "avg_logprob": -0.3,
            }
        ],
    }

    with patch(
        "app.services.transcription.openai_whisper.requests.post",
        return_value=_mock_response(payload),
    ):
        with pytest.raises(TranscriptionError) as exc:
            transcriber.transcribe(b"ogg", "audio/ogg")

    assert exc.value.reason == "non_speech"


def test_transcribe_rejects_low_avg_logprob_breathing_or_static():
    transcriber = OpenAiCompatibleWhisperTranscriber()
    payload = {
        "duration": 4.5,
        "segments": [
            {
                "start": 0.0,
                "end": 4.5,
                "text": "hola mundo",
                "no_speech_prob": 0.2,
                "compression_ratio": 1.1,
                "avg_logprob": -1.4,
            }
        ],
    }

    with patch(
        "app.services.transcription.openai_whisper.requests.post",
        return_value=_mock_response(payload),
    ):
        with pytest.raises(TranscriptionError) as exc:
            transcriber.transcribe(b"ogg", "audio/ogg")

    assert exc.value.reason == "non_speech"


@pytest.mark.parametrize(
    "text",
    [
        "aaaahhhh ohhhh mmmmm",
        "jajajaja jajajaja jejeje",
    ],
)
def test_transcribe_rejects_non_lexical_text_with_good_segment_metrics(text):
    transcriber = OpenAiCompatibleWhisperTranscriber()
    payload = {
        "duration": 3.0,
        "segments": [
            {
                "start": 0.0,
                "end": 3.0,
                "text": text,
                "no_speech_prob": 0.05,
                "compression_ratio": 1.3,
                "avg_logprob": -0.25,
            }
        ],
    }

    with patch(
        "app.services.transcription.openai_whisper.requests.post",
        return_value=_mock_response(payload),
    ):
        with pytest.raises(TranscriptionError) as exc:
            transcriber.transcribe(b"ogg", "audio/ogg")

    assert exc.value.reason == "non_speech"


def test_transcribe_rejects_non_lexical_text_when_no_segments_returned():
    transcriber = OpenAiCompatibleWhisperTranscriber()
    payload = {
        "duration": 2.5,
        "text": "aaaahhhh ohhhh mmmmm",
    }

    with patch(
        "app.services.transcription.openai_whisper.requests.post",
        return_value=_mock_response(payload),
    ):
        with pytest.raises(TranscriptionError) as exc:
            transcriber.transcribe(b"ogg", "audio/ogg")

    assert exc.value.reason == "non_speech"


def test_transcribe_keeps_mild_filler_and_real_parts_request():
    transcriber = OpenAiCompatibleWhisperTranscriber()
    payload = {
        "duration": 5.0,
        "segments": [
            {
                "start": 0.0,
                "end": 5.0,
                "text": "ah ok necesito un filtro de aceite",
                "no_speech_prob": 0.05,
                "compression_ratio": 1.2,
                "avg_logprob": -0.2,
            }
        ],
    }

    with patch(
        "app.services.transcription.openai_whisper.requests.post",
        return_value=_mock_response(payload),
    ):
        result = transcriber.transcribe(b"ogg", "audio/ogg")

    assert result.text == "ah ok necesito un filtro de aceite"
    assert result.seconds == 5.0


def test_transcribe_keeps_valid_spanish_request_and_exact_thresholds():
    transcriber = OpenAiCompatibleWhisperTranscriber()
    payload = {
        "duration": 6.2,
        "segments": [
            {
                "start": 0.0,
                "end": 6.2,
                "text": "necesito balatas delanteras para Jetta 2015",
                "no_speech_prob": 0.02,
                "compression_ratio": 1.2,
                "avg_logprob": -0.25,
            }
        ],
    }

    with patch(
        "app.services.transcription.openai_whisper.requests.post",
        return_value=_mock_response(payload),
    ):
        result = transcriber.transcribe(b"ogg", "audio/ogg")

    assert result.text == "necesito balatas delanteras para Jetta 2015"
    assert result.seconds == 6.2
    assert result.cut is False

    boundary_payload = {
        "duration": 4.0,
        "segments": [
            {
                "start": 0.0,
                "end": 4.0,
                "text": "bujías para Versa 2020",
                "compression_ratio": 2.4,
                "avg_logprob": -1.0,
            }
        ],
    }
    with patch(
        "app.services.transcription.openai_whisper.requests.post",
        return_value=_mock_response(boundary_payload),
    ):
        boundary_result = transcriber.transcribe(b"ogg", "audio/ogg")

    assert boundary_result.text == "bujías para Versa 2020"


def test_transcribe_drops_noisy_segment_and_keeps_valid_segment():
    transcriber = OpenAiCompatibleWhisperTranscriber()
    payload = {
        "duration": 8.0,
        "segments": [
            {
                "start": 0.0,
                "end": 3.0,
                "text": "ruido raro",
                "compression_ratio": 2.8,
                "avg_logprob": -1.5,
            },
            {
                "start": 3.0,
                "end": 8.0,
                "text": "necesito balatas delanteras para Jetta 2015",
                "compression_ratio": 1.2,
                "avg_logprob": -0.25,
            },
        ],
    }

    with patch(
        "app.services.transcription.openai_whisper.requests.post",
        return_value=_mock_response(payload),
    ):
        result = transcriber.transcribe(b"ogg", "audio/ogg")

    assert result.text == "necesito balatas delanteras para Jetta 2015"


def test_transcribe_respects_custom_non_lexical_tokens():
    transcriber = OpenAiCompatibleWhisperTranscriber()
    payload = {
        "duration": 3.0,
        "segments": [
            {
                "start": 0.0,
                "end": 3.0,
                "text": "tarara tarara tarara",
                "compression_ratio": 1.2,
                "avg_logprob": -0.3,
            }
        ],
    }

    with patch(
        "app.services.transcription.openai_whisper.requests.post",
        return_value=_mock_response(payload),
    ):
        with pytest.raises(TranscriptionError) as exc:
            transcriber.transcribe(
                b"ogg",
                "audio/ogg",
                non_lexical_tokens=("tarara",),
            )
    assert exc.value.reason == "non_speech"

    with patch(
        "app.services.transcription.openai_whisper.requests.post",
        return_value=_mock_response(payload),
    ):
        result = transcriber.transcribe(
            b"ogg",
            "audio/ogg",
            non_lexical_tokens=("otro",),
        )
    assert result.text == "tarara tarara tarara"
