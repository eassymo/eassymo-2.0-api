"""Unit tests for Wave 0 direct Bearer-token verification helpers on public routes."""

import sys
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException
from starlette.requests import Request

sys.modules.setdefault("app.config.database", MagicMock())


def _make_request(headers: dict[str, str] | None = None, state_user: dict | None = None) -> Request:
    raw_headers = [
        (k.lower().encode("latin-1"), v.encode("latin-1"))
        for k, v in (headers or {}).items()
    ]
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/mostrador/public/tok-1/claim-account",
        "headers": raw_headers,
    }
    req = Request(scope)
    if state_user is not None:
        req.state.user = state_user
    return req


def test_optional_verified_claims_uses_existing_request_state_user():
    from app.dependencies.group_auth import optional_verified_claims, optional_verified_uid

    req = _make_request(state_user={"uid": "u-state", "super_admin": True})
    claims = optional_verified_claims(req)
    assert claims == {"uid": "u-state", "super_admin": True}
    assert optional_verified_uid(req) == "u-state"


def test_optional_verified_claims_returns_none_when_no_authorization_header():
    from app.dependencies.group_auth import (
        optional_verified_claims,
        optional_verified_uid,
        require_verified_bearer_uid,
    )

    req = _make_request()
    assert optional_verified_claims(req) is None
    assert optional_verified_uid(req) is None
    with pytest.raises(HTTPException) as exc:
        require_verified_bearer_uid(req)
    assert exc.value.status_code == 401


def test_optional_verified_claims_verifies_bearer_header_on_public_route(monkeypatch):
    from app.dependencies.group_auth import optional_verified_claims, require_verified_bearer_uid
    from app.utils import firebase_admin

    seen = []

    def fake_verify(tok: str):
        seen.append(tok)
        return {"uid": "u-bearer", "phone_number": "+525512345678", "super_admin": False}

    monkeypatch.setattr(firebase_admin, "verify_firebase_token", fake_verify)
    req = _make_request(headers={"Authorization": "Bearer valid-jwt-123"})

    claims = optional_verified_claims(req)
    assert claims is not None
    assert claims["uid"] == "u-bearer"
    assert req.state.user["uid"] == "u-bearer"
    # Second call reuses cached request.state.user without re-verifying
    assert require_verified_bearer_uid(req) == "u-bearer"
    assert seen == ["valid-jwt-123"]


def test_optional_verified_claims_rejects_malformed_or_invalid_bearer(monkeypatch):
    from app.dependencies.group_auth import optional_verified_uid, require_verified_bearer_uid
    from app.utils import firebase_admin

    monkeypatch.setattr(
        firebase_admin,
        "verify_firebase_token",
        lambda _tok: (_ for _ in ()).throw(ValueError("bad token")),
    )

    for bad_header in ("Basic abc", "Bearer   ", "Bearer bad-jwt"):
        req = _make_request(headers={"Authorization": bad_header})
        with pytest.raises(HTTPException) as exc1:
            optional_verified_uid(req)
        assert exc1.value.status_code == 401

        req2 = _make_request(headers={"Authorization": bad_header})
        with pytest.raises(HTTPException) as exc2:
            require_verified_bearer_uid(req2)
        assert exc2.value.status_code == 401
