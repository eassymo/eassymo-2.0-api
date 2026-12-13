from app.config import database
from typing import List, Dict, Any
from bson import ObjectId
from pymongo.results import UpdateResult
from typing import Optional


def insert(groupData):
    return database.db["groups"].insert_one(groupData)


def find(filters: Dict[str, Any], projection: Optional[Dict[str, Any]] = {}):
    return database.db["groups"].find(filters, projection)


def find_by_id(id: str, projection: Dict[str, Any] = None):
    mongo_id = ObjectId(id)
    return database.db["groups"].find_one({"_id": mongo_id}, projection)


def find_by_user(uid: str):
    return database.db["groups"].find({"users": uid})


def find_by_id_list(ids: List[ObjectId]):
    return database.db["groups"].find({"_id": {"$in": ids}})


def find_many_by_string_ids(
    group_ids: List[str], projection: Optional[Dict[str, Any]] = None
):
    """Bulk fetch by 24-hex string ids; skips invalid ObjectId strings."""
    oids: List[ObjectId] = []
    for gid in group_ids:
        try:
            oids.append(ObjectId(str(gid).strip()))
        except Exception:
            continue
    if not oids:
        return database.db["groups"].find({"_id": {"$in": []}})
    return database.db["groups"].find({"_id": {"$in": oids}}, projection or {})


def find_names_by_ids(group_ids: List[str]) -> Dict[str, str]:
    """{group id: name} for the given ids in one query."""
    return {
        str(doc["_id"]): doc.get("name") or ""
        for doc in find_many_by_string_ids(group_ids, {"name": 1})
    }


def find_within_radius(group_ids: List[str], center_location: Dict[str, Any], radius_meters: int = 500):
    """Find groups within a specific radius of a center location"""
    object_ids = [ObjectId(group_id) for group_id in group_ids]
    
    return database.db["groups"].find({
        "_id": {"$in": object_ids},
        "location": {
            "$near": {
                "$geometry": center_location,
                "$maxDistance": radius_meters
            }
        }
    })


def distinct_by_id():
    group_ids = list(database.db["groups"].distinct("_id"))

    return database.db["groups"].aggregate([
        {"$match": {"_id": {"$in": group_ids}}},
        {"$project": {"_id": {"$toString": "$_id"}, "name": 1}}
    ])


def find_users_by_group_id(group_id: str):
    group_id = ObjectId(group_id)
    return database.db["groups"].find_one({"_id": group_id}, {"users": 1})


def edit_group(group_id: str, payload: Dict[str, Any]) -> UpdateResult:
    group_id = ObjectId(group_id)
    return database.db["groups"].find_one_and_update(
        {"_id": group_id}, 
        {"$set": {**payload}},
        return_document=True
    )

def geo_near(near: Dict[str, Any], query: Dict[str, Any], limit: int) -> List[Dict[str, Any]]:
    """Groups matching `query` that have a location, nearest to `near` first, with `distance_meters`."""
    return list(database.db["groups"].aggregate([
        {"$geoNear": {
            "near": near,
            "distanceField": "distance_meters",
            "spherical": True,
            "key": "location",
            "query": query,
        }},
        {"$limit": limit},
    ]))


def ids_by_name_pattern(pattern: str, limit: int = 500) -> List[str]:
    """String ids of the groups whose name matches `pattern` (a ready regex), case-insensitive."""
    cursor = database.db["groups"].find({"name": {"$regex": pattern, "$options": "i"}}, {"_id": 1}).limit(limit)
    return [str(doc["_id"]) for doc in cursor]
