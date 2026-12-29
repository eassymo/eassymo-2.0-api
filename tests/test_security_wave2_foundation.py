"""Unit tests for Wave 2 Wave-0 enforce-by-default scope modes and always-enforcing write guard."""

import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException

if "app.config.database" not in sys.modules:
    _db_stub = MagicMock()
    sys.modules["app.config.database"] = _db_stub
    import app.config
    app.config.database = _db_stub

from app.dependencies import associate_auth, group_auth, group_scope


def _req(uid="attacker", super_admin=False):
    return SimpleNamespace(
        state=SimpleNamespace(user={"uid": uid, "super_admin": super_admin} if uid else None, groupSelected=None),
        url=SimpleNamespace(path="/test"),
        headers={},
    )


def test_scope_modes_default_to_enforce(monkeypatch):
    monkeypatch.delenv("AUTHZ_READ_SCOPE_MODE", raising=False)
    monkeypatch.delenv("GROUP_SCOPE_MODE", raising=False)
    monkeypatch.delenv("ASSOC_GRANT_MODE", raising=False)

    assert group_auth._read_scope_enforcing() is True
    assert group_scope._enforcing() is True
    assert associate_auth._assoc_grant_enforcing() is True

    monkeypatch.setenv("AUTHZ_READ_SCOPE_MODE", "log_only")
    monkeypatch.setenv("GROUP_SCOPE_MODE", "log")
    monkeypatch.setenv("ASSOC_GRANT_MODE", "log_only")
    assert group_auth._read_scope_enforcing() is False
    assert group_scope._enforcing() is False
    assert associate_auth._assoc_grant_enforcing() is False


def test_assert_any_group_membership_always_enforces_even_in_log_only(monkeypatch):
    monkeypatch.setenv("AUTHZ_READ_SCOPE_MODE", "log_only")
    monkeypatch.setenv("GROUP_SCOPE_MODE", "log_only")
    monkeypatch.setattr(group_auth, "_safe_user_belongs_to_group", lambda uid, gid: uid == "member" and gid == "g1")

    with pytest.raises(HTTPException) as exc401:
        group_auth.assert_any_group_membership(_req(uid=None), ["g1"])
    assert exc401.value.status_code == 401

    with pytest.raises(HTTPException) as exc403:
        group_auth.assert_any_group_membership(_req(uid="outsider"), ["g1"])
    assert exc403.value.status_code == 403

    assert group_auth.assert_any_group_membership(_req(uid="member"), ["g1"]) == "member"
    assert group_auth.assert_any_group_membership(_req(uid="owner-uid"), ["g1"], allowed_uids=["owner-uid"]) == "owner-uid"
    with pytest.raises(HTTPException) as exc_admin:
        group_auth.assert_any_group_membership(_req(uid="admin", super_admin=True), ["g1"])
    assert exc_admin.value.status_code == 403


def test_validate_oid_rejects_bad_and_returns_stripped():
    with pytest.raises(HTTPException) as exc:
        group_auth.validate_oid("not-an-oid", "group_id")
    assert exc.value.status_code == 400
    assert group_auth.validate_oid(" 507f1f77bcf86cd799439011 ", "group_id") == "507f1f77bcf86cd799439011"
