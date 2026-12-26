import io
from unittest.mock import MagicMock

import pytest
from PIL import Image

from app.services import UploadPictureService as svc
from app.services import thumbnails
from scripts.backfill_thumbnails import keys_needing_thumbs


def _png(width, height):
    out = io.BytesIO()
    Image.new("RGB", (width, height), (200, 30, 30)).save(out, format="PNG")
    return out.getvalue()


def _upload_file(data):
    return MagicMock(content_type="image/png", size=len(data), filename="a.png", file=io.BytesIO(data))


@pytest.fixture
def s3(monkeypatch):
    monkeypatch.setenv("AWS_BUCKET_NAME", "bucket")
    client = MagicMock()
    monkeypatch.setattr(svc, "get_s3_client", lambda: client)
    monkeypatch.setattr(svc.photoRepository, "insert", lambda doc: None)
    return client


def test_thumb_key():
    assert thumbnails.thumb_key("guest/t/x-a.png") == "thumbs/guest/t/x-a.png.jpg"


def test_make_thumbnail_scales_down():
    thumb = Image.open(io.BytesIO(thumbnails.make_thumbnail(_png(2000, 1000))))
    assert thumb.format == "JPEG" and thumb.size == (480, 240)


def test_make_thumbnail_small_image_not_upscaled():
    assert Image.open(io.BytesIO(thumbnails.make_thumbnail(_png(300, 200)))).size == (300, 200)


def test_make_thumbnail_applies_exif_orientation():
    out = io.BytesIO()
    exif = Image.Exif()
    exif[0x0112] = 6  # rotate 90 degrees: a 600x300 image displays as 300x600
    Image.new("RGB", (600, 300)).save(out, format="JPEG", exif=exif)
    assert Image.open(io.BytesIO(thumbnails.make_thumbnail(out.getvalue()))).size == (240, 480)


def test_make_thumbnail_garbage_returns_none():
    assert thumbnails.make_thumbnail(b"nope") is None


def test_upload_writes_thumbnail_next_to_original(s3):
    url = svc.upload_user_photos([_upload_file(_png(1000, 500))], "u1")["body"][0]
    original, thumb = s3.upload_fileobj.call_args_list
    assert url == f"https://bucket.s3.amazonaws.com/{original.args[2]}"
    assert thumb.args[2] == thumbnails.thumb_key(original.args[2])
    assert thumb.kwargs["ExtraArgs"] == {"ContentType": "image/jpeg"}


def test_upload_survives_thumbnail_failure(s3, monkeypatch):
    monkeypatch.setattr(svc, "make_thumbnail", MagicMock(side_effect=RuntimeError("boom")))
    url = svc.upload_user_photos([_upload_file(_png(100, 100))], "u1")["body"][0]
    assert url.startswith("https://bucket.s3.amazonaws.com/")
    assert s3.upload_fileobj.call_count == 1

    monkeypatch.undo()
    monkeypatch.setenv("AWS_BUCKET_NAME", "bucket")
    monkeypatch.setattr(svc, "get_s3_client", lambda: s3)
    monkeypatch.setattr(svc.photoRepository, "insert", lambda doc: None)
    s3.upload_fileobj.reset_mock()
    s3.upload_fileobj.side_effect = [None, RuntimeError("thumb upload failed")]
    url = svc.upload_user_photos([_upload_file(_png(100, 100))], "u1")["body"][0]
    assert url.startswith("https://bucket.s3.amazonaws.com/")
    assert s3.upload_fileobj.call_count == 2


def test_keys_needing_thumbs():
    keys = ["a.png", "thumbs/a.png.jpg", "b.JPG", "doc.pdf", "thumbs/x.jpg"]
    assert keys_needing_thumbs(keys) == ["b.JPG"]


def test_upload_writes_thumbnail_with_real_boto3_client(monkeypatch):
    """upload_fileobj closes the stream it is given; a MagicMock client hid that and no thumbnail was ever written."""
    import boto3
    from botocore.stub import ANY, Stubber

    monkeypatch.setenv("AWS_BUCKET_NAME", "bucket")
    client = boto3.client("s3", region_name="us-east-1", aws_access_key_id="x", aws_secret_access_key="y")
    monkeypatch.setattr(svc, "get_s3_client", lambda: client)
    monkeypatch.setattr(svc.photoRepository, "insert", lambda doc: None)
    puts = []
    client.meta.events.register("before-parameter-build.s3.PutObject", lambda params, **_: puts.append(dict(params)))
    with Stubber(client) as stubber:
        stubber.add_response("put_object", {}, {"Bucket": "bucket", "Key": ANY, "Body": ANY, "ChecksumAlgorithm": ANY})
        stubber.add_response("put_object", {}, {
            "Bucket": "bucket", "Key": ANY, "Body": ANY, "ContentType": "image/jpeg", "ChecksumAlgorithm": ANY})
        url = svc.upload_user_photos([_upload_file(_png(2000, 1000))], "u1")["body"][0]
        stubber.assert_no_pending_responses()
    original, thumb = puts
    assert url == f"https://bucket.s3.amazonaws.com/{original['Key']}"
    assert thumb["Key"] == thumbnails.thumb_key(original["Key"])


def test_make_thumbnail_refuses_oversized_images():
    out = io.BytesIO()
    Image.new("1", (8000, 8000)).save(out, format="PNG")  # 64 MP, tiny on the wire
    assert thumbnails.make_thumbnail(out.getvalue()) is None


def test_make_thumbnail_large_jpeg_with_exif_rotation():
    out = io.BytesIO()
    exif = Image.Exif()
    exif[0x0112] = 6
    Image.new("RGB", (4000, 2000), (10, 200, 10)).save(out, format="JPEG", exif=exif)
    assert Image.open(io.BytesIO(thumbnails.make_thumbnail(out.getvalue()))).size == (240, 480)


def test_make_thumbnail_orientation_moves_pixels():
    out = io.BytesIO()
    exif = Image.Exif()
    exif[0x0112] = 6  # displayed rotated 90 clockwise: the top-left marker ends top-right
    img = Image.new("RGB", (600, 300), (255, 255, 255))
    img.paste((255, 0, 0), (0, 0, 100, 100))
    img.save(out, format="PNG", exif=exif)
    result = Image.open(io.BytesIO(thumbnails.make_thumbnail(out.getvalue())))
    assert result.getpixel((result.width - 10, 10))[0] > 200 and result.getpixel((result.width - 10, 10))[1] < 80
