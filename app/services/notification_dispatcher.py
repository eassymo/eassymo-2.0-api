"""Background delivery of notifications saved in the outbox (`notifications.delivery`).

`NotificationService.create_many` only persists; this thread claims pending notices in batches, sends their realtime
inbox events and pushes, and marks them delivered. A failed batch goes back in line after a growing delay (up to 8 attempts), and a batch
whose worker died is picked up again once its lease expires.
"""

from __future__ import annotations

import logging
import threading
from datetime import datetime, timezone
from typing import Optional

from app.repositories import NotificationRepository as notificationRepository
from app.services import push_service

logger = logging.getLogger(__name__)

_wake = threading.Event()
_stop = threading.Event()
_thread: Optional[threading.Thread] = None
_IDLE_WAIT_SECONDS = 5


def wake() -> None:
    """Tell the dispatcher there is something new to deliver."""
    _wake.set()


def drain_once(limit: int = 500, lease_seconds: int = 120) -> int:
    """Claims one batch and delivers it. Returns how many notices were delivered (0 when nothing waits or the batch failed and went back in line after its backoff)."""
    from app.services import NotificationService

    claimed = notificationRepository.claim_pending(limit, lease_seconds, datetime.now(timezone.utc))
    if not claimed:
        return 0
    ids = [str(doc["_id"]) for doc in claimed]
    claim = (claimed[0].get("delivery") or {}).get("claim")
    try:
        NotificationService.deliver_batch(claimed)
    except Exception as exc:
        logger.exception("notification delivery failed for %d notices", len(ids))
        try:
            notificationRepository.release_failed(ids, f"{type(exc).__name__}: {exc}", claim)
        except Exception:
            logger.exception("could not release %d failed notices", len(ids))
        return 0  # back off until the next wake or idle timeout instead of retrying in a hot loop
    notificationRepository.mark_delivered(ids, claim)
    return len(ids)


def _loop() -> None:
    while not _stop.is_set():
        try:
            while not _stop.is_set() and drain_once() > 0:
                pass
        except Exception:
            logger.exception("notification dispatcher loop failed")
        _wake.wait(_IDLE_WAIT_SECONDS)
        _wake.clear()


def start() -> None:
    global _thread
    if not push_service.delivery_enabled():
        logger.info("notification dispatcher not started: push delivery is off in this environment")
        return
    if _thread and _thread.is_alive():
        return
    _stop.clear()
    _wake.set()  # drain whatever a previous process left behind
    _thread = threading.Thread(target=_loop, name="notification-dispatcher", daemon=True)
    _thread.start()


def stop() -> None:
    _stop.set()
    _wake.set()
