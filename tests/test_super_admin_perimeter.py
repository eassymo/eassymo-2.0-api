import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

if "app.config.database" not in sys.modules:
    _db_stub = MagicMock()
    sys.modules["app.config.database"] = _db_stub
    import app.config

    app.config.database = _db_stub

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from app.dependencies.group_auth import is_super_admin_request
from app.dependencies.super_admin import require_super_admin
from app.middleware.rate_limit import reset_rate_limiter
from app.routers import AdminRouter, OrderRouter, UserRouter
from app.services import MostradorFolioService


def _req(headers=None, user=None, method="GET", path="/admin/overview"):
    req = MagicMock(spec=Request)
    req.headers = headers or {}
    req.method = method
    req.url = SimpleNamespace(path=path)
    req.client = SimpleNamespace(host="127.0.0.1")
    req.state = SimpleNamespace(user=user)
    return req


def _test_app(router, user_state=None, headers=None):
    app = FastAPI()

    @app.middleware("http")
    async def _inject(request: Request, call_next):
        if user_state is not None:
            request.state.user = user_state
        return await call_next(request)

    app.include_router(router)
    return TestClient(app, headers=headers or {})


@pytest.fixture(autouse=True)
def _clear_limits():
    reset_rate_limiter()
    yield
    reset_rate_limiter()


def test_public_surface_returns_404_from_require_super_admin(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("API_SURFACE", "public")
    with pytest.raises(HTTPException) as exc:
        require_super_admin(_req(user={"uid": "sa1", "super_admin": True}))
    assert exc.value.status_code == 404


def test_prod_admin_surface_fails_closed_503_when_internal_token_unset(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("API_SURFACE", "admin")
    monkeypatch.delenv("ADMIN_INTERNAL_TOKEN", raising=False)
    with pytest.raises(HTTPException) as exc:
        require_super_admin(_req(user={"uid": "sa1", "super_admin": True}))
    assert exc.value.status_code == 503


def test_internal_token_mismatch_returns_403(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "dev")
    monkeypatch.setenv("API_SURFACE", "all")
    monkeypatch.setenv("ADMIN_INTERNAL_TOKEN", "secret-token-123")
    with pytest.raises(HTTPException) as exc:
        require_super_admin(
            _req(
                headers={"X-Admin-Internal-Token": "wrong"},
                user={"uid": "sa1", "super_admin": True},
            )
        )
    assert exc.value.status_code == 403


def test_bearer_token_is_verified_with_check_revoked_true_and_disabled_user_blocked(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "dev")
    monkeypatch.setenv("API_SURFACE", "all")
    monkeypatch.setenv("ADMIN_INTERNAL_TOKEN", "secret-token-123")
    with patch(
        "app.dependencies.super_admin.verify_firebase_token",
        side_effect=ValueError("revoked"),
    ) as verify_mock:
        with pytest.raises(HTTPException) as exc:
            require_super_admin(
                _req(
                    headers={
                        "X-Admin-Internal-Token": "secret-token-123",
                        "Authorization": "Bearer tok",
                    },
                    user={"uid": "sa1", "super_admin": True},
                )
            )
        assert exc.value.status_code == 401
        verify_mock.assert_called_once_with("tok", check_revoked=True)

    with patch(
        "app.dependencies.super_admin.verify_firebase_token",
        return_value={"uid": "sa1", "super_admin": True},
    ), patch("app.dependencies.super_admin._is_user_disabled", return_value=True):
        with pytest.raises(HTTPException) as exc2:
            require_super_admin(
                _req(
                    headers={
                        "X-Admin-Internal-Token": "secret-token-123",
                        "Authorization": "Bearer tok",
                    }
                )
            )
        assert exc2.value.status_code == 403


def test_admin_rate_limit_enforced_per_uid_and_method_class(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "dev")
    monkeypatch.setenv("API_SURFACE", "all")
    monkeypatch.delenv("ADMIN_INTERNAL_TOKEN", raising=False)
    monkeypatch.setenv("RATE_LIMIT_MODE", "enforce")

    with patch("app.dependencies.super_admin._is_user_disabled", return_value=False):
        for _ in range(30):
            require_super_admin(
                _req(user={"uid": "sa-rate", "super_admin": True}, method="POST", path="/admin/brands")
            )
        with pytest.raises(HTTPException) as exc:
            require_super_admin(
                _req(user={"uid": "sa-rate", "super_admin": True}, method="POST", path="/admin/brands")
            )
        assert exc.value.status_code == 429

        # Read bucket is independent
        require_super_admin(
            _req(user={"uid": "sa-rate", "super_admin": True}, method="GET", path="/admin/overview")
        )


def test_admin_wrapper_resolve_issue_delegates_and_logs(monkeypatch):
    monkeypatch.delenv("ADMIN_INTERNAL_TOKEN", raising=False)
    c_user = _test_app(AdminRouter.adminRouter, user_state={"uid": "u1", "super_admin": False})
    c_super = _test_app(AdminRouter.adminRouter, user_state={"uid": "sa1", "super_admin": True})

    with patch("app.dependencies.super_admin._is_user_disabled", return_value=False), \
         patch("app.services.IssueResolutionService.resolve_issue", return_value={"resolved": True}) as mock_resolve, \
         patch("app.services.AdminWriteService.AdminWriteService._log_action") as mock_log:
        res_403 = c_user.post("/admin/orders/ord1/resolve-issue", json={"action": "cancel"})
        assert res_403.status_code == 403

        res_200 = c_super.post(
            "/admin/orders/ord1/resolve-issue",
            json={"action": "cancel", "note": "soporte"},
        )
        assert res_200.status_code == 200
        mock_resolve.assert_called_once_with(
            "ord1",
            "cancel",
            "sa1",
            is_support=True,
            note="soporte",
            new_time=None,
            new_rider=None,
            contact=None,
        )
        mock_log.assert_called_once()
        assert mock_log.call_args.args[1] == "resolve_delivery_issue"


def test_admin_wrapper_search_partes_delegates(monkeypatch):
    monkeypatch.delenv("ADMIN_INTERNAL_TOKEN", raising=False)
    app = FastAPI()

    @app.middleware("http")
    async def _inject(request: Request, call_next):
        request.state.user = {"uid": "sa1", "super_admin": True}
        return await call_next(request)

    app.dependency_overrides[AdminRouter.get_mysql_db] = lambda: MagicMock()
    app.include_router(AdminRouter.adminRouter)
    client = TestClient(app)

    c_user = _test_app(AdminRouter.adminRouter, user_state={"uid": "u1", "super_admin": False})
    payload = {
        "page": 0,
        "itemsPerPage": 10,
        "historicoBusqueda": {"criterio": "faro", "usuario": "sa1"},
    }
    with patch("app.dependencies.super_admin._is_user_disabled", return_value=False), \
         patch("app.routers.AdminRouter.search_partes_paginator", return_value={"data": [], "total": 0}) as mock_search:
        assert c_user.post("/admin/part-catalog/search-partes", json=payload).status_code == 403
        res = client.post("/admin/part-catalog/search-partes", json=payload)
        assert res.status_code == 200
        assert res.json()["body"]["total"] == 0
        mock_search.assert_called_once()


def test_admin_wrapper_groups_find_bulk_delegates(monkeypatch):
    from bson import ObjectId

    valid_gid = str(ObjectId())
    monkeypatch.delenv("ADMIN_INTERNAL_TOKEN", raising=False)
    c_user = _test_app(AdminRouter.adminRouter, user_state={"uid": "u1", "super_admin": False})
    c_super = _test_app(AdminRouter.adminRouter, user_state={"uid": "sa1", "super_admin": True})

    with patch("app.dependencies.super_admin._is_user_disabled", return_value=False), \
         patch("app.services.GroupService.find_bulk", return_value=[{"_id": valid_gid, "name": "Store 1"}]) as mock_bulk:
        assert c_user.post("/admin/groups/find-bulk", json={"groups_ids": [valid_gid]}).status_code == 403
        assert c_super.post("/admin/groups/find-bulk", json={"groups_ids": ["bad-id"]}).status_code == 400
        assert c_super.post("/admin/groups/find-bulk", json={"groups_ids": [str(ObjectId()) for _ in range(201)]}).status_code == 400
        res = c_super.post("/admin/groups/find-bulk", json={"groups_ids": [valid_gid]})
        assert res.status_code == 200
        mock_bulk.assert_called_once_with([valid_gid])


def test_super_admin_claim_gives_zero_ambient_bypass_on_tenant_routes():
    from bson import ObjectId

    # 1. is_super_admin_request always returns False
    assert is_super_admin_request(_req(user={"uid": "admin-uid", "super_admin": True})) is False

    # 2. GET /users/victim-uid as super_admin returns 403
    user_client = _test_app(
        UserRouter.userRouter,
        user_state={"uid": "admin-uid", "super_admin": True},
    )
    with patch("app.routers.UserRouter.userService.find_user", return_value={"uid": "victim-uid", "groups": ["g1"]}):
        assert user_client.get("/users/victim-uid").status_code == 403

    # 3. POST /order/{id}/resolve-issue on OrderRouter passes is_support=False
    order_client = _test_app(
        OrderRouter.orderRouter,
        user_state={"uid": "admin-uid", "super_admin": True},
    )
    with patch("app.services.IssueResolutionService.resolve_issue", return_value={}) as mock_resolve:
        res = order_client.post("/order/ord1/resolve-issue", json={"action": "cancel"})
        assert res.status_code == 200
        assert mock_resolve.call_args.kwargs["is_support"] is False

    # 4. Mostrador folio claimability denies non-member super_admin with 403
    folio_id = str(ObjectId())
    origin_gid = str(ObjectId())
    folio_doc = {
        "_id": ObjectId(folio_id),
        "origin_group_id": origin_gid,
        "customer": {"type": "registered", "user_uid": "owner-uid", "group_id": str(ObjectId())},
        "share_token": "tok-123",
    }
    with patch.object(MostradorFolioService.folioRepository, "find_by_id", return_value=folio_doc), \
         patch("app.dependencies.group_auth.user_belongs_to_group", return_value=False):
        with pytest.raises(HTTPException) as exc:
            MostradorFolioService.assert_folio_claimable_by_caller(
                folio_id,
                "admin-uid",
                claims={"uid": "admin-uid", "super_admin": True},
            )
        assert exc.value.status_code == 403
        info = MostradorFolioService.get_redirect_info_for_claims(
            folio_id,
            {"uid": "admin-uid", "super_admin": True},
        )
        assert info["share_token"] is None
