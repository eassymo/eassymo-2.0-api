"""After a quote is sent, only pieces with no price yet may change."""

import copy
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException

from app.services import MostradorFolioService as service

CAR = {"year": "2015", "maker": "Nissan", "model": "Tsuru", "version": "GS", "engine": "1.6"}
OTHER_CAR = {**CAR, "model": "Versa"}
SEEN = "Ya se envió al cliente: no se puede cambiar lo que ya vio."
NO_CAR = "Ya se envió al cliente: no se puede cambiar el auto."
NO_NEW = "Ya se envió al cliente: no se pueden agregar piezas."
ORIGIN = "64b000000000000000000001"
OTHER_SHOP = "64b000000000000000000002"
NETWORK = "Este folio ya fue asignado a un comprador y ya no puede editarse desde mostrador"


def _piece_a():
    return {
        "piece_id": "A",
        "name": "Bujía",
        "qty": 4,
        "status": "cotizada",
        "options": [{"brand": "NGK", "price": 95, "ready": True, "source_shop_id": ORIGIN}],
    }


def _piece_b():
    return {"piece_id": "B", "name": "Filtro", "qty": 1, "status": "pendiente", "options": []}


def _folio(**extra):
    doc = {
        "_id": "f1",
        "origin_group_id": ORIGIN,
        "status": "draft",
        "customer_ready": True,
        "customer": {"type": "guest", "name": "Pedro Pablo", "phone": "5550000000"},
        "vehicle": copy.deepcopy(CAR),
        "pieces": [_piece_a(), _piece_b()],
    }
    doc.update(extra)
    return doc


@pytest.fixture
def env(monkeypatch):
    state = {"folio": _folio()}
    monkeypatch.setattr(service.folioRepository, "find_by_id", lambda fid: state["folio"])
    set_pieces = MagicMock(return_value=state["folio"])
    edit = MagicMock(return_value=state["folio"])
    monkeypatch.setattr(service.folioRepository, "set_pieces", set_pieces)
    monkeypatch.setattr(service.folioRepository, "edit", edit)
    monkeypatch.setattr(service, "sync_assigned_folio", lambda fid: None)
    monkeypatch.setattr(service, "record_option_labels", lambda *a, **k: None)
    monkeypatch.setattr(service, "_hydrate", lambda doc: doc)
    return {"state": state, "set_pieces": set_pieces, "edit": edit}


def _refusal(call):
    with pytest.raises(HTTPException) as caught:
        call()
    return caught.value


def _pieces(env):
    return copy.deepcopy(env["state"]["folio"]["pieces"])


def _priced_b(pieces):
    pieces[1]["options"] = [{"brand": "Fram", "price": 80, "source_shop_id": ORIGIN}]
    return pieces


def test_sent_quote_refuses_car_change(env):
    err = _refusal(lambda: service.update("f1", {"vehicle": OTHER_CAR}))
    assert err.status_code == 403 and err.detail == NO_CAR
    env["edit"].assert_not_called()


def test_sent_quote_allows_same_car_with_stripped_strings(env):
    service.update("f1", {"vehicle": {**CAR, "maker": " Nissan ", "engine": "1.6 "}})
    env["edit"].assert_called_once()


def test_sent_quote_refuses_new_piece(env):
    pieces = _pieces(env) + [{"piece_id": "C", "name": "Aceite"}]
    err = _refusal(lambda: service.update_pieces("f1", pieces))
    assert err.status_code == 403 and err.detail == NO_NEW
    env["set_pieces"].assert_not_called()


def test_sent_quote_refuses_priced_piece_change(env):
    changed = _pieces(env)
    changed[0]["options"][0]["price"] = 120
    removed = _pieces(env)[1:]
    renamed = _pieces(env)
    renamed[0]["name"] = "Bujía iridio"
    for pieces in (changed, removed, renamed):
        err = _refusal(lambda: service.update_pieces("f1", pieces))
        assert err.status_code == 403 and err.detail == SEEN
    env["set_pieces"].assert_not_called()


def test_sent_quote_refuses_removing_unpriced_piece(env):
    err = _refusal(lambda: service.update_pieces("f1", _pieces(env)[:1]))
    assert err.status_code == 403 and err.detail == SEEN


def test_sent_quote_allows_pricing_unpriced_piece(env):
    service.update_pieces("f1", _priced_b(_pieces(env)))
    env["set_pieces"].assert_called_once()


def test_sent_quote_allows_discarding_unpriced_piece(env):
    pieces = _pieces(env)
    pieces[1]["status"] = "agotada"
    service.update_pieces("f1", pieces)
    env["set_pieces"].assert_called_once()


def test_sent_quote_allows_renaming_unpriced_piece(env):
    pieces = _pieces(env)
    pieces[1].update(
        name="Filtro de aceite", tipoParteId="tp-9", qty=3, position="Delantero", unitOfMeasure="Juego"
    )
    service.update_pieces("f1", pieces)
    env["set_pieces"].assert_called_once()


def test_priced_piece_stays_fixed_when_priced_alongside_unpriced(env):
    pieces = _priced_b(_pieces(env))
    pieces[0]["qty"] = 9
    err = _refusal(lambda: service.update_pieces("f1", pieces))
    assert err.detail == SEEN


def test_unchanged_list_passes(env):
    ordered = _piece_a()
    ordered["order"] = {"option_index": 0, "ordered_at": "2026-12-01T10:00:00Z"}
    guest_added = {**_piece_b(), "piece_id": "G", "name": "Faro", "added_by_guest": True}
    env["state"]["folio"]["pieces"] = [ordered, _piece_b(), guest_added]
    service.update_pieces("f1", _pieces(env))
    env["set_pieces"].assert_called_once()


def test_unsent_quote_edits_freely(env):
    env["state"]["folio"] = _folio(customer_ready=False, status="draft", customer={})
    service.update("f1", {"vehicle": OTHER_CAR})
    pieces = _pieces(env)
    pieces[0]["options"][0]["price"] = 120
    pieces[1]["name"] = "Otro"
    pieces.append({"piece_id": "C", "name": "Aceite"})
    service.update_pieces("f1", pieces)
    env["set_pieces"].assert_called_once()


def test_guest_claimed_quote_is_sent_not_read_only(env):
    env["state"]["folio"] = _folio(
        customer_ready=False, customer={"type": "guest", "user_uid": "device-1"}
    )
    service.update_pieces("f1", _priced_b(_pieces(env)))
    env["set_pieces"].assert_called_once()
    err = _refusal(lambda: service.update("f1", {"vehicle": OTHER_CAR}))
    assert err.detail == NO_CAR


def test_business_customer_can_still_get_prices_on_unpriced_piece(env):
    env["state"]["folio"] = _folio(
        customer={"type": "eassymo", "user_uid": "u9", "group_id": "64b000000000000000000009"}
    )
    service.update_pieces("f1", _priced_b(_pieces(env)))
    env["set_pieces"].assert_called_once()


def test_network_quote_stays_read_only(env):
    env["state"]["folio"] = _folio(part_request_ids=["pr1"])
    err = _refusal(lambda: service.update_pieces("f1", _priced_b(_pieces(env))))
    assert err.status_code == 403 and err.detail == NETWORK


def test_claim_guest_keeps_typed_name_and_phone(env):
    env["state"]["folio"] = _folio()
    service.claim_guest("f1", "device-1")
    saved = env["edit"].call_args[0][1]["customer"]
    assert saved["user_uid"] == "device-1"
    assert saved["name"] == "Pedro Pablo" and saved["phone"] == "5550000000"


def test_claim_owner_refuses_origin_member(env, monkeypatch):
    monkeypatch.setattr("app.dependencies.group_auth.user_belongs_to_group", lambda uid, gid: True)
    env["state"]["folio"] = _folio()
    err = _refusal(lambda: service.claim_owner("f1", "u1", "64b000000000000000000002"))
    assert err.status_code == 409 and err.detail == "Esta cotización es de tu tienda."


def test_claim_owner_refuses_origin_group_itself(env, monkeypatch):
    # The caller belongs to the store they select: the origin store itself.
    monkeypatch.setattr(
        "app.dependencies.group_auth.user_belongs_to_group",
        lambda uid, gid: gid == "64b000000000000000000001",
    )
    env["state"]["folio"] = _folio()
    err = _refusal(lambda: service.claim_owner("f1", "u1", "64b000000000000000000001"))
    assert err.status_code == 409 and err.detail == "Esta cotización es de tu tienda."


def test_business_claimed_quote_still_blocks_order_piece(env):
    env["state"]["folio"] = _folio(
        customer={"type": "eassymo", "user_uid": "u9", "group_id": "64b000000000000000000009"}
    )
    err = _refusal(lambda: service.order_piece("f1", "A", 0))
    assert err.status_code == 403 and err.detail == NETWORK


def test_price_given_after_sending_is_fixed_on_the_next_save(env):
    first = _priced_b(_pieces(env))
    service.update_pieces("f1", first)
    env["state"]["folio"]["pieces"] = copy.deepcopy(first)
    again = copy.deepcopy(first)
    again[1]["options"][0]["price"] = 10
    err = _refusal(lambda: service.update_pieces("f1", again))
    assert err.status_code == 403 and err.detail == SEEN


def test_sent_quote_refuses_a_repeated_piece_id(env):
    pieces = _pieces(env)
    err = _refusal(lambda: service.update_pieces("f1", [pieces[0], copy.deepcopy(pieces[0]), pieces[1]]))
    assert err.status_code == 403 and err.detail == NO_NEW


def test_malformed_piece_on_sent_quote_gets_the_schema_error(env):
    from pydantic import ValidationError

    pieces = _pieces(env)
    pieces[1]["qty"] = "many"
    with pytest.raises(ValidationError):
        service.update_pieces("f1", pieces)
    env["set_pieces"].assert_not_called()


def test_claim_owner_is_a_no_op_for_the_same_group_even_if_it_is_the_origin_store(env, monkeypatch):
    monkeypatch.setattr("app.dependencies.group_auth.user_belongs_to_group", lambda uid, gid: True)
    env["state"]["folio"] = _folio(
        customer={"type": "eassymo", "user_uid": "u1", "group_id": "64b000000000000000000002"}
    )
    result = service.claim_owner("f1", "u1", "64b000000000000000000002")
    assert result["claimed"] is False


def test_open_question_drafts_query_skips_sent_quotes(monkeypatch):
    from app.repositories import MostradorFolioRepository as repo

    col = MagicMock()
    monkeypatch.setattr(repo, "_col", lambda: col)
    repo.find_drafts_with_open_questions(origin_group_id="g1", creator_uid="u1")
    query = col.find.call_args[0][0]
    assert query["status"] == "draft"
    assert query["customer_ready"] == {"$ne": True}
    assert query["customer.user_uid"] == {"$in": [None, ""]}
    assert query["customer.group_id"] == {"$in": [None, ""]}


def _stored_pieces(env):
    return env["set_pieces"].call_args[0][1]


def test_sent_quote_keeps_other_shop_option_when_seller_prices_other_piece(env):
    env["state"]["folio"]["pieces"][0]["options"] = [
        {"brand": "Bosch", "price": 99, "source_shop_id": OTHER_SHOP}
    ]
    incoming = _pieces(env)
    # the seller screen only receives its own options
    incoming[0]["options"] = []
    incoming[1]["options"] = [{"brand": "Fram", "price": 80, "source_shop_id": ORIGIN}]
    service.update_pieces("f1", incoming)
    stored = _stored_pieces(env)
    assert [o["brand"] for o in stored[0]["options"]] == ["Bosch"]
    assert [o["brand"] for o in stored[1]["options"]] == ["Fram"]


def test_unsent_quote_save_keeps_other_shop_and_legacy_options(env):
    folio = env["state"]["folio"]
    folio.update(status="draft", customer_ready=False, customer={})
    folio["pieces"][0]["options"] = [
        {"brand": "NGK", "price": 95, "source_shop_id": ORIGIN},
        {"brand": "Bosch", "price": 99, "source_shop_id": OTHER_SHOP},
        {"brand": "Viejo", "price": 70},
    ]
    incoming = _pieces(env)
    incoming[0]["options"] = [{"brand": "NGK", "price": 90, "source_shop_id": ORIGIN}]
    service.update_pieces("f1", incoming)
    brands = [(o["brand"], o["price"]) for o in _stored_pieces(env)[0]["options"]]
    assert brands == [("NGK", 90), ("Bosch", 99), ("Viejo", 70)]


def test_removed_piece_takes_its_hidden_options_with_it(env):
    folio = env["state"]["folio"]
    folio.update(status="draft", customer_ready=False, customer={})
    folio["pieces"][1]["options"] = [{"brand": "Bosch", "price": 9, "source_shop_id": OTHER_SHOP}]
    service.update_pieces("f1", _pieces(env)[:1])
    assert [p["piece_id"] for p in _stored_pieces(env)] == ["A"]


def test_hidden_option_already_in_incoming_piece_is_not_duplicated(env):
    folio = env["state"]["folio"]
    folio.update(status="draft", customer_ready=False, customer={})
    folio["pieces"][0]["options"] = [
        {"brand": "Bosch", "code": "X1", "price": 99, "source_shop_id": OTHER_SHOP}
    ]
    incoming = _pieces(env)
    incoming[0]["options"] = [
        {"brand": " bosch ", "code": "x1", "price": 99, "source_shop_id": OTHER_SHOP}
    ]
    service.update_pieces("f1", incoming)
    assert len(_stored_pieces(env)[0]["options"]) == 1


def test_sent_quote_refuses_change_to_seller_visible_priced_piece_with_hidden_options(env):
    env["state"]["folio"]["pieces"][0]["options"] = [
        {"brand": "NGK", "price": 95, "source_shop_id": ORIGIN},
        {"brand": "Bosch", "price": 99, "source_shop_id": OTHER_SHOP},
    ]
    incoming = _pieces(env)
    incoming[0]["options"] = [{"brand": "NGK", "price": 120, "source_shop_id": ORIGIN}]
    err = _refusal(lambda: service.update_pieces("f1", incoming))
    assert err.status_code == 403 and err.detail == SEEN
    env["set_pieces"].assert_not_called()


def test_ordered_piece_keeps_stored_option_order(env):
    stored_options = [
        {"brand": "Bosch", "price": 99, "source_shop_id": OTHER_SHOP},
        {"brand": "NGK", "price": 95, "source_shop_id": ORIGIN},
    ]
    piece = env["state"]["folio"]["pieces"][0]
    piece["options"] = copy.deepcopy(stored_options)
    piece["order"] = {"option_index": 1, "ordered_at": "2026-01-01T00:00:00Z"}
    incoming = _pieces(env)
    incoming[0]["options"] = [stored_options[1]]
    service.update_pieces("f1", incoming)
    assert _stored_pieces(env)[0]["options"][1]["brand"] == "NGK"
    assert [o["brand"] for o in _stored_pieces(env)[0]["options"]] == ["Bosch", "NGK"]


def test_share_keeps_confirmed_and_closed_status(env, monkeypatch):
    monkeypatch.setattr(service, "_dispatch_notifications", lambda payload: payload)
    monkeypatch.setattr(service, "_group_name", lambda gid: "Tienda")
    for status in ("confirmed", "closed"):
        env["state"]["folio"]["status"] = status
        env["edit"].reset_mock()
        service.share("f1", None, share_prices=True, share_codes=True)
        assert env["edit"].call_args[0][1]["status"] == status
    env["state"]["folio"]["status"] = "draft"
    env["edit"].reset_mock()
    service.share("f1", None, share_prices=True, share_codes=True)
    assert env["edit"].call_args[0][1]["status"] == "shared"


def _edited_pieces(env):
    return env["edit"].call_args[0][1]["pieces"]


@pytest.mark.parametrize("sent", [True, False])
def test_patch_with_pieces_and_another_field_keeps_hidden_options(env, sent):
    folio = env["state"]["folio"]
    if not sent:
        folio.update(status="draft", customer_ready=False, customer={})
    folio["pieces"][0]["options"] = [
        {"brand": "NGK", "price": 95, "source_shop_id": ORIGIN},
        {"brand": "Bosch", "price": 99, "source_shop_id": OTHER_SHOP},
        {"brand": "Viejo", "price": 70},
    ]
    incoming = _pieces(env)
    # the seller screen only receives its own options
    incoming[0]["options"] = [{"brand": "NGK", "price": 95, "source_shop_id": ORIGIN}]
    service.update("f1", {"pieces": incoming, "vehicle": copy.deepcopy(CAR)})
    brands = [o["brand"] for o in _edited_pieces(env)[0]["options"]]
    assert brands == ["NGK", "Bosch", "Viejo"]
