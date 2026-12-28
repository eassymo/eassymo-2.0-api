"""Authorization and relationship helpers for Commissioner and Call Center routes."""

import logging
import os
from typing import Iterable, List, Optional

from bson import ObjectId
from fastapi import HTTPException, Request, status

from app.dependencies import group_auth
from app.repositories import CallCenterConnectionRepository as callCenterConnectionRepository
from app.services import authz

logger = logging.getLogger(__name__)


def exc_detail(exc: HTTPException) -> str:
    detail = getattr(exc, "detail", None)
    if isinstance(detail, str) and detail:
        return detail
    return str(detail if detail is not None else exc)


def validate_object_id(value: Optional[str], field_name: str = "id") -> str:
    raw = str(value).strip() if value is not None else ""
    if not raw or not ObjectId.is_valid(raw):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{field_name} no es válido.",
        )
    return raw


def _assoc_grant_enforcing() -> bool:
    mode = (os.getenv("ASSOC_GRANT_MODE") or "enforce").strip().lower()
    return mode not in ("log", "log_only")


def check_associate_grant(request: Request, group_id: str, grant_key: str) -> None:
    """Check `grant_key` in `group_id` behind `ASSOC_GRANT_MODE=enforce|log_only` (default enforce)."""
    if group_auth.is_super_admin_request(request):
        return
    caller_uid = group_auth.require_authenticated_uid(request)
    grants = authz.effective_grants(caller_uid, group_id, request)
    if grant_key in grants:
        return
    enforcing = _assoc_grant_enforcing()
    logger.warning(
        "associate_grant_missing",
        extra={
            "path": getattr(getattr(request, "url", None), "path", ""),
            "uid": caller_uid,
            "group_id": group_id,
            "grant": grant_key,
            "enforcing": enforcing,
        },
    )
    if enforcing:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Missing grant: {grant_key}",
        )


def assert_callcenter_manages_store(callcenter_id: str, store_group_id: str) -> bool:
    """Return True if an active CallCenterConnection links `callcenter_id` to `store_group_id`."""
    cc_id = str(callcenter_id or "").strip()
    sg_id = str(store_group_id or "").strip()
    if not cc_id or not sg_id:
        return False
    doc = callCenterConnectionRepository.find_one(
        {"callcenter_id": cc_id, "group_id": sg_id}
    )
    return doc is not None


def linked_callcenter_ids_for_groups(group_ids: Iterable[Optional[str]]) -> List[str]:
    """Return deduplicated callcenter group IDs connected to any of `group_ids`."""
    clean_ids = list(
        dict.fromkeys(
            str(g).strip()
            for g in (group_ids or [])
            if g is not None and str(g).strip()
        )
    )
    if not clean_ids:
        return []
    connections = callCenterConnectionRepository.find({"group_id": {"$in": clean_ids}}) or []
    result: List[str] = []
    seen = set()
    for conn in connections:
        cc_id = (
            conn.get("callcenter_id")
            if isinstance(conn, dict)
            else getattr(conn, "callcenter_id", None)
        )
        if cc_id:
            cc_str = str(cc_id).strip()
            if cc_str and cc_str not in seen:
                seen.add(cc_str)
                result.append(cc_str)
    return result
