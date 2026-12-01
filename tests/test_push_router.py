from unittest.mock import patch

import pytest
from fastapi import HTTPException

import main
from app.routers import PushRouter
from tests.asgi_client import AsgiClient


async def _account(request):
    request.state.user = {"uid": "user-1"}
    request.state.groupSelected = "group-1"
    return request.state.user


@pytest.fixture
def client():
    with patch.object(main, "verify_token", side_effect=_account):
        yield AsgiClient(main.app)


def test_saves_the_subscription_for_the_caller(client):
    with patch.object(PushRouter.pushSubscriptionRepository, "upsert_subscription") as upsert:
        res = client.post("/push/subscriptions", json={"token": " tok ", "userAgent": "iPhone"})
    assert res.status_code == 200
    upsert.assert_called_once_with(uid="user-1", token="tok", user_agent="iPhone", group_id=None)


def test_unauthenticated_subscription_is_401_not_500(client):
    with patch.object(
        PushRouter, "require_authenticated_uid", side_effect=HTTPException(status_code=401, detail="nope")
    ):
        res = client.post("/push/subscriptions", json={"token": "tok"})
    assert res.status_code == 401


def test_test_push_goes_only_to_the_callers_devices(client):
    report = [{"device": "iPhone · iOS 18.7", "tokenTail": "abcdef12", "status": "sent"}]
    with patch.object(PushRouter.push_service, "send_push_report", return_value=report) as send:
        res = client.post("/push/test", json={"uid": "someone-else"})
    assert res.status_code == 200
    assert res.json()["body"] == {"sent": 1, "devices": report}
    assert send.call_args.args == ("user-1",)
    assert send.call_args.kwargs["title"] == "Prueba de avisos"
