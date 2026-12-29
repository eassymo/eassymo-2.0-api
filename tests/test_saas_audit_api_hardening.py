"""Comprehensive SaaS hardening tests for API read-scope authz, input validation, caching, and part ranking."""

import logging
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from bson.errors import InvalidId
from fastapi import FastAPI, HTTPException, Request

from app.dependencies import group_auth
from app.routers import (
    AcesVehiclesRoutes,
    EstandarizadorRouter,
    MostradorFolioRouter,
    OrderRouter,
    PartRequestRouter,
    UserRolesRouter,
    VehiculoRouter,
)
from app.schemas.VehiculoPartesSearch import CategoriaOut, ParteItemOut, SearchPartesPaginatorRequest, SubCategoriaOut
from app.services import GarageService, PartRequestService, VehiculoPartesService
from tests.asgi_client import AsgiClient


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


def _req(uid="user-a", super_admin=False, path="/test", headers=None):
    return SimpleNamespace(
        state=SimpleNamespace(user={"uid": uid, "super_admin": super_admin}, groupSelected=None),
        url=SimpleNamespace(path=path),
        headers=headers or {},
    )


class TestReadScopeRolloutAndHeaderValidation:
    def test_defaults_to_enforce_and_explicit_log_only_logs_without_raising(self, monkeypatch, caplog):
        monkeypatch.delenv("AUTHZ_READ_SCOPE_MODE", raising=False)
        monkeypatch.delenv("GROUP_SCOPE_MODE", raising=False)
        with patch.object(group_auth, "user_belongs_to_group", return_value=False):
            with pytest.raises(HTTPException) as exc:
                group_auth.assert_read_group_access(_req(uid="u-1", path="/order"), "foreign-group")
            assert exc.value.status_code == 403
        monkeypatch.setenv("AUTHZ_READ_SCOPE_MODE", "log_only")
        caplog.set_level(logging.WARNING)
        with patch.object(group_auth, "user_belongs_to_group", return_value=False):
            group_auth.assert_read_group_access(_req(uid="u-1", path="/order"), "foreign-group")
        assert any(rec.message == "read_group_scope_denied" and getattr(rec, "enforcing", None) is False for rec in caplog.records)

    def test_honors_group_scope_mode_enforce_when_authz_var_unset(self, monkeypatch):
        monkeypatch.delenv("AUTHZ_READ_SCOPE_MODE", raising=False)
        monkeypatch.setenv("GROUP_SCOPE_MODE", "enforce")
        with patch.object(group_auth, "user_belongs_to_group", return_value=False):
            with pytest.raises(HTTPException) as exc:
                group_auth.assert_read_group_access(_req(uid="u-1"), "foreign-group")
            assert exc.value.status_code == 403

    def test_require_group_membership_from_header_returns_400_on_malformed_object_id(self):
        req = _req(uid="u-1", headers={"groupselected": "not-an-objectid"})
        with pytest.raises(HTTPException) as exc:
            group_auth.require_group_membership_from_header(req)
        assert exc.value.status_code == 400
        assert "no es válida" in exc.value.detail

    def test_user_belongs_to_group_handles_invalid_object_id_gracefully(self):
        with (
            patch.object(group_auth.userRepository, "find_one", return_value=None),
            patch.object(group_auth.userRolesRepository, "find", return_value=[]),
        ):
            assert group_auth._safe_user_belongs_to_group("u-1", "bad-id") is False


class TestOrderAndUserRolesIDORViaAsgi:
    def test_get_order_list_denies_foreign_group_and_allows_member_and_super_admin(self, monkeypatch):
        monkeypatch.setenv("AUTHZ_READ_SCOPE_MODE", "enforce")
        app_member = _build_app(OrderRouter.orderRouter, user_state={"uid": "u-1", "super_admin": False})
        client = AsgiClient(app_member)
        with patch.object(group_auth, "user_belongs_to_group", side_effect=lambda u, g: g == "own-group"):
            with patch.object(OrderRouter.OrderService, "find", return_value=[{"_id": "ord-1"}]):
                denied = client.get("/order?group_id=foreign-group&current_role=2")
                assert denied.status_code == 403
                allowed = client.get("/order?group_id=own-group&current_role=2")
                assert allowed.status_code == 200

        app_admin = _build_app(OrderRouter.orderRouter, user_state={"uid": "admin-1", "super_admin": True})
        with patch.object(group_auth, "user_belongs_to_group", return_value=False), \
             patch.object(OrderRouter.OrderService, "find", return_value=[]):
            assert AsgiClient(app_admin).get("/order?group_id=any-group").status_code == 403

    def test_get_order_by_id_blocks_foreign_caller_and_allows_buyer_seller_rider(self, monkeypatch):
        monkeypatch.setenv("AUTHZ_READ_SCOPE_MODE", "enforce")
        sample_order = {
            "_id": "ord-1",
            "offer": {"group_id": "seller-g"},
            "offer_group": {"_id": "seller-g"},
            "request_group": {"_id": "buyer-g"},
            "delivery_user_id": "rider-1",
        }
        app_foreign = _build_app(OrderRouter.orderRouter, user_state={"uid": "outsider", "super_admin": False})
        with (
            patch.object(OrderRouter.OrderService, "find_by_id", return_value=sample_order),
            patch.object(group_auth, "user_belongs_to_group", return_value=False),
        ):
            assert AsgiClient(app_foreign).get("/order/ord-1").status_code == 403

        app_seller = _build_app(OrderRouter.orderRouter, user_state={"uid": "seller-u", "super_admin": False})
        with (
            patch.object(OrderRouter.OrderService, "find_by_id", return_value=sample_order),
            patch.object(group_auth, "user_belongs_to_group", side_effect=lambda u, g: g == "seller-g"),
        ):
            assert AsgiClient(app_seller).get("/order/ord-1").status_code == 200

        app_rider = _build_app(OrderRouter.orderRouter, user_state={"uid": "rider-1", "super_admin": False})
        with (
            patch.object(OrderRouter.OrderService, "find_by_id", return_value=sample_order),
            patch.object(group_auth, "user_belongs_to_group", return_value=False),
        ):
            assert AsgiClient(app_rider).get("/order/ord-1").status_code == 200

    def test_change_delivery_time_denies_non_seller(self, monkeypatch):
        monkeypatch.setenv("AUTHZ_READ_SCOPE_MODE", "enforce")
        oid = "65f1a2b3c4d5e6f7a8b9c077"
        sample_order = {"_id": oid, "offer": {"group_id": "seller-g"}, "offer_group": {"_id": "seller-g"}}
        app = _build_app(OrderRouter.orderRouter, user_state={"uid": "outsider", "super_admin": False})
        with (
            patch.object(OrderRouter.OrderService, "find_by_id", return_value=sample_order),
            patch.object(group_auth, "user_belongs_to_group", return_value=False),
            patch.object(OrderRouter.OrderService, "change_delivery_time") as mut,
        ):
            res = AsgiClient(app).post(
                "/order/change-delivery-time",
                json={"order_id": oid, "new_delivery_time": "2026-12-13T18:00:00Z", "is_delayed": True},
            )
            assert res.status_code == 403
            mut.assert_not_called()

    def test_get_user_roles_denies_foreign_group_and_role_enum_and_logs_in_log_only(self, monkeypatch, caplog):
        monkeypatch.setenv("AUTHZ_READ_SCOPE_MODE", "enforce")
        app = _build_app(UserRolesRouter.userRolesRouter, user_state={"uid": "u-1", "super_admin": False})
        client = AsgiClient(app)
        with (
            patch.object(group_auth, "user_belongs_to_group", return_value=False),
            patch.object(UserRolesRouter.userRolesService, "find", return_value=[{"user_uid": "u-1"}]),
        ):
            assert client.get("/userRoles?group=foreign-group&active=true").status_code == 403
            assert client.get("/userRoles?role=super_admin").status_code == 403
            assert client.get("/userRoles").status_code == 403
            assert client.get("/userRoles?user_id=u-1&active=true").status_code == 200

        monkeypatch.setenv("AUTHZ_READ_SCOPE_MODE", "log_only")
        caplog.set_level(logging.WARNING)
        with patch.object(UserRolesRouter.userRolesService, "find", return_value=[]):
            assert client.get("/userRoles?role=super_admin").status_code == 200
        assert any(rec.message == "read_group_scope_denied" for rec in caplog.records)


class TestPartRequestIDORViaAsgi:
    def test_part_request_blocks_foreign_group_foreign_user_uid_and_foreign_specific_order(self, monkeypatch):
        monkeypatch.setenv("AUTHZ_READ_SCOPE_MODE", "enforce")
        app = _build_app(PartRequestRouter.partRequestRouter, user_state={"uid": "u-1", "super_admin": False})
        client = AsgiClient(app)

        with patch.object(group_auth, "user_belongs_to_group", side_effect=lambda u, g: g == "own-group"):
            # Foreign group_id
            assert client.get("/partRequest?group_id=foreign-group&user_uid=u-1").status_code == 403

            # Own group_id + foreign user_uid bypass blocked!
            assert client.get("/partRequest?group_id=own-group&user_uid=victim-uid").status_code == 403

            # specific_order_uid belonging to foreign store blocked!
            foreign_batch = [{"_id": "pr-1", "creatorGroup": "foreign-group", "creatorUser": "victim-uid", "subscribedSellers": ["other-seller"]}]
            with patch.object(PartRequestRouter.partRequestService, "find", return_value=foreign_batch):
                assert client.get("/partRequest?specific_order_uid=batch-victim").status_code == 403

            # specific_order_uid where caller's group is a subscribed seller allowed!
            member_batch = [{"_id": "pr-2", "creatorGroup": "buyer-g", "subscribedSellers": ["own-group"]}]
            with patch.object(PartRequestRouter.partRequestService, "find", return_value=member_batch):
                assert client.get("/partRequest?specific_order_uid=batch-shared").status_code == 200

            # Adjacent routes protected
            assert client.get("/partRequest/unquoted?group_id=foreign-group").status_code == 403
            assert client.get("/partRequest/turn-days?seller_group_id=foreign-group").status_code == 403


class TestInputValidationNo500:
    def test_mostrador_list_and_orphan_folios_missing_groupselected_return_400(self):
        app = _build_app(MostradorFolioRouter.mostradorRouter, user_state={"uid": "u-1"})
        client = AsgiClient(app)
        assert client.get("/mostrador").status_code == 400
        assert client.get("/mostrador", headers={"groupselected": "   "}).status_code == 400
        assert client.get("/mostrador/orphans").status_code == 400
        assert client.get("/mostrador/orphans", headers={"groupselected": "   "}).status_code == 400

    def test_part_request_find_without_required_filters_or_blank_strings_returns_400(self):
        with pytest.raises(HTTPException) as exc:
            PartRequestService.find(None, "group-1", None, None)
        assert exc.value.status_code == 400

        with pytest.raises(HTTPException) as exc2:
            PartRequestService.find("   ", "group-1", "   ", None)
        assert exc2.value.status_code == 400


class TestTTLCaches:
    def setup_method(self):
        AcesVehiclesRoutes.clear_aces_cache()
        VehiculoRouter.clear_versiones_cache()
        EstandarizadorRouter.clear_ensambladoras_cache()

    def test_aces_cache_hits_normalizes_copies_and_skips_empty_and_whitespace(self):
        with pytest.raises(HTTPException) as exc:
            AcesVehiclesRoutes.find(search_argument="   ", year=None, skip=0, limit=20, mysql_db=MagicMock())
        assert exc.value.status_code == 400

        fake_vehicle = SimpleNamespace(
            VehiculoInternalId=1,
            VehicleId=10,
            BaseId=100,
            VehiculoDescripcion="Nissan Versa 2018",
            VehiculoFabricante="Nissan",
            VehiculoModelo="Versa",
            VehiculoSubModelo="Sense",
            VehiculoAno=2018,
            VehiculoTipo="Sedan",
            VehiculoComentarios="",
        )
        fake_res = SimpleNamespace(vehicles=[fake_vehicle], meta=lambda: {"hasMore": False})
        with patch.object(AcesVehiclesRoutes.AcesVehiclesService, "search_vehicles", return_value=fake_res) as mock_search:
            first = AcesVehiclesRoutes.find(search_argument=" Versa ", year="2018", skip=0, limit=20, mysql_db=MagicMock())
            first["body"].append({"poison": True})
            second = AcesVehiclesRoutes.find(search_argument="versa", year=" 2018 ", skip=0, limit=20, mysql_db=MagicMock())
            assert mock_search.call_count == 1
            assert len(second["body"]) == 1

        # Empty results must not be cached
        empty_res = SimpleNamespace(vehicles=[], meta=lambda: {"hasMore": False})
        with patch.object(AcesVehiclesRoutes.AcesVehiclesService, "search_vehicles", return_value=empty_res) as mock_empty:
            AcesVehiclesRoutes.find(search_argument="zzzzzz", year=None, skip=0, limit=20, mysql_db=MagicMock())
            AcesVehiclesRoutes.find(search_argument="zzzzzz", year=None, skip=0, limit=20, mysql_db=MagicMock())
            assert mock_empty.call_count == 2

    def test_versiones_cache_hits_and_isolates_country_id(self, monkeypatch):
        row = SimpleNamespace(VehiculoSubModelo="Sense", VehiculoMotorId=55)
        monkeypatch.setenv("COUNTRY_ID", "484")
        with patch.object(VehiculoRouter.VehiculoSensibilidadesRepository, "find_all_versiones", return_value=[row]) as mock_v:
            r1 = VehiculoRouter.find_all_versiones(" Nissan ", " Versa ", 2018, MagicMock())
            r2 = VehiculoRouter.find_all_versiones("nissan", "versa", 2018, MagicMock())
            assert r1.status_code == 200 and r2.status_code == 200
            assert mock_v.call_count == 1
            monkeypatch.setenv("COUNTRY_ID", "840")
            VehiculoRouter.find_all_versiones("nissan", "versa", 2018, MagicMock())
            assert mock_v.call_count == 2

    def test_ensambladoras_cache_hits_and_does_not_cache_errors_or_empty(self):
        with patch.object(EstandarizadorRouter, "get_all_ensambladoras", side_effect=RuntimeError("db down")):
            err = EstandarizadorRouter.find_all_ensambladoras(MagicMock())
            assert err.status_code == 500

        with patch.object(EstandarizadorRouter, "get_all_ensambladoras", return_value={"success": True, "lstEnsambladoras": []}) as mock_empty:
            r_e1 = EstandarizadorRouter.find_all_ensambladoras(MagicMock())
            r_e2 = EstandarizadorRouter.find_all_ensambladoras(MagicMock())
            assert r_e1.status_code == 200 and r_e2.status_code == 200
            assert mock_empty.call_count == 2

        with patch.object(EstandarizadorRouter, "get_all_ensambladoras", return_value={"success": True, "lstEnsambladoras": [{"id": 1, "name": "Nissan"}]}) as mock_e:
            r1 = EstandarizadorRouter.find_all_ensambladoras(MagicMock())
            r2 = EstandarizadorRouter.find_all_ensambladoras(MagicMock())
            assert r1.status_code == 200 and r2.status_code == 200
            assert mock_e.call_count == 1


class TestPartSearchExactRanking:
    def test_exact_match_ranks_above_substring_match_for_dicts_and_pydantic(self):
        def make_item(pid: int, desc: str) -> ParteItemOut:
            return ParteItemOut(
                tipoParteId=pid,
                tipoParteDescripcion=desc,
                tipoParteSensibleMotor=False,
                tipoParteSensiblePosicion=False,
                tipoParteSensibleRin=False,
                tipoSensibleAnillosMotor=False,
                categoriaId=1,
                subCategoriaId=1,
                tags=[],
                categoria=CategoriaOut(categoriaId=1, categoriaDescripcion="Motor"),
                subCategoria=SubCategoriaOut(subCategoriaId=1, subCategoriaDescripcion="Filtros"),
            )

        items = [
            make_item(1, "Manguera de filtro de aceite"),
            make_item(2, "Filtro de aceite sintetico"),
            make_item(3, "Filtro de aceite"),
        ]
        ranked = VehiculoPartesService._rerank_partes_for_query(items, "Filtro de aceite")
        assert [x.tipoParteDescripcion for x in ranked] == [
            "Filtro de aceite",
            "Filtro de aceite sintetico",
            "Manguera de filtro de aceite",
        ]

    def test_search_partes_paginator_end_to_end_ranks_exact_first(self, monkeypatch):
        def _orm_part(pid: int, desc: str):
            p = MagicMock()
            p.TipoParteId = pid
            p.TipoParteDescripcion = desc
            p.TipoParteSensibleMotor = False
            p.TipoParteSensiblePosicion = False
            p.TipoParteSensibleRin = False
            p.TipoSensibleAnillosMotor = False
            p.CategoriaId = 1
            p.SubCategoriaId = 1
            p.tipospartetag = []
            p.subcategorias.SubCategoriaId = 1
            p.subcategorias.SubCategoriaDescripcion = "Filtros"
            p.subcategorias.categorias.CategoriaId = 1
            p.subcategorias.categorias.CategoriaDescripcion = "Motor"
            return p

        monkeypatch.setattr(VehiculoPartesService.VehiculoPartesRepository, "count_by_fulltext_variants", lambda *a, **k: 2)
        monkeypatch.setattr(
            VehiculoPartesService.VehiculoPartesRepository,
            "find_partes_paginated_fulltext_variants",
            lambda *a, **k: [_orm_part(1, "Manguera de filtro de aceite"), _orm_part(2, "Filtro de aceite")],
        )
        payload = SearchPartesPaginatorRequest(historicoBusqueda={"criterio": "Filtro de aceite"}, page=0, itemsPerPage=20)
        res = VehiculoPartesService.search_partes_paginator(MagicMock(), payload)
        partes = res["historicoBusqueda"]["details"][0]["partes"]
        assert partes[0]["tipoParteDescripcion"] == "Filtro de aceite"


class TestGarageHistoryOrderId:
    def test_history_item_includes_order_id(self):
        req_doc = {
            "_id": "req-1",
            "part": {"name": "Balatas"},
            "status": "Offer_selected",
            "amount": 1,
            "subscribedSellers": ["s1"],
        }
        order_doc = {
            "_id": "ord-999",
            "status": "DISPATCHED",
            "offer": {"price": 500, "group_id": "s1"},
        }
        item = GarageService._history_item(req_doc, [], order_doc)
        assert item["order"]["orderId"] == "ord-999"


class TestWaveFSecurityAndSqlRanking:
    def test_empty_authz_read_scope_env_falls_back_to_group_scope_mode(self, monkeypatch):
        monkeypatch.setenv("AUTHZ_READ_SCOPE_MODE", "   ")
        monkeypatch.setenv("GROUP_SCOPE_MODE", "enforce")
        assert group_auth._read_scope_enforcing() is True

    def test_unauthenticated_read_scope_helpers_return_401_in_enforce(self, monkeypatch):
        monkeypatch.setenv("AUTHZ_READ_SCOPE_MODE", "enforce")
        req = SimpleNamespace(state=SimpleNamespace(user=None), url=SimpleNamespace(path="/order"))
        with pytest.raises(HTTPException) as e1:
            group_auth.assert_read_group_access(req, "65f1a2b3c4d5e6f7a8b9c0d1")
        assert e1.value.status_code == 401
        with pytest.raises(HTTPException) as e2:
            group_auth.assert_read_any_group_access(req, ["65f1a2b3c4d5e6f7a8b9c0d1"])
        assert e2.value.status_code == 401

    def test_part_request_blocks_own_group_plus_foreign_specific_order_uid(self, monkeypatch):
        monkeypatch.setenv("AUTHZ_READ_SCOPE_MODE", "enforce")
        client = AsgiClient(_build_app(PartRequestRouter.partRequestRouter, {"uid": "attacker-1"}))
        foreign_doc = {
            "_id": "pr-victim",
            "creatorGroup": "65f1a2b3c4d5e6f7a8b9c099",
            "creatorUser": "victim-1",
            "subscribedSellers": ["65f1a2b3c4d5e6f7a8b9c088"],
        }
        with patch.object(group_auth, "user_belongs_to_group", side_effect=lambda uid, gid: gid == "65f1a2b3c4d5e6f7a8b9c011"), \
             patch.object(PartRequestRouter.partRequestService, "find", return_value=[foreign_doc]):
            r = client.get("/partRequest?group_id=65f1a2b3c4d5e6f7a8b9c011&specific_order_uid=victim-spec-uid")
            assert r.status_code == 403

    def test_part_request_group_by_parent_blocks_unscoped_mixed_and_vehicles_route(self, monkeypatch):
        monkeypatch.setenv("AUTHZ_READ_SCOPE_MODE", "enforce")
        client = AsgiClient(_build_app(PartRequestRouter.partRequestRouter, {"uid": "attacker-1"}))
        own_gid = "65f1a2b3c4d5e6f7a8b9c011"
        foreign_gid = "65f1a2b3c4d5e6f7a8b9c099"
        mixed_batches = [
            {"_id": "p-own", "creator_group_id": own_gid, "part_requests": [{"creatorGroup": own_gid, "creatorUser": "attacker-1"}]},
            {"_id": "p-foreign", "creator_group_id": foreign_gid, "part_requests": [{"creatorGroup": foreign_gid, "creatorUser": "victim-1"}]},
        ]
        with patch.object(group_auth, "user_belongs_to_group", side_effect=lambda uid, gid: gid == own_gid), \
             patch.object(PartRequestRouter.partRequestService, "find_grouped_by_parent_request_uid", return_value=mixed_batches):
            # Mixed [own_batch, foreign_batch] MUST be denied (per-batch check, never union)
            r_mixed = client.get("/partRequest/group/group-by-parent?specific_order_uid=spec-uid")
            assert r_mixed.status_code == 403
            # Completely unscoped (no group_id and no specific_order_uid) denied before querying
            r_unscoped = client.get("/partRequest/group/group-by-parent")
            assert r_unscoped.status_code == 403
            # Unscoped vehicles-available-in-requests also denied
            r_veh_unscoped = client.get("/partRequest/vehicles-available-in-requests")
            assert r_veh_unscoped.status_code == 403
            r_veh_foreign = client.get(f"/partRequest/vehicles-available-in-requests?group_id={foreign_gid}")
            assert r_veh_foreign.status_code == 403

        # Empty result for a specific_order_uid returns 200 (no false 403)
        with patch.object(group_auth, "user_belongs_to_group", return_value=False), \
             patch.object(PartRequestRouter.partRequestService, "find_grouped_by_parent_request_uid", return_value=[]):
            r_empty = client.get("/partRequest/group/group-by-parent?specific_order_uid=missing-uid")
            assert r_empty.status_code == 200

    def test_order_get_by_query_id_unwraps_orders_sales_and_enforces_roles(self, monkeypatch):
        monkeypatch.setenv("AUTHZ_READ_SCOPE_MODE", "enforce")
        oid = "65f1a2b3c4d5e6f7a8b9c077"
        order_doc = {
            "_id": oid,
            "creator_user": "buyer-uid-1",
            "delivery_assignment": {"user_id": "rider-uid-1"},
            "offer": {"group_id": "65f1a2b3c4d5e6f7a8b9c099"},
            "part_request": {"creatorGroup": "65f1a2b3c4d5e6f7a8b9c088"},
        }
        wrapped_response = {"orders": [order_doc], "sales": []}
        # Foreign caller via GET /order?id=... (real {"orders": [...], "sales": [...]} shape)
        attacker = AsgiClient(_build_app(OrderRouter.orderRouter, {"uid": "attacker-1"}))
        with patch.object(group_auth, "user_belongs_to_group", return_value=False), \
             patch.object(OrderRouter.OrderService, "find", return_value=wrapped_response):
            assert attacker.get(f"/order?id={oid}").status_code == 403

        # Authorized buyer via GET /order?id=... succeeds (no false 403 on wrapper dict)
        buyer = AsgiClient(_build_app(OrderRouter.orderRouter, {"uid": "buyer-uid-1"}))
        with patch.object(group_auth, "user_belongs_to_group", return_value=False), \
             patch.object(OrderRouter.OrderService, "find", return_value=wrapped_response), \
             patch.object(OrderRouter.OrderService, "find_by_id", return_value=order_doc):
            assert buyer.get(f"/order?id={oid}").status_code == 200
            assert buyer.get(f"/order/{oid}").status_code == 200
            # Buyer (creator_user) is NOT seller or rider -> forbidden from changing delivery time
            assert buyer.post("/order/change-delivery-time", json={"order_id": oid, "new_delivery_time": "2026-12-14T12:00:00Z", "is_delayed": False}).status_code == 403

        # Assigned rider via delivery_assignment.user_id allowed on GET /order/{id} and change-delivery-time
        rider = AsgiClient(_build_app(OrderRouter.orderRouter, {"uid": "rider-uid-1"}))
        with patch.object(group_auth, "user_belongs_to_group", return_value=False), \
             patch.object(OrderRouter.OrderService, "find_by_id", return_value=order_doc), \
             patch.object(OrderRouter.OrderService, "change_delivery_time", return_value={"ok": True}):
            assert rider.get(f"/order/{oid}").status_code == 200
            assert rider.post("/order/change-delivery-time", json={"order_id": oid, "new_delivery_time": "2026-12-14T12:00:00Z", "is_delayed": False}).status_code == 200

    def test_mostrador_malformed_and_valid_groupselected_and_unauthenticated(self):
        gid = "65f1a2b3c4d5e6f7a8b9c011"
        # Unauthenticated -> 401
        anon = AsgiClient(_build_app(MostradorFolioRouter.mostradorRouter, None))
        assert anon.get("/mostrador", headers={"groupselected": gid}).status_code == 401
        assert anon.get("/mostrador/orphans", headers={"groupselected": gid}).status_code == 401

        client = AsgiClient(_build_app(MostradorFolioRouter.mostradorRouter, {"uid": "user-1"}))
        # Malformed ObjectId -> 400 (no 500)
        r1 = client.get("/mostrador", headers={"groupselected": "not-an-objectid"})
        r2 = client.get("/mostrador/orphans", headers={"groupselected": "not-an-objectid"})
        assert r1.status_code == 400
        assert r2.status_code == 400

        # Valid 200 happy paths (catches any tuple-unpack regression!)
        with patch.object(group_auth, "user_belongs_to_group", return_value=True), \
             patch.object(MostradorFolioRouter.folioService, "list_for_group", return_value={"folios": []}) as mock_list, \
             patch.object(MostradorFolioRouter.folioService, "list_orphans", return_value=[]) as mock_orphans:
            ok1 = client.get("/mostrador", headers={"groupselected": f" {gid} "})
            ok2 = client.get("/mostrador/orphans", headers={"groupselected": gid})
            assert ok1.status_code == 200
            assert ok2.status_code == 200
            mock_list.assert_called_once()
            assert mock_list.call_args[0][0] == gid
            mock_orphans.assert_called_once_with(gid)

    def test_sql_order_by_clauses_escapes_like_wildcards_and_forwards_query(self, monkeypatch):
        from app.repositories.VehiculoPartesRepository import VehiculoPartesRepository

        clauses = VehiculoPartesRepository._order_by_clauses("100%_test\\part")
        assert len(clauses) == 2
        compiled = str(clauses[0].compile(compile_kwargs={"literal_binds": True}))
        assert "100\\%\\_test\\\\part" in compiled
        assert "ESCAPE" in compiled.upper()

        captured = {}
        def _fake_find(*args, **kwargs):
            captured.update(kwargs)
            return []

        monkeypatch.setattr(VehiculoPartesService.VehiculoPartesRepository, "count_by_fulltext_variants", lambda *a, **k: 25)
        monkeypatch.setattr(VehiculoPartesService.VehiculoPartesRepository, "find_partes_paginated_fulltext_variants", _fake_find)
        payload = SearchPartesPaginatorRequest(historicoBusqueda={"criterio": "Filtro de aceite"}, page=1, itemsPerPage=20)
        VehiculoPartesService.search_partes_paginator(MagicMock(), payload)
        assert captured.get("query") == "Filtro de aceite"
