from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Body, HTTPException, Query, Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse

from app.dependencies import group_auth
from app.dependencies.associate_auth import exc_detail, validate_object_id
from app.repositories import GroupRepository
from app.schemas.CallCenterRequestStatus import CallCenterRequestStatusCreate
from app.services import CallCenterRequestStatusService, CallCenterService
from app.utils.ResponseUtils import get_successful_response

callCenterRouter = APIRouter(prefix="/callCenter")


def _http_error(exc: HTTPException) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content={"error": exc_detail(exc)})


@callCenterRouter.get("", description="Call center requests query", tags=["Call Center"])
@callCenterRouter.get("/", include_in_schema=False)
def find(
    request: Request,
    search_term: Optional[str] = Query(None, title="search_term"),
    positions: Optional[List[str]] = Query(None, title="positions"),
    unitsOfMeasure: Optional[List[str]] = Query(None, title="unitsOfMeasure"),
    statuses: Optional[List[str]] = Query(None, title="statuses"),
    managementListIds: Optional[str] = Query(None, title="managementListIds"),
):
    try:
        if group_auth.is_super_admin_request(request):
            raw_group = getattr(request.state, "groupSelected", None) or request.headers.get("groupselected")
            groupSelected = validate_object_id(raw_group, "groupSelected")
        else:
            group_auth.require_authenticated_uid(request)
            raw_group = getattr(request.state, "groupSelected", None) or request.headers.get("groupselected")
            validate_object_id(raw_group, "groupSelected")
            groupSelected = group_auth.require_group_membership_from_header(request)

        filters: Dict[str, Any] = {}

        if search_term is not None:
            filters["search_term"] = search_term

        if positions is not None:
            filters["positions"] = positions

        if unitsOfMeasure is not None:
            filters["unitsOfMeasure"] = unitsOfMeasure

        if statuses is not None:
            filters["statuses"] = statuses

        if managementListIds is not None and managementListIds.strip():
            raw_ids = [item.strip() for item in managementListIds.split(",") if item.strip()]
            filters["managementListIds"] = [
                validate_object_id(lid, "managementListIds") for lid in raw_ids
            ]

        response = CallCenterService.find(groupSelected, filters)

        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content=get_successful_response(jsonable_encoder(response)),
        )
    except HTTPException as e:
        return _http_error(e)


@callCenterRouter.post("/get_users_of_callcenters_from_group_ids", tags=["Call Center"])
def get_users_of_callcenters_from_group_ids(request: Request, payload=Body()):
    try:
        group_ids = payload.get("group_ids") if isinstance(payload, dict) else None
        if not isinstance(group_ids, list):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="group_ids debe ser una lista válida.",
            )

        validated_ids = [validate_object_id(gid, "group_ids") for gid in group_ids]
        if not validated_ids:
            if not group_auth.is_super_admin_request(request):
                user = getattr(getattr(request, "state", None), "user", None)
                if not user or not user.get("uid"):
                    group_auth.assert_read_group_access(request, None)
            return JSONResponse(
                status_code=status.HTTP_200_OK,
                content=get_successful_response([]),
            )

        for gid in validated_ids:
            group_auth.assert_read_group_access(request, gid)

        response = CallCenterService.get_users_of_callcenters_from_group_ids(validated_ids)
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content=get_successful_response(jsonable_encoder(response)),
        )
    except HTTPException as e:
        return _http_error(e)


@callCenterRouter.get(
    "/get-related-groups/{callcenter_id}",
    description="gets groups that added the callcenter",
    tags=["Call Center"],
)
def get_related_groups(request: Request, callcenter_id: str):
    try:
        cc_id = validate_object_id(callcenter_id, "callcenter_id")
        group_auth.assert_read_group_access(request, cc_id)
        response = CallCenterService.get_related_groups(cc_id)
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content=get_successful_response(jsonable_encoder(response)),
        )
    except HTTPException as e:
        return _http_error(e)


def _require_callcenter_context(request: Request) -> tuple[str, Optional[str]]:
    if group_auth.is_super_admin_request(request):
        raw_group = getattr(request.state, "groupSelected", None) or request.headers.get("groupselected")
        cc_id = validate_object_id(raw_group, "groupSelected")
        user = getattr(request.state, "user", None)
        uid = str(user.get("uid")) if isinstance(user, dict) and user.get("uid") else None
        return cc_id, uid

    uid = group_auth.require_authenticated_uid(request)
    raw_group = getattr(request.state, "groupSelected", None) or request.headers.get("groupselected")
    validate_object_id(raw_group, "groupSelected")
    cc_id = group_auth.require_group_membership_from_header(request)
    group_doc = GroupRepository.find_by_id(cc_id)
    if not group_doc or group_doc.get("is_callcenter") is not True:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Solo un call center puede gestionar estados aislados de call center.",
        )
    return cc_id, uid


@callCenterRouter.post(
    "/request-status",
    description="Mark a part request Agotado/No manejo for this call center + linked store only",
    tags=["Call Center"],
)
def upsert_callcenter_request_status(
    request: Request,
    payload: CallCenterRequestStatusCreate = Body(...),
):
    try:
        cc_id, uid = _require_callcenter_context(request)
        response = CallCenterRequestStatusService.upsert_status(
            callcenter_id=cc_id,
            group_id=payload.group_id,
            request_id=payload.request_id,
            status_value=payload.status,
            user_uid=uid,
        )
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content=get_successful_response(jsonable_encoder(response)),
        )
    except HTTPException as e:
        return _http_error(e)


@callCenterRouter.get(
    "/request-status",
    description="List isolated call center statuses for this call center",
    tags=["Call Center"],
)
def list_callcenter_request_statuses(
    request: Request,
    group_id: Optional[str] = Query(None, title="group_id"),
    request_id: Optional[str] = Query(None, title="request_id"),
):
    try:
        cc_id, _ = _require_callcenter_context(request)
        response = CallCenterRequestStatusService.list_statuses(
            callcenter_id=cc_id,
            group_id=group_id,
            request_id=request_id,
        )
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content=get_successful_response(jsonable_encoder(response)),
        )
    except HTTPException as e:
        return _http_error(e)


@callCenterRouter.delete(
    "/request-status/{status_id}",
    description="Restore (remove) an isolated call center status by id",
    tags=["Call Center"],
)
def delete_callcenter_request_status_by_id(request: Request, status_id: str):
    try:
        cc_id, _ = _require_callcenter_context(request)
        deleted = CallCenterRequestStatusService.delete_status_by_id(cc_id, status_id)
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content=get_successful_response(deleted),
        )
    except HTTPException as e:
        return _http_error(e)


@callCenterRouter.delete(
    "/request-status",
    description="Restore (remove) an isolated call center status by (group_id, request_id)",
    tags=["Call Center"],
)
def delete_callcenter_request_status_by_key(
    request: Request,
    group_id: str = Query(..., title="group_id"),
    request_id: str = Query(..., title="request_id"),
):
    try:
        cc_id, _ = _require_callcenter_context(request)
        deleted = CallCenterRequestStatusService.delete_status_by_key(cc_id, group_id, request_id)
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content=get_successful_response(deleted),
        )
    except HTTPException as e:
        return _http_error(e)
