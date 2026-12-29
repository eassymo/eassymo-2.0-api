"""Hardening tests for Call Center routers, authz, connections, management lists, feed, and buyer Pending_Approval hiding."""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from bson import ObjectId
from fastapi import FastAPI, HTTPException, Request

from app.dependencies import associate_auth, group_auth
from app.repositories import GarageRequestsRepository
from app.routers import (
    CallCenterConnectionRouter,
    CallCenterManagementListRouter,
    CallCenterRouter,
)
from app.schemas.CallCenterConnection import CallCenterConnection
from app.schemas.CallCenterManagementList import CallCenterManagementList
from app.schemas.Groups import GroupSchema
from app.services import (
    CallCenterConnectionService,
    CallCenterManagementListService,
    CallCenterService,
    GarageService,
    dashboard_states,
)
from tests.asgi_client import AsgiClient

CC_1 = "64b7f0f0f0f0f0f0f0f00001"
CC_FOREIGN = "64b7f0f0f0f0f0f0f0f00002"
STORE_1 = "64b7f0f0f0f0f0f0f0f00011"
STORE_2 = "64b7f0f0f0f0f0f0f0f00012"
STORE_FOREIGN = "64b7f0f0f0f0f0f0f0f00013"
BUYER_1 = "64b7f0f0f0f0f0f0f0f00021"
CONN_1 = "64b7f0f0f0f0f0f0f0f00031"
LIST_1 = "64b7f0f0f0f0f0f0f0f00041"
LIST_2 = "64b7f0f0f0f0f0f0f0f00042"
REQ_1 = "64b7f0f0f0f0f0f0f0f00051"
REQ_2 = "64b7f0f0f0f0f0f0f0f00052"
VEHICLE_1 = "64b7f0f0f0f0f0f0f0f00061"
COMMISSIONER_1 = "64b7f0f0f0f0f0f0f0f00071"


def _build_app(router, user_state=None, group_selected=None):
    app = FastAPI()

    @app.middleware("http")
    async def inject_state(request: Request, call_next):
        if user_state is not None:
            request.state.user = user_state
        if group_selected is not None:
            request.state.groupSelected = group_selected
        return await call_next(request)

    app.include_router(router)
    return app


def _client(router, user_state=None, group_selected=None):
    return AsgiClient(_build_app(router, user_state=user_state, group_selected=group_selected))


def _sample_part_request(req_id, sellers, creator=BUYER_1, part_desc="Balata delantera"):
    return {
        "_id": ObjectId(req_id),
        "creatorUser": "buyer-u1",
        "creatorGroup": creator,
        "vehicleId": VEHICLE_1,
        "subscribedSellers": list(sellers),
        "status": "Created",
        "part": {
            "tipoParteDescripcion": part_desc,
            "position": "Delantera",
            "unitOfMeasure": "Juego",
            "amount": 1,
        },
        "vehicleInformation": {
            "group": creator,
            "user": "buyer-u1",
            "maker": "Nissan",
            "model": "Versa",
            "subModel": "Advance",
            "year": "2020",
            "engine": "1.6L",
        },
    }


def _sample_group(gid, name, is_callcenter=False, owner="owner-1"):
    return {
        "_id": ObjectId(gid),
        "name": name,
        "type": 1,
        "state": "CDMX",
        "city": "CDMX",
        "group_store_type": 1,
        "owner": owner,
        "users": [owner],
        "is_callcenter": is_callcenter,
    }


class _FakeCollection:
    def __init__(self, rows=()):
        self.rows = list(rows)
        self.filters = []

    def find(self, flt, projection=None):
        self.filters.append(flt)
        return list(self.rows)

    def find_one(self, flt, projection=None):
        self.filters.append(flt)
        return self.rows[0] if self.rows else None


# ---------------------------------------------------------------------------
# 1. CallCenterRouter authz
# ---------------------------------------------------------------------------


class TestCallCenterRouterAuthz:
    def test_get_callcenter_feed_authz_and_validation(self):
        # 401 unauthenticated
        unauth = _client(CallCenterRouter.callCenterRouter, user_state=None, group_selected=CC_1)
        assert unauth.get("/callCenter").status_code == 401

        # 400 missing groupSelected
        missing = _client(CallCenterRouter.callCenterRouter, user_state={"uid": "u1", "super_admin": False})
        assert missing.get("/callCenter").status_code == 400

        # 400 malformed groupSelected
        bad_hdr = _client(
            CallCenterRouter.callCenterRouter,
            user_state={"uid": "u1", "super_admin": False},
            group_selected="not-an-oid",
        )
        assert bad_hdr.get("/callCenter").status_code == 400

        # 403 foreign group
        member_client = _client(
            CallCenterRouter.callCenterRouter,
            user_state={"uid": "u1", "super_admin": False},
            group_selected=CC_FOREIGN,
        )
        with patch.object(group_auth, "user_belongs_to_group", return_value=False):
            res_403 = member_client.get("/callCenter")
            assert res_403.status_code == 403
            assert isinstance(res_403.json().get("error"), str)
            assert "403:" not in res_403.json().get("error", "")

        # 200 own group
        own_client = _client(
            CallCenterRouter.callCenterRouter,
            user_state={"uid": "u1", "super_admin": False},
            group_selected=CC_1,
        )
        with (
            patch.object(group_auth, "user_belongs_to_group", side_effect=lambda u, g: g == CC_1),
            patch.object(CallCenterService, "find", return_value={"part_requests": [], "filter_data": {}}) as svc_find,
        ):
            res_200 = own_client.get("/callCenter")
            assert res_200.status_code == 200
            svc_find.assert_called_once_with(CC_1, {})

        # 400 invalid managementListIds
        with patch.object(group_auth, "user_belongs_to_group", return_value=True):
            assert own_client.get("/callCenter?managementListIds=bad-id").status_code == 400

        # Non-member super_admin gets 403 on tenant /callCenter feed (zero ambient bypass)
        admin_bad = _client(CallCenterRouter.callCenterRouter, user_state={"uid": "admin", "super_admin": True})
        assert admin_bad.get("/callCenter").status_code == 400

        admin_ok = _client(
            CallCenterRouter.callCenterRouter,
            user_state={"uid": "admin", "super_admin": True},
            group_selected=CC_1,
        )
        with patch.object(group_auth, "user_belongs_to_group", return_value=False), \
             patch.object(CallCenterService, "find", return_value={"part_requests": [], "filter_data": {}}):
            assert admin_ok.get("/callCenter").status_code == 403

    def test_get_related_groups_authz(self, monkeypatch):
        monkeypatch.setenv("AUTHZ_READ_SCOPE_MODE", "enforce")

        unauth = _client(CallCenterRouter.callCenterRouter, user_state=None)
        assert unauth.get(f"/callCenter/get-related-groups/{CC_1}").status_code == 401

        member = _client(CallCenterRouter.callCenterRouter, user_state={"uid": "u1", "super_admin": False})
        assert member.get("/callCenter/get-related-groups/bad-oid").status_code == 400

        with (
            patch.object(group_auth, "user_belongs_to_group", side_effect=lambda u, g: g == CC_1),
            patch.object(CallCenterService, "get_related_groups", return_value=[{"_id": STORE_1}]),
        ):
            assert member.get(f"/callCenter/get-related-groups/{CC_FOREIGN}").status_code == 403
            res = member.get(f"/callCenter/get-related-groups/{CC_1}")
            assert res.status_code == 200
            assert res.json()["body"] == [{"_id": STORE_1}]

        admin = _client(CallCenterRouter.callCenterRouter, user_state={"uid": "a1", "super_admin": True})
        with patch.object(group_auth, "user_belongs_to_group", return_value=False), \
             patch.object(CallCenterService, "get_related_groups", return_value=[]):
            assert admin.get(f"/callCenter/get-related-groups/{CC_FOREIGN}").status_code == 403

    def test_get_users_of_callcenters_from_group_ids_authz_and_mixed_denied(self, monkeypatch):
        monkeypatch.setenv("AUTHZ_READ_SCOPE_MODE", "enforce")

        unauth = _client(CallCenterRouter.callCenterRouter, user_state=None)
        assert (
            unauth.post("/callCenter/get_users_of_callcenters_from_group_ids", json={"group_ids": [STORE_1]}).status_code
            == 401
        )

        member = _client(CallCenterRouter.callCenterRouter, user_state={"uid": "u1", "super_admin": False})
        assert (
            member.post("/callCenter/get_users_of_callcenters_from_group_ids", json={"group_ids": ["bad-oid"]}).status_code
            == 400
        )

        with (
            patch.object(group_auth, "user_belongs_to_group", side_effect=lambda u, g: g == STORE_1),
            patch.object(
                CallCenterService,
                "get_users_of_callcenters_from_group_ids",
                return_value=[{"user_id": "cc-u1", "callcenter_id": CC_1, "group_id": STORE_1}],
            ),
        ):
            # Foreign only -> 403
            assert (
                member.post(
                    "/callCenter/get_users_of_callcenters_from_group_ids",
                    json={"group_ids": [STORE_FOREIGN]},
                ).status_code
                == 403
            )
            # Mixed [own, foreign] -> 403
            assert (
                member.post(
                    "/callCenter/get_users_of_callcenters_from_group_ids",
                    json={"group_ids": [STORE_1, STORE_FOREIGN]},
                ).status_code
                == 403
            )
            # Own only -> 200
            ok = member.post(
                "/callCenter/get_users_of_callcenters_from_group_ids",
                json={"group_ids": [STORE_1]},
            )
            assert ok.status_code == 200
            assert len(ok.json()["body"]) == 1

        admin = _client(CallCenterRouter.callCenterRouter, user_state={"uid": "a1", "super_admin": True})
        with patch.object(group_auth, "user_belongs_to_group", return_value=False), \
             patch.object(CallCenterService, "get_users_of_callcenters_from_group_ids", return_value=[]):
            assert (
                admin.post(
                    "/callCenter/get_users_of_callcenters_from_group_ids",
                    json={"group_ids": [STORE_1, STORE_FOREIGN]},
                ).status_code
                == 403
            )


# ---------------------------------------------------------------------------
# 2. CallCenterConnectionRouter & CallCenterConnectionService
# ---------------------------------------------------------------------------


class TestCallCenterConnectionRouterAndService:
    def test_get_connections_authz_validation_and_per_record_mixed(self, monkeypatch):
        monkeypatch.setenv("AUTHZ_READ_SCOPE_MODE", "enforce")

        member = _client(
            CallCenterConnectionRouter.callCenterConnectionRouter,
            user_state={"uid": "u1", "super_admin": False},
        )
        # 400 if neither param provided or malformed
        assert member.get("/callCenterConnection").status_code == 400
        assert member.get("/callCenterConnection?callcenter_id=bad").status_code == 400
        assert member.get("/callCenterConnection?group_id=bad").status_code == 400

        # 401 unauthenticated
        unauth = _client(CallCenterConnectionRouter.callCenterConnectionRouter, user_state=None)
        assert unauth.get(f"/callCenterConnection?group_id={STORE_1}").status_code == 401

        # 403 foreign group
        with (
            patch.object(group_auth, "user_belongs_to_group", side_effect=lambda u, g: g == STORE_1),
            patch.object(CallCenterConnectionService, "find", return_value=[]),
        ):
            assert member.get(f"/callCenterConnection?group_id={STORE_FOREIGN}").status_code == 403

        # 403 mixed [own, foreign] records (per-record check, never unioned!)
        mixed_records = [
            {"_id": CONN_1, "callcenter_id": CC_1, "group_id": STORE_1},
            {"_id": "64b7f0f0f0f0f0f0f0f00032", "callcenter_id": CC_FOREIGN, "group_id": STORE_FOREIGN},
        ]
        with (
            patch.object(group_auth, "user_belongs_to_group", side_effect=lambda u, g: g == STORE_1),
            patch.object(CallCenterConnectionService, "find", return_value=mixed_records),
        ):
            assert member.get(f"/callCenterConnection?group_id={STORE_1}").status_code == 403

        # 200 own records
        own_records = [{"_id": CONN_1, "callcenter_id": CC_1, "group_id": STORE_1}]
        with (
            patch.object(group_auth, "user_belongs_to_group", side_effect=lambda u, g: g == STORE_1),
            patch.object(CallCenterConnectionService, "find", return_value=own_records),
        ):
            ok = member.get(f"/callCenterConnection?group_id={STORE_1}")
            assert ok.status_code == 200
            assert ok.json()["body"] == own_records

        # Non-member super_admin gets 403 (zero ambient bypass)
        admin = _client(
            CallCenterConnectionRouter.callCenterConnectionRouter,
            user_state={"uid": "a1", "super_admin": True},
        )
        with patch.object(group_auth, "user_belongs_to_group", return_value=False), \
             patch.object(CallCenterConnectionService, "find", return_value=mixed_records):
            assert admin.get(f"/callCenterConnection?group_id={STORE_FOREIGN}").status_code == 403

    def test_post_connection_authz_grant_and_validation(self, monkeypatch):
        monkeypatch.setenv("ASSOC_GRANT_MODE", "enforce")

        unauth = _client(CallCenterConnectionRouter.callCenterConnectionRouter, user_state=None)
        assert (
            unauth.post("/callCenterConnection", json={"callcenter_id": CC_1, "group_id": STORE_1}).status_code
            == 401
        )

        member = _client(
            CallCenterConnectionRouter.callCenterConnectionRouter,
            user_state={"uid": "u1", "super_admin": False},
        )
        assert (
            member.post("/callCenterConnection", json={"callcenter_id": "bad", "group_id": STORE_1}).status_code
            == 400
        )

        # Caller belongs to CC_1, NOT STORE_1 -> 403 (only store or super_admin may link)
        with patch.object(group_auth, "user_belongs_to_group", side_effect=lambda u, g: g == CC_1):
            assert (
                member.post("/callCenterConnection", json={"callcenter_id": CC_1, "group_id": STORE_1}).status_code
                == 403
            )

        # Caller belongs to STORE_1, but lacks grant in enforce mode -> 403
        with (
            patch.object(group_auth, "user_belongs_to_group", side_effect=lambda u, g: g == STORE_1),
            patch.object(associate_auth.authz, "effective_grants", return_value=set()),
        ):
            assert (
                member.post("/callCenterConnection", json={"callcenter_id": CC_1, "group_id": STORE_1}).status_code
                == 403
            )

        # Caller belongs to STORE_1 with grant -> 200
        with (
            patch.object(group_auth, "user_belongs_to_group", side_effect=lambda u, g: g == STORE_1),
            patch.object(associate_auth.authz, "effective_grants", return_value={"store.manage_callcenter"}),
            patch.object(CallCenterConnectionService, "insert", return_value=CONN_1),
        ):
            res = member.post("/callCenterConnection", json={"callcenter_id": CC_1, "group_id": STORE_1})
            assert res.status_code == 200
            assert res.json()["body"] == CONN_1

    def test_delete_connection_authz_allows_either_side_or_super_admin(self, monkeypatch):
        monkeypatch.setenv("ASSOC_GRANT_MODE", "enforce")
        existing = {"_id": CONN_1, "callcenter_id": CC_1, "group_id": STORE_1}

        unauth = _client(CallCenterConnectionRouter.callCenterConnectionRouter, user_state=None)
        assert unauth.request("DELETE", f"/callCenterConnection/{CONN_1}").status_code == 401

        member = _client(
            CallCenterConnectionRouter.callCenterConnectionRouter,
            user_state={"uid": "u1", "super_admin": False},
        )
        assert member.request("DELETE", "/callCenterConnection/bad-oid").status_code == 400

        with patch.object(CallCenterConnectionService, "find_by_id", return_value=None):
            assert member.request("DELETE", f"/callCenterConnection/{CONN_1}").status_code == 404

        # Outsider -> 403
        with (
            patch.object(CallCenterConnectionService, "find_by_id", return_value=existing),
            patch.object(group_auth, "user_belongs_to_group", return_value=False),
        ):
            assert member.request("DELETE", f"/callCenterConnection/{CONN_1}").status_code == 403

        # Store member with grant -> 200
        with (
            patch.object(CallCenterConnectionService, "find_by_id", return_value=existing),
            patch.object(group_auth, "user_belongs_to_group", side_effect=lambda u, g: g == STORE_1),
            patch.object(associate_auth.authz, "effective_grants", return_value={"store.manage_callcenter"}),
            patch.object(CallCenterConnectionService, "delete", return_value=existing),
        ):
            assert member.request("DELETE", f"/callCenterConnection/{CONN_1}").status_code == 200

        # Call center member with grant -> 200
        with (
            patch.object(CallCenterConnectionService, "find_by_id", return_value=existing),
            patch.object(group_auth, "user_belongs_to_group", side_effect=lambda u, g: g == CC_1),
            patch.object(associate_auth.authz, "effective_grants", return_value={"store.manage_callcenter"}),
            patch.object(CallCenterConnectionService, "delete", return_value=existing),
        ):
            assert member.request("DELETE", f"/callCenterConnection/{CONN_1}").status_code == 200

    def test_connection_service_validates_is_callcenter_reraises_409_and_returns_empty_list(self):
        payload = CallCenterConnection(callcenter_id=CC_1, group_id=STORE_1)

        # Target group not a callcenter -> 400
        with patch.object(
            CallCenterConnectionService.GroupRepository,
            "find_by_id",
            return_value=_sample_group(CC_1, "Not CC", is_callcenter=False),
        ):
            with pytest.raises(HTTPException) as exc:
                CallCenterConnectionService.insert(payload)
            assert exc.value.status_code == 400

        # Duplicate connection -> 409 (NOT 500!)
        with (
            patch.object(
                CallCenterConnectionService.GroupRepository,
                "find_by_id",
                return_value=_sample_group(CC_1, "CC Uno", is_callcenter=True),
            ),
            patch.object(
                CallCenterConnectionService.CallCenterConnectionRepository,
                "find_one",
                return_value=CallCenterConnection(_id=CONN_1, callcenter_id=CC_1, group_id=STORE_1),
            ),
        ):
            with pytest.raises(HTTPException) as exc:
                CallCenterConnectionService.insert(payload)
            assert exc.value.status_code == 409

        # Empty find() returns [] instead of None
        with patch.object(CallCenterConnectionService.CallCenterConnectionRepository, "find", return_value=[]):
            result = CallCenterConnectionService.find({"group_id": STORE_1})
            assert result == []

        # Backward-compatible callcenter_info in toJson()
        conn = CallCenterConnection(
            _id=CONN_1,
            callcenter_id=CC_1,
            group_id=STORE_1,
            callenter_info=GroupSchema(**_sample_group(CC_1, "CC Uno", is_callcenter=True)),
        )
        as_json = conn.toJson()
        assert as_json["callcenter_info"]["name"] == "CC Uno"


# ---------------------------------------------------------------------------
# 3. CallCenterManagementListRouter CRUD & Authz
# ---------------------------------------------------------------------------


class TestCallCenterManagementListCRUDAndAuthz:
    def test_get_lists_authz_and_visibility_scoping(self, monkeypatch):
        monkeypatch.setenv("AUTHZ_READ_SCOPE_MODE", "enforce")
        member = _client(
            CallCenterManagementListRouter.callCenterManagementListRouter,
            user_state={"uid": "agent-1", "super_admin": False},
        )
        assert member.get("/callCenterManagementList").status_code == 400
        assert member.get("/callCenterManagementList?callcenter_id=bad").status_code == 400

        unauth = _client(CallCenterManagementListRouter.callCenterManagementListRouter, user_state=None)
        assert unauth.get(f"/callCenterManagementList?callcenter_id={CC_1}").status_code == 401

        with patch.object(group_auth, "user_belongs_to_group", return_value=False):
            assert member.get(f"/callCenterManagementList?callcenter_id={CC_FOREIGN}").status_code == 403

        # Explicit user_uid / user_id matches $or of both fields
        with (
            patch.object(group_auth, "user_belongs_to_group", side_effect=lambda u, g: g == CC_1),
            patch.object(CallCenterManagementListService, "find", return_value=[]) as svc_find,
        ):
            assert member.get(f"/callCenterManagementList?callcenter_id={CC_1}&user_uid=agent-1").status_code == 200
            flt = svc_find.call_args[0][0]
            assert flt["callcenter_id"] == CC_1
            assert flt["active"] is True
            assert {"user_uid": "agent-1"} in flt["$or"] and {"user_id": "agent-1"} in flt["$or"]

            svc_find.reset_mock()
            assert member.get(f"/callCenterManagementList?callcenter_id={CC_1}&user_id=agent-1").status_code == 200
            flt_legacy = svc_find.call_args[0][0]
            assert {"user_uid": "agent-1"} in flt_legacy["$or"] and {"user_id": "agent-1"} in flt_legacy["$or"]

            # Omitted user_uid -> shared OR caller_uid (never another agent's private list)
            svc_find.reset_mock()
            assert member.get(f"/callCenterManagementList?callcenter_id={CC_1}").status_code == 200
            flt_default = svc_find.call_args[0][0]
            assert "$or" in flt_default
            assert {"user_uid": "agent-1"} in flt_default["$or"]
            assert any(
                isinstance(clause, dict) and clause.get("user_uid") == {"$in": [None, ""]}
                for clause in flt_default["$or"]
            )

        # Non-member super_admin gets 403 (zero ambient bypass)
        admin = _client(
            CallCenterManagementListRouter.callCenterManagementListRouter,
            user_state={"uid": "admin", "super_admin": True},
        )
        with patch.object(group_auth, "user_belongs_to_group", return_value=False), \
             patch.object(CallCenterManagementListService, "find", return_value=[]):
            assert admin.get(f"/callCenterManagementList?callcenter_id={CC_1}").status_code == 403

    def test_get_list_by_id_authz(self, monkeypatch):
        monkeypatch.setenv("AUTHZ_READ_SCOPE_MODE", "enforce")
        member = _client(
            CallCenterManagementListRouter.callCenterManagementListRouter,
            user_state={"uid": "agent-1", "super_admin": False},
        )
        assert member.get("/callCenterManagementList/bad-oid").status_code == 400

        with patch.object(CallCenterManagementListService, "find_by_id", return_value=None):
            assert member.get(f"/callCenterManagementList/{LIST_1}").status_code == 404

        doc = {"_id": LIST_1, "name": "Norte", "callcenter_id": CC_1, "groups": [STORE_1], "active": True}
        with (
            patch.object(CallCenterManagementListService, "find_by_id", return_value=doc),
            patch.object(group_auth, "user_belongs_to_group", return_value=False),
        ):
            assert member.get(f"/callCenterManagementList/{LIST_1}").status_code == 403

        with (
            patch.object(CallCenterManagementListService, "find_by_id", return_value=doc),
            patch.object(group_auth, "user_belongs_to_group", side_effect=lambda u, g: g == CC_1),
        ):
            res = member.get(f"/callCenterManagementList/{LIST_1}")
            assert res.status_code == 200
            assert res.json()["body"]["_id"] == LIST_1

    def test_post_put_delete_management_list_crud_and_private_ownership(self, monkeypatch):
        monkeypatch.setenv("ASSOC_GRANT_MODE", "enforce")
        member = _client(
            CallCenterManagementListRouter.callCenterManagementListRouter,
            user_state={"uid": "agent-1", "super_admin": False},
        )
        payload = {
            "name": "Zona Norte",
            "description": "Tiendas principales",
            "callcenter_id": CC_1,
            "user_uid": "agent-1",
            "groups": [STORE_1],
        }

        # POST 401 / 400 / 403 / 200
        unauth = _client(CallCenterManagementListRouter.callCenterManagementListRouter, user_state=None)
        assert unauth.post("/callCenterManagementList", json=payload).status_code == 401
        assert member.post("/callCenterManagementList", json={**payload, "callcenter_id": "bad"}).status_code == 400

        with patch.object(group_auth, "user_belongs_to_group", return_value=False):
            assert member.post("/callCenterManagementList", json=payload).status_code == 403

        with (
            patch.object(group_auth, "user_belongs_to_group", side_effect=lambda u, g: g == CC_1),
            patch.object(associate_auth.authz, "effective_grants", return_value=set()),
        ):
            assert member.post("/callCenterManagementList", json=payload).status_code == 403

        created = {"_id": LIST_1, **payload, "active": True}
        with (
            patch.object(group_auth, "user_belongs_to_group", side_effect=lambda u, g: g == CC_1),
            patch.object(associate_auth.authz, "effective_grants", return_value={"store.manage_callcenter"}),
            patch.object(CallCenterManagementListService, "insert", return_value=created),
        ):
            res = member.post("/callCenterManagementList", json=payload)
            assert res.status_code == 200
            assert res.json()["body"]["_id"] == LIST_1

        # PUT private list owned by another user: non-owner agent gets 403, group owner gets 200
        other_private = {
            "_id": LIST_1,
            "name": "Privada otro",
            "description": None,
            "callcenter_id": CC_1,
            "user_uid": "agent-other",
            "groups": [STORE_1],
            "active": True,
        }
        update_body = {
            "name": "Zona Norte Editada",
            "description": "Actualizada",
            "user_uid": None,
            "groups": [STORE_1, STORE_2],
        }
        assert member.request("PUT", "/callCenterManagementList/bad-oid", json=update_body).status_code == 400

        with patch.object(CallCenterManagementListService, "find_by_id", return_value=None):
            assert member.request("PUT", f"/callCenterManagementList/{LIST_1}", json=update_body).status_code == 404

        with (
            patch.object(CallCenterManagementListService, "find_by_id", return_value=other_private),
            patch.object(group_auth, "user_belongs_to_group", side_effect=lambda u, g: g == CC_1),
            patch.object(group_auth, "is_group_owner", return_value=False),
        ):
            assert member.request("PUT", f"/callCenterManagementList/{LIST_1}", json=update_body).status_code == 403

        updated = {**other_private, **update_body}
        with (
            patch.object(CallCenterManagementListService, "find_by_id", return_value=other_private),
            patch.object(group_auth, "user_belongs_to_group", side_effect=lambda u, g: g == CC_1),
            patch.object(group_auth, "is_group_owner", return_value=True),
            patch.object(associate_auth.authz, "effective_grants", return_value={"store.manage_callcenter"}),
            patch.object(CallCenterManagementListService, "update", return_value=updated),
        ):
            res_put = member.request("PUT", f"/callCenterManagementList/{LIST_1}", json=update_body)
            assert res_put.status_code == 200
            assert res_put.json()["body"]["name"] == "Zona Norte Editada"
            assert res_put.json()["body"]["user_uid"] is None

        # DELETE soft-deletes active=False and checks same ownership rules
        assert member.request("DELETE", "/callCenterManagementList/bad-oid").status_code == 400
        with patch.object(CallCenterManagementListService, "find_by_id", return_value={**created, "active": False}):
            assert member.request("DELETE", f"/callCenterManagementList/{LIST_1}").status_code == 404

        with (
            patch.object(CallCenterManagementListService, "find_by_id", return_value=other_private),
            patch.object(group_auth, "user_belongs_to_group", side_effect=lambda u, g: g == CC_1),
            patch.object(group_auth, "is_group_owner", return_value=False),
        ):
            assert member.request("DELETE", f"/callCenterManagementList/{LIST_1}").status_code == 403

        with (
            patch.object(CallCenterManagementListService, "find_by_id", return_value=created),
            patch.object(group_auth, "user_belongs_to_group", side_effect=lambda u, g: g == CC_1),
            patch.object(associate_auth.authz, "effective_grants", return_value={"store.manage_callcenter"}),
            patch.object(CallCenterManagementListService, "delete", return_value={**created, "active": False}) as svc_del,
        ):
            res_del = member.request("DELETE", f"/callCenterManagementList/{LIST_1}")
            assert res_del.status_code == 200
            assert res_del.json()["body"]["active"] is False
            svc_del.assert_called_once_with(LIST_1)


# ---------------------------------------------------------------------------
# 4. CallCenterService.find (Review Focus #3)
# ---------------------------------------------------------------------------


class TestCallCenterFeedHardening:
    def test_management_list_intersects_with_active_connections_no_unlinked_leak(self):
        # CC_1 is linked ONLY to STORE_1 (STORE_2 was unlinked, but still lingers in LIST_1)
        active_conns = [CallCenterConnection(_id=CONN_1, callcenter_id=CC_1, group_id=STORE_1)]
        saved_list = CallCenterManagementList(
            _id=LIST_1, name="Mixta", callcenter_id=CC_1, groups=[STORE_1, STORE_2]
        )
        req_doc = _sample_part_request(REQ_1, sellers=[STORE_1, STORE_2])

        captured_filters = {}

        def _fake_find_for_cc(flt):
            captured_filters.update(flt)
            return [req_doc]

        with (
            patch.object(CallCenterService.CallCenterConnectionRepository, "find_many", return_value=active_conns),
            patch.object(CallCenterService.CallCenterManagementListRepository, "find", return_value=[saved_list]),
            patch.object(CallCenterService.PartRequestRepository, "find_for_call_center", side_effect=_fake_find_for_cc),
            patch.object(CallCenterService.PartRequestRepository, "distinct", return_value=[]),
            patch.object(CallCenterService.OfferRepository, "find", return_value=[]),
            patch.object(
                CallCenterService.GroupRepository,
                "find",
                return_value=[_sample_group(STORE_1, "Refacciones Uno")],
            ),
        ):
            result = CallCenterService.find(CC_1, {"managementListIds": [LIST_1]})

        assert captured_filters["subscribedSellers"] == {"$in": [STORE_1]}
        assert len(result["part_requests"]) == 1
        assert result["part_requests"][0]["subscribed_group"]["group_id"] == STORE_1

    def test_management_list_with_only_unlinked_stores_returns_empty_feed(self):
        active_conns = [CallCenterConnection(_id=CONN_1, callcenter_id=CC_1, group_id=STORE_1)]
        stale_list = CallCenterManagementList(_id=LIST_2, name="Vieja", callcenter_id=CC_1, groups=[STORE_2])

        with (
            patch.object(CallCenterService.CallCenterConnectionRepository, "find_many", return_value=active_conns),
            patch.object(CallCenterService.CallCenterManagementListRepository, "find", return_value=[stale_list]),
            patch.object(CallCenterService.PartRequestRepository, "find_for_call_center") as pr_find,
        ):
            result = CallCenterService.find(CC_1, {"managementListIds": [LIST_2]})

        assert result["part_requests"] == []
        pr_find.assert_not_called()

    def test_search_term_uses_single_or_including_creator_and_subscribed_sellers(self):
        active_conns = [CallCenterConnection(_id=CONN_1, callcenter_id=CC_1, group_id=STORE_1)]
        captured_filters = {}

        def _fake_find_for_cc(flt):
            captured_filters.update(flt)
            return []

        with (
            patch.object(CallCenterService.CallCenterConnectionRepository, "find_many", return_value=active_conns),
            patch.object(
                CallCenterService.GroupRepository,
                "find",
                return_value=[{"_id": ObjectId(BUYER_1)}, {"_id": ObjectId(STORE_1)}],
            ),
            patch.object(CallCenterService.PartRequestRepository, "find_for_call_center", side_effect=_fake_find_for_cc),
            patch.object(CallCenterService.PartRequestRepository, "distinct", return_value=[]),
            patch.object(CallCenterService.OfferRepository, "find", return_value=[]),
        ):
            CallCenterService.find(CC_1, {"search_term": "Lupita"})

        # Must NOT AND creatorGroup at top level!
        assert "creatorGroup" not in captured_filters
        assert "search_term" not in captured_filters
        or_clauses = captured_filters["$or"]
        assert any("part.tipoParteDescripcion" in c for c in or_clauses)
        assert any("vehicleInformation.maker" in c for c in or_clauses)
        assert any("vehicleInformation.model" in c for c in or_clauses)
        assert any("vehicleInformation.year" in c for c in or_clauses)
        assert {"creatorGroup": {"$in": [BUYER_1, STORE_1]}} in or_clauses
        assert {"subscribedSellers": {"$in": [STORE_1]}} in or_clauses

    def test_batches_group_lookup_and_enriches_offer_summary(self):
        active_conns = [
            CallCenterConnection(_id=CONN_1, callcenter_id=CC_1, group_id=STORE_1),
            CallCenterConnection(_id="64b7f0f0f0f0f0f0f0f00032", callcenter_id=CC_1, group_id=STORE_2),
        ]
        reqs = [
            _sample_part_request(REQ_1, sellers=[STORE_1, STORE_2]),
            _sample_part_request(REQ_2, sellers=[STORE_1]),
        ]
        offers = [
            {
                "_id": ObjectId(),
                "request_id": REQ_1,
                "group_id": STORE_1,
                "status": "Pending_Approval",
                "brand": "Brembo",
                "price": 1250.0,
                "createdAt": datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc),
                "updatedAt": datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc),
                "call_center_that_posted_offer": {"_id": CC_1},
            },
            {
                "_id": ObjectId(),
                "request_id": REQ_1,
                "group_id": STORE_1,
                "status": "Created",
                "brand": "TRW",
                "price": 980.5,
                "createdAt": datetime(2026, 12, 14, 11, 0, tzinfo=timezone.utc),
                "updatedAt": datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc),
                "call_center_that_posted_offer": {"_id": CC_1},
            },
        ]

        with (
            patch.object(CallCenterService.CallCenterConnectionRepository, "find_many", return_value=active_conns),
            patch.object(CallCenterService.PartRequestRepository, "find_for_call_center", return_value=reqs),
            patch.object(CallCenterService.PartRequestRepository, "distinct", return_value=[]),
            patch.object(CallCenterService.OfferRepository, "find", return_value=offers),
            patch.object(
                CallCenterService.GroupRepository,
                "find",
                return_value=[
                    _sample_group(STORE_1, "Refacciones Uno"),
                    _sample_group(STORE_2, "Refacciones Dos"),
                ],
            ) as group_find,
        ):
            result = CallCenterService.find(CC_1, {})

        # Batched: only 1 GroupRepository.find call across 2 part requests (no N+1)
        assert group_find.call_count == 1
        rows = result["part_requests"]
        assert len(rows) == 3

        req1_s1 = next(r for r in rows if r["_id"] == REQ_1 and r["subscribed_group"]["group_id"] == STORE_1)
        assert req1_s1["subscribed_group"]["offers_count"] == 2
        assert req1_s1["subscribed_group"]["offer_summary"] == {
            "count": 2,
            "latest_status": "Created",
            "latest_brand": "TRW",
            "latest_price": 980.5,
        }

        req1_s2 = next(r for r in rows if r["_id"] == REQ_1 and r["subscribed_group"]["group_id"] == STORE_2)
        assert req1_s2["subscribed_group"]["offers_count"] == 0
        assert req1_s2["subscribed_group"]["offer_summary"] == {
            "count": 0,
            "latest_status": None,
            "latest_brand": None,
            "latest_price": None,
        }


# ---------------------------------------------------------------------------
# 5. GarageRequestsRepository.shop_participates & Buyer Pending_Approval hiding (Review Focus #1)
# ---------------------------------------------------------------------------


class TestGarageAndBuyerPendingApprovalHiding:
    def test_shop_participates_uses_nested_callcenter_id_and_allows_linked_callcenter(self):
        # 1. Nested call_center_that_posted_offer._id query shape
        db_offer = {
            "PartRequests": _FakeCollection([{"_id": REQ_1, "subscribedSellers": [STORE_1]}]),
            "Offers": _FakeCollection([{"_id": "off-1"}]),
            "callcenterConnection": _FakeCollection([]),
        }
        with patch.object(GarageRequestsRepository.database, "db", db_offer):
            assert GarageRequestsRepository.shop_participates(VEHICLE_1, CC_1) is True
        offer_flt = db_offer["Offers"].filters[0]
        assert {"call_center_that_posted_offer._id": CC_1} in offer_flt["$or"]
        assert {"call_center_that_posted_offer": CC_1} not in offer_flt["$or"]

        # 2. Connected call center managing a subscribed seller participates even before posting an offer
        db_linked = {
            "PartRequests": _FakeCollection([{"_id": REQ_1, "subscribedSellers": [STORE_1]}]),
            "Offers": _FakeCollection([]),
            "callcenterConnection": _FakeCollection([{"_id": CONN_1}]),
        }
        with patch.object(GarageRequestsRepository.database, "db", db_linked):
            assert GarageRequestsRepository.shop_participates(VEHICLE_1, CC_1) is True
        cc_flt = db_linked["callcenterConnection"].filters[0]
        assert cc_flt == {"callcenter_id": CC_1, "group_id": {"$in": [STORE_1]}}

        # 3. Unlinked call center with no posted offer does NOT participate
        db_unlinked = {
            "PartRequests": _FakeCollection([{"_id": REQ_1, "subscribedSellers": [STORE_1]}]),
            "Offers": _FakeCollection([]),
            "callcenterConnection": _FakeCollection([]),
        }
        with patch.object(GarageRequestsRepository.database, "db", db_unlinked):
            assert GarageRequestsRepository.shop_participates(VEHICLE_1, CC_FOREIGN) is False

    def test_dashboard_states_hides_unapproved_callcenter_pending_approval_from_buyer_only(self):
        plain_req = {"status": "Created", "commissioner_group": None}
        comm_req = {"status": "Created", "commissioner_group": COMMISSIONER_1}
        cc_pending = {"status": "Pending_Approval", "call_center_that_posted_offer": {"_id": CC_1}}
        cc_approved = {"status": "Created", "call_center_that_posted_offer": {"_id": CC_1}}
        comm_pending = {"status": "Pending_Approval"}

        # Buyer must NOT see unapproved call-center Pending_Approval offer
        assert dashboard_states.count_offers_for_dashboard([cc_pending], plain_req) == 0
        assert dashboard_states.dashboard_state(plain_req, [cc_pending], role=1) == "waiting"

        # Once store approves to Created, buyer sees it
        assert dashboard_states.count_offers_for_dashboard([cc_approved], plain_req) == 1
        assert dashboard_states.dashboard_state(plain_req, [cc_approved], role=1) == "offers"

        # Commissioner Pending_Approval stays visible to buyer
        assert dashboard_states.count_offers_for_dashboard([comm_pending], comm_req) == 1
        assert dashboard_states.dashboard_state(comm_req, [comm_pending], role=1) == "offers"

        # Seller-side approval state remains intact
        assert dashboard_states.dashboard_state(plain_req, [cc_pending], role=2) == "approval"

    def test_garage_service_hides_unapproved_callcenter_pending_approval_from_buyer(self):
        plain_req = {"status": "Created", "commissioner_group": None}
        comm_req = {"status": "Created", "commissioner_group": COMMISSIONER_1}
        cc_pending = {"status": "Pending_Approval", "call_center_that_posted_offer": {"_id": CC_1}}
        cc_approved = {"status": "Created", "call_center_that_posted_offer": {"_id": CC_1}}
        comm_pending = {"status": "Pending_Approval"}

        assert GarageService.counted_offers(plain_req, [cc_pending]) == 0
        assert GarageService.part_state(plain_req, [cc_pending], None) == "waiting"

        assert GarageService.counted_offers(plain_req, [cc_approved]) == 1
        assert GarageService.part_state(plain_req, [cc_approved], None) == "has_offers"

        assert GarageService.counted_offers(comm_req, [comm_pending]) == 1
        assert GarageService.part_state(comm_req, [comm_pending], None) == "has_offers"

    def test_management_list_service_update_delete_and_log_only_grant_mode(self, monkeypatch):
        # Service update/delete propagate 404 (never swallowed into 500)
        with patch.object(CallCenterManagementListService.CallCenterManagementListRepository, "update", return_value=None):
            with pytest.raises(HTTPException) as exc:
                CallCenterManagementListService.update(LIST_1, {"name": "X", "groups": [STORE_1]})
            assert exc.value.status_code == 404

        with patch.object(CallCenterManagementListService.CallCenterManagementListRepository, "soft_delete", return_value=None):
            with pytest.raises(HTTPException) as exc:
                CallCenterManagementListService.delete(LIST_1)
            assert exc.value.status_code == 404

        # ASSOC_GRANT_MODE=log_only allows write for valid group member even without explicit grant
        monkeypatch.setenv("ASSOC_GRANT_MODE", "log_only")
        member = _client(
            CallCenterConnectionRouter.callCenterConnectionRouter,
            user_state={"uid": "u1", "super_admin": False},
        )
        with (
            patch.object(group_auth, "user_belongs_to_group", side_effect=lambda u, g: g == STORE_1),
            patch.object(associate_auth.authz, "effective_grants", return_value=set()),
            patch.object(CallCenterConnectionService, "insert", return_value=CONN_1),
        ):
            assert member.post("/callCenterConnection", json={"callcenter_id": CC_1, "group_id": STORE_1}).status_code == 200

        # Empty search_term is stripped cleanly without polluting Mongo query
        active_conns = [CallCenterConnection(_id=CONN_1, callcenter_id=CC_1, group_id=STORE_1)]
        captured = {}

        def _capture_find(flt):
            captured.update(flt)
            return []

        with (
            patch.object(CallCenterService.CallCenterConnectionRepository, "find_many", return_value=active_conns),
            patch.object(CallCenterService.PartRequestRepository, "find_for_call_center", side_effect=_capture_find),
            patch.object(CallCenterService.PartRequestRepository, "distinct", return_value=[]),
            patch.object(CallCenterService.OfferRepository, "find", return_value=[]),
        ):
            CallCenterService.find(CC_1, {"search_term": "   "})
        assert "search_term" not in captured
        assert "$or" not in captured
