from typing import Any, Dict, List, Optional

from bson import ObjectId
from fastapi import HTTPException, status

from app.repositories import CallCenterConnectionRepository, GroupRepository
from app.schemas.CallCenterConnection import CallCenterConnection
from app.schemas.Groups import GroupSchema


def insert(payload: CallCenterConnection):
    try:
        callcenter_group = GroupRepository.find_by_id(payload.callcenter_id)
        if not callcenter_group or callcenter_group.get("is_callcenter") is not True:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="El grupo seleccionado no es un call center válido.",
            )

        if _check_if_connection_exists(payload):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Connection already exists",
            )

        created_id = CallCenterConnectionRepository.insert(payload)

        return created_id
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error while inserting a callcenter connection {str(e)}",
        )


def _check_if_connection_exists(payload: CallCenterConnection) -> bool:
    try:
        callcenter_connection_data = CallCenterConnectionRepository.find_one(
            {"callcenter_id": payload.callcenter_id, "group_id": payload.group_id}
        )

        return callcenter_connection_data is not None
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error while checking if callcenterConnection exists {str(e)}",
        )


def find_by_id(id: str) -> Optional[Dict[str, Any]]:
    try:
        callcenter_connection = CallCenterConnectionRepository.find_one({"_id": ObjectId(id)})
        if callcenter_connection is None:
            return None
        return callcenter_connection.toJson()
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error while searching for a callcenter connection {str(e)}",
        )


def find_one(filters) -> Optional[Dict[str, Any]]:
    try:
        callcenter_connection = CallCenterConnectionRepository.find_one(filters)

        if callcenter_connection is not None:
            callcenter_info = GroupRepository.find_by_id(callcenter_connection.callcenter_id)

            if callcenter_info is not None:
                callcenter = GroupSchema(**callcenter_info)
                callcenter_connection.callenter_info = callcenter

            return callcenter_connection.toJson()

        return None
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error while searching for a callcenter {str(e)}",
        )


def find(filters) -> List[Dict[str, Any]]:
    try:
        callcenter_connections = CallCenterConnectionRepository.find(filters)

        formatted_connections: List[Dict[str, Any]] = []
        if callcenter_connections:
            for callcenter_connection in callcenter_connections:
                callcenter_info = GroupRepository.find_by_id(callcenter_connection.callcenter_id)

                if callcenter_info is not None:
                    callcenter = GroupSchema(**callcenter_info)
                    callcenter_connection.callenter_info = callcenter

                formatted_connections.append(callcenter_connection.toJson())

        return formatted_connections
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error while searching for a callcenter {str(e)}",
        )


def delete(id: str) -> Optional[Dict[str, Any]]:
    try:
        callcenter_connection = CallCenterConnectionRepository.delete({"_id": ObjectId(id)})

        if callcenter_connection is not None:
            return callcenter_connection.toJson()

        return None
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error while deleting a callcenter connection {str(e)}",
        )
