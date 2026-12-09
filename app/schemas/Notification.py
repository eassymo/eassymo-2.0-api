from typing import Literal

from pydantic import BaseModel

from enum import Enum

class NotificationType(Enum):
    PART_REQUEST_CREATED = 'PART_REQUEST_CREATED'
    OFFER_CREATED = 'OFFER_CREATED'
    OFFER_SELECTED = 'OFFER_SELECTED'
    ORDER_CONFIRMED = 'ORDER_CONFIRMED'
    ORDER_READY_TO_BE_SENT = 'ORDER_READY_TO_BE_SENT'
    ORDER_SENT = 'ORDER_SENT'
    ORDER_RECIEVED = 'ORDER_RECIEVED'
    ORDER_CANCELED = 'ORDER_CANCELED'
    ORDER_CANCELED_BY_BUYER = 'ORDER_CANCELED_BY_BUYER'
    ORDER_DELAYED = 'ORDER_DELAYED'
    PART_REQUEST_REMINDER = 'PART_REQUEST_REMINDER'
    PART_REMOVED = 'PART_REMOVED'
    PART_CHANGED = 'PART_CHANGED'
    INVITE_ACCEPTED = 'INVITE_ACCEPTED'
    PART_REQUEST_INVITE = 'PART_REQUEST_INVITE'
    CALLCENTER_CONNECTED_GROUP_SELECTED_FOR_REQUEST = 'CALLCENTER_CONNECTED_GROUP_SELECTED_FOR_REQUEST'
    OFFER_APPROVAL_REQUEST = 'OFFER_APPROVAL_REQUEST'
    CALLCENTER_OFFER_APPROVAL_APPROVED = 'CALLCENTER_OFFER_APPROVAL_APPROVED'
    WORKSHOP_PENDING_APPROVAL = 'WORKSHOP_PENDING_APPROVAL'
    COMMISSIONER_INVITE = 'COMMISSIONER_INVITE'
    COMMISSIONER_INVITE_ACCEPTED = 'COMMISSIONER_INVITE_ACCEPTED'
    COMMISSIONER_INVITE_REJECTED = 'COMMISSIONER_INVITE_REJECTED'
    OFFER_SELECTED_BY_COMMISSIONER_TO_ORIGIN_GROUP = 'OFFER_SELECTED_BY_COMMISSIONER_TO_ORIGIN_GROUP'
    MOSTRADOR_FOLIO_SHARED = 'MOSTRADOR_FOLIO_SHARED'
    MOSTRADOR_FOLIO_ASSIGNED = 'MOSTRADOR_FOLIO_ASSIGNED'
    MOSTRADOR_ORDER_CREATED = 'MOSTRADOR_ORDER_CREATED'
    MOSTRADOR_OPTION_ADDED = 'MOSTRADOR_OPTION_ADDED'
    MOSTRADOR_SHOP_INVITED = 'MOSTRADOR_SHOP_INVITED'
    RELATIONSHIP_REVIEW_REMINDER = 'RELATIONSHIP_REVIEW_REMINDER'
    DELIVERY_ASSIGNED = 'DELIVERY_ASSIGNED'
    DELIVERY_TIME_CHANGED = 'DELIVERY_TIME_CHANGED'
    DELIVERY_REASSIGNED = 'DELIVERY_REASSIGNED'
    DELIVERY_CANCELED = 'DELIVERY_CANCELED'
    DELIVERY_FAILED = 'DELIVERY_FAILED'
    DELIVERY_READY = 'DELIVERY_READY'
    DELIVERY_HANDED_OFF = 'DELIVERY_HANDED_OFF'
    DELIVERY_ISSUE = 'DELIVERY_ISSUE'
    DELIVERY_ISSUE_RESOLVED = 'DELIVERY_ISSUE_RESOLVED'

class Notification(BaseModel):
    type: NotificationType
    message: str
    ownerGroup: str
    owner: str
    metaData: dict
    visibleRoles: list[str] | None = None
    uid: str | None = None
    navigateToUrl: str | None = None
    read: bool
    timestamp: int | None = None
    id: str | None = None
    callcenterId: str | None = None
    callcenterName: str | None = None
    # Guest riders have no account: their feed is keyed by the guest token (owner stays "").
    guest_token: str | None = None
    # Structured copy (v2). Docs stored before this change have none of these; clients fall back by type.
    title: str | None = None
    body: str | None = None
    side: Literal["buy", "sell"] | None = None
    vehicle: str | None = None
    action: dict | None = None  # {"label": str, "href": str}
    decision_key: str | None = None
    resolved_at: int | None = None  # ms, like timestamp
