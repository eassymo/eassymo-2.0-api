from pydantic import BaseModel, model_validator, Field
from typing import Optional, List, Union
from datetime import datetime
from zoneinfo import ZoneInfo
from bson import ObjectId
from app.schemas.Groups import GroupSchema

class UpsertCallCenterManagementListDto(BaseModel):
    name: str = Field(..., min_length=1, description="Name of the list")
    description: Optional[str] = Field(None, description="Description of the list")
    callcenter_id: str = Field(..., description="Call center group id")
    user_uid: Optional[str] = Field(None, description="uid of the user in case the list is private")
    groups: List[str] = Field(default_factory=list, description="List of group IDs")

    @model_validator(mode="before")
    @classmethod
    def normalize_legacy_fields(cls, values):
        if isinstance(values, dict):
            data = dict(values)
            if data.get("user_uid") is None and data.get("user_id") is not None:
                data["user_uid"] = data["user_id"]
            if isinstance(data.get("user_uid"), str) and not data["user_uid"].strip():
                data["user_uid"] = None
            return data
        return values


class UpdateCallCenterManagementListDto(BaseModel):
    name: str = Field(..., min_length=1, description="Name of the list")
    description: Optional[str] = Field(None, description="Description of the list")
    callcenter_id: Optional[str] = Field(None, description="Optional call center group id")
    user_uid: Optional[str] = Field(None, description="uid of the user in case the list is private; None for shared")
    groups: List[str] = Field(default_factory=list, description="List of group IDs")

    @model_validator(mode="before")
    @classmethod
    def normalize_legacy_fields(cls, values):
        if isinstance(values, dict):
            data = dict(values)
            if data.get("user_uid") is None and data.get("user_id") is not None:
                data["user_uid"] = data["user_id"]
            if isinstance(data.get("user_uid"), str) and not data["user_uid"].strip():
                data["user_uid"] = None
            return data
        return values


class CallCenterManagementList(BaseModel):
    id: Optional[str] = Field(None, alias="_id")
    name: str = Field(None, description="Name of the list")
    description: Optional[str] = Field(
        None, description="Description of the list")
    callcenter_id: str = Field(None, description="call center id")
    user_uid: Optional[str] = Field(None, description="uid of the user in case the list is private")
    groups: List[Union[str, GroupSchema]] = Field(default_factory=list, description="List of group IDs or group objects")
    created_at: datetime = Field(default_factory=lambda: datetime.now(ZoneInfo('UTC')))
    active: bool = Field(True)

    @model_validator(mode="before")
    @classmethod
    def convert_objectId(cls, values):
        if isinstance(values, dict):
            data = dict(values)
            if '_id' in data and isinstance(data["_id"], ObjectId):
                data["_id"] = str(data["_id"])
            if data.get("user_uid") is None and data.get("user_id") is not None:
                data["user_uid"] = data["user_id"]
            return data
        return values

    def toJson(self):
        data = self.model_dump(by_alias=True)

        data["created_at"] = str(self.created_at)

        groups_objects = []
        for group in self.groups:
            if isinstance(group, GroupSchema):
                groups_objects.append(group.toJson())
            elif isinstance(group, str):
                groups_objects.append(group)

        data["groups"] = groups_objects

        return data
