"""Wave 3 Slice 3A security hygiene tests:
1. Production 5xx error masking (ResponseUtils + main.py) & API security headers + prod CORS lock
2. WhatsApp webhook signature lock in prod + masked phone numbers in logs
3. $regex escaping across BrandRepository, GuaranteeRepository, NonAcesVehiclesRepository,
   CensusRepository, AdminMetricsService, and PartRequestService.__format_search_arguments
4. UploadPictureService 64KB chunked size cap (file.size=None) & PIL magic-byte verification
5. PickupCodeRepository/Service Fernet encryption at rest (code_enc) + legacy plaintext fallback
6. AdminWhatsappUsageRouter CSV formula-injection escaping
"""

import asyncio
import base64
import csv
import hashlib
import io
import re
import sys
from unittest.mock import MagicMock, patch

import pytest
from cryptography.fernet import Fernet
from fastapi import HTTPException
from PIL import Image

# Stub database module before importing app.* modules that access database.db at import time.
_dbm = MagicMock()
sys.modules.setdefault("app.config.database", _dbm)
import app.config  # noqa: E402

app.config.database = _dbm

import main  # noqa: E402
from app.repositories import (  # noqa: E402
    BrandRepository,
    CensusRepository,
    GuaranteeRepository,
    NonAcesVehiclesRepository,
    PickupCodeRepository,
)
from app.routers import AdminWhatsappUsageRouter  # noqa: E402
from app.services import (  # noqa: E402
    AdminMetricsService,
    PartRequestService,
    PickupCodeService,
    UploadPictureService,
)
from app.services.WhatsappInboundService import WhatsappInboundService  # noqa: E402
from app.utils import ResponseUtils  # noqa: E402


def _make_png_bytes(width: int = 16, height: int = 16) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), (10, 120, 220)).save(buf, format="PNG")
    return buf.getvalue()


def _make_jpeg_bytes(width: int = 16, height: int = 16) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), (220, 120, 10)).save(buf, format="JPEG")
    return buf.getvalue()


async def _asgi_request(method: str, path: str, headers=None, *, raise_server_exceptions: bool = True):
    raw_headers = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    captured = {"status": None, "headers": {}, "body": b""}
    sent = False

    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": b"", "more_body": False}
        return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == "http.response.start":
            captured["status"] = message["status"]
            captured["headers"] = {
                k.decode().lower(): v.decode() for k, v in message.get("headers", [])
            }
        elif message["type"] == "http.response.body":
            captured["body"] += message.get("body", b"")

    scope = {
        "type": "http",
        "asgi": {"spec_version": "2.3", "version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": raw_headers,
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
    }
    if raise_server_exceptions:
        await main.app(scope, receive, send)
    else:
        try:
            await main.app(scope, receive, send)
        except Exception:
            if captured["status"] is None:
                raise
    return captured["status"], captured["headers"], captured["body"]


# ── 1. ResponseUtils & main.py 5xx masking, security headers, prod CORS ──────


def test_response_utils_masks_5xx_and_unhandled_in_prod(monkeypatch, caplog):
    monkeypatch.setattr(ResponseUtils, "_IS_PROD", True)

    with caplog.at_level("ERROR"):
        res_500 = ResponseUtils.get_unsuccessful_response(
            HTTPException(status_code=500, detail="pymongo E11000 collection: secret")
        )
    assert res_500 == {"error": "Internal server error"}
    assert "pymongo E11000" not in str(res_500)
    assert any("pymongo E11000" in rec.getMessage() for rec in caplog.records)

    res_502 = ResponseUtils.get_unsuccessful_response(
        HTTPException(status_code=502, detail="upstream db host 10.0.0.5")
    )
    assert res_502 == {"error": "Internal server error"}

    res_unhandled = ResponseUtils.get_unsuccessful_response(
        RuntimeError("secret connection string mongodb://admin:pass@host")
    )
    assert res_unhandled == {"error": "Internal server error"}


def test_response_utils_preserves_4xx_and_typed_errors_in_prod(monkeypatch):
    monkeypatch.setattr(ResponseUtils, "_IS_PROD", True)

    res_403 = ResponseUtils.get_unsuccessful_response(
        HTTPException(status_code=403, detail="No tienes acceso.")
    )
    assert "No tienes acceso." in res_403["error"]

    class TypedErr(HTTPException):
        def __init__(self):
            super().__init__(status_code=409, detail="Límite alcanzado")
            self.code = "seller_cap_exceeded"
            self.message = "Límite alcanzado"
            self.data = {"max_allowed": 20}

    assert ResponseUtils.get_unsuccessful_response(TypedErr()) == {
        "error": "Límite alcanzado",
        "code": "seller_cap_exceeded",
        "data": {"max_allowed": 20},
    }


def test_response_utils_string_in_prod_avoids_spurious_exc_info(monkeypatch, caplog):
    monkeypatch.setattr(ResponseUtils, "_IS_PROD", True)
    with caplog.at_level("ERROR"):
        res = ResponseUtils.get_unsuccessful_response("Notification not found")
    assert res == {"error": "Internal server error"}
    assert caplog.records
    assert all(not rec.exc_info for rec in caplog.records)
    assert "NoneType: None" not in caplog.text


def test_main_http_exception_handler_masks_5xx_in_prod(monkeypatch, caplog):
    monkeypatch.setattr(main, "_IS_PROD", True)
    with caplog.at_level("ERROR"):
        resp = asyncio.run(
            main.http_exception_handler(
                MagicMock(), HTTPException(status_code=500, detail="secret stack trace")
            )
        )
    assert resp.status_code == 500
    assert resp.body == b'{"detail":"Internal server error"}'
    assert resp.headers.get("x-content-type-options") == "nosniff"
    assert resp.headers.get("x-frame-options") == "DENY"
    assert resp.headers.get("referrer-policy") == "no-referrer"
    assert any("secret stack trace" in rec.getMessage() for rec in caplog.records)

    monkeypatch.setattr(main, "_IS_PROD", False)
    resp_dev_502 = asyncio.run(
        main.http_exception_handler(
            MagicMock(), HTTPException(status_code=502, detail="bad gateway")
        )
    )
    assert resp_dev_502.status_code == 502
    assert resp_dev_502.headers.get("x-content-type-options") == "nosniff"
    assert resp_dev_502.headers.get("x-frame-options") == "DENY"
    assert resp_dev_502.headers.get("referrer-policy") == "no-referrer"

    monkeypatch.setattr(main, "_IS_PROD", True)
    resp_404 = asyncio.run(
        main.http_exception_handler(
            MagicMock(), HTTPException(status_code=404, detail="No encontrado")
        )
    )
    assert resp_404.status_code == 404
    assert b"No encontrado" in resp_404.body


def test_main_emits_security_headers():
    status, headers, _ = asyncio.run(_asgi_request("GET", "/health"))
    assert status == 200
    assert headers.get("x-content-type-options") == "nosniff"
    assert headers.get("x-frame-options") == "DENY"
    assert headers.get("referrer-policy") == "no-referrer"


def test_main_emits_security_headers_on_500_401_and_options(monkeypatch):
    # 401 auth rejection
    status_401, headers_401, _ = asyncio.run(_asgi_request("GET", "/order"))
    assert status_401 == 401
    assert headers_401.get("x-content-type-options") == "nosniff"
    assert headers_401.get("x-frame-options") == "DENY"
    assert headers_401.get("referrer-policy") == "no-referrer"

    # OPTIONS CORS preflight
    status_opt, headers_opt, _ = asyncio.run(
        _asgi_request(
            "OPTIONS",
            "/order",
            headers={
                "Origin": "https://www.eassymo.mx",
                "Access-Control-Request-Method": "GET",
            },
        )
    )
    assert status_opt == 200
    assert headers_opt.get("x-content-type-options") == "nosniff"
    assert headers_opt.get("x-frame-options") == "DENY"
    assert headers_opt.get("referrer-policy") == "no-referrer"

    # Unhandled 500 exception (bypasses BaseHTTPMiddleware via ServerErrorMiddleware)
    async def _boom(_request):
        raise RuntimeError("boom secret db string")

    monkeypatch.setattr(main, "verify_token", _boom)
    status_500, headers_500, body_500 = asyncio.run(
        _asgi_request("GET", "/order", raise_server_exceptions=False)
    )
    assert status_500 == 500
    assert body_500 == b'{"detail":"Internal server error"}'
    assert headers_500.get("x-content-type-options") == "nosniff"
    assert headers_500.get("x-frame-options") == "DENY"
    assert headers_500.get("referrer-policy") == "no-referrer"


def test_main_cors_removes_stale_preview_and_locks_prod():
    stale = "https://eassymo-2-0-client-nw5q0qylv-fernando-francos-projects-1618c379.vercel.app"
    assert stale not in main.CORS_ALLOW_ORIGINS

    prod_origins, prod_regex = main._cors_config(True)
    assert stale not in prod_origins
    assert "https://eassymo-2-0-client-git-dev-eassymos-projects.vercel.app" not in prod_origins
    assert "https://eassymo-2-0-client.vercel.app" not in prod_origins
    assert "http://localhost:3000" not in prod_origins
    assert re.fullmatch(prod_regex, "https://www.eassymo.mx")
    assert re.fullmatch(prod_regex, "https://eassymo.mx")
    assert re.fullmatch(prod_regex, "https://www.eassymo.com")
    assert re.fullmatch(prod_regex, "https://eassymo.com")
    assert not re.fullmatch(prod_regex, "http://localhost:3000")
    assert not re.fullmatch(prod_regex, "http://127.0.0.1:3000")
    assert not re.fullmatch(prod_regex, stale)
    assert not re.fullmatch(prod_regex, "https://eassymo-2-0-client-git-dev-eassymos-projects.vercel.app")

    dev_origins, dev_regex = main._cors_config(False)
    assert stale not in dev_origins
    assert "https://eassymo-2-0-client-git-dev-eassymos-projects.vercel.app" in dev_origins
    assert re.fullmatch(dev_regex, "http://localhost:3000")
    assert re.fullmatch(dev_regex, "http://127.0.0.1:8080")
    assert re.fullmatch(dev_regex, "https://www.eassymo.mx")


# ── 2. WhatsApp webhook signature prod lock & phone masking in logs ──────────


def test_whatsapp_skip_signature_ignored_in_prod(monkeypatch, caplog):
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("WHATSAPP_WEBHOOK_SKIP_SIGNATURE", "true")
    monkeypatch.setenv("WHATSAPP_APP_SECRET", "top-secret")

    service = WhatsappInboundService()
    req = MagicMock(headers={})
    with caplog.at_level("WARNING"), pytest.raises(HTTPException) as exc:
        service.validate_signature(req, b'{"entry":[]}')
    assert exc.value.status_code == 403
    assert any("production" in rec.getMessage().lower() for rec in caplog.records)


def test_whatsapp_logs_mask_phone_numbers(caplog):
    service = WhatsappInboundService()
    service.auto_reply = True
    service.extract_enabled = False
    phone = "5215512345678"

    with patch("app.services.WhatsappInboundService.inbound_repo.insert_if_new", return_value=("id1", True)):
        with caplog.at_level("INFO"):
            service.persist_inbound({"message_sid": "wamid.1", "from_number": phone})
    assert phone not in caplog.text
    assert "***5678" in caplog.text

    caplog.clear()
    service.whatsapp_service = MagicMock()
    service.whatsapp_service.send_text_message.side_effect = HTTPException(status_code=500, detail="boom")
    with caplog.at_level("ERROR"):
        service.maybe_send_ack({"from_number": phone, "body": "hola"}, created=True)
    assert phone not in caplog.text
    assert "***5678" in caplog.text

    caplog.clear()
    service.intake_processor = MagicMock()
    service.intake_processor.flush_if_ready.side_effect = RuntimeError("fail")
    with caplog.at_level("ERROR"):
        service.debounced_flush(phone, 1, None)
    assert phone not in caplog.text
    assert "***5678" in caplog.text


# ── 3. $regex escaping across repositories & services ────────────────────────


@pytest.mark.parametrize("raw_term", ["(a+)+$", "[unclosed", "Filtro ( delantero )", "1.8L"])
def test_regex_inputs_are_escaped_and_compile_safely(raw_term):
    expected_escaped = re.escape(raw_term)

    # BrandRepository
    brands_col = MagicMock()
    with patch.object(BrandRepository, "database", MagicMock(db={"Brands": brands_col})):
        BrandRepository.find_by_label(raw_term)
    brand_query = brands_col.find.call_args.args[0]
    pattern = brand_query["label"]["$regex"]
    assert pattern == expected_escaped
    re.compile(pattern)

    # GuaranteeRepository
    guar_col = MagicMock()
    with patch.object(GuaranteeRepository, "database", MagicMock(db={"Guarantees": guar_col})):
        GuaranteeRepository.find_by_label(raw_term)
    guar_query = guar_col.find.call_args.args[0]
    pattern = guar_query["label"]["$regex"]
    assert pattern == expected_escaped
    re.compile(pattern)

    # NonAcesVehiclesRepository simple search
    non_aces_col = MagicMock()
    non_aces_col.find.return_value.limit.return_value = []
    with patch.object(NonAcesVehiclesRepository, "database", MagicMock(db={"NonAcesVehicles": non_aces_col})):
        NonAcesVehiclesRepository.find_non_aces_by_name_simple(raw_term, 2022)
    na_query = non_aces_col.find.call_args.args[0]
    pattern = na_query["$or"][0]["make"]["$regex"]
    assert pattern == expected_escaped
    re.compile(pattern)

    # CensusRepository geospatial text search
    census_col = MagicMock()
    census_col.aggregate.return_value = []
    with patch.object(CensusRepository, "database", MagicMock(db={"Census": census_col})):
        CensusRepository.find_with_geospatial({"$text": {"$search": f'"{raw_term}"'}}, 19.4, -99.1, 5000)
    pipeline = census_col.aggregate.call_args.args[0]
    match_stage = next(s for s in pipeline if "$match" in s)
    pattern = match_stage["$match"]["Entity_Name"]["$regex"]
    assert pattern == expected_escaped
    re.compile(pattern)

    # PartRequestService.__format_search_arguments (search_reduced)
    fmt = getattr(PartRequestService, "_PartRequestService__format_search_arguments", None) or getattr(
        PartRequestService, "__format_search_arguments"
    )
    filters = fmt(raw_term, None, None, None)
    or_clauses = filters["$and"][0]["$or"]
    for clause in or_clauses:
        regex_val = next(iter(clause.values()))["$regex"]
        assert regex_val == expected_escaped
        re.compile(regex_val)

    # AdminMetricsService regex list endpoints
    fake_db = MagicMock()
    fake_cursor = MagicMock()
    fake_cursor.sort.return_value.skip.return_value.limit.return_value = []
    fake_db.__getitem__.return_value.count_documents.return_value = 0
    fake_db.__getitem__.return_value.find.return_value = fake_cursor
    with patch.object(AdminMetricsService, "db", fake_db):
        AdminMetricsService.AdminMetricsService.list_part_requests(search=raw_term)
        pr_match = fake_db.__getitem__.return_value.count_documents.call_args.args[0]
        assert pr_match["$or"][0]["part"]["$regex"] == expected_escaped

        AdminMetricsService.AdminMetricsService.list_users(search=raw_term)
        u_match = fake_db.__getitem__.return_value.count_documents.call_args.args[0]
        assert u_match["$or"][0]["name"]["$regex"] == expected_escaped

        AdminMetricsService.AdminMetricsService.list_groups(search=raw_term)
        g_match = fake_db.__getitem__.return_value.count_documents.call_args.args[0]
        assert g_match["name"]["$regex"] == expected_escaped

        AdminMetricsService.AdminMetricsService.list_guarantees(search=raw_term)
        gr_match = fake_db.__getitem__.return_value.count_documents.call_args.args[0]
        assert gr_match["label"]["$regex"] == expected_escaped

        AdminMetricsService.AdminMetricsService.list_brands(search=raw_term)
        b_match = fake_db.__getitem__.return_value.count_documents.call_args.args[0]
        assert b_match["label"]["$regex"] == expected_escaped

        AdminMetricsService.AdminMetricsService.list_group_vehicles(maker=raw_term)
        gv_match = fake_db.__getitem__.return_value.count_documents.call_args.args[0]
        assert gv_match["maker"]["$regex"] == expected_escaped


# ── 4. UploadPictureService chunked size cap & magic-byte validation ─────────


def test_upload_rejects_spoofed_html_and_svg(monkeypatch):
    monkeypatch.setenv("AWS_BUCKET_NAME", "bucket")
    s3 = MagicMock()
    monkeypatch.setattr(UploadPictureService, "get_s3_client", lambda: s3)

    for payload in (b"<html><script>alert(1)</script></html>", b"<svg onload=alert(1)></svg>", b"not-an-image"):
        fake_file = MagicMock(
            content_type="image/jpeg",
            size=len(payload),
            filename="evil.jpg",
            file=io.BytesIO(payload),
        )
        with pytest.raises(HTTPException) as exc:
            UploadPictureService.put_object(fake_file, "test/evil.jpg", {"ContentType": "image/jpeg"})
        assert exc.value.status_code == 400
        assert "valid image" in exc.value.detail.lower()
    s3.upload_fileobj.assert_not_called()


def test_upload_rejects_spoofed_postscript_eps(monkeypatch):
    monkeypatch.setenv("AWS_BUCKET_NAME", "bucket")
    s3 = MagicMock()
    monkeypatch.setattr(UploadPictureService, "get_s3_client", lambda: s3)

    eps_payload = (
        b"%!PS-Adobe-3.0 EPSF-3.0\n"
        b"%%BoundingBox: 0 0 100 100\n"
        b"%%Title: evil.eps\n"
        b"showpage\n"
        b"%%EOF\n"
    )
    fake_file = MagicMock(
        content_type="image/jpeg",
        size=len(eps_payload),
        filename="evil.jpg",
        file=io.BytesIO(eps_payload),
    )
    with pytest.raises(HTTPException) as exc:
        UploadPictureService.put_object(fake_file, "test/evil.jpg", {"ContentType": "image/jpeg"})
    assert exc.value.status_code == 400
    assert "valid image" in exc.value.detail.lower()
    s3.upload_fileobj.assert_not_called()


def test_upload_aborts_chunked_stream_over_max_bytes_when_size_is_none(monkeypatch):
    monkeypatch.setenv("AWS_BUCKET_NAME", "bucket")
    s3 = MagicMock()
    monkeypatch.setattr(UploadPictureService, "get_s3_client", lambda: s3)

    chunk_size = 64 * 1024
    calls = {"count": 0}
    max_calls_allowed = (UploadPictureService.MAX_UPLOAD_BYTES // chunk_size) + 2

    class InfiniteStream:
        def seek(self, pos):
            pass

        def read(self, n=-1):
            calls["count"] += 1
            assert n == chunk_size, f"Expected 64KB chunk reads, got {n}"
            if calls["count"] > max_calls_allowed + 10:
                pytest.fail("Stream read did not abort immediately after exceeding MAX_UPLOAD_BYTES")
            return b"A" * n

    fake_file = MagicMock(
        content_type="image/png",
        size=None,
        filename="huge.png",
        file=InfiniteStream(),
    )
    with pytest.raises(HTTPException) as exc:
        UploadPictureService.put_object(fake_file, "test/huge.png", {"ContentType": "image/png"})
    assert exc.value.status_code == 400
    assert "maximum upload size" in exc.value.detail.lower()
    assert calls["count"] <= max_calls_allowed
    s3.upload_fileobj.assert_not_called()


def test_upload_accepts_real_png_and_jpeg(monkeypatch):
    monkeypatch.setenv("AWS_BUCKET_NAME", "bucket")
    s3 = MagicMock()
    monkeypatch.setattr(UploadPictureService, "get_s3_client", lambda: s3)

    for data, ctype, name in (
        (_make_png_bytes(), "image/png", "ok.png"),
        (_make_jpeg_bytes(), "image/jpeg", "ok.jpg"),
    ):
        fake_file = MagicMock(
            content_type=ctype,
            size=None,
            filename=name,
            file=io.BytesIO(data),
        )
        url = UploadPictureService.put_object(fake_file, f"test/{name}", {"ContentType": ctype})
        assert url == f"https://bucket.s3.amazonaws.com/test/{name}"
    assert s3.upload_fileobj.call_count >= 2


# ── 5. PickupCodeRepository & PickupCodeService encryption at rest ───────────


def test_pickup_code_encrypted_when_secret_set_and_readable_for_store(monkeypatch):
    secret = "super-secret-pickup-key-2026"
    monkeypatch.setenv("PICKUP_CODE_SECRET", secret)

    stored = {}
    col = MagicMock()

    def _update_one(flt, update, upsert=False):
        doc = stored.setdefault(flt["order_id"], {})
        for k, v in update.get("$set", {}).items():
            doc[k] = v
        for k in update.get("$unset", {}):
            doc.pop(k, None)

    col.update_one.side_effect = _update_one
    col.find_one.side_effect = lambda flt, proj=None: dict(stored[flt["order_id"]]) if flt["order_id"] in stored else None

    fake_db = MagicMock()
    fake_db.__getitem__.return_value = col
    with patch.object(PickupCodeRepository, "db", fake_db):
        PickupCodeRepository.upsert_code("order-1", "4821")
        raw = PickupCodeRepository.find("order-1")
        assert "code" not in raw
        assert isinstance(raw.get("code_enc"), str) and raw["code_enc"] != "4821"

        expected_key = base64.urlsafe_b64encode(hashlib.sha256(secret.encode("utf-8")).digest())
        assert Fernet(expected_key).decrypt(raw["code_enc"].encode("ascii")).decode("utf-8") == "4821"

        order = {"_id": "order-1", "status": "WAITING_FOR_COLLECTION", "offer": {"group_id": "g1"}}
        with patch.object(PickupCodeService, "repo", PickupCodeRepository), patch.object(
            PickupCodeService, "_user_in_group", return_value=True
        ):
            assert PickupCodeService.get_code_for_store(order, "seller-1") == "4821"
            assert PickupCodeService.verify_code("order-1", "4821").status == "ok"


def test_pickup_code_falls_back_to_legacy_plaintext_doc(monkeypatch):
    monkeypatch.setenv("PICKUP_CODE_SECRET", "super-secret-pickup-key-2026")
    legacy_doc = {
        "order_id": "order-legacy",
        "code": "7392",
        "attempts": 0,
        "total_attempts": 0,
        "locked_until": None,
        "retired": False,
    }
    col = MagicMock()
    col.find_one.return_value = dict(legacy_doc)
    fake_db = MagicMock()
    fake_db.__getitem__.return_value = col

    with patch.object(PickupCodeRepository, "db", fake_db), patch.object(
        PickupCodeService, "repo", PickupCodeRepository
    ), patch.object(PickupCodeService, "_user_in_group", return_value=True):
        order = {"_id": "order-legacy", "status": "WAITING_FOR_COLLECTION", "offer": {"group_id": "g1"}}
        assert PickupCodeService.get_code_for_store(order, "seller-1") == "7392"
        assert PickupCodeService.verify_code("order-legacy", "7392").status == "ok"


def test_pickup_code_decrypt_failure_does_not_burn_attempt():
    fake_repo = MagicMock()
    fake_repo.find.return_value = {
        "order_id": "order-enc-bad",
        "code_enc": "corrupted-ciphertext",
        "attempts": 0,
        "total_attempts": 0,
        "locked_until": None,
        "retired": False,
    }
    fake_repo.decrypt_code.return_value = None

    with patch.object(PickupCodeService, "repo", fake_repo):
        with pytest.raises(HTTPException) as exc:
            PickupCodeService.verify_code("order-enc-bad", "4821")
        assert exc.value.status_code == 503
    fake_repo.record_wrong_attempt.assert_not_called()
    fake_repo.lock_until.assert_not_called()
    fake_repo.retire.assert_not_called()


def test_pickup_code_reset_migrates_legacy_doc_and_unsets_plaintext(monkeypatch):
    secret = "super-secret-pickup-key-2026"
    monkeypatch.setenv("PICKUP_CODE_SECRET", secret)

    stored = {
        "order-legacy-reset": {
            "order_id": "order-legacy-reset",
            "code": "7392",
            "attempts": 2,
            "total_attempts": 2,
            "locked_until": None,
            "retired": False,
        }
    }
    col = MagicMock()

    def _update_one(flt, update, upsert=False):
        doc = stored.setdefault(flt["order_id"], {})
        for k, v in update.get("$set", {}).items():
            doc[k] = v
        for k in update.get("$unset", {}):
            doc.pop(k, None)

    col.update_one.side_effect = _update_one
    col.find_one.side_effect = (
        lambda flt, proj=None: dict(stored[flt["order_id"]]) if flt["order_id"] in stored else None
    )

    fake_db = MagicMock()
    fake_db.__getitem__.return_value = col
    with patch.object(PickupCodeRepository, "db", fake_db), patch.object(
        PickupCodeService, "repo", PickupCodeRepository
    ):
        new_code = PickupCodeService.reset_code("order-legacy-reset")

    assert col.update_one.call_count == 1
    update_doc = col.update_one.call_args.args[1]
    assert update_doc.get("$unset") == {"code": ""}
    doc = stored["order-legacy-reset"]
    assert "code" not in doc
    assert isinstance(doc.get("code_enc"), str) and doc["code_enc"] != new_code
    assert doc["attempts"] == 0 and doc["total_attempts"] == 0


# ── 6. AdminWhatsappUsageRouter CSV formula-injection escaping ───────────────


def test_admin_whatsapp_usage_csv_escapes_formulas():
    events = [
        {
            "created_at": "2026-12-26T10:00:00+00:00",
            "group_id": "=CMD|' /C calc'!A0",
            "uid": "+1+1",
            "burst_id": "-2+3",
            "tier_id": "@SUM(1,1)",
            "kind": "\t=1",
            "counted": "\r=2",
            "status": "ok",
            "prompt_tokens": 120,
            "completion_tokens": 45,
            "model": "gpt-4",
            "estimated_cost": -0.5,
            "enforcement_mode": "shadow",
            "usage_missing": False,
        }
    ]
    raw_csv = "".join(AdminWhatsappUsageRouter._csv_rows(iter(events)))
    rows = list(csv.DictReader(io.StringIO(raw_csv)))
    assert len(rows) == 1
    row = rows[0]
    assert row["group_id"] == "'=CMD|' /C calc'!A0"
    assert row["uid"] == "'+1+1"
    assert row["burst_id"] == "'-2+3"
    assert row["tier_id"] == "'@SUM(1,1)"
    assert row["kind"] == "'\t=1"
    assert row["counted"] == "'\r=2"
    assert row["status"] == "ok"
    assert row["prompt_tokens"] == "120"
    assert row["estimated_cost"] == "-0.5"
