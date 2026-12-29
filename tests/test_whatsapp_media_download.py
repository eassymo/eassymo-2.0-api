from unittest.mock import MagicMock, patch

import pytest
import requests

from app.services.WhatsappInboundService import WhatsappInboundService
from app.services.WhatsappService import (
    ALLOWED_MEDIA_HOST_SUFFIXES,
    MEDIA_MAX_BYTES,
    MediaDownloadError,
    WhatsappService,
)


def _media_service(monkeypatch, *, phone_number_id: str = "123456") -> WhatsappService:
    monkeypatch.setenv("WHATSAPP_CLOUD_TOKEN", "test-token")
    monkeypatch.setenv("WHATSAPP_CLOUD_PHONE_NUMBER_ID", phone_number_id)
    monkeypatch.setenv("WHATSAPP_CLOUD_API_VERSION", "v21.0")
    return WhatsappService()


def _meta_json_response(payload: dict, *, status_code: int = 200) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = payload
    resp.text = str(payload)
    return resp


def _stream_response(chunks, *, status_code: int = 200, headers=None) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.headers = headers or {}
    resp.iter_content.return_value = iter(chunks)
    return resp


def test_constants_match_contract():
    assert MEDIA_MAX_BYTES == 5 * 1024 * 1024
    assert ALLOWED_MEDIA_HOST_SUFFIXES == (
        ".fbsbx.com",
        ".fbcdn.net",
        ".facebook.com",
        ".whatsapp.net",
    )


@patch("app.services.WhatsappService.requests.get")
def test_download_media_happy_path_returns_bytes_and_mime(mock_get, monkeypatch):
    download_url = "https://lookaside.fbsbx.com/whatsapp_business/attachments/?mid=1"
    meta_resp = _meta_json_response(
        {
            "url": download_url,
            "mime_type": "audio/ogg; codecs=opus",
            "file_size": 12,
        }
    )
    bin_resp = _stream_response([b"OggS-", b"audio-bytes"])
    mock_get.side_effect = [meta_resp, bin_resp]

    service = _media_service(monkeypatch, phone_number_id="")
    raw, mime = service.download_media("MEDIA1")

    assert raw == b"OggS-audio-bytes"
    assert mime == "audio/ogg; codecs=opus"
    assert mock_get.call_count == 2

    first_call = mock_get.call_args_list[0]
    assert first_call.args[0] == "https://graph.facebook.com/v21.0/MEDIA1"
    assert first_call.kwargs["headers"] == {"Authorization": "Bearer test-token"}
    assert first_call.kwargs["timeout"] == 15

    second_call = mock_get.call_args_list[1]
    assert second_call.args[0] == download_url
    assert second_call.kwargs["headers"] == {"Authorization": "Bearer test-token"}
    assert second_call.kwargs["timeout"] == 15
    assert second_call.kwargs["stream"] is True
    assert second_call.kwargs["allow_redirects"] is False
    bin_resp.close.assert_called_once()


@patch("app.services.WhatsappService.requests.get")
def test_download_media_rejects_declared_file_size_over_5mb_before_second_get(
    mock_get, monkeypatch
):
    mock_get.return_value = _meta_json_response(
        {
            "url": "https://lookaside.fbsbx.com/whatsapp_business/attachments/?mid=1",
            "mime_type": "audio/ogg",
            "file_size": MEDIA_MAX_BYTES + 1,
        }
    )

    service = _media_service(monkeypatch)
    with pytest.raises(MediaDownloadError) as exc:
        service.download_media("MEDIA_BIG")

    assert exc.value.reason == "too_large"
    assert mock_get.call_count == 1


@patch("app.services.WhatsappService.requests.get")
def test_download_media_rejects_stream_exceeding_5mb_when_file_size_missing(
    mock_get, monkeypatch
):
    meta_resp = _meta_json_response(
        {
            "url": "https://lookaside.fbsbx.com/whatsapp_business/attachments/?mid=2",
            "mime_type": "audio/ogg",
        }
    )
    chunk = b"a" * (3 * 1024 * 1024)
    bin_resp = _stream_response([chunk, chunk])
    mock_get.side_effect = [meta_resp, bin_resp]

    service = _media_service(monkeypatch)
    with pytest.raises(MediaDownloadError) as exc:
        service.download_media("MEDIA_STREAM_BIG")

    assert exc.value.reason == "too_large"
    assert mock_get.call_count == 2
    bin_resp.close.assert_called_once()


@pytest.mark.parametrize(
    "bad_url",
    [
        "https://evil.example.com/audio.ogg",
        "http://lookaside.fbsbx.com/audio.ogg",
        "https://evil-fbsbx.com/audio.ogg",
        "https://user:pass@lookaside.fbsbx.com/audio.ogg",
        "https://169.254.169.254/latest/meta-data/",
        "https:///audio.ogg",
        r"https://evil.com\.fbsbx.com/a",
        r"https://evil.com\@lookaside.fbsbx.com/a",
        "https://lookaside.fbsbx.com:8443/a",
    ],
)
@patch("app.services.WhatsappService.requests.get")
def test_download_media_rejects_non_meta_or_non_https_url(
    mock_get, monkeypatch, bad_url
):
    mock_get.return_value = _meta_json_response(
        {"url": bad_url, "mime_type": "audio/ogg", "file_size": 10}
    )

    service = _media_service(monkeypatch)
    with pytest.raises(MediaDownloadError) as exc:
        service.download_media("MEDIA_UNSAFE")

    assert exc.value.reason == "unsafe_url"
    assert mock_get.call_count == 1


@patch("app.services.WhatsappService.requests.get")
def test_download_media_http_and_timeout_errors(mock_get, monkeypatch):
    service = _media_service(monkeypatch)

    with pytest.raises(MediaDownloadError) as exc:
        service.download_media("   ")
    assert exc.value.reason == "http"
    assert mock_get.call_count == 0

    for bad_id in ("../me", "MEDIA/1", "MEDIA?x=1", r"MEDIA\1"):
        with pytest.raises(MediaDownloadError) as exc:
            service.download_media(bad_id)
        assert exc.value.reason == "http"
    assert mock_get.call_count == 0

    mock_get.return_value = _meta_json_response({"error": "not found"}, status_code=302)
    with pytest.raises(MediaDownloadError) as exc:
        service.download_media("MEDIA_302")
    assert exc.value.reason == "http"

    mock_get.return_value = _meta_json_response({"error": "not found"}, status_code=404)
    with pytest.raises(MediaDownloadError) as exc:
        service.download_media("MEDIA_404")
    assert exc.value.reason == "http"

    bad_json = MagicMock()
    bad_json.status_code = 200
    bad_json.json.side_effect = ValueError("not json")
    mock_get.return_value = bad_json
    with pytest.raises(MediaDownloadError) as exc:
        service.download_media("MEDIA_BAD_JSON")
    assert exc.value.reason == "http"

    mock_get.return_value = _meta_json_response({"mime_type": "audio/ogg"})
    with pytest.raises(MediaDownloadError) as exc:
        service.download_media("MEDIA_NO_URL")
    assert exc.value.reason == "http"

    mock_get.side_effect = requests.Timeout("timed out")
    with pytest.raises(MediaDownloadError) as exc:
        service.download_media("MEDIA_TIMEOUT")
    assert exc.value.reason == "http"

    meta_ok = _meta_json_response(
        {
            "url": "https://lookaside.fbsbx.com/whatsapp_business/attachments/?mid=3",
            "mime_type": "audio/ogg",
        }
    )
    bin_500 = _stream_response([], status_code=500)
    mock_get.side_effect = [meta_ok, bin_500]
    with pytest.raises(MediaDownloadError) as exc:
        service.download_media("MEDIA_BIN_500")
    assert exc.value.reason == "http"
    bin_500.close.assert_called_once()

    bin_302 = _stream_response(
        [],
        status_code=302,
        headers={"Location": "https://evil.example.com/audio.ogg"},
    )
    mock_get.side_effect = [meta_ok, bin_302]
    with pytest.raises(MediaDownloadError) as exc:
        service.download_media("MEDIA_BIN_302")
    assert exc.value.reason == "http"
    bin_302.close.assert_called_once()

    mock_get.side_effect = [meta_ok, requests.ConnectionError("reset")]
    with pytest.raises(MediaDownloadError) as exc:
        service.download_media("MEDIA_BIN_CONN")
    assert exc.value.reason == "http"


@patch("app.services.WhatsappService.requests.get")
def test_download_media_requires_cloud_token(mock_get, monkeypatch):
    monkeypatch.setenv("WHATSAPP_CLOUD_TOKEN", "")
    monkeypatch.setenv("WHATSAPP_CLOUD_PHONE_NUMBER_ID", "123456")
    service = WhatsappService()

    with pytest.raises(MediaDownloadError) as exc:
        service.download_media("MEDIA1")

    assert exc.value.reason == "not_configured"
    assert mock_get.call_count == 0


def test_parse_meta_audio_sets_message_type_and_media_id():
    service = WhatsappInboundService()
    value = {
        "metadata": {"display_phone_number": "5216141115669"},
        "contacts": [{"profile": {"name": "Ian"}, "wa_id": "5217779313704"}],
        "messages": [
            {
                "id": "wamid.AUD1",
                "from": "5217779313704",
                "type": "audio",
                "audio": {
                    "id": "MEDIA_AUD_1",
                    "mime_type": "audio/ogg; codecs=opus",
                    "voice": True,
                },
            }
        ],
    }

    parsed = service.parse_meta_message(value["messages"][0], value, account_id="WABA")
    assert parsed is not None
    assert parsed["message_type"] == "audio"
    assert parsed["media_urls"] == ["MEDIA_AUD_1"]
    assert parsed["num_media"] == 1
    assert parsed["body"] == ""


def test_parse_meta_text_includes_message_type():
    service = WhatsappInboundService()
    value = {
        "metadata": {"display_phone_number": "5216141115669"},
        "contacts": [{"profile": {"name": "Ian"}, "wa_id": "5217779313704"}],
        "messages": [
            {
                "id": "wamid.TXT1",
                "from": "5217779313704",
                "type": "text",
                "text": {"body": "Hola"},
            }
        ],
    }

    parsed = service.parse_meta_message(value["messages"][0], value, account_id="WABA")
    assert parsed is not None
    assert parsed["message_type"] == "text"
