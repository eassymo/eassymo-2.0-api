from typing import Any, Dict, Optional

from fastapi import APIRouter, Body, HTTPException, Query, Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse

from app.authz.grant_keys import STORE_MANAGE_CALLCENTER
from app.dependencies import group_auth
from app.dependencies.associate_auth import (
    check_associate_grant,
    exc_detail,
    validate_object_id,
)
from app.schemas.CallCenterManagementList import (
    UpdateCallCenterManagementListDto,
    UpsertCallCenterManagementListDto,
)
from app.services import CallCenterManagementListService
from app.utils.ResponseUtils import error_json_response, get_successful_response

callCenterManagementListRouter = APIRouter(prefix="/callCenterManagementList")


def _http_error(exc: HTTPException) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content={"error": exc_detail(exc)})


def _authorize_existing_list_mutation(request: Request, list_id: str) -> Dict[str, Any]:
    is_admin = group_auth.is_super_admin_request(request)
    caller_uid = None if is_admin else group_auth.require_authenticated_uid(request)

    valid_id = validate_object_id(list_id, "id")
    existing = CallCenterManagementListService.find_by_id(valid_id)
    if existing is None or (isinstance(existing, dict) and existing.get("active") is False):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Lista no encontrada.",
        )

    cc_id = existing.get("callcenter_id") if isinstance(existing, dict) else getattr(existing, "callcenter_id", None)
    if not is_admin:
        if not cc_id or not group_auth.user_belongs_to_group(caller_uid, cc_id):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="No tienes acceso a este call center.",
            )
        owner_uid = (
            existing.get("user_uid") or existing.get("user_id")
            if isinstance(existing, dict)
            else getattr(existing, "user_uid", None)
        )
        owner_clean = str(owner_uid).strip() if owner_uid is not None else ""
        if owner_clean and owner_clean != caller_uid:
            if not group_auth.is_group_owner(caller_uid, cc_id):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Solo el creador o dueño del call center puede modificar esta lista privada.",
                )
        check_associate_grant(request, cc_id, STORE_MANAGE_CALLCENTER)

    return existing


@callCenterManagementListRouter.post("", tags=["Call Center Management List"])
@callCenterManagementListRouter.post("/", include_in_schema=False)
def insert(request: Request, payload: UpsertCallCenterManagementListDto = Body(...)):
    try:
        is_admin = group_auth.is_super_admin_request(request)
        caller_uid = None if is_admin else group_auth.require_authenticated_uid(request)

        cc_id = validate_object_id(payload.callcenter_id, "callcenter_id")
        if not payload.name.strip():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="El nombre de la lista es obligatorio.",
            )
        validated_groups = [validate_object_id(gid, "groups") for gid in payload.groups]
        payload.callcenter_id = cc_id
        payload.groups = validated_groups

        if not is_admin:
            if not group_auth.user_belongs_to_group(caller_uid, cc_id):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="No tienes acceso a este call center.",
                )
            target_uid = (payload.user_uid or "").strip() if payload.user_uid is not None else ""
            if target_uid and target_uid != caller_uid and not group_auth.is_group_owner(caller_uid, cc_id):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="No puedes crear listas privadas para otro usuario.",
                )
            check_associate_grant(request, cc_id, STORE_MANAGE_CALLCENTER)

        response = CallCenterManagementListService.insert(payload)
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content=get_successful_response(jsonable_encoder(response)),
        )
    except HTTPException as e:
        return _http_error(e)
    except Exception as e:
        return error_json_response(e)


@callCenterManagementListRouter.get("", tags=["Call Center Management List"])
@callCenterManagementListRouter.get("/", include_in_schema=False)
def find(
    request: Request,
    callcenter_id: Optional[str] = Query(None, title="callcenter_id"),
    user_uid: Optional[str] = Query(None, title="user_uid"),
    user_id: Optional[str] = Query(None, title="user_id"),
):
    try:
        cc_id = validate_object_id(callcenter_id, "callcenter_id")
        group_auth.assert_read_group_access(request, cc_id)

        filters: Dict[str, Any] = {
            "active": True,
            "callcenter_id": cc_id,
        }

        requested_uid = user_uid if user_uid is not None else user_id
        is_admin = group_auth.is_super_admin_request(request)
        user_state = getattr(getattr(request, "state", None), "user", None)
        caller_uid = str(user_state["uid"]) if isinstance(user_state, dict) and user_state.get("uid") else None

        if requested_uid is not None and str(requested_uid).strip():
            uid_clean = str(requested_uid).strip()
            if not is_admin and caller_uid and uid_clean != caller_uid and not group_auth.is_group_owner(caller_uid, cc_id):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="No tienes acceso a las listas privadas de otro usuario.",
                )
            filters["$or"] = [{"user_uid": uid_clean}, {"user_id": uid_clean}]
        elif not is_admin:
            if caller_uid:
                filters["$or"] = [
                    {"user_uid": {"$in": [None, ""]}, "user_id": {"$in": [None, ""]}},
                    {"user_uid": caller_uid},
                    {"user_id": caller_uid},
                ]
            else:
                filters["user_uid"] = {"$in": [None, ""]}
                filters["user_id"] = {"$in": [None, ""]}

        response = CallCenterManagementListService.find(filters)

        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content=get_successful_response(jsonable_encoder(response)),
        )
    except HTTPException as e:
        return _http_error(e)
    except Exception as e:
        return error_json_response(e)


@callCenterManagementListRouter.get("/{id}", tags=["Call Center Management List"])
def find_by_id(request: Request, id: str):
    try:
        list_id = validate_object_id(id, "id")
        response = CallCenterManagementListService.find_by_id(list_id)
        if response is None or (isinstance(response, dict) and response.get("active") is False):
            if not group_auth.is_super_admin_request(request):
                user = getattr(getattr(request, "state", None), "user", None)
                if not user or not user.get("uid"):
                    group_auth.assert_read_group_access(request, None)
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Lista no encontrada.",
            )
        cc_id = (
            response.get("callcenter_id")
            if isinstance(response, dict)
            else getattr(response, "callcenter_id", None)
        )
        group_auth.assert_read_group_access(request, cc_id)

        if not group_auth.is_super_admin_request(request):
            owner_uid = (
                response.get("user_uid") or response.get("user_id")
                if isinstance(response, dict)
                else getattr(response, "user_uid", None)
            )
            owner_clean = str(owner_uid).strip() if owner_uid is not None else ""
            user = getattr(getattr(request, "state", None), "user", None)
            caller_uid = str(user["uid"]) if isinstance(user, dict) and user.get("uid") else None
            if owner_clean and caller_uid and owner_clean != caller_uid and not group_auth.is_group_owner(caller_uid, cc_id):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="No tienes acceso a esta lista privada.",
                )

        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content=get_successful_response(jsonable_encoder(response)),
        )
    except HTTPException as e:
        return _http_error(e)
    except Exception as e:
        return error_json_response(e)


@callCenterManagementListRouter.put("/{id}", tags=["Call Center Management List"])
def update(
    request: Request,
    id: str,
    payload: UpdateCallCenterManagementListDto = Body(...),
):
    try:
        existing = _authorize_existing_list_mutation(request, id)
        valid_id = validate_object_id(id, "id")
        if not payload.name.strip():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="El nombre de la lista es obligatorio.",
            )
        if not group_auth.is_super_admin_request(request):
            caller_uid = group_auth.require_authenticated_uid(request)
            cc_id = existing.get("callcenter_id") if isinstance(existing, dict) else getattr(existing, "callcenter_id", None)
            target_uid = (payload.user_uid or "").strip() if payload.user_uid is not None else ""
            if target_uid and target_uid != caller_uid and not group_auth.is_group_owner(caller_uid, cc_id):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="No puedes reasignar una lista privada a otro usuario.",
                )
        payload.groups = [validate_object_id(gid, "groups") for gid in payload.groups]

        response = CallCenterManagementListService.update(valid_id, payload)
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content=get_successful_response(jsonable_encoder(response)),
        )
    except HTTPException as e:
        return _http_error(e)
    except Exception as e:
        return error_json_response(e)


@callCenterManagementListRouter.delete("/{id}", tags=["Call Center Management List"])
def delete(request: Request, id: str):
    try:
        _authorize_existing_list_mutation(request, id)
        valid_id = validate_object_id(id, "id")
        response = CallCenterManagementListService.delete(valid_id)
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content=get_successful_response(jsonable_encoder(response)),
        )
    except HTTPException as e:
        return _http_error(e)
    except Exception as e:
        return error_json_response(e)