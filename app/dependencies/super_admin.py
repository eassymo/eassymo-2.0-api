import hmac
import logging
import os
from typing import Any, Optional

from fastapi import HTTPException, Request, status

from app.config.api_surface import (
    is_production_env,
    mounts_admin_routers,
    resolve_api_surface,
)
from app.middleware.rate_limit import enforce_rate_limit
from app.utils.firebase_admin import verify_firebase_token

logger = logging.getLogger(__name__)

_ADMIN_READ_LIMIT = 120
_ADMIN_WRITE_LIMIT = 30
_ADMIN_RATE_WINDOW_SECONDS = 60


def _get_header(headers: Any, name: str) -> str:
    if not headers:
        return ""
    value = headers.get(name)
    if value is None:
        target = name.lower()
        for key, val in headers.items():
            if str(key).lower() == target:
                value = val
                break
    return str(value).strip() if value is not None else ""


def _is_user_disabled(uid: str) -> bool:
    if not uid:
        return True
    try:
        from app.config import database

        doc = database.db["Users"].find_one({"uid": uid}, {"disabled": 1})
    except Exception as exc:
        logger.warning(
            "super_admin disabled check failed uid=%s error=%s",
            uid,
            type(exc).__name__,
        )
        if is_production_env():
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="No se pudo verificar el estado del administrador.",
            ) from exc
        return False
    return isinstance(doc, dict) and doc.get("disabled") is True


def _verify_internal_token(request: Request) -> None:
    expected = os.getenv("ADMIN_INTERNAL_TOKEN", "").strip()
    if is_production_env() and resolve_api_surface() == "admin" and not expected:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Admin internal token not configured",
        )
    if expected:
        provided = _get_header(getattr(request, "headers", None), "X-Admin-Internal-Token")
        if not provided or not hmac.compare_digest(provided, expected):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Invalid admin internal token",
            )


def _resolve_admin_user(request: Request) -> Optional[dict]:
    auth_header = _get_header(getattr(request, "headers", None), "Authorization")
    if auth_header:
        if not auth_header.startswith("Bearer "):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authorization header missing or invalid",
            )
        token = auth_header[len("Bearer "):].strip()
        if not token:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authorization header missing or invalid",
            )
        try:
            decoded = verify_firebase_token(token, check_revoked=True)
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or revoked Firebase token",
            ) from exc
        if not isinstance(decoded, dict) or not decoded.get("uid"):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or revoked Firebase token",
            )
        state = getattr(request, "state", None)
        if state is not None:
            state.user = decoded
        return decoded

    return getattr(getattr(request, "state", None), "user", None)


def require_super_admin(request: Request) -> dict:
    """Hardened dependency for `/admin/*` endpoints.

    1. Ensures the current API surface mounts admin routers (404 otherwise).
    2. Enforces `X-Admin-Internal-Token` (503 in prod admin surface if unset; 403 on mismatch).
    3. Verifies Bearer token with `check_revoked=True` when present (fallback to `request.state.user` for unit tests without headers).
    4. Requires `super_admin=True` claim and non-disabled `Users` record (403).
    5. Applies per-admin-UID rate limits (120/min reads, 30/min mutations).
    """
    if not mounts_admin_routers():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")

    _verify_internal_token(request)

    user = _resolve_admin_user(request)
    if not user or not user.get("uid"):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User not authenticated",
        )

    if user.get("super_admin") is not True:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Super admin access required",
        )

    uid = str(user["uid"]).strip()
    if _is_user_disabled(uid):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin account disabled",
        )

    method = (getattr(request, "method", None) or "GET").upper()
    if method in ("GET", "HEAD", "OPTIONS"):
        method_class, limit = "read", _ADMIN_READ_LIMIT
    else:
        method_class, limit = "write", _ADMIN_WRITE_LIMIT
    enforce_rate_limit(
        request,
        f"admin:{method_class}",
        limit=limit,
        window_seconds=_ADMIN_RATE_WINDOW_SECONDS,
        key_suffix=f"uid:{uid}",
    )

    return user
