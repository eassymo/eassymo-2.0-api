from pydantic import BaseModel, Field, root_validator
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from typing import List, Literal, Optional
from bson import ObjectId


def iso_utc_z(value: datetime) -> str:
    """ISO-8601 in UTC with a trailing Z (Mongo hands back naive UTC datetimes)."""
    value = value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
    return value.isoformat().replace("+00:00", "Z")


class VehiclePhoto(BaseModel):
    id: str
    url: str
    tag: Literal["frente", "tablero", "vin", "danos", "otra"]
    takenAt: Optional[datetime] = None
    takenBy: Optional[str] = None
    takenByName: Optional[str] = None
    removedAt: Optional[datetime] = None


class GroupVehicle(BaseModel):
    id: Optional[str] = Field(None, alias="_id")
    year: str = Field(
        description="This indicates the production year of the car")
    maker: str = Field(description="This indicates the maker of the car")
    model: str = Field(description="This indicates the model")
    engine: Optional[str] = Field(None)
    group: str = Field(description="Group owner of this vehicle")
    user: str = Field(description="User owner of this vehicle")
    subModel: Optional[str] = Field(description="SubModel if available")
    active: Optional[bool] = Field(
        default=True, description="Field to determine if its active")
    createdAt: Optional[datetime] = Field(
        default=datetime.now(ZoneInfo('UTC')))
    vin: Optional[str] = Field(None, description="Vin number of the car")
    serviceOrder: Optional[str] = Field(
        None, description="Service order of the car")
    licensePlate: Optional[str] = Field(None,
        description="current license plate of the car")
    numberOfRequests: Optional[int] = Field(None, description="Number of requests")
    lastRequestAt: Optional[datetime] = Field(None, description="When the newest part request of this vehicle was created")
    parent_request_id: Optional[str] = Field(None, description="Parent request id, this links the vehicle with all previous requests")
    photos: Optional[List[VehiclePhoto]] = Field(None, description="Photos of the car, removed ones keep removedAt")
    coverPhotoId: Optional[str] = Field(None)
    note: Optional[str] = Field(None, description="Free note, up to 500 characters")
    hiddenAt: Optional[datetime] = Field(None)
    hiddenBy: Optional[str] = Field(None)
    updatedAt: Optional[datetime] = Field(None)
    updatedBy: Optional[str] = Field(None)
    plateKey: Optional[str] = Field(None, description="Normalized plate for search and uniqueness")
    vinKey: Optional[str] = Field(None, description="Normalized VIN for search")
    plateConflict: Optional[bool] = Field(None, description="Set by the backfill when two cars of a shop share a plate")

    @root_validator(pre=True)
    def convert_objectId(cls, values):
        if "_id" in values and isinstance(values["_id"], ObjectId):
            values["_id"] = str(values["_id"])
        return values

    def toJson(self):
        data = self.dict(by_alias=True)

        data["createdAt"] = str(data["createdAt"])
        if data.get("lastRequestAt") is not None:
            data["lastRequestAt"] = data["lastRequestAt"].isoformat()
        # Edit and hide dates too: a car embedded in a part request or an order goes out in JSON as is.
        for key in ("updatedAt", "hiddenAt"):
            if isinstance(data.get(key), datetime):
                data[key] = iso_utc_z(data[key])
        for photo in data.get("photos") or []:
            for key in ("takenAt", "removedAt"):
                if photo.get(key) is not None:
                    photo[key] = iso_utc_z(photo[key])
        return data
