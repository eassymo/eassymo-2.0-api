import asyncio
import sys
from unittest.mock import MagicMock

if "app.config.database" not in sys.modules:
    _db_stub = MagicMock()
    sys.modules["app.config.database"] = _db_stub
    import app.config

    app.config.database = _db_stub

import pytest

from app.config import api_surface


def test_resolve_api_surface_defaults_to_public_in_prod_and_forbids_all():
    assert api_surface.resolve_api_surface({"ENVIRONMENT": "production"}) == "public"
    assert (
        api_surface.resolve_api_surface(
            {"RAILWAY_ENVIRONMENT": "production", "API_SURFACE": "admin"}
        )
        == "admin"
    )
    with pytest.raises(RuntimeError, match="API_SURFACE"):
        api_surface.resolve_api_surface(
            {"ENVIRONMENT": "production", "API_SURFACE": "all"}
        )
    with pytest.raises(RuntimeError, match="API_SURFACE"):
        api_surface.resolve_api_surface({"ENVIRONMENT": "dev", "API_SURFACE": "bogus"})


def test_resolve_api_surface_defaults_to_all_outside_prod():
    assert api_surface.resolve_api_surface({}) == "all"
    assert api_surface.mounts_public_routers("public") is True
    assert api_surface.mounts_public_routers("all") is True
    assert api_surface.mounts_public_routers("admin") is False
    assert api_surface.mounts_admin_routers("public") is False
    assert api_surface.mounts_admin_routers("all") is True
    assert api_surface.mounts_admin_routers("admin") is True
    assert api_surface.runs_background_workers("public") is True
    assert api_surface.runs_background_workers("all") is True
    assert api_surface.runs_background_workers("admin") is False


def _route_paths(app) -> set[str]:
    paths: set[str] = set()

    def _walk(routes, prefix: str = "") -> None:
        for r in routes:
            orig = getattr(r, "original_router", None)
            if orig is not None:
                ctx = getattr(r, "include_context", None)
                inc_prefix = getattr(ctx, "prefix", "") if ctx is not None else ""
                _walk(orig.routes, prefix + inc_prefix)
            else:
                path = getattr(r, "path", None)
                if path:
                    paths.add(prefix + path)

    _walk(app.routes)
    return paths


def test_public_surface_unmounts_all_admin_routers_and_whatsapp_status():
    import main

    public_app = main.build_app("public")
    paths = _route_paths(public_app)
    assert "/health" in paths
    assert "/users/" in paths or any(p.startswith("/users") for p in paths)
    assert not any(p.startswith("/admin") for p in paths)
    assert "/whatsAppMessage/status/{message_sid}" not in paths


def test_admin_surface_mounts_only_health_and_admin_routers_and_skips_workers(monkeypatch):
    import main

    started = []
    monkeypatch.setattr(
        "app.routers.WhatsappRouter.inbound_service.start_intake_recovery",
        lambda: started.append("intake"),
    )
    monkeypatch.setattr(
        "app.services.notification_dispatcher.start",
        lambda: started.append("notif"),
    )
    admin_app = main.build_app("admin")
    paths = {
        p
        for p in _route_paths(admin_app)
        if p not in ("/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect")
    }
    assert "/health" in paths
    assert "/admin/whatsapp/status/{message_sid}" in paths
    assert all(p == "/health" or p.startswith("/admin") for p in paths)

    async def _run():
        async with admin_app.router.lifespan_context(admin_app):
            pass

    asyncio.run(_run())
    assert started == []


def test_admin_cors_uses_only_admin_origin_in_prod(monkeypatch):
    import main

    monkeypatch.setenv("ADMIN_APP_ORIGIN", "https://ops.eassymo.mx")
    origins, regex = main._cors_config(True, "admin")
    assert origins == ["https://ops.eassymo.mx"]
    assert regex is None
