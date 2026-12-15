from datetime import datetime
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

from fastapi import HTTPException, status
from pymongo.errors import PyMongoError

from app.repositories import CallCenterManagementListRepository


def _normalize_user_uid(data: Dict[str, Any]) -> Optional[str]:
    raw_uid = data.get("user_uid")
    if raw_uid is None:
        raw_uid = data.get("user_id")
    if raw_uid is None:
        return None
    cleaned = str(raw_uid).strip()
    return cleaned if cleaned else None


def _normalize_groups(raw_groups: Any) -> List[str]:
    if not raw_groups:
        return []
    return list(dict.fromkeys(str(g).strip() for g in raw_groups if g is not None and str(g).strip()))


def insert(payload: Any) -> Dict[str, Any]:
    try:
        data = payload.model_dump() if hasattr(payload, "model_dump") else dict(payload)
        doc = {
            "name": str(data.get("name") or "").strip(),
            "description": data.get("description"),
            "callcenter_id": str(data.get("callcenter_id") or "").strip(),
            "user_uid": _normalize_user_uid(data),
            "groups": _normalize_groups(data.get("groups")),
            "active": True,
            "created_at": datetime.now(ZoneInfo("UTC")),
        }
        return CallCenterManagementListRepository.insert(doc).toJson()
    except HTTPException:
        raise
    except PyMongoError as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error while inserting call center management list {e}",
        )


def find(filters: Dict[str, Any]) -> List[Dict[str, Any]]:
    try:
        lists_found = CallCenterManagementListRepository.find(filters)
        return [item.toJson() for item in lists_found]
    except HTTPException:
        raise
    except PyMongoError as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error while fetching call center management lists {e}",
        )


def find_by_id(id: str) -> Optional[Dict[str, Any]]:
    try:
        list_found = CallCenterManagementListRepository.find_by_id(id)
        if list_found is None:
            return None
        return list_found.toJson()
    except HTTPException:
        raise
    except PyMongoError as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error while fetching call center management lists {e}",
        )


def update(id: str, payload: Any) -> Dict[str, Any]:
    try:
        data = payload.model_dump() if hasattr(payload, "model_dump") else dict(payload)
        user_uid = _normalize_user_uid(data)
        update_fields: Dict[str, Any] = {
            "name": str(data.get("name") or "").strip(),
            "description": data.get("description"),
            "user_uid": user_uid,
            "user_id": user_uid,
            "groups": _normalize_groups(data.get("groups")),
        }
        updated = CallCenterManagementListRepository.update(id, update_fields)
        if updated is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Lista no encontrada.",
            )
        return updated.toJson()
    except HTTPException:
        raise
    except PyMongoError as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error while updating call center management list {e}",
        )


def delete(id: str) -> Dict[str, Any]:
    try:
        deleted = CallCenterManagementListRepository.soft_delete(id)
        if deleted is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Lista no encontrada.",
            )
        return deleted.toJson()
    except HTTPException:
        raise
    except PyMongoError as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error while deleting call center management list {e}",
        )