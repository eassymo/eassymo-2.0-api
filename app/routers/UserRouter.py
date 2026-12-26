from fastapi.responses import JSONResponse
from fastapi import APIRouter, Body, Depends, Request, status, Query, HTTPException
from app.middleware.rate_limit import rate_limit_dependency
from pydantic import BaseModel
from app.schemas.Users import UserSchema
from app.utils import TypeUtilities as typeUtilities
from app.services import UserService as userService
from app.services.WhatsappIntakeVerificationService import WhatsappIntakeVerificationService
from typing import Optional
from app.utils.ResponseUtils import error_json_response, get_successful_response, get_unsuccessful_response
from app.dependencies.group_auth import (
    is_super_admin_request,
    require_authenticated_uid,
    require_group_membership_from_header,
)
from app.repositories import GroupRepository as groupRepository
from fastapi.encoders import jsonable_encoder


userRouter = APIRouter(prefix="/users")


class WhatsappIntakeStartRequest(BaseModel):
    phone: str


class WhatsappIntakeConfirmRequest(BaseModel):
    token: str


@userRouter.get("/me/whatsapp-intake/status", tags=["Users"])
def whatsapp_intake_status(request: Request):
    uid = require_authenticated_uid(request)
    group_id = require_group_membership_from_header(request)
    result = WhatsappIntakeVerificationService().get_status(uid, group_id)
    return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(result))


@userRouter.post(
    "/me/whatsapp-intake/start",
    tags=["Users"],
    dependencies=[Depends(rate_limit_dependency("whatsapp_intake_start", limit=10, window_seconds=60, scope="uid"))],
)
def whatsapp_intake_start(request: Request, payload: WhatsappIntakeStartRequest = Body(...)):
    uid = require_authenticated_uid(request)
    group_id = require_group_membership_from_header(request)
    result = WhatsappIntakeVerificationService().start(uid, group_id, payload.phone)
    return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(result))


@userRouter.get("/me/whatsapp-intake/pending/{token}", tags=["Users"])
def whatsapp_intake_preview(request: Request, token: str):
    uid = require_authenticated_uid(request)
    result = WhatsappIntakeVerificationService().preview(uid, token)
    return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(result))


@userRouter.post("/me/whatsapp-intake/confirm", tags=["Users"])
def whatsapp_intake_confirm(request: Request, payload: WhatsappIntakeConfirmRequest = Body(...)):
    uid = require_authenticated_uid(request)
    result = WhatsappIntakeVerificationService().confirm(uid, payload.token)
    return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(result))

@userRouter.post("/create", response_description="User creation endpoint", response_model=UserSchema, tags=["Users"])
def create(request: Request, user: UserSchema = Body(...)):
    caller_uid = require_authenticated_uid(request)
    if str(user.uid) != str(caller_uid):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Token uid must match user uid",
        )
    response = typeUtilities.parse_json(userService.create_user(user))
    return JSONResponse(status_code=status.HTTP_201_CREATED, content=response)

MIN_USER_SEARCH_LENGTH = 3
MAX_USER_SEARCH_RESULTS = 20


def _caller_owns_any_group(caller_uid: str) -> bool:
    result = groupRepository.find({"owner": caller_uid}, {"_id": 1})
    if hasattr(result, "limit"):
        result = result.limit(1)
    return len(list(result)) > 0


@userRouter.get(
    "",
    response_description="users found",
    tags=["Users"],
    dependencies=[Depends(rate_limit_dependency("users_list", limit=30, window_seconds=60, scope="uid"))],
)
@userRouter.get(
    "/",
    include_in_schema=False,
    dependencies=[Depends(rate_limit_dependency("users_list", limit=30, window_seconds=60, scope="uid"))],
)
def list_users(request: Request, search_argument: Optional[str] = Query(None, title="search_argument")):
    try:
        caller_uid = require_authenticated_uid(request)
        super_admin = is_super_admin_request(request)
        trimmed_search = (search_argument or "").strip()

        if not super_admin:
            if not _caller_owns_any_group(caller_uid):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Only group owners can search users",
                )
            if len(trimmed_search) < MIN_USER_SEARCH_LENGTH:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"search_argument must be at least {MIN_USER_SEARCH_LENGTH} characters",
                )

        filters = {}
        if trimmed_search:
            filters["search_argument"] = trimmed_search
        response = userService.find_users(
            filters,
            limit=MAX_USER_SEARCH_RESULTS,
            redact_phone=not super_admin,
        )
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(jsonable_encoder(response)))
    except HTTPException as e:
        return error_json_response(e)


@userRouter.get("/{uid}", response_description="User information endpoint", response_model=UserSchema, tags=["Users"])
def get_user(request: Request, uid: str):
    caller_uid = require_authenticated_uid(request)
    if str(caller_uid) != str(uid) and not is_super_admin_request(request):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Cannot access another user's profile",
        )
    response = typeUtilities.parse_json(userService.find_user(uid))
    return JSONResponse(status_code=status.HTTP_200_OK, content=response)


@userRouter.put("/{uid}", response_description="Edit user", response_model=UserSchema, tags=["Users", "Edit"])
def update(request: Request, uid: str, user: UserSchema = Body()):
    caller_uid = require_authenticated_uid(request)
    super_admin = is_super_admin_request(request)
    if str(caller_uid) != str(uid) and not super_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Cannot update another user's profile",
        )
    response = typeUtilities.parse_json(
        userService.update_user(uid, user, is_super_admin=super_admin)
    )
    return JSONResponse(status_code=status.HTTP_200_OK, content=response)


@userRouter.post("/add-role", response_model=UserSchema, tags=["Users"])
def add_role(request: Request, payload = Body(...)):
    try:
        caller_uid = require_authenticated_uid(request)
        if str(payload["user_uid"]) != str(caller_uid):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Cannot modify roles for another user",
            )
        response = userService.add_role_to_user(payload["user_uid"], payload["role_id"])
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(jsonable_encoder(response)))
    except (HTTPException) as e:
        return JSONResponse(status_code=e.status_code if hasattr(e, 'status_code') else status.HTTP_500_INTERNAL_SERVER_ERROR, content=get_unsuccessful_response(e))


@userRouter.post("/remove-role", response_model=UserSchema, tags=["Users"])
def remove_role(request: Request, payload = Body(...)):
    try:
        caller_uid = require_authenticated_uid(request)
        if str(payload["user_uid"]) != str(caller_uid):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Cannot modify roles for another user",
            )
        response = userService.remove_role_from_user(payload["user_uid"], payload["role_id"])
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(jsonable_encoder(response)))
    except (HTTPException) as e:
        return JSONResponse(status_code=e.status_code if hasattr(e, 'status_code') else status.HTTP_500_INTERNAL_SERVER_ERROR, content=get_unsuccessful_response(e))
