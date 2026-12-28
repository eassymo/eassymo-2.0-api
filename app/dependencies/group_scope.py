"""Scope check for routes that take a store id: the caller must belong to the store they ask about.

GROUP_SCOPE_MODE: "enforce" (default) answers 403;
"log" / "log_only" only logs a violation and never changes the response.
"""

import logging
import os
from typing import Optional

from fastapi import HTTPException, Request, status

from app.dependencies.group_auth import is_super_admin_request, user_belongs_to_group
from app.repositories import PartRequestRepository as partRequestRepository

logger = logging.getLogger(__name__)

SCOPE_DENIED = "No tienes acceso a esta tienda."


_KNOWN_MODES = ("log", "log_only", "enforce")
_warned_unknown_mode = False


def _enforcing() -> bool:
    global _warned_unknown_mode
    mode = os.getenv("GROUP_SCOPE_MODE", "enforce").strip().lower()
    if not mode:
        mode = "enforce"
    if mode not in _KNOWN_MODES and not _warned_unknown_mode:
        _warned_unknown_mode = True
        logger.warning("Unknown GROUP_SCOPE_MODE %r: behaving as 'enforce'", mode)
    return mode not in ("log", "log_only")


def _selected_group(request: Request) -> str:
    group_id = getattr(request.state, "groupSelected", None)
    if not group_id:
        group_id = request.headers.get("groupselected")
    return str(group_id).strip() if group_id else ""


def _caller_uid(request: Request) -> str:
    user = getattr(request.state, "user", None) or {}
    return str(user.get("uid") or "")


def _violation(request: Request, group_id, selected, request_id=None) -> None:
    logger.warning(
        "group_scope_violation",
        extra={
            "path": request.url.path,
            "uid": _caller_uid(request),
            "group_id": group_id,
            "selected": selected,
            "request_id": request_id,
        },
    )


def _deny_or_log(request: Request, group_id, selected, request_id=None) -> None:
    if _enforcing():
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=SCOPE_DENIED)
    _violation(request, group_id, selected, request_id)


def check_group_scope(request: Request, group_id: Optional[str]) -> None:
    if is_super_admin_request(request):
        return
    selected = _selected_group(request)
    try:
        allowed = (
            bool(group_id)
            and str(group_id).strip() == selected
            and user_belongs_to_group(_caller_uid(request), selected)
        )
    except Exception:
        # InvalidId, DB error. Never change the response in log mode.
        logger.exception("group_scope_check_failed")
        if _enforcing():
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=SCOPE_DENIED)
        return
    if not allowed:
        _deny_or_log(request, group_id, selected)


def check_request_offers_scope(request: Request, request_id: str) -> None:
    if is_super_admin_request(request):
        return
    selected = _selected_group(request)
    try:
        part_request = partRequestRepository.find_one_by_id(request_id)
        if not part_request:
            return  # the service answers as it does today
        owners = {str(part_request.get("creatorGroup") or ""), str(part_request.get("commissioner_group") or "")}
        owners.discard("")
        allowed = (
            bool(selected)
            and selected in owners
            and user_belongs_to_group(_caller_uid(request), selected)
        )
    except Exception:
        logger.exception("group_scope_check_failed")
        if _enforcing():
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=SCOPE_DENIED)
        return
    if not allowed:
        _deny_or_log(request, None, selected, request_id)
