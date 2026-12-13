"""POST /offer/{id}/withdraw and /offer/{id}/restore: offers.edit grant and pass-through of the service's answers."""
from unittest.mock import patch

import pytest
from fastapi import FastAPI, HTTPException

from app.authz import grant_keys as g
from app.routers import OfferRouter as router_mod
from app.services import OfferWithdrawalService, authz
from tests.asgi_client import AsgiClient

OID = "64b7f0f0f0f0f0f0f0f0f0f0"


@pytest.fixture
def env():
    app = FastAPI()
    app.include_router(router_mod.offerRouter)
    grants = {"set": {g.OFFERS_EDIT}}
    with patch.object(authz, "caller_uid", return_value="store-uid"), \
         patch.object(authz, "selected_group", return_value="seller-group"), \
         patch.object(authz, "effective_grants", side_effect=lambda *a, **k: frozenset(grants["set"])), \
         patch.object(OfferWithdrawalService, "withdraw") as withdraw, \
         patch.object(OfferWithdrawalService, "restore") as restore:
        withdraw.return_value = {"offer_id": OID, "request_id": "r1", "previous_status": "Pending_Changes", "can_undo": True}
        restore.return_value = {"_id": OID, "status": "Pending_Changes"}
        yield AsgiClient(app), withdraw, restore, grants


def test_withdraw_returns_the_service_answer(env):
    client, withdraw, _, _ = env
    r = client.post(f"/offer/{OID}/withdraw")
    assert r.status_code == 200 and r.json()["body"]["can_undo"] is True
    withdraw.assert_called_once_with(OID, "store-uid", "seller-group")


def test_restore_returns_the_offer(env):
    client, _, restore, _ = env
    r = client.post(f"/offer/{OID}/restore")
    assert r.status_code == 200 and r.json()["body"]["_id"] == OID
    restore.assert_called_once_with(OID, "store-uid", "seller-group")


@pytest.mark.parametrize("path", ["withdraw", "restore"])
def test_without_offers_edit_is_403(env, path):
    client, withdraw, restore, grants = env
    grants["set"] = set()
    assert client.post(f"/offer/{OID}/{path}").status_code == 403
    withdraw.assert_not_called()
    restore.assert_not_called()


def test_service_409_passes_through_with_its_detail(env):
    client, withdraw, _, _ = env
    withdraw.side_effect = HTTPException(status_code=409, detail="Esta opción cambió; vuelve a abrirla.")
    r = client.post(f"/offer/{OID}/withdraw")
    assert r.status_code == 409 and "Esta opción cambió; vuelve a abrirla." in r.text


# ---- GET /offer/withdrawn ----

from datetime import datetime, timezone  # noqa: E402
from unittest.mock import MagicMock  # noqa: E402

from bson import ObjectId  # noqa: E402

PART = "64b7f0f0f0f0f0f0f0f0f0a1"


def _archived(brand, at, previous_status="Created", group="seller-group"):
    return {"_id": ObjectId(), "request_id": PART, "group_id": group, "brand": brand, "price": 100.0, "code": "C1",
            "guarantee": "6 meses", "to_be_delivered_time": datetime(2026, 1, 1, tzinfo=timezone.utc),
            "status": "Created", "withdrawal": {"by": "u", "at": at, "previous_status": previous_status}}


@pytest.fixture
def archive_repo():
    repo = MagicMock()
    with patch.object(OfferWithdrawalService, "offerArchiveRepository", repo):
        yield repo


def test_withdrawn_list_returns_own_offers_newest_first(archive_repo):
    old = _archived("OLD", datetime(2026, 1, 1, tzinfo=timezone.utc), "Selected")
    new = _archived("NEW", datetime(2026, 2, 1, tzinfo=timezone.utc))
    archive_repo.find_by_part_request_and_group.return_value = [old, new]
    app = FastAPI()
    app.include_router(router_mod.offerRouter)
    with patch.object(authz, "caller_uid", return_value="store-uid"), \
         patch.object(authz, "selected_group", return_value="seller-group"), \
         patch.object(authz, "effective_grants", return_value=frozenset({g.OFFERS_EDIT})):
        r = AsgiClient(app).get(f"/offer/withdrawn?part_request_id={PART}")
    assert r.status_code == 200
    data = r.json()["body"]
    assert [d["brand"] for d in data] == ["NEW", "OLD"]
    assert data[0]["withdrawn_at"].startswith("2026-02-01") and data[0]["previous_status"] == "Created"
    assert data[1]["previous_status"] == "Selected"
    assert set(data[0]) == {"_id", "brand", "price", "code", "guarantee", "to_be_delivered_time", "withdrawn_at",
                            "previous_status"}
    archive_repo.find_by_part_request_and_group.assert_called_once_with(PART, "seller-group")


def test_withdrawn_list_hides_other_groups(archive_repo):
    mine = _archived("MINE", datetime(2026, 1, 1, tzinfo=timezone.utc))
    theirs = _archived("THEIRS", datetime(2026, 2, 1, tzinfo=timezone.utc), group="other-group")
    archive_repo.find_by_part_request_and_group.return_value = [mine, theirs]
    result = OfferWithdrawalService.list_withdrawn(PART, "seller-group")
    assert [d["brand"] for d in result] == ["MINE"]


def test_withdrawn_list_invalid_id_is_empty(env, archive_repo):
    client, _, _, _ = env
    r = client.get("/offer/withdrawn?part_request_id=not-an-id")
    assert r.status_code == 200 and r.json()["body"] == []
    archive_repo.find_by_part_request_and_group.assert_not_called()


def test_withdrawn_list_leaves_out_drafts_the_buyer_never_saw(archive_repo):
    draft = _archived("DRAFT", datetime(2026, 2, 1, tzinfo=timezone.utc), "Pending_Changes")
    sent = _archived("SENT", datetime(2026, 1, 1, tzinfo=timezone.utc))
    archive_repo.find_by_part_request_and_group.return_value = [draft, sent]
    result = OfferWithdrawalService.list_withdrawn(PART, "seller-group")
    assert [d["brand"] for d in result] == ["SENT"]


def test_withdrawn_list_times_are_utc_with_z(archive_repo):
    # pymongo hands back naive UTC datetimes; the client must not read them as local time.
    naive = _archived("NAIVE", datetime(2026, 2, 1, 18, 30))
    naive["to_be_delivered_time"] = datetime(2026, 2, 2, 18, 30)
    archive_repo.find_by_part_request_and_group.return_value = [naive]
    result = OfferWithdrawalService.list_withdrawn(PART, "seller-group")
    assert result[0]["withdrawn_at"] == "2026-02-01T18:30:00.000Z"
    assert result[0]["to_be_delivered_time"] == "2026-02-02T18:30:00.000Z"
