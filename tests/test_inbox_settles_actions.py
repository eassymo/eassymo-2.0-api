"""Reading an inbox first closes its stale actions; opening a list closes its «Revisar» for whoever opened it."""
from unittest.mock import patch

import pytest
from fastapi import FastAPI, Request

from app.repositories import NotificationRepository as repo
from app.routers import MostradorFolioRouter as router
from app.services import NotificationService as notification_service
from tests.asgi_client import AsgiClient


def test_list_for_user_settles_stale_actions_before_reading():
    calls = []
    with patch.object(notification_service.decision_check, "settle_stale", side_effect=lambda *a, **k: calls.append(("settle", a))), \
         patch.object(notification_service.notificationRepository, "find_for_user", side_effect=lambda **k: calls.append(("find", k)) or []):
        notification_service.list_for_user(owner="u1", owner_group="g1", callcenter_only=False)
    assert [c[0] for c in calls] == ["settle", "find"]
    assert calls[0][1] == ("u1", "g1")


def test_resolve_for_owner_touches_only_that_inbox():
    from unittest.mock import MagicMock
    coll = MagicMock()
    coll.update_many.return_value.modified_count = 1
    with patch.object(repo, "db", MagicMock(__getitem__=lambda self, name: coll)):
        assert repo.resolve_by_decision_key_for_owner("folio:f1:open", "u1", "g1", 99) == 1
    query, update = coll.update_many.call_args.args
    assert query == {"decision_key": "folio:f1:open", "owner": "u1", "ownerGroup": "g1", "resolved_at": None}
    assert update["$set"]["resolved_at"] == 99


@pytest.fixture
def client():
    app = FastAPI()

    @app.middleware("http")
    async def signed_in(request: Request, call_next):
        uid = request.headers.get("x-test-uid")
        if uid:
            request.state.user = {"uid": uid}
        return await call_next(request)

    app.include_router(router.mostradorRouter)
    return AsgiClient(app)


FOLIO_ID = "507f1f77bcf86cd799439011"
GROUP_ID = "507f1f77bcf86cd799439012"


@pytest.mark.parametrize("path, reader", [(f"/mostrador/{FOLIO_ID}", "get"), (f"/mostrador/{FOLIO_ID}/for-group", "get_for_group")])
def test_opening_a_list_closes_its_review_action_for_the_opener(client, path, reader):
    with patch.object(router.folioService, reader, return_value={"_id": FOLIO_ID}), \
         patch.object(router.folioService, "assert_folio_access", return_value={"_id": FOLIO_ID}), \
         patch.object(router, "assert_group_membership", return_value=None), \
         patch.object(router.NotificationService, "resolve_decisions_for_owner") as resolve:
        response = client.get(path, headers={"x-test-uid": "u1", "GroupSelected": GROUP_ID})
    assert response.status_code == 200
    resolve.assert_called_once_with(f"folio:{FOLIO_ID}:open", owner="u1", owner_group=GROUP_ID)


def test_opening_a_list_without_a_store_closes_nothing(client):
    with patch.object(router.folioService, "get", return_value={"_id": FOLIO_ID}), \
         patch.object(router.folioService, "assert_folio_access", return_value={"_id": FOLIO_ID}), \
         patch.object(router.NotificationService, "resolve_decisions_for_owner") as resolve:
        assert client.get(f"/mostrador/{FOLIO_ID}", headers={"x-test-uid": "u1"}).status_code == 200
    resolve.assert_not_called()


def test_a_failed_close_never_breaks_opening_the_list(client):
    with patch.object(router.folioService, "get", return_value={"_id": FOLIO_ID}), \
         patch.object(router.folioService, "assert_folio_access", return_value={"_id": FOLIO_ID}), \
         patch.object(router.NotificationService, "resolve_decisions_for_owner", side_effect=RuntimeError("db")):
        assert client.get(f"/mostrador/{FOLIO_ID}", headers={"x-test-uid": "u1", "GroupSelected": GROUP_ID}).status_code == 200
