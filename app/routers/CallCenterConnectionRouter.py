from typing import Optional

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
from app.schemas.CallCenterConnection import CallCenterConnection
from app.services import CallCenterConnectionService
from app.utils.ResponseUtils import get_successful_response

callCenterConnectionRouter = APIRouter(prefix="/callCenterConnection")


def _http_error(exc: HTTPException) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content={"error": exc_detail(exc)})


@callCenterConnectionRouter.post(
    "",
    description="creates a unique connection between a call center and a group",
    tags=["Call Center"],
)
@callCenterConnectionRouter.post("/", include_in_schema=False)
def insert(request: Request, payload: CallCenterConnection = Body()):
    try:
        is_admin = group_auth.is_super_admin_request(request)
        caller_uid = None if is_admin else group_auth.require_authenticated_uid(request)

        cc_id = validate_object_id(payload.callcenter_id, "callcenter_id")
        gid = validate_object_id(payload.group_id, "group_id")
        payload.callcenter_id = cc_id
        payload.group_id = gid

        if not is_admin:
            if not group_auth.user_belongs_to_group(caller_uid, gid):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="No tienes permiso para vincular un call center a esta tienda.",
                )
            check_associate_grant(request, gid, STORE_MANAGE_CALLCENTER)

        response = CallCenterConnectionService.insert(payload)

        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content=get_successful_response(jsonable_encoder(response)),
        )
    except HTTPException as e:
        return _http_error(e)


@callCenterConnectionRouter.get(
    "",
    description="query service for call center connections",
    tags=["Call Center"],
)
@callCenterConnectionRouter.get("/", include_in_schema=False)
def find(
    request: Request,
    callcenter_id: Optional[str] = Query(default=None, title="callcenter_id"),
    group_id: Optional[str] = Query(default=None, title="group_id"),
):
    try:
        filters = {}

        if callcenter_id is not None:
            filters["callcenter_id"] = validate_object_id(callcenter_id, "callcenter_id")

        if group_id is not None:
            filters["group_id"] = validate_object_id(group_id, "group_id")

        if not filters:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Se requiere callcenter_id o group_id.",
            )

        group_auth.assert_read_any_group_access(
            request,
            [filters.get("callcenter_id"), filters.get("group_id")],
        )

        response = CallCenterConnectionService.find(filters)
        records = response or []

        for rec in records:
            rec_cc = rec.get("callcenter_id") if isinstance(rec, dict) else getattr(rec, "callcenter_id", None)
            rec_gid = rec.get("group_id") if isinstance(rec, dict) else getattr(rec, "group_id", None)
            group_auth.assert_read_any_group_access(request, [rec_cc, rec_gid])

        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content=get_successful_response(jsonable_encoder(records)),
        )
    except HTTPException as e:
        return _http_error(e)


@callCenterConnectionRouter.delete("/{id}", description="delete service", tags=["Call Center"])
def delete(request: Request, id: str):
    try:
        is_admin = group_auth.is_super_admin_request(request)
        caller_uid = None if is_admin else group_auth.require_authenticated_uid(request)

        conn_id = validate_object_id(id, "id")
        existing = CallCenterConnectionService.find_by_id(conn_id)
        if existing is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Conexión no encontrada.",
            )

        if not is_admin:
            doc_gid = existing.get("group_id")
            doc_cc = existing.get("callcenter_id")
            belongs_store = bool(doc_gid) and group_auth.user_belongs_to_group(caller_uid, doc_gid)
            belongs_cc = bool(doc_cc) and group_auth.user_belongs_to_group(caller_uid, doc_cc)
            if not (belongs_store or belongs_cc):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="No tienes permiso para eliminar esta conexión.",
                )
            if belongs_store and belongs_cc:
                try:
                    check_associate_grant(request, doc_gid, STORE_MANAGE_CALLCENTER)
                except HTTPException as store_exc:
                    if store_exc.status_code == status.HTTP_403_FORBIDDEN:
                        check_associate_grant(request, doc_cc, STORE_MANAGE_CALLCENTER)
                    else:
                        raise
            else:
                matching_group = doc_gid if belongs_store else doc_cc
                check_associate_grant(request, matching_group, STORE_MANAGE_CALLCENTER)

        response = CallCenterConnectionService.delete(conn_id)

        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content=get_successful_response(jsonable_encoder(response)),
        )
    except HTTPException as e:
        return _http_error(e)