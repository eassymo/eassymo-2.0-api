from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException

from app.schemas.MostradorFolio import MostradorActivityLogEntry
from app.services import MostradorFolioService as service

TSURU = {"maker": "Nissan", "model": "Tsuru", "year": "2015"}


def _folio(folio_id, vehicle=None, **extra):
    return {
        "_id": folio_id,
        "origin_group_id": "shop-1",
        "sibling_uid": "sib-1",
        "vehicle": TSURU if vehicle is None else vehicle,
        **extra,
    }


@pytest.fixture
def svc(monkeypatch):
    folios = {"f1": _folio("f1"), "f2": _folio("f2")}
    monkeypatch.setattr(service.folioRepository, "find_by_id", lambda fid: folios.get(fid))
    monkeypatch.setattr(service, "list_sibling_folios", lambda uid: [folios["f1"], folios["f2"]])
    enable = MagicMock()
    share = MagicMock(return_value={"share_url": "https://x/folio/t", "folio": {"_id": "f1"}})
    push = MagicMock()
    membership = MagicMock()
    monkeypatch.setattr(service, "enable_for_buyer", enable)
    monkeypatch.setattr(service, "share", share)
    monkeypatch.setattr(service.folioRepository, "push_activity_log", push)
    monkeypatch.setattr("app.dependencies.group_auth.assert_group_membership", membership)
    return {"folios": folios, "enable": enable, "share": share, "push": push, "membership": membership}


def _send(folio_id="f1", **overrides):
    args = dict(
        whatsapp_phone="5512345678",
        customer_name=None,
        share_prices=None,
        share_codes=None,
        client_origin=None,
    )
    args.update(overrides)
    return service.send_to_customer(folio_id, "uid-1", **args)


def test_send_enables_and_shares_the_sibling_set(svc):
    out = _send()
    svc["enable"].assert_called_once_with(["f1", "f2"], True, "uid-1", share_prices=None, share_codes=None)
    svc["share"].assert_called_once()
    assert svc["share"].call_args.args[0] == "f1"
    assert out["folio_ids"] == ["f1", "f2"]
    assert out["share_url"] == "https://x/folio/t"
    assert out["folio"] == {"_id": "f1"}
    entry = svc["push"].call_args.args[1]
    assert entry["type"] == "sent_to_customer"
    assert entry["by"] == "uid-1"
    assert entry["folio_ids"] == ["f1", "f2"]
    assert MostradorActivityLogEntry(**entry).id
    assert entry["migrated"] is True
    assert entry["message"] == "Cotización enviada al cliente"
    assert "at" not in entry


def test_anchor_goes_first_even_when_listed_later(svc):
    out = _send("f2")
    assert out["folio_ids"] == ["f2", "f1"]
    assert svc["share"].call_args.args[0] == "f2"


def test_single_folio_is_its_own_set(svc):
    svc["folios"]["f1"].pop("sibling_uid")
    out = _send()
    assert out["folio_ids"] == ["f1"]
    svc["enable"].assert_called_once_with(["f1"], True, "uid-1", share_prices=None, share_codes=None)


def test_sibling_missing_year_refuses_the_set(svc):
    svc["folios"]["f2"]["vehicle"] = {"maker": "Nissan", "model": "Tsuru"}
    with pytest.raises(HTTPException) as err:
        _send()
    assert err.value.status_code == 409
    assert err.value.detail == "Para enviar, falta el año del Nissan Tsuru."
    svc["enable"].assert_not_called()
    svc["share"].assert_not_called()


def test_single_folio_gap_uses_the_generic_line(svc):
    svc["folios"]["f1"].pop("sibling_uid")
    svc["folios"]["f1"]["vehicle"] = {"maker": "Nissan", "model": "Tsuru"}
    with pytest.raises(HTTPException) as err:
        _send()
    assert err.value.status_code == 409
    assert err.value.detail == "Para enviar, falta el año del auto."


def test_non_member_is_refused_before_anything_else(svc):
    svc["membership"].side_effect = HTTPException(status_code=403, detail="no")
    svc["folios"]["f1"]["vehicle"] = {}
    with pytest.raises(HTTPException) as err:
        _send()
    assert err.value.status_code == 403
    svc["enable"].assert_not_called()
    svc["share"].assert_not_called()


def test_missing_folio_is_404(svc):
    with pytest.raises(HTTPException) as err:
        _send("nope")
    assert err.value.status_code == 404


def test_empty_name_stays_anonymous(svc):
    _send(customer_name="   ")
    assert svc["share"].call_args.kwargs["customer"] == {"type": "guest", "phone": "5512345678"}


def test_name_is_stored_when_missing(svc):
    _send(customer_name="Don Pepe")
    assert svc["share"].call_args.kwargs["customer"]["name"] == "Don Pepe"


def test_stored_name_wins_over_a_typed_one(svc):
    svc["folios"]["f1"]["customer"] = {"type": "guest", "name": "Don Pepe"}
    _send(customer_name="Juan")
    assert svc["share"].call_args.kwargs["customer"]["name"] == "Don Pepe"


def test_stored_name_survives_a_blank_typed_name(svc):
    svc["folios"]["f1"]["customer"] = {"type": "guest", "name": "Don Pepe"}
    _send(customer_name="  ")
    assert svc["share"].call_args.kwargs["customer"]["name"] == "Don Pepe"


@pytest.mark.parametrize("phone", ["", None, "551234567"])
def test_bad_phone_is_refused_before_anything_is_written(svc, phone):
    with pytest.raises(HTTPException) as err:
        _send(whatsapp_phone=phone)
    assert err.value.status_code == 400
    assert err.value.detail == "Escribe los 10 dígitos del WhatsApp."
    svc["enable"].assert_not_called()
    svc["share"].assert_not_called()


def test_phone_is_reduced_to_digits(svc):
    _send(whatsapp_phone="55-1234-5678")
    assert svc["share"].call_args.kwargs["customer"]["phone"] == "5512345678"
    assert svc["share"].call_args.kwargs["whatsapp_phone"] == "5512345678"


def test_stored_customer_fields_are_kept(svc):
    svc["folios"]["f1"]["customer"] = {"type": "guest", "phone": "0000000000", "notes": "x"}
    _send()
    assert svc["share"].call_args.kwargs["customer"] == {
        "type": "guest",
        "phone": "5512345678",
        "notes": "x",
    }


def test_a_sibling_from_another_store_is_left_out_of_the_set(svc):
    svc["folios"]["f2"]["origin_group_id"] = "shop-2"
    svc["folios"]["f2"]["vehicle"] = {"maker": "Nissan", "model": "Tsuru"}  # would fail the car check
    out = _send()
    assert out["folio_ids"] == ["f1"]
    svc["enable"].assert_called_once_with(["f1"], True, "uid-1", share_prices=None, share_codes=None)
    svc["membership"].assert_called_once_with("uid-1", "shop-1")


def test_a_visibility_change_on_an_ordered_quote_is_refused_before_anything_is_enabled(svc):
    svc["folios"]["f1"]["pieces"] = [{"piece_id": "p1", "order": {"id": "o1"}}]
    with pytest.raises(HTTPException) as err:
        _send(share_prices=False)
    assert err.value.status_code == 409
    assert err.value.detail == "Ya hay piezas ordenadas: no se puede cambiar lo que ve el cliente"
    svc["enable"].assert_not_called()
    svc["share"].assert_not_called()


def test_an_unchanged_visibility_on_an_ordered_quote_still_sends(svc):
    svc["folios"]["f1"]["pieces"] = [{"piece_id": "p1", "order": {"id": "o1"}}]
    _send(share_prices=True)
    svc["enable"].assert_called_once()


def test_a_customer_name_over_80_characters_is_refused_before_anything_is_written(svc):
    with pytest.raises(HTTPException) as err:
        _send(customer_name="x" * 81)
    assert err.value.status_code == 400
    assert err.value.detail == "El nombre es demasiado largo"
    svc["enable"].assert_not_called()
    svc["share"].assert_not_called()


def test_a_customer_name_of_80_characters_is_accepted(svc):
    _send(customer_name="x" * 80)
    assert svc["share"].call_args.kwargs["customer"]["name"] == "x" * 80
