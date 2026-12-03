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
from app.dependencies.group_auth import assert_group_owner, require_authenticated_uid
from app.services import GroupConfigService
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


@groupConfigRouter.get("/{group_id}")
def get_group_config(group_id: str):
    try:
        config = GroupConfigService.get_by_group_id(group_id)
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
    payload: ArmadorasConfigUpdate = Body(...),
):
    try:
        config = GroupConfigService.upsert_armadoras(group_id, payload)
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
    payload: SistemasConfigUpdate = Body(...),
):
    try:
        config = GroupConfigService.upsert_sistemas(group_id, payload)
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
        uid = require_authenticated_uid(req)
        assert_group_owner(uid, group_id)
        config = GroupConfigService.upsert_requests(group_id, payload, uid)
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content=get_successful_response(jsonable_encoder(config.toJson())),
        )
    except HTTPException:
        raise
    except Exception as e:
        return error_json_response(e)
