"""Garage reads and writes over PartRequests (kept apart from PartRequestRepository)."""
from app.config import database


def count_for_vehicle(vehicle_id: str) -> int:
    """How many live (not removed) part requests were made for this garage car, from any shop (spec 6.2)."""
    return database.db["PartRequests"].count_documents({"vehicleId": str(vehicle_id), "removed": {"$exists": False}})


def shop_participates(vehicle_id: str, group_id: str) -> bool:
    """True when the shop sees a live request for this car as a seller: subscribed, commissioner, linked call center, or offer poster."""
    group_id = str(group_id)
    rows = list(database.db["PartRequests"].find(
        {"vehicleId": str(vehicle_id), "removed": {"$exists": False}},
        {"subscribedSellers": 1, "commissioner_group": 1}))
    all_subscribed_sellers = []
    for row in rows:
        sellers = [str(s) for s in row.get("subscribedSellers") or [] if s is not None]
        if group_id in sellers:
            return True
        if row.get("commissioner_group") is not None and str(row["commissioner_group"]) == group_id:
            return True
        all_subscribed_sellers.extend(sellers)
    if not rows:
        return False
    posted = database.db["Offers"].find_one(
        {"request_id": {"$in": [str(r["_id"]) for r in rows]},
         "$or": [{"group_id": group_id}, {"call_center_that_posted_offer._id": group_id}]},
        {"_id": 1})
    if posted is not None:
        return True
    unique_sellers = list(dict.fromkeys(all_subscribed_sellers))
    if unique_sellers:
        try:
            cc_coll = database.db["callcenterConnection"]
        except KeyError:
            cc_coll = None
        if cc_coll is not None:
            linked = cc_coll.find_one(
                {"callcenter_id": group_id, "group_id": {"$in": unique_sellers}},
                {"_id": 1},
            )
            if linked is not None:
                return True
    return False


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


def requests_for_vehicles(group_id: str, vehicle_ids: list, with_sellers: bool = False) -> list:
    """Live part requests (not removed) of these cars of the shop, in one query, with only what the list needs.

    `with_sellers` also returns subscribedSellers (the stores notified), which the car history shows."""
    ids = [str(v) for v in vehicle_ids if v]
    if not ids:
        return []
    projection = {"vehicleId": 1, "status": 1, "isActive": 1, "createdAt": 1, "part": 1, "commissioner_group": 1}
    if with_sellers:
        projection["subscribedSellers"] = 1
    return list(database.db["PartRequests"].find(
        {"creatorGroup": group_id, "vehicleId": {"$in": ids}, "removed": {"$exists": False}}, projection))


def offers_for_requests(request_ids: list) -> list:
    """Offers on these requests, in one query."""
    ids = [str(r) for r in request_ids if r]
    if not ids:
        return []
    return list(database.db["Offers"].find({"request_id": {"$in": ids}}, {"request_id": 1, "status": 1, "createdAt": 1, "call_center_that_posted_offer": 1, "price": 1}))


def orders_for_requests(request_ids: list) -> list:
    """Orders made from these requests, in one query (the order embeds its part request)."""
    ids = [str(r) for r in request_ids if r]
    if not ids:
        return []
    return list(database.db["Orders"].find(
        {"$or": [{"part_request._id": {"$in": ids}}, {"part_request.id": {"$in": ids}}]},
        {"part_request._id": 1, "part_request.id": 1, "status": 1, "updated_at": 1, "created_at": 1,
         "offer.price": 1, "offer.group_info.name": 1, "offer_group.name": 1},
    ))
