"""POST /order/{id}/cancel-by-buyer: grant check and pass-through of the service's answers."""
from unittest.mock import patch

import pytest
from fastapi import FastAPI, HTTPException

from app.authz import grant_keys as g
from app.routers import OrderRouter as router_mod
from app.services import OrderCancellationService, authz
from tests.asgi_client import AsgiClient

OID = "64b7f0f0f0f0f0f0f0f0f0f0"


@pytest.fixture
def env():
    app = FastAPI()
    app.include_router(router_mod.orderRouter)
    grants = {"set": {g.ORDERS_RECEIVE}}
    with patch.object(authz, "caller_uid", return_value="buyer-uid"), \
         patch.object(authz, "selected_group", return_value="buyer-group"), \
         patch.object(authz, "effective_grants", side_effect=lambda *a, **k: frozenset(grants["set"])), \
         patch.object(OrderCancellationService, "cancel_by_buyer") as cancel:
        cancel.return_value = {"_id": OID, "status": "CANCELED"}
        yield AsgiClient(app), cancel, grants


def test_route_passes_group_and_body(env):
    client, cancel, _ = env
    r = client.post(f"/order/{OID}/cancel-by-buyer", json={"reason": "wrong_part", "note": "x", "reopen": True})
    assert r.status_code == 200 and r.json()["body"]["status"] == "CANCELED"
    cancel.assert_called_once_with(OID, "buyer-uid", "buyer-group", "wrong_part", "x", True)


def test_reopen_defaults_to_true(env):
    client, cancel, _ = env
    client.post(f"/order/{OID}/cancel-by-buyer", json={"reason": "other"})
    cancel.assert_called_once_with(OID, "buyer-uid", "buyer-group", "other", None, True)


def test_route_rejects_unknown_reason_with_422(env):
    client, cancel, _ = env
    r = client.post(f"/order/{OID}/cancel-by-buyer", json={"reason": "sold"})
    assert r.status_code == 422
    cancel.assert_not_called()


def test_note_over_200_chars_is_422(env):
    client, cancel, _ = env
    r = client.post(f"/order/{OID}/cancel-by-buyer", json={"reason": "other", "note": "a" * 201})
    assert r.status_code == 422
    cancel.assert_not_called()


def test_route_needs_orders_receive_grant(env):
    client, cancel, grants = env
    grants["set"] = set()
    r = client.post(f"/order/{OID}/cancel-by-buyer", json={"reason": "other"})
    assert r.status_code == 403
    cancel.assert_not_called()


def test_service_409_passes_through_with_its_detail(env):
    client, cancel, _ = env
    cancel.side_effect = HTTPException(status_code=409, detail="Esta orden ya se entregó.")
    r = client.post(f"/order/{OID}/cancel-by-buyer", json={"reason": "other"})
    assert r.status_code == 409 and "Esta orden ya se entregó." in r.text
