import io
"""Uploads run in the thread pool with one shared S3 client, so a slow S3 call never
freezes the event loop, and nothing the caller sees (URLs, ExtraArgs, Photos docs) changes."""
import asyncio
import inspect
import re
import time
from unittest.mock import MagicMock, patch

import pytest

import main
from app.factories import AwsFactory
from app.routers import AdminRouter, MostradorFolioRouter, PhotoRouter
from app.services import UploadPictureService as svc

from PIL import Image

BUCKET = "bucket"
_buf = io.BytesIO()
Image.new("RGB", (2, 2), (1, 119, 217)).save(_buf, format="PNG")
PNG = _buf.getvalue()
BOUNDARY = "xBOUNDARYx"


def _multipart():
    body = (
        f"--{BOUNDARY}\r\n"
        'Content-Disposition: form-data; name="files"; filename="a.png"\r\n'
        "Content-Type: image/png\r\n\r\n"
    ).encode() + PNG + f"\r\n--{BOUNDARY}--\r\n".encode()
    return body, {"content-type": f"multipart/form-data; boundary={BOUNDARY}"}


async def _call(method, path, body=b"", headers=None):
    raw_headers = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    captured = {"status": None, "body": b""}
    sent = False
    done = asyncio.Event()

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
        elif message["type"] == "http.response.body":
            captured["body"] += message.get("body", b"")
            if not message.get("more_body"):
                done.set()

    scope = {
        "type": "http", "asgi": {"spec_version": "2.3", "version": "3.0"}, "http_version": "1.1",
        "method": method, "scheme": "http", "path": path, "raw_path": path.encode(),
        "query_string": b"", "headers": raw_headers,
        "client": ("10.0.0.8", 443), "server": ("testserver", 80),
    }
    await main.app(scope, receive, send)
    return captured["status"], captured["body"]


@pytest.fixture
def s3(monkeypatch):
    monkeypatch.setenv("AWS_BUCKET_NAME", BUCKET)
    monkeypatch.setattr("app.middleware.auth_middleware.verify_firebase_token",
                        lambda token: {"uid": "u1"})
    client = MagicMock()
    monkeypatch.setattr(svc, "get_s3_client", lambda: client)
    inserted = []
    monkeypatch.setattr(svc.photoRepository, "insert", lambda doc: inserted.append(doc))
    client.inserted = inserted
    return client


def _auth(headers):
    return {**headers, "authorization": "Bearer t"}


def test_upload_routes_are_sync():
    for fn in (PhotoRouter.upload_photo, PhotoRouter.upload_guest_photo,
               MostradorFolioRouter.tube_upload_photos, AdminRouter.access_upload_frame_screenshot):
        assert not inspect.iscoroutinefunction(fn), fn.__name__


def test_health_answers_during_slow_upload(s3):
    s3.upload_fileobj.side_effect = lambda *a, **k: time.sleep(1.0)
    body, headers = _multipart()

    async def scenario():
        upload = asyncio.create_task(_call("POST", "/photo", body, _auth(headers)))
        await asyncio.sleep(0.2)  # let the upload reach the slow S3 call
        start = time.perf_counter()
        status, _ = await _call("GET", "/health")
        elapsed = time.perf_counter() - start
        up_status, _ = await upload
        return status, elapsed, up_status

    status, elapsed, up_status = asyncio.run(scenario())
    assert status == 200 and up_status == 200
    assert elapsed < 0.3


def test_s3_client_is_reused():
    AwsFactory._build_s3_client.cache_clear()
    try:
        with patch.object(AwsFactory.boto3, "client") as client:
            AwsFactory.get_s3_client()
            AwsFactory.get_s3_client()
        assert client.call_count == 1
        assert client.call_args.args == ("s3",)
    finally:
        AwsFactory._build_s3_client.cache_clear()


def _file():
    f = MagicMock(content_type="image/png", size=len(PNG), filename="a.png", file=io.BytesIO(PNG))
    return f


def test_upload_urls_unchanged(s3):
    result = svc.upload_user_photos([_file()], "u1")
    assert re.match(r"^https://bucket\.s3\.amazonaws\.com/[0-9a-f-]{36}-a\.png$", result["body"][0])
    assert result["message:"] == "OK"
    args, kwargs = s3.upload_fileobj.call_args_list[0]
    assert "ExtraArgs" not in kwargs and len(args) == 3 and args[1] == BUCKET
    assert s3.inserted == [{"fileName": "a.png", "url": result["body"][0], "userId": "u1"}]

    s3.upload_fileobj.reset_mock()
    guest = svc.upload_guest_photos([_file()], "tok")
    assert re.match(r"^https://bucket\.s3\.amazonaws\.com/guest/tok/[0-9a-f-]{36}-a\.png$", guest["body"][0])
    assert s3.upload_fileobj.call_args_list[0].kwargs["ExtraArgs"] == {"ContentType": "image/png"}

    s3.upload_fileobj.reset_mock()
    tube = svc.upload_tube_photos([_file()], "tok")
    assert re.match(r"^https://bucket\.s3\.amazonaws\.com/tube/tok/[0-9a-f-]{36}-a\.png$", tube["body"][0])
    assert s3.upload_fileobj.call_args_list[0].kwargs["ExtraArgs"] == {"ContentType": "image/png"}
    assert len(s3.inserted) == 1  # only user photos hit the Photos collection


def test_s3_client_first_creation_is_thread_safe():
    import threading
    import time

    AwsFactory._build_s3_client.cache_clear()
    active, overlap = [0], [False]

    def slow_client(*_a, **_k):
        active[0] += 1
        overlap[0] = overlap[0] or active[0] > 1
        time.sleep(0.05)
        active[0] -= 1
        return object()

    try:
        with patch.object(AwsFactory.boto3, "client", side_effect=slow_client) as client:
            threads = [threading.Thread(target=AwsFactory.get_s3_client) for _ in range(8)]
            [t.start() for t in threads]
            [t.join() for t in threads]
        assert client.call_count == 1 and not overlap[0]
    finally:
        AwsFactory._build_s3_client.cache_clear()
