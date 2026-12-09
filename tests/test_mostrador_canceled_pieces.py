"""A canceled counter piece goes back to its pre-order stage: editable, invitable, orderable again."""
import logging
from datetime import datetime
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException

from app.repositories import MostradorFolioRepository as folio_repo
from app.schemas.Order import Order
from app.services import MostradorFolioService as service
from app.services import OrderService
from tests.test_report_failed_delivery import _doc

CANCELED = {"option_index": 0, "status": "cancelada", "order_doc_id": "o1"}
LIVE = {"option_index": 0, "status": "confirmada", "order_doc_id": "o2"}


def _piece(piece_id, order=None, brand="Bosch"):
    return {"piece_id": piece_id, "name": piece_id, "order": order,
            "options": [{"brand": brand, "price": 100, "ready": True, "source_shop_id": "s1"}]}


def _folio(*pieces, **extra):
    return {"_id": "f1", "origin_group_id": "s1", "status": "draft", "pieces": list(pieces), **extra}


def test_a_canceled_piece_does_not_lock_option_edits():
    old = _folio(_piece("a", CANCELED))
    changed = [_piece("a", CANCELED, brand="Otra")]
    service._reject_ordered_piece_option_changes(old, changed)
    service._require_piece_options_editable(old, "a")


def test_a_live_ordered_piece_still_locks_option_edits():
    old = _folio(_piece("a", LIVE))
    with pytest.raises(HTTPException):
        service._reject_ordered_piece_option_changes(old, [_piece("a", LIVE, brand="Otra")])
    with pytest.raises(HTTPException):
        service._require_piece_options_editable(old, "a")


def test_a_canceled_piece_can_be_invited_again():
    doc = _folio(_piece("a", CANCELED), _piece("b", LIVE))
    assert service._open_piece_ids_for_invite(doc, None) == ["a"]


def test_new_pieces_are_allowed_when_the_only_order_was_canceled():
    doc = _folio(_piece("a", CANCELED))
    service._reject_new_pieces_when_ordered(doc, [_piece("a"), _piece("n")])
    assert service._has_ordered_pieces(doc) is False
    assert service._has_ordered_pieces(_folio(_piece("a", CANCELED), _piece("b", LIVE))) is True


def test_a_guest_can_remove_a_canceled_piece(monkeypatch):
    doc = _folio({**_piece("a", CANCELED), "added_by_guest": True})
    monkeypatch.setattr(folio_repo, "find_by_id", lambda fid: doc if fid == "f1" else None)
    monkeypatch.setattr(service, "_require_capture_editable_after_order", lambda d: None)
    set_pieces = MagicMock()
    monkeypatch.setattr(folio_repo, "set_pieces", set_pieces)
    monkeypatch.setattr(service, "sync_assigned_folio", MagicMock())
    monkeypatch.setattr(service, "_hydrate", lambda d: d)
    service.remove_guest_piece("f1", "a")
    assert set_pieces.called


def test_merge_hidden_options_treats_a_canceled_piece_as_unordered():
    stored = _folio(_piece("a", CANCELED))
    stored["pieces"][0]["options"].append({"brand": "Ajena", "price": 5, "source_shop_id": "other"})
    incoming = [{"piece_id": "a", "options": [{"brand": "Bosch", "price": 100, "source_shop_id": "s1"}]}]
    merged = service._merge_hidden_options(stored, incoming)
    assert [o["brand"] for o in merged[0]["options"]] == ["Bosch", "Ajena"]


def test_move_origin_store_query_ignores_canceled_pieces(monkeypatch):
    col = MagicMock()
    monkeypatch.setattr(folio_repo, "_col", lambda: col)
    folio_repo.move_origin_store("64b000000000000000000001", from_group_id="a", to_group_id="b",
                                 to_group_name="B", now=datetime(2026, 12, 8))
    query = col.find_one_and_update.call_args.args[0]
    assert query["pieces"] == {"$not": {"$elemMatch": {"order": {"$ne": None}, "order.status": {"$ne": "cancelada"}}}}


def test_canceled_piece_is_not_projected_as_selected(monkeypatch):
    import app.repositories.PartRequestRepository as pr_repo
    monkeypatch.setattr(pr_repo, "find", lambda *a, **k: [])
    insert = MagicMock()
    insert.return_value.inserted_id = "pr1"
    monkeypatch.setattr(pr_repo, "insert", insert)
    monkeypatch.setattr(service, "_shared_specific_order_uid", lambda f: "uid")
    monkeypatch.setattr(service, "_ensure_folio_group_vehicle", lambda *a: "veh")
    monkeypatch.setattr(service, "_load_vehicle_information", lambda v: None)
    monkeypatch.setattr(service, "_folio_part_payload", lambda p, u: {})
    piece = _piece("a", {**CANCELED, "delivery_mode": "domicilio"})
    service._ensure_part_request_for_piece(_folio(piece), piece, "g1", "u1", "f1")
    payload = insert.call_args.args[0]
    assert payload["status"] == "Created"
    assert payload["mostrador_delivery_mode"] == "tienda"


def test_canceled_piece_offer_is_not_selected_and_order_is_not_relinked(monkeypatch):
    import app.repositories.OfferRepository as offer_repo
    import app.repositories.PartRequestRepository as pr_repo
    monkeypatch.setattr(offer_repo, "find", lambda *a, **k: [])
    monkeypatch.setattr(offer_repo, "delete_many", MagicMock())
    inserted = []
    monkeypatch.setattr(offer_repo, "insert", lambda d: inserted.append(d))
    edit = MagicMock()
    monkeypatch.setattr(pr_repo, "edit_part_request", edit)
    piece = _piece("a", CANCELED)
    service._sync_offers_for_piece("pr1", _folio(piece), piece, "u1", "f1")
    assert [o["status"] for o in inserted] == ["Created"]
    assert edit.call_args.args[1]["status"] == "Created"


def test_materialize_does_not_relink_a_canceled_order(monkeypatch):
    piece = _piece("a", CANCELED)
    relink = MagicMock()
    monkeypatch.setattr(service, "_relink_order_for_piece", relink)
    monkeypatch.setattr(service, "_ensure_part_request_for_piece", lambda *a: "pr1")
    monkeypatch.setattr(service, "_sync_offers_for_piece", lambda *a: None)
    service._materialize_part_requests_for_folio(_folio(piece), "g1", "u1", True, "f1")
    assert not relink.called


def test_mark_piece_order_canceled_warns_when_nothing_matches(monkeypatch, caplog):
    monkeypatch.setattr(folio_repo, "mark_piece_order_canceled", MagicMock(return_value=None))
    with caplog.at_level(logging.WARNING):
        service.mark_piece_order_canceled("f1", "o1", datetime(2026, 12, 8))
    assert "o1" in caplog.text


def test_mark_piece_order_canceled_does_not_warn_when_it_matches(monkeypatch, caplog):
    monkeypatch.setattr(folio_repo, "mark_piece_order_canceled", MagicMock(return_value={"_id": "f1"}))
    with caplog.at_level(logging.WARNING):
        service.mark_piece_order_canceled("f1", "o1", datetime(2026, 12, 8))
    assert caplog.text == ""


def test_the_piece_update_is_keyed_on_the_order_and_requires_it_to_exist(monkeypatch):
    col = MagicMock()
    monkeypatch.setattr(folio_repo, "_col", lambda: col)
    folio_repo.mark_piece_order_canceled("64b000000000000000000001", "o1", datetime(2026, 12, 8), datetime(2026, 12, 8))
    query, update = col.find_one_and_update.call_args.args
    assert query["pieces"] == {"$elemMatch": {"order.order_doc_id": "o1"}}
    assert col.find_one_and_update.call_args.kwargs["array_filters"] == [{"p.order.order_doc_id": "o1"}]
    assert update["$set"]["pieces.$[p].order.status"] == "cancelada"


def test_change_status_refuses_to_cancel_a_counter_order_directly():
    order = Order(**{**_doc(status="IN_PERSON_PENDING"), "origin": "mostrador"})
    with pytest.raises(HTTPException) as exc:
        OrderService._assert_order_status_transition(order, "IN_PERSON_CANCELED", "store-uid")
    assert exc.value.status_code == 409
    assert exc.value.detail == "Cancela esta orden desde «No puedo surtir esta orden»."


def test_an_existing_selected_offer_is_demoted_when_the_piece_is_canceled(monkeypatch):
    import app.repositories.OfferRepository as offer_repo
    import app.repositories.PartRequestRepository as pr_repo
    from bson import ObjectId
    option = {"brand": "Bosch", "price": 100, "ready": True, "source_shop_id": "s1"}
    selected = {"_id": ObjectId(), "status": "Selected", "brand": "Bosch", "code": None, "group_id": "s1"}
    monkeypatch.setattr(offer_repo, "find", lambda *a, **k: [selected])
    delete_many = MagicMock()
    monkeypatch.setattr(offer_repo, "delete_many", delete_many)
    inserted = []
    monkeypatch.setattr(offer_repo, "insert", lambda d: inserted.append(d))
    edit = MagicMock()
    monkeypatch.setattr(pr_repo, "edit_part_request", edit)
    piece = {**_piece("a", CANCELED), "options": [option]}
    service._sync_offers_for_piece("pr1", _folio(piece), piece, "u1", "f1")
    assert "_id" not in delete_many.call_args.args[0]  # the selected offer is not protected
    assert [o["status"] for o in inserted] == ["Created"]
    assert edit.call_args.args[1]["status"] == "Created"


def test_an_existing_selected_offer_stays_protected_while_the_order_is_live(monkeypatch):
    import app.repositories.OfferRepository as offer_repo
    import app.repositories.PartRequestRepository as pr_repo
    from bson import ObjectId
    option = {"brand": "Bosch", "price": 100, "ready": True, "source_shop_id": "s1"}
    selected = {"_id": ObjectId(), "status": "Selected", "brand": "Bosch", "code": None, "group_id": "s1"}
    monkeypatch.setattr(offer_repo, "find", lambda *a, **k: [selected])
    delete_many = MagicMock()
    monkeypatch.setattr(offer_repo, "delete_many", delete_many)
    monkeypatch.setattr(offer_repo, "insert", lambda d: None)
    edit = MagicMock()
    monkeypatch.setattr(pr_repo, "edit_part_request", edit)
    piece = {**_piece("a", LIVE), "options": [option]}
    service._sync_offers_for_piece("pr1", _folio(piece), piece, "u1", "f1")
    assert "_id" in delete_many.call_args.args[0]
    assert edit.call_args.args[1]["status"] == "Offer_selected"


def test_a_selected_offer_on_a_piece_without_an_order_embed_stays_selected(monkeypatch):
    # the buyer can select a projected offer through the generic selection, which never writes the embed back
    import app.repositories.OfferRepository as offer_repo
    import app.repositories.PartRequestRepository as pr_repo
    from bson import ObjectId
    option = {"brand": "Bosch", "price": 100, "ready": True, "source_shop_id": "s1"}
    selected_id = ObjectId()
    selected = {"_id": selected_id, "status": "Selected", "brand": "Bosch", "code": None, "group_id": "s1"}
    monkeypatch.setattr(offer_repo, "find", lambda *a, **k: [selected])
    delete_many = MagicMock()
    monkeypatch.setattr(offer_repo, "delete_many", delete_many)
    inserted = []
    monkeypatch.setattr(offer_repo, "insert", lambda d: inserted.append(d))
    edit = MagicMock()
    monkeypatch.setattr(pr_repo, "edit_part_request", edit)
    piece = {**_piece("a"), "options": [option]}
    service._sync_offers_for_piece("pr1", _folio(piece), piece, "u1", "f1")
    assert delete_many.call_args.args[0]["_id"] == {"$nin": [selected_id]}
    assert inserted == []
    assert edit.call_args.args[1]["status"] == "Offer_selected"


def test_edit_if_status_never_writes_delivery_failures(monkeypatch):
    from app.repositories import OrderRepository as order_repo
    from bson import ObjectId
    db = MagicMock()
    monkeypatch.setattr(order_repo.database, "db", db)
    order_repo.edit_if_status(ObjectId(), ["IN_PERSON_PENDING"], {"status": "X", "delivery_failures": [1]})
    assert db["Orders"].find_one_and_update.call_args.args[1] == {"$set": {"status": "X"}}


def test_change_status_guard_uses_the_same_mostrador_rule_as_the_cancel():
    order = Order(**{**_doc(status="IN_PERSON_PENDING"), "origin": None, "mostrador_folio_id": "folio-1"})
    with pytest.raises(HTTPException) as exc:
        OrderService._assert_order_status_transition(order, "IN_PERSON_CANCELED", "store-uid")
    assert exc.value.status_code == 409
