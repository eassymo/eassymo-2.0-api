"""Security Wave 1 Slice 1A tests: dead trapdoors, user ownership/search, group ownership/validation."""

import sys
from unittest.mock import MagicMock

import pytest
from bson import ObjectId
from fastapi import FastAPI

sys.modules.setdefault("app.config.database", MagicMock())

from app.routers import GroupRouter, PushRouter, UserRouter, WhatsappRouter
from app.services import GroupService, UserService
from tests.asgi_client import AsgiClient


def _build_app(state_user: dict | None = None) -> FastAPI:
    app = FastAPI()

    @app.middleware("http")
    async def _inject_user(request, call_next):
        if state_user is not None:
            request.state.user = state_user
        return await call_next(request)

    app.include_router(GroupRouter.groupRouter)
    app.include_router(UserRouter.userRouter)
    app.include_router(WhatsappRouter.whatsAppRouter)
    app.include_router(PushRouter.pushRouter)
    return app


def _make_group_doc(group_id: str, owner: str, users: list[str] | None = None) -> dict:
    return {
        "_id": ObjectId(group_id),
        "name": "Refaccionaria Norte",
        "type": 1,
        "state": "CDMX",
        "city": "CDMX",
        "group_store_type": 1,
        "owner": owner,
        "users": users if users is not None else [owner],
    }


def _make_user_doc(
    uid: str,
    oid: str | None = None,
    *,
    name: str = "Ana Perez",
    email: str = "ana@example.com",
    phone: str = "+525512345678",
    groups: list | None = None,
    roles: list | None = None,
    super_admin: bool | None = None,
) -> dict:
    doc: dict = {
        "_id": ObjectId(oid or str(ObjectId())),
        "uid": uid,
        "name": name,
        "email": email,
        "phone": phone,
        "phoneExtention": "+52",
        "groups": groups if groups is not None else [],
        "roles": roles if roles is not None else ["212"],
    }
    if super_admin is not None:
        doc["super_admin"] = super_admin
    return doc


# ---------------------------------------------------------------------------
# 1. Dead trapdoor routes removed
# ---------------------------------------------------------------------------

def test_dead_trapdoor_routes_are_removed():
    client = AsgiClient(_build_app({"uid": "attacker"}))

    r1 = client.post("/group/add-employee-to-group", json={"group_id": str(ObjectId()), "employee_uid": "attacker"})
    assert r1.status_code in (404, 405), r1.text

    r2 = client.post("/whatsAppMessage/send_template", json={"to": "+52111", "template_name": "x"})
    assert r2.status_code in (404, 405), r2.text

    r3 = client.post("/push/dispatch", json={"userId": "victim", "title": "x", "body": "y"})
    assert r3.status_code in (404, 405), r3.text


# ---------------------------------------------------------------------------
# 2. User GET / PUT ownership & privilege-escalation prevention
# ---------------------------------------------------------------------------

def test_get_user_by_uid_blocks_other_user_and_allows_self_and_super_admin(monkeypatch):
    victim = _make_user_doc("victim-uid")
    monkeypatch.setattr(UserService.userRepository, "find_by_uid", lambda uid: [dict(victim)] if uid == "victim-uid" else [])

    # Unauthenticated -> 401
    assert AsgiClient(_build_app(None)).get("/users/victim-uid").status_code == 401

    # Attacker -> 403
    attacker_resp = AsgiClient(_build_app({"uid": "attacker-uid"})).get("/users/victim-uid")
    assert attacker_resp.status_code == 403

    # Self -> 200
    self_resp = AsgiClient(_build_app({"uid": "victim-uid"})).get("/users/victim-uid")
    assert self_resp.status_code == 200

    # Super admin -> 200
    admin_resp = AsgiClient(_build_app({"uid": "admin-uid", "super_admin": True})).get("/users/victim-uid")
    assert admin_resp.status_code == 200


def test_put_user_blocks_other_user_and_preserves_groups_roles_and_strips_super_admin(monkeypatch):
    own_gid = str(ObjectId())
    foreign_gid = str(ObjectId())
    stored = _make_user_doc("me-uid", groups=[own_gid], roles=["212"], super_admin=True)
    saved_docs: list[dict] = []

    monkeypatch.setattr(UserService.userRepository, "find_by_uid", lambda uid: [dict(stored)] if uid == "me-uid" else [])

    def fake_update(uid, doc):
        saved_docs.append(dict(doc))
        return doc

    monkeypatch.setattr(UserService.userRepository, "update_user", fake_update)

    payload = {
        "uid": "me-uid",
        "name": "Nuevo Nombre",
        "email": "me@example.com",
        "phone": "+525500001111",
        "groups": [foreign_gid],
        "roles": ["322"],
        "super_admin": True,
    }

    # Unauthenticated -> 401
    assert AsgiClient(_build_app(None)).request("PUT", "/users/me-uid", json=payload).status_code == 401

    # Attacker -> 403 and no write
    resp_attacker = AsgiClient(_build_app({"uid": "attacker-uid"})).request("PUT", "/users/me-uid", json=payload)
    assert resp_attacker.status_code == 403
    assert saved_docs == []

    # Self (non-super-admin) -> 200, name updated, allowlisted fields only (never groups/_id/roles/super_admin)
    resp_self = AsgiClient(_build_app({"uid": "me-uid", "super_admin": False})).request("PUT", "/users/me-uid", json=payload)
    assert resp_self.status_code == 200, resp_self.text
    assert len(saved_docs) == 1
    assert saved_docs[0]["name"] == "Nuevo Nombre"
    assert "groups" not in saved_docs[0]
    assert "_id" not in saved_docs[0]
    assert "roles" not in saved_docs[0]
    assert "super_admin" not in saved_docs[0]

    # Super admin caller CAN update roles, still never writes groups/_id/super_admin
    resp_admin = AsgiClient(_build_app({"uid": "admin-uid", "super_admin": True})).request("PUT", "/users/me-uid", json=payload)
    assert resp_admin.status_code == 200, resp_admin.text
    assert saved_docs[1]["roles"] == ["322"]
    assert "groups" not in saved_docs[1]
    assert "_id" not in saved_docs[1]
    assert "super_admin" not in saved_docs[1]


def test_put_user_never_writes_lookup_expanded_groups_and_returns_hydrated_groups(monkeypatch):
    own_gid = str(ObjectId())
    expanded_groups = [{"_id": ObjectId(own_gid), "name": "Store A"}]
    stored = _make_user_doc("me-uid", groups=expanded_groups, roles=["212"], super_admin=True)
    saved_docs: list[dict] = []
    find_calls = 0

    def fake_find_by_uid(uid):
        nonlocal find_calls
        find_calls += 1
        if uid != "me-uid":
            return []
        return [{**stored, "name": "Nuevo Nombre" if find_calls > 1 else stored["name"]}]

    monkeypatch.setattr(UserService.userRepository, "find_by_uid", fake_find_by_uid)
    monkeypatch.setattr(
        UserService.userRepository,
        "update_user",
        lambda uid, doc: saved_docs.append(dict(doc)) or doc,
    )

    payload = {
        "uid": "me-uid",
        "name": "Nuevo Nombre",
        "email": "me@example.com",
        "phone": "+525500001111",
        "roles": ["322"],
        "super_admin": False,
    }
    resp = AsgiClient(_build_app({"uid": "me-uid", "super_admin": False})).request(
        "PUT", "/users/me-uid", json=payload
    )
    assert resp.status_code == 200, resp.text
    assert len(saved_docs) == 1
    assert saved_docs[0]["name"] == "Nuevo Nombre"
    assert "groups" not in saved_docs[0]
    assert "_id" not in saved_docs[0]
    assert "super_admin" not in saved_docs[0]
    assert "roles" not in saved_docs[0]
    assert find_calls >= 2
    assert resp.json()["body"]["groups"] == [{"_id": {"$oid": own_gid}, "name": "Store A"}]


# ---------------------------------------------------------------------------
# 3. GET /users search authorization, min length, cap, and phone redaction
# ---------------------------------------------------------------------------

def test_get_users_requires_super_admin_or_group_owner_with_min_query_and_redacts_phone(monkeypatch):
    sample_gid = str(ObjectId())
    many_users = [
        {
            **_make_user_doc(
                f"u-{i}",
                name=f"Carlos {i}",
                email=f"c{i}@example.com",
                phone=f"+52550000{i:04d}",
                groups=[sample_gid],
            ),
            "location": {"type": "Point", "coordinates": [-99.1332, 19.4326]},
        }
        for i in range(25)
    ]

    def fake_group_find(filters, projection=None):
        if filters.get("owner") == "owner-uid":
            return [{"_id": ObjectId()}]
        return []

    monkeypatch.setattr(UserRouter.groupRepository, "find", fake_group_find)
    monkeypatch.setattr(UserService.userRepository, "find", lambda filters, limit=30: many_users[:limit])

    # Unauthenticated -> 401
    assert AsgiClient(_build_app(None)).get("/users?search_argument=car").status_code == 401

    # Non-owner -> 403 (with or without search_argument)
    non_owner_client = AsgiClient(_build_app({"uid": "non-owner-uid"}))
    assert non_owner_client.get("/users").status_code == 403
    assert non_owner_client.get("/users?search_argument=car").status_code == 403

    # Owner with missing or < 3 char search_argument -> 400
    owner_client = AsgiClient(_build_app({"uid": "owner-uid"}))
    assert owner_client.get("/users").status_code == 400
    assert owner_client.get("/users?search_argument=ab").status_code == 400
    assert owner_client.get("/users?search_argument=%20%20%20").status_code == 400

    # Owner with >= 3 char search_argument -> 200, capped at 20, phone/location/groups redacted
    resp = owner_client.get("/users?search_argument=car")
    assert resp.status_code == 200, resp.text
    body = resp.json()["body"]
    assert len(body) == 20
    assert all("phone" not in item for item in body)
    assert all("phoneExtention" not in item for item in body)
    assert all("location" not in item for item in body)
    assert all("groups" not in item for item in body)

    # Super admin gets unredacted phone and does not require ownership
    admin_resp = AsgiClient(_build_app({"uid": "admin-uid", "super_admin": True})).get("/users?search_argument=car")
    assert admin_resp.status_code == 200
    admin_body = admin_resp.json()["body"]
    assert len(admin_body) == 20
    assert admin_body[0]["phone"] == "+525500000000"


# ---------------------------------------------------------------------------
# 4. Group creation, employee listing, and group-ids validation
# ---------------------------------------------------------------------------

def test_create_group_blocks_creating_for_another_user_or_owner(monkeypatch):
    calls = []

    def fake_create_group(payload, census_reference, user_id, mysql_db):
        calls.append({"user_id": user_id, "owner": payload.owner})
        return {"message": "ok", "body": {"_id": str(ObjectId()), "owner": user_id}}

    monkeypatch.setattr(GroupRouter.groupService, "create_group", fake_create_group)
    app = _build_app({"uid": "attacker-uid"})
    app.dependency_overrides[GroupRouter.get_mysql_db] = lambda: None
    client = AsgiClient(app)

    base_payload = {
        "name": "Mi Tienda",
        "type": 1,
        "state": "CDMX",
        "city": "CDMX",
        "group_store_type": 1,
    }

    # Unauthenticated -> 401
    unauth_app = _build_app(None)
    unauth_app.dependency_overrides[GroupRouter.get_mysql_db] = lambda: None
    assert AsgiClient(unauth_app).post("/group", json=base_payload).status_code == 401

    # Foreign user_id query param -> 403
    assert client.post("/group?user_id=victim-uid", json=base_payload).status_code == 403
    assert calls == []

    # Foreign payload.owner -> 403
    assert client.post("/group", json={**base_payload, "owner": "victim-uid"}).status_code == 403
    assert calls == []

    # Omitted user_id defaults to caller_uid -> 201
    ok_resp = client.post("/group", json=base_payload)
    assert ok_resp.status_code == 201, ok_resp.text
    assert calls == [{"user_id": "attacker-uid", "owner": None}]

    # Super admin can specify user_id -> 201
    admin_app = _build_app({"uid": "admin-uid", "super_admin": True})
    admin_app.dependency_overrides[GroupRouter.get_mysql_db] = lambda: None
    admin_resp = AsgiClient(admin_app).post("/group?user_id=victim-uid", json={**base_payload, "owner": "victim-uid"})
    assert admin_resp.status_code == 201, admin_resp.text
    assert calls[-1] == {"user_id": "victim-uid", "owner": "victim-uid"}


def test_list_employees_from_group_enforces_membership_and_objectid(monkeypatch):
    gid = str(ObjectId())
    group_doc = _make_group_doc(gid, owner="member-uid", users=["member-uid"])
    emp = _make_user_doc("member-uid", groups=[])
    monkeypatch.setattr(GroupService.groupRepository, "find_by_id", lambda g: dict(group_doc) if g == gid else None)
    monkeypatch.setattr(GroupService.userRepository, "find_by_uid", lambda uid: [dict(emp)] if uid == "member-uid" else [])
    monkeypatch.setattr(
        "app.dependencies.group_auth.user_belongs_to_group",
        lambda uid, g: uid == "member-uid" and g == gid,
    )

    # Unauthenticated -> 401
    assert AsgiClient(_build_app(None)).get(f"/group/list-employees-from-group/{gid}").status_code == 401

    # Malformed ObjectId -> 400
    assert AsgiClient(_build_app({"uid": "member-uid"})).get("/group/list-employees-from-group/not-an-oid").status_code == 400

    # Foreign user -> 403
    assert AsgiClient(_build_app({"uid": "outsider-uid"})).get(f"/group/list-employees-from-group/{gid}").status_code == 403

    # Member -> 200
    ok_resp = AsgiClient(_build_app({"uid": "member-uid"})).get(f"/group/list-employees-from-group/{gid}")
    assert ok_resp.status_code == 200, ok_resp.text
    assert len(ok_resp.json()["body"]) == 1

    # Super admin -> 200
    admin_resp = AsgiClient(_build_app({"uid": "admin-uid", "super_admin": True})).get(f"/group/list-employees-from-group/{gid}")
    assert admin_resp.status_code == 200


def test_users_from_group_ids_validates_size_and_objectids(monkeypatch):
    valid_gid = str(ObjectId())
    monkeypatch.setattr(GroupRouter.groupService, "find_users_by_groups_ids", lambda ids: ["u1"])
    monkeypatch.setattr(GroupRouter.groupService, "find_users_by_groups_ids_v2", lambda ids: [{"_id": valid_gid, "users": ["u1"]}])
    unauth_client = AsgiClient(_build_app(None))
    assert unauth_client.post("/group/users-from-group-ids", json=[valid_gid]).status_code == 401
    assert unauth_client.post("/group/users-from-group-ids-v2", json={"group_ids": [valid_gid]}).status_code == 401

    client = AsgiClient(_build_app({"uid": "chat-user"}))

    # v1: invalid ObjectId -> 400, >100 items -> 400, valid -> 200
    assert client.post("/group/users-from-group-ids", json=["bad-id"]).status_code == 400
    assert client.post("/group/users-from-group-ids", json=[str(ObjectId()) for _ in range(101)]).status_code == 400
    assert client.post("/group/users-from-group-ids", json=[valid_gid]).status_code == 200

    # v2: invalid ObjectId -> 400, >100 items -> 400, missing key -> 400, valid -> 200
    assert client.post("/group/users-from-group-ids-v2", json={}).status_code == 400
    assert client.post("/group/users-from-group-ids-v2", json={"group_ids": ["bad-id"]}).status_code == 400
    assert client.post("/group/users-from-group-ids-v2", json={"group_ids": [str(ObjectId()) for _ in range(101)]}).status_code == 400
    assert client.post("/group/users-from-group-ids-v2", json={"group_ids": [valid_gid]}).status_code == 200


def test_find_users_by_groups_ids_skips_missing_valid_objectid(monkeypatch):
    missing_gid = str(ObjectId())
    existing_gid = str(ObjectId())
    monkeypatch.setattr(
        GroupService.groupRepository,
        "find_users_by_group_id",
        lambda gid: {"users": ["u1", "u2"]} if gid == existing_gid else None,
    )
    client = AsgiClient(_build_app({"uid": "chat-user"}))
    resp = client.post("/group/users-from-group-ids", json=[missing_gid, existing_gid])
    assert resp.status_code == 200, resp.text
    assert set(resp.json()["body"]) == {"u1", "u2"}


# ---------------------------------------------------------------------------
# 5. transfer_ownership: caller check, uid & _id lookup, exact status codes
# ---------------------------------------------------------------------------

def test_transfer_ownership_checks_caller_and_resolves_uid_or_objectid(monkeypatch):
    gid = str(ObjectId())
    target_oid = str(ObjectId())
    group_doc = _make_group_doc(gid, owner="owner-uid", users=["owner-uid"])
    target_doc = _make_user_doc("target-uid", oid=target_oid, groups=[])
    edited_calls: list[dict] = []
    added_user_groups: list[tuple[str, str]] = []

    monkeypatch.setattr(GroupService.groupRepository, "find_by_id", lambda g: dict(group_doc) if g == gid else None)

    def fake_user_find_one(query):
        if query == {"uid": "target-uid"}:
            return dict(target_doc)
        if query == {"_id": ObjectId(target_oid)}:
            return dict(target_doc)
        return None

    monkeypatch.setattr(GroupService.userRepository, "find_one", fake_user_find_one)

    def fake_edit_group(g, payload):
        edited_calls.append(dict(payload))
        return {**group_doc, **payload}

    monkeypatch.setattr(GroupService.groupRepository, "edit_group", fake_edit_group)
    monkeypatch.setattr(GroupService.userRepository, "add_user_group", lambda uid, g: added_user_groups.append((uid, g)))

    # Unauthenticated -> 401
    assert AsgiClient(_build_app(None)).post(
        "/group/transfer-ownership", json={"group_id": gid, "new_owner": "target-uid"}
    ).status_code == 401

    # Malformed group_id -> 400
    assert AsgiClient(_build_app({"uid": "owner-uid"})).post(
        "/group/transfer-ownership", json={"group_id": "bad", "new_owner": "target-uid"}
    ).status_code == 400

    # Missing group -> 404
    missing_gid = str(ObjectId())
    assert AsgiClient(_build_app({"uid": "owner-uid"})).post(
        "/group/transfer-ownership", json={"group_id": missing_gid, "new_owner": "target-uid"}
    ).status_code == 404

    # Non-owner -> 403 (status preserved, not rewritten to 400!)
    non_owner_resp = AsgiClient(_build_app({"uid": "attacker-uid"})).post(
        "/group/transfer-ownership", json={"group_id": gid, "new_owner": "target-uid"}
    )
    assert non_owner_resp.status_code == 403, non_owner_resp.text
    assert edited_calls == []

    # Missing target user -> 404
    assert AsgiClient(_build_app({"uid": "owner-uid"})).post(
        "/group/transfer-ownership", json={"group_id": gid, "new_owner": "nobody-uid"}
    ).status_code == 404

    # Owner passing target.uid -> 200 and writes target.uid
    ok_uid = AsgiClient(_build_app({"uid": "owner-uid"})).post(
        "/group/transfer-ownership", json={"group_id": gid, "new_owner": "target-uid"}
    )
    assert ok_uid.status_code == 200, ok_uid.text
    assert edited_calls[-1]["owner"] == "target-uid"
    assert "target-uid" in edited_calls[-1]["users"]
    assert added_user_groups[-1] == ("target-uid", gid)

    # Owner passing str(target._id) (as transfer-store-overlay.tsx does!) -> 200 and writes canonical target.uid
    ok_oid = AsgiClient(_build_app({"uid": "owner-uid"})).post(
        "/group/transfer-ownership", json={"group_id": gid, "new_owner": target_oid}
    )
    assert ok_oid.status_code == 200, ok_oid.text
    assert edited_calls[-1]["owner"] == "target-uid"
    assert "target-uid" in edited_calls[-1]["users"]
    assert target_oid not in edited_calls[-1]["users"]
    assert added_user_groups[-1] == ("target-uid", gid)


def test_transfer_ownership_handles_legacy_target_user_and_missing_edited_group(monkeypatch):
    gid = str(ObjectId())
    target_oid = str(ObjectId())
    group_doc = _make_group_doc(gid, owner="owner-uid", users=["owner-uid"])
    # Legacy user doc that fails UserSchema validation (empty email + 14-char +521 phone)
    legacy_target = {
        "_id": ObjectId(target_oid),
        "uid": "legacy-uid",
        "name": "Legacy Owner",
        "email": "",
        "phone": "+5215512345678",
        "groups": [],
    }
    edited_calls: list[dict] = []
    added_user_groups: list[tuple[str, str]] = []

    monkeypatch.setattr(GroupService.groupRepository, "find_by_id", lambda g: dict(group_doc) if g == gid else None)
    monkeypatch.setattr(
        GroupService.userRepository,
        "find_one",
        lambda q: dict(legacy_target) if q in ({"uid": "legacy-uid"}, {"_id": ObjectId(target_oid)}) else None,
    )
    monkeypatch.setattr(
        GroupService.groupRepository,
        "edit_group",
        lambda g, payload: edited_calls.append(dict(payload)) or {**group_doc, **payload},
    )
    monkeypatch.setattr(
        GroupService.userRepository,
        "add_user_group",
        lambda uid, g: added_user_groups.append((uid, g)),
    )

    resp_ok = AsgiClient(_build_app({"uid": "owner-uid"})).post(
        "/group/transfer-ownership", json={"group_id": gid, "new_owner": target_oid}
    )
    assert resp_ok.status_code == 200, resp_ok.text
    assert edited_calls[-1]["owner"] == "legacy-uid"
    assert added_user_groups[-1] == ("legacy-uid", gid)

    # Guard when edit_group returns None -> 404
    monkeypatch.setattr(GroupService.groupRepository, "edit_group", lambda g, payload: None)
    resp_404 = AsgiClient(_build_app({"uid": "owner-uid"})).post(
        "/group/transfer-ownership", json={"group_id": gid, "new_owner": "legacy-uid"}
    )
    assert resp_404.status_code == 404, resp_404.text
