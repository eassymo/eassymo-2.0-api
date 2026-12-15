from typing import Any, Dict, Optional

from fastapi import APIRouter, Body, HTTPException, Query, Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse

from app.authz.grant_keys import STORE_MANAGE_COMMISSIONERS
from app.dependencies import group_auth
from app.dependencies.associate_auth import check_associate_grant, exc_detail, validate_object_id
from app.services import CommissionerInviteService as commissionerInviteService
from app.utils.ResponseUtils import get_successful_response, get_unsuccessful_response


commissionerInviteRouter = APIRouter(prefix="/commissioner-invites", tags=["Commissioner invites"])


@commissionerInviteRouter.post("")
@commissionerInviteRouter.post("/", include_in_schema=False)
def create_commissioner_invite(request: Request, payload: Dict[str, Any] = Body(...)):
    try:
        group_selected = group_auth.require_group_membership_from_header(request)
        check_associate_grant(request, group_selected, STORE_MANAGE_COMMISSIONERS)
        request.state.groupSelected = group_selected
        census_id = validate_object_id(payload.get("census_id"), "census_id")
        data = commissionerInviteService.create_invite(request, census_id)
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content=get_successful_response(jsonable_encoder(data)),
        )
    except HTTPException as e:
        return JSONResponse(
            status_code=e.status_code,
            content=get_unsuccessful_response(exc_detail(e)),
        )


@commissionerInviteRouter.get("")
@commissionerInviteRouter.get("/", include_in_schema=False)
def list_commissioner_invites(
    request: Request,
    commissioner_group_id: Optional[str] = Query(
        None,
        description="Invites originated by this commissioner group",
    ),
    invited_group_id: Optional[str] = Query(
        None,
        description="Invites targeting this invited group",
    ),
    invite_status: Optional[str] = Query(None, alias="status"),
):
    try:
        gs = getattr(request.state, "groupSelected", None) or request.headers.get("groupselected")
        cg = commissioner_group_id
        ig = invited_group_id
        if cg is None and ig is None:
            cg = gs

        if not cg and not ig:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "commissioner_group_id o invited_group_id es requerido",
            )

        if cg is not None:
            cg = validate_object_id(cg, "commissioner_group_id")
        if ig is not None:
            ig = validate_object_id(ig, "invited_group_id")

        group_auth.assert_read_any_group_access(request, [cg, ig])

        data = commissionerInviteService.list_invites(cg, ig, invite_status)
        for rec in data:
            group_auth.assert_read_any_group_access(
                request,
                [rec.get("commissioner_group_id"), rec.get("invited_group_id")],
            )
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content=get_successful_response(jsonable_encoder(data)),
        )
    except HTTPException as e:
        return JSONResponse(
            status_code=e.status_code,
            content=get_unsuccessful_response(exc_detail(e)),
        )


@commissionerInviteRouter.post("/revoke-accepted")
def revoke_accepted_commissioner_relationship(
    request: Request, payload: Dict[str, Any] = Body(...)
):
    try:
        group_selected = group_auth.require_group_membership_from_header(request)
        check_associate_grant(request, group_selected, STORE_MANAGE_COMMISSIONERS)
        request.state.groupSelected = group_selected

        cg_raw = payload.get("commissioner_group_id")
        ig_raw = payload.get("invited_group_id")
        if not cg_raw and not ig_raw:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "commissioner_group_id o invited_group_id requerido",
            )
        cg = validate_object_id(cg_raw, "commissioner_group_id") if cg_raw else None
        ig = validate_object_id(ig_raw, "invited_group_id") if ig_raw else None

        data = commissionerInviteService.revoke_accepted_relationship(
            request,
            commissioner_group_id=cg,
            invited_group_id=ig,
        )
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content=get_successful_response(jsonable_encoder(data)),
        )
    except HTTPException as e:
        return JSONResponse(
            status_code=e.status_code,
            content=get_unsuccessful_response(exc_detail(e)),
        )


@commissionerInviteRouter.get("/{invite_id}")
def get_commissioner_invite(request: Request, invite_id: str):
    try:
        invite_id = validate_object_id(invite_id, "invite_id")
        if not group_auth.is_super_admin_request(request):
            user = getattr(getattr(request, "state", None), "user", None)
            if not user or not user.get("uid"):
                group_auth.assert_read_any_group_access(
                    request,
                    [],
                    detail="No tienes permiso para ver esta invitación",
                )

        gs = getattr(request.state, "groupSelected", None) or request.headers.get("groupselected")
        data = commissionerInviteService.find_by_id_public(
            invite_id,
            gs,
            bypass_group_check=True,
        )
        group_auth.assert_read_any_group_access(
            request,
            [data.get("commissioner_group_id"), data.get("invited_group_id")],
            detail="No tienes permiso para ver esta invitación",
        )
        if (
            not group_auth.is_super_admin_request(request)
            and not group_auth._read_scope_enforcing()
            and gs
            and str(gs) not in (str(data.get("commissioner_group_id")), str(data.get("invited_group_id")))
        ):
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                "No tienes permiso para ver esta invitación",
            )
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content=get_successful_response(jsonable_encoder(data)),
        )
    except HTTPException as e:
        return JSONResponse(
            status_code=e.status_code,
            content=get_unsuccessful_response(exc_detail(e)),
        )


@commissionerInviteRouter.patch("/{invite_id}/respond")
def respond_commissioner_invite(
    request: Request,
    invite_id: str,
    payload: Dict[str, Any] = Body(...),
):
    try:
        group_selected = group_auth.require_group_membership_from_header(request)
        check_associate_grant(request, group_selected, STORE_MANAGE_COMMISSIONERS)
        request.state.groupSelected = group_selected

        invite_id = validate_object_id(invite_id, "invite_id")
        st = payload.get("status")
        if not st:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, 'status es requerido ("ACCEPTED" o "REJECTED")',
            )
        data = commissionerInviteService.respond_invite(request, invite_id, str(st))
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content=get_successful_response(jsonable_encoder(data)),
        )
    except HTTPException as e:
        return JSONResponse(
            status_code=e.status_code,
            content=get_unsuccessful_response(exc_detail(e)),
        )
