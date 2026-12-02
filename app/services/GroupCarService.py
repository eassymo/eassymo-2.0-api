from datetime import datetime, timezone
from typing import List

from app.repositories import GroupCarRepository
from app.schemas.GroupVehicle import GroupVehicle
from pymongo.errors import DuplicateKeyError, PyMongoError
from fastapi import HTTPException
from app.repositories import PartRequestRepository
from app.repositories import GarageRequestsRepository
from app.repositories import GroupCarEventsRepository
from app.services import group_car_keys
from bson import ObjectId


def insert(group_vehicle: GroupVehicle):
    try:
        vehicle = group_vehicle.toJson()
        vehicle.pop('_id')
        is_repeated: bool = False
        if group_vehicle.licensePlate is not None and len(group_vehicle.licensePlate) > 0:
            is_repeated = _check_if_license_plate_is_unique(
                group_vehicle.licensePlate)

        if not is_repeated:
            inserted_id = GroupCarRepository.insert(vehicle).inserted_id
            return str(inserted_id)
        else:
            raise HTTPException(
                status_code=500, detail=f'License plate is repeated')
    except PyMongoError as err:
        raise HTTPException(
            status_code=500, detail=f'Error while inserting group vehicle {err}')


def _check_if_license_plate_is_unique(license_plate: str):
    return len(list(GroupCarRepository.find({"licensePlate": license_plate}))) > 0


def _latest_request_time(part_requests: list):
    """Newest creation time among the vehicle's part requests (None when it has none)."""
    times = [r.get("createdAt") for r in part_requests if isinstance(r.get("createdAt"), datetime)]
    if not times:
        times = [r["_id"].generation_time for r in part_requests if isinstance(r.get("_id"), ObjectId)]
    return max(times) if times else None


def find_by_group(group_id: str):
    try:
        vehicle_list = []
        vehicle_list_data = list(GroupCarRepository.find_by_group(group_id))
        for vehicle in vehicle_list_data:
            vehicle_item = GroupVehicle(**vehicle)
            part_requests = list(PartRequestRepository.find(
                {"vehicleId": vehicle_item.id}, None))
            vehicle_item.numberOfRequests = len(part_requests)
            if len(part_requests) > 0:
                vehicle_item.parent_request_id = part_requests[0]["parent_request_uid"]
            vehicle_item.lastRequestAt = _latest_request_time(part_requests)
            vehicle_list.append(vehicle_item.toJson())

        return vehicle_list
    except PyMongoError as err:
        raise HTTPException(
            status_code=500, detail=f'Error while finding group cars{err}')


def find_by_id(id: str):
    try:
        found_vehicle = GroupCarRepository.find_by_id(id)
        vehicle = GroupVehicle(**found_vehicle)
        part_requests = list(PartRequestRepository.find(
            {"vehicleId": vehicle.id}, None))
        vehicle.numberOfRequests = len(part_requests)
        if len(part_requests) > 0:
            vehicle.parent_request_id = part_requests[0]["parent_request_uid"]
        return vehicle.toJson()
    except PyMongoError as err:
        raise HTTPException(
            status_code=500, detail=f'Error while finding group vehicle by id {err}')


def find_by_ids(ids: List[str]) -> List[dict]:
    """Full GroupVehicle payloads for each valid id, in the same order as `ids` (skips missing/invalid)."""
    if not ids:
        return []
    docs = GroupCarRepository.find_by_ids(ids)
   
    result: List[dict] = []
    for doc in docs:
        vehicle = GroupVehicle(**doc)
        result.append(vehicle.toJson())
    return result

def edit(id: str, payload: GroupVehicle):
    try:
        vehicle_id = ObjectId(id)

        json_payload = payload.toJson()
        json_payload.pop("_id")

        GroupCarRepository.edit(vehicle_id, json_payload).modified_count

        found_vehicle_data = GroupCarRepository.find_by_id(id)

        vehicle = GroupVehicle(**found_vehicle_data)

        return vehicle.toJson()

    except PyMongoError as err:
        raise HTTPException(
            status_code=500, detail=f'Error while editing group vehicle {err}')


def remove(id: str):
    try:
        car_id = ObjectId(id)
        deleted_count = GroupCarRepository.soft_remove(car_id).modified_count
        return {"deleted_count": deleted_count}
    except PyMongoError as err:
        raise HTTPException(
            status_code=500, detail=f'Error while deleting the group car {err}')



NOTE_MAX = 500
EDITABLE_FIELDS = frozenset(
    {"licensePlate", "vin", "serviceOrder", "note", "subModel", "engine", "maker", "model", "year"})
_IDENTITY_FIELDS = ("maker", "model", "year")
_FILL_FIELDS = ("subModel", "engine")
_PLACEHOLDERS = frozenset({"", "sin versión", "sin version"})
_SNAPSHOT_FIELDS = ("vin", "subModel", "engine")


def _clean(value):
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _is_placeholder(value) -> bool:
    return value is None or str(value).strip().lower() in _PLACEHOLDERS


def _car_label(car: dict) -> str:
    return " ".join(str(car.get(k)) for k in ("maker", "model", "year") if car.get(k))


def _unprocessable(code: str) -> HTTPException:
    return HTTPException(status_code=422, detail={"code": code})


def patch(group_id: str, vehicle_id: str, changes: dict, by: str, can_change_identity: bool) -> dict:
    """Partial edit of a garage car with the identity lock and snapshot sync (spec 6.2)."""
    car = GroupCarRepository.find_in_group(group_id, vehicle_id)
    if car is None:
        raise HTTPException(status_code=404, detail="Vehicle not found")
    unknown = set(changes) - EDITABLE_FIELDS
    if unknown:
        raise _unprocessable("field_not_editable")

    for field in _IDENTITY_FIELDS:
        if field in changes and _clean(changes[field]) is None:
            raise _unprocessable("identity_required")

    updates: dict = {}
    events: dict = {}
    for field, raw in changes.items():
        value = _clean(raw)
        if field == "note":
            if value is not None and len(value) > NOTE_MAX:
                raise _unprocessable("note_too_long")
            if value != _clean(car.get(field)):
                updates[field] = value
                events[field] = "changed"
            continue
        if field == "vin":
            value = group_car_keys.validate_vin(value) if value else None
            updates["vinKey"] = value
        elif field == "licensePlate":
            key = group_car_keys.validate_plate(value) if value else None
            if key:
                owner = GroupCarRepository.find_by_plate_key(group_id, key, exclude_id=str(car["_id"]))
                if owner is not None:
                    raise HTTPException(status_code=409, detail={
                        "code": "plate_taken", "vehicleId": str(owner["_id"]), "label": _car_label(owner)})
            updates["plateKey"] = key
        current = _clean(car.get(field))
        if value == current:
            updates.pop("vinKey" if field == "vin" else "plateKey", None)
            continue
        updates[field] = value
        events[field] = {"from": car.get(field), "to": value}

    _check_identity(car, updates, can_change_identity)
    if not events:
        return GroupVehicle(**car).toJson()

    updates["updatedAt"] = datetime.now(timezone.utc)
    updates["updatedBy"] = by
    try:
        GroupCarRepository.edit(car["_id"], updates)
    except DuplicateKeyError:
        owner = GroupCarRepository.find_by_plate_key(group_id, updates.get("plateKey"), exclude_id=str(car["_id"]))
        raise HTTPException(status_code=409, detail={
            "code": "plate_taken",
            "vehicleId": str(owner["_id"]) if owner else None,
            "label": _car_label(owner) if owner else ""})
    GroupCarEventsRepository.record(str(car["_id"]), group_id, by, "edited", events)
    # Clearing the VIN is not synced: requests keep the last VIN they showed sellers.
    snapshot = {f"vehicleInformation.{f}": updates[f] for f in _SNAPSHOT_FIELDS
                if updates.get(f) is not None or (f != "vin" and f in updates)}
    if snapshot:
        GarageRequestsRepository.sync_vehicle_snapshot(str(car["_id"]), snapshot)
    return GroupVehicle(**{**car, **updates}).toJson()


def _check_identity(car: dict, updates: dict, can_change_identity: bool) -> None:
    """Make/model/year, and a filled version/engine, change only with the grant and no requests."""
    locked_fields = [f for f in _IDENTITY_FIELDS if f in updates]
    locked_fields += [f for f in _FILL_FIELDS if f in updates and not _is_placeholder(car.get(f))]
    if not locked_fields:
        return
    if GarageRequestsRepository.count_for_vehicle(str(car["_id"])) > 0:
        raise HTTPException(status_code=409, detail={"code": "identity_locked"})
    if not can_change_identity:
        raise HTTPException(status_code=403, detail="Missing grant: store.manage_vehicles")
