from typing import List, Optional
from bson import ObjectId
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from fastapi import APIRouter, Body, HTTPException, Query, Request, status
from app.config import database
from app.dependencies.group_auth import (
    assert_any_group_membership,
    assert_read_group_access,
    is_super_admin_request,
    require_authenticated_uid,
    validate_oid,
)
from app.schemas.PreloadedFilters import PreloadedFilters
from app.services import PreloadedFiltersService as preloadedFilterService
from app.utils import TypeUtilities
from app.utils.ResponseUtils import get_successful_response

preloadedFiltersRouter = APIRouter(prefix="/preloadedFilters")


@preloadedFiltersRouter.post("", response_description="Inserted preloaded filter", response_model=PreloadedFilters)
@preloadedFiltersRouter.post("/", include_in_schema=False)
def insert(request: Request, payload: PreloadedFilters = Body(None)):
    caller_uid = require_authenticated_uid(request)
    if payload is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Payload inválido.")
    if not is_super_admin_request(request):
        target_gid = validate_oid(payload.group_id, "group_id")
        assert_any_group_membership(
            request,
            [target_gid],
            detail="No tienes permiso para guardar filtros en esta tienda.",
        )
        payload.group_id = target_gid
        payload.user_uid = caller_uid
    response = preloadedFilterService.insert(payload)
    return JSONResponse(status_code=status.HTTP_200_OK, content=response.toJson())


@preloadedFiltersRouter.get("/", response_description="List of preloaded filters", response_model=PreloadedFilters, tags=["Preloaded Filters"])
@preloadedFiltersRouter.get("", include_in_schema=False)
def find_by_user_group_type(
    request: Request,
    user_uid: Optional[str] = Query(None, title="user_uid"),
    group_id: Optional[str] = Query(None, title="group_id"),
    filter_type: Optional[str] = Query(None, title="filter_type")
):
    if not is_super_admin_request(request):
        caller_uid = require_authenticated_uid(request)
        clean_gid = str(group_id).strip() if group_id else ""
        clean_uid = str(user_uid).strip() if user_uid else ""
        if clean_gid:
            group_id = validate_oid(clean_gid, "group_id")
            assert_read_group_access(request, group_id)
        if clean_uid and clean_uid != caller_uid:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="No tienes acceso a los filtros de otro usuario.",
            )
        if not clean_gid and not clean_uid:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Debes indicar una tienda o usuario autorizado.",
            )

    response = preloadedFilterService.find_by_user_group_type(
        user_uid=user_uid,
        group_id=group_id,
        type=filter_type
    )

    if response:
        response = response.toJson()

    return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(jsonable_encoder(response)))


@preloadedFiltersRouter.delete("/{id}", response_model=bool, tags=["Preloaded Filters"])
def delete(request: Request, id: str):
    filter_id = validate_oid(id, "id")
    require_authenticated_uid(request)
    existing = database.db["PreloadedFilters"].find_one({"_id": ObjectId(filter_id)})
    if not existing:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Filtro no encontrado.")
    assert_any_group_membership(
        request,
        [existing.get("group_id")],
        allowed_uids=[existing.get("user_uid")],
        detail="No tienes permiso para eliminar este filtro.",
    )
    response = preloadedFilterService.delete(filter_id)

    return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(jsonable_encoder(response)))
