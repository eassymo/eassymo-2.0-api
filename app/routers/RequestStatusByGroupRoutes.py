from typing import Optional
from fastapi import APIRouter, Body, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse
from fastapi.encoders import jsonable_encoder
from app.dependencies import group_auth
from app.dependencies.associate_auth import exc_detail, validate_object_id
from app.repositories import (
    CallCenterConnectionRepository,
    GroupRepository,
    PartRequestRepository,
    RequestStatusByGroupRepository,
)
from app.schemas.RequestStatusByGroup import RequestStatusByGroup
from app.services import RequestStatusByGroupService
from app.utils.ResponseUtils import get_successful_response

requestStatusByGroupRouter = APIRouter(prefix="/requestStatusByGroup")


def _http_error(exc: HTTPException) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content={"error": exc_detail(exc)})


def _assert_seller_can_mutate_status(request: Request, target_group_id: Optional[str]) -> None:
    if group_auth.is_super_admin_request(request):
        if target_group_id is not None and str(target_group_id).strip():
            validate_object_id(target_group_id, "group_id")
        return
    caller_uid = group_auth.require_authenticated_uid(request)
    raw_selected = getattr(request.state, "groupSelected", None) or request.headers.get("groupselected")
    selected_gid: Optional[str] = None
    if raw_selected is not None and str(raw_selected).strip():
        selected_gid = validate_object_id(raw_selected, "GroupSelected")
        group_doc = GroupRepository.find_by_id(selected_gid)
        is_callcenter = bool(group_doc and group_doc.get("is_callcenter") is True) or (
            CallCenterConnectionRepository.find_one({"callcenter_id": selected_gid}) is not None
        )
        if is_callcenter:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="El call center no puede marcar agotado o no manejo para la tienda. Usa el estado del call center.",
            )
    if not target_group_id or not str(target_group_id).strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="group_id es requerido.",
        )
    target_gid = validate_object_id(target_group_id, "group_id")
    if selected_gid and selected_gid != target_gid:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="No puedes modificar el estado de otra tienda.",
        )
    group_auth.assert_group_membership(caller_uid, target_gid)


@requestStatusByGroupRouter.post("", response_model=RequestStatusByGroup)
@requestStatusByGroupRouter.post("/", include_in_schema=False)
def insert(request: Request, payload: RequestStatusByGroup = Body(None)):
    try:
        _assert_seller_can_mutate_status(request, getattr(payload, "group_id", None))
        response = RequestStatusByGroupService.insert(payload)
        return JSONResponse(status_code=status.HTTP_200_OK, content=response.toJson())
    except HTTPException as exc:
        return _http_error(exc)


@requestStatusByGroupRouter.get("/", response_model=RequestStatusByGroup)
@requestStatusByGroupRouter.get("", include_in_schema=False)
def find_by_group_and_request_id(
    request: Request,
    group_id: Optional[str] = Query(None, title="group_id"),
    request_id: Optional[str] = Query(None, title="request_id"),
):
    try:
        if not group_auth.is_super_admin_request(request):
            group_auth.require_authenticated_uid(request)
        clean_gid = group_auth.validate_oid(group_id, "group_id") if group_id and str(group_id).strip() else None
        clean_rid = group_auth.validate_oid(request_id, "request_id") if request_id and str(request_id).strip() else None
        if not group_auth.is_super_admin_request(request):
            if clean_gid:
                group_auth.assert_read_group_access(request, clean_gid)
            elif clean_rid:
                part_request = PartRequestRepository.find_one_by_id(clean_rid)
                if not part_request:
                    raise HTTPException(
                        status_code=status.HTTP_404_NOT_FOUND,
                        detail="Solicitud no encontrada.",
                    )
                group_auth.assert_read_any_group_access(
                    request,
                    [
                        part_request.get("creatorGroup"),
                        part_request.get("commissioner_group"),
                    ],
                    detail="No tienes acceso a esta solicitud.",
                )
            else:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Debes indicar una tienda o solicitud autorizada.",
                )
        response = RequestStatusByGroupService.find_by_group_and_request_id(
            clean_gid if clean_gid is not None else group_id,
            clean_rid if clean_rid is not None else request_id,
        )

        if response:
            response = response.toJson()

        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(jsonable_encoder(response)))
    except HTTPException as exc:
        return _http_error(exc)


@requestStatusByGroupRouter.put("/{id}", response_model=RequestStatusByGroup)
def update(request: Request, id: str, payload: RequestStatusByGroup = Body(None)):
    try:
        status_id = validate_object_id(id, "id")
        existing = RequestStatusByGroupRepository.find_by_id(status_id)
        if existing is None:
            selected_group = getattr(request.state, "groupSelected", None) or request.headers.get("groupselected")
            _assert_seller_can_mutate_status(request, getattr(payload, "group_id", None) or selected_group)
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Estado no encontrado.")
        _assert_seller_can_mutate_status(request, existing.group_id)
        payload_gid = getattr(payload, "group_id", None)
        if payload_gid is not None and str(payload_gid).strip():
            cleaned_payload_gid = validate_object_id(payload_gid, "group_id")
            if cleaned_payload_gid != str(existing.group_id).strip():
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="No puedes reasignar el estado a otra tienda.",
                )
        response = RequestStatusByGroupService.update(status_id, payload)

        if response:
            response = response.toJson()

        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(jsonable_encoder(response)))
    except HTTPException as exc:
        return _http_error(exc)


@requestStatusByGroupRouter.delete("/{id}", response_model=bool)
def delete(request: Request, id: str):
    try:
        status_id = validate_object_id(id, "id")
        existing = RequestStatusByGroupRepository.find_by_id(status_id)
        if existing is None:
            # Still block unauthenticated and callcenter callers even if id does not exist.
            selected_group = getattr(request.state, "groupSelected", None) or request.headers.get("groupselected")
            _assert_seller_can_mutate_status(request, selected_group)
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Estado no encontrado.")
        _assert_seller_can_mutate_status(request, existing.group_id)
        response = RequestStatusByGroupService.delete(status_id)

        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(jsonable_encoder(response)))
    except HTTPException as exc:
        return _http_error(exc)
