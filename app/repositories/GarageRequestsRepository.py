"""Garage reads and writes over PartRequests (kept apart from PartRequestRepository)."""
from app.config import database


def count_for_vehicle(vehicle_id: str) -> int:
    """How many part requests were made for this garage car."""
    return database.db["PartRequests"].count_documents({"vehicleId": str(vehicle_id)})


def sync_vehicle_snapshot(vehicle_id: str, fields: dict) -> int:
    """Set vehicleInformation fields (keys like 'vehicleInformation.vin') on every request of the car."""
    if not fields:
        return 0
    result = database.db["PartRequests"].update_many({"vehicleId": str(vehicle_id)}, {"$set": fields})
    return result.modified_count


def stats_by_vehicle(vehicle_ids: list) -> dict:
    """Request count, newest creation time and newest parent request per car, in one aggregate.

    Returns {vehicleId: {"count", "lastCreatedAt", "lastId", "parentRequestUid"}}; cars without
    requests are absent. `lastId` lets callers fall back to the ObjectId time when createdAt is missing.
    """
    ids = [str(v) for v in vehicle_ids if v]
    if not ids:
        return {}
    rows = database.db["PartRequests"].aggregate([
        {"$match": {"vehicleId": {"$in": ids}}},
        {"$sort": {"_id": -1}},
        {"$group": {
            "_id": "$vehicleId",
            "count": {"$sum": 1},
            "lastCreatedAt": {"$max": "$createdAt"},
            "lastId": {"$max": "$_id"},
            "parentRequestUid": {"$first": "$parent_request_uid"},
        }},
    ])
    return {row["_id"]: row for row in rows}
