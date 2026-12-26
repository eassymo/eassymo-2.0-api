"""Security Wave 4 Slice 4A tests: router rate limits, Turnstile guards, and MAX_FILES_PER_UPLOAD = 5."""

import asyncio
import json as _json
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.parse import urlsplit

# Stub database module before importing any app.* modules (offline sandbox).
dbm = sys.modules.setdefault("app.config.database", MagicMock())
import app.config

app.config.database = dbm

import pytest
from fastapi import FastAPI, Request

from app.dependencies import group_auth
from app.middleware import rate_limit
from app.repositories import GroupRepository as group_repository
from app.repositories import GuestDeliveryProfileRepository as guest_profile_repository
from app.repositories import OrderRepository as order_repository
from app.routers.DeliveryRouter import deliveryRouter
from app.routers.MostradorFolioRouter import mostradorRouter
from app.routers.NetworkRouter import networkRouter
from app.routers.OrderRouter import orderRouter
from app.routers.PartRequestRouter import partRequestRouter
from app.routers.PhotoRouter import photoRouter
from app.routers.TeamMemberInviteRouter import teamMemberInviteRouter
from app.routers.UserRouter import userRouter
from app.schemas.GuestDeliveryProfile import GuestDeliveryProfileStatus
from app.services import DeliveryService as delivery_service
from app.services import MostradorFolioService as folio_service
from app.services import NetworkService as network_service
from app.services import OrderService as order_service
from app.services import PartRequestService as part_request_service
from app.services import RouteService as route_service
from app.services import TeamMemberInviteService as team_member_invite_service
from app.services import UploadPictureService as upload_picture_service
from app.services import UserService as user_service
from app.services import WhatsappIntakeVerificationService as wa_intake_mod
from app.services import authz


GROUP_ID = "507f1f77bcf86cd799439012"
PR_ID = "507f1f77bcf86cd799439031"
ORDER_ID = "507f1f77bcf86cd799439021"
FOLIO_ID = "507f1f77bcf86cd799439011"


def _encode_multipart(files, boundary="----EassymoTestBoundary"):
    """Encode list of (field_name, filename, content_bytes, content_type)."""
    chunks = []
    for field_name, filename, content, content_type in files:
        chunks.append(f"--{boundary}\r\n".encode())
        chunks.append(
            f'Content-Disposition: form-data; name="{field_name}"; filename="{filename}"\r\n'.encode()
        )
        chunks.append(f"Content-Type: {content_type}\r\n\r\n".encode())
        chunks.append(content)
        chunks.append(b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode())
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


class _LocalAsgiClient:
    """Minimal ASGI client supporting response headers and multipart uploads."""

    def __init__(self, app):
        self.app = app

    def request(self, method, url, headers=None, json=None, files=None, client_ip="203.0.113.10"):
        parts = urlsplit(url)
        raw_headers = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
        if files is not None:
            body, content_type = _encode_multipart(files)
            raw_headers.append((b"content-type", content_type.encode()))
            raw_headers.append((b"content-length", str(len(body)).encode()))
        elif json is not None:
            body = _json.dumps(json).encode()
            raw_headers.append((b"content-type", b"application/json"))
            raw_headers.append((b"content-length", str(len(body)).encode()))
        else:
            body = b""

        captured = {"status": None, "headers": {}, "body": b""}
        sent = False
        done = None

        async def receive():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            await done.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.start":
                captured["status"] = message["status"]
                captured["headers"] = {
                    k.decode().lower(): v.decode() for k, v in message.get("headers", [])
                }
            elif message["type"] == "http.response.body":
                captured["body"] += message.get("body", b"")
                if not message.get("more_body"):
                    done.set()

        scope = {
            "type": "http",
            "asgi": {"spec_version": "2.3", "version": "3.0"},
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "path": parts.path,
            "raw_path": parts.path.encode(),
            "query_string": parts.query.encode(),
            "headers": raw_headers,
            "client": (client_ip, 12345),
            "server": ("testserver", 80),
        }

        async def run():
            nonlocal done
            done = asyncio.Event()
            await self.app(scope, receive, send)

        asyncio.run(run())
        raw = captured["body"]
        return SimpleNamespace(
            status_code=captured["status"],
            headers=captured["headers"],
            text=raw.decode(errors="replace"),
            json=lambda: _json.loads(raw or b"null"),
        )

    def get(self, url, **kwargs):
        return self.request("GET", url, **kwargs)

    def post(self, url, **kwargs):
        return self.request("POST", url, **kwargs)


def _make_app() -> _LocalAsgiClient:
    app = FastAPI()

    @app.middleware("http")
    async def inject_user(request: Request, call_next):
        uid = request.headers.get("x-test-uid")
        if uid:
            request.state.user = {
                "uid": uid,
                "super_admin": request.headers.get("x-test-admin") == "1",
            }
        gid = request.headers.get("groupselected")
        if gid:
            request.state.groupSelected = gid
        return await call_next(request)

    app.include_router(photoRouter)
    app.include_router(mostradorRouter)
    app.include_router(deliveryRouter)
    app.include_router(networkRouter)
    app.include_router(teamMemberInviteRouter)
    app.include_router(orderRouter)
    app.include_router(partRequestRouter)
    app.include_router(userRouter)
    return _LocalAsgiClient(app)


def _image_files(count: int):
    return [("files", f"p{i}.jpg", b"jpegdata", "image/jpeg") for i in range(count)]


@pytest.fixture(autouse=True)
def reset_env(monkeypatch):
    monkeypatch.setenv("RATE_LIMIT_MODE", "enforce")
    monkeypatch.setenv("TURNSTILE_MODE", "off")
    monkeypatch.delenv("TURNSTILE_SECRET_KEY", raising=False)
    rate_limit.reset_rate_limiter()
    yield
    rate_limit.reset_rate_limiter()


# ---------------------------------------------------------------------------
# Upload count cap (MAX_FILES_PER_UPLOAD = 5)
# ---------------------------------------------------------------------------


def test_upload_photo_rejects_6_files_and_allows_5(monkeypatch):
    client = _make_app()
    mock_upload = MagicMock(return_value={"urls": ["https://cdn/1.jpg"]})
    monkeypatch.setattr(upload_picture_service, "upload_user_photos", mock_upload)

    r6 = client.post("/photo/", headers={"x-test-uid": "u-1"}, files=_image_files(6))
    assert r6.status_code == 400
    assert "Máximo 5 fotos por envío." in r6.text
    mock_upload.assert_not_called()

    r5 = client.post("/photo/", headers={"x-test-uid": "u-1"}, files=_image_files(5))
    assert r5.status_code == 200
    mock_upload.assert_called_once()
    assert len(mock_upload.call_args.args[0]) == 5


def test_upload_guest_photo_rejects_6_files_and_allows_5(monkeypatch):
    client = _make_app()
    monkeypatch.setattr(
        guest_profile_repository,
        "find_by_token",
        MagicMock(return_value={"status": GuestDeliveryProfileStatus.ACTIVE}),
    )
    monkeypatch.setattr(order_repository, "find_one", MagicMock(return_value={"_id": ORDER_ID}))
    mock_upload = MagicMock(return_value={"urls": ["https://cdn/g.jpg"]})
    monkeypatch.setattr(upload_picture_service, "upload_guest_photos", mock_upload)

    headers = {"X-Guest-Token": "guest-tok-1"}
    r6 = client.post("/photo/guest", headers=headers, files=_image_files(6))
    assert r6.status_code == 400
    assert "Máximo 5 fotos por envío." in r6.text
    mock_upload.assert_not_called()

    r5 = client.post("/photo/guest", headers=headers, files=_image_files(5))
    assert r5.status_code == 200
    mock_upload.assert_called_once()
    assert len(mock_upload.call_args.args[0]) == 5


def test_tube_upload_photos_rejects_6_files_and_allows_5(monkeypatch):
    client = _make_app()
    monkeypatch.setattr(folio_service, "require_tube_token", MagicMock(return_value=FOLIO_ID))
    mock_upload = MagicMock(return_value=["https://cdn/t.jpg"])
    monkeypatch.setattr(upload_picture_service, "upload_tube_photos", mock_upload)

    r6 = client.post("/mostrador/tube/tube-tok-1/photos", files=_image_files(6))
    assert r6.status_code == 400
    assert "Máximo 5 fotos por envío." in r6.text
    mock_upload.assert_not_called()

    r5 = client.post("/mostrador/tube/tube-tok-1/photos", files=_image_files(5))
    assert r5.status_code == 200
    mock_upload.assert_called_once()
    assert len(mock_upload.call_args.args[0]) == 5


# ---------------------------------------------------------------------------
# Rate limits (429 + Retry-After)
# ---------------------------------------------------------------------------


def test_by_folio_rate_limit_429_and_retry_after(monkeypatch):
    client = _make_app()
    monkeypatch.setattr(folio_service, "resolve_import_for_request", MagicMock(return_value={"ok": True}))

    for i in range(20):
        res = client.get(f"/mostrador/by-folio/ABC{i}", headers={"x-test-uid": "clerk-1"})
        assert res.status_code == 200, f"request {i+1} failed: {res.status_code} {res.text}"

    blocked = client.get("/mostrador/by-folio/ABC99", headers={"x-test-uid": "clerk-1"})
    assert blocked.status_code == 429
    assert int(blocked.headers["retry-after"]) >= 1

    # Different authenticated uid on same shop NAT IP must not be throttled.
    other = client.get("/mostrador/by-folio/ABC100", headers={"x-test-uid": "clerk-2"})
    assert other.status_code == 200


def test_delivery_route_legs_rate_limit_429_and_retry_after(monkeypatch):
    client = _make_app()
    monkeypatch.setattr(delivery_service, "require_active_guest", MagicMock(return_value=True))
    monkeypatch.setattr(route_service, "get_route_legs", MagicMock(return_value=[]))
    payload = {"origin": {"lat": 19.4, "lng": -99.1}, "stops": []}
    headers = {"X-Guest-Token": "rider-guest-1"}

    for i in range(30):
        res = client.post("/delivery/route-legs", headers=headers, json=payload)
        assert res.status_code == 200, f"request {i+1} failed: {res.status_code} {res.text}"

    blocked = client.post("/delivery/route-legs", headers=headers, json=payload)
    assert blocked.status_code == 429
    assert int(blocked.headers["retry-after"]) >= 1


def test_network_send_invite_rate_limit_429_and_retry_after(monkeypatch):
    client = _make_app()
    monkeypatch.setattr(
        "app.routers.NetworkRouter.assert_any_group_membership",
        MagicMock(return_value="u-1"),
    )
    monkeypatch.setattr(
        network_service,
        "sendNetworkInvitationMessage",
        MagicMock(return_value={"status": "sent"}),
    )
    payload = {"creator_group": GROUP_ID, "finalContactInfo": "5512345678", "type": 1}
    headers = {"x-test-uid": "u-1", "groupselected": GROUP_ID}

    for i in range(10):
        res = client.post("/network/send-invite", headers=headers, json=payload)
        assert res.status_code == 201, f"request {i+1} failed: {res.status_code} {res.text}"

    blocked = client.post("/network/send-invite", headers=headers, json=payload)
    assert blocked.status_code == 429
    assert int(blocked.headers["retry-after"]) >= 1


def test_tube_photos_rate_limit_429_and_retry_after(monkeypatch):
    client = _make_app()
    monkeypatch.setattr(folio_service, "require_tube_token", MagicMock(return_value=FOLIO_ID))
    monkeypatch.setattr(upload_picture_service, "upload_tube_photos", MagicMock(return_value=["https://cdn/t.jpg"]))

    for i in range(20):
        res = client.post("/mostrador/tube/tube-tok-rate/photos", files=_image_files(1))
        assert res.status_code == 200, f"request {i+1} failed: {res.status_code} {res.text}"

    blocked = client.post("/mostrador/tube/tube-tok-rate/photos", files=_image_files(1))
    assert blocked.status_code == 429
    assert int(blocked.headers["retry-after"]) >= 1


def test_paid_and_enumeration_routes_enforce_configured_limits(monkeypatch):
    client = _make_app()
    headers = {"x-test-uid": "u-paid", "groupselected": GROUP_ID}

    # POST /partRequest/{id}/send-reminder (10/60s)
    monkeypatch.setattr(group_auth, "require_group_membership_from_header", MagicMock(return_value=GROUP_ID))
    monkeypatch.setattr(part_request_service, "send_seller_reminder", MagicMock(return_value=1))
    for _ in range(10):
        assert client.post(
            f"/partRequest/{PR_ID}/send-reminder",
            headers=headers,
            json={"pending_group_ids": []},
        ).status_code == 200
    r = client.post(
        f"/partRequest/{PR_ID}/send-reminder",
        headers=headers,
        json={"pending_group_ids": []},
    )
    assert r.status_code == 429 and int(r.headers["retry-after"]) >= 1

    # POST /team-member-invite (10/60s)
    monkeypatch.setattr(authz, "selected_group", MagicMock(return_value=GROUP_ID))
    monkeypatch.setattr(authz, "can_invite_with_role", MagicMock(return_value=(True, "")))
    monkeypatch.setattr(team_member_invite_service, "insert", MagicMock(return_value={"_id": "inv1"}))
    for _ in range(10):
        assert client.post(
            "/team-member-invite",
            headers=headers,
            json={"group": GROUP_ID, "role": "210"},
        ).status_code == 200
    r = client.post("/team-member-invite", headers=headers, json={"group": GROUP_ID, "role": "210"})
    assert r.status_code == 429 and int(r.headers["retry-after"]) >= 1

    # POST /order/assign-delivery (10/60s)
    monkeypatch.setattr(order_service, "assign_delivery", MagicMock(return_value={"ok": True}))
    for _ in range(10):
        assert client.post(
            "/order/assign-delivery",
            headers=headers,
            json={"order_id": ORDER_ID, "assignment_type": "internal", "user_id": "r1"},
        ).status_code == 200
    r = client.post(
        "/order/assign-delivery",
        headers=headers,
        json={"order_id": ORDER_ID, "assignment_type": "internal", "user_id": "r1"},
    )
    assert r.status_code == 429 and int(r.headers["retry-after"]) >= 1

    # POST /users/me/whatsapp-intake/start (10/60s)
    monkeypatch.setattr(
        "app.routers.UserRouter.require_group_membership_from_header",
        MagicMock(return_value=GROUP_ID),
    )
    mock_wa = MagicMock()
    mock_wa.return_value.start.return_value = {"token": "t1"}
    monkeypatch.setattr("app.routers.UserRouter.WhatsappIntakeVerificationService", mock_wa)
    for _ in range(10):
        assert client.post(
            "/users/me/whatsapp-intake/start",
            headers=headers,
            json={"phone": "5512345678"},
        ).status_code == 200
    r = client.post("/users/me/whatsapp-intake/start", headers=headers, json={"phone": "5512345678"})
    assert r.status_code == 429 and int(r.headers["retry-after"]) >= 1

    # GET /partRequest/{id}/buyer-route (30/60s)
    monkeypatch.setattr(authz, "effective_grants", MagicMock(return_value={"offers.view_incoming"}))
    monkeypatch.setattr(part_request_service, "get_buyer_route", MagicMock(return_value={"legs": []}))
    for _ in range(30):
        assert client.get(f"/partRequest/{PR_ID}/buyer-route", headers=headers).status_code == 200
    r = client.get(f"/partRequest/{PR_ID}/buyer-route", headers=headers)
    assert r.status_code == 429 and int(r.headers["retry-after"]) >= 1

    # GET /users (30/60s)
    monkeypatch.setattr(group_repository, "find", MagicMock(return_value=[{"_id": GROUP_ID}]))
    monkeypatch.setattr(user_service, "find_users", MagicMock(return_value=[]))
    for _ in range(30):
        assert client.get("/users?search_argument=abc", headers=headers).status_code == 200
    r = client.get("/users?search_argument=abc", headers=headers)
    assert r.status_code == 429 and int(r.headers["retry-after"]) >= 1


# ---------------------------------------------------------------------------
# Turnstile enforcement on public guest writes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path,kwargs",
    [
        ("/mostrador/public/share-tok-1/order", {"json": {"piece_id": "p1", "option_index": 0}}),
        ("/mostrador/tube/tube-tok-1/photos", {"files": _image_files(1)}),
        ("/delivery-invite/del-tok-1/accept", {}),
    ],
)
def test_turnstile_enforce_blocks_missing_token_and_off_allows(monkeypatch, path, kwargs):
    client = _make_app()
    monkeypatch.setattr(folio_service, "folio_id_for_customer_change", MagicMock(return_value=FOLIO_ID))
    monkeypatch.setattr(folio_service, "order_piece", MagicMock(return_value={"_id": FOLIO_ID}))
    monkeypatch.setattr(folio_service, "customer_view", MagicMock(return_value={"_id": FOLIO_ID}))
    monkeypatch.setattr(folio_service, "require_tube_token", MagicMock(return_value=FOLIO_ID))
    monkeypatch.setattr(upload_picture_service, "upload_tube_photos", MagicMock(return_value=["https://cdn/t.jpg"]))
    monkeypatch.setattr(delivery_service, "accept_invite", MagicMock(return_value={"ok": True}))

    monkeypatch.setenv("TURNSTILE_MODE", "off")
    assert client.post(path, **kwargs).status_code == 200

    monkeypatch.setenv("TURNSTILE_MODE", "enforce")
    monkeypatch.setenv("TURNSTILE_SECRET_KEY", "test-secret")
    blocked = client.post(path, **kwargs)
    assert blocked.status_code == 403

    mock_ok = MagicMock(ok=True)
    mock_ok.json.return_value = {"success": True}
    with patch.object(rate_limit.requests, "post", return_value=mock_ok):
        allowed = client.post(path, headers={"X-Turnstile-Token": "valid-tok"}, **kwargs)
    assert allowed.status_code == 200


def test_all_public_and_tube_routes_have_rate_limit_and_turnstile_wired():
    """Verify every required public view/catalog and guest mutation route has the right dependencies."""
    route_map = {}
    for route in [*mostradorRouter.routes, *deliveryRouter.routes]:
        methods = getattr(route, "methods", set()) or set()
        for m in methods:
            route_map[(m, route.path)] = route

    public_views = [
        ("GET", "/mostrador/public/redirect-info/{folio_id}"),
        ("GET", "/mostrador/public/{share_token}"),
        ("POST", "/mostrador/public/{share_token}/search-parts"),
        ("GET", "/mostrador/public/{share_token}/brands"),
        ("GET", "/mostrador/public/{share_token}/guarantees"),
        ("GET", "/mostrador/tube/{tube_token}"),
        ("GET", "/mostrador/tube/{tube_token}/brands"),
        ("GET", "/mostrador/tube/{tube_token}/guarantees"),
        ("GET", "/delivery-invite/{token}"),
    ]
    for key in public_views:
        assert key in route_map, f"missing route {key}"
        deps = [d.dependency for d in route_map[key].dependencies]
        assert len(deps) >= 1, f"{key} missing rate_limit_dependency"

    public_mutations = [
        ("POST", "/mostrador/public/{share_token}/order"),
        ("DELETE", "/mostrador/public/{share_token}/order/{piece_id}"),
        ("POST", "/mostrador/public/{share_token}/pieces"),
        ("DELETE", "/mostrador/public/{share_token}/pieces/{piece_id}"),
        ("POST", "/mostrador/public/{share_token}/pieces/{piece_id}/options"),
        ("POST", "/mostrador/public/{share_token}/confirm"),
        ("POST", "/mostrador/public/{share_token}/invite-shop"),
        ("POST", "/mostrador/public/{share_token}/claim-guest"),
        ("POST", "/mostrador/tube/{tube_token}/options"),
        ("POST", "/mostrador/tube/{tube_token}/photos"),
        ("POST", "/delivery-invite/{token}/accept"),
    ]
    for key in public_mutations:
        assert key in route_map, f"missing route {key}"
        deps = [d.dependency for d in route_map[key].dependencies]
        assert len(deps) >= 2, f"{key} missing rate_limit and/or turnstile dependency"
        assert rate_limit.verify_turnstile_if_enabled in deps, f"{key} missing verify_turnstile_if_enabled"

    # Firebase-authenticated claim routes + auth-exempt guest routes all enforce rate limits.
    all_route_map = {}
    for route in [*mostradorRouter.routes, *deliveryRouter.routes, *orderRouter.routes]:
        for m in (getattr(route, "methods", set()) or set()):
            all_route_map[(m, route.path)] = route

    rate_limited_only = [
        ("GET", "/mostrador/public/my-folios"),
        ("POST", "/mostrador/public/{share_token}/claim-account"),
        ("POST", "/mostrador/public/{share_token}/create-taller-account"),
        ("POST", "/mostrador/public/{share_token}/finish-claim"),
        ("GET", "/delivery/guest-orders"),
        ("GET", "/delivery/guest-orders/{order_id}"),
        ("POST", "/delivery/confirm-pickup"),
        ("GET", "/delivery/guest-notifications"),
        ("POST", "/delivery/guest-notifications/read"),
        ("POST", "/delivery/report-failed"),
        ("POST", "/order/change-status"),
    ]
    for key in rate_limited_only:
        assert key in all_route_map, f"missing route {key}"
        deps = [d.dependency for d in all_route_map[key].dependencies]
        assert len(deps) >= 1, f"{key} missing rate_limit_dependency"


def test_rotating_guest_header_and_path_tokens_cannot_bypass_ip_limit(monkeypatch):
    client = _make_app()
    monkeypatch.setattr(folio_service, "require_tube_token", MagicMock(return_value=FOLIO_ID))
    monkeypatch.setattr(upload_picture_service, "upload_tube_photos", MagicMock(return_value=["https://cdn/t.jpg"]))

    for i in range(20):
        resp = client.post(
            f"/mostrador/tube/rotating-token-{i}/photos",
            headers={"X-Guest-Token": f"random-guest-{i}"},
            files=_image_files(1),
            client_ip="198.51.100.77",
        )
        assert resp.status_code == 200

    blocked = client.post(
        "/mostrador/tube/rotating-token-999/photos",
        headers={"X-Guest-Token": "random-guest-999"},
        files=_image_files(1),
        client_ip="198.51.100.77",
    )
    assert blocked.status_code == 429
    assert int(blocked.headers.get("retry-after", "0")) >= 1


def test_main_http_exception_handler_preserves_retry_after_header():
    import ast
    from pathlib import Path
    from fastapi import HTTPException
    from fastapi.responses import JSONResponse

    main_src = Path("main.py").read_text(encoding="utf-8")
    tree = ast.parse(main_src)
    fn_node = next(
        n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "http_exception_handler"
    )
    fn_node.decorator_list = []
    ns = {
        "Request": Request,
        "HTTPException": HTTPException,
        "JSONResponse": JSONResponse,
        "_IS_PROD": True,
        "_SECURITY_HEADERS": {"X-Content-Type-Options": "nosniff"},
        "logger": MagicMock(),
    }
    exec(compile(ast.Module(body=[fn_node], type_ignores=[]), "main.py", "exec"), ns)

    exc_429 = HTTPException(status_code=429, detail="Too many requests", headers={"Retry-After": "42"})
    resp_429 = asyncio.run(ns["http_exception_handler"](None, exc_429))
    assert resp_429.status_code == 429
    assert resp_429.headers["retry-after"] == "42"

    exc_503 = HTTPException(status_code=503, detail="Busy", headers={"Retry-After": "15"})
    resp_503 = asyncio.run(ns["http_exception_handler"](None, exc_503))
    assert resp_503.status_code == 503
    assert resp_503.headers["retry-after"] == "15"
    assert resp_503.headers["x-content-type-options"] == "nosniff"


def test_global_bundle_pem_is_valid_and_not_gitignored():
    import subprocess
    from pathlib import Path

    pem = Path("global-bundle.pem")
    assert pem.is_file() and pem.stat().st_size > 10_000
    assert "-----BEGIN CERTIFICATE-----" in pem.read_text(encoding="utf-8")
    chk = subprocess.run(["git", "check-ignore", "global-bundle.pem"], capture_output=True, text=True)
    assert chk.returncode != 0, f"global-bundle.pem is still gitignored: {chk.stdout}"
