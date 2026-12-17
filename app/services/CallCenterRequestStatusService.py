from typing import Any, Dict, List, Optional

from fastapi import HTTPException, status
from pymongo.errors import PyMongoError

from app.dependencies import associate_auth
from app.dependencies.associate_auth import validate_object_id
from app.repositories import CallCenterRequestStatusRepository
from app.schemas.CallCenterRequestStatus import CallCenterRequestStatus

ALLOWED_STATUSES = {"No_Inventory", "Rejected"}


def _require_linked_store(cc_id: str, gid: str) -> None:
    if not associate_auth.assert_callcenter_manages_store(cc_id, gid):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Tu call center no está vinculado con esta tienda.",
        )


def upsert_status(
    callcenter_id: str,
    group_id: str,
    request_id: str,
    status_value: str,
    user_uid: Optional[str] = None,
) -> Dict[str, Any]:
    cc_id = validate_object_id(callcenter_id, "callcenter_id")
    gid = validate_object_id(group_id, "group_id")
    rid = validate_object_id(request_id, "request_id")
    if str(status_value) not in ALLOWED_STATUSES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="El estado debe ser No_Inventory o Rejected.",
        )

    _require_linked_store(cc_id, gid)

    try:
        doc = CallCenterRequestStatusRepository.upsert(
            callcenter_id=cc_id,
            group_id=gid,
            request_id=rid,
            status_value=str(status_value),
            user_uid=user_uid,
        )
        return CallCenterRequestStatus(**doc).toJson()
    except HTTPException:
        raise
    except PyMongoError as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error al guardar estado de call center: {e}",
        )


def list_statuses(
    callcenter_id: str,
    group_id: Optional[str] = None,
    request_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    cc_id = validate_object_id(callcenter_id, "callcenter_id")
    filters: Dict[str, Any] = {"callcenter_id": cc_id}

    if group_id is not None and str(group_id).strip():
        gid = validate_object_id(group_id, "group_id")
        _require_linked_store(cc_id, gid)
        filters["group_id"] = gid

    if request_id is not None and str(request_id).strip():
        filters["request_id"] = validate_object_id(request_id, "request_id")

    try:
        docs = CallCenterRequestStatusRepository.find_many(filters)
        return [CallCenterRequestStatus(**doc).toJson() for doc in docs]
    except HTTPException:
        raise
    except PyMongoError as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error al consultar estados de call center: {e}",
        )


def delete_status_by_id(callcenter_id: str, status_id: str) -> bool:
    cc_id = validate_object_id(callcenter_id, "callcenter_id")
    sid = validate_object_id(status_id, "status_id")
    try:
        existing = CallCenterRequestStatusRepository.find_by_id(sid)
        if not existing:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Estado de call center no encontrado.",
            )
        if str(existing.get("callcenter_id") or "") != cc_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="No puedes modificar el estado de otro call center.",
            )
        return CallCenterRequestStatusRepository.delete_by_id(sid)
    except HTTPException:
        raise
    except PyMongoError as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error al eliminar estado de call center: {e}",
        )


def delete_status_by_key(callcenter_id: str, group_id: str, request_id: str) -> bool:
    cc_id = validate_object_id(callcenter_id, "callcenter_id")
    gid = validate_object_id(group_id, "group_id")
    rid = validate_object_id(request_id, "request_id")
    _require_linked_store(cc_id, gid)
    try:
        return CallCenterRequestStatusRepository.delete_by_key(cc_id, gid, rid)
    except HTTPException:
        raise
    except PyMongoError as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error al eliminar estado de call center: {e}",
        )
