"""GET /order 500'd for a seller after a counter order was reassigned: the car saved in the sale's part request had
an edit date (`updatedAt`), which GroupVehicle.toJson left as a datetime, so the whole sales list failed to encode."""
import json
from datetime import datetime, timezone

from app.schemas.GroupVehicle import GroupVehicle
from app.schemas.PartRequest import PartRequest

EDITED = datetime(2026, 12, 10, 18, 30, tzinfo=timezone.utc)
CAR = {"_id": "v1", "maker": "Jeep", "model": "J10", "year": "1980", "group": "g", "user": "u", "subModel": None,
       "updatedAt": EDITED, "hiddenAt": EDITED}


def test_an_edited_or_hidden_car_encodes_as_json():
    data = GroupVehicle(**CAR).toJson()
    json.dumps(data)
    assert data["updatedAt"].startswith("2026-12-10T18:30") and data["hiddenAt"].startswith("2026-12-10T18:30")


def test_a_car_never_edited_keeps_its_dates_empty():
    data = GroupVehicle(**{k: v for k, v in CAR.items() if k not in ("updatedAt", "hiddenAt")}).toJson()
    assert data["updatedAt"] is None and data["hiddenAt"] is None


def test_a_part_request_carrying_an_edited_car_encodes_as_json():
    request = PartRequest(creatorGroup="b", creatorUser="u", vehicleId="v1", part={"tipoParteDescripcion": "Faro"},
                          partList=[], subscribedSellers=["s"], vehicleInformation=CAR)
    json.dumps(request.toJson())
