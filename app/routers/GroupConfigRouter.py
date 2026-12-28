from fastapi import APIRouter, Body, HTTPException, Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse

from app.schemas.GroupConfig import (
    ArmadorasConfigUpdate,
    ArmadoraCompatibilityRequest,
    RequestsConfigUpdate,
    SistemasConfigUpdate,
    SistemasCompatibilityRequest,
)
from app.dependencies import group_auth
from app.dependencies.group_auth import (
    assert_group_owner,
    assert_read_group_access,
    is_super_admin_request,
    require_authenticated_uid,
    validate_oid,
)
from app.services import GroupConfigService, authz
from app.services import ArmadoraCompatibilityService
from app.services import SistemasCompatibilityService
from app.utils.ResponseUtils import get_successful_response, error_json_response

groupConfigRouter = APIRouter(prefix="/group-config", tags=["GroupConfig"])


@groupConfigRouter.post("/sistemas-compatibility")
def evaluate_sistemas_compatibility(payload: SistemasCompatibilityRequest = Body(...)):
    try:
        result = SistemasCompatibilityService.evaluate_bulk(
            payload.group_ids,
            [
                {
                    "categoria_id": item.categoria_id,
                    "sub_categoria_id": item.sub_categoria_id,
                }
                for item in payload.part_categories
            ],
        )
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content=get_successful_response(jsonable_encoder(result)),
        )
    except HTTPException:
        raise
    except Exception as e:
        return error_json_response(e)


@groupConfigRouter.post("/armadora-compatibility")
def evaluate_armadora_compatibility(payload: ArmadoraCompatibilityRequest = Body(...)):
    try:
        result = ArmadoraCompatibilityService.evaluate_bulk(
            payload.group_ids,
            payload.vehicle_maker,
        )
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content=get_successful_response(jsonable_encoder(result)),
        )
    except HTTPException:
        raise
    except Exception as e:
        return error_json_response(e)


def _assert_can_edit_group_config(req: Request, group_id: str) -> str:
    gid = validate_oid(group_id, "group_id")
    caller_uid = require_authenticated_uid(req)
    if is_super_admin_request(req):
        return gid
    group_auth.assert_group_membership(caller_uid, gid)
    if not (group_auth.is_group_owner(caller_uid, gid) or authz.can(caller_uid, gid, "store.edit_profile", req)):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="No tienes permiso para modificar la configuración de esta tienda.",
        )
    return gid


@groupConfigRouter.get("/{group_id}")
def get_group_config(group_id: str, req: Request):
    try:
        gid = validate_oid(group_id, "group_id")
        assert_read_group_access(req, gid)
        config = GroupConfigService.get_by_group_id(gid)
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content=get_successful_response(jsonable_encoder(config.toJson())),
        )
    except HTTPException:
        raise
    except Exception as e:
        return error_json_response(e)


@groupConfigRouter.put("/{group_id}/armadoras")
def upsert_armadoras_config(
    group_id: str,
    req: Request,
    payload: ArmadorasConfigUpdate = Body(...),
):
    try:
        gid = _assert_can_edit_group_config(req, group_id)
        config = GroupConfigService.upsert_armadoras(gid, payload)
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content=get_successful_response(jsonable_encoder(config.toJson())),
        )
    except HTTPException:
        raise
    except Exception as e:
        return error_json_response(e)


@groupConfigRouter.put("/{group_id}/sistemas")
def upsert_sistemas_config(
    group_id: str,
    req: Request,
    payload: SistemasConfigUpdate = Body(...),
):
    try:
        gid = _assert_can_edit_group_config(req, group_id)
        config = GroupConfigService.upsert_sistemas(gid, payload)
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content=get_successful_response(jsonable_encoder(config.toJson())),
        )
    except HTTPException:
        raise
    except Exception as e:
        return error_json_response(e)


@groupConfigRouter.put("/{group_id}/requests")
def upsert_requests_config(
    group_id: str,
    req: Request,
    payload: RequestsConfigUpdate = Body(...),
):
    try:
        gid = validate_oid(group_id, "group_id")
        uid = require_authenticated_uid(req)
        assert_group_owner(uid, gid)
        config = GroupConfigService.upsert_requests(gid, payload, uid)
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content=get_successful_response(jsonable_encoder(config.toJson())),
        )
    except HTTPException:
        raise
    except Exception as e:
        return error_json_response(e)
