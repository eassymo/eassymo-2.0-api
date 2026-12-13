"""Send FCM web push notifications to registered devices."""

import json
import logging
import os
import re
from typing import Any, Dict, List, Optional

from firebase_admin import exceptions, messaging

from app.repositories import PushSubscriptionRepository as pushSubscriptionRepository

logger = logging.getLogger(__name__)

# Apple's web push service holds normal-urgency pushes while the phone is locked or saving power.
_WEBPUSH_HEADERS = {"Urgency": "high", "TTL": str(24 * 60 * 60)}


def delivery_enabled() -> bool:
    """Whether pushes really reach phones here. PUSH_DELIVERY=on|off decides; without it, only production delivers.

    A local API reads the same database and Firebase project as real users, so anything it does there would buzz their
    phones; it sends FCM dry runs instead (validated and logged, never delivered).
    """
    explicit = os.getenv("PUSH_DELIVERY", "").strip().lower()
    if explicit in ("on", "true", "1"):
        return True
    if explicit in ("off", "false", "0"):
        return False
    return os.getenv("ENVIRONMENT", "").lower() in ("production", "prod") or os.getenv(
        "RAILWAY_ENVIRONMENT", ""
    ).lower() == "production"


def _stringify_data(data: Dict[str, Any]) -> Dict[str, str]:
    result: Dict[str, str] = {}
    for key, value in data.items():
        if value is None:
            continue
        if isinstance(value, (dict, list)):
            result[str(key)] = json.dumps(value)
        else:
            result[str(key)] = str(value)
    return result


def _is_dead_token(exc: Exception) -> bool:
    """FCM says this token will never deliver again (the browser unsubscribed, or it belongs to another project)."""
    if isinstance(exc, (messaging.UnregisteredError, messaging.SenderIdMismatchError)):
        return True
    # INVALID_ARGUMENT also covers a bad payload, which says nothing about the token.
    return isinstance(exc, exceptions.InvalidArgumentError) and "registration token" in str(exc).lower()


def _device_label(user_agent: Optional[str]) -> str:
    ua = user_agent or ""
    ios = re.search(r"(iPhone|iPad)[^)]*OS (\d+)[_.](\d+)", ua)
    if ios:
        return f"{ios.group(1)} · iOS {ios.group(2)}.{ios.group(3)}"
    if "Android" in ua:
        device = "Android"
    elif "Macintosh" in ua:
        device = "Mac"
    elif "Windows" in ua:
        device = "Windows"
    else:
        device = "Otro"
    for browser in ("Edg", "Firefox", "Chrome", "Safari"):
        if f"{browser}/" in ua:
            return f"{device} · {'Edge' if browser == 'Edg' else browser}"
    return device


def _build_message(token: str, title: str, body: str, data: Dict[str, str]) -> messaging.Message:
    # No WebpushFCMOptions.link: Firebase only accepts an absolute https URL there (a path made every send raise
    # ValueError), and only Firebase's own service worker reads it. public/sw.js opens data["navigateToUrl"] on tap.
    return messaging.Message(
        notification=messaging.Notification(title=title, body=body),
        data=data,
        token=token,
        webpush=messaging.WebpushConfig(
            headers=_WEBPUSH_HEADERS,
            notification=messaging.WebpushNotification(
                title=title,
                body=body,
                icon="/icons/icon-192.png",
            ),
        ),
    )


def send_push_report(
    uid: str,
    *,
    title: str,
    body: str,
    data: Optional[Dict[str, Any]] = None,
    dry_run: Optional[bool] = None,
) -> List[Dict[str, Any]]:
    """Sends to each of the user's devices and says what each answered: sent, removed (dead token) or failed.

    `dry_run` asks FCM to validate without delivering, and leaves dead tokens in place; left out, it follows
    `delivery_enabled()`. Tokens never leave this
    function; a device is named by its user agent and the token's last 8 characters.
    """
    subscriptions = pushSubscriptionRepository.find_subscriptions_by_uid(uid)
    if not subscriptions:
        logger.info("push uid=%s: no devices registered", uid)
        return []

    if dry_run is None:
        dry_run = not delivery_enabled()
    payload_data = _stringify_data(data or {})
    report: List[Dict[str, Any]] = []
    dead_tokens: List[str] = []

    for subscription in subscriptions:
        token = subscription["token"]
        entry: Dict[str, Any] = {
            "device": _device_label(subscription.get("userAgent")),
            "tokenTail": token[-8:],
            "dryRun": dry_run,
        }
        try:
            message = _build_message(token, title, body, payload_data)
            if dry_run:
                messaging.send(message, dry_run=True)
            else:
                messaging.send(message)
            entry["status"] = "sent"
        except Exception as exc:
            if _is_dead_token(exc):
                entry["status"] = "removed"
                dead_tokens.append(token)
            else:
                entry["status"] = "failed"
                logger.warning("push uid=%s device=%s failed: %s", uid, entry["device"], exc)
            entry["error"] = f"{type(exc).__name__}: {exc}"
        report.append(entry)

    if dead_tokens and not dry_run:
        pushSubscriptionRepository.delete_tokens(dead_tokens)

    logger.info(
        "push uid=%s%s: %s",
        uid,
        " (dry run)" if dry_run else "",
        ", ".join(f"{entry['device']} {entry['status']}" for entry in report),
    )
    return report


def send_push_to_uid(
    uid: str,
    *,
    title: str,
    body: str,
    data: Optional[Dict[str, Any]] = None,
) -> int:
    report = send_push_report(uid, title=title, body=body, data=data)
    return sum(1 for entry in report if entry["status"] == "sent")


def _notification_push_content(notification: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """What a notification pushes: owner, title, body and data. None when it has no owner."""
    owner = notification.get("owner")
    message = notification.get("message") or "Tienes una nueva notificación"
    if not owner:
        return None

    notification_type = notification.get("type")
    if hasattr(notification_type, "value"):
        notification_type = notification_type.value

    data = {
        "type": notification_type,
        "navigateToUrl": notification.get("navigateToUrl") or "/notifications",
        "uid": notification.get("uid") or "",
        "ownerGroup": notification.get("ownerGroup") or "",
        "owner": str(owner),
    }
    return {
        "owner": str(owner),
        "title": str(notification.get("title") or "Eassymo"),
        "body": str(notification.get("body") or message),
        "data": data,
    }


def send_push_from_notification(notification: Dict[str, Any]) -> int:
    content = _notification_push_content(notification)
    if not content:
        return 0
    return send_push_to_uid(content["owner"], title=content["title"], body=content["body"], data=content["data"])


_FCM_BATCH_SIZE = 500


def send_push_batch(notifications: List[Dict[str, Any]]) -> Dict[str, int]:
    """Pushes many notifications with one subscription lookup and FCM `send_each` calls of up to 500 messages.

    Returns {"sent", "removed", "failed"}. A `send_each` error propagates so the caller can retry the batch.
    """
    contents = [c for c in (_notification_push_content(n) for n in notifications) if c]
    result = {"sent": 0, "removed": 0, "failed": 0}
    if not contents:
        return result

    owners = list({c["owner"] for c in contents})
    subscriptions = pushSubscriptionRepository.find_subscriptions_by_uids(owners)

    messages: List[messaging.Message] = []
    for content in contents:
        payload_data = _stringify_data(content["data"])
        for subscription in subscriptions.get(content["owner"], []):
            messages.append(_build_message(subscription["token"], content["title"], content["body"], payload_data))
    if not messages:
        return result

    dry_run = not delivery_enabled()
    dead_tokens: List[str] = []
    for start in range(0, len(messages), _FCM_BATCH_SIZE):
        chunk = messages[start:start + _FCM_BATCH_SIZE]
        batch = messaging.send_each(chunk, dry_run=dry_run)
        for message, response in zip(chunk, batch.responses):
            if response.success:
                result["sent"] += 1
            elif response.exception is not None and _is_dead_token(response.exception):
                result["removed"] += 1
                dead_tokens.append(message.token)
            else:
                result["failed"] += 1
                logger.warning("push batch device failed: %s", response.exception)

    if dead_tokens and not dry_run:
        pushSubscriptionRepository.delete_tokens(dead_tokens)

    logger.info("push batch%s: %s", " (dry run)" if dry_run else "", result)
    return result
