from botocore.exceptions import NoCredentialsError
from app.factories.AwsFactory import get_s3_client
from typing import List, Optional
from fastapi import HTTPException, UploadFile, status
from dotenv import load_dotenv
import os
from uuid import uuid4
from app.repositories import PhotoRepository as photoRepository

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
MAX_UPLOAD_BYTES = 10 * 1024 * 1024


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


def put_object(file: UploadFile, object_name: str, extra_args: Optional[dict]) -> str:
    """Upload one file to S3 (blocking; call from sync code run in the thread pool)."""
    bucket_name = os.getenv("AWS_BUCKET_NAME")
    file.file.seek(0)
    if extra_args:
        get_s3_client().upload_fileobj(file.file, bucket_name, object_name, ExtraArgs=extra_args)
    else:
        get_s3_client().upload_fileobj(file.file, bucket_name, object_name)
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
