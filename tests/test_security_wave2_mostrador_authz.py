"""Security Wave 2 Slice 2B tests: Mostrador authenticated folio authz, by-folio isolation & Wave 1 P2 cleanups."""

import sys
from unittest.mock import MagicMock

# Stub database module before importing any app.* modules (offline sandbox).
if "app.config.database" not in sys.modules:
    _db_stub = MagicMock()
    sys.modules["app.config.database"] = _db_stub
    import app.config
    app.config.database = _db_stub

import pytest
from fastapi import FastAPI, Request

from app.dependencies import group_auth
from app.repositories import OrderRepository as order_repository
from app.repositories import PartRequestRepository as part_request_repository
from app.repositories import PendingCartRepository as pending_cart_repository
from app.routers import MostradorFolioRouter as mostrador_router_mod
from app.routers.MostradorFolioRouter import mostradorRouter
from app.services import MostradorFolioService as folio_service
from app.services import WhatsappFolioThreadService as whatsapp_thread_service
from tests.asgi_client import AsgiClient


FOLIO_ID = "507f1f77bcf86cd799439011"
ORDER_ID = "507f1f77bcf86cd799439021"
PR_ID_1 = "507f1f77bcf86cd799439031"
PR_ID_2 = "507f1f77bcf86cd799439032"
CART_ID = "507f1f77bcf86cd799439041"

ORIGIN_GID = "507f1f77bcf86cd799439012"
PARTICIPANT_GID = "507f1f77bcf86cd799439013"
PARTICIPANT_B_GID = "507f1f77bcf86cd799439018"
CUSTOMER_GID = "507f1f77bcf86cd799439014"
FOREIGN_GID = "507f1f77bcf86cd799439015"
COMMISSIONER_GID = "507f1f77bcf86cd799439016"
SUBSCRIBED_GID = "507f1f77bcf86cd799439017"

MEMBERSHIPS = {
    ("origin-uid", ORIGIN_GID),
    ("part-a-uid", PARTICIPANT_GID),
    ("part-b-uid", PARTICIPANT_B_GID),
    ("cust-group-uid", CUSTOMER_GID),
    ("foreign-uid", FOREIGN_GID),
    ("comm-uid", COMMISSIONER_GID),
    ("sub-uid", SUBSCRIBED_GID),
}


def _make_client() -> AsgiClient:
    app = FastAPI()

    @app.middleware("http")
    async def inject_user(request: Request, call_next):
        uid = request.headers.get("x-test-uid")
        if uid:
            request.state.user = {
                "uid": uid,
                "super_admin": request.headers.get("x-test-admin") == "1",
            }
        return await call_next(request)

    app.include_router(mostradorRouter)
    return AsgiClient(app)


def _sample_folio(**overrides) -> dict:
    doc = {
        "_id": FOLIO_ID,
        "origin_group_id": ORIGIN_GID,
        "share_token": "tok-123",
        "status": "draft",
        "folio_code": "ABC123",
        "customer_ready": True,
        "vehicle": {"year": "2020", "maker": "Nissan", "model": "Versa"},
        "pieces": [{"piece_id": "p1", "name": "Bumper", "options": []}],
        "participant_shops": [
            {"group_id": PARTICIPANT_GID, "name": "Part A", "eassymo": True},
            {"group_id": PARTICIPANT_B_GID, "name": "Part B", "eassymo": True},
        ],
        "customer": {
            "type": "eassymo",
            "name": "Cliente",
            "phone": "5512345678",
            "user_uid": "cust-uid",
            "group_id": CUSTOMER_GID,
        },
    }
    doc.update(overrides)
    return doc


@pytest.fixture
def env(monkeypatch):
    monkeypatch.delenv("AUTHZ_READ_SCOPE_MODE", raising=False)
    monkeypatch.delenv("GROUP_SCOPE_MODE", raising=False)
    monkeypatch.setattr(
        group_auth,
        "user_belongs_to_group",
        lambda uid, gid: (str(uid), str(gid)) in MEMBERSHIPS,
    )
    folio = _sample_folio()
    monkeypatch.setattr(folio_service.folioRepository, "find_by_id", lambda fid: folio if str(fid) == FOLIO_ID else None)
    monkeypatch.setattr(folio_service, "_hydrate", lambda doc: {**doc, "_id": str(doc.get("_id", FOLIO_ID))})
    monkeypatch.setattr(folio_service, "get", lambda fid: {"_id": fid})
    monkeypatch.setattr(folio_service, "mark_customer_ready", lambda fid, **kw: {"ok": "customer_ready"})
    monkeypatch.setattr(folio_service, "share", lambda fid, **kw: {"ok": "share"})
    monkeypatch.setattr(folio_service, "complete_in_person_delivery", lambda fid: {"ok": "deliver"})
    monkeypatch.setattr(folio_service, "link_existing_customer", lambda fid, **kw: {"ok": "link_customer"})
    monkeypatch.setattr(folio_service, "assign_to_group", lambda fid, **kw: {"ok": "assign_group"})
    monkeypatch.setattr(folio_service, "invite_shop", lambda fid, **kw: {"ok": "invite_shop"})
    monkeypatch.setattr(folio_service, "order_piece", lambda fid, **kw: {"ok": "order"})
    monkeypatch.setattr(folio_service, "unorder_piece", lambda fid, pid, **kw: {"ok": "unorder"})
    monkeypatch.setattr(folio_service, "confirm", lambda fid, **kw: {"ok": "confirm"})
    monkeypatch.setattr(folio_service, "add_piece_by_shop", lambda fid, gid, data: {"ok": "shop_pieces", "gid": gid})
    monkeypatch.setattr(folio_service, "submit_group_options", lambda fid, **kw: {"ok": "group_options"})
    monkeypatch.setattr(folio_service, "confirm_guest_option", lambda fid, pid, idx, gid: {"ok": "confirm_guest"})
    monkeypatch.setattr(folio_service, "submit_shop_options", lambda fid, **kw: {"ok": "options"})
    monkeypatch.setattr(folio_service, "confirm_pickup", lambda oid, **kw: {"ok": "pickup"})
    return {"folio": folio, "client": _make_client()}


# ---------------------------------------------------------------------------
# 1. GET /mostrador/{folio_id}
# ---------------------------------------------------------------------------


def test_get_folio_bad_oid_400_and_unauth_401(env):
    c = env["client"]
    assert c.get("/mostrador/not-an-oid", headers={"x-test-uid": "origin-uid"}).status_code == 400
    assert c.get(f"/mostrador/{FOLIO_ID}").status_code == 401


def test_get_folio_missing_404(env):
    assert env["client"].get(f"/mostrador/{ORDER_ID}", headers={"x-test-uid": "origin-uid"}).status_code == 404


def test_get_folio_access_matrix(env):
    c = env["client"]
    assert c.get(f"/mostrador/{FOLIO_ID}", headers={"x-test-uid": "foreign-uid"}).status_code == 403
    assert c.get(f"/mostrador/{FOLIO_ID}", headers={"x-test-uid": "origin-uid"}).status_code == 200
    assert c.get(f"/mostrador/{FOLIO_ID}", headers={"x-test-uid": "part-a-uid"}).status_code == 200
    assert c.get(f"/mostrador/{FOLIO_ID}", headers={"x-test-uid": "cust-group-uid"}).status_code == 200
    assert c.get(f"/mostrador/{FOLIO_ID}", headers={"x-test-uid": "cust-uid"}).status_code == 200
    assert c.get(f"/mostrador/{FOLIO_ID}", headers={"x-test-uid": "sa", "x-test-admin": "1"}).status_code == 200


def test_get_folio_denies_guest_customer_uid_and_non_eassymo_participant(env, monkeypatch):
    doc = _sample_folio(
        participant_shops=[{"group_id": PARTICIPANT_GID, "name": "Temp", "eassymo": False}],
        customer={"type": "guest", "user_uid": "guest-uid", "group_id": None},
    )
    monkeypatch.setattr(folio_service.folioRepository, "find_by_id", lambda fid: doc)
    c = env["client"]
    assert c.get(f"/mostrador/{FOLIO_ID}", headers={"x-test-uid": "part-a-uid"}).status_code == 403
    assert c.get(f"/mostrador/{FOLIO_ID}", headers={"x-test-uid": "guest-uid"}).status_code == 403


# ---------------------------------------------------------------------------
# 2. GET /mostrador/by-folio/{folio_code}
# ---------------------------------------------------------------------------


def test_by_folio_mostrador_isolation(env, monkeypatch):
    doc = _sample_folio()
    monkeypatch.setattr(folio_service.folioRepository, "find_by_folio_code", lambda code: doc if code == "ABC123" else None)
    c = env["client"]
    assert c.get("/mostrador/by-folio/ABC123").status_code == 401
    assert c.get("/mostrador/by-folio/ABC123", headers={"x-test-uid": "foreign-uid"}).status_code == 403
    assert c.get("/mostrador/by-folio/ABC123", headers={"x-test-uid": "origin-uid"}).status_code == 200
    assert c.get("/mostrador/by-folio/ABC123", headers={"x-test-uid": "part-a-uid"}).status_code == 200
    assert c.get("/mostrador/by-folio/ABC123", headers={"x-test-uid": "cust-group-uid"}).status_code == 200


def test_by_folio_part_request_isolation(env, monkeypatch):
    pr = {
        "_id": PR_ID_1,
        "creatorGroup": CUSTOMER_GID,
        "commissioner_group": COMMISSIONER_GID,
        "subscribedSellers": [SUBSCRIBED_GID],
        "subscribedFollowers": [PARTICIPANT_GID],
        "part": {"tipoParteDescripcion": "Bumper"},
    }
    monkeypatch.setattr(folio_service.folioRepository, "find_by_folio_code", lambda code: None)
    monkeypatch.setattr(folio_service.folioRepository, "find_by_share_token", lambda code: None)
    monkeypatch.setattr(
        part_request_repository,
        "find_by_id",
        lambda code: (_ for _ in ()).throw(AssertionError("Must use find_one_by_id, not find_by_id")),
    )
    monkeypatch.setattr(part_request_repository, "find_one_by_id", lambda code: pr if code == PR_ID_1 else None)
    c = env["client"]
    assert c.get(f"/mostrador/by-folio/{PR_ID_1}", headers={"x-test-uid": "foreign-uid"}).status_code == 403
    assert c.get(f"/mostrador/by-folio/{PR_ID_1}", headers={"x-test-uid": "cust-group-uid"}).status_code == 200
    assert c.get(f"/mostrador/by-folio/{PR_ID_1}", headers={"x-test-uid": "comm-uid"}).status_code == 200
    assert c.get(f"/mostrador/by-folio/{PR_ID_1}", headers={"x-test-uid": "sub-uid"}).status_code == 200
    assert c.get(f"/mostrador/by-folio/{PR_ID_1}", headers={"x-test-uid": "part-a-uid"}).status_code == 200


def test_by_folio_pending_cart_isolation(env, monkeypatch):
    cart = {"_id": CART_ID, "group_id": CUSTOMER_GID, "user_uid": "cust-uid", "part_list": []}
    monkeypatch.setattr(folio_service.folioRepository, "find_by_folio_code", lambda code: None)
    monkeypatch.setattr(folio_service.folioRepository, "find_by_share_token", lambda code: None)
    monkeypatch.setattr(
        part_request_repository,
        "find_by_id",
        lambda code: (_ for _ in ()).throw(AssertionError("Must use find_one_by_id, not find_by_id")),
    )
    monkeypatch.setattr(part_request_repository, "find_one_by_id", lambda code: None)
    monkeypatch.setattr(pending_cart_repository, "find_by_id", lambda code: cart if code == CART_ID else None)
    c = env["client"]
    assert c.get(f"/mostrador/by-folio/{CART_ID}", headers={"x-test-uid": "foreign-uid"}).status_code == 403
    assert c.get(f"/mostrador/by-folio/{CART_ID}", headers={"x-test-uid": "cust-group-uid"}).status_code == 200
    assert c.get(f"/mostrador/by-folio/{CART_ID}", headers={"x-test-uid": "cust-uid"}).status_code == 200


def test_by_folio_non_hex_24_char_and_unauth_401_nonexistent(env, monkeypatch):
    non_hex_24 = "z" * 24
    monkeypatch.setattr(folio_service.folioRepository, "find_by_folio_code", lambda code: None)
    monkeypatch.setattr(folio_service.folioRepository, "find_by_share_token", lambda code: None)
    monkeypatch.setattr(
        part_request_repository,
        "find_one_by_id",
        lambda code: (_ for _ in ()).throw(AssertionError("Should not call find_one_by_id for non-ObjectId")),
    )
    monkeypatch.setattr(
        pending_cart_repository,
        "find_by_id",
        lambda code: (_ for _ in ()).throw(AssertionError("Should not call find_by_id for non-ObjectId")),
    )
    monkeypatch.setattr(part_request_repository, "find_by_specific_order_uid", lambda code: [])
    c = env["client"]
    assert c.get("/mostrador/by-folio/NONEXISTENT").status_code == 401
    assert c.get(f"/mostrador/by-folio/{non_hex_24}").status_code == 401
    assert c.get(f"/mostrador/by-folio/{non_hex_24}", headers={"x-test-uid": "origin-uid"}).status_code == 404


def test_by_folio_part_request_group_does_not_union_mixed_tenants(env, monkeypatch):
    mixed = [
        {"_id": PR_ID_1, "creatorGroup": CUSTOMER_GID, "part": {"tipoParteDescripcion": "P1"}},
        {"_id": PR_ID_2, "creatorGroup": FOREIGN_GID, "part": {"tipoParteDescripcion": "P2"}},
    ]
    monkeypatch.setattr(folio_service.folioRepository, "find_by_folio_code", lambda code: None)
    monkeypatch.setattr(folio_service.folioRepository, "find_by_share_token", lambda code: None)
    monkeypatch.setattr(part_request_repository, "find_by_specific_order_uid", lambda code: mixed if code == "batch-1" else [])
    c = env["client"]
    assert c.get("/mostrador/by-folio/batch-1", headers={"x-test-uid": "cust-group-uid"}).status_code == 403
    assert c.get("/mostrador/by-folio/batch-1", headers={"x-test-uid": "foreign-uid"}).status_code == 403
    assert c.get("/mostrador/by-folio/batch-1", headers={"x-test-uid": "sa", "x-test-admin": "1"}).status_code == 200


# ---------------------------------------------------------------------------
# 3. Origin-only write routes (always enforce even under AUTHZ_READ_SCOPE_MODE=log_only)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path,payload",
    [
        (f"/mostrador/{FOLIO_ID}/customer-ready", {}),
        (f"/mostrador/{FOLIO_ID}/share", {}),
        (f"/mostrador/{FOLIO_ID}/deliver", {}),
        (f"/mostrador/{FOLIO_ID}/link-customer", {"phone": "5512345678"}),
        (f"/mostrador/{FOLIO_ID}/assign-group", {"group_id": CUSTOMER_GID}),
    ],
)
def test_origin_only_writes_reject_foreign_participant_and_customer_even_in_log_only(env, monkeypatch, path, payload):
    monkeypatch.setenv("AUTHZ_READ_SCOPE_MODE", "log_only")
    c = env["client"]
    assert c.post(path, json=payload).status_code == 401
    assert c.post(path, json=payload, headers={"x-test-uid": "foreign-uid"}).status_code == 403
    assert c.post(path, json=payload, headers={"x-test-uid": "part-a-uid"}).status_code == 403
    assert c.post(path, json=payload, headers={"x-test-uid": "cust-group-uid"}).status_code == 403
    assert c.post(path, json=payload, headers={"x-test-uid": "origin-uid"}).status_code == 200


# ---------------------------------------------------------------------------
# 4. Origin + customer write routes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "method,path,payload",
    [
        ("POST", f"/mostrador/{FOLIO_ID}/invite-shop", {"group_id": PARTICIPANT_GID}),
        ("POST", f"/mostrador/{FOLIO_ID}/order", {"piece_id": "p1", "option_index": 0}),
        ("DELETE", f"/mostrador/{FOLIO_ID}/order/p1", None),
        ("POST", f"/mostrador/{FOLIO_ID}/confirm", None),
    ],
)
def test_origin_or_customer_writes_matrix(env, method, path, payload):
    c = env["client"]
    assert c.request(method, path, json=payload, headers={"x-test-uid": "foreign-uid"}).status_code == 403
    assert c.request(method, path, json=payload, headers={"x-test-uid": "part-a-uid"}).status_code == 403
    assert c.request(method, path, json=payload, headers={"x-test-uid": "origin-uid"}).status_code == 200
    assert c.request(method, path, json=payload, headers={"x-test-uid": "cust-group-uid"}).status_code == 200
    assert c.request(method, path, json=payload, headers={"x-test-uid": "cust-uid"}).status_code == 200


# ---------------------------------------------------------------------------
# 5. Origin + participant write routes & shop_id / groupselected anti-spoofing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path,payload",
    [
        (f"/mostrador/{FOLIO_ID}/shop-pieces", {"name": "Filtro"}),
        (f"/mostrador/{FOLIO_ID}/group-options", {"piece_id": "p1", "options": []}),
        (f"/mostrador/{FOLIO_ID}/pieces/p1/options/0/confirm", None),
    ],
)
def test_participant_write_routes_and_groupselected_spoof_guard(env, path, payload):
    c = env["client"]
    assert c.post(path, json=payload, headers={"x-test-uid": "foreign-uid", "groupselected": FOREIGN_GID}).status_code == 403
    assert c.post(path, json=payload, headers={"x-test-uid": "cust-group-uid", "groupselected": CUSTOMER_GID}).status_code == 403
    # Participant A spoofing Participant B's groupselected header must be denied
    assert c.post(path, json=payload, headers={"x-test-uid": "part-a-uid", "groupselected": PARTICIPANT_B_GID}).status_code == 403
    assert c.post(path, json=payload, headers={"x-test-uid": "part-a-uid", "groupselected": PARTICIPANT_GID}).status_code == 200
    assert c.post(path, json=payload, headers={"x-test-uid": "origin-uid", "groupselected": ORIGIN_GID}).status_code == 200


def test_options_rejects_spoofed_shop_id_and_allows_own_or_origin(env):
    c = env["client"]
    path = f"/mostrador/{FOLIO_ID}/options"
    assert c.post(
        path,
        json={"piece_id": "p1", "shop_id": FOREIGN_GID, "options": []},
        headers={"x-test-uid": "foreign-uid"},
    ).status_code == 403
    # Participant A attempting to submit options claiming to be Participant B or Origin -> 403
    assert c.post(
        path,
        json={"piece_id": "p1", "shop_id": PARTICIPANT_B_GID, "options": []},
        headers={"x-test-uid": "part-a-uid", "groupselected": PARTICIPANT_GID},
    ).status_code == 403
    assert c.post(
        path,
        json={"piece_id": "p1", "shop_id": ORIGIN_GID, "options": []},
        headers={"x-test-uid": "part-a-uid", "groupselected": PARTICIPANT_GID},
    ).status_code == 403
    # Participant A submitting with own shop_id -> 200
    assert c.post(
        path,
        json={"piece_id": "p1", "shop_id": PARTICIPANT_GID, "options": []},
        headers={"x-test-uid": "part-a-uid", "groupselected": PARTICIPANT_GID},
    ).status_code == 200
    # Origin seller submitting proxy option for Participant B -> 200
    assert c.post(
        path,
        json={"piece_id": "p1", "shop_id": PARTICIPANT_B_GID, "options": []},
        headers={"x-test-uid": "origin-uid", "groupselected": ORIGIN_GID},
    ).status_code == 200
    # Super admin -> 200
    assert c.post(
        path,
        json={"piece_id": "p1", "shop_id": PARTICIPANT_B_GID, "options": []},
        headers={"x-test-uid": "sa", "x-test-admin": "1"},
    ).status_code == 200


# ---------------------------------------------------------------------------
# 6. POST /mostrador/order/{order_id}/pickup
# ---------------------------------------------------------------------------


def test_confirm_pickup_authz_matrix(env, monkeypatch):
    order_doc = {
        "_id": ORDER_ID,
        "group": CUSTOMER_GID,
        "offer": {"group_id": ORIGIN_GID},
    }
    monkeypatch.setattr(order_repository, "find_one", lambda q: order_doc if str(q.get("_id")) == ORDER_ID else None)
    monkeypatch.setenv("AUTHZ_READ_SCOPE_MODE", "log_only")
    c = env["client"]
    payload = {"delivery_customer_signature_url": "https://sig", "delivery_received_by_name": "Juan"}

    assert c.post("/mostrador/order/bad-oid/pickup", json=payload, headers={"x-test-uid": "origin-uid"}).status_code == 400
    assert c.post(f"/mostrador/order/{PR_ID_1}/pickup", json=payload, headers={"x-test-uid": "origin-uid"}).status_code == 404
    assert c.post(f"/mostrador/order/{ORDER_ID}/pickup", json=payload).status_code == 401
    assert c.post(f"/mostrador/order/{ORDER_ID}/pickup", json=payload, headers={"x-test-uid": "foreign-uid"}).status_code == 403
    assert c.post(f"/mostrador/order/{ORDER_ID}/pickup", json=payload, headers={"x-test-uid": "origin-uid"}).status_code == 200
    assert c.post(f"/mostrador/order/{ORDER_ID}/pickup", json=payload, headers={"x-test-uid": "cust-group-uid"}).status_code == 200


# ---------------------------------------------------------------------------
# 7. Wave 1 P2 cleanups
# ---------------------------------------------------------------------------


def test_unused_require_verified_bearer_uid_removed_from_router():
    assert not hasattr(mostrador_router_mod, "require_verified_bearer_uid")


@pytest.mark.parametrize(
    "doc_overrides",
    [
        {"customer": {"type": "eassymo", "user_uid": "other-uid", "group_id": None}},
        {"customer": {"type": "eassymo", "user_uid": None, "group_id": CUSTOMER_GID}},
        {"customer": {"type": "guest", "user_uid": "guest-1", "group_id": None}, "part_request_ids": [PR_ID_1]},
    ],
)
def test_claim_account_and_create_taller_account_enforce_shared_conflict_guard(monkeypatch, doc_overrides):
    doc = _sample_folio(**doc_overrides)
    monkeypatch.setattr(group_auth, "user_belongs_to_group", lambda uid, gid: False)
    monkeypatch.setattr(folio_service.folioRepository, "find_by_id", lambda fid: doc)
    monkeypatch.setattr(folio_service, "_ensure_platform_user", lambda uid, name, phone: {"uid": uid})
    monkeypatch.setattr(folio_service, "_resolve_existing_group_id", lambda uid, gt: None)
    edited = []
    monkeypatch.setattr(folio_service.folioRepository, "edit", lambda fid, data: edited.append(data))

    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc1:
        folio_service.claim_account(FOLIO_ID, "attacker-uid", "Name", "5500000000", "Shop")
    assert exc1.value.status_code == 409
    assert exc1.value.detail == "Este folio ya fue reclamado."

    with pytest.raises(HTTPException) as exc2:
        folio_service.create_taller_account(FOLIO_ID, "attacker-uid", "Name", "5500000000", "Shop")
    assert exc2.value.status_code == 409
    assert exc2.value.detail == "Este folio ya fue reclamado."
    assert edited == []


# ---------------------------------------------------------------------------
# 8. Wave 2 Fix Wave B: POST /mostrador, /{folio_id}/options, for-group/whatsapp-thread
# ---------------------------------------------------------------------------


def test_create_folio_tenant_guard(env, monkeypatch):
    calls = []

    def fake_create(data, uid, group_id):
        calls.append({"origin_group_id": data.get("origin_group_id"), "uid": uid, "group_id": group_id})
        return {"_id": FOLIO_ID, "origin_group_id": data.get("origin_group_id")}

    monkeypatch.setattr(folio_service, "create", fake_create)
    c = env["client"]

    # Unauthenticated -> 401
    assert c.post("/mostrador", json={"origin_group_id": ORIGIN_GID}).status_code == 401
    # Missing both origin_group_id and groupselected -> 400
    assert c.post("/mostrador", json={}, headers={"x-test-uid": "origin-uid"}).status_code == 400
    # Malformed origin_group_id -> 400
    assert c.post("/mostrador", json={"origin_group_id": "bad-oid"}, headers={"x-test-uid": "origin-uid"}).status_code == 400
    # Foreign origin_group_id even with own groupselected -> 403
    assert c.post(
        "/mostrador",
        json={"origin_group_id": FOREIGN_GID},
        headers={"x-test-uid": "origin-uid", "groupselected": ORIGIN_GID},
    ).status_code == 403
    assert calls == []

    # Own origin_group_id -> 201 and forces data["origin_group_id"]
    r1 = c.post("/mostrador", json={"origin_group_id": f" {ORIGIN_GID} "}, headers={"x-test-uid": "origin-uid"})
    assert r1.status_code == 201
    assert calls[-1] == {"origin_group_id": ORIGIN_GID, "uid": "origin-uid", "group_id": ORIGIN_GID}

    # Omitted/blank origin_group_id falls back to own groupselected -> 201
    r2 = c.post(
        "/mostrador",
        json={"origin_group_id": "   "},
        headers={"x-test-uid": "origin-uid", "groupselected": ORIGIN_GID},
    )
    assert r2.status_code == 201
    assert calls[-1] == {"origin_group_id": ORIGIN_GID, "uid": "origin-uid", "group_id": ORIGIN_GID}

    # Super admin -> 201
    r3 = c.post(
        "/mostrador",
        json={"origin_group_id": FOREIGN_GID},
        headers={"x-test-uid": "sa", "x-test-admin": "1"},
    )
    assert r3.status_code == 201
    assert calls[-1] == {"origin_group_id": FOREIGN_GID, "uid": "sa", "group_id": FOREIGN_GID}


def test_options_rejects_whitespace_and_omitted_shop_id(env, monkeypatch):
    calls = []

    def fake_submit_shop_options(folio_id, **kw):
        calls.append(kw)
        return {"ok": "options", "shop_id": kw.get("shop_id")}

    monkeypatch.setattr(folio_service, "submit_shop_options", fake_submit_shop_options)
    c = env["client"]
    path = f"/mostrador/{FOLIO_ID}/options"

    # Whitespace shop_id with omitted groupselected -> 400
    assert c.post(
        path,
        json={"piece_id": "p1", "shop_id": "   ", "options": []},
        headers={"x-test-uid": "part-a-uid"},
    ).status_code == 400
    # Omitted shop_id with whitespace groupselected -> 400
    assert c.post(
        path,
        json={"piece_id": "p1", "options": []},
        headers={"x-test-uid": "part-a-uid", "groupselected": "   "},
    ).status_code == 400
    # Malformed shop_id -> 400
    assert c.post(
        path,
        json={"piece_id": "p1", "shop_id": "not-an-oid", "options": []},
        headers={"x-test-uid": "part-a-uid", "groupselected": PARTICIPANT_GID},
    ).status_code == 400
    # Omitted shop_id with foreign groupselected -> 403
    assert c.post(
        path,
        json={"piece_id": "p1", "options": []},
        headers={"x-test-uid": "part-a-uid", "groupselected": FOREIGN_GID},
    ).status_code == 403
    assert calls == []

    # Whitespace shop_id falls back cleanly to valid groupselected -> 200 with effective_shop_id
    r1 = c.post(
        path,
        json={"piece_id": "p1", "shop_id": "   ", "options": []},
        headers={"x-test-uid": "part-a-uid", "groupselected": PARTICIPANT_GID},
    )
    assert r1.status_code == 200
    assert calls[-1]["shop_id"] == PARTICIPANT_GID


def test_by_folio_part_request_group_allows_subscribed_followers(env, monkeypatch):
    grouped = [
        {
            "_id": PR_ID_1,
            "creatorGroup": CUSTOMER_GID,
            "subscribedFollowers": [PARTICIPANT_GID],
            "part": {"tipoParteDescripcion": "P1"},
        },
        {
            "_id": PR_ID_2,
            "creatorGroup": FOREIGN_GID,
            "subscribedFollowers": [PARTICIPANT_GID],
            "part": {"tipoParteDescripcion": "P2"},
        },
    ]
    monkeypatch.setattr(folio_service.folioRepository, "find_by_folio_code", lambda code: None)
    monkeypatch.setattr(folio_service.folioRepository, "find_by_share_token", lambda code: None)
    monkeypatch.setattr(part_request_repository, "find_by_specific_order_uid", lambda code: grouped if code == "batch-f" else [])
    c = env["client"]
    assert c.get("/mostrador/by-folio/batch-f", headers={"x-test-uid": "part-a-uid"}).status_code == 200
    assert c.get("/mostrador/by-folio/batch-f", headers={"x-test-uid": "cust-group-uid"}).status_code == 403


@pytest.mark.parametrize("suffix", ["for-group", "whatsapp-thread"])
def test_get_for_group_and_whatsapp_thread_bad_folio_id_400(env, monkeypatch, suffix):
    monkeypatch.setattr(folio_service, "get_for_group", lambda fid, gid: {"_id": fid, "gid": gid})
    monkeypatch.setattr(whatsapp_thread_service, "get_whatsapp_thread", lambda fid, gid: {"_id": fid, "gid": gid})
    c = env["client"]

    assert c.get(f"/mostrador/bad-oid/{suffix}", headers={"groupselected": ORIGIN_GID}).status_code == 401
    assert c.get(
        f"/mostrador/bad-oid/{suffix}",
        headers={"x-test-uid": "origin-uid", "groupselected": ORIGIN_GID},
    ).status_code == 400
    assert c.get(
        f"/mostrador/{FOLIO_ID}/{suffix}",
        headers={"x-test-uid": "origin-uid", "groupselected": ORIGIN_GID},
    ).status_code == 200
