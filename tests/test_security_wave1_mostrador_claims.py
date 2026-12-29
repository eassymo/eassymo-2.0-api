"""Security Wave 1 Slice 1B tests: Mostrador redirect-info (C1) & account claims (C2)."""

import sys
from unittest.mock import MagicMock

# Stub database module before importing any app.* modules (offline sandbox).
sys.modules.setdefault("app.config.database", MagicMock())

import pytest
from fastapi import FastAPI

from app.dependencies import group_auth
from app.routers.MostradorFolioRouter import mostradorRouter
from app.services import MostradorFolioService as folio_service
from app.utils import firebase_admin
from tests.asgi_client import AsgiClient


FOLIO_ID = "507f1f77bcf86cd799439011"
ORIGIN_GID = "507f1f77bcf86cd799439012"
PARTICIPANT_GID = "507f1f77bcf86cd799439013"
CUSTOMER_GID = "507f1f77bcf86cd799439014"
FOREIGN_GID = "507f1f77bcf86cd799439015"
OWN_GID = "507f1f77bcf86cd799439016"
SHARE_TOKEN = "tok-secret-123"


def _make_client() -> AsgiClient:
    app = FastAPI()
    app.include_router(mostradorRouter)
    return AsgiClient(app)


def _mock_tokens(monkeypatch, mapping: dict[str, dict]):
    def fake_verify(token: str) -> dict:
        if token in mapping:
            return mapping[token]
        raise ValueError("Invalid token")

    monkeypatch.setattr(firebase_admin, "verify_firebase_token", fake_verify)


def _sample_folio(**overrides) -> dict:
    doc = {
        "_id": FOLIO_ID,
        "origin_group_id": ORIGIN_GID,
        "share_token": SHARE_TOKEN,
        "status": "shared",
        "folio_code": "ABC123",
        "customer_ready": True,
        "vehicle": {"year": 2020, "maker": "Nissan", "model": "Versa"},
        "pieces": [{"piece_id": "p1", "name": "Bumper"}],
        "participant_shops": [
            {"group_id": PARTICIPANT_GID, "eassymo": True},
        ],
        "customer": {
            "type": "eassymo",
            "name": "Cliente",
            "phone": "55 1234 5678",
            "user_uid": "cust-uid",
            "group_id": CUSTOMER_GID,
        },
    }
    doc.update(overrides)
    return doc


def _stub_claim_response(doc: dict, uid: str = "caller-uid", group_id: str = OWN_GID) -> dict:
    return {
        "folio": {
            "_id": str(doc["_id"]),
            "origin_group_id": doc.get("origin_group_id"),
            "share_token": doc.get("share_token"),
            "status": doc.get("status", "shared"),
            "folio_code": doc.get("folio_code"),
            "pieces": [],
            "customer": doc.get("customer") or {},
        },
        "group_id": group_id,
        "needs_group": False,
        "user": {"uid": uid},
        "notifications": [],
    }


# ---------------------------------------------------------------------------
# C1: GET /mostrador/public/redirect-info/{folio_id}
# ---------------------------------------------------------------------------


def test_redirect_info_malformed_folio_id_returns_400():
    client = _make_client()
    resp = client.get("/mostrador/public/redirect-info/not-a-valid-oid")
    assert resp.status_code == 400


def test_redirect_info_missing_folio_returns_404(monkeypatch):
    monkeypatch.setattr(folio_service.folioRepository, "find_by_id", lambda fid: None)
    client = _make_client()
    resp = client.get(f"/mostrador/public/redirect-info/{FOLIO_ID}")
    assert resp.status_code == 404


def test_redirect_info_invalid_bearer_returns_401(monkeypatch):
    _mock_tokens(monkeypatch, {})
    monkeypatch.setattr(folio_service.folioRepository, "find_by_id", lambda fid: _sample_folio())
    client = _make_client()
    resp = client.get(
        f"/mostrador/public/redirect-info/{FOLIO_ID}",
        headers={"Authorization": "Bearer bad-token"},
    )
    assert resp.status_code == 401


def test_redirect_info_unauthenticated_hides_token_and_never_mints(monkeypatch):
    edited = []
    doc = _sample_folio(share_token=None)
    monkeypatch.setattr(folio_service.folioRepository, "find_by_id", lambda fid: doc)
    monkeypatch.setattr(
        folio_service.folioRepository,
        "edit",
        lambda fid, data: edited.append((fid, data)) or {**doc, **data},
    )

    client = _make_client()
    resp = client.get(f"/mostrador/public/redirect-info/{FOLIO_ID}")
    assert resp.status_code == 200
    body = resp.json()["body"]
    assert body == {
        "origin_group_id": ORIGIN_GID,
        "share_token": None,
        "status": "shared",
        "folio_code": "ABC123",
    }
    assert edited == []


def test_redirect_info_unauthenticated_with_existing_token_still_returns_none(monkeypatch):
    edited = []
    monkeypatch.setattr(folio_service.folioRepository, "find_by_id", lambda fid: _sample_folio())
    monkeypatch.setattr(
        folio_service.folioRepository,
        "edit",
        lambda fid, data: edited.append((fid, data)),
    )

    client = _make_client()
    resp = client.get(f"/mostrador/public/redirect-info/{FOLIO_ID}")
    assert resp.status_code == 200
    assert resp.json()["body"]["share_token"] is None
    assert edited == []


def test_redirect_info_unrelated_authenticated_user_gets_none_without_mint(monkeypatch):
    _mock_tokens(monkeypatch, {"tok-stranger": {"uid": "stranger-uid", "phone_number": "+525500000000"}})
    monkeypatch.setattr(group_auth, "user_belongs_to_group", lambda uid, gid: False)
    edited = []
    doc = _sample_folio(share_token=None)
    monkeypatch.setattr(folio_service.folioRepository, "find_by_id", lambda fid: doc)
    monkeypatch.setattr(
        folio_service.folioRepository,
        "edit",
        lambda fid, data: edited.append((fid, data)) or {**doc, **data},
    )

    client = _make_client()
    resp = client.get(
        f"/mostrador/public/redirect-info/{FOLIO_ID}",
        headers={"Authorization": "Bearer tok-stranger"},
    )
    assert resp.status_code == 200
    assert resp.json()["body"]["share_token"] is None
    assert edited == []


@pytest.mark.parametrize(
    "case,claims,member_gids,shop_eassymo,customer_override,expect_token",
    [
        ("super_admin_no_ambient_bypass", {"uid": "sa", "super_admin": True}, set(), True, {}, False),
        ("origin_member", {"uid": "seller"}, {ORIGIN_GID}, True, {}, True),
        ("participant_eassymo", {"uid": "part"}, {PARTICIPANT_GID}, True, {}, False),
        ("participant_non_eassymo", {"uid": "part"}, {PARTICIPANT_GID}, False, {}, False),
        ("customer_uid", {"uid": "cust-uid"}, set(), True, {}, True),
        ("guest_customer_uid", {"uid": "cust-uid"}, set(), True, {"type": "guest"}, False),
        ("customer_group", {"uid": "buyer"}, {CUSTOMER_GID}, True, {}, True),
        ("phone_match_mx_e164", {"uid": "ph", "phone_number": "+525512345678"}, set(), True, {}, True),
        ("phone_match_mx_legacy_521", {"uid": "ph", "phone_number": "+5215512345678"}, set(), True, {}, True),
        ("phone_mismatch_country", {"uid": "ph", "phone_number": "+15512345678"}, set(), True, {}, False),
        ("phone_empty_no_match", {"uid": "ph", "phone_number": ""}, set(), True, {"phone": ""}, False),
    ],
)
def test_redirect_info_entitlement_matrix(
    monkeypatch, case, claims, member_gids, shop_eassymo, customer_override, expect_token
):
    _mock_tokens(monkeypatch, {"tok": claims})
    monkeypatch.setattr(
        group_auth,
        "user_belongs_to_group",
        lambda uid, gid: uid == claims["uid"] and gid in member_gids,
    )
    doc = _sample_folio(
        participant_shops=[{"group_id": PARTICIPANT_GID, "eassymo": shop_eassymo}],
        customer={
            "type": "eassymo",
            "name": "Cliente",
            "phone": "55 1234 5678",
            "user_uid": "cust-uid",
            "group_id": CUSTOMER_GID,
            **customer_override,
        },
    )
    monkeypatch.setattr(folio_service.folioRepository, "find_by_id", lambda fid: doc)

    client = _make_client()
    resp = client.get(
        f"/mostrador/public/redirect-info/{FOLIO_ID}",
        headers={"Authorization": "Bearer tok"},
    )
    assert resp.status_code == 200, case
    actual = resp.json()["body"]["share_token"]
    if expect_token:
        assert actual == SHARE_TOKEN, case
    else:
        assert actual is None, case


def test_redirect_info_entitled_origin_member_mints_missing_token(monkeypatch):
    _mock_tokens(monkeypatch, {"tok-origin": {"uid": "seller-uid"}})
    monkeypatch.setattr(group_auth, "user_belongs_to_group", lambda uid, gid: gid == ORIGIN_GID)
    doc = _sample_folio(share_token=None)
    edited = {}
    monkeypatch.setattr(folio_service.folioRepository, "find_by_id", lambda fid: doc)
    monkeypatch.setattr(
        folio_service.folioRepository,
        "edit",
        lambda fid, data: edited.update(data) or {**doc, **data},
    )

    client = _make_client()
    resp = client.get(
        f"/mostrador/public/redirect-info/{FOLIO_ID}",
        headers={"Authorization": "Bearer tok-origin"},
    )
    assert resp.status_code == 200
    token = resp.json()["body"]["share_token"]
    assert token
    assert edited["share_token"] == token


# ---------------------------------------------------------------------------
# C2: All 6 account-claim endpoints (public + private)
# ---------------------------------------------------------------------------


ALL_CLAIM_PATHS = [
    f"/mostrador/public/{SHARE_TOKEN}/claim-account",
    f"/mostrador/public/{SHARE_TOKEN}/create-taller-account",
    f"/mostrador/public/{SHARE_TOKEN}/finish-claim",
    f"/mostrador/{FOLIO_ID}/claim-account",
    f"/mostrador/{FOLIO_ID}/create-taller-account",
    f"/mostrador/{FOLIO_ID}/finish-claim",
]


def _wire_claim_mocks(monkeypatch, doc=None, member_gids=None):
    doc = doc or _sample_folio(customer={})
    member_gids = member_gids if member_gids is not None else {OWN_GID}
    calls = {"claim_account": [], "create_taller_account": [], "finish_claim": []}

    monkeypatch.setattr(folio_service.folioRepository, "find_by_id", lambda fid: doc)
    monkeypatch.setattr(folio_service.folioRepository, "find_by_share_token", lambda tok: doc)
    monkeypatch.setattr(folio_service, "folio_id_for_customer_change", lambda tok: str(doc["_id"]))
    monkeypatch.setattr(folio_service, "customer_view", lambda payload: payload)
    monkeypatch.setattr(
        group_auth,
        "user_belongs_to_group",
        lambda uid, gid: uid == "caller-uid" and gid in member_gids,
    )

    def fake_claim(folio_id, uid, name, phone, group_name):
        calls["claim_account"].append((folio_id, uid, name, phone, group_name))
        return _stub_claim_response(doc, uid=uid)

    def fake_taller(folio_id, uid, name, phone, group_name):
        calls["create_taller_account"].append((folio_id, uid, name, phone, group_name))
        return _stub_claim_response(doc, uid=uid)

    def fake_finish(folio_id, uid, group_id, account_kind):
        calls["finish_claim"].append((folio_id, uid, group_id, account_kind))
        return _stub_claim_response(doc, uid=uid, group_id=group_id)

    monkeypatch.setattr(folio_service, "claim_account", fake_claim)
    monkeypatch.setattr(folio_service, "create_taller_account", fake_taller)
    monkeypatch.setattr(folio_service, "finish_claim", fake_finish)
    return calls


@pytest.mark.parametrize("path", ALL_CLAIM_PATHS)
def test_claim_endpoints_require_bearer_token_401(monkeypatch, path):
    _mock_tokens(monkeypatch, {})
    calls = _wire_claim_mocks(monkeypatch)
    client = _make_client()

    resp_missing = client.post(path, json={"uid": "victim-uid", "group_id": OWN_GID})
    assert resp_missing.status_code == 401

    resp_invalid = client.post(
        path,
        json={"uid": "victim-uid", "group_id": OWN_GID},
        headers={"Authorization": "Bearer expired-token"},
    )
    assert resp_invalid.status_code == 401
    assert all(len(v) == 0 for v in calls.values())


@pytest.mark.parametrize("path", ALL_CLAIM_PATHS)
def test_claim_endpoints_reject_mismatched_body_uid_403(monkeypatch, path):
    _mock_tokens(monkeypatch, {"tok-attacker": {"uid": "attacker-uid"}})
    calls = _wire_claim_mocks(monkeypatch)
    client = _make_client()

    resp = client.post(
        path,
        json={"uid": "victim-uid", "group_id": OWN_GID},
        headers={"Authorization": "Bearer tok-attacker"},
    )
    assert resp.status_code == 403
    assert "Token uid must match claimed uid" in resp.text
    assert all(len(v) == 0 for v in calls.values())


@pytest.mark.parametrize("path", ALL_CLAIM_PATHS)
def test_claim_endpoints_happy_path_passes_caller_uid(monkeypatch, path):
    _mock_tokens(monkeypatch, {"tok-caller": {"uid": "caller-uid"}})
    calls = _wire_claim_mocks(monkeypatch, member_gids={OWN_GID, ORIGIN_GID})
    client = _make_client()

    resp = client.post(
        path,
        json={"group_id": OWN_GID, "name": "Taller", "phone": "5512345678", "account_kind": "buyer"},
        headers={"Authorization": "Bearer tok-caller"},
    )
    assert resp.status_code == 200
    assert sum(len(v) for v in calls.values()) == 1
    for entries in calls.values():
        if entries:
            assert entries[0][1] == "caller-uid"


@pytest.mark.parametrize(
    "suffix,extra_body",
    [
        ("claim-account", {}),
        ("create-taller-account", {}),
        ("finish-claim", {"group_id": OWN_GID, "account_kind": "buyer"}),
        ("finish-claim", {"group_id": OWN_GID, "account_kind": "taller"}),
        ("finish-claim", {"group_id": OWN_GID, "account_kind": "seller"}),
    ],
)
def test_private_claim_endpoints_reject_unrelated_caller_403_unclaimed_and_claimed(
    monkeypatch, suffix, extra_body
):
    _mock_tokens(monkeypatch, {"tok-caller": {"uid": "caller-uid", "phone_number": "+525500000000"}})
    client = _make_client()

    scenarios = [
        ("unclaimed", _sample_folio(customer={})),
        (
            "claimed_by_other",
            _sample_folio(customer={"type": "eassymo", "user_uid": "other-uid", "group_id": FOREIGN_GID}),
        ),
        (
            "linked_part_requests",
            _sample_folio(customer={}, part_request_ids=["pr-1"]),
        ),
        (
            "guest_uid_match_only",
            _sample_folio(customer={"type": "guest", "user_uid": "caller-uid", "group_id": None}),
        ),
    ]
    for label, doc in scenarios:
        calls = _wire_claim_mocks(monkeypatch, doc=doc, member_gids={OWN_GID})
        resp = client.post(
            f"/mostrador/{FOLIO_ID}/{suffix}",
            json=extra_body,
            headers={"Authorization": "Bearer tok-caller"},
        )
        assert resp.status_code == 403, f"{suffix} {extra_body} {label}: {resp.text}"
        assert "No tienes acceso a este folio." in resp.text
        assert all(len(v) == 0 for v in calls.values()), label


@pytest.mark.parametrize(
    "path",
    [
        f"/mostrador/public/{SHARE_TOKEN}/finish-claim",
        f"/mostrador/{FOLIO_ID}/finish-claim",
    ],
)
def test_finish_claim_validates_group_id_and_membership(monkeypatch, path):
    _mock_tokens(monkeypatch, {"tok-caller": {"uid": "caller-uid"}})
    calls = _wire_claim_mocks(monkeypatch, member_gids={OWN_GID, ORIGIN_GID})
    client = _make_client()

    resp_missing = client.post(
        path,
        json={"uid": "caller-uid"},
        headers={"Authorization": "Bearer tok-caller"},
    )
    assert resp_missing.status_code == 400

    resp_bad = client.post(
        path,
        json={"uid": "caller-uid", "group_id": "not-an-oid"},
        headers={"Authorization": "Bearer tok-caller"},
    )
    assert resp_bad.status_code == 400

    resp_foreign = client.post(
        path,
        json={"uid": "caller-uid", "group_id": FOREIGN_GID},
        headers={"Authorization": "Bearer tok-caller"},
    )
    assert resp_foreign.status_code == 403
    assert calls["finish_claim"] == []

    resp_ok = client.post(
        path,
        json={"uid": "caller-uid", "group_id": OWN_GID, "account_kind": "buyer"},
        headers={"Authorization": "Bearer tok-caller"},
    )
    assert resp_ok.status_code == 200
    assert calls["finish_claim"] == [(FOLIO_ID, "caller-uid", OWN_GID, "buyer")]


@pytest.mark.parametrize("suffix", ["claim-account", "create-taller-account", "finish-claim"])
def test_private_claim_validates_folio_id_and_409_conflict(monkeypatch, suffix):
    _mock_tokens(monkeypatch, {"tok-caller": {"uid": "caller-uid", "phone_number": "+525512345678"}})
    client = _make_client()
    extra_body = {"group_id": OWN_GID, "account_kind": "buyer"} if suffix == "finish-claim" else {}

    # 400 on malformed folio_id
    resp_400 = client.post(
        f"/mostrador/bad-oid/{suffix}",
        json=extra_body,
        headers={"Authorization": "Bearer tok-caller"},
    )
    assert resp_400.status_code == 400

    # 404 on missing folio
    monkeypatch.setattr(folio_service.folioRepository, "find_by_id", lambda fid: None)
    monkeypatch.setattr(
        group_auth,
        "user_belongs_to_group",
        lambda uid, gid: uid == "caller-uid" and gid == OWN_GID,
    )
    resp_404 = client.post(
        f"/mostrador/{FOLIO_ID}/{suffix}",
        json=extra_body,
        headers={"Authorization": "Bearer tok-caller"},
    )
    assert resp_404.status_code == 404

    # 409 when already claimed by another user_uid (caller entitled via verified phone)
    claimed_by_uid = _sample_folio(
        customer={"type": "eassymo", "phone": "55 1234 5678", "user_uid": "other-uid", "group_id": None}
    )
    calls = _wire_claim_mocks(monkeypatch, doc=claimed_by_uid, member_gids={OWN_GID})
    resp_409_uid = client.post(
        f"/mostrador/{FOLIO_ID}/{suffix}",
        json=extra_body,
        headers={"Authorization": "Bearer tok-caller"},
    )
    assert resp_409_uid.status_code == 409
    assert "Este folio ya fue reclamado." in resp_409_uid.text
    assert all(len(v) == 0 for v in calls.values())

    # 409 when already claimed by another group_id (caller entitled via verified phone)
    claimed_by_gid = _sample_folio(
        customer={"type": "eassymo", "phone": "55 1234 5678", "user_uid": None, "group_id": FOREIGN_GID}
    )
    calls2 = _wire_claim_mocks(monkeypatch, doc=claimed_by_gid, member_gids={OWN_GID})
    resp_409_gid = client.post(
        f"/mostrador/{FOLIO_ID}/{suffix}",
        json=extra_body,
        headers={"Authorization": "Bearer tok-caller"},
    )
    assert resp_409_gid.status_code == 409
    assert "Este folio ya fue reclamado." in resp_409_gid.text
    assert all(len(v) == 0 for v in calls2.values())

    # 409 when linked to non-empty part_request_ids (caller entitled via verified phone)
    claimed_by_prs = _sample_folio(
        customer={"type": "guest", "phone": "55 1234 5678", "group_id": None},
        part_request_ids=["pr-123"],
    )
    calls_pr = _wire_claim_mocks(monkeypatch, doc=claimed_by_prs, member_gids={OWN_GID})
    resp_409_pr = client.post(
        f"/mostrador/{FOLIO_ID}/{suffix}",
        json=extra_body,
        headers={"Authorization": "Bearer tok-caller"},
    )
    assert resp_409_pr.status_code == 409
    assert "Este folio ya fue reclamado." in resp_409_pr.text
    assert all(len(v) == 0 for v in calls_pr.values())

    # 200 when caller IS entitled via matching verified phone on unclaimed folio
    unclaimed_with_phone = _sample_folio(customer={"type": "guest", "phone": "55 1234 5678"})
    calls_phone = _wire_claim_mocks(monkeypatch, doc=unclaimed_with_phone, member_gids={OWN_GID})
    resp_phone = client.post(
        f"/mostrador/{FOLIO_ID}/{suffix}",
        json=extra_body,
        headers={"Authorization": "Bearer tok-caller"},
    )
    assert resp_phone.status_code == 200
    assert sum(len(v) for v in calls_phone.values()) == 1

    # 200 when caller IS the existing non-guest customer.user_uid
    claimed_by_self = _sample_folio(customer={"type": "eassymo", "user_uid": "caller-uid", "group_id": FOREIGN_GID})
    calls3 = _wire_claim_mocks(monkeypatch, doc=claimed_by_self, member_gids={OWN_GID})
    resp_self = client.post(
        f"/mostrador/{FOLIO_ID}/{suffix}",
        json=extra_body,
        headers={"Authorization": "Bearer tok-caller"},
    )
    assert resp_self.status_code == 200
    assert sum(len(v) for v in calls3.values()) == 1

    # 200 when caller belongs to customer.group_id
    claimed_by_member_gid = _sample_folio(customer={"type": "eassymo", "user_uid": "other-uid", "group_id": CUSTOMER_GID})
    calls4 = _wire_claim_mocks(monkeypatch, doc=claimed_by_member_gid, member_gids={CUSTOMER_GID})
    resp_cust_gid = client.post(
        f"/mostrador/{FOLIO_ID}/{suffix}",
        json={**extra_body, **({"group_id": CUSTOMER_GID} if suffix == "finish-claim" else {})},
        headers={"Authorization": "Bearer tok-caller"},
    )
    assert resp_cust_gid.status_code == 200
    assert sum(len(v) for v in calls4.values()) == 1

    # 200 when caller belongs to origin_group_id
    claimed_by_other_origin = _sample_folio(customer={"type": "eassymo", "user_uid": "other-uid", "group_id": FOREIGN_GID})
    calls5 = _wire_claim_mocks(monkeypatch, doc=claimed_by_other_origin, member_gids={OWN_GID, ORIGIN_GID})
    resp_origin = client.post(
        f"/mostrador/{FOLIO_ID}/{suffix}",
        json=extra_body,
        headers={"Authorization": "Bearer tok-caller"},
    )
    assert resp_origin.status_code == 200
    assert sum(len(v) for v in calls5.values()) == 1


@pytest.mark.parametrize("account_kind", ["buyer", "taller", "seller"])
def test_real_service_finish_claim_blocks_unrelated_and_claimed_for_every_account_kind(
    monkeypatch, account_kind
):
    """Exercise the real MostradorFolioService.finish_claim with stubbed repos."""
    _mock_tokens(monkeypatch, {"tok-caller": {"uid": "caller-uid"}})
    monkeypatch.setattr(group_auth, "user_belongs_to_group", lambda uid, gid: gid == OWN_GID)

    side_effects = {"hydrated": 0, "migrated": 0}
    monkeypatch.setattr(
        folio_service,
        "_hydrate",
        lambda d: (side_effects.__setitem__("hydrated", side_effects["hydrated"] + 1), {**d, "_id": str(d["_id"])})[1],
    )
    monkeypatch.setattr(
        folio_service,
        "_migrate_guest_notifications",
        lambda fid, uid, gid: (side_effects.__setitem__("migrated", side_effects["migrated"] + 1), [])[1],
    )
    monkeypatch.setattr(folio_service, "_claim_user", lambda uid: {"uid": uid})
    monkeypatch.setattr(folio_service, "_dispatch_notifications", lambda payload: payload)

    from app.repositories import UserRepository as user_repo

    monkeypatch.setattr(
        user_repo,
        "find_one",
        lambda q: {"uid": "caller-uid", "name": "Owner", "phone": "5512345678"},
    )

    client = _make_client()

    # 1. Unrelated caller on unclaimed folio -> 403, zero hydrate/migration
    unclaimed_doc = _sample_folio(customer={})
    monkeypatch.setattr(folio_service.folioRepository, "find_by_id", lambda fid: unclaimed_doc)
    resp_unrel = client.post(
        f"/mostrador/{FOLIO_ID}/finish-claim",
        json={"uid": "caller-uid", "group_id": OWN_GID, "account_kind": account_kind},
        headers={"Authorization": "Bearer tok-caller"},
    )
    assert resp_unrel.status_code == 403
    assert side_effects == {"hydrated": 0, "migrated": 0}

    # 2. Direct real service call on claimed folio / non-empty part_request_ids -> 409 for EVERY account_kind
    for claimed_doc in (
        _sample_folio(customer={"type": "eassymo", "user_uid": "other-uid", "group_id": FOREIGN_GID}),
        _sample_folio(customer={}, part_request_ids=["pr-999"]),
    ):
        monkeypatch.setattr(folio_service.folioRepository, "find_by_id", lambda fid, d=claimed_doc: d)
        with pytest.raises(folio_service.HTTPException) as exc:
            folio_service.finish_claim(FOLIO_ID, "caller-uid", OWN_GID, account_kind)
        assert exc.value.status_code == 409
        assert side_effects == {"hydrated": 0, "migrated": 0}

    # 3. Entitled caller (origin_group_id member) on unclaimed folio -> 200
    monkeypatch.setattr(
        group_auth, "user_belongs_to_group", lambda uid, gid: gid in {OWN_GID, ORIGIN_GID}
    )
    monkeypatch.setattr(folio_service.folioRepository, "find_by_id", lambda fid: unclaimed_doc)
    if account_kind == "buyer":
        monkeypatch.setattr(
            folio_service,
            "_link_folio_to_customer",
            lambda fid, doc, uid, name, phone, gid: {
                "folio": {"_id": fid},
                "group_id": gid,
                "needs_group": False,
                "user": {"uid": uid},
                "notifications": [],
            },
        )
    resp_ok = client.post(
        f"/mostrador/{FOLIO_ID}/finish-claim",
        json={"uid": "caller-uid", "group_id": OWN_GID, "account_kind": account_kind},
        headers={"Authorization": "Bearer tok-caller"},
    )
    assert resp_ok.status_code == 200
    data = resp_ok.json()["body"]
    assert data["group_id"] == OWN_GID
    assert data["user"] == {"uid": "caller-uid"}
