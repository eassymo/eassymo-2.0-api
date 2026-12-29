"""Group membership and owner authorization helpers."""

import logging
import os
from typing import Iterable, Optional

from bson.errors import InvalidId
from fastapi import HTTPException, Request, status

from app.repositories import GroupRepository as groupRepository
from app.repositories import UserRolesRepository as userRolesRepository
from app.repositories import UserRepository as userRepository

logger = logging.getLogger(__name__)


def _read_scope_enforcing() -> bool:
    raw = (os.getenv("AUTHZ_READ_SCOPE_MODE") or "").strip()
    if not raw:
        raw = (os.getenv("GROUP_SCOPE_MODE") or "enforce").strip()
    mode = raw.lower()
    return mode not in ("log", "log_only")


def _log_read_scope_denied(request: Request, caller_uid: str, detail: str, **extra) -> None:
    logger.warning(
        "read_group_scope_denied",
        extra={
            "path": getattr(getattr(request, "url", None), "path", ""),
            "uid": caller_uid,
            "enforcing": _read_scope_enforcing(),
            "detail": detail,
            **extra,
        },
    )


def is_super_admin_request(request: Request) -> bool:
    """Always False on tenant routes.

    Cross-tenant super-admin operations live exclusively under `/admin/*` on `API_SURFACE=admin`.
    """
    return False


def _caller_uid(request: Request) -> str:
    user = getattr(request.state, "user", None)
    if not user or not user.get("uid"):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User not authenticated",
        )
    return str(user["uid"])


def get_group_owner_uid(group_id: str) -> Optional[str]:
    if not group_id or not str(group_id).strip():
        return None
    group_doc = groupRepository.find_by_id(str(group_id).strip())
    if not group_doc:
        return None
    owner = group_doc.get("owner")
    return str(owner) if owner else None


def is_group_owner(caller_uid: str, group_id: str, group_doc: Optional[dict] = None) -> bool:
    """`group_doc`, when given, is used instead of reading the group again."""
    if group_doc is None:
        owner_uid = get_group_owner_uid(group_id)
    else:
        owner = group_doc.get("owner") if group_id and str(group_id).strip() else None
        owner_uid = str(owner) if owner else None
    if not owner_uid:
        return False
    return str(caller_uid) == owner_uid


def user_belongs_to_group(user_uid: str, group_id: str, group_doc: Optional[dict] = None) -> bool:
    """`group_doc`, when given, is used instead of reading the group again (pass {} for a missing group)."""
    if not user_uid or not group_id:
        return False

    if group_doc is None:
        group_doc = groupRepository.find_by_id(group_id)
    if group_doc:
        users = group_doc.get("users") or []
        if str(user_uid) in [str(u) for u in users]:
            return True
        owner = group_doc.get("owner")
        if owner and str(owner) == str(user_uid):
            return True

    user_doc = userRepository.find_one({"uid": user_uid})
    if user_doc:
        groups = user_doc.get("groups") or []
        if str(group_id) in [str(g) for g in groups]:
            return True

    active_roles = userRolesRepository.find(
        {"user_uid": user_uid, "group": str(group_id), "active": True}
    )
    return len(active_roles) > 0


def _safe_user_belongs_to_group(user_uid: str, group_id: str) -> bool:
    try:
        return user_belongs_to_group(user_uid, group_id)
    except (InvalidId, ValueError, TypeError):
        return False


def assert_group_membership(caller_uid: str, group_id: str) -> None:
    if not group_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="GroupSelected header or group_id is required",
        )
    if not user_belongs_to_group(caller_uid, group_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User does not belong to this group",
        )


def assert_read_group_access(request: Request, group_id: Optional[str]) -> None:
    """Ensure caller belongs to `group_id` (or is super_admin). Supports AUTHZ_READ_SCOPE_MODE=enforce|log_only (default enforce)."""
    if is_super_admin_request(request):
        return
    user = getattr(getattr(request, "state", None), "user", None)
    if not user or not user.get("uid"):
        _log_read_scope_denied(request, "", "unauthenticated_read", group_id=group_id)
        if _read_scope_enforcing():
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User not authenticated")
        return
    caller_uid = str(user["uid"])
    gid = str(group_id).strip() if group_id else ""
    if not gid or not _safe_user_belongs_to_group(caller_uid, gid):
        _log_read_scope_denied(request, caller_uid, "group_membership_required", group_id=gid)
        if _read_scope_enforcing():
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="No tienes acceso a esta tienda.",
            )


def assert_read_any_group_access(
    request: Request,
    group_ids: Iterable[Optional[str]],
    allowed_uids: Iterable[Optional[str]] = (),
    detail: str = "No tienes acceso a este recurso.",
) -> None:
    """Ensure caller is super_admin, matches one of `allowed_uids`, or belongs to at least one of `group_ids`."""
    if is_super_admin_request(request):
        return
    user = getattr(getattr(request, "state", None), "user", None)
    if not user or not user.get("uid"):
        _log_read_scope_denied(request, "", "unauthenticated_read", group_ids=list(group_ids))
        if _read_scope_enforcing():
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User not authenticated")
        return
    caller_uid = str(user["uid"])
    uid_set = {str(u).strip() for u in allowed_uids if u and str(u).strip()}
    if caller_uid in uid_set:
        return
    gids = [str(g).strip() for g in group_ids if g and str(g).strip()]
    for gid in dict.fromkeys(gids):
        if _safe_user_belongs_to_group(caller_uid, gid):
            return
    _log_read_scope_denied(request, caller_uid, "resource_scope_denied", group_ids=gids)
    if _read_scope_enforcing():
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=detail,
        )


def assert_group_owner(caller_uid: str, group_id: str) -> None:
    if not group_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="group is required",
        )
    if not is_group_owner(caller_uid, group_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the group owner may perform this action",
        )


OWNER_ROLE_LOCKED = "El dueño del grupo ya tiene todos los permisos; su rol no se puede cambiar"


def authorize_role_mutation(
    request: Request,
    target_user_uid: str,
    group_id: Optional[str],
    role_value: Optional[str] = None,
    removing: bool = False,
    owner_self_activation: bool = False,
) -> None:
    """
    With a role: the caller must be allowed to assign it (authz.can_assign_role: assignable,
    right business type, no privilege escalation). The owner activating their own role
    (onboarding) is always allowed, and the owner may always remove a role.
    Without a role: group owner only.
    A new shop owner may assign their own first pre-group role.
    The group owner already holds every grant, so their roles are locked: nobody may give,
    change or remove them, except the owner activating their own first role during onboarding
    (owner_self_activation) or removing one of their own leftover roles.
    """
    caller_uid = _caller_uid(request)
    target_user_uid = str(target_user_uid).strip()
    group_id_str = str(group_id).strip() if group_id else None

    if group_id_str:
        if is_group_owner(target_user_uid, group_id_str):
            if caller_uid == target_user_uid and (owner_self_activation or removing):
                return
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=OWNER_ROLE_LOCKED)
        if removing and is_group_owner(caller_uid, group_id_str):
            return
        if role_value:
            from app.services import authz

            ok, reason = authz.can_assign_role(caller_uid, group_id_str, str(role_value), request)
            if ok:
                return
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=reason)
        if is_group_owner(caller_uid, group_id_str):
            return
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the group owner may manage roles for this group",
        )

    # Pre-group role row (onboarding): caller may only create for themselves
    if caller_uid != target_user_uid:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Cannot assign roles to another user without a group context",
        )


def require_group_membership_from_header(request: Request) -> str:
    """Validate GroupSelected header and membership; return group id."""
    caller_uid = _caller_uid(request)
    group_id = getattr(request.state, "groupSelected", None)
    if not group_id:
        group_id = request.headers.get("groupselected")
    group_id = str(group_id).strip() if group_id else ""
    try:
        assert_group_membership(caller_uid, group_id)
    except InvalidId:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="La tienda seleccionada no es válida.",
        )
    return group_id


def require_authenticated_uid(request: Request) -> str:
    return _caller_uid(request)


def optional_verified_claims(request: Request) -> Optional[dict]:
    """Return verified Firebase claims from `request.state.user` or by verifying
    `Authorization: Bearer <token>` directly on routes that bypass `auth_middleware`.
    Returns `None` when no `Authorization` header is sent; raises `401` when a
    header is sent with invalid format or an invalid/expired Firebase token.
    """
    state = getattr(request, "state", None)
    user = getattr(state, "user", None) if state is not None else None
    if isinstance(user, dict) and user.get("uid"):
        return user

    headers = getattr(request, "headers", None)
    authorization = headers.get("Authorization") if headers is not None else None
    if not authorization:
        return None
    if not authorization.startswith("Bearer "):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authorization header missing or invalid",
        )
    token = authorization[len("Bearer "):].strip()
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authorization header missing or invalid",
        )
    try:
        from app.utils import firebase_admin

        decoded = firebase_admin.verify_firebase_token(token)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid Firebase token",
        ) from exc
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("Direct Bearer token verification failed: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication failed",
        ) from exc

    if not isinstance(decoded, dict) or not decoded.get("uid"):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid Firebase token",
        )
    if state is not None:
        state.user = decoded
    return decoded


def optional_verified_uid(request: Request) -> Optional[str]:
    claims = optional_verified_claims(request)
    return str(claims["uid"]) if claims and claims.get("uid") else None


def validate_oid(value: Optional[str], field_name: str = "id") -> str:
    from bson import ObjectId

    raw = str(value).strip() if value is not None else ""
    if not raw or not ObjectId.is_valid(raw):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{field_name} inválido.",
        )
    return raw


def assert_any_group_membership(
    request: Request,
    group_ids: Iterable[Optional[str]],
    allowed_uids: Iterable[Optional[str]] = (),
    detail: str = "No tienes permiso para modificar este recurso.",
) -> str:
    """Always-enforcing write guard (ignores AUTHZ_READ_SCOPE_MODE / GROUP_SCOPE_MODE).

    Returns caller_uid if caller is super_admin, matches any `allowed_uids`, or belongs
    to at least one group in `group_ids`. Raises 401 if unauthenticated, 403 otherwise.
    """
    caller_uid = _caller_uid(request)
    if is_super_admin_request(request):
        return caller_uid
    uid_set = {str(u).strip() for u in allowed_uids if u and str(u).strip()}
    if caller_uid in uid_set:
        return caller_uid
    gids = [str(g).strip() for g in group_ids if g and str(g).strip()]
    for gid in dict.fromkeys(gids):
        if _safe_user_belongs_to_group(caller_uid, gid):
            return caller_uid
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail=detail,
    )


def require_verified_bearer_uid(request: Request) -> str:
    uid = optional_verified_uid(request)
    if not uid:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User not authenticated",
        )
    return uid
