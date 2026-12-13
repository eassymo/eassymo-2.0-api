"""Persist notifications in Mongo and publish inbox events."""

from __future__ import annotations

import logging
import os
import time
from typing import Any, Dict, List, Optional
from uuid import uuid4

from app.repositories import NotificationRepository as notificationRepository
from app.schemas.Notification import Notification
from app.services import decision_check, notification_dispatcher, push_service, realtime_bus

logger = logging.getLogger(__name__)


def _normalize_type(value: Any) -> str:
    if hasattr(value, "value"):
        return str(value.value)
    return str(value)


def _to_document(notification: Notification | Dict[str, Any]) -> Dict[str, Any]:
    if isinstance(notification, Notification):
        data = notification.model_dump()
    else:
        data = dict(notification)

    notif_type = _normalize_type(data.get("type"))
    uid = data.get("uid") or str(uuid4())

    doc = {
        "type": notif_type,
        "message": data.get("message") or "",
        "ownerGroup": data.get("ownerGroup") or "",
        "owner": data.get("owner") or "",
        "metaData": data.get("metaData") or {},
        "visibleRoles": data.get("visibleRoles"),
        "uid": uid,
        "navigateToUrl": data.get("navigateToUrl"),
        "read": bool(data.get("read", False)),
        "callcenterId": data.get("callcenterId"),
        "callcenterName": data.get("callcenterName"),
        "title": data.get("title"),
        "body": data.get("body"),
        "side": data.get("side"),
        "vehicle": data.get("vehicle"),
        "action": data.get("action"),
        "decision_key": data.get("decision_key"),
        "resolved_at": data.get("resolved_at"),
    }
    if data.get("guest_token"):
        doc["guest_token"] = data["guest_token"]
    return doc


def _inbox_event(doc: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "notificationId": doc.get("id") or doc.get("_id"),
        "uid": doc.get("uid"),
        "type": doc.get("type"),
        "ownerGroup": doc.get("ownerGroup"),
        "callcenterId": doc.get("callcenterId"),
    }


def _publish_saved(doc: Dict[str, Any]) -> None:
    owner = doc.get("owner")
    if not owner:
        return

    realtime_bus.publish_inbox_event(str(owner), _inbox_event(doc))

    try:
        push_service.send_push_from_notification(doc)
    except Exception:
        logger.exception("push for notification %s to %s failed", doc.get("uid"), owner)


def create(notification: Notification | Dict[str, Any]) -> Dict[str, Any]:
    doc = _to_document(notification)
    saved = notificationRepository.insert(doc)
    _publish_saved(saved)
    return saved


def create_without_side_effects(notification: Notification | Dict[str, Any]) -> Dict[str, Any]:
    """Persist only — used by legacy RTDB migration (no inbox event / push)."""
    doc = _to_document(notification)
    return notificationRepository.insert(doc)


def create_many(notifications: List[Notification | Dict[str, Any]]) -> List[Dict[str, Any]]:
    if not notifications:
        return []
    docs = [_to_document(item) for item in notifications]
    if os.getenv("NOTIFICATION_DELIVERY") == "inline" or not push_service.delivery_enabled():
        # Tests and non-delivering environments (a local API on the shared database) never leave `pending` docs,
        # so no real dispatcher can pick them up; pushes here are dry runs.
        saved = notificationRepository.insert_many(docs, state="delivered")
        try:
            deliver_batch(saved)
        except Exception:
            logger.exception("inline delivery of %d notices failed", len(saved))
    else:
        saved = notificationRepository.insert_many(docs)
        notification_dispatcher.wake()
    return saved


def deliver_batch(docs: List[Dict[str, Any]]) -> None:
    """FCM pushes, then realtime inbox events, for many saved notices at once. Docs without an owner are skipped.

    Raises when FCM fails or the inbox write does not go through, so the caller retries the whole batch (a repeated
    push is acceptable; a lost realtime event is not).
    """
    owned = [doc for doc in docs if doc.get("owner")]
    if not owned:
        return
    push_service.send_push_batch(owned)
    if not realtime_bus.publish_inbox_events([(str(doc["owner"]), _inbox_event(doc)) for doc in owned]):
        raise RuntimeError("inbox events were not published")


def list_for_user(
    *,
    owner: str,
    owner_group: str,
    callcenter_only: Optional[bool] = None,
    skip: int = 0,
    limit: int = 100,
) -> List[Dict[str, Any]]:
    # Actions whose request, order or list moved on are closed before the inbox is read.
    decision_check.settle_stale(owner, owner_group)
    return notificationRepository.find_for_user(
        owner=owner,
        owner_group=owner_group,
        callcenter_only=callcenter_only,
        skip=skip,
        limit=limit,
    )


def resolve_decisions(decision_key: str) -> int:
    """Close every open decision notice with this key (the decision was taken elsewhere)."""
    if not decision_key:
        return 0
    return notificationRepository.resolve_by_decision_key(decision_key, int(time.time() * 1000))


def resolve_decisions_for_owner(decision_key: str, *, owner: str, owner_group: str) -> int:
    if not decision_key or not owner or not owner_group:
        return 0
    return notificationRepository.resolve_by_decision_key_for_owner(
        decision_key, owner, owner_group, int(time.time() * 1000))


def resolve_decisions_prefix(prefix: str) -> int:
    if not prefix:
        return 0
    return notificationRepository.resolve_by_decision_prefix(prefix, int(time.time() * 1000))


def summary_for_user(owner: str, owner_group: str) -> Dict[str, int]:
    return notificationRepository.summary_for_user(owner, owner_group)


def mark_read(notification_id: str, owner: str) -> bool:
    return notificationRepository.mark_read(notification_id, owner)


def mark_all_read(
    owner: str,
    owner_group: str,
    callcenter_only: Optional[bool] = None,
) -> int:
    return notificationRepository.mark_all_read(
        owner=owner,
        owner_group=owner_group,
        callcenter_only=callcenter_only,
    )
