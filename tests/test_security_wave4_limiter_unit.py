"""Unit tests for Wave 4 sliding-window rate limiter, upload cap, and Turnstile verifier."""

import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException

from app.middleware import rate_limit


def _req(ip="203.0.113.10", headers=None, uid=None, path_params=None):
    hdrs = {k.lower(): v for k, v in (headers or {}).items()}
    return SimpleNamespace(
        headers=hdrs,
        client=SimpleNamespace(host=ip),
        state=SimpleNamespace(user={"uid": uid} if uid else None),
        path_params=path_params or {},
    )


def setup_function():
    rate_limit.reset_rate_limiter()


def test_extract_client_ip_uses_rightmost_xff_hop():
    req = _req(ip="10.0.0.1", headers={"X-Forwarded-For": "1.2.3.4, 198.51.100.42"})
    assert rate_limit.extract_client_ip(req) == "198.51.100.42"
    assert rate_limit.extract_client_ip(_req(ip="192.0.2.5")) == "192.0.2.5"


def test_spoofed_leftmost_xff_does_not_bypass_limit(monkeypatch):
    monkeypatch.setenv("RATE_LIMIT_MODE", "enforce")
    for i in range(2):
        r = _req(headers={"X-Forwarded-For": f"1.1.1.{i}, 198.51.100.7"})
        rate_limit.enforce_rate_limit(r, "test_xff", limit=2, window_seconds=60)
    with pytest.raises(HTTPException) as exc:
        r3 = _req(headers={"X-Forwarded-For": "9.9.9.9, 198.51.100.7"})
        rate_limit.enforce_rate_limit(r3, "test_xff", limit=2, window_seconds=60)
    assert exc.value.status_code == 429
    assert int(exc.value.headers["Retry-After"]) >= 1


def test_rate_limit_modes_off_log_only_and_enforce(monkeypatch):
    req = _req(uid="u-1")
    monkeypatch.setenv("RATE_LIMIT_MODE", "off")
    for _ in range(5):
        rate_limit.enforce_rate_limit(req, "b1", limit=1, window_seconds=60, key_suffix="uid:u-1")

    monkeypatch.setenv("RATE_LIMIT_MODE", "log_only")
    rate_limit.enforce_rate_limit(req, "b2", limit=1, window_seconds=60, key_suffix="uid:u-1")
    rate_limit.enforce_rate_limit(req, "b2", limit=1, window_seconds=60, key_suffix="uid:u-1")

    monkeypatch.setenv("RATE_LIMIT_MODE", "enforce")
    rate_limit.enforce_rate_limit(req, "b3", limit=1, window_seconds=60, key_suffix="uid:u-1")
    with pytest.raises(HTTPException) as exc:
        rate_limit.enforce_rate_limit(req, "b3", limit=1, window_seconds=60, key_suffix="uid:u-1")
    assert exc.value.status_code == 429


def test_rate_limiter_enforces_lru_max_buckets(monkeypatch):
    monkeypatch.setenv("RATE_LIMIT_MODE", "enforce")
    monkeypatch.setattr(rate_limit, "MAX_BUCKETS", 3)
    for i in range(5):
        rate_limit.enforce_rate_limit(_req(ip=f"10.0.0.{i}"), "lru", limit=5, window_seconds=60)
    assert len(rate_limit._buckets) == 3


def test_assert_max_upload_files_caps_at_5():
    assert rate_limit.MAX_FILES_PER_UPLOAD == 5
    rate_limit.assert_max_upload_files([object()] * 5)
    with pytest.raises(HTTPException) as exc:
        rate_limit.assert_max_upload_files([object()] * 6)
    assert exc.value.status_code == 400
    assert "Máximo 5 fotos" in exc.value.detail


def test_turnstile_modes(monkeypatch):
    monkeypatch.setenv("TURNSTILE_MODE", "off")
    rate_limit.verify_turnstile_if_enabled(_req())

    monkeypatch.setenv("TURNSTILE_MODE", "enforce")
    monkeypatch.setenv("TURNSTILE_SECRET_KEY", "sec-1")
    with pytest.raises(HTTPException) as missing:
        rate_limit.verify_turnstile_if_enabled(_req())
    assert missing.value.status_code == 403

    mock_ok = MagicMock(ok=True)
    mock_ok.json.return_value = {"success": True}
    with patch.object(rate_limit.requests, "post", return_value=mock_ok):
        rate_limit.verify_turnstile_if_enabled(_req(headers={"X-Turnstile-Token": "good"}))

    mock_bad = MagicMock(ok=True)
    mock_bad.json.return_value = {"success": False}
    with patch.object(rate_limit.requests, "post", return_value=mock_bad):
        with pytest.raises(HTTPException) as failed:
            rate_limit.verify_turnstile_if_enabled(_req(headers={"X-Turnstile-Token": "bad"}))
        assert failed.value.status_code == 403

    monkeypatch.setenv("TURNSTILE_MODE", "log_only")
    with patch.object(rate_limit.requests, "post", return_value=mock_bad):
        rate_limit.verify_turnstile_if_enabled(_req(headers={"X-Turnstile-Token": "bad"}))
