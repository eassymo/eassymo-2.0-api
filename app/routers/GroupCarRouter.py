from fastapi import APIRouter, Depends, Request, status, Query, Body
from pydantic import BaseModel
from app.schemas.GroupVehicle import GroupVehicle
from app.authz import grant_keys
from app.services import GroupCarService, authz
from fastapi.responses import JSONResponse
from app.utils.ResponseUtils import get_successful_response, get_unsuccessful_response, error_json_response
from fastapi.encoders import jsonable_encoder
from typing import Optional
from app.utils import TypeUtilities as typeUtilities


groupCarRouter = APIRouter(prefix="/groupVehicle")


@groupCarRouter.post("", tags=["GroupVehicle"])
@groupCarRouter.post("/", include_in_schema=False)
def insert(
    payload: GroupVehicle = Body(description="")
):
    try:
        response = GroupCarService.insert(payload)
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(jsonable_encoder(response)))
    except Exception as e:
        return error_json_response(e)


@groupCarRouter.get("", tags=["GroupVehicle"])
@groupCarRouter.get("/", include_in_schema=False)
def find(
    group_id: Optional[str] = Query(None, title="user_id",
                                    description="user that will be added to the group references")
):
    try:
        response = typeUtilities.parse_json(
            GroupCarService.find_by_group(group_id))
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(jsonable_encoder(response)))
    except Exception as e:
        return error_json_response(e)


@groupCarRouter.get("/{id}", tags=["GroupVehicle"])
def find_by_id(
    id: str
):
    try:
        response = typeUtilities.parse_json(
            GroupCarService.find_by_id(id)
        )
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(jsonable_encoder(response)))
    except Exception as e:
        return error_json_response(e)
    

@groupCarRouter.put("/{id}", tags=["GroupVehicle"])
def update(
    id: str,
    payload: GroupVehicle = Body(description="")
):
    try:
        response = typeUtilities.parse_json(
            GroupCarService.edit(id, payload)
        )
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(jsonable_encoder(response)))
    except Exception as e:
        return error_json_response(e)



@groupCarRouter.delete("/{id}", tags=["GroupVehicle"])
def delete(id: str):
    try:
        response = GroupCarService.remove(id)
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(jsonable_encoder(response)))
    except Exception as e:
        return error_json_response(e)


class GroupVehiclePatch(BaseModel):
    licensePlate: Optional[str] = None
    vin: Optional[str] = None
    serviceOrder: Optional[str] = None
    note: Optional[str] = None
    subModel: Optional[str] = None
    engine: Optional[str] = None
    maker: Optional[str] = None
    model: Optional[str] = None
    year: Optional[str] = None


@groupCarRouter.patch("/{id}", tags=["GroupVehicle"])
def patch_vehicle(
    id: str,
    request: Request,
    payload: GroupVehiclePatch = Body(description=""),
    group_id: str = Depends(authz.require_any_grant(grant_keys.REQUESTS_CREATE, grant_keys.STORE_MANAGE_VEHICLES)),
):
    uid = authz.caller_uid(request)
    can_change_identity = grant_keys.STORE_MANAGE_VEHICLES in authz.effective_grants(uid, group_id, request)
    response = GroupCarService.patch(
        group_id, id, payload.dict(exclude_unset=True), uid, can_change_identity)
    return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(
        jsonable_encoder(typeUtilities.parse_json(response))))
