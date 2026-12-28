from fastapi import APIRouter, Body, status, Query, Request, HTTPException, Depends
from sqlalchemy.orm import Session
from bson import ObjectId

from app.config.database import get_mysql_db
from app.dependencies.group_auth import (
    assert_group_membership,
    is_super_admin_request,
    require_authenticated_uid,
)
from app.schemas.Groups import GroupSchema
from typing import Optional
from app.services import GroupService as groupService
from fastapi.responses import JSONResponse
from typing import List, Dict, Any
from fastapi.encoders import jsonable_encoder
from app.utils.ResponseUtils import get_successful_response, get_unsuccessful_response, error_json_response
from app.dto.group_dto import EditGroupDto
from pymongo.errors import PyMongoError


groupRouter = APIRouter(prefix="/group")
MAX_GROUP_IDS_BATCH = 100


def _validate_group_ids(group_ids: Any) -> List[str]:
    if not isinstance(group_ids, list):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="group_ids must be a list",
        )
    if len(group_ids) > MAX_GROUP_IDS_BATCH:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Maximum {MAX_GROUP_IDS_BATCH} group_ids allowed",
        )
    validated: List[str] = []
    for raw_gid in group_ids:
        if not isinstance(raw_gid, str) or not ObjectId.is_valid(raw_gid):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid group_id in list",
            )
        validated.append(raw_gid)
    return validated


@groupRouter.post("", response_description="", tags=["Groups"])
@groupRouter.post("/", include_in_schema=False)
def create(
        request: Request,
        user_id: Optional[str] = Query(
            None, title="user_id", description="user that will be added to the group references"),
        census_reference: Optional[str] = Query(
            None, title="census_reference", description="Census reference"),
        payload: GroupSchema = Body(...),
        mysql_db: Session = Depends(get_mysql_db)):
    try:
        caller_uid = require_authenticated_uid(request)
        super_admin = is_super_admin_request(request)
        requested_user_id = str(user_id).strip() if user_id is not None and str(user_id).strip() else None
        if requested_user_id and requested_user_id != caller_uid and not super_admin:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Cannot create a group for another user",
            )
        effective_user_id = requested_user_id if (requested_user_id and super_admin) else caller_uid
        requested_owner = str(payload.owner).strip() if payload.owner is not None and str(payload.owner).strip() else None
        if requested_owner and requested_owner != effective_user_id and not super_admin:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Cannot set another user as group owner",
            )
        response = groupService.create_group(
            payload, census_reference, effective_user_id, mysql_db)
        return JSONResponse(status_code=status.HTTP_201_CREATED, content=response)
    except HTTPException as e:
        return error_json_response(e)
    except Exception as e:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content=get_unsuccessful_response(str(e))
        )


@groupRouter.post("/users-from-group-ids", response_description="", tags=["Groups"])
def find_users_from_group(request: Request, payload: List[str] = Body(...)):
    try:
        require_authenticated_uid(request)
        validated_ids = _validate_group_ids(payload)
        response = groupService.find_users_by_groups_ids(validated_ids)
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(jsonable_encoder(response)))
    except HTTPException as e:
        return error_json_response(e)
    except Exception as e:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content=get_unsuccessful_response(str(e))
        )


@groupRouter.post("/users-from-group-ids-v2", response_description="", tags=["Groups"])
def find_users_from_group_v2(request: Request, payload=Body(...)):
    try:
        require_authenticated_uid(request)
        if not isinstance(payload, dict) or "group_ids" not in payload:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="group_ids is required",
            )
        validated_ids = _validate_group_ids(payload["group_ids"])
        response = groupService.find_users_by_groups_ids_v2(validated_ids)
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(jsonable_encoder(response)))
    except HTTPException as e:
        return error_json_response(e)
    except Exception as e:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content=get_unsuccessful_response(str(e))
        )


@groupRouter.get("/{group_id}", tags=["Groups"])
def get_by_id(group_id: str):
    try:
        response = groupService.find_group_by_id(group_id)
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(jsonable_encoder(response)))
    except Exception as e:
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content=get_unsuccessful_response(
                f"Group with id {group_id} not found")
        )


@groupRouter.get("", description="finds groups according to filters", tags=["partRequestInvite"])
@groupRouter.get("/", include_in_schema=False)
def find(
    request: Request,
    search_argument: Optional[str] = Query(None, title="search_argument"),
    parent_request_id: Optional[str] = Query(None, title="parent_request_id"),
    is_callcenter: Optional[bool] = Query(None, title="is_callcenter"),
    near_selected: Optional[bool] = Query(
        None, title="near_selected",
        description="Sort by distance from the selected store (adds distance_km) and leave that store out"),
    limit: Optional[int] = Query(
        None, title="limit", ge=1, le=50, description="Max results of a near_selected search (default 50)"),
):
    try:
        filters = {}
        if near_selected:
            filters["near_selected"] = True
        if limit is not None:
            filters["limit"] = limit
        groups_found: List[Dict[str, Any]] = []
        if search_argument != None:
            filters["search_argument"] = search_argument

        if parent_request_id != None:
            filters["parent_request_id"] = parent_request_id

        if is_callcenter != None:
            filters["is_callcenter"] = is_callcenter

        response = groupService.find(request, filters)

        for group_found in response:
            groups_found.append(group_found.toJson())

        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(jsonable_encoder(groups_found)))
    except (HTTPException, PyMongoError) as e:
        return error_json_response(e)


@groupRouter.put("/{group_id}", tags=["Groups"])
def edit_group(request: Request, group_id: str, payload: EditGroupDto = Body(...)):
    try:
        user_info = request.state._state.get('user')
        response = groupService.edit_group_by_id(
            user_info.get('uid'), group_id, payload)
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(jsonable_encoder(response)))
    except Exception as e:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content=get_unsuccessful_response(str(e))
        )


@groupRouter.get("/list-employees-from-group/{group_id}", tags=["Groups"])
def list_employees_from_groups(request: Request, group_id: str):
    try:
        caller_uid = require_authenticated_uid(request)
        if not ObjectId.is_valid(group_id):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid group_id",
            )
        if not is_super_admin_request(request):
            assert_group_membership(caller_uid, group_id)
        response = groupService.find_users_by_group_id(group_id)
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(jsonable_encoder(response)))
    except HTTPException as e:
        return error_json_response(e)
    except Exception as e:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content=get_unsuccessful_response(str(e))
        )


@groupRouter.post("/transfer-ownership", tags=["Groups"])
def transfer_ownership(req: Request, payload=Body(...)):
    try:
        if not isinstance(payload, dict) or not payload.get("group_id") or not payload.get("new_owner"):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="group_id and new_owner are required",
            )
        response = groupService.transfer_ownership(
            req, str(payload["group_id"]).strip(), str(payload["new_owner"]).strip())
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(jsonable_encoder(response)))
    except (PyMongoError, HTTPException) as e:
        return error_json_response(e)


@groupRouter.post("/find-bulk", tags=["Groups"])
def find_bulk(req: Request, payload=Body(...)):
    try:
        response = groupService.find_bulk(payload["groups_ids"])
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(jsonable_encoder(response)))
    except (PyMongoError, HTTPException) as e:
        return JSONResponse(status_code=e.status_code if hasattr(e, 'status_code') else status.HTTP_500_INTERNAL_SERVER_ERROR, content=get_unsuccessful_response(e))