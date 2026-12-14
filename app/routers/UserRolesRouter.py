from fastapi.responses import JSONResponse
from fastapi import APIRouter, Body, Request, status, Query, HTTPException
from app.schemas.UserRoles import UserRoles
from app.services import UserRolesService as userRolesService
from typing import Optional
from app.utils.ResponseUtils import get_successful_response, error_json_response
from app.dependencies.group_auth import (
    _caller_uid,
    _log_read_scope_denied,
    assert_read_group_access,
    authorize_role_mutation,
    is_super_admin_request,
    _read_scope_enforcing,
)
from fastapi.encoders import jsonable_encoder


userRolesRouter = APIRouter(prefix="/userRoles")


@userRolesRouter.post("", description="Insert a new user role", tags=["User Roles"])
@userRolesRouter.post("/", include_in_schema=False)
def insert(request: Request, payload: UserRoles = Body()):
    try:
        authorize_role_mutation(request, payload.user_uid, payload.group, payload.role)
        response = userRolesService.insert(payload)
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(jsonable_encoder(response)))
    except HTTPException as e:
        return error_json_response(e)


@userRolesRouter.get("", description="find user roles", tags=["User Roles"])
@userRolesRouter.get("/", include_in_schema=False)
def find(
    request: Request,
    user_id: Optional[str] = Query(None, title="user_uid"),
    role: Optional[str] = Query(None, title="role"),
    group: Optional[str] = Query(None, title="group"),
    active: Optional[bool] = Query(None, title="active")
):
    try:
        if not is_super_admin_request(request):
            caller_uid = _caller_uid(request)
            is_self_lookup = user_id is not None and str(user_id).strip() == caller_uid
            if group is not None and str(group).strip():
                assert_read_group_access(request, group)
            elif not is_self_lookup:
                _log_read_scope_denied(
                    request,
                    caller_uid,
                    "user_roles_scope_denied",
                    target_user_id=user_id,
                    role=role,
                )
                if _read_scope_enforcing():
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="No tienes acceso a estos roles.",
                    )

        filters = {}

        if user_id != None:
            filters["user_uid"] = user_id
        if role != None:
            filters["role"] = role
        if group != None:
            filters["group"] = group
        if active != None:
            filters["active"] = active

        response = userRolesService.find(filters)

        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(jsonable_encoder(response)))
    except HTTPException as e:
        return error_json_response(e)


@userRolesRouter.post("/activate-role", description="Activate the user role", tags=["User Roles"])
def activate_role(request: Request, payload=Body(...)):
    try:
        user_uid = payload["user_uid"]
        role = payload["role"]
        new_group_id = payload["new_group_id"]

        authorize_role_mutation(request, user_uid, new_group_id, role, owner_self_activation=True)

        response = userRolesService.activate_role(user_uid, role, new_group_id)

        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(jsonable_encoder(response)))
    except HTTPException as e:
        return error_json_response(e)


@userRolesRouter.post("/add-role-to-user", description="Adds an active role to a user for a group", tags=["User Roles"])
def add_role_to_user(request: Request, payload=Body(...)):
    try:
        user_uid = payload["user_uid"]
        role = payload["role"]
        group = payload["group"]

        authorize_role_mutation(request, user_uid, group, role)

        response = userRolesService.add_role_to_user(user_uid, role, group)

        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(jsonable_encoder(response)))
    except HTTPException as e:
        return error_json_response(e)


@userRolesRouter.post("/delete-role-from-user", description="deletes a given role for a user", tags=["User Roles"])
def remove(request: Request, payload=Body(...)):
    try:
        user_uid = payload["user_uid"]
        role = payload["role"]
        group = payload["group"]

        authorize_role_mutation(request, user_uid, group, role, removing=True)

        response = userRolesService.remove_role_from_user(
            user_uid, role, group)

        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(jsonable_encoder(response)))
    except HTTPException as e:
        return error_json_response(e)
