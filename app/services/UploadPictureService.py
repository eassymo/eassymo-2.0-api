from botocore.exceptions import NoCredentialsError
from app.factories.AwsFactory import get_s3_client
from typing import List, Optional
from fastapi import HTTPException, UploadFile, status
from dotenv import load_dotenv
import os
from uuid import uuid4
from app.repositories import PhotoRepository as photoRepository
from app.services.thumbnails import make_thumbnail, thumb_key
import io
import logging

from PIL import Image, UnidentifiedImageError

logger = logging.getLogger(__name__)

try:
    import pillow_heif

    pillow_heif.register_heif_opener()
except Exception:  # optional codec; thumbnails.py logs if unavailable
    pass

load_dotenv()

ALLOWED_IMAGE_CONTENT_TYPES = frozenset({
    "image/jpeg",
    "image/jpg",
    "image/png",
    "image/gif",
    "image/webp",
    "image/heic",
    "image/heif",
})
ALLOWED_PIL_FORMATS = frozenset({
    "JPEG",
    "MPO",
    "PNG",
    "GIF",
    "WEBP",
    "HEIF",
})
MAX_UPLOAD_BYTES = 10 * 1024 * 1024
UPLOAD_CHUNK_BYTES = 64 * 1024


def _validate_upload_file(file: UploadFile) -> None:
    content_type = (file.content_type or "").lower()
    if content_type not in ALLOWED_IMAGE_CONTENT_TYPES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Only image uploads are allowed",
        )
    if file.size is not None and file.size > MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="File exceeds maximum upload size",
        )


def _put_thumbnail(data: bytes, bucket_name: str, object_name: str) -> None:
    """Best-effort 480px thumbnail next to the original; a failure is logged and never fails the upload."""
    try:
        thumb = make_thumbnail(data)
        if thumb is None:
            logger.warning("No thumbnail for %s: image could not be decoded", object_name)
            return
        get_s3_client().upload_fileobj(
            io.BytesIO(thumb), bucket_name, thumb_key(object_name), ExtraArgs={"ContentType": "image/jpeg"})
    except Exception as error:
        logger.warning("Thumbnail upload failed for %s: %s", object_name, error)


def _read_and_validate_image(file: UploadFile) -> bytes:
    """Read an upload in 64KB chunks with a hard size cap, then verify real image bytes."""
    if hasattr(file.file, "seek"):
        file.file.seek(0)
    chunks: List[bytes] = []
    total_bytes = 0
    while True:
        chunk = file.file.read(UPLOAD_CHUNK_BYTES)
        if not chunk:
            break
        total_bytes += len(chunk)
        if total_bytes > MAX_UPLOAD_BYTES:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="File exceeds maximum upload size",
            )
        chunks.append(chunk)
    data = b"".join(chunks)
    if not data:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Only valid image uploads are allowed",
        )
    try:
        with Image.open(io.BytesIO(data)) as image:
            if image.format not in ALLOWED_PIL_FORMATS:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Only valid image uploads are allowed",
                )
            image.verify()
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError, SyntaxError):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Only valid image uploads are allowed",
        )
    return data


def put_object(file: UploadFile, object_name: str, extra_args: Optional[dict]) -> str:
    """Upload one file to S3 (blocking; call from sync code run in the thread pool)."""
    bucket_name = os.getenv("AWS_BUCKET_NAME")
    # Read once: upload_fileobj closes the stream it is given, so both uploads work from these bytes.
    data = _read_and_validate_image(file)
    if extra_args:
        get_s3_client().upload_fileobj(io.BytesIO(data), bucket_name, object_name, ExtraArgs=extra_args)
    else:
        get_s3_client().upload_fileobj(io.BytesIO(data), bucket_name, object_name)
    _put_thumbnail(data, bucket_name, object_name)
    return f"https://{bucket_name}.s3.amazonaws.com/{object_name}"


def upload_guest_photos(files: List[UploadFile], guest_token: str) -> dict:
    """
    Uploads files to S3 under the guest/<guest_token>/ prefix.
    Returns the list of uploaded URLs.
    """
    uploaded_urls: List[str] = []

    for file in files:
        _validate_upload_file(file)
        uploaded_urls.append(_upload_image_to_s3_with_prefix(file, prefix=f"guest/{guest_token}"))

    return {"message": "ok", "body": uploaded_urls}


def upload_tube_photos(files: List[UploadFile], tube_token: str) -> dict:
    """Uploads files to S3 under tube/<tube_token>/ for temp-shop quoting."""
    uploaded_urls: List[str] = []

    for file in files:
        _validate_upload_file(file)
        uploaded_urls.append(_upload_image_to_s3_with_prefix(file, prefix=f"tube/{tube_token}"))

    return {"message": "ok", "body": uploaded_urls}


def _upload_image_to_s3_with_prefix(file: UploadFile, prefix: str) -> str:
    formatted_name = os.path.basename(file.filename)
    object_name = f"{prefix}/{str(uuid4())}-{formatted_name}"
    extra = {"ContentType": file.content_type} if file.content_type else None
    return put_object(file, object_name, extra)


def upload_user_photos(files: List[UploadFile], userId: str):
    uploadedImageUrls: List[str] = []
    for file in files:
        _validate_upload_file(file)
        uploadedImageURL = upload_image_to_S3(file)
        uploadedImageUrls.append(uploadedImageURL)
        uploadPhotoToDB = {
            "fileName": file.filename,
            "url": uploadedImageURL,
            "userId": userId,
        }

        photoRepository.insert(uploadPhotoToDB)

    return {"message:": "OK", "body": uploadedImageUrls}


def upload_image_to_S3(file: UploadFile):
    formatted_name = os.path.basename(file.filename)
    object_name = f'{str(uuid4())}-{formatted_name}'
    return put_object(file, object_name, None)
