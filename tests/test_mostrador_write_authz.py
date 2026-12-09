"""Who may write a counter quote (Mostrador folio), and what a sent quote still accepts."""

import copy
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI, HTTPException, Request

from app.routers import MostradorFolioRouter as router
from app.services import MostradorFolioService as service
from tests.asgi_client import AsgiClient

ORIGIN = "64b000000000000000000001"
OTHER_SHOP = "64b000000000000000000002"
BUYER = "64b000000000000000000003"
MEMBERS = {("seller", ORIGIN), ("rival", OTHER_SHOP), ("buyer", BUYER)}
TOKENS = {"seller-token": "seller", "buyer-token": "buyer"}

SEEN = "Ya se envió al cliente: no se puede cambiar lo que ya vio."
SENT_FIELDS = "Ya se envió al cliente: no se puede cambiar el cliente ni el estado."
OWN_STORE = "Esta cotización es de tu tienda."
NOT_MEMBER = "User does not belong to this group"
CAR = {"year": "2015", "maker": "Nissan", "model": "Tsuru", "version": "GS", "engine": "1.6"}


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


def _folio(sent=False, **extra):
    doc = {
        "_id": "f1",
        "origin_group_id": ORIGIN,
        "status": "shared" if sent else "draft",
        "customer_ready": sent,
        "customer": {"type": "guest", "name": "Pedro Pablo", "phone": "5550000000"},
        "vehicle": copy.deepcopy(CAR),
        "pieces": [_piece_a(), _piece_b()],
        "participant_shops": [{"group_id": OTHER_SHOP, "name": "Rival", "eassymo": True}],
    }
    doc.update(extra)
    return doc


@pytest.fixture
def env(monkeypatch):
    state = {"folio": _folio()}
    mocks = {
        "edit": MagicMock(side_effect=lambda fid, data: state["folio"]),
        "set_pieces": MagicMock(side_effect=lambda fid, pieces, now: state["folio"]),
        "set_piece_options": MagicMock(return_value=True),
        "link": MagicMock(side_effect=lambda fid, doc, uid, name, phone, gid: {"group_id": gid}),
    }
    monkeypatch.setattr(service.folioRepository, "find_by_id", lambda fid: state["folio"])
    monkeypatch.setattr(service.folioRepository, "edit", mocks["edit"])
    monkeypatch.setattr(service.folioRepository, "set_pieces", mocks["set_pieces"])
    monkeypatch.setattr(service.folioRepository, "set_piece_options", mocks["set_piece_options"])
    monkeypatch.setattr(service, "_link_folio_to_customer", mocks["link"])
    monkeypatch.setattr(service, "sync_assigned_folio", lambda fid: None)
    monkeypatch.setattr(service, "record_option_labels", lambda *a, **k: None)
    monkeypatch.setattr(service, "_append_activity_log", lambda *a, **k: None)
    monkeypatch.setattr(service, "_group_name", lambda gid: "Tienda")
    monkeypatch.setattr(service, "_hydrate", lambda doc: doc)
    monkeypatch.setattr(service, "folio_id_for_customer_change", lambda token: "f1")
    monkeypatch.setattr(service, "customer_view", lambda result: {"claimed": result["claimed"]})
    monkeypatch.setattr(
        "app.dependencies.group_auth.user_belongs_to_group",
        lambda uid, gid: (str(uid), str(gid)) in MEMBERS,
    )

    def verify(token):
        if token not in TOKENS:
            raise ValueError("Invalid Firebase token")
        return {"uid": TOKENS[token]}

    monkeypatch.setattr(router, "verify_firebase_token", verify)
    return {"state": state, **mocks}


@pytest.fixture
def client():
    app = FastAPI()

    @app.middleware("http")
    async def signed_in(request: Request, call_next):
        # Stands in for main.py's auth middleware, which skips /mostrador/public/.
        uid = request.headers.get("x-test-uid")
        if uid and not request.url.path.startswith("/mostrador/public/"):
            request.state.user = {"uid": uid}
        return await call_next(request)

    app.include_router(router.mostradorRouter)
    return AsgiClient(app)


def _refusal(call):
    with pytest.raises(HTTPException) as caught:
        call()
    return caught.value


def _pieces(env):
    return copy.deepcopy(env["state"]["folio"]["pieces"])


def _put(client, uid, body):
    headers = {"x-test-uid": uid} if uid else {}
    return client.request("PUT", "/mostrador/f1", headers=headers, json=body)


def _claim_guest(client, token=None):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return client.post(
        "/mostrador/public/tok/claim-guest", json={"guest_device_id": "device-1"}, headers=headers
    )


# ---- 1. PUT /mostrador/{id}: members of the selling store only -------------------------


def test_put_refuses_a_caller_outside_the_selling_store(env, client):
    response = _put(client, "rival", {"vehicle": {**CAR, "model": "Versa"}})
    assert response.status_code == 403 and NOT_MEMBER in response.json()["error"]
    env["edit"].assert_not_called()


def test_put_refuses_pieces_from_a_caller_outside_the_selling_store(env, client):
    pieces = _pieces(env)
    pieces[1]["name"] = "Filtro de aire"
    response = _put(client, "rival", {"pieces": pieces})
    assert response.status_code == 403
    env["set_pieces"].assert_not_called()


def test_put_needs_a_signed_in_caller(env, client):
    assert _put(client, None, {"pieces": _pieces(env)}).status_code == 401
    env["set_pieces"].assert_not_called()


def test_put_lets_a_member_of_the_selling_store_edit(env, client):
    pieces = _pieces(env)
    pieces[1]["name"] = "Filtro de aire"
    assert _put(client, "seller", {"pieces": pieces}).status_code == 200
    assert _put(client, "seller", {"vehicle": {**CAR, "model": "Versa"}}).status_code == 200
    env["set_pieces"].assert_called_once()
    env["edit"].assert_called_once()


# ---- 2. claim-owner: the GroupSelected header must be one of the caller's groups -------


def test_claim_owner_refuses_a_group_the_caller_does_not_belong_to(env):
    err = _refusal(lambda: service.claim_owner("f1", "rival", BUYER))
    assert err.status_code == 403 and err.detail == NOT_MEMBER
    env["link"].assert_not_called()


def test_claim_owner_does_not_hand_a_claimed_quote_to_an_outsider_naming_its_group(env):
    env["state"]["folio"] = _folio(
        sent=True, customer={"type": "eassymo", "user_uid": "buyer", "group_id": BUYER}
    )
    err = _refusal(lambda: service.claim_owner("f1", "rival", BUYER))
    assert err.status_code == 403 and err.detail == NOT_MEMBER


def test_claim_owner_answers_400_to_a_malformed_group_header(monkeypatch):
    # The real membership check: a non-ObjectId group fails before any database call.
    monkeypatch.setattr(service.folioRepository, "find_by_id", lambda fid: _folio())
    with pytest.raises(Exception) as caught:
        service.claim_owner("f1", "buyer", "not-a-group-id")
    assert isinstance(caught.value, HTTPException), caught.value
    assert caught.value.status_code == 400
    assert caught.value.detail == "La tienda seleccionada no es válida."


def test_claim_owner_links_a_member_of_the_header_group(env):
    result = service.claim_owner("f1", "buyer", BUYER)
    assert result["claimed"] is True
    assert env["link"].call_args[0][5] == BUYER


# ---- 3. options routes follow the sent-quote lock ---------------------------------------


def test_options_route_refuses_changing_the_stores_option_on_a_priced_sent_piece(env):
    env["state"]["folio"] = _folio(sent=True)
    err = _refusal(
        lambda: service.submit_shop_options(
            "f1", "A", [{"brand": "NGK", "price": 120}], ORIGIN, "Tienda"
        )
    )
    assert err.status_code == 403 and err.detail == SEEN
    env["set_piece_options"].assert_not_called()


def test_group_options_route_refuses_changing_the_stores_option_on_a_priced_sent_piece(env):
    env["state"]["folio"] = _folio(sent=True)
    err = _refusal(
        lambda: service.submit_group_options("f1", "A", [{"brand": "NGK", "price": 120}], ORIGIN)
    )
    assert err.status_code == 403 and err.detail == SEEN
    env["set_piece_options"].assert_not_called()


def test_options_routes_still_price_an_unpriced_piece_of_a_sent_quote(env):
    env["state"]["folio"] = _folio(sent=True)
    fram = [{"brand": "Fram", "price": 80}]
    service.submit_shop_options("f1", "B", fram, ORIGIN, "Tienda")
    service.submit_group_options("f1", "B", fram, ORIGIN)
    assert env["set_piece_options"].call_count == 2


def test_options_route_accepts_the_same_options_again_on_a_priced_sent_piece(env):
    # The route tags options itself (shop name, ready): that alone is not a change.
    env["state"]["folio"] = _folio(sent=True)
    service.submit_shop_options("f1", "A", [{"brand": "NGK", "price": 95}], ORIGIN, None)
    service.submit_group_options("f1", "A", [{"brand": "NGK", "price": 95}], ORIGIN)
    assert env["set_piece_options"].call_count == 2


def test_a_malformed_legacy_piece_does_not_block_options_on_another_piece(env):
    folio = _folio(sent=True)
    folio["pieces"].append({"piece_id": "C", "name": "Aceite", "qty": "many"})
    env["state"]["folio"] = folio
    service.submit_group_options("f1", "B", [{"brand": "Fram", "price": 80}], ORIGIN)
    env["set_piece_options"].assert_called_once()


def test_another_shop_can_still_bid_on_a_priced_sent_piece(env):
    env["state"]["folio"] = _folio(sent=True)
    service.submit_group_options("f1", "A", [{"brand": "Bosch", "price": 99}], OTHER_SHOP)
    env["set_piece_options"].assert_called_once()


# ---- 4. update(): status, customer and part requests are fixed once sent ---------------


@pytest.mark.parametrize(
    "patch",
    [
        {"status": "draft"},
        {"customer": {"type": "guest", "name": "Otro cliente", "phone": "5551111111"}},
        {"customer": None},
        {"part_request_ids": ["pr1"]},
    ],
)
def test_sent_quote_refuses_changes_to_status_customer_and_part_requests(env, patch):
    env["state"]["folio"] = _folio(sent=True)
    err = _refusal(lambda: service.update("f1", patch))
    assert err.status_code == 403 and err.detail == SENT_FIELDS
    env["edit"].assert_not_called()


def test_sent_quote_accepts_those_fields_unchanged(env):
    folio = _folio(sent=True)
    env["state"]["folio"] = folio
    # The share dialog sends the customer with empty ids it did not have.
    customer = {**folio["customer"], "user_uid": None, "group_id": None}
    service.update(
        "f1",
        {"status": "shared", "customer": customer, "part_request_ids": [], "share_prices": False},
    )
    env["edit"].assert_called_once()


@pytest.mark.parametrize(
    "patch",
    [{"whatsapp_pending_questions": []}, {"sibling_uid": "s1"}],
)
def test_sent_quote_still_takes_the_whatsapp_bots_own_fields(env, patch):
    env["state"]["folio"] = _folio(sent=True)
    service.update("f1", patch)
    env["edit"].assert_called_once()


def test_unsent_quote_still_takes_a_new_customer(env):
    service.update("f1", {"customer": {"type": "guest", "name": "Otro", "phone": "5551111111"}})
    env["edit"].assert_called_once()


# ---- 5. claim-guest: a signed-in member of the selling store cannot claim -------------


def test_claim_guest_refuses_a_signed_in_member_of_the_selling_store(env, client):
    env["state"]["folio"] = _folio(sent=True)
    response = _claim_guest(client, "seller-token")
    assert response.status_code == 409 and OWN_STORE in response.json()["error"]
    env["edit"].assert_not_called()


def test_claim_guest_still_works_for_an_anonymous_guest(env, client):
    env["state"]["folio"] = _folio(sent=True)
    response = _claim_guest(client)
    assert response.status_code == 200 and response.json()["body"]["claimed"] is True
    assert env["edit"].call_args[0][1]["customer"]["user_uid"] == "device-1"


def test_claim_guest_treats_an_unreadable_token_as_an_anonymous_guest(env, client):
    env["state"]["folio"] = _folio(sent=True)
    assert _claim_guest(client, "expired-token").status_code == 200
    env["edit"].assert_called_once()
