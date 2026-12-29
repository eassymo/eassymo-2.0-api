import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

if "app.config.database" not in sys.modules:
    _db_stub = MagicMock()
    sys.modules["app.config.database"] = _db_stub
    import app.config

    app.config.database = _db_stub

import pytest
from bson import ObjectId
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from app.routers import AdminRouter
from app.services import AdminWriteService as aws
from scripts import manage_super_admin


class _FakeCollection:
    def __init__(self, docs=None):
        self.docs = list(docs or [])

    def _matches(self, doc, query):
        for k, v in query.items():
            if k == "$or":
                if not any(self._matches(doc, branch) for branch in v):
                    return False
            elif isinstance(v, dict):
                if "$in" in v and doc.get(k) not in v["$in"]:
                    return False
                if "$ne" in v and doc.get(k) == v["$ne"]:
                    return False
            else:
                val = doc.get(k)
                if isinstance(val, list) and not isinstance(v, list):
                    if v not in val:
                        return False
                elif val != v:
                    return False
        return True

    def find_one(self, query, projection=None):
        for d in self.docs:
            if self._matches(d, query):
                return d
        return None

    def find(self, query, projection=None):
        return [d for d in self.docs if self._matches(d, query)]

    def insert_one(self, doc):
        copy = dict(doc)
        copy.setdefault("_id", ObjectId())
        self.docs.append(copy)
        return SimpleNamespace(inserted_id=copy["_id"])

    def insert_many(self, docs):
        for d in docs:
            self.insert_one(d)

    def update_one(self, query, update, upsert=False):
        target = self.find_one(query)
        if target is None and upsert:
            target = dict(query)
            target.setdefault("_id", ObjectId())
            self.docs.append(target)
        if target is not None and "$set" in update:
            target.update(update["$set"])

    def update_many(self, query, update):
        count = 0
        for d in self.docs:
            if self._matches(d, query):
                if "$set" in update:
                    d.update(update["$set"])
                count += 1
        return SimpleNamespace(modified_count=count)


class _FakeDB:
    def __init__(self, collections=None):
        self._cols = {k: _FakeCollection(v) for k, v in (collections or {}).items()}

    def __getitem__(self, name):
        return self._cols.setdefault(name, _FakeCollection())


def test_http_super_admin_endpoint_removed():
    app = FastAPI()

    @app.middleware("http")
    async def _inject(request: Request, call_next):
        request.state.user = {"uid": "sa1", "super_admin": True}
        return await call_next(request)

    app.include_router(AdminRouter.adminRouter)
    client = TestClient(app)
    with patch("app.dependencies.super_admin._is_user_disabled", return_value=False):
        res = client.post("/admin/users/u2/super-admin", json={"grant": True})
    assert res.status_code in (404, 405)
    assert not hasattr(aws.AdminWriteService, "manage_super_admin_claim")


def test_http_role_mutations_reject_super_admin_with_403():
    sa_row = {"_id": ObjectId(), "user_uid": "u1", "group": "g1", "role": "super_admin", "active": True}
    normal_row = {"_id": ObjectId(), "user_uid": "u1", "group": "g1", "role": "buyer", "active": True}
    fake_db = _FakeDB({"UserRoles": [sa_row, normal_row]})

    with patch.object(aws, "db", fake_db):
        with pytest.raises(HTTPException) as e1:
            aws.AdminWriteService.assign_user_role(
                "sa", {"user_uid": "u2", "role": "super_admin", "group": "g1"}
            )
        assert e1.value.status_code == 403

        with pytest.raises(HTTPException) as e2:
            aws.AdminWriteService.update_user_role("sa", str(normal_row["_id"]), {"role": "super_admin"})
        assert e2.value.status_code == 403

        with pytest.raises(HTTPException) as e3:
            aws.AdminWriteService.update_user_role("sa", str(sa_row["_id"]), {"role": "buyer"})
        assert e3.value.status_code == 403

        with pytest.raises(HTTPException) as e4:
            aws.AdminWriteService.set_user_role_active("sa", str(sa_row["_id"]), False)
        assert e4.value.status_code == 403

        with pytest.raises(HTTPException) as e5:
            aws.AdminWriteService.manage_global_role("sa", "u2", "super_admin", "add")
        assert e5.value.status_code == 403

        with pytest.raises(HTTPException) as e6:
            aws.AdminWriteService.delete_user_role("sa", str(sa_row["_id"]))
        assert e6.value.status_code == 403


def test_access_admin_update_role_rejects_super_admin_role_with_403():
    from app.services import AccessAdminService as aas

    sa_doc = {"_id": ObjectId(), "value": "super_admin", "all_grants": True, "is_system": True, "active": True}
    fake_db = _FakeDB({"Roles": [sa_doc]})
    with patch.object(aas, "_db", return_value=fake_db):
        with pytest.raises(HTTPException) as exc:
            aas.update_role("sa", "super_admin", {"active": False})
        assert exc.value.status_code == 403


def test_execute_super_admin_change_grant_with_zero_groups_uses_sentinel():
    fake_db = _FakeDB({"Users": [{"uid": "u-new", "groups": []}]})
    fake_user = SimpleNamespace(custom_claims={"foo": "bar"})

    with patch("scripts.manage_super_admin.auth") as mock_auth:
        mock_auth.get_user.return_value = fake_user
        result = manage_super_admin.execute_super_admin_change(
            fake_db,
            target_uid="u-new",
            grant=True,
            actor="ian",
            reason="launch bootstrap",
        )

    assert result["super_admin"] is True
    mock_auth.set_custom_user_claims.assert_called_once_with(
        "u-new", {"foo": "bar", "super_admin": True}
    )
    mock_auth.revoke_refresh_tokens.assert_called_once_with("u-new")
    assert fake_db["Users"].find_one({"uid": "u-new"})["super_admin"] is True
    role_doc = fake_db["Roles"].find_one({"value": "super_admin"})
    assert role_doc["all_grants"] is True
    assert role_doc["is_system"] is True
    assert role_doc["assignable_by_group_admins"] is False
    ur = fake_db["UserRoles"].find({"user_uid": "u-new", "role": "super_admin", "active": True})
    assert [r["group"] for r in ur] == ["eassymo_system"]
    log = fake_db["AdminAuditLog"].docs[0]
    assert log["admin_uid"] == "cli:ian"
    assert log["payload"]["reason"] == "launch bootstrap"


def test_execute_super_admin_change_revoke_deactivates_all_rows_across_groups():
    fake_db = _FakeDB(
        {
            "Users": [{"uid": "u-sa", "super_admin": True, "groups": ["g1", "g2"]}],
            "UserRoles": [
                {"_id": ObjectId(), "user_uid": "u-sa", "group": "g1", "role": "super_admin", "active": True},
                {"_id": ObjectId(), "user_uid": "u-sa", "group": "g2", "role": "super_admin", "active": True},
                {"_id": ObjectId(), "user_uid": "u-sa", "group": "eassymo_system", "role": "super_admin", "active": True},
                {"_id": ObjectId(), "user_uid": "u-sa", "group": "g1", "role": "buyer", "active": True},
            ],
        }
    )
    fake_user = SimpleNamespace(custom_claims={"super_admin": True, "other": 1})

    with patch("scripts.manage_super_admin.auth") as mock_auth:
        mock_auth.get_user.return_value = fake_user
        result = manage_super_admin.execute_super_admin_change(
            fake_db,
            target_uid="u-sa",
            grant=False,
            actor="ian",
            reason="offboarding",
        )

    assert result["super_admin"] is False
    mock_auth.set_custom_user_claims.assert_called_once_with("u-sa", {"other": 1})
    mock_auth.revoke_refresh_tokens.assert_called_once_with("u-sa")
    assert fake_db["Users"].find_one({"uid": "u-sa"})["super_admin"] is False
    active_sa = fake_db["UserRoles"].find({"user_uid": "u-sa", "role": "super_admin", "active": True})
    assert active_sa == []
    active_buyer = fake_db["UserRoles"].find({"user_uid": "u-sa", "role": "buyer", "active": True})
    assert len(active_buyer) == 1
    log = fake_db["AdminAuditLog"].docs[0]
    assert log["admin_uid"] == "cli:ian"
    assert log["action"] == "revoke_super_admin"
    assert log["payload"]["reason"] == "offboarding"
