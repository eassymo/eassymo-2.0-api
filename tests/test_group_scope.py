"""Group-scope check on /partRequest/grouped* and /offer/offers-by-groups: log mode never blocks, enforce mode 403s."""
import logging
from unittest.mock import patch

import pytest
from fastapi import FastAPI

from app.dependencies import group_scope
from app.repositories import PartRequestRepository
from app.routers import OfferRouter, PartRequestRouter
from app.services import OfferService, PartRequestService
from tests.asgi_client import AsgiClient

REQ_ID = "64b7f0f0f0f0f0f0f0f0f0f0"
STORE = "64b7f0f0f0f0f0f0f0f0f0a1"
OTHER = "64b7f0f0f0f0f0f0f0f0f0a2"
MEMBERS = {"member-uid": {STORE}}


def _belongs(uid, group_id, group_doc=None):
    return group_id in MEMBERS.get(uid, set())


@pytest.fixture
def client():
    app = FastAPI()

    @app.middleware("http")
    async def fake_auth(request, call_next):
        request.state.user = {"uid": "member-uid"}
        request.state.groupSelected = request.headers.get("groupselected")
        return await call_next(request)

    app.include_router(PartRequestRouter.partRequestRouter)
    app.include_router(OfferRouter.offerRouter)
    with patch.object(group_scope, "user_belongs_to_group", side_effect=_belongs), \
         patch.object(PartRequestService, "find_grouped", return_value=[]), \
         patch.object(PartRequestService, "count_grouped_states", return_value={}), \
         patch.object(PartRequestService, "search_shortcuts", return_value={}), \
         patch.object(OfferService, "find_request_offers_by_groups", return_value=[]), \
         patch.object(PartRequestRepository, "find_one_by_id",
                      return_value={"creatorGroup": OTHER, "commissioner_group": STORE}):
        yield AsgiClient(app)


def _get(client, path, selected=STORE):
    return client.request("GET", path, headers={"GroupSelected": selected})


GROUPED = [
    "/partRequest/grouped?group_id={g}",
    "/partRequest/grouped/counts?group_id={g}&group_role=1",
    "/partRequest/grouped/shortcuts?group_id={g}&group_role=1",
]


@pytest.mark.parametrize("mode", ["log", "enforce"])
@pytest.mark.parametrize("path", GROUPED)
def test_member_allowed(client, monkeypatch, mode, path):
    monkeypatch.setenv("GROUP_SCOPE_MODE", mode)
    assert _get(client, path.format(g=STORE)).status_code == 200


@pytest.mark.parametrize("path", GROUPED)
def test_outsider_logged_not_blocked_in_log_mode(client, monkeypatch, caplog, path):
    monkeypatch.delenv("GROUP_SCOPE_MODE", raising=False)
    with caplog.at_level(logging.WARNING):
        r = _get(client, path.format(g=OTHER), selected=OTHER)
    assert r.status_code == 200
    assert [rec.message for rec in caplog.records].count("group_scope_violation") == 1
    rec = next(x for x in caplog.records if x.message == "group_scope_violation")
    assert rec.uid == "member-uid" and rec.group_id == OTHER and rec.selected == OTHER


@pytest.mark.parametrize("path", GROUPED)
def test_outsider_blocked_in_enforce_mode(client, monkeypatch, path):
    monkeypatch.setenv("GROUP_SCOPE_MODE", "enforce")
    r = _get(client, path.format(g=OTHER), selected=OTHER)
    assert r.status_code == 403
    assert r.json() == {"detail": "No tienes acceso a esta tienda."}


def test_group_id_differs_from_header_enforce(client, monkeypatch):
    monkeypatch.setenv("GROUP_SCOPE_MODE", "enforce")
    assert _get(client, f"/partRequest/grouped?group_id={OTHER}", selected=STORE).status_code == 403


def test_check_error_never_changes_response_in_log_mode(client, monkeypatch):
    monkeypatch.delenv("GROUP_SCOPE_MODE", raising=False)
    with patch.object(group_scope, "user_belongs_to_group", side_effect=RuntimeError("db down")):
        assert _get(client, f"/partRequest/grouped?group_id={STORE}").status_code == 200


def test_invalid_id_enforce_is_403(client, monkeypatch):
    from bson.errors import InvalidId
    monkeypatch.setenv("GROUP_SCOPE_MODE", "enforce")
    with patch.object(group_scope, "user_belongs_to_group", side_effect=InvalidId("bad")):
        r = _get(client, "/partRequest/grouped?group_id=nope", selected="nope")
    assert r.status_code == 403 and r.json() == {"detail": "No tienes acceso a esta tienda."}


def test_commissioner_may_read_offers(client, monkeypatch):
    monkeypatch.setenv("GROUP_SCOPE_MODE", "enforce")
    assert _get(client, f"/offer/offers-by-groups/{REQ_ID}", selected=STORE).status_code == 200


def test_seller_may_not_read_offers_enforce(client, monkeypatch):
    monkeypatch.setenv("GROUP_SCOPE_MODE", "enforce")
    MEMBERS["member-uid"].add("64b7f0f0f0f0f0f0f0f0f0a3")
    try:
        r = _get(client, f"/offer/offers-by-groups/{REQ_ID}", selected="64b7f0f0f0f0f0f0f0f0f0a3")
    finally:
        MEMBERS["member-uid"].discard("64b7f0f0f0f0f0f0f0f0f0a3")
    assert r.status_code == 403


def test_seller_logged_in_log_mode(client, monkeypatch, caplog):
    monkeypatch.delenv("GROUP_SCOPE_MODE", raising=False)
    MEMBERS["member-uid"].add("64b7f0f0f0f0f0f0f0f0f0a3")
    try:
        with caplog.at_level(logging.WARNING):
            r = _get(client, f"/offer/offers-by-groups/{REQ_ID}", selected="64b7f0f0f0f0f0f0f0f0f0a3")
    finally:
        MEMBERS["member-uid"].discard("64b7f0f0f0f0f0f0f0f0f0a3")
    assert r.status_code == 200
    rec = next(x for x in caplog.records if x.message == "group_scope_violation")
    assert rec.request_id == REQ_ID


def test_missing_request_falls_through_in_enforce(client, monkeypatch):
    monkeypatch.setenv("GROUP_SCOPE_MODE", "enforce")
    with patch.object(PartRequestRepository, "find_one_by_id", return_value=None):
        assert _get(client, f"/offer/offers-by-groups/{REQ_ID}").status_code == 200


def test_unknown_mode_warns_once_and_behaves_as_log(monkeypatch, caplog):
    monkeypatch.setattr(group_scope, "_warned_unknown_mode", False)
    monkeypatch.setenv("GROUP_SCOPE_MODE", "enforced")
    with caplog.at_level(logging.WARNING, logger=group_scope.logger.name):
        assert group_scope._enforcing() is False
        assert group_scope._enforcing() is False
    assert len([r for r in caplog.records if "Unknown GROUP_SCOPE_MODE" in r.getMessage()]) == 1
