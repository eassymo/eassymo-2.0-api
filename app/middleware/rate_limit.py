"""Bounded sliding-window rate limiter, upload file-count cap, and optional Cloudflare Turnstile verifier."""

from __future__ import annotations

import logging
import math
import os
import threading
import time
from collections import OrderedDict, deque
from typing import Any, Callable, Deque, Literal, Optional, Sequence

import requests
from fastapi import HTTPException, Request, status

logger = logging.getLogger(__name__)

MAX_FILES_PER_UPLOAD = 5
MAX_BUCKETS = 50_000
TURNSTILE_VERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"
TURNSTILE_TIMEOUT_SECONDS = 4

_lock = threading.Lock()
_buckets: "OrderedDict[str, Deque[float]]" = OrderedDict()


def _rate_limit_mode() -> str:
    mode = (os.getenv("RATE_LIMIT_MODE") or "enforce").strip().lower()
    if mode in ("off", "disabled", "false", "0"):
        return "off"
    if mode in ("log", "log_only"):
        return "log_only"
    return "enforce"


def _turnstile_mode() -> str:
    mode = (os.getenv("TURNSTILE_MODE") or "off").strip().lower()
    if mode in ("enforce", "log_only", "log"):
        return "log_only" if mode == "log" else mode
    return "off"


def assert_max_upload_files(files: Sequence[Any], max_files: int = MAX_FILES_PER_UPLOAD) -> None:
    """Enforce per-request photo upload count cap (default 5)."""
    if len(files) > max_files:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Máximo {max_files} fotos por envío.",
        )


def extract_client_ip(request: Request) -> str:
    """Return client IP using the rightmost X-Forwarded-For hop (added by the trusted proxy)
    so clients cannot bypass rate limits by spoofing leftmost X-Forwarded-For values.
    """
    headers = getattr(request, "headers", None)
    xff = headers.get("x-forwarded-for") if headers is not None else None
    if xff:
        hops = [h.strip() for h in xff.split(",") if h.strip()]
        if hops:
            return hops[-1]
    client = getattr(request, "client", None)
    host = getattr(client, "host", None)
    return str(host).strip() if host else "unknown"


def _resolve_scope_key(request: Request, scope: Literal["ip", "uid", "token_or_ip"]) -> str:
    if scope in ("uid", "token_or_ip"):
        user = getattr(getattr(request, "state", None), "user", None)
        if isinstance(user, dict) and user.get("uid"):
            return f"uid:{user['uid']}"
    # Never key unauthenticated buckets on raw client-supplied X-Guest-Token or
    # unvalidated path tokens: rotating them would bypass 429 and evict MAX_BUCKETS.
    return f"ip:{extract_client_ip(request)}"


def enforce_rate_limit(
    request: Request,
    bucket: str,
    *,
    limit: int,
    window_seconds: int = 60,
    key_suffix: Optional[str] = None,
) -> None:
    mode = _rate_limit_mode()
    if mode == "off" or limit <= 0:
        return

    suffix = key_suffix or f"ip:{extract_client_ip(request)}"
    full_key = f"{bucket}:{suffix}"
    now = time.monotonic()
    cutoff = now - window_seconds

    with _lock:
        dq = _buckets.get(full_key)
        if dq is None:
            dq = deque()
            _buckets[full_key] = dq
            while len(_buckets) > MAX_BUCKETS:
                _buckets.popitem(last=False)
        else:
            _buckets.move_to_end(full_key)

        while dq and dq[0] <= cutoff:
            dq.popleft()

        if len(dq) >= limit:
            retry_after = max(1, int(math.ceil(window_seconds - (now - dq[0]))))
            logger.warning(
                "rate_limit_exceeded",
                extra={"bucket": bucket, "mode": mode, "limit": limit, "window": window_seconds},
            )
            if mode == "enforce":
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail="Demasiadas solicitudes. Intenta de nuevo en un momento.",
                    headers={"Retry-After": str(retry_after)},
                )
            return

        dq.append(now)


def rate_limit_dependency(
    bucket: str,
    *,
    limit: int,
    window_seconds: int = 60,
    scope: Literal["ip", "uid", "token_or_ip"] = "ip",
) -> Callable[[Request], None]:
    def _dep(request: Request) -> None:
        key_suffix = _resolve_scope_key(request, scope)
        enforce_rate_limit(
            request,
            bucket,
            limit=limit,
            window_seconds=window_seconds,
            key_suffix=key_suffix,
        )

    return _dep


def verify_turnstile_if_enabled(request: Request) -> None:
    """Optional server-side Cloudflare Turnstile check controlled by TURNSTILE_MODE."""
    mode = _turnstile_mode()
    if mode == "off":
        return

    secret = (os.getenv("TURNSTILE_SECRET_KEY") or "").strip()
    if not secret:
        logger.warning("turnstile_secret_missing", extra={"mode": mode})
        if mode == "enforce":
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Verificación temporalmente no disponible.",
            )
        return

    headers = getattr(request, "headers", None)
    token = (headers.get("x-turnstile-token") if headers is not None else None) or ""
    token = token.strip()
    if not token:
        logger.warning("turnstile_token_missing", extra={"mode": mode})
        if mode == "enforce":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Completa la verificación de seguridad para continuar.",
            )
        return

    try:
        res = requests.post(
            TURNSTILE_VERIFY_URL,
            data={"secret": secret, "response": token, "remoteip": extract_client_ip(request)},
            timeout=TURNSTILE_TIMEOUT_SECONDS,
        )
        ok = bool(res.ok and (res.json() or {}).get("success") is True)
    except Exception as exc:
        logger.warning("turnstile_verify_error", extra={"mode": mode, "error_type": type(exc).__name__})
        ok = False

    if not ok:
        logger.warning("turnstile_verify_failed", extra={"mode": mode})
        if mode == "enforce":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Verificación de seguridad inválida. Intenta de nuevo.",
            )


def reset_rate_limiter() -> None:
    with _lock:
        _buckets.clear()
