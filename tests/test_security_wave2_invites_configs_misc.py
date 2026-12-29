"""Security Wave 2 Slice 2C tests: TeamMemberInvite, GroupConfig, PartRequest joins/reminders/search, and remaining routers."""

import sys
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

if "app.config.database" not in sys.modules:
    _db_stub = MagicMock()
    sys.modules["app.config.database"] = _db_stub
    import app.config
    app.config.database = _db_stub

import pytest
from bson import ObjectId
from fastapi import FastAPI, HTTPException, Request

from app.authz import grant_keys
from app.dependencies import group_auth
from app.routers import (
    ChatRouter,
    GroupConfigRouter,
    ListsRouter,
    NetworkRouter,
    PartRequestRouter,
    PreloadedFiltersRoutes,
    RequestStatusByGroupRoutes,
    TeamMemberInviteRouter,
    WhatsappRouter,
)
from app.schemas.RequestStatusByGroup import RequestStatusByGroup
from app.schemas.Offer import OfferStatus
from app.schemas.TeamMemberInvite import TeamMemberInviteStatus
from app.services import (
    ListsService,
    PartRequestService,
    TeamMemberInviteService,
    authz,
)
from tests.asgi_client import AsgiClient

OID_A = "64b7f0f0f0f0f0f0f0f000a1"
OID_B = "64b7f0f0f0f0f0f0f0f000b2"
OID_C = "64b7f0f0f0f0f0f0f0f000c3"
OID_D = "64b7f0f0f0f0f0f0f0f000d4"
OID_COMM = "64b7f0f0f0f0f0f0f0f000cc"
OID_INV = "64b7f0f0f0f0f0f0f0f00111"
OID_ROLE = "64b7f0f0f0f0f0f0f0f00222"
OID_REQ = "64b7f0f0f0f0f0f0f0f00333"
OID_LIST = "64b7f0f0f0f0f0f0f0f00444"
OID_FILTER = "64b7f0f0f0f0f0f0f0f00555"
OID_STATUS = "64b7f0f0f0f0f0f0f0f00666"
OID_ORDER = "64b7f0f0f0f0f0f0f0f00777"

USER_A = "user-a"
USER_B = "user-b"
USER_C = "user-c"
USER_SUPER = "user-super"


def _build_app(router, user_state=None, group_selected=None):
    app = FastAPI()

    @app.middleware("http")
    async def inject(request: Request, call_next):
        if user_state is not None:
            request.state.user = user_state
        if group_selected is not None:
            request.state.groupSelected = group_selected
        return await call_next(request)

    app.include_router(router)
    return app


def _client(router, user_state=None, group_selected=None):
    return AsgiClient(_build_app(router, user_state=user_state, group_selected=group_selected))


def _membership_map(mapping):
    """mapping: {uid: set_of_group_ids}."""
    def _belongs(uid, gid, group_doc=None):
        return str(gid) in mapping.get(str(uid), set())
    return _belongs


class _InMemoryInviteCollection:
    """Minimal atomic conditional find_one_and_update fake for TeamMemberInvite."""

    def __init__(self, doc):
        self.doc = dict(doc) if doc is not None else None

    def find_one_and_update(self, filt, update, return_document=None):
        if self.doc is None:
            return None
        if filt.get("_id") != self.doc.get("_id"):
            return None
        nin_top = (filt.get("status") or {}).get("$nin") or []
        if self.doc.get("status") in nin_top:
            return None
        nin_changes = (filt.get("status_changes.status") or {}).get("$nin") or []
        for ch in self.doc.get("status_changes") or []:
            st = ch.get("status") if isinstance(ch, dict) else getattr(ch, "status", None)
            if st in nin_changes:
                return None
        for k, v in (update.get("$set") or {}).items():
            self.doc[k] = v
        for k, v in (update.get("$push") or {}).items():
            self.doc.setdefault(k, []).append(v)
        return dict(self.doc)


# ---------------------------------------------------------------------------
# 1. TeamMemberInvite (H6, S3.3)
# ---------------------------------------------------------------------------


def _invite_doc(**overrides):
    doc = {
        "_id": ObjectId(OID_INV),
        "inviter_user": USER_A,
        "group": OID_A,
        "role": OID_ROLE,
        "timestamp": datetime.now(timezone.utc),
        "status_changes": [{"status": "SENT", "timestamp": datetime.now(timezone.utc).isoformat()}],
        "is_public": False,
        "contact_method": "+521234567890",
    }
    doc.update(overrides)
    return doc


def test_team_invite_get_validates_oid():
    c = _client(TeamMemberInviteRouter.teamMemberInviteRouter, user_state={"uid": USER_B})
    assert c.get("/team-member-invite/not-an-oid").status_code == 400


def test_team_invite_accept_auth_spoofing_and_single_use_replay():
    # 401 unauthenticated
    c_unauth = _client(TeamMemberInviteRouter.teamMemberInviteRouter)
    assert c_unauth.request("PUT", f"/team-member-invite/{OID_INV}/accept", json={"user_uid": USER_B}).status_code == 401

    c_b = _client(TeamMemberInviteRouter.teamMemberInviteRouter, user_state={"uid": USER_B})

    # 400 bad ObjectId
    assert c_b.request("PUT", "/team-member-invite/bad-oid/accept", json={"user_uid": USER_B}).status_code == 400

    # 403 user_uid spoofing
    assert c_b.request("PUT", f"/team-member-invite/{OID_INV}/accept", json={"user_uid": USER_C}).status_code == 403

    # 404 missing invite
    with patch.object(TeamMemberInviteRouter.teamMemberInviteRepository, "find_by_id", return_value=None), \
         patch.object(TeamMemberInviteService.teamMemberInviteRepository, "find_by_id", return_value=None):
        assert c_b.request("PUT", f"/team-member-invite/{OID_INV}/accept", json={"user_uid": USER_B}).status_code == 404

    # 200 first accept, 409 replay (no duplicate UserRoles)
    doc = _invite_doc()
    fake_col = _InMemoryInviteCollection(doc)
    role_inserts = []

    with patch.object(TeamMemberInviteRouter.teamMemberInviteRepository, "find_by_id", side_effect=lambda _id: dict(fake_col.doc)), \
         patch.object(TeamMemberInviteService.teamMemberInviteRepository, "find_by_id", side_effect=lambda _id: dict(fake_col.doc)), \
         patch.object(TeamMemberInviteRouter.authz, "resolve_role_value", return_value="213"), \
         patch.object(TeamMemberInviteRouter.authz, "role_fits_group", return_value=({"value": "213"}, "")), \
         patch.object(TeamMemberInviteService.rolesRepository, "find_by_id", return_value={"_id": ObjectId(OID_ROLE), "value": "213"}), \
         patch.object(TeamMemberInviteService.UserRolesRepository, "insert", side_effect=lambda ur: role_inserts.append(ur)), \
         patch.object(TeamMemberInviteService, "_add_user_to_group"), \
         patch.object(TeamMemberInviteService, "_add_group_to_user"), \
         patch.object(TeamMemberInviteService.database, "db", {"TeamMemberInvite": fake_col}):
        first = c_b.request("PUT", f"/team-member-invite/{OID_INV}/accept", json={"user_uid": USER_B})
        second = c_b.request("PUT", f"/team-member-invite/{OID_INV}/accept", json={"user_uid": USER_B})

    assert first.status_code == 200
    assert second.status_code == 409
    assert "utilizada o cancelada" in second.text.lower()
    assert len(role_inserts) == 1


def test_team_invite_accept_blocks_email_mismatch_and_allows_case_insensitive_match():
    c_b = _client(TeamMemberInviteRouter.teamMemberInviteRouter, user_state={"uid": USER_B})
    doc = _invite_doc(email="Target@Example.com", is_public=False)
    fake_col = _InMemoryInviteCollection(doc)

    with patch.object(TeamMemberInviteRouter.teamMemberInviteRepository, "find_by_id", side_effect=lambda _id: dict(fake_col.doc)), \
         patch.object(TeamMemberInviteService.teamMemberInviteRepository, "find_by_id", side_effect=lambda _id: dict(fake_col.doc)), \
         patch.object(TeamMemberInviteRouter.authz, "resolve_role_value", return_value="213"), \
         patch.object(TeamMemberInviteRouter.authz, "role_fits_group", return_value=({"value": "213"}, "")), \
         patch.object(TeamMemberInviteService.userRepository, "find_by_uid", return_value=[{"uid": USER_B, "email": "attacker@evil.com"}]), \
         patch.object(TeamMemberInviteService.database, "db", {"TeamMemberInvite": fake_col}):
        res_mismatch = c_b.request("PUT", f"/team-member-invite/{OID_INV}/accept", json={})
    assert res_mismatch.status_code == 403

    with patch.object(TeamMemberInviteRouter.teamMemberInviteRepository, "find_by_id", side_effect=lambda _id: dict(fake_col.doc)), \
         patch.object(TeamMemberInviteService.teamMemberInviteRepository, "find_by_id", side_effect=lambda _id: dict(fake_col.doc)), \
         patch.object(TeamMemberInviteRouter.authz, "resolve_role_value", return_value="213"), \
         patch.object(TeamMemberInviteRouter.authz, "role_fits_group", return_value=({"value": "213"}, "")), \
         patch.object(TeamMemberInviteService.userRepository, "find_by_uid", return_value=[{"uid": USER_B, "email": "target@example.com"}]), \
         patch.object(TeamMemberInviteService.rolesRepository, "find_by_id", return_value={"_id": ObjectId(OID_ROLE), "value": "213"}), \
         patch.object(TeamMemberInviteService.UserRolesRepository, "insert"), \
         patch.object(TeamMemberInviteService, "_add_user_to_group"), \
         patch.object(TeamMemberInviteService, "_add_group_to_user"), \
         patch.object(TeamMemberInviteService.database, "db", {"TeamMemberInvite": fake_col}):
        res_ok = c_b.request("PUT", f"/team-member-invite/{OID_INV}/accept", json={})
    assert res_ok.status_code == 200


def test_team_invite_reject_spoofing_and_replay():
    c_b = _client(TeamMemberInviteRouter.teamMemberInviteRouter, user_state={"uid": USER_B})
    assert c_b.request("PUT", f"/team-member-invite/{OID_INV}/reject", json={"user_uid": USER_C}).status_code == 403

    fake_col = _InMemoryInviteCollection(_invite_doc())
    with patch.object(TeamMemberInviteService.teamMemberInviteRepository, "find_by_id", side_effect=lambda _id: dict(fake_col.doc)), \
         patch.object(TeamMemberInviteService.database, "db", {"TeamMemberInvite": fake_col}):
        first = c_b.request("PUT", f"/team-member-invite/{OID_INV}/reject", json={"user_uid": USER_B})
        second = c_b.request("PUT", f"/team-member-invite/{OID_INV}/reject", json={"user_uid": USER_B})
    assert first.status_code == 200
    assert second.status_code == 409


# ---------------------------------------------------------------------------
# 2. GroupConfigRouter (H7)
# ---------------------------------------------------------------------------


def test_group_config_read_and_write_authz():
    c_a = _client(GroupConfigRouter.groupConfigRouter, user_state={"uid": USER_A})
    c_b = _client(GroupConfigRouter.groupConfigRouter, user_state={"uid": USER_B})
    c_super = _client(GroupConfigRouter.groupConfigRouter, user_state={"uid": USER_SUPER, "super_admin": True})

    arm_payload = {"is_exclusive": False, "selected": []}
    sis_payload = {"is_exclusive": False, "selected": []}
    fake_cfg = MagicMock()
    fake_cfg.toJson.return_value = {"group_id": OID_A}

    with patch.object(group_auth, "user_belongs_to_group", side_effect=_membership_map({USER_A: {OID_A}, USER_B: {OID_B}})), \
         patch.object(group_auth, "is_group_owner", side_effect=lambda u, g: u == USER_A and g == OID_A), \
         patch.object(GroupConfigRouter.authz, "can", return_value=False), \
         patch.object(GroupConfigRouter.GroupConfigService, "get_by_group_id", return_value=fake_cfg), \
         patch.object(GroupConfigRouter.GroupConfigService, "upsert_armadoras", return_value=fake_cfg), \
         patch.object(GroupConfigRouter.GroupConfigService, "upsert_sistemas", return_value=fake_cfg):
        # 400 malformed OID
        assert c_a.get("/group-config/bad-oid").status_code == 400
        assert c_a.request("PUT", "/group-config/bad-oid/armadoras", json=arm_payload).status_code == 400
        assert c_a.request("PUT", "/group-config/bad-oid/sistemas", json=sis_payload).status_code == 400

        # 403 foreign tenant
        assert c_b.get(f"/group-config/{OID_A}").status_code == 403
        assert c_b.request("PUT", f"/group-config/{OID_A}/armadoras", json=arm_payload).status_code == 403
        assert c_b.request("PUT", f"/group-config/{OID_A}/sistemas", json=sis_payload).status_code == 403

        # 200 owner; non-member super_admin gets 403 (zero ambient bypass)
        assert c_a.get(f"/group-config/{OID_A}").status_code == 200
        assert c_a.request("PUT", f"/group-config/{OID_A}/armadoras", json=arm_payload).status_code == 200
        assert c_a.request("PUT", f"/group-config/{OID_A}/sistemas", json=sis_payload).status_code == 200
        assert c_super.request("PUT", f"/group-config/{OID_A}/armadoras", json=arm_payload).status_code == 403

    # Member without owner or store.edit_profile -> 403; with store.edit_profile -> 200
    c_member = _client(GroupConfigRouter.groupConfigRouter, user_state={"uid": "member-a"})
    with patch.object(group_auth, "user_belongs_to_group", return_value=True), \
         patch.object(group_auth, "is_group_owner", return_value=False), \
         patch.object(GroupConfigRouter.authz, "can", return_value=False):
        assert c_member.request("PUT", f"/group-config/{OID_A}/armadoras", json=arm_payload).status_code == 403
    with patch.object(group_auth, "user_belongs_to_group", return_value=True), \
         patch.object(group_auth, "is_group_owner", return_value=False), \
         patch.object(GroupConfigRouter.authz, "can", return_value=True), \
         patch.object(GroupConfigRouter.GroupConfigService, "upsert_sistemas", return_value=fake_cfg):
        assert c_member.request("PUT", f"/group-config/{OID_A}/sistemas", json=sis_payload).status_code == 200


# ---------------------------------------------------------------------------
# 3. PartRequest joins, reminders, search & build-filter
# ---------------------------------------------------------------------------


def test_join_seller_to_part_request_authz():
    c_unauth = _client(PartRequestRouter.partRequestRouter)
    assert c_unauth.request("PUT", "/partRequest/join_seller_to_part_request", json={"specific_order_uid": "ord-1", "new_seller_group_id": OID_D}).status_code == 401

    pr_doc = {
        "_id": ObjectId(OID_REQ),
        "creatorGroup": OID_A,
        "commissioner_group": OID_COMM,
        "subscribedSellers": [OID_B],
        "status": "Created",
    }
    memberships = {
        USER_A: {OID_A},
        USER_C: {OID_C},
        "user-d": {OID_D},
        "user-comm": {OID_COMM},
    }
    with patch.object(group_auth, "user_belongs_to_group", side_effect=_membership_map(memberships)), \
         patch.object(PartRequestService.partRequestRepository, "find", return_value=[pr_doc]), \
         patch.object(PartRequestService, "join_seller_to_part_request", return_value={"joined_ids": [OID_REQ], "full_ids": []}):
        # 400 invalid new_seller_group_id
        c_a = _client(PartRequestRouter.partRequestRouter, user_state={"uid": USER_A})
        assert c_a.request("PUT", "/partRequest/join_seller_to_part_request", json={"specific_order_uid": "ord-1", "new_seller_group_id": "bad"}).status_code == 400

        # 403 Store C trying to force-join Store D onto Store A's request
        c_c = _client(PartRequestRouter.partRequestRouter, user_state={"uid": USER_C})
        assert c_c.request("PUT", "/partRequest/join_seller_to_part_request", json={"specific_order_uid": "ord-1", "new_seller_group_id": OID_D}).status_code == 403

        # 200 Store D self-joining via share link
        c_d = _client(PartRequestRouter.partRequestRouter, user_state={"uid": "user-d"})
        assert c_d.request("PUT", "/partRequest/join_seller_to_part_request", json={"specific_order_uid": "ord-1", "new_seller_group_id": OID_D}).status_code == 200

        # 200 buyer (creatorGroup) inviting Store D
        assert c_a.request("PUT", "/partRequest/join_seller_to_part_request", json={"specific_order_uid": "ord-1", "new_seller_group_id": OID_D}).status_code == 200

        # 200 commissioner inviting Store D
        c_comm = _client(PartRequestRouter.partRequestRouter, user_state={"uid": "user-comm"})
        assert c_comm.request("PUT", "/partRequest/join_seller_to_part_request", json={"specific_order_uid": "ord-1", "new_seller_group_id": OID_D}).status_code == 200


def test_send_reminder_rejects_unsubscribed_and_derives_store_name_from_db():
    doc = {
        "_id": OID_REQ,
        "creatorGroup": OID_A,
        "commissioner_group": OID_COMM,
        "subscribedSellers": [OID_B],
        "subscribedFollowers": [],
        "status": "Created",
        "createdAt": datetime.now(timezone.utc) - timedelta(minutes=30),
    }
    c_a = _client(PartRequestRouter.partRequestRouter, user_state={"uid": USER_A}, group_selected=OID_A)
    c_c = _client(PartRequestRouter.partRequestRouter, user_state={"uid": USER_C}, group_selected=OID_C)

    with patch.object(group_auth, "user_belongs_to_group", side_effect=_membership_map({USER_A: {OID_A}, USER_C: {OID_C}})), \
         patch.object(PartRequestService.partRequestRepository, "find_one_by_id", return_value=doc), \
         patch.object(PartRequestService.groupRepository, "find_by_id", return_value={"_id": ObjectId(OID_A), "name": "Real DB Store"}), \
         patch.object(PartRequestService.partRequestRepository, "edit_part_request"), \
         patch.object(PartRequestService, "__format_part_request", return_value={"_id": OID_REQ}), \
         patch("app.services.notification_fanout.fanout_part_request_reminder", return_value=1) as fanout:
        # 403 foreign caller
        assert c_c.post(f"/partRequest/{OID_REQ}/send-reminder", json={"pending_group_ids": [OID_B], "store_name": "Evil"}).status_code == 403
        # 403 unsubscribed seller in pending_group_ids
        assert c_a.post(f"/partRequest/{OID_REQ}/send-reminder", json={"pending_group_ids": [OID_B, OID_D], "store_name": "Evil"}).status_code == 403
        fanout.assert_not_called()

        # 200 derives store_name from DB, ignores spoofed body text
        res = c_a.post(f"/partRequest/{OID_REQ}/send-reminder", json={"pending_group_ids": [OID_B], "store_name": "Phishing Name"})
        assert res.status_code == 200
        assert fanout.call_args.kwargs["store_name"] == "Real DB Store"
        assert fanout.call_args.kwargs["pending_group_ids"] == [OID_B]


def test_part_request_search_and_build_filter_are_scoped_to_group_selected():
    c_a = _client(PartRequestRouter.partRequestRouter, user_state={"uid": USER_A}, group_selected=OID_A)
    c_bad = _client(PartRequestRouter.partRequestRouter, user_state={"uid": USER_B}, group_selected=OID_A)

    with patch.object(group_auth, "user_belongs_to_group", side_effect=_membership_map({USER_A: {OID_A}, USER_B: {OID_B}})):
        assert c_bad.get("/partRequest/search/reduced?search_argument=faro").status_code == 403
        assert c_bad.get("/partRequest/filter/build-filter?prop_name=creatorGroup").status_code == 403

        with patch.object(PartRequestService.partRequestRepository, "search_reduced", return_value=[]) as sr:
            res = c_a.get("/partRequest/search/reduced?search_argument=faro")
            assert res.status_code == 200
            filt = sr.call_args[0][0]
            assert OID_A in str(filt)

        fake_pr_col = MagicMock()
        fake_pr_col.distinct.return_value = []
        with patch("app.config.database.db", {"PartRequests": fake_pr_col}):
            res2 = c_a.get("/partRequest/filter/build-filter?prop_name=vehicleInformation.maker")
            assert res2.status_code == 200
            distinct_filter = fake_pr_col.distinct.call_args[0][1]
            assert OID_A in str(distinct_filter)


# ---------------------------------------------------------------------------
# 4. NetworkRouter, ListsRouter, PreloadedFilters, RequestStatusByGroup, Chat, Whatsapp
# ---------------------------------------------------------------------------


def test_network_router_authz():
    c_a = _client(NetworkRouter.networkRouter, user_state={"uid": USER_A}, group_selected=OID_A)
    c_b = _client(NetworkRouter.networkRouter, user_state={"uid": USER_B}, group_selected=OID_B)

    invite_payload = {
        "user": USER_A,
        "userName": "Alice",
        "type": 1,
        "finalContactInfo": "+521234567890",
        "censusId": "c1",
        "creator_group": OID_A,
    }
    with patch.object(group_auth, "user_belongs_to_group", side_effect=_membership_map({USER_A: {OID_A}, USER_B: {OID_B}})), \
         patch.object(NetworkRouter.networkService, "sendNetworkInvitationMessage", return_value="inv-1"), \
         patch.object(NetworkRouter.networkService, "get_user_invites", return_value={"body": []}), \
         patch.object(NetworkRouter.networkService, "get_user_network", return_value={"invites": [], "lists": []}):
        assert c_b.post("/network/send-invite", json=invite_payload).status_code == 403
        assert c_a.post("/network/send-invite", json=invite_payload).status_code == 201

        assert c_b.get(f"/network/user-invites/{USER_A}").status_code == 403
        assert c_a.get(f"/network/user-invites/{USER_A}").status_code == 200

        assert c_b.get(f"/network/user-network?user_uid={USER_A}&group_id={OID_A}").status_code == 403
        assert c_a.get(f"/network/user-network?user_uid={USER_A}&group_id={OID_A}").status_code == 200


def test_lists_router_authz():
    c_a = _client(ListsRouter.listRouter, user_state={"uid": USER_A}, group_selected=OID_A)
    c_b = _client(ListsRouter.listRouter, user_state={"uid": USER_B}, group_selected=OID_B)
    list_doc = {"_id": ObjectId(OID_LIST), "group_id": OID_A, "user_uid": USER_A, "groups": [], "name": "Proveedores", "is_priority": False}
    list_payload = {"group_id": OID_A, "user_uid": USER_A, "groups": [], "name": "Proveedores", "is_priority": False}

    with patch.object(group_auth, "user_belongs_to_group", side_effect=_membership_map({USER_A: {OID_A}, USER_B: {OID_B}})), \
         patch.object(ListsService.listsRepository, "find", return_value=[list_doc]), \
         patch.object(ListsRouter.listService, "get_lists_by_user_and_group", return_value={"body": []}), \
         patch.object(ListsRouter.listService, "get_groups_from_lists", return_value=[]), \
         patch.object(ListsRouter.listService, "get_followers_list", return_value=[]), \
         patch.object(ListsRouter.listService, "update", return_value={"_id": OID_LIST}):
        assert c_b.get(f"/lists?userId={USER_A}&groupId={OID_A}").status_code == 403
        assert c_a.get(f"/lists?userId={USER_A}&groupId={OID_A}").status_code == 200

        assert c_b.get(f"/lists/groups-from-lists?group_id={OID_A}").status_code == 403
        assert c_a.get(f"/lists/groups-from-lists?group_id={OID_A}").status_code == 200

        assert c_b.get(f"/lists/get-followers-list?group_id={OID_A}").status_code == 403
        assert c_a.get(f"/lists/get-followers-list?group_id={OID_A}").status_code == 200

        assert c_b.request("PUT", f"/lists/{OID_LIST}", json=list_payload).status_code == 403
        assert c_a.request("PUT", f"/lists/{OID_LIST}", json={**list_payload, "group_id": OID_B}).status_code == 403
        assert c_a.request("PUT", f"/lists/{OID_LIST}", json=list_payload).status_code == 200

    with patch.object(ListsService.listsRepository, "find", return_value=[]):
        assert c_a.request("PUT", f"/lists/{OID_LIST}", json=list_payload).status_code == 404


def test_preloaded_filters_authz():
    c_a = _client(PreloadedFiltersRoutes.preloadedFiltersRouter, user_state={"uid": USER_A})
    c_b = _client(PreloadedFiltersRoutes.preloadedFiltersRouter, user_state={"uid": USER_B})
    payload = {"type": "multiple_offers", "values": {}, "user_uid": USER_A, "group_id": OID_A}
    fake_filter = MagicMock()
    fake_filter.toJson.return_value = {"_id": OID_FILTER, "group_id": OID_A}
    fake_col = MagicMock()
    fake_col.find_one.return_value = {"_id": ObjectId(OID_FILTER), "group_id": OID_A, "user_uid": USER_A}

    with patch.object(group_auth, "user_belongs_to_group", side_effect=_membership_map({USER_A: {OID_A}, USER_B: {OID_B}})), \
         patch.object(PreloadedFiltersRoutes.preloadedFilterService, "insert", return_value=fake_filter), \
         patch.object(PreloadedFiltersRoutes.preloadedFilterService, "delete", return_value=True), \
         patch("app.config.database.db", {"PreloadedFilters": fake_col}):
        assert c_b.post("/preloadedFilters", json=payload).status_code == 403
        assert c_a.post("/preloadedFilters", json=payload).status_code == 200

        assert c_b.request("DELETE", f"/preloadedFilters/{OID_FILTER}").status_code == 403
        assert c_a.request("DELETE", f"/preloadedFilters/{OID_FILTER}").status_code == 200
        assert c_a.request("DELETE", "/preloadedFilters/bad-oid").status_code == 400

    fake_col.find_one.return_value = None
    with patch("app.config.database.db", {"PreloadedFilters": fake_col}):
        assert c_a.request("DELETE", f"/preloadedFilters/{OID_FILTER}").status_code == 404


def test_request_status_by_group_returns_404_when_missing():
    c_a = _client(RequestStatusByGroupRoutes.requestStatusByGroupRouter, user_state={"uid": USER_A}, group_selected=OID_A)
    with patch.object(group_auth, "user_belongs_to_group", return_value=True), \
         patch.object(RequestStatusByGroupRoutes.GroupRepository, "find_by_id", return_value={"_id": ObjectId(OID_A), "is_callcenter": False}), \
         patch.object(RequestStatusByGroupRoutes.CallCenterConnectionRepository, "find_one", return_value=None), \
         patch.object(RequestStatusByGroupRoutes.RequestStatusByGroupRepository, "find_by_id", return_value=None):
        put_res = c_a.request("PUT", f"/requestStatusByGroup/{OID_STATUS}", json={"group_id": OID_A, "request_id": OID_REQ, "status": "Rejected"})
        del_res = c_a.request("DELETE", f"/requestStatusByGroup/{OID_STATUS}")
    assert put_res.status_code == 404
    assert del_res.status_code == 404


def test_chat_post_and_to_be_read_authz():
    c_a = _client(ChatRouter.chatRouter, user_state={"uid": USER_A}, group_selected=OID_A)
    c_b = _client(ChatRouter.chatRouter, user_state={"uid": USER_B}, group_selected=OID_B)
    chat_payload = {"requestId": OID_REQ, "groupId": OID_A, "messages": []}

    with patch.object(group_auth, "user_belongs_to_group", side_effect=_membership_map({USER_A: {OID_A}, USER_B: {OID_B}})), \
         patch.object(ChatRouter.chatService, "_assert_chat_entity_access") as assert_entity, \
         patch.object(ChatRouter.chatService, "insert", return_value={"_id": "c1"}), \
         patch.object(ChatRouter.chatService, "to_be_read_v2", return_value={}):
        assert c_b.post("/chat", json=chat_payload).status_code == 403
        assert c_a.post("/chat", json=chat_payload).status_code == 200
        assert_entity.assert_called_with(OID_REQ, "request", OID_A)

        assert c_b.post("/chat/to-be-read", json={"request_ids": [OID_REQ], "type": "request"}, headers={"groupselected": OID_A}).status_code == 403
        assert c_a.post("/chat/to-be-read", json={"request_ids": [OID_REQ], "type": "request"}, headers={"groupselected": OID_A}).status_code == 200


def test_whatsapp_status_requires_super_admin():
    from app.routers import AdminRouter

    # Public WhatsappRouter no longer mounts /whatsAppMessage/status/{sid}
    c_public = _client(WhatsappRouter.whatsAppRouter, user_state={"uid": USER_SUPER, "super_admin": True})
    assert c_public.get("/whatsAppMessage/status/SM123").status_code == 404

    # Moved to AdminRouter as /admin/whatsapp/status/{sid}
    c_unauth = _client(AdminRouter.adminRouter)
    c_user = _client(AdminRouter.adminRouter, user_state={"uid": USER_A})
    c_super = _client(AdminRouter.adminRouter, user_state={"uid": USER_SUPER, "super_admin": True})

    with patch("app.dependencies.super_admin._is_user_disabled", return_value=False), \
         patch("app.services.WhatsappService.WhatsappService.check_message_status", return_value={"status": "delivered"}):
        assert c_unauth.get("/admin/whatsapp/status/SM123").status_code == 401
        assert c_user.get("/admin/whatsapp/status/SM123").status_code == 403
        assert c_super.get("/admin/whatsapp/status/SM123").status_code == 200


# ---------------------------------------------------------------------------
# 5. Wave 2 Fix Wave C regressions (P0 #3, P1 #1/#4/#5/#6, P2)
# ---------------------------------------------------------------------------


def test_team_invite_non_public_fails_closed_when_caller_email_missing_or_blank():
    doc = _invite_doc(email="Target@Example.com", is_public=False)
    fake_col = _InMemoryInviteCollection(doc)

    # Missing Mongo user and no token email -> 403 (fail closed)
    c_no_email = _client(TeamMemberInviteRouter.teamMemberInviteRouter, user_state={"uid": USER_B})
    with patch.object(TeamMemberInviteRouter.teamMemberInviteRepository, "find_by_id", side_effect=lambda _id: dict(fake_col.doc)), \
         patch.object(TeamMemberInviteService.teamMemberInviteRepository, "find_by_id", side_effect=lambda _id: dict(fake_col.doc)), \
         patch.object(TeamMemberInviteRouter.authz, "resolve_role_value", return_value="213"), \
         patch.object(TeamMemberInviteRouter.authz, "role_fits_group", return_value=({"value": "213"}, "")), \
         patch.object(TeamMemberInviteService.userRepository, "find_by_uid", return_value=[]), \
         patch.object(TeamMemberInviteService.database, "db", {"TeamMemberInvite": fake_col}):
        res_missing = c_no_email.request("PUT", f"/team-member-invite/{OID_INV}/accept", json={})
    assert res_missing.status_code == 403

    # Blank Mongo email and no token email -> 403 (fail closed)
    with patch.object(TeamMemberInviteRouter.teamMemberInviteRepository, "find_by_id", side_effect=lambda _id: dict(fake_col.doc)), \
         patch.object(TeamMemberInviteService.teamMemberInviteRepository, "find_by_id", side_effect=lambda _id: dict(fake_col.doc)), \
         patch.object(TeamMemberInviteRouter.authz, "resolve_role_value", return_value="213"), \
         patch.object(TeamMemberInviteRouter.authz, "role_fits_group", return_value=({"value": "213"}, "")), \
         patch.object(TeamMemberInviteService.userRepository, "find_by_uid", return_value=[{"uid": USER_B, "email": "   "}]), \
         patch.object(TeamMemberInviteService.database, "db", {"TeamMemberInvite": fake_col}):
        res_blank = c_no_email.request("PUT", f"/team-member-invite/{OID_INV}/accept", json={})
    assert res_blank.status_code == 403

    # Missing Mongo user, matching Firebase token email -> 200
    c_token_ok = _client(
        TeamMemberInviteRouter.teamMemberInviteRouter,
        user_state={"uid": USER_B, "email": "target@example.com"},
    )
    with patch.object(TeamMemberInviteRouter.teamMemberInviteRepository, "find_by_id", side_effect=lambda _id: dict(fake_col.doc)), \
         patch.object(TeamMemberInviteService.teamMemberInviteRepository, "find_by_id", side_effect=lambda _id: dict(fake_col.doc)), \
         patch.object(TeamMemberInviteRouter.authz, "resolve_role_value", return_value="213"), \
         patch.object(TeamMemberInviteRouter.authz, "role_fits_group", return_value=({"value": "213"}, "")), \
         patch.object(TeamMemberInviteService.userRepository, "find_by_uid", return_value=[]), \
         patch.object(TeamMemberInviteService.rolesRepository, "find_by_id", return_value={"_id": ObjectId(OID_ROLE), "value": "213"}), \
         patch.object(TeamMemberInviteService.UserRolesRepository, "insert"), \
         patch.object(TeamMemberInviteService, "_add_user_to_group"), \
         patch.object(TeamMemberInviteService, "_add_group_to_user"), \
         patch.object(TeamMemberInviteService.database, "db", {"TeamMemberInvite": fake_col}):
        res_tok = c_token_ok.request("PUT", f"/team-member-invite/{OID_INV}/accept", json={})
    assert res_tok.status_code == 200

    # Token email mismatch even if Mongo email were spoofed -> 403
    doc_reject = _invite_doc(email="Target@Example.com", is_public=False)
    fake_col_reject = _InMemoryInviteCollection(doc_reject)
    c_token_bad = _client(
        TeamMemberInviteRouter.teamMemberInviteRouter,
        user_state={"uid": USER_B, "email": "attacker@evil.com"},
    )
    with patch.object(TeamMemberInviteService.teamMemberInviteRepository, "find_by_id", side_effect=lambda _id: dict(fake_col_reject.doc)), \
         patch.object(TeamMemberInviteService.userRepository, "find_by_uid", return_value=[{"uid": USER_B, "email": "target@example.com"}]), \
         patch.object(TeamMemberInviteService.database, "db", {"TeamMemberInvite": fake_col_reject}):
        res_reject_bad = c_token_bad.request("PUT", f"/team-member-invite/{OID_INV}/reject", json={})
    assert res_reject_bad.status_code == 403


def test_lists_post_and_create_enforce_tenant_and_pin_user_uid():
    c_unauth = _client(ListsRouter.listRouter)
    c_a = _client(ListsRouter.listRouter, user_state={"uid": USER_A}, group_selected=OID_A)
    c_b = _client(ListsRouter.listRouter, user_state={"uid": USER_B}, group_selected=OID_B)

    payload = {"group_id": OID_A, "user_uid": USER_C, "groups": [OID_D], "name": "Proveedores", "is_priority": False}

    assert c_unauth.post("/lists", json=payload).status_code == 401
    assert c_unauth.post("/lists/create", json=payload).status_code == 401

    with patch.object(group_auth, "user_belongs_to_group", side_effect=_membership_map({USER_A: {OID_A}, USER_B: {OID_B}})), \
         patch.object(ListsRouter.listService, "create_list", return_value={"body": OID_LIST}) as create_mock, \
         patch.object(ListsRouter.listService, "insert_list", return_value=OID_LIST) as insert_mock:
        # 400 invalid group_id
        assert c_a.post("/lists", json={**payload, "group_id": "bad-oid"}).status_code == 400
        assert c_a.post("/lists/create", json={**payload, "group_id": "bad-oid"}).status_code == 400

        # 403 foreign group_id
        assert c_b.post("/lists", json=payload).status_code == 403
        assert c_b.post("/lists/create", json=payload).status_code == 403
        create_mock.assert_not_called()
        insert_mock.assert_not_called()

        # 201 / 200 own group_id pins user_uid to caller_uid
        assert c_a.post("/lists", json=payload).status_code == 201
        assert create_mock.call_args[0][0].user_uid == USER_A
        assert c_a.post("/lists/create", json=payload).status_code == 200
        assert insert_mock.call_args[0][0].user_uid == USER_A


def test_request_status_by_group_get_enforces_tenant_scope():
    c_unauth = _client(RequestStatusByGroupRoutes.requestStatusByGroupRouter)
    c_a = _client(RequestStatusByGroupRoutes.requestStatusByGroupRouter, user_state={"uid": USER_A}, group_selected=OID_A)
    c_b = _client(RequestStatusByGroupRoutes.requestStatusByGroupRouter, user_state={"uid": USER_B}, group_selected=OID_B)
    c_comm = _client(RequestStatusByGroupRoutes.requestStatusByGroupRouter, user_state={"uid": "user-comm"}, group_selected=OID_COMM)
    c_super = _client(RequestStatusByGroupRoutes.requestStatusByGroupRouter, user_state={"uid": USER_SUPER, "super_admin": True})

    pr_doc = {"_id": ObjectId(OID_REQ), "creatorGroup": OID_A, "commissioner_group": OID_COMM}
    fake_status = RequestStatusByGroup(group_id=OID_A, request_id=OID_REQ, status=OfferStatus.rejected)

    assert c_unauth.get(f"/requestStatusByGroup?group_id={OID_A}&request_id={OID_REQ}").status_code == 401

    with patch.object(group_auth, "user_belongs_to_group", side_effect=_membership_map({USER_A: {OID_A}, USER_B: {OID_B}, "user-comm": {OID_COMM}})), \
         patch.object(RequestStatusByGroupRoutes.PartRequestRepository, "find_one_by_id", return_value=pr_doc), \
         patch.object(RequestStatusByGroupRoutes.RequestStatusByGroupService, "find_by_group_and_request_id", return_value=fake_status):
        assert c_a.get("/requestStatusByGroup?group_id=bad-oid").status_code == 400
        assert c_a.get(f"/requestStatusByGroup?group_id={OID_A}&request_id=bad-oid").status_code == 400
        assert c_b.get(f"/requestStatusByGroup?group_id={OID_A}&request_id={OID_REQ}").status_code == 403
        assert c_a.get("/requestStatusByGroup").status_code == 403
        assert c_b.get(f"/requestStatusByGroup?request_id={OID_REQ}").status_code == 403

        assert c_a.get(f"/requestStatusByGroup?group_id={OID_A}&request_id={OID_REQ}").status_code == 200
        assert c_a.get(f"/requestStatusByGroup?request_id={OID_REQ}").status_code == 200
        assert c_comm.get(f"/requestStatusByGroup?request_id={OID_REQ}").status_code == 200
        assert c_super.get("/requestStatusByGroup").status_code == 403


def test_chat_entity_validation_send_read_and_to_be_read_filtering():
    from app.services import ChatService

    OID_CHAT = "64b7f0f0f0f0f0f0f0f00888"
    OID_REQ_FOREIGN = "64b7f0f0f0f0f0f0f0f00999"

    c_a = _client(ChatRouter.chatRouter, user_state={"uid": USER_A}, group_selected=OID_A)
    c_b = _client(ChatRouter.chatRouter, user_state={"uid": USER_B}, group_selected=OID_B)

    own_pr = {
        "_id": ObjectId(OID_REQ),
        "creatorGroup": OID_A,
        "subscribedSellers": [],
        "subscribedFollowers": [],
    }
    foreign_pr = {
        "_id": ObjectId(OID_REQ_FOREIGN),
        "creatorGroup": OID_C,
        "subscribedSellers": [],
        "subscribedFollowers": [],
    }
    chat_doc = {
        "_id": ObjectId(OID_CHAT),
        "requestId": OID_REQ,
        "groupId": OID_A,
        "createdAt": datetime.now(timezone.utc),
        "updatedAt": datetime.now(timezone.utc),
        "messages": [],
    }
    msg_payload = {
        "chatId": OID_CHAT,
        "type": "text",
        "groupId": OID_B,
        "senderId": USER_B,
        "content": "intrusion",
        "metaData": {"groupName": "B", "senderName": "Bob"},
    }

    with patch.object(group_auth, "user_belongs_to_group", side_effect=_membership_map({USER_A: {OID_A}, USER_B: {OID_B}})), \
         patch.object(ChatService.partRequestRepository, "find_one_by_id", side_effect=lambda rid: own_pr if rid == OID_REQ else foreign_pr), \
         patch.object(ChatService.chatRepository, "find_by_id", return_value=chat_doc), \
         patch.object(ChatService.chatRepository, "find", return_value=[chat_doc]), \
         patch.object(ChatService.chatRepository, "update_chat") as update_mock, \
         patch.object(ChatService, "_publish_message_event"), \
         patch.object(ChatService.realtime_bus, "signal_chat_unread"):
        # Malformed requestId on POST /chat -> 400
        bad_chat = {"requestId": "not-an-oid", "groupId": OID_A, "messages": []}
        assert c_a.post("/chat", json=bad_chat).status_code == 400

        # Malformed order entity_id -> 400
        with pytest.raises(HTTPException) as exc:
            ChatService._assert_chat_entity_access("not-an-oid", "order", OID_A)
        assert exc.value.status_code == 400

        # Foreign store sending message or reading messages -> 403
        assert c_b.post(f"/chat/send-message/{OID_CHAT}", json=msg_payload, headers={"groupselected": OID_B}).status_code == 403
        assert c_b.post(f"/chat/read-messages?id={OID_REQ}&type=request", headers={"groupselected": OID_B}).status_code == 403
        update_mock.assert_not_called()

        # Authorized store sending & reading -> 200
        own_msg = {**msg_payload, "groupId": OID_A, "senderId": USER_A, "content": "hi"}
        assert c_a.post(f"/chat/send-message/{OID_CHAT}", json=own_msg, headers={"groupselected": OID_A}).status_code == 200
        assert c_a.post(f"/chat/read-messages?id={OID_REQ}&type=request", headers={"groupselected": OID_A}).status_code == 200
        assert update_mock.call_count == 2

    # POST /chat/to-be-read filters out foreign request IDs before calling unread_by_chat
    with patch.object(group_auth, "user_belongs_to_group", side_effect=_membership_map({USER_A: {OID_A}})), \
         patch.object(ChatService.partRequestRepository, "find", return_value=[own_pr, foreign_pr]), \
         patch.object(ChatService.chatRepository, "unread_by_chat", return_value=[(OID_REQ, 3)]) as unread_mock:
        res = c_a.post(
            "/chat/to-be-read",
            json={"request_ids": [OID_REQ, OID_REQ_FOREIGN], "type": "request"},
            headers={"groupselected": OID_A},
        )
        assert res.status_code == 200
        assert unread_mock.call_args[0][0] == [OID_REQ]
        data = res.json()["body"]
        assert data[OID_REQ] == 3
        assert data[OID_REQ_FOREIGN] == 0

    # POST /chat/to-be-read filters out foreign order IDs as well
    own_order = {"_id": ObjectId(OID_ORDER), "part_request": own_pr, "offer": {"group_id": OID_D}}
    foreign_order = {"_id": ObjectId(OID_STATUS), "part_request": foreign_pr, "offer": {"group_id": OID_C}}
    with patch.object(group_auth, "user_belongs_to_group", side_effect=_membership_map({USER_A: {OID_A}})), \
         patch.object(ChatService.orderRepository, "aggregate", return_value=[own_order, foreign_order]), \
         patch.object(ChatService.chatRepository, "unread_by_chat", return_value=[(OID_ORDER, 2)]) as unread_order_mock:
        res_ord = c_a.post(
            "/chat/to-be-read",
            json={"request_ids": [OID_ORDER, OID_STATUS], "type": "order"},
            headers={"groupselected": OID_A},
        )
        assert res_ord.status_code == 200
        assert unread_order_mock.call_args[0][0] == [OID_ORDER]
        ord_data = res_ord.json()["body"]
        assert ord_data[OID_ORDER] == 2
        assert ord_data[OID_STATUS] == 0


def test_build_filter_preserves_400_for_empty_prop_name():
    with pytest.raises(HTTPException) as exc:
        PartRequestService.build_filter("", OID_A)
    assert exc.value.status_code == 400
    assert "prop_name" in exc.value.detail


def test_preloaded_filters_get_rejects_bare_query():
    c_a = _client(PreloadedFiltersRoutes.preloadedFiltersRouter, user_state={"uid": USER_A})
    c_super = _client(PreloadedFiltersRoutes.preloadedFiltersRouter, user_state={"uid": USER_SUPER, "super_admin": True})

    with patch.object(group_auth, "user_belongs_to_group", side_effect=_membership_map({USER_A: {OID_A}})), \
         patch.object(PreloadedFiltersRoutes.preloadedFilterService, "find_by_user_group_type", return_value=None):
        assert c_a.get("/preloadedFilters").status_code == 403
        assert c_a.get(f"/preloadedFilters?group_id={OID_A}").status_code == 200
        assert c_a.get(f"/preloadedFilters?user_uid={USER_A}").status_code == 200
        assert c_super.get("/preloadedFilters").status_code == 403
