"""Photos of a garage car: add, retag, remove (soft), restore and cover (spec 6.1, 6.4, 7)."""
import os
from datetime import datetime, timezone
from typing import List, Optional
from uuid import uuid4

from fastapi import HTTPException
from pymongo.errors import PyMongoError

from app.repositories import GroupCarEventsRepository, GroupCarRepository
from app.repositories import UserRepository as userRepository
from app.schemas.GroupVehicle import GroupVehicle

PHOTO_TAGS = ("frente", "tablero", "vin", "danos", "otra")
MAX_VISIBLE_PHOTOS = GroupCarRepository.PHOTO_LIMIT


def _error(status_code: int, code: str) -> HTTPException:
    return HTTPException(status_code=status_code, detail={"code": code})


def caller_name(uid: str) -> str:
    """Display name of the user, resolved the same way the notification fan-out does."""
    doc = userRepository.find_one({"uid": uid}) if uid else None
    return (doc or {}).get("name") or ""


def _is_visible(photo: dict) -> bool:
    return photo.get("removedAt") is None


def _check_url(url) -> str:
    bucket = os.getenv("AWS_BUCKET_NAME")
    prefix = f"https://{bucket}.s3.amazonaws.com/" if bucket else None
    if not prefix or not isinstance(url, str) or not url.startswith(prefix) or len(url) == len(prefix):
        raise _error(422, "photo_url_invalid")
    return url


def _check_tag(tag) -> str:
    if tag not in PHOTO_TAGS:
        raise _error(422, "photo_tag_invalid")
    return tag


def _find_car(group_id: str, vehicle_id: str) -> dict:
    car = GroupCarRepository.find_in_group(group_id, vehicle_id)
    if car is None:
        raise HTTPException(status_code=404, detail="Vehicle not found")
    return car


def _find_photo(car: dict, photo_id: str) -> dict:
    photo = next((p for p in car.get("photos") or [] if p.get("id") == photo_id), None)
    if photo is None:
        raise HTTPException(status_code=404, detail={"code": "photo_not_found"})
    return photo


def _response(group_id: str, vehicle_id: str) -> dict:
    """The car as the client shows it: removed photos stay in the document but are not sent."""
    car = _find_car(group_id, vehicle_id)
    vehicle = GroupVehicle(**car)
    if vehicle.photos is not None:
        vehicle.photos = [p for p in vehicle.photos if p.removedAt is None]
    return vehicle.toJson()


def _next_cover(photos: List[dict], excluding: str) -> Optional[str]:
    """Newest visible `frente`, else the oldest visible photo."""
    left = [p for p in photos if _is_visible(p) and p.get("id") != excluding]
    if not left:
        return None
    by_time = sorted(left, key=lambda p: p.get("takenAt") or datetime.min)
    fronts = [p for p in by_time if p.get("tag") == "frente"]
    return (fronts[-1] if fronts else by_time[0])["id"]


def _set_cover_and_record(car: dict, group_id: str, by: str, new_cover: Optional[str], expected, now) -> None:
    """Move the cover only while it is still `expected`; records cover_set when it really changed."""
    if GroupCarRepository.set_cover(car["_id"], group_id, new_cover, by, now, expected=expected):
        GroupCarEventsRepository.record(str(car["_id"]), group_id, by, "cover_set",
                                        {"coverPhotoId": {"from": expected, "to": new_cover}})


def _guarded(action):
    try:
        return action()
    except PyMongoError as err:
        raise HTTPException(status_code=500, detail=f"Error while changing the car photos {err}")


def add(group_id: str, vehicle_id: str, url: str, tag: str, by: str, by_name: str) -> dict:
    _check_url(url)
    _check_tag(tag)
    car = _find_car(group_id, vehicle_id)
    now = datetime.now(timezone.utc)
    photo = {"id": uuid4().hex, "url": url, "tag": tag, "takenAt": now, "takenBy": by,
             "takenByName": by_name, "removedAt": None}

    def run():
        if not GroupCarRepository.push_photo(car["_id"], group_id, photo, by, now):
            raise _error(409, "photo_limit")
        GroupCarEventsRepository.record(str(car["_id"]), group_id, by, "photo_added",
                                        {"photoId": {"to": photo["id"]}, "tag": {"to": tag}})
        _set_cover_and_record(car, group_id, by, photo["id"], None, now)  # only when the car has no cover yet
    _guarded(run)
    return _response(group_id, vehicle_id)


def retag(group_id: str, vehicle_id: str, photo_id: str, tag: str, by: str) -> dict:
    _check_tag(tag)
    car = _find_car(group_id, vehicle_id)
    photo = _find_photo(car, photo_id)
    if not _is_visible(photo):
        raise HTTPException(status_code=404, detail={"code": "photo_not_found"})
    if photo.get("tag") != tag:
        now = datetime.now(timezone.utc)

        def run():
            if GroupCarRepository.set_photo_fields(car["_id"], group_id, photo_id, {"tag": tag}, True, by, now):
                GroupCarEventsRepository.record(str(car["_id"]), group_id, by, "photo_retagged", {
                    "photoId": {"to": photo_id}, "tag": {"from": photo.get("tag"), "to": tag}})
        _guarded(run)
    return _response(group_id, vehicle_id)


def remove(group_id: str, vehicle_id: str, photo_id: str, by: str) -> dict:
    """Soft delete: the entry stays with removedAt so Deshacer can bring it back."""
    car = _find_car(group_id, vehicle_id)
    photo = _find_photo(car, photo_id)
    if _is_visible(photo):
        now = datetime.now(timezone.utc)

        def run():
            if not GroupCarRepository.set_photo_fields(
                    car["_id"], group_id, photo_id, {"removedAt": now}, True, by, now):
                return  # removed by someone else a moment ago
            GroupCarEventsRepository.record(str(car["_id"]), group_id, by, "photo_removed",
                                            {"photoId": {"to": photo_id}})
            if car.get("coverPhotoId") == photo_id:
                _set_cover_and_record(car, group_id, by, _next_cover(car.get("photos") or [], photo_id),
                                      photo_id, now)
        _guarded(run)
    return _response(group_id, vehicle_id)


def restore_photo(group_id: str, vehicle_id: str, photo_id: str, by: str) -> dict:
    """Bring a removed photo back; it becomes the cover only when the car has none (undo of the last photo)."""
    car = _find_car(group_id, vehicle_id)
    photo = _find_photo(car, photo_id)
    if not _is_visible(photo):
        now = datetime.now(timezone.utc)

        def run():
            if not GroupCarRepository.set_photo_fields(
                    car["_id"], group_id, photo_id, {"removedAt": None}, False, by, now):
                return
            GroupCarEventsRepository.record(str(car["_id"]), group_id, by, "photo_restored",
                                            {"photoId": {"to": photo_id}})
            if not car.get("coverPhotoId"):
                _set_cover_and_record(car, group_id, by, photo_id, car.get("coverPhotoId"), now)
        _guarded(run)
    return _response(group_id, vehicle_id)


def set_cover(group_id: str, vehicle_id: str, photo_id: str, by: str) -> dict:
    car = _find_car(group_id, vehicle_id)
    photo = _find_photo(car, photo_id)
    if not _is_visible(photo):
        raise HTTPException(status_code=404, detail={"code": "photo_not_found"})
    if car.get("coverPhotoId") != photo_id:
        now = datetime.now(timezone.utc)

        def run():
            if not GroupCarRepository.set_cover(car["_id"], group_id, photo_id, by, now):
                raise HTTPException(status_code=404, detail={"code": "photo_not_found"})  # removed meanwhile
            GroupCarEventsRepository.record(str(car["_id"]), group_id, by, "cover_set", {
                "coverPhotoId": {"from": car.get("coverPhotoId"), "to": photo_id}})
        _guarded(run)
    return _response(group_id, vehicle_id)
