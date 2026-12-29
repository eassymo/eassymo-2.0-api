"""Hardening tests for Commissioner routers authz, offer acceptance, two-way unlink, filters, and decision_check."""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from bson import ObjectId
from fastapi import FastAPI, HTTPException, Request

from app.authz import grant_keys
from app.dependencies import associate_auth, group_auth
from app.routers import (
    CommissionerFilterRoutes,
    CommissionerInviteRoutes,
    CommissionerRoutes,
)
from app.schemas.CommissionerInvite import CommissionerInviteStatus
from app.schemas.Notification import Notification, NotificationType
from app.schemas.Offer import Offer, OfferStatus
from app.services import (
    CommissionerFiltersService,
    CommissionerInviteListsSync,
    CommissionerInviteService,
    CommissionerService,
    decision_check as dc,
)
from tests.asgi_client import AsgiClient


OID_COMM = str(ObjectId())
OID_WORKSHOP = str(ObjectId())
OID_FOREIGN = str(ObjectId())
OID_SELLER = str(ObjectId())
OID_OFFER_1 = str(ObjectId())
OID_OFFER_2 = str(ObjectId())
OID_OFFER_3 = str(ObjectId())
OID_REQUEST = str(ObjectId())
OID_ORDER = str(ObjectId())
OID_INVITE = str(ObjectId())
OID_CENSUS = str(ObjectId())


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


def _make_offer_doc(
    offer_id: str,
    *,
    request_id: str = OID_REQUEST,
    group_id: str = OID_SELLER,
    price: float = 500.0,
    status: str = OfferStatus.pending_approval.value,
    commissioner_price=None,
    brand: str = "Bosch",
):
    return {
        "_id": offer_id,
        "request_id": request_id,
        "user_uid": "seller-user-1",
        "group_id": group_id,
        "brand": brand,
        "guarantee": "30 dias",
        "price": price,
        "unit_of_measure": "pieza",
        "internalComments": "",
        "publicComments": "",
        "status": status,
        "commissioner_price": commissioner_price,
    }


def _make_part_request_doc(
    request_id: str = OID_REQUEST,
    *,
    creator_group: str = OID_WORKSHOP,
    commissioner_group: str = OID_COMM,
    part_name: str = "Balatas delanteras",
    maker: str = "Nissan",
    model: str = "Versa",
    year: str = "2020",
):
    return {
        "_id": request_id,
        "specific_order_uid": "spec-1",
        "creatorUser": "buyer-u1",
        "creatorGroup": creator_group,
        "commissioner_group": commissioner_group,
        "subscribedSellers": [OID_SELLER],
        "vehicleId": "veh-1",
        "part": {"tipoParteDescripcion": part_name},
        "vehicleInformation": {
            "group": creator_group,
            "user": "buyer-u1",
            "maker": maker,
            "model": model,
            "subModel": "Advance",
            "year": year,
        },
        "status": "Created",
    }


def _make_invite_doc(
    invite_id: str = OID_INVITE,
    *,
    commissioner_group_id: str = OID_COMM,
    invited_group_id: str = OID_WORKSHOP,
    status: str = "ACCEPTED",
    initiating_user_uid: str = "comm-user-1",
):
    now = datetime.now(timezone.utc)
    return {
        "_id": ObjectId(invite_id),
        "commissioner_group_id": commissioner_group_id,
        "commissioner_group_name": "Comisionista Norte",
        "initiating_user_uid": initiating_user_uid,
        "invited_group_id": invited_group_id,
        "invited_group_name": "Taller Central",
        "census_id": OID_CENSUS,
        "created_at": now,
        "updated_at": now,
        "status": status,
        "status_history": [{"status": status, "timestamp": now}],
    }


# ---------------------------------------------------------------------------
# 1. Router Authz (ASGI) — CommissionerRoutes, CommissionerFilterRoutes, CommissionerInviteRoutes
# ---------------------------------------------------------------------------


class TestCommissionerReadRoutesAuthz:
    @pytest.mark.parametrize(
        "router,path_tpl,service_mod,service_fn,service_return",
        [
            (
                CommissionerRoutes.commissionerRouter,
                "/commissioner/{cid}/offers",
                CommissionerRoutes.commissionerService,
                "get_commissioner_offers",
                [],
            ),
            (
                CommissionerRoutes.commissionerRouter,
                "/commissioner/{cid}/orders",
                CommissionerRoutes.commissionerService,
                "get_commissioner_orders",
                [],
            ),
            (
                CommissionerFilterRoutes.commisionerFilterRouter,
                "/commissioner-filters/{cid}",
                CommissionerFilterRoutes.commissionerFilterService,
                "build_commissioner_offer_filters",
                [],
            ),
        ],
    )
    def test_read_routes_enforce_401_400_403_200_and_super_admin(
        self, monkeypatch, router, path_tpl, service_mod, service_fn, service_return
    ):
        monkeypatch.setenv("AUTHZ_READ_SCOPE_MODE", "enforce")

        # 400 malformed ObjectId
        app_member = _build_app(router, user_state={"uid": "u-1", "super_admin": False})
        assert AsgiClient(app_member).get(path_tpl.format(cid="not-an-oid")).status_code == 400

        # 401 unauthenticated
        app_unauth = _build_app(router, user_state=None)
        with patch.object(service_mod, service_fn, return_value=service_return):
            assert AsgiClient(app_unauth).get(path_tpl.format(cid=OID_COMM)).status_code == 401

        # 403 foreign tenant (status code preserved, NOT turned into 400/500)
        with (
            patch.object(group_auth, "user_belongs_to_group", return_value=False),
            patch.object(service_mod, service_fn, return_value=service_return),
        ):
            assert AsgiClient(app_member).get(path_tpl.format(cid=OID_FOREIGN)).status_code == 403

        # 200 own group member
        with (
            patch.object(group_auth, "user_belongs_to_group", side_effect=lambda u, g: g == OID_COMM),
            patch.object(service_mod, service_fn, return_value=service_return),
        ):
            assert AsgiClient(app_member).get(path_tpl.format(cid=OID_COMM)).status_code == 200

        # Non-member super_admin gets 403 (zero ambient bypass)
        app_admin = _build_app(router, user_state={"uid": "admin-1", "super_admin": True})
        with patch.object(group_auth, "user_belongs_to_group", return_value=False), \
             patch.object(service_mod, service_fn, return_value=service_return):
            assert AsgiClient(app_admin).get(path_tpl.format(cid=OID_FOREIGN)).status_code == 403


class TestCommissionerAcceptOfferRouteAuthz:
    def test_accept_offer_validates_membership_and_payload(self):
        # 401 unauthenticated
        app_unauth = _build_app(CommissionerRoutes.commissionerRouter, user_state=None, group_selected=OID_COMM)
        res = AsgiClient(app_unauth).post(
            "/commissioner/accept-offer",
            json={"offer_id": OID_OFFER_1, "new_price": 750},
        )
        assert res.status_code == 401

        # 403 caller does not belong to groupSelected
        app_member = _build_app(
            CommissionerRoutes.commissionerRouter,
            user_state={"uid": "u-1", "super_admin": False},
            group_selected=OID_FOREIGN,
        )
        with patch.object(group_auth, "user_belongs_to_group", return_value=False):
            res = AsgiClient(app_member).post(
                "/commissioner/accept-offer",
                json={"offer_id": OID_OFFER_1, "new_price": 750},
            )
            assert res.status_code == 403

        # 400 malformed offer_id / missing new_price
        app_comm = _build_app(
            CommissionerRoutes.commissionerRouter,
            user_state={"uid": "u-1", "super_admin": False},
            group_selected=OID_COMM,
        )
        with patch.object(group_auth, "user_belongs_to_group", return_value=True):
            assert (
                AsgiClient(app_comm)
                .post("/commissioner/accept-offer", json={"offer_id": "bad-oid", "new_price": 750})
                .status_code
                == 400
            )
            assert (
                AsgiClient(app_comm)
                .post("/commissioner/accept-offer", json={"offer_id": OID_OFFER_1})
                .status_code
                == 400
            )

        # 200 happy path
        with (
            patch.object(group_auth, "user_belongs_to_group", return_value=True),
            patch.object(
                CommissionerRoutes.commissionerService,
                "accept_commissioner_offer",
                return_value={"status": "Selected", "offerId": OID_OFFER_1, "orderId": OID_ORDER},
            ) as mock_accept,
        ):
            res = AsgiClient(app_comm).post(
                "/commissioner/accept-offer",
                json={"offer_id": OID_OFFER_1, "new_price": 750},
                headers={"Authorization": "Bearer tok-123"},
            )
            assert res.status_code == 200
            mock_accept.assert_called_once()


class TestCommissionerInviteRoutesAuthz:
    def test_list_invites_per_record_authz_and_mixed_own_foreign_denial(self, monkeypatch):
        monkeypatch.setenv("AUTHZ_READ_SCOPE_MODE", "enforce")
        app_member = _build_app(
            CommissionerInviteRoutes.commissionerInviteRouter,
            user_state={"uid": "u-1", "super_admin": False},
            group_selected=None,
        )
        client = AsgiClient(app_member)

        # 400 when neither query param nor groupSelected is provided
        assert client.get("/commissioner-invites").status_code == 400

        # 400 malformed ObjectId
        assert client.get("/commissioner-invites?commissioner_group_id=bad-oid").status_code == 400
        assert client.get("/commissioner-invites?invited_group_id=bad-oid").status_code == 400

        # 401 unauthenticated
        app_unauth = _build_app(CommissionerInviteRoutes.commissionerInviteRouter, user_state=None)
        assert AsgiClient(app_unauth).get(f"/commissioner-invites?commissioner_group_id={OID_COMM}").status_code == 401

        # 403 foreign tenant
        with (
            patch.object(group_auth, "user_belongs_to_group", return_value=False),
            patch.object(CommissionerInviteRoutes.commissionerInviteService, "list_invites", return_value=[]),
        ):
            assert client.get(f"/commissioner-invites?commissioner_group_id={OID_FOREIGN}").status_code == 403

        # 403 mixed [own, foreign] records — per-record check MUST reject (never unioned!)
        own_rec = {"_id": OID_INVITE, "commissioner_group_id": OID_COMM, "invited_group_id": OID_WORKSHOP}
        foreign_rec = {"_id": str(ObjectId()), "commissioner_group_id": OID_FOREIGN, "invited_group_id": OID_SELLER}
        with (
            patch.object(group_auth, "user_belongs_to_group", side_effect=lambda u, g: g == OID_COMM),
            patch.object(
                CommissionerInviteRoutes.commissionerInviteService,
                "list_invites",
                return_value=[own_rec, foreign_rec],
            ),
        ):
            assert client.get(f"/commissioner-invites?commissioner_group_id={OID_COMM}").status_code == 403

        # 200 own records only
        with (
            patch.object(group_auth, "user_belongs_to_group", side_effect=lambda u, g: g == OID_COMM),
            patch.object(
                CommissionerInviteRoutes.commissionerInviteService,
                "list_invites",
                return_value=[own_rec],
            ),
        ):
            assert client.get(f"/commissioner-invites?commissioner_group_id={OID_COMM}").status_code == 200

    def test_get_invite_by_id_enforces_400_401_403_200_and_super_admin(self, monkeypatch):
        monkeypatch.setenv("AUTHZ_READ_SCOPE_MODE", "enforce")
        invite_json = {
            "_id": OID_INVITE,
            "commissioner_group_id": OID_COMM,
            "invited_group_id": OID_WORKSHOP,
            "status": "PENDING",
        }

        # 400 malformed ObjectId
        app_member = _build_app(
            CommissionerInviteRoutes.commissionerInviteRouter,
            user_state={"uid": "u-1", "super_admin": False},
            group_selected=OID_WORKSHOP,
        )
        assert AsgiClient(app_member).get("/commissioner-invites/not-an-oid").status_code == 400

        # 401 unauthenticated
        app_unauth = _build_app(CommissionerInviteRoutes.commissionerInviteRouter, user_state=None)
        assert AsgiClient(app_unauth).get(f"/commissioner-invites/{OID_INVITE}").status_code == 401

        # 403 foreign caller even with forged groupSelected header matching invited_group_id
        with (
            patch.object(
                CommissionerInviteRoutes.commissionerInviteService,
                "find_by_id_public",
                return_value=invite_json,
            ),
            patch.object(group_auth, "user_belongs_to_group", return_value=False),
        ):
            assert AsgiClient(app_member).get(f"/commissioner-invites/{OID_INVITE}").status_code == 403

        # 200 own member
        with (
            patch.object(
                CommissionerInviteRoutes.commissionerInviteService,
                "find_by_id_public",
                return_value=invite_json,
            ),
            patch.object(group_auth, "user_belongs_to_group", side_effect=lambda u, g: g == OID_WORKSHOP),
        ):
            assert AsgiClient(app_member).get(f"/commissioner-invites/{OID_INVITE}").status_code == 200

        # Non-member super_admin gets 403 (zero ambient bypass)
        app_admin = _build_app(
            CommissionerInviteRoutes.commissionerInviteRouter,
            user_state={"uid": "admin-1", "super_admin": True},
        )
        with patch.object(group_auth, "user_belongs_to_group", return_value=False), \
             patch.object(
                 CommissionerInviteRoutes.commissionerInviteService,
                 "find_by_id_public",
                 return_value=invite_json,
             ):
            assert AsgiClient(app_admin).get(f"/commissioner-invites/{OID_INVITE}").status_code == 403

    def test_write_invite_routes_enforce_membership_objectid_and_grant_modes(self, monkeypatch):
        app_comm = _build_app(
            CommissionerInviteRoutes.commissionerInviteRouter,
            user_state={"uid": "u-1", "super_admin": False},
            group_selected=OID_COMM,
        )
        client = AsgiClient(app_comm)

        # ASSOC_GRANT_MODE=enforce denies when grant missing
        monkeypatch.setenv("ASSOC_GRANT_MODE", "enforce")
        with (
            patch.object(group_auth, "user_belongs_to_group", return_value=True),
            patch.object(associate_auth.authz, "effective_grants", return_value=set()),
        ):
            assert client.post("/commissioner-invites", json={"census_id": OID_CENSUS}).status_code == 403
            assert (
                client.post("/commissioner-invites/revoke-accepted", json={"invited_group_id": OID_WORKSHOP}).status_code
                == 403
            )
            assert (
                client.request("PATCH", f"/commissioner-invites/{OID_INVITE}/respond", json={"status": "ACCEPTED"}).status_code
                == 403
            )

        # Valid grant + malformed ObjectId -> 400
        with (
            patch.object(group_auth, "user_belongs_to_group", return_value=True),
            patch.object(
                associate_auth.authz,
                "effective_grants",
                return_value={grant_keys.STORE_MANAGE_COMMISSIONERS},
            ),
        ):
            assert client.post("/commissioner-invites", json={"census_id": "bad-oid"}).status_code == 400
            assert (
                client.request("PATCH", "/commissioner-invites/bad-oid/respond", json={"status": "ACCEPTED"}).status_code
                == 400
            )
            assert (
                client.post("/commissioner-invites/revoke-accepted", json={"commissioner_group_id": "bad-oid"}).status_code
                == 400
            )

        # ASSOC_GRANT_MODE=log_only allows missing grant and calls service
        monkeypatch.setenv("ASSOC_GRANT_MODE", "log_only")
        with (
            patch.object(group_auth, "user_belongs_to_group", return_value=True),
            patch.object(associate_auth.authz, "effective_grants", return_value=set()),
            patch.object(
                CommissionerInviteRoutes.commissionerInviteService,
                "create_invite",
                return_value={"inviteId": OID_INVITE},
            ),
        ):
            assert client.post("/commissioner-invites", json={"census_id": OID_CENSUS}).status_code == 200


# ---------------------------------------------------------------------------
# 2. Review Focus #2 — CommissionerService.accept_commissioner_offer
# ---------------------------------------------------------------------------


class TestAcceptCommissionerOfferHardening:
    def test_accepting_one_of_three_offers_leaves_siblings_clean_and_notifies_once(self):
        winning = _make_offer_doc(OID_OFFER_1, price=500.0, status=OfferStatus.pending_approval.value)
        sibling_active = _make_offer_doc(OID_OFFER_2, price=600.0, status=OfferStatus.pending_approval.value)
        sibling_no_stock = _make_offer_doc(OID_OFFER_3, price=700.0, status=OfferStatus.no_inventory.value)
        part_request_doc = _make_part_request_doc()
        order_doc = {
            "_id": OID_ORDER,
            "offer": {**winning, "status": OfferStatus.selected.value, "commissioner_price": 650.0},
            "part_request": part_request_doc,
            "status": "WAITING_FOR_CONFIRMATION",
            "creator_user": "buyer-u1",
            "group": OID_WORKSHOP,
        }

        edited_calls = []

        def fake_edit_offer(oid, offer_obj):
            edited_calls.append((oid, offer_obj.status, offer_obj.commissioner_price))
            return {"_id": oid}

        sent_notifications = []

        with (
            patch.object(CommissionerService.offerRepository, "find_offer_by_id", return_value=winning),
            patch.object(CommissionerService.partRequestRepository, "find_by_id", return_value=[part_request_doc]),
            patch.object(
                CommissionerService.groupRepository,
                "find_by_id",
                return_value={"_id": OID_COMM, "name": "Comisionista Norte", "is_commissioner": True},
            ),
            patch.object(
                CommissionerService.offerRepository,
                "find",
                return_value=[winning, sibling_active, sibling_no_stock],
            ),
            patch.object(CommissionerService.offerService, "edit_offer", side_effect=fake_edit_offer),
            patch.object(CommissionerService.offerService, "change_offer_status") as mock_change_status,
            patch.object(CommissionerService.orderRepository, "find_one", return_value=order_doc),
            patch.object(
                CommissionerService.groupRepository,
                "find_users_by_group_id",
                return_value={"users": ["buyer-u1"]},
            ),
            patch.object(
                CommissionerService,
                "send_notification",
                side_effect=lambda notif, tok: sent_notifications.append(notif),
            ),
        ):
            result = CommissionerService.accept_commissioner_offer(
                OID_OFFER_1, user_token="tok", group_selected=OID_COMM, new_price=650.0
            )

        assert result == {"status": OfferStatus.selected.value, "offerId": OID_OFFER_1, "orderId": OID_ORDER}

        # Winning offer updated with commissioner_price=650 while staying Pending_Approval before change_offer_status
        win_edits = [c for c in edited_calls if c[0] == OID_OFFER_1]
        assert len(win_edits) == 1
        assert win_edits[0][1] == OfferStatus.pending_approval
        assert win_edits[0][2] == 650.0

        # Active sibling transitioned to Rejected WITHOUT touching its commissioner_price
        sib_edits = [c for c in edited_calls if c[0] == OID_OFFER_2]
        assert len(sib_edits) == 1
        assert sib_edits[0][1] == OfferStatus.rejected
        assert sib_edits[0][2] is None

        # Inactive sibling (No_Inventory) untouched
        assert not [c for c in edited_calls if c[0] == OID_OFFER_3]

        # change_offer_status called once to select winning offer
        mock_change_status.assert_called_once_with(
            OID_REQUEST, offer_id=OID_OFFER_1, status=OfferStatus.selected.value, user_token="tok"
        )

        # Only buyer (origin group) receives commissioner-selected notification here; seller NOT double-notified
        assert len(sent_notifications) == 1
        assert sent_notifications[0].ownerGroup == OID_WORKSHOP
        assert sent_notifications[0].type == NotificationType.OFFER_SELECTED_BY_COMMISSIONER_TO_ORIGIN_GROUP

    def test_accept_offer_leaves_unsent_pending_changes_drafts_untouched(self):
        draft_oid = str(ObjectId())
        winning = _make_offer_doc(OID_OFFER_1, price=244.0, status=OfferStatus.pending_approval.value)
        unsent_draft = _make_offer_doc(draft_oid, price=244.0, status=OfferStatus.pending_changes.value)
        part_request_doc = _make_part_request_doc()
        order_doc = {
            "_id": OID_ORDER,
            "offer": winning,
            "part_request": part_request_doc,
            "status": "WAITING_FOR_CONFIRMATION",
            "creator_user": "buyer-u1",
            "group": OID_WORKSHOP,
        }
        edited_ids = []

        with (
            patch.object(CommissionerService.offerRepository, "find_offer_by_id", return_value=winning),
            patch.object(CommissionerService.partRequestRepository, "find_by_id", return_value=[part_request_doc]),
            patch.object(
                CommissionerService.groupRepository,
                "find_by_id",
                return_value={"_id": OID_COMM, "name": "Comisionista Ian", "is_commissioner": True},
            ),
            patch.object(
                CommissionerService.offerRepository,
                "find",
                return_value=[winning, unsent_draft],
            ),
            patch.object(
                CommissionerService.offerService,
                "edit_offer",
                side_effect=lambda oid, obj: edited_ids.append((oid, obj.status)),
            ),
            patch.object(CommissionerService.offerService, "change_offer_status"),
            patch.object(CommissionerService.orderRepository, "find_one", return_value=order_doc),
            patch.object(
                CommissionerService.groupRepository,
                "find_users_by_group_id",
                return_value={"users": ["buyer-u1"]},
            ),
            patch.object(CommissionerService, "send_notification"),
        ):
            CommissionerService.accept_commissioner_offer(
                OID_OFFER_1, user_token="tok", group_selected=OID_COMM, new_price=300.0
            )

        assert not [c for c in edited_ids if c[0] == draft_oid]

    @pytest.mark.parametrize(
        "bad_status",
        [
            OfferStatus.selected.value,
            OfferStatus.rejected.value,
            OfferStatus.no_inventory.value,
            OfferStatus.workshop_approval_pending.value,
            OfferStatus.pending_changes.value,
        ],
    )
    def test_accept_offer_rejects_already_settled_status_with_409(self, bad_status):
        offer_doc = _make_offer_doc(OID_OFFER_1, price=500.0, status=bad_status)
        part_request_doc = _make_part_request_doc()
        with (
            patch.object(CommissionerService.offerRepository, "find_offer_by_id", return_value=offer_doc),
            patch.object(CommissionerService.partRequestRepository, "find_by_id", return_value=[part_request_doc]),
        ):
            with pytest.raises(HTTPException) as exc:
                CommissionerService.accept_commissioner_offer(
                    OID_OFFER_1, user_token="tok", group_selected=OID_COMM, new_price=650.0
                )
            assert exc.value.status_code == 409

    def test_accept_offer_raises_500_when_order_missing_after_select(self):
        winning = _make_offer_doc(OID_OFFER_1, price=500.0, status=OfferStatus.pending_approval.value)
        part_request_doc = _make_part_request_doc()
        with (
            patch.object(CommissionerService.offerRepository, "find_offer_by_id", return_value=winning),
            patch.object(CommissionerService.partRequestRepository, "find_by_id", return_value=[part_request_doc]),
            patch.object(
                CommissionerService.groupRepository,
                "find_by_id",
                return_value={"_id": OID_COMM, "name": "Comisionista Norte", "is_commissioner": True},
            ),
            patch.object(CommissionerService.offerRepository, "find", return_value=[winning]),
            patch.object(CommissionerService.offerService, "edit_offer", return_value={"_id": OID_OFFER_1}),
            patch.object(CommissionerService.offerService, "change_offer_status"),
            patch.object(CommissionerService.orderRepository, "find_one", return_value=None),
        ):
            with pytest.raises(HTTPException) as exc:
                CommissionerService.accept_commissioner_offer(
                    OID_OFFER_1, user_token="tok", group_selected=OID_COMM, new_price=650.0
                )
            assert exc.value.status_code == 500


# ---------------------------------------------------------------------------
# 3. Two-Way Revocation, Multi-User Comisionables Sync & No-Orphan Create Invite
# ---------------------------------------------------------------------------


class TestCommissionerInviteHardening:
    def _fake_request(self, uid: str, group_selected: str):
        state = SimpleNamespace(user={"uid": uid}, groupSelected=group_selected)
        state._state = {"user": {"uid": uid}, "groupSelected": group_selected}
        return SimpleNamespace(
            state=state,
            headers={"Authorization": "Bearer tok-1"},
        )

    def test_create_invite_checks_target_users_before_insert_no_orphan(self):
        req = self._fake_request("comm-u1", OID_COMM)
        with (
            patch.object(
                CommissionerInviteService.groupRepository,
                "find_by_id",
                side_effect=lambda gid: {
                    OID_COMM: {"_id": OID_COMM, "name": "Comisionista Norte", "is_commissioner": True},
                    OID_WORKSHOP: {"_id": OID_WORKSHOP, "name": "Taller Sin Usuarios", "is_commissioner": False},
                }.get(gid),
            ),
            patch.object(
                CommissionerInviteService.censusRepository,
                "find_by_id",
                return_value={"_id": OID_CENSUS, "group_reference_id": OID_WORKSHOP},
            ),
            patch.object(CommissionerInviteService.commissionerInviteRepository, "find_recent_pair_any_status", return_value=None),
            patch.object(
                CommissionerInviteService.groupRepository,
                "find_users_by_group_id",
                return_value={"users": []},
            ),
            patch.object(CommissionerInviteService.commissionerInviteRepository, "insert") as mock_insert,
        ):
            with pytest.raises(HTTPException) as exc:
                CommissionerInviteService.create_invite(req, OID_CENSUS)
            assert exc.value.status_code == 400
            mock_insert.assert_not_called()

    def test_revoke_by_workshop_strips_all_lists_and_sends_structured_notification_to_commissioner(self):
        req = self._fake_request("workshop-u1", OID_WORKSHOP)
        invite_doc = _make_invite_doc(status="ACCEPTED")
        sent = []
        with (
            patch.object(
                CommissionerInviteService.commissionerInviteRepository,
                "find_latest_accepted_invite",
                return_value=invite_doc,
            ) as mock_find,
            patch.object(CommissionerInviteService.commissionerInviteRepository, "update_by_id") as mock_update,
            patch.object(
                CommissionerInviteListsSync.listsRepository,
                "find",
                side_effect=lambda q: (
                    [{"_id": "list-c1"}, {"_id": "list-c2"}]
                    if q.get("name") == "Comisionables"
                    else [{"_id": "list-w1"}]
                ),
            ),
            patch.object(CommissionerInviteListsSync.listsRepository, "remove_group_from_list") as mock_remove,
            patch.object(
                CommissionerInviteService.groupRepository,
                "find_users_by_group_id",
                return_value={"users": ["comm-u1", "comm-u2"]},
            ),
            patch.object(
                CommissionerInviteService,
                "send_notification",
                side_effect=lambda n, t: sent.append(n),
            ),
        ):
            res = CommissionerInviteService.revoke_accepted_relationship(req, commissioner_group_id=OID_COMM)

        assert res["status"] == CommissionerInviteStatus.REVOKED.value
        mock_find.assert_called_once_with(OID_COMM, OID_WORKSHOP)
        mock_update.assert_called_once()
        # Stripped from ALL Comisionables lists on commissioner + Comisionistas on workshop
        assert mock_remove.call_count == 3
        mock_remove.assert_any_call("list-c1", OID_WORKSHOP)
        mock_remove.assert_any_call("list-c2", OID_WORKSHOP)
        mock_remove.assert_any_call("list-w1", OID_COMM)

        # Structured notifications sent to counterparty (commissioner users)
        assert len(sent) == 2
        assert all(isinstance(n, Notification) for n in sent)
        assert all(n.ownerGroup == OID_COMM and n.title and n.body is not None for n in sent)

    def test_revoke_by_commissioner_sends_structured_notification_to_workshop(self):
        req = self._fake_request("comm-u1", OID_COMM)
        invite_doc = _make_invite_doc(status="ACCEPTED")
        sent = []
        with (
            patch.object(
                CommissionerInviteService.commissionerInviteRepository,
                "find_latest_accepted_invite",
                return_value=invite_doc,
            ) as mock_find,
            patch.object(CommissionerInviteService.commissionerInviteRepository, "update_by_id"),
            patch.object(CommissionerInviteListsSync, "strip_invited_from_commissionables_list") as mock_strip_c,
            patch.object(CommissionerInviteListsSync, "strip_commissioner_from_all_comisionistas_lists") as mock_strip_w,
            patch.object(
                CommissionerInviteService.groupRepository,
                "find_users_by_group_id",
                return_value={"users": ["workshop-u1"]},
            ),
            patch.object(
                CommissionerInviteService,
                "send_notification",
                side_effect=lambda n, t: sent.append(n),
            ),
        ):
            res = CommissionerInviteService.revoke_accepted_relationship(req, invited_group_id=OID_WORKSHOP)

        assert res["status"] == CommissionerInviteStatus.REVOKED.value
        mock_find.assert_called_once_with(OID_COMM, OID_WORKSHOP)
        mock_strip_c.assert_called_once_with(OID_COMM, OID_WORKSHOP)
        mock_strip_w.assert_called_once_with(OID_WORKSHOP, OID_COMM)
        assert len(sent) == 1
        assert sent[0].ownerGroup == OID_WORKSHOP
        assert sent[0].title

    def test_respond_accept_syncs_comisionables_across_all_commissioner_users(self):
        req = self._fake_request("workshop-u1", OID_WORKSHOP)
        invite_doc = _make_invite_doc(status="PENDING", initiating_user_uid="comm-u1")
        with (
            patch.object(CommissionerInviteService.commissionerInviteRepository, "find_by_id", return_value=invite_doc),
            patch.object(CommissionerInviteService.commissionerInviteRepository, "update_by_id"),
            patch.object(CommissionerInviteService.NotificationService, "resolve_decisions"),
            patch.object(
                CommissionerInviteService.groupRepository,
                "find_users_by_group_id",
                return_value={"users": ["comm-u1", "comm-u2"]},
            ),
            patch.object(
                CommissionerInviteService.listsService,
                "add_comisionado_group_to_commissionables_list",
            ) as mock_add_comm,
            patch.object(
                CommissionerInviteService.listsService,
                "add_commissioner_group_to_comisionistas_lists_for_invited_group",
            ),
            patch.object(CommissionerInviteService, "send_notification"),
        ):
            res = CommissionerInviteService.respond_invite(req, OID_INVITE, "ACCEPTED")

        assert res["status"] == "ACCEPTED"
        called_uids = {c.kwargs["inviting_user_uid"] for c in mock_add_comm.call_args_list}
        assert called_uids == {"comm-u1", "comm-u2"}

    def test_respond_accept_falls_back_to_initiating_user_when_commissioner_users_empty(self):
        req = self._fake_request("workshop-u1", OID_WORKSHOP)
        invite_doc = _make_invite_doc(status="PENDING", initiating_user_uid="comm-init")
        with (
            patch.object(CommissionerInviteService.commissionerInviteRepository, "find_by_id", return_value=invite_doc),
            patch.object(CommissionerInviteService.commissionerInviteRepository, "update_by_id"),
            patch.object(CommissionerInviteService.NotificationService, "resolve_decisions"),
            patch.object(
                CommissionerInviteService.groupRepository,
                "find_users_by_group_id",
                return_value={"users": []},
            ),
            patch.object(
                CommissionerInviteService.listsService,
                "add_comisionado_group_to_commissionables_list",
            ) as mock_add_comm,
            patch.object(
                CommissionerInviteService.listsService,
                "add_commissioner_group_to_comisionistas_lists_for_invited_group",
            ),
            patch.object(CommissionerInviteService, "send_notification"),
        ):
            CommissionerInviteService.respond_invite(req, OID_INVITE, "ACCEPTED")

        mock_add_comm.assert_called_once_with(
            inviting_user_uid="comm-init",
            commissioner_group_id=OID_COMM,
            invited_group_id=OID_WORKSHOP,
        )


# ---------------------------------------------------------------------------
# 4. decision_check — commissioner_invite:<id> & offer:<id>:workshop_approve
# ---------------------------------------------------------------------------


class TestDecisionCheckCommissionerKeys:
    def test_commissioner_invite_parse_and_settlement(self):
        now = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)
        assert dc._parse(f"commissioner_invite:{OID_INVITE}") == ("commissioner_invite", [OID_INVITE])

        open_state = dc.DecisionState(commissioner_invites={OID_INVITE: {"status": "PENDING"}})
        assert not dc.is_settled(f"commissioner_invite:{OID_INVITE}", open_state, now)

        for done_status in ("ACCEPTED", "REJECTED", "REVOKED"):
            settled_state = dc.DecisionState(commissioner_invites={OID_INVITE: {"status": done_status}})
            assert dc.is_settled(f"commissioner_invite:{OID_INVITE}", settled_state, now)

        # Missing doc -> settled
        assert dc.is_settled(f"commissioner_invite:{OID_INVITE}", dc.DecisionState(), now)

    def test_workshop_approve_parse_and_settlement(self):
        now = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)
        assert dc._parse(f"offer:{OID_OFFER_1}:workshop_approve") == ("workshop_approve", [OID_OFFER_1])

        open_state = dc.DecisionState(offers={OID_OFFER_1: {"status": "Workshop_Approval_Pending"}})
        assert not dc.is_settled(f"offer:{OID_OFFER_1}:workshop_approve", open_state, now)

        for done_status in ("Pending_Approval", "Selected", "Rejected", "Created"):
            settled_state = dc.DecisionState(offers={OID_OFFER_1: {"status": done_status}})
            assert dc.is_settled(f"offer:{OID_OFFER_1}:workshop_approve", settled_state, now)

        assert dc.is_settled(f"offer:{OID_OFFER_1}:workshop_approve", dc.DecisionState(), now)

    def test_load_state_batches_commissioner_invites_and_workshop_offers(self):
        fake_db = MagicMock()
        fake_invites_col = MagicMock()
        fake_invites_col.find.return_value = [{"_id": ObjectId(OID_INVITE), "status": "ACCEPTED"}]
        fake_offers_col = MagicMock()
        fake_offers_col.find.return_value = [{"_id": ObjectId(OID_OFFER_1), "status": "Workshop_Approval_Pending"}]
        fake_db.__getitem__.side_effect = lambda name: {
            "CommissionerInvites": fake_invites_col,
            "Offers": fake_offers_col,
        }.get(name, MagicMock())

        with patch.object(dc, "db", fake_db):
            state = dc.load_state([f"commissioner_invite:{OID_INVITE}", f"offer:{OID_OFFER_1}:workshop_approve"])

        assert state.commissioner_invites == {OID_INVITE: {"status": "ACCEPTED"}}
        assert state.offers == {OID_OFFER_1: {"status": "Workshop_Approval_Pending"}}


# ---------------------------------------------------------------------------
# 5. CommissionerService.get_commissioner_offers & CommissionerFiltersService
# ---------------------------------------------------------------------------


class TestCommissionerOffersAndFiltersHardening:
    def test_filters_handles_empty_prices_and_matches_commissioner_group_or_subscribed_sellers(self):
        captured_queries = []

        def fake_pr_find(query, proj=None):
            captured_queries.append(query)
            return []

        with (
            patch.object(
                CommissionerFiltersService.groupRepository,
                "find_by_id",
                return_value={"_id": OID_COMM, "name": "Comisionista Norte", "is_commissioner": True},
            ),
            patch.object(CommissionerFiltersService.listRepository, "find_by_user_and_group", return_value=[]),
            patch.object(CommissionerFiltersService.partRequestRepository, "find", side_effect=fake_pr_find),
            patch.object(CommissionerFiltersService.offerRepository, "distinct", return_value=[]),
        ):
            sections = CommissionerFiltersService.build_commissioner_offer_filters(OID_COMM)

        assert len(sections) == 2
        prices_section = next(s for s in sections if s.id == "prices")
        values = {item.id: item.value for item in prices_section.filters}
        assert values == {"min_price": 0, "max_price": 0}

        # Matches both commissioner_group and subscribedSellers consistently with CommissionerService
        assert len(captured_queries) == 1
        assert "$or" in captured_queries[0]
        or_clauses = captured_queries[0]["$or"]
        assert {"commissioner_group": OID_COMM} in or_clauses
        assert any("subscribedSellers" in clause for clause in or_clauses)

    def test_filters_preserves_http_400_for_non_commissioner_group(self):
        with patch.object(
            CommissionerFiltersService.groupRepository,
            "find_by_id",
            return_value={"_id": OID_WORKSHOP, "name": "Taller X", "is_commissioner": False},
        ):
            with pytest.raises(HTTPException) as exc:
                CommissionerFiltersService.build_commissioner_offer_filters(OID_WORKSHOP)
            assert exc.value.status_code == 400

    def test_get_commissioner_offers_zero_match_search_returns_empty_and_batches_groups(self):
        pr1 = _make_part_request_doc(OID_REQUEST, creator_group=OID_WORKSHOP, part_name="Balatas delanteras")
        offer1 = _make_offer_doc(OID_OFFER_1, request_id=OID_REQUEST, brand="Bosch")

        with (
            patch.object(
                CommissionerService.groupRepository,
                "find_by_id",
                return_value={"_id": OID_COMM, "name": "Comisionista Norte", "is_commissioner": True},
            ) as mock_find_by_id,
            patch.object(
                CommissionerService.groupRepository,
                "find_many_by_string_ids",
                return_value=[{"_id": OID_WORKSHOP, "name": "Taller Central"}],
            ) as mock_batch_groups,
            patch.object(CommissionerService.listRepository, "find_by_user_and_group", return_value=[]),
            patch.object(CommissionerService.partRequestRepository, "find", return_value=[pr1]),
            patch.object(CommissionerService.offerRepository, "find_by_request_ids", return_value=[offer1]),
        ):
            # Non-matching search MUST return [], NOT unfiltered offers
            res = CommissionerService.get_commissioner_offers(
                OID_COMM, search_argument="ZZZ_DOES_NOT_EXIST_999"
            )
            assert res == []
            # Only 1 find_by_id (for commissioner itself), creator groups batched via find_many_by_string_ids
            assert mock_find_by_id.call_count == 1
            mock_batch_groups.assert_called_once()

    def test_get_commissioner_offers_date_filter_supports_bson_datetime_and_iso_string(self):
        pr1 = _make_part_request_doc(OID_REQUEST)
        captured_additional = {}

        def fake_find_offers(req_ids, gid, additional_filters):
            captured_additional.update(additional_filters or {})
            return []

        with (
            patch.object(
                CommissionerService.groupRepository,
                "find_by_id",
                return_value={"_id": OID_COMM, "name": "Comisionista Norte", "is_commissioner": True},
            ),
            patch.object(CommissionerService.groupRepository, "find_many_by_string_ids", return_value=[]),
            patch.object(CommissionerService.listRepository, "find_by_user_and_group", return_value=[]),
            patch.object(CommissionerService.partRequestRepository, "find", return_value=[pr1]),
            patch.object(CommissionerService.offerRepository, "find_by_request_ids", side_effect=fake_find_offers),
        ):
            CommissionerService.get_commissioner_offers(
                OID_COMM,
                from_date="2026-12-01T00:00:00Z",
                to_date="2026-12-14T23:59:59Z",
                offer_status="Pending_Approval,Selected",
            )

        assert "$or" in captured_additional
        or_clauses = captured_additional["$or"]
        has_dt_clause = any(
            isinstance((c.get("createdAt") or {}).get("$gte"), datetime)
            and isinstance((c.get("createdAt") or {}).get("$lte"), datetime)
            for c in or_clauses
        )
        has_str_clause = any(
            isinstance((c.get("createdAt") or {}).get("$gte"), str)
            and isinstance((c.get("createdAt") or {}).get("$lte"), str)
            for c in or_clauses
        )
        assert has_dt_clause
        assert has_str_clause
        assert captured_additional["status"] == {"$in": ["Pending_Approval", "Selected"]}


# ---------------------------------------------------------------------------
# 6. End-to-End Taller Technical Approval -> Commissioner Pipeline Regressions
# ---------------------------------------------------------------------------


class TestWorkshopApprovalAndCommissionerPipeline:
    def test_expand_subscribed_sellers_and_commissioner_reach_exclude_creator_group(self):
        from app.services import PartRequestService as prs

        # Even if creatorGroup is already in subscribed_sellers (e.g. from commissioner list reach),
        # expand_subscribed_sellers_with_accepted_comisionados and _commissioner_reach must never leave
        # creatorGroup in subscribedSellers.
        near_self = SimpleNamespace(id=OID_WORKSHOP)
        near_other = SimpleNamespace(id=OID_SELLER)
        with patch.object(
            prs,
            "__find_commissioner_group_connections",
            return_value={"commissioner_groups_from_lists": [near_self, near_other]},
        ):
            reach_ids = prs._commissioner_reach(OID_WORKSHOP, OID_COMM)
        assert OID_WORKSHOP not in reach_ids
        assert reach_ids == [OID_SELLER]

        with (
            patch.object(
                prs.groupRepository,
                "find_many_by_string_ids",
                return_value=[{"_id": ObjectId(OID_COMM), "is_commissioner": True}],
            ),
            patch.object(
                prs.commissionerInviteRepository,
                "find_accepted_invited_group_ids_for_commissioners",
                return_value=[OID_WORKSHOP, OID_SELLER],
            ),
        ):
            expanded = prs.expand_subscribed_sellers_with_accepted_comisionados(
                [OID_COMM, OID_WORKSHOP],
                creator_group_id=OID_WORKSHOP,
            )
        assert OID_WORKSHOP not in expanded
        assert expanded == [OID_COMM, OID_SELLER]

    def test_insert_autosave_draft_on_commissioner_request_stays_pending_changes(self):
        from app.services import OfferService as osvc

        pr_doc = _make_part_request_doc(OID_REQUEST, creator_group=OID_WORKSHOP, commissioner_group=OID_COMM)
        draft_payload = Offer(
            request_id=OID_REQUEST,
            user_uid="seller-u1",
            group_id=OID_SELLER,
            unit_of_measure="Pieza",
            price=None,
            brand="WWW",
            guarantee="",
            internalComments="",
            publicComments="",
            status=OfferStatus.pending_changes,
        )
        inserted_docs = []

        def fake_insert(doc):
            inserted_docs.append(doc)
            return SimpleNamespace(inserted_id=ObjectId(OID_OFFER_1))

        with (
            patch.object(osvc.partRequestRepository, "find_one_by_id", return_value=pr_doc),
            patch.object(osvc.brandService, "insert"),
            patch.object(osvc.guaranteeService, "insert"),
            patch.object(
                osvc.groupRepository,
                "find_by_id",
                return_value={"_id": ObjectId(OID_SELLER), "name": "Llantera Garay", "type": 1},
            ),
            patch.object(osvc.offerRepository, "insert", side_effect=fake_insert),
            patch.object(osvc, "_resolve_decisions_quietly"),
            patch.object(osvc, "build_and_send_notification") as mock_notify,
        ):
            osvc.insert(draft_payload, user_token="tok")

        assert len(inserted_docs) == 1
        assert inserted_docs[0]["status"] == OfferStatus.pending_changes.value
        mock_notify.assert_not_called()

    def test_edit_offer_sending_draft_on_commissioner_request_coerces_to_workshop_pending_and_preserves_group_info(self):
        from app.services import OfferService as osvc

        pr_doc = _make_part_request_doc(OID_REQUEST, creator_group=OID_WORKSHOP, commissioner_group=OID_COMM)
        orig_created_at = "2026-12-15T22:50:00Z"
        orig_group_info = {"_id": OID_SELLER, "name": "Llantera Garay", "type": 1}
        stored = {
            "doc": {
                "_id": ObjectId(OID_OFFER_1),
                "request_id": OID_REQUEST,
                "group_id": OID_SELLER,
                "user_uid": "seller-u1",
                "status": OfferStatus.pending_changes.value,
                "group_info": orig_group_info,
                "createdAt": orig_created_at,
                "price": None,
                "brand": "WWW",
            }
        }

        def fake_edit_from(uid, patch_data):
            before = dict(stored["doc"])
            stored["doc"] = {**before, **patch_data}
            return before

        send_payload = Offer(
            request_id=OID_REQUEST,
            user_uid="seller-u1",
            group_id=OID_SELLER,
            unit_of_measure="Pieza",
            price=244.0,
            brand="WWW",
            code="G7262",
            guarantee="1 mes",
            internalComments="",
            publicComments="Garay",
            status=OfferStatus.created,
        )

        with (
            patch.object(osvc.partRequestRepository, "find_one_by_id", return_value=pr_doc),
            patch.object(osvc.offerRepository, "edit_offer_from", side_effect=fake_edit_from),
            patch.object(osvc.brandService, "insert"),
            patch.object(osvc.guaranteeService, "insert"),
            patch.object(
                osvc.groupRepository,
                "find_users_by_group_id",
                return_value={"_id": ObjectId(OID_WORKSHOP), "users": ["workshop-u1"]},
            ),
            patch.object(osvc, "build_and_send_notification") as mock_notify,
        ):
            res = osvc.edit_offer(OID_OFFER_1, send_payload)

        assert res["status"] == OfferStatus.workshop_approval_pending.value
        assert stored["doc"]["status"] == OfferStatus.workshop_approval_pending.value
        assert stored["doc"]["group_info"] == orig_group_info
        assert stored["doc"]["createdAt"] == orig_created_at
        mock_notify.assert_called_once()
        assert mock_notify.call_args.kwargs["status"] == OfferStatus.workshop_approval_pending
        assert mock_notify.call_args.kwargs["group_id"] == OID_WORKSHOP
        assert mock_notify.call_args.kwargs["store_name"] == "Llantera Garay"

    def test_change_offer_status_workshop_approval_handles_missing_group_info_and_surfaces_to_commissioner(self):
        from app.services import OfferService as osvc

        pr_doc = _make_part_request_doc(OID_REQUEST, creator_group=OID_WORKSHOP, commissioner_group=OID_COMM)
        offer_without_group_info = _make_offer_doc(
            OID_OFFER_1,
            request_id=OID_REQUEST,
            group_id=OID_SELLER,
            price=244.0,
            status=OfferStatus.workshop_approval_pending.value,
            brand="WWW",
        )
        offer_without_group_info["group_info"] = None

        saved_offer = {}

        def fake_edit_offer(oid, data):
            saved_offer.update(data)
            return {"_id": ObjectId(oid), **data}

        sent_notifications = []

        with (
            patch.object(osvc.partRequestRepository, "find_one_by_id", return_value=pr_doc),
            patch.object(osvc.offerRepository, "find_offer_by_id", return_value=offer_without_group_info),
            patch.object(osvc.offerRepository, "edit_offer", side_effect=fake_edit_offer),
            patch.object(
                osvc.groupRepository,
                "find_users_by_group_id",
                return_value={"_id": ObjectId(OID_COMM), "users": ["comm-u1"]},
            ),
            patch.object(
                osvc.groupRepository,
                "find_by_id",
                side_effect=lambda gid, proj=None: (
                    {"_id": ObjectId(OID_SELLER), "name": "Llantera Garay", "type": 1}
                    if str(gid) == OID_SELLER
                    else {"_id": ObjectId(OID_COMM), "name": "Comisionista Norte", "is_commissioner": True}
                ),
            ),
            patch.object(osvc, "_resolve_decisions_quietly"),
            patch.object(osvc, "send_notification", side_effect=lambda n, t: sent_notifications.append(n)),
        ):
            updated = osvc.change_offer_status(OID_REQUEST, OID_OFFER_1, "Pending_Approval", "tok")

        assert updated["status"] == OfferStatus.pending_approval.value
        assert saved_offer["status"] == OfferStatus.pending_approval.value
        assert len(sent_notifications) == 1
        assert sent_notifications[0].navigateToUrl == "/commissioner"

        # Once transitioned to Pending_Approval, CommissionerService.get_commissioner_offers returns it
        approved_doc = {**offer_without_group_info, **saved_offer, "_id": OID_OFFER_1}
        with (
            patch.object(
                CommissionerService.groupRepository,
                "find_by_id",
                return_value={"_id": OID_COMM, "name": "Comisionista Norte", "is_commissioner": True},
            ),
            patch.object(
                CommissionerService.groupRepository,
                "find_many_by_string_ids",
                return_value=[{"_id": OID_WORKSHOP, "name": "Refaccionaria Alex"}],
            ),
            patch.object(CommissionerService.listRepository, "find_by_user_and_group", return_value=[]),
            patch.object(CommissionerService.partRequestRepository, "find", return_value=[pr_doc]),
            patch.object(CommissionerService.offerRepository, "find_by_request_ids", return_value=[approved_doc]),
        ):
            comm_groups = CommissionerService.get_commissioner_offers(OID_COMM)

        assert len(comm_groups) == 1
        assert len(comm_groups[0]["offers"]) == 1
        assert comm_groups[0]["offers"][0]["_id"] == OID_OFFER_1
        assert comm_groups[0]["offers"][0]["status"] == OfferStatus.pending_approval.value

    def test_buyer_viewer_ignores_self_offer_owner_group_and_hides_unsent_drafts(self):
        from app.services import PartRequestService as prs

        pr_doc = _make_part_request_doc(OID_REQUEST, creator_group=OID_WORKSHOP, commissioner_group=OID_COMM)
        pr_doc["_id"] = ObjectId(OID_REQUEST)
        draft_offer = {
            **_make_offer_doc(OID_OFFER_1, request_id=OID_REQUEST, group_id=OID_SELLER, status=OfferStatus.pending_changes.value),
            "_id": ObjectId(OID_OFFER_1),
        }
        workshop_offer = {
            **_make_offer_doc(OID_OFFER_2, request_id=OID_REQUEST, group_id=OID_SELLER, status=OfferStatus.workshop_approval_pending.value),
            "_id": ObjectId(OID_OFFER_2),
        }

        def fake_offer_find(flt, proj=None):
            # Simulate Mongo filtering on status and group_id
            docs = [draft_offer, workshop_offer]
            if "group_id" in flt:
                docs = [d for d in docs if d["group_id"] == flt["group_id"]]
            st_flt = flt.get("status")
            if isinstance(st_flt, str):
                docs = [d for d in docs if d["status"] == st_flt]
            elif isinstance(st_flt, dict):
                if "$ne" in st_flt:
                    docs = [d for d in docs if d["status"] != st_flt["$ne"]]
                if "$nin" in st_flt:
                    docs = [d for d in docs if d["status"] not in st_flt["$nin"]]
            return docs

        with (
            patch.object(prs, "_viewer", return_value=("buyer-u1", OID_WORKSHOP, True)),
            patch.object(prs.listService, "get_followers_not_in_my_lists", return_value=[]),
            patch.object(prs.offerRepository, "find", side_effect=fake_offer_find),
            patch.object(
                prs.groupRepository,
                "find_many_by_string_ids",
                return_value=[{"_id": ObjectId(OID_SELLER), "name": "Llantera Garay", "type": 1}],
            ),
            patch.object(prs, "__check_if_group_is_favorite", return_value=False),
            patch.object(prs, "__check_if_group_is_in_non_favorite_list", return_value=False),
        ):
            # Buyer accidentally sent offer_owner_group=OID_WORKSHOP (their own group while currentRole=="2")
            attach_for_viewer = getattr(prs, "__attach_offers_for_viewer")
            res = attach_for_viewer(
                MagicMock(),
                [pr_doc],
                OID_WORKSHOP,
                [],
                None,
                offer_owner_group=OID_WORKSHOP,
            )

        assert len(res) == 1
        returned_ids = [o["_id"] for o in res[0]["offers"]]
        assert returned_ids == [OID_OFFER_2]

    def test_offers_by_groups_redacts_unordered_price_and_excludes_buyer_and_commissioner_on_commissioner_request(self):
        from app.services import OfferService as osvc

        pr_doc = _make_part_request_doc(OID_REQUEST, creator_group=OID_WORKSHOP, commissioner_group=OID_COMM)
        pr_doc["subscribedSellers"] = [OID_SELLER, OID_COMM, OID_WORKSHOP]
        workshop_offer = {
            "_id": ObjectId(OID_OFFER_1),
            "group_id": OID_SELLER,
            "price": 244.0,
            "status": OfferStatus.workshop_approval_pending.value,
            "createdAt": datetime(2026, 12, 15, 22, 59, tzinfo=timezone.utc),
        }

        with (
            patch.object(osvc.partRequestRepository, "find_one_by_id", return_value=pr_doc),
            patch.object(osvc, "_find_existing_order_for_selection", return_value=None),
            patch.object(osvc.offerRepository, "find_by_request_id_and_group", return_value=[workshop_offer]),
            patch.object(
                osvc.requestStatusByGroupRepository,
                "find_by_request_id_and_groups",
                return_value=[],
                create=True,
            ),
            patch.object(
                osvc.groupRepository,
                "find_many_by_string_ids",
                return_value=[{"_id": ObjectId(OID_SELLER), "name": "Llantera Garay", "type": 1}],
            ),
        ):
            scoreboard = osvc.find_request_offers_by_groups(OID_REQUEST)

        assert [g["_id"] for g in scoreboard["have_offered"]] == [OID_SELLER]
        assert scoreboard["have_offered"][0]["offer_summary"]["price"] is None
        assert scoreboard["have_not_offered"] == []

    def test_wire_redaction_and_multi_option_winning_seller_never_leak_raw_seller_cost(self):
        from app.services import OfferService as osvc, PartRequestService as prs

        pr_doc = _make_part_request_doc(OID_REQUEST, creator_group=OID_WORKSHOP, commissioner_group=OID_COMM)
        pr_doc["_id"] = ObjectId(OID_REQUEST)
        rejected_cheap = {
            **_make_offer_doc(OID_OFFER_1, request_id=OID_REQUEST, group_id=OID_SELLER, price=200.0, status=OfferStatus.rejected.value),
            "_id": ObjectId(OID_OFFER_1),
            "createdAt": datetime(2026, 12, 15, 22, 50, tzinfo=timezone.utc),
        }
        selected_winning = {
            **_make_offer_doc(
                OID_OFFER_2,
                request_id=OID_REQUEST,
                group_id=OID_SELLER,
                price=280.0,
                status=OfferStatus.selected.value,
                commissioner_price=350.0,
            ),
            "_id": ObjectId(OID_OFFER_2),
            "createdAt": datetime(2026, 12, 15, 22, 55, tzinfo=timezone.utc),
        }
        active_order = {
            "_id": ObjectId(OID_ORDER),
            "offer": {"_id": OID_OFFER_2, "group_id": OID_SELLER, "commissioner_price": 350.0},
        }

        # 1. RequestMonitor (/offer/offers-by-groups) picks the ordered option and exposes only commissioner_price=350
        with (
            patch.object(osvc.partRequestRepository, "find_one_by_id", return_value=pr_doc),
            patch.object(osvc, "_find_existing_order_for_selection", return_value=active_order),
            patch.object(
                osvc.offerRepository,
                "find_by_request_id_and_group",
                return_value=[rejected_cheap, selected_winning],
            ),
            patch.object(
                osvc.requestStatusByGroupRepository,
                "find_by_request_id_and_groups",
                return_value=[],
                create=True,
            ),
            patch.object(
                osvc.groupRepository,
                "find_many_by_string_ids",
                return_value=[{"_id": ObjectId(OID_SELLER), "name": "Llantera Garay", "type": 1}],
            ),
        ):
            scoreboard = osvc.find_request_offers_by_groups(OID_REQUEST)

        summary = scoreboard["have_offered"][0]["offer_summary"]
        assert summary["offer_id"] == OID_OFFER_2
        assert summary["price"] == 350.0

        # 2. Sibling viewer payload redacts raw price on Rejected (None) and exposes only commissioner_price on Selected (350)
        with (
            patch.object(prs, "_viewer", return_value=("buyer-u1", OID_WORKSHOP, True)),
            patch.object(prs.listService, "get_followers_not_in_my_lists", return_value=[]),
            patch.object(prs.offerRepository, "find", return_value=[rejected_cheap, selected_winning]),
            patch.object(
                prs.groupRepository,
                "find_many_by_string_ids",
                return_value=[{"_id": ObjectId(OID_SELLER), "name": "Llantera Garay", "type": 1}],
            ),
            patch.object(prs, "__check_if_group_is_favorite", return_value=False),
            patch.object(prs, "__check_if_group_is_in_non_favorite_list", return_value=False),
        ):
            attach_for_viewer = getattr(prs, "__attach_offers_for_viewer")
            viewer_parts = attach_for_viewer(MagicMock(), [pr_doc], OID_WORKSHOP, [], None, None)

        offers_by_id = {o["_id"]: o for o in viewer_parts[0]["offers"]}
        assert offers_by_id[OID_OFFER_1]["price"] is None
        assert offers_by_id[OID_OFFER_2]["price"] == 350.0

        # 3. Direct buyer selection bypass via change_offer_status is blocked without commissioner_price
        unpriced_comm_offer = Offer(**_make_offer_doc(OID_OFFER_3, price=244.0, status=OfferStatus.pending_approval.value))
        with (
            patch.object(osvc, "_get_part_request_data", return_value=prs.PartRequest(**pr_doc)),
            patch.object(osvc, "_get_offer_data", return_value=unpriced_comm_offer),
        ):
            with pytest.raises(HTTPException) as exc:
                osvc.change_offer_status(OID_REQUEST, OID_OFFER_3, "selected", "tok")
            assert exc.value.status_code == 403



