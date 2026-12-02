from fastapi import APIRouter, Depends, HTTPException, Request, status, Query, Body
from pydantic import BaseModel
from app.schemas.GroupVehicle import GroupVehicle
from app.authz import grant_keys
from app.services import GroupCarService, GroupCarPhotoService, GarageService, authz
from fastapi.responses import JSONResponse
from app.utils.ResponseUtils import get_successful_response
from fastapi.encoders import jsonable_encoder
from typing import List, Optional
from app.utils import TypeUtilities as typeUtilities


groupCarRouter = APIRouter(prefix="/groupVehicle")

# Sellers (mostrador, recycle, offer screens) keep creating and reading cars as before the Garage.
_CREATE_GRANTS = (grant_keys.REQUESTS_CREATE, grant_keys.STORE_MANAGE_VEHICLES,
                  grant_keys.POS_CREATE, grant_keys.OFFERS_CREATE)
_READ_GRANTS = (grant_keys.REQUESTS_VIEW, *_CREATE_GRANTS)


@groupCarRouter.post("", tags=["GroupVehicle"])
@groupCarRouter.post("/", include_in_schema=False)
def insert(
    request: Request,
    payload: GroupVehicle = Body(description=""),
    group_id: str = Depends(authz.require_any_grant(*_CREATE_GRANTS)),
):
    response = GroupCarService.insert(payload, group_id, authz.caller_uid(request))
    return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(jsonable_encoder(response)))


@groupCarRouter.get("", tags=["GroupVehicle"])
@groupCarRouter.get("/", include_in_schema=False)
def find(
    group_id: Optional[str] = Query(None, title="group_id",
                                    description="Must be the selected shop; kept for existing clients"),
    selected: str = Depends(authz.require_any_grant(*_READ_GRANTS)),
):
    if group_id and group_id != selected:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="group_id is not the selected shop")
    response = typeUtilities.parse_json(GroupCarService.find_by_group(selected))
    return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(jsonable_encoder(response)))


class HideManyBody(BaseModel):
    ids: List[str] = []


def _ok(response):
    return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(jsonable_encoder(response)))


# Declared before every /{id} route so "hide" is never read as a car id.
@groupCarRouter.post("/hide", tags=["GroupVehicle"])
def hide_many(
    request: Request,
    payload: HideManyBody = Body(description=""),
    group_id: str = Depends(authz.require_grant(grant_keys.STORE_MANAGE_VEHICLES)),
):
    return _ok(GroupCarService.hide(group_id, payload.ids, authz.caller_uid(request)))


@groupCarRouter.get("/garage", tags=["GroupVehicle"])
def garage_list(
    q: Optional[str] = Query(None, description="Plate, VIN or model words; also finds hidden cars"),
    cursor: Optional[str] = Query(None),
    group_id: str = Depends(authz.require_grant(grant_keys.REQUESTS_VIEW)),
):
    return _ok(GarageService.list(group_id, q, cursor))


@groupCarRouter.get("/{id}/detail", tags=["GroupVehicle"])
def garage_detail(
    id: str,
    group_id: str = Depends(authz.require_grant(grant_keys.REQUESTS_VIEW)),
):
    return _ok(GarageService.detail(group_id, id))


@groupCarRouter.get("/{id}/history", tags=["GroupVehicle"])
def garage_history(
    id: str,
    cursor: Optional[str] = Query(None),
    group_id: str = Depends(authz.require_grant(grant_keys.REQUESTS_VIEW)),
):
    return _ok(GarageService.history(group_id, id, cursor))


@groupCarRouter.get("/{id}", tags=["GroupVehicle"])
def find_by_id(
    id: str,
    group_id: str = Depends(authz.require_any_grant(*_READ_GRANTS)),
):
    """The shop's own car in full; a buyer's car only as the marketplace snapshot, to shops that sell on it."""
    response = typeUtilities.parse_json(GroupCarService.find_readable(group_id, id))
    return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(jsonable_encoder(response)))


@groupCarRouter.put("/{id}", tags=["GroupVehicle"])
def update(
    id: str,
    request: Request,
    payload: GroupVehicle = Body(description=""),
    group_id: str = Depends(authz.require_any_grant(grant_keys.REQUESTS_CREATE, grant_keys.STORE_MANAGE_VEHICLES)),
):
    """Same body as before; only the editable fields are applied, through the PATCH rules."""
    changes = {k: v for k, v in payload.dict().items() if k in GroupCarService.EDITABLE_FIELDS}
    return _apply_patch(request, group_id, id, changes)


@groupCarRouter.delete("/{id}", tags=["GroupVehicle"])
def delete(
    id: str,
    request: Request,
    group_id: str = Depends(authz.require_grant(grant_keys.STORE_MANAGE_VEHICLES)),
):
    return _ok(GroupCarService.hide_one(group_id, id, authz.caller_uid(request)))


@groupCarRouter.post("/{id}/hide", tags=["GroupVehicle"])
def hide_vehicle(
    id: str,
    request: Request,
    group_id: str = Depends(authz.require_grant(grant_keys.STORE_MANAGE_VEHICLES)),
):
    return _ok(GroupCarService.hide_one(group_id, id, authz.caller_uid(request)))


@groupCarRouter.post("/{id}/restore", tags=["GroupVehicle"])
def restore_vehicle(
    id: str,
    request: Request,
    group_id: str = Depends(authz.require_grant(grant_keys.STORE_MANAGE_VEHICLES)),
):
    response = typeUtilities.parse_json(GroupCarService.restore(group_id, id, authz.caller_uid(request)))
    return _ok(response)


def _apply_patch(request: Request, group_id: str, id: str, changes: dict):
    uid = authz.caller_uid(request)
    can_change_identity = grant_keys.STORE_MANAGE_VEHICLES in authz.effective_grants(uid, group_id, request)
    response = GroupCarService.patch(group_id, id, changes, uid, can_change_identity)
    return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(
        jsonable_encoder(typeUtilities.parse_json(response))))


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
    return _apply_patch(request, group_id, id, payload.dict(exclude_unset=True))


class PhotoBody(BaseModel):
    url: str
    tag: str


class PhotoTagBody(BaseModel):
    tag: str


class CoverBody(BaseModel):
    photoId: str


_EDIT_GRANTS = (grant_keys.REQUESTS_CREATE, grant_keys.STORE_MANAGE_VEHICLES)


@groupCarRouter.post("/{id}/photos", tags=["GroupVehicle"])
def add_photo(
    id: str,
    request: Request,
    payload: PhotoBody = Body(description=""),
    group_id: str = Depends(authz.require_any_grant(*_EDIT_GRANTS)),
):
    uid = authz.caller_uid(request)
    return _ok(GroupCarPhotoService.add(
        group_id, id, payload.url, payload.tag, uid, GroupCarPhotoService.caller_name(uid)))


@groupCarRouter.patch("/{id}/photos/{photo_id}", tags=["GroupVehicle"])
def retag_photo(
    id: str,
    photo_id: str,
    request: Request,
    payload: PhotoTagBody = Body(description=""),
    group_id: str = Depends(authz.require_any_grant(*_EDIT_GRANTS)),
):
    return _ok(GroupCarPhotoService.retag(group_id, id, photo_id, payload.tag, authz.caller_uid(request)))


@groupCarRouter.delete("/{id}/photos/{photo_id}", tags=["GroupVehicle"])
def remove_photo(
    id: str,
    photo_id: str,
    request: Request,
    group_id: str = Depends(authz.require_any_grant(*_EDIT_GRANTS)),
):
    return _ok(GroupCarPhotoService.remove(group_id, id, photo_id, authz.caller_uid(request)))


@groupCarRouter.post("/{id}/photos/{photo_id}/restore", tags=["GroupVehicle"])
def restore_photo(
    id: str,
    photo_id: str,
    request: Request,
    group_id: str = Depends(authz.require_any_grant(*_EDIT_GRANTS)),
):
    return _ok(GroupCarPhotoService.restore_photo(group_id, id, photo_id, authz.caller_uid(request)))


@groupCarRouter.put("/{id}/cover", tags=["GroupVehicle"])
def set_cover(
    id: str,
    request: Request,
    payload: CoverBody = Body(description=""),
    group_id: str = Depends(authz.require_any_grant(*_EDIT_GRANTS)),
):
    return _ok(GroupCarPhotoService.set_cover(group_id, id, payload.photoId, authz.caller_uid(request)))
