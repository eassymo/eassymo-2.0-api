from datetime import datetime
from typing import Literal, Optional
from zoneinfo import ZoneInfo

from bson import ObjectId
from pydantic import BaseModel, Field, model_validator

AllowedCallCenterStatus = Literal["No_Inventory", "Rejected"]


class CallCenterRequestStatusCreate(BaseModel):
    group_id: str = Field(..., description="Linked seller store group id")
    request_id: str = Field(..., description="PartRequest id")
    status: AllowedCallCenterStatus = Field(..., description="Call center only status")


class CallCenterRequestStatus(BaseModel):
    id: Optional[str] = Field(None, alias="_id")
    callcenter_id: str = Field(..., description="Call center group id")
    group_id: str = Field(..., description="Linked seller store group id")
    request_id: str = Field(..., description="PartRequest id")
    status: AllowedCallCenterStatus = Field(..., description="No_Inventory or Rejected")
    user_uid: Optional[str] = Field(None, description="Agent uid who marked the status")
    createdAt: Optional[datetime] = Field(default_factory=lambda: datetime.now(ZoneInfo("UTC")))
    updatedAt: Optional[datetime] = Field(default_factory=lambda: datetime.now(ZoneInfo("UTC")))

    @model_validator(mode="before")
    @classmethod
    def normalize_fields(cls, values):
        if isinstance(values, dict):
            values = dict(values)
            if "_id" in values and isinstance(values["_id"], ObjectId):
                values["_id"] = str(values["_id"])
            if not values.get("createdAt"):
                values["createdAt"] = datetime.now(ZoneInfo("UTC"))
            if not values.get("updatedAt"):
                values["updatedAt"] = datetime.now(ZoneInfo("UTC"))
        return values

    def toJson(self) -> dict:
        data = self.model_dump(by_alias=True)
        data["createdAt"] = str(self.createdAt)
        data["updatedAt"] = str(self.updatedAt)
        return data
