from fastapi.responses import JSONResponse
from fastapi import APIRouter, Body, Depends, HTTPException, Request, status, Query
from app.middleware.rate_limit import rate_limit_dependency
from app.dependencies.group_auth import (
    assert_any_group_membership,
    assert_read_any_group_access,
    assert_read_group_access,
    is_super_admin_request,
    require_authenticated_uid,
    validate_oid,
)
from app.repositories import InvitationRepository as invitationRepository
from app.services import NetworkService as networkService
from app.schemas.Invitations import InvitationsSchema
from app.utils import TypeUtilities as typeUtilities
from typing import Optional
from app.utils.ResponseUtils import get_successful_response, get_unsuccessful_response
from fastapi.encoders import jsonable_encoder


networkRouter = APIRouter(prefix="/network")


@networkRouter.post(
    "/send-invite",
    response_description="response that we get from the meta api when we send an invite",
    tags=["invite"],
    dependencies=[Depends(rate_limit_dependency("network_send_invite", limit=10, window_seconds=60, scope="uid"))],
)
def send_invite(
    request: Request,
    inviteId: Optional[str] = Query(None, title="inviteId", description="invite id used for re sending the invite"),
    payload: InvitationsSchema = Body(...),
):
    caller_uid = require_authenticated_uid(request)
    if not is_super_admin_request(request):
        if inviteId:
            clean_invite_id = validate_oid(inviteId, "inviteId")
            existing = invitationRepository.find_by_id(clean_invite_id)
            if not existing:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invitación no encontrada.")
            assert_any_group_membership(
                request,
                [existing.get("creator_group")],
                allowed_uids=[existing.get("user")],
                detail="No tienes permiso para reenviar esta invitación.",
            )
            inviteId = clean_invite_id
        else:
            raw_group = payload.creator_group or getattr(request.state, "groupSelected", None) or request.headers.get("groupselected")
            invoking_group = validate_oid(raw_group, "creator_group")
            assert_any_group_membership(
                request,
                [invoking_group],
                detail="No tienes permiso para enviar invitaciones desde esta tienda.",
            )
            payload.creator_group = invoking_group
            payload.user = caller_uid
    response = networkService.sendNetworkInvitationMessage(inviteId, payload)
    return JSONResponse(status_code=status.HTTP_201_CREATED, content=get_successful_response(jsonable_encoder(response)))


@networkRouter.get("/user-invites/{id}", response_description="user invites", tags=["invite"])
def get_user_invites(request: Request, id: str):
    assert_read_any_group_access(
        request,
        [],
        allowed_uids=[id],
        detail="No tienes acceso a las invitaciones de otro usuario.",
    )
    response = typeUtilities.parse_json(networkService.get_user_invites(id))
    return JSONResponse(status_code=status.HTTP_200_OK, content=response)


@networkRouter.get("/user-network", response_description="User network, this includes all of the invites and all of the members connected to the user group", tags=["invite"])
def get_user_network(
    request: Request,
    user_uid: Optional[str] = Query(
        None, title="user_uid", description="user uid used for checking the users that are a part of the user network"),
    group_id: Optional[str] = Query(None, title="group_id"),
):
    if not is_super_admin_request(request):
        caller_uid = require_authenticated_uid(request)
        clean_gid = str(group_id).strip() if group_id else ""
        clean_uid = str(user_uid).strip() if user_uid else ""
        if clean_gid:
            clean_gid = validate_oid(clean_gid, "group_id")
            assert_read_group_access(request, clean_gid)
            group_id = clean_gid
        elif clean_uid:
            if clean_uid != caller_uid:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="No tienes acceso a la red de otro usuario.",
                )
        else:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Debes indicar una tienda o usuario autorizado.",
            )
    response = typeUtilities.parse_json(
        networkService.get_user_network(user_uid, group_id))
    return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(jsonable_encoder(response)))
