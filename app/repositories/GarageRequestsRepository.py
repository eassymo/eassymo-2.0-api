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
