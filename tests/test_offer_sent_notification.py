"""The store's offer creator saves an option as a draft (Pending_Changes) while the seller types and sends it later
through PUT /offer/edit-offer/{id}. The buyer's «Nueva oferta» goes out when a draft is sent, once; later edits of a
sent offer and autosaves of a draft stay quiet."""
from unittest.mock import patch

import pytest
from bson import ObjectId
from fastapi import HTTPException

from app.schemas.Offer import Offer
from app.services import OfferService
from app.services import notification_fanout

OID = "64b7f0f0f0f0f0f0f0f0f0f0"
REQUEST_ID = str(ObjectId())
STORE = str(ObjectId())
BUYER = str(ObjectId())


def _payload(status):
    return Offer(request_id=REQUEST_ID, user_uid="u1", group_id=STORE, unit_of_measure="Pieza", price=190.0,
                 brand="FRITEC", guarantee="6 meses", internalComments="", publicComments="", status=status)


def _part_request():
    return {"_id": ObjectId(REQUEST_ID), "creatorGroup": BUYER, "creatorUser": "b1", "vehicleId": "v",
            "status": "Created", "part": {"tipoParteDescripcion": "Faro"}, "subscribedSellers": [STORE]}


@pytest.fixture
def env():
    stored = {"doc": {"_id": ObjectId(OID), "request_id": REQUEST_ID, "group_id": STORE, "status": "Pending_Changes",
                      "price": 150.0}}

    def fake_edit_from(offer_uid, data):
        before = stored["doc"]
        if before is None:
            return None
        stored["doc"] = {**before, **data}
        return before

    with patch.object(OfferService.offerRepository, "edit_offer_from", side_effect=fake_edit_from), \
         patch.object(OfferService.partRequestRepository, "find_one_by_id", return_value=_part_request()), \
         patch.object(OfferService.brandService, "insert"), \
         patch.object(OfferService.guaranteeService, "insert"), \
         patch.object(notification_fanout, "fanout_offer_after_insert") as fanout:
        yield stored, fanout


def test_sending_a_draft_tells_the_buyer_once(env):
    stored, fanout = env
    result = OfferService.edit_offer(OID, _payload("Created"))
    assert result["status"] == "Created" and result["_id"] == OID
    fanout.assert_called_once()
    kwargs = fanout.call_args.kwargs
    assert kwargs["offer_id"] == OID
    assert kwargs["offer_payload"]["status"] == "Created"
    assert kwargs["offer_payload"]["price"] == 190.0
    assert kwargs["part_request"]["creatorGroup"] == BUYER


def test_sending_a_draft_for_approval_tells_the_approvers(env):
    _, fanout = env
    OfferService.edit_offer(OID, _payload("Pending_Approval"))
    fanout.assert_called_once()
    assert fanout.call_args.kwargs["offer_payload"]["status"] == "Pending_Approval"


def test_autosaving_a_draft_stays_quiet(env):
    _, fanout = env
    OfferService.edit_offer(OID, _payload("Pending_Changes"))
    fanout.assert_not_called()


def test_editing_a_sent_offer_stays_quiet(env):
    stored, fanout = env
    stored["doc"]["status"] = "Created"
    OfferService.edit_offer(OID, _payload("Created"))
    fanout.assert_not_called()


def test_a_failed_notice_does_not_fail_the_send(env):
    stored, fanout = env
    fanout.side_effect = RuntimeError("boom")
    result = OfferService.edit_offer(OID, _payload("Created"))
    assert result["status"] == "Created"
    assert stored["doc"]["status"] == "Created"


def test_a_withdrawn_offer_is_still_a_404(env):
    stored, fanout = env
    stored["doc"] = None
    with pytest.raises(HTTPException) as exc:
        OfferService.edit_offer(OID, _payload("Created"))
    assert exc.value.status_code == 404
    fanout.assert_not_called()
