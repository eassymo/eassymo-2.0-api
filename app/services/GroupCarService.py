from datetime import datetime, timezone
from typing import List

from app.repositories import GroupCarRepository
from app.schemas.GroupVehicle import GroupVehicle
from pymongo.errors import DuplicateKeyError, PyMongoError
from fastapi import HTTPException
from app.repositories import GarageRequestsRepository
from app.repositories import GroupCarEventsRepository
from app.services import group_car_keys
from bson import ObjectId


INSERT_FIELDS = ("year", "maker", "model", "subModel", "engine", "vin", "licensePlate", "serviceOrder")


def insert(group_vehicle: GroupVehicle, group_id: str, by: str):
    """Create a garage car for the selected shop; group and user come from the request, not the payload.

    Only the fields a new car may carry are kept: photos, cover, conflict flag, audit fields and keys are
    set by their own routes and never by the client."""
    body = group_vehicle.toJson()
    vehicle = {field: body.get(field) for field in INSERT_FIELDS}
    note = _clean(body.get("note"))
    if note is not None and len(note) > NOTE_MAX:
        raise _unprocessable("note_too_long")
    vehicle["note"] = note
    try:
        vehicle.update(group=group_id, user=by, active=True,
                       createdAt=datetime.now(timezone.utc), hiddenAt=None, hiddenBy=None)
        # Keys are set when the value is well formed; a loose plate or VIN typed at the counter still saves.
        plate_key = group_car_keys.plate_key(vehicle.get("licensePlate"))
        vehicle["plateKey"] = plate_key
        vehicle["vinKey"] = group_car_keys.vin_key(vehicle.get("vin"))
        if plate_key:
            owner = GroupCarRepository.find_by_plate_key(group_id, plate_key)
            if owner is not None:
                raise _plate_taken(owner)
        try:
            inserted_id = str(GroupCarRepository.insert(vehicle).inserted_id)
        except DuplicateKeyError:
            if not plate_key:
                raise
            raise _plate_taken(GroupCarRepository.find_by_plate_key(group_id, plate_key))
        GroupCarEventsRepository.record(inserted_id, group_id, by, "created", {})
        return inserted_id
    except PyMongoError as err:
        raise HTTPException(
            status_code=500, detail=f'Error while inserting group vehicle {err}')


def lenient_keys(group_id: str, license_plate, vin, exclude_id=None) -> dict:
    """plateKey/vinKey/plateConflict for writers that must never reject a duplicate plate (mostrador, admin).

    When another car of the shop already holds the plate key the car gets plateKey None and plateConflict True,
    the same rule as the backfill."""
    plate = group_car_keys.plate_key(license_plate)
    conflict = False
    if plate and GroupCarRepository.find_by_plate_key(group_id, plate, exclude_id=exclude_id) is not None:
        plate, conflict = None, True
    return {"plateKey": plate, "vinKey": group_car_keys.vin_key(vin), "plateConflict": conflict}


def insert_lenient(group_id: str, vehicle: dict):
    """Insert a car record with keys; a duplicate plate (found or raced on the unique index) saves it as a conflict."""
    keys = lenient_keys(group_id, vehicle.get("licensePlate"), vehicle.get("vin"))
    doc = {**vehicle, "plateKey": keys["plateKey"], "vinKey": keys["vinKey"]}
    if keys["plateConflict"]:
        doc["plateConflict"] = True
    try:
        return GroupCarRepository.insert(dict(doc))
    except DuplicateKeyError:
        if not doc.get("plateKey"):
            raise
        return GroupCarRepository.insert({**doc, "plateKey": None, "plateConflict": True})


def find_readable(group_id: str, vehicle_id: str):
    """The shop's own car in full; another shop's car only as the marketplace snapshot, and only when this shop
    takes part in a live request for it (subscribed seller, commissioner or offer poster). Otherwise 404."""
    try:
        own = GroupCarRepository.find_in_group(group_id, vehicle_id)
        if own is not None:
            vehicle = GroupVehicle(**own)
            return _with_request_stats(vehicle, GarageRequestsRepository.stats_by_vehicle([vehicle.id]).get(vehicle.id))
        car = GroupCarRepository.find_any(vehicle_id)
        if car is None or not GarageRequestsRepository.shop_participates(str(car["_id"]), group_id):
            raise HTTPException(status_code=404, detail="Vehicle not found")
    except PyMongoError as err:
        raise HTTPException(
            status_code=500, detail=f'Error while finding group vehicle by id {err}')
    from app.services.PartRequestService import MARKETPLACE_VEHICLE_FIELDS
    return {**{k: car[k] for k in MARKETPLACE_VEHICLE_FIELDS if k in car}, "_id": str(car["_id"])}


def _latest_request_time(stats: dict):
    """Newest creation time among the vehicle's part requests (None when it has none)."""
    if not stats:
        return None
    created = stats.get("lastCreatedAt")
    if isinstance(created, datetime):
        return created
    last_id = stats.get("lastId")
    return last_id.generation_time if isinstance(last_id, ObjectId) else None


def _with_request_stats(vehicle: GroupVehicle, stats: dict) -> dict:
    vehicle.numberOfRequests = stats["count"] if stats else 0
    if stats:
        vehicle.parent_request_id = stats.get("parentRequestUid")
    vehicle.lastRequestAt = _latest_request_time(stats)
    return vehicle.toJson()


def find_by_group(group_id: str):
    try:
        vehicles = [GroupVehicle(**doc) for doc in GroupCarRepository.find_by_group(group_id)]
        stats = GarageRequestsRepository.stats_by_vehicle([v.id for v in vehicles])
        return [_with_request_stats(v, stats.get(v.id)) for v in vehicles]
    except PyMongoError as err:
        raise HTTPException(
            status_code=500, detail=f'Error while finding group cars{err}')


def find_by_id(group_id: str, id: str):
    try:
        found_vehicle = GroupCarRepository.find_in_group(group_id, id)
        if found_vehicle is None:
            raise HTTPException(status_code=404, detail="Vehicle not found")
        vehicle = GroupVehicle(**found_vehicle)
        stats = GarageRequestsRepository.stats_by_vehicle([vehicle.id])
        return _with_request_stats(vehicle, stats.get(vehicle.id))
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

HIDE_MANY_MAX = 50


def _hide_visible(group_id: str, cars: List[dict], by: str) -> dict:
    """One write for the visible cars; events only when the write really changed something."""
    visible = [c for c in cars if c.get("active") is not False]
    if not visible:
        return {"hidden": 0}
    hidden = GroupCarRepository.hide_many([c["_id"] for c in visible], by, datetime.now(timezone.utc))
    if hidden:
        for car in visible:
            GroupCarEventsRepository.record(str(car["_id"]), group_id, by, "hidden", {})
    return {"hidden": hidden}


def hide(group_id: str, vehicle_ids: List[str], by: str) -> dict:
    """Hide the shop's own visible cars; requests, offers and orders are never touched (spec 6.2)."""
    if not 1 <= len(vehicle_ids) <= HIDE_MANY_MAX:
        raise _unprocessable("hide_limit")
    try:
        return _hide_visible(group_id, GroupCarRepository.find_many_in_group(group_id, vehicle_ids), by)
    except PyMongoError as err:
        raise HTTPException(
            status_code=500, detail=f'Error while hiding group cars {err}')


def hide_one(group_id: str, vehicle_id: str, by: str) -> dict:
    """Hide one car with a single scoped read; another shop's car answers 404, a hidden one is a no-op."""
    try:
        car = GroupCarRepository.find_in_group(group_id, vehicle_id)
        if car is None:
            raise HTTPException(status_code=404, detail="Vehicle not found")
        return _hide_visible(group_id, [car], by)
    except PyMongoError as err:
        raise HTTPException(
            status_code=500, detail=f'Error while hiding group cars {err}')


def restore(group_id: str, vehicle_id: str, by: str) -> dict:
    """Bring a hidden car back; a car that is not hidden is left alone and records nothing."""
    car = GroupCarRepository.find_in_group(group_id, vehicle_id)
    if car is None:
        raise HTTPException(status_code=404, detail="Vehicle not found")
    try:
        if car.get("active") is not False:
            return GroupVehicle(**car).toJson()
        now = datetime.now(timezone.utc)
        if GroupCarRepository.restore(car["_id"], by, now):
            GroupCarEventsRepository.record(str(car["_id"]), group_id, by, "restored", {})
        return GroupVehicle(**{**car, "active": True, "hiddenAt": None, "hiddenBy": None}).toJson()
    except PyMongoError as err:
        raise HTTPException(
            status_code=500, detail=f'Error while restoring the group car {err}')


NOTE_MAX = 500
EDITABLE_FIELDS = frozenset(
    {"licensePlate", "vin", "serviceOrder", "note", "subModel", "engine", "maker", "model", "year"})
_IDENTITY_FIELDS = ("maker", "model", "year")
_FILL_FIELDS = ("subModel", "engine")
_PLACEHOLDERS = frozenset({"", "sin versión", "sin version", "indistinto"})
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


def _plate_taken(owner) -> HTTPException:
    return HTTPException(status_code=409, detail={
        "code": "plate_taken",
        "vehicleId": str(owner["_id"]) if owner else None,
        "label": _car_label(owner) if owner else ""})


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
        current = _clean(car.get(field))
        if value == current:
            continue  # unchanged values are never re-validated: stored loose plates/VINs stay editable around
        if field == "vin":
            value = group_car_keys.validate_vin(value) if value else None
            if value == current:
                continue  # same VIN written in another case or format
            updates["vinKey"] = value
        elif field == "licensePlate":
            key = group_car_keys.validate_plate(value) if value else None
            if key:
                owner = GroupCarRepository.find_by_plate_key(group_id, key, exclude_id=str(car["_id"]))
                if owner is not None:
                    raise HTTPException(status_code=409, detail={
                        "code": "plate_taken", "vehicleId": str(owner["_id"]), "label": _car_label(owner)})
            updates["plateKey"] = key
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
