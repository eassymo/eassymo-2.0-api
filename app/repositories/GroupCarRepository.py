from typing import List, Optional

from app.config import database
from bson import ObjectId
from bson.errors import InvalidId
from pymongo import DESCENDING


def insert(groupCar):
    return database.db["GroupCars"].insert_one(groupCar)


def find(filters):
    return database.db["GroupCars"].find(filters)


def find_by_group(group_id: str):
    return database.db["GroupCars"].find({"group": group_id, "active": True}).sort("_id", DESCENDING)


def find_by_id(id: str):
    car_id = ObjectId(id)
    return database.db["GroupCars"].find_one({"_id": car_id})


def find_by_ids(ids: List[str]):
    object_ids = []
    for raw in ids:
        if not raw or not str(raw).strip():
            continue
        try:
            object_ids.append(ObjectId(str(raw).strip()))
        except InvalidId:
            continue
    if not object_ids:
        return []
    return list(database.db["GroupCars"].find({"_id": {"$in": object_ids}}))


def edit(id: ObjectId, payload):
    return database.db["GroupCars"].update_one({"_id": id}, {"$set": {**payload}})


def _object_id(raw: str) -> Optional[ObjectId]:
    try:
        return ObjectId(str(raw))
    except (InvalidId, TypeError):
        return None


def find_in_group(group_id: str, vehicle_id: str) -> Optional[dict]:
    """The car with this id inside this shop, hidden ones included; None for another shop's car."""
    car_id = _object_id(vehicle_id)
    if car_id is None:
        return None
    return database.db["GroupCars"].find_one({"_id": car_id, "group": group_id})


def find_by_plate_key(group_id: str, key: str, exclude_id: Optional[str] = None) -> Optional[dict]:
    """A car of this shop (visible or hidden) that already uses this plate key."""
    if not key:
        return None
    query = {"group": group_id, "plateKey": key}
    if exclude_id:
        excluded = _object_id(exclude_id)
        if excluded is not None:
            query["_id"] = {"$ne": excluded}
    return database.db["GroupCars"].find_one(query)


def find_many_in_group(group_id: str, vehicle_ids: List[str]) -> List[dict]:
    """Cars of this shop among the ids (hidden included), in one query; other shops' ids are ignored."""
    object_ids = [oid for oid in (_object_id(raw) for raw in vehicle_ids) if oid is not None]
    if not object_ids:
        return []
    return list(database.db["GroupCars"].find({"_id": {"$in": object_ids}, "group": group_id}))


def hide_many(object_ids: List[ObjectId], by: str, at) -> int:
    """Hide visible cars in one write; the active filter keeps a concurrent hide from being counted twice."""
    result = database.db["GroupCars"].update_many(
        {"_id": {"$in": object_ids}, "active": {"$ne": False}},
        {"$set": {"active": False, "hiddenAt": at, "hiddenBy": by, "updatedAt": at, "updatedBy": by}})
    return result.modified_count


def restore(id: ObjectId, by: str, at) -> int:
    result = database.db["GroupCars"].update_one(
        {"_id": id, "active": False},
        {"$set": {"active": True, "hiddenAt": None, "hiddenBy": None, "updatedAt": at, "updatedBy": by}})
    return result.modified_count


PHOTO_LIMIT = 30

_VISIBLE_PHOTO_COUNT = {"$size": {"$filter": {
    "input": {"$ifNull": ["$photos", []]},
    "cond": {"$eq": [{"$ifNull": ["$$this.removedAt", None]}, None]}}}}


def push_photo(car_id: ObjectId, group_id: str, photo: dict, by: str, at) -> int:
    """Append one photo with a single $push; the visible-photo limit is part of the filter, so two quick adds cannot pass 30."""
    result = database.db["GroupCars"].update_one(
        {"_id": car_id, "group": group_id, "$expr": {"$lt": [_VISIBLE_PHOTO_COUNT, PHOTO_LIMIT]}},
        {"$push": {"photos": photo}, "$set": {"updatedAt": at, "updatedBy": by}})
    return result.modified_count


def set_photo_fields(car_id: ObjectId, group_id: str, photo_id: str, fields: dict, only_visible: Optional[bool],
                     by: str, at) -> int:
    """Set fields on one photo (arrayFilters); only_visible True/False restricts to visible/removed photos."""
    match = {"id": photo_id}
    if only_visible is True:
        match["removedAt"] = None
    elif only_visible is False:
        match["removedAt"] = {"$ne": None}
    result = database.db["GroupCars"].update_one(
        {"_id": car_id, "group": group_id, "photos": {"$elemMatch": match}},
        {"$set": {**{f"photos.$[p].{k}": v for k, v in fields.items()}, "updatedAt": at, "updatedBy": by}},
        array_filters=[{f"p.{k}": v for k, v in match.items()}])
    return result.modified_count


_ANY = object()


def set_cover(car_id: ObjectId, group_id: str, cover_photo_id: Optional[str], by: str, at,
              expected=_ANY) -> int:
    """Set coverPhotoId; with `expected` given, only while it still equals it (None matches missing), so automatic
    changes never overwrite a cover someone just picked. A cover that names a photo is only written while that photo
    is still visible, so a concurrent removal can never leave the cover on a deleted photo."""
    query = {"_id": car_id, "group": group_id}
    if cover_photo_id is not None:
        query["photos"] = {"$elemMatch": {"id": cover_photo_id, "removedAt": None}}
    if expected is not _ANY:
        query["coverPhotoId"] = expected
    result = database.db["GroupCars"].update_one(
        query,
        {"$set": {"coverPhotoId": cover_photo_id, "updatedAt": at, "updatedBy": by}})
    return result.modified_count


_GARAGE_FIELDS = ("group", "active", "maker", "model", "year", "subModel", "engine", "licensePlate", "vin",
                  "plateKey", "vinKey", "photos", "coverPhotoId", "createdAt")


def find_for_garage(group_id: str, include_hidden: bool) -> List[dict]:
    """Every car of the shop for the Garage list, in one query; hidden ones only when `include_hidden`."""
    query = {"group": group_id}
    if not include_hidden:
        query["active"] = True
    return list(database.db["GroupCars"].find(query, {field: 1 for field in _GARAGE_FIELDS}))


def find_visible_by_plate_key(group_id: str, key: str, exclude_id: str) -> Optional[dict]:
    """Another visible car of this shop that holds this plate key (the one a plate-conflicting car points to)."""
    query = {"group": group_id, "plateKey": key, "active": {"$ne": False}}
    excluded = _object_id(exclude_id)
    if excluded is not None:
        query["_id"] = {"$ne": excluded}
    return database.db["GroupCars"].find_one(query)
