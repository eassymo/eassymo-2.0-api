import sys
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

sys.modules.setdefault("app.config.database", MagicMock())

from app.repositories import NotificationRepository as repo
from app.services import NotificationService as service
from app.services import notification_dispatcher as dispatcher

NOW = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)


# --- a tiny in-memory stand-in for the notifications collection (no mongomock here) ---

def _get(doc, path):
    value = doc
    for part in path.split("."):
        if not isinstance(value, dict) or part not in value:
            return None
        value = value[part]
    return value


def _matches(doc, flt):
    for key, cond in flt.items():
        if key == "$or":
            if not any(_matches(doc, sub) for sub in cond):
                return False
            continue
        value = _get(doc, key)
        if isinstance(cond, dict):
            for op, arg in cond.items():
                if op == "$in" and value not in arg:
                    return False
                if op == "$lt" and not (value is not None and value < arg):
                    return False
                if op == "$lte" and not (value is not None and value <= arg):
                    return False
                if op == "$gte" and not (value is not None and value >= arg):
                    return False
        elif value != cond:
            return False
    return True


def _set(doc, path, value):
    parts = path.split(".")
    for part in parts[:-1]:
        doc = doc.setdefault(part, {})
    doc[parts[-1]] = value


class _Cursor:
    def __init__(self, docs):
        self.docs = docs

    def sort(self, key, direction):
        self.docs.sort(key=lambda d: d[key], reverse=direction < 0)
        return self

    def limit(self, n):
        self.docs = self.docs[:n]
        return self

    def __iter__(self):
        return iter(self.docs)


class FakeCollection:
    def __init__(self, docs):
        self.docs = docs
        self.find_filters = []

    def find(self, flt, projection=None):
        self.find_filters.append(flt)
        return _Cursor([d for d in self.docs if _matches(d, flt)])

    def update_many(self, flt, update):
        for doc in self.docs:
            if not _matches(doc, flt):
                continue
            for path, value in update.get("$set", {}).items():
                _set(doc, path, value)
            for path, value in update.get("$inc", {}).items():
                _set(doc, path, (_get(doc, path) or 0) + value)
            for path in update.get("$unset", {}):
                parent = _get(doc, path.rsplit(".", 1)[0])
                parent.pop(path.rsplit(".", 1)[1], None)


def _doc(i, state="pending", lease=None, attempts=0):
    delivery = {"state": state, "attempts": attempts}
    if lease:
        delivery["lease_until"] = lease
    return {"_id": f"n{i}", "createdAt": NOW + timedelta(seconds=i), "owner": f"u{i}", "delivery": delivery}


def _fake(docs):
    fake = FakeCollection(docs)
    db = MagicMock()
    db.__getitem__.return_value = fake
    docs_fakes.append(fake)
    return patch.object(repo, "db", db)


docs_fakes = []


def _claimed(ids, claim="tok"):
    return [{"_id": i, "owner": f"u{i}", "delivery": {"state": "sending", "attempts": 0, "claim": claim}} for i in ids]


# --- repository ---

def test_claim_takes_expired_leases():
    docs = [
        _doc(1, "sending", lease=NOW - timedelta(seconds=1)),
        _doc(2, "sending", lease=NOW + timedelta(seconds=30)),
        _doc(3, "pending"),
        _doc(4, "delivered"),
    ]
    with _fake(docs):
        claimed = repo.claim_pending(10, 60, NOW)
    assert sorted(d["_id"] for d in claimed) == ["n1", "n3"]
    assert all(d["delivery"]["state"] == "sending" for d in claimed)
    assert all(d["delivery"]["lease_until"] == NOW + timedelta(seconds=60) for d in claimed)


def test_claim_marks_with_its_own_token_only():
    docs = [_doc(i) for i in range(3)]
    with _fake(docs):
        first = repo.claim_pending(10, 60, NOW)
        second = repo.claim_pending(10, 60, NOW)
    assert (len(first), len(second)) == (3, 0)


def test_claim_respects_limit():
    docs = [_doc(i) for i in range(5)]
    with _fake(docs):
        assert len(repo.claim_pending(2, 60, NOW)) == 2


def test_release_failed_gives_up_after_eight():
    docs = [_doc(1, "sending", attempts=3), _doc(2, "sending", attempts=7)]
    for d in docs:
        d["delivery"]["claim"] = "tok"
    with _fake(docs):
        repo.release_failed(["n1", "n2"], "boom", "tok")
    assert docs[0]["delivery"]["state"] == "pending" and docs[0]["delivery"]["attempts"] == 4
    assert docs[1]["delivery"]["state"] == "failed" and docs[1]["delivery"]["attempts"] == 8
    assert docs[1]["delivery"]["last_error"] == "boom"
    assert "lease_until" not in docs[0]["delivery"]


def test_mark_delivered_clears_the_lease():
    docs = [_doc(1, "sending", lease=NOW)]
    docs[0]["delivery"]["claim"] = "tok"
    with _fake(docs):
        repo.mark_delivered(["n1"], "tok")
    assert docs[0]["delivery"]["state"] == "delivered" and "lease_until" not in docs[0]["delivery"]


def test_insert_many_stamps_pending_delivery():
    collection = MagicMock()
    collection.insert_many.return_value.inserted_ids = ["a"]
    db = MagicMock()
    db.__getitem__.return_value = collection
    with patch.object(repo, "db", db):
        saved = repo.insert_many([{"owner": "u1"}])
    assert saved[0]["delivery"] == {"state": "pending", "attempts": 0}


# --- create_many modes ---

def test_create_many_outbox_mode_persists_pending_and_wakes(monkeypatch):
    monkeypatch.setenv("NOTIFICATION_DELIVERY", "outbox")
    monkeypatch.setattr(service.push_service, "delivery_enabled", lambda: True)
    with patch.object(service.notificationRepository, "insert_many", return_value=[{"_id": "a"}]) as insert, \
         patch.object(service.notification_dispatcher, "wake") as wake, \
         patch.object(service, "deliver_batch") as deliver:
        service.create_many([{"type": "X", "owner": "u1"}])
    insert.assert_called_once()
    assert insert.call_args.kwargs.get("state", "pending") == "pending"
    wake.assert_called_once()
    deliver.assert_not_called()


def test_create_many_inline_mode_inserts_delivered_and_delivers(monkeypatch):
    monkeypatch.setenv("NOTIFICATION_DELIVERY", "inline")
    saved = [{"_id": "a", "owner": "u1"}, {"_id": "b", "owner": "u2"}]
    with patch.object(service.notificationRepository, "insert_many", return_value=saved) as insert, \
         patch.object(service.notification_dispatcher, "wake") as wake, \
         patch.object(service, "deliver_batch") as deliver:
        service.create_many([{"type": "X", "owner": "u1"}, {"type": "X", "owner": "u2"}])
    assert insert.call_args.kwargs["state"] == "delivered"
    deliver.assert_called_once_with(saved)
    wake.assert_not_called()


def test_non_delivering_environment_never_leaves_pending_docs(monkeypatch):
    monkeypatch.setenv("NOTIFICATION_DELIVERY", "outbox")
    monkeypatch.setattr(service.push_service, "delivery_enabled", lambda: False)
    saved = [{"_id": "a", "owner": "u1"}]
    with patch.object(service.notificationRepository, "insert_many", return_value=saved) as insert, \
         patch.object(service.notification_dispatcher, "wake") as wake, \
         patch.object(service, "deliver_batch") as deliver:
        service.create_many([{"type": "X", "owner": "u1"}])
    assert insert.call_args.kwargs["state"] == "delivered"
    deliver.assert_called_once_with(saved)
    wake.assert_not_called()


def test_dispatcher_does_not_start_when_delivery_is_off(monkeypatch):
    monkeypatch.setattr(dispatcher.push_service, "delivery_enabled", lambda: False)
    monkeypatch.setattr(dispatcher, "_thread", None)
    with patch.object(dispatcher.threading, "Thread") as thread:
        dispatcher.start()
    thread.assert_not_called()


def test_dispatcher_starts_when_delivery_is_on(monkeypatch):
    monkeypatch.setattr(dispatcher.push_service, "delivery_enabled", lambda: True)
    monkeypatch.setattr(dispatcher, "_thread", None)
    with patch.object(dispatcher.threading, "Thread") as thread:
        dispatcher.start()
    thread.return_value.start.assert_called_once()
    monkeypatch.setattr(dispatcher, "_thread", None)


def test_insert_many_can_stamp_delivered():
    collection = MagicMock()
    collection.insert_many.return_value.inserted_ids = ["a"]
    db = MagicMock()
    db.__getitem__.return_value = collection
    with patch.object(repo, "db", db):
        saved = repo.insert_many([{"owner": "u1"}], state="delivered")
    assert saved[0]["delivery"]["state"] == "delivered"


# --- deliver_batch and drain_once ---

def test_docs_without_owner_are_marked_delivered_without_push():
    docs = [{"_id": "a", "owner": "", "delivery": {"claim": "tok"}}, {"_id": "b", "delivery": {"claim": "tok"}}]
    with patch.object(repo, "claim_pending", return_value=docs), \
         patch.object(repo, "mark_delivered") as mark, \
         patch.object(service.realtime_bus, "publish_inbox_events") as publish, \
         patch.object(service.push_service, "send_push_batch") as push:
        assert dispatcher.drain_once() == 2
    publish.assert_not_called()
    push.assert_not_called()
    mark.assert_called_once_with(["a", "b"], "tok")


def test_drain_once_delivers_and_marks_delivered():
    docs = [{"_id": "a", "owner": "u1", "uid": "x", "type": "T", "delivery": {"claim": "tok"}},
            {"_id": "b", "owner": "u2", "delivery": {"claim": "tok"}}]
    with patch.object(repo, "claim_pending", return_value=docs), \
         patch.object(repo, "mark_delivered") as mark, \
         patch.object(service.realtime_bus, "publish_inbox_events") as publish, \
         patch.object(service.push_service, "send_push_batch") as push:
        assert dispatcher.drain_once() == 2
    events = publish.call_args.args[0]
    assert [uid for uid, _ in events] == ["u1", "u2"]
    assert events[0][1]["notificationId"] == "a"
    push.assert_called_once_with(docs)
    mark.assert_called_once_with(["a", "b"], "tok")


def test_drain_once_with_nothing_waiting_returns_zero():
    with patch.object(repo, "claim_pending", return_value=[]), patch.object(repo, "mark_delivered") as mark:
        assert dispatcher.drain_once() == 0
    mark.assert_not_called()


def test_drain_once_failure_releases_with_attempts():
    docs = _claimed(["a", "b"])
    with patch.object(repo, "claim_pending", return_value=docs), \
         patch.object(repo, "mark_delivered") as mark, \
         patch.object(repo, "release_failed") as release, \
         patch.object(service.realtime_bus, "publish_inbox_events"), \
         patch.object(service.push_service, "send_push_batch", side_effect=RuntimeError("fcm down")):
        assert dispatcher.drain_once() == 0
    mark.assert_not_called()
    release.assert_called_once()
    assert release.call_args.args[0] == ["a", "b"]
    assert "fcm down" in release.call_args.args[1]
    assert release.call_args.args[2] == "tok"


# --- fix wave: backoff, claim read, ordering, stale tokens, serialization ---

def test_release_sets_next_attempt_following_the_schedule():
    delays = [5, 30, 120, 600, 1800, 1800, 1800]
    for attempts_before, expected in enumerate(delays):
        docs = [_doc(1, "sending", attempts=attempts_before)]
        docs[0]["delivery"]["claim"] = "tok"
        with _fake(docs):
            repo.release_failed(["n1"], "boom", "tok", now=NOW)
        assert docs[0]["delivery"]["state"] == "pending"
        assert docs[0]["delivery"]["next_attempt_at"] == NOW + timedelta(seconds=expected)


def test_released_doc_is_not_claimed_before_next_attempt_at():
    docs = [_doc(1, "sending", attempts=0)]
    docs[0]["delivery"]["claim"] = "tok"
    with _fake(docs):
        repo.release_failed(["n1"], "boom", "tok", now=NOW)
        assert repo.claim_pending(10, 60, NOW + timedelta(seconds=4)) == []
        claimed = repo.claim_pending(10, 60, NOW + timedelta(seconds=5))
    assert [d["_id"] for d in claimed] == ["n1"]


def test_failed_docs_log_a_warning(caplog):
    docs = [_doc(1, "sending", attempts=7)]
    docs[0]["delivery"]["claim"] = "tok"
    with _fake(docs), caplog.at_level("WARNING"):
        repo.release_failed(["n1"], "boom", "tok", now=NOW)
    assert any("gave up" in r.getMessage() and "1" in r.getMessage() for r in caplog.records)


def test_claim_reads_back_by_ids_and_token():
    docs = [_doc(1), _doc(2)]
    with _fake(docs):
        repo.claim_pending(10, 60, NOW)
        read_filter = docs_fakes[-1].find_filters[-1]
    assert "_id" in read_filter and "delivery.claim" in read_filter


def test_stale_token_cannot_release_or_mark():
    docs = [_doc(1, "sending", attempts=0)]
    docs[0]["delivery"]["claim"] = "new"
    with _fake(docs):
        repo.release_failed(["n1"], "boom", "old", now=NOW)
        repo.mark_delivered(["n1"], "old")
    assert docs[0]["delivery"]["state"] == "sending" and docs[0]["delivery"]["attempts"] == 0


def test_drain_uses_a_two_minute_lease():
    with patch.object(repo, "claim_pending", return_value=[]) as claim:
        dispatcher.drain_once()
    assert claim.call_args.args[1] == 120


def test_deliver_batch_pushes_before_inbox_events():
    order = []
    with patch.object(service.push_service, "send_push_batch", side_effect=lambda d: order.append("push")), \
         patch.object(service.realtime_bus, "publish_inbox_events", side_effect=lambda e: order.append("rtdb") or True):
        service.deliver_batch([{"_id": "a", "owner": "u1"}])
    assert order == ["push", "rtdb"]


def test_failed_inbox_write_releases_the_batch():
    docs = _claimed(["a"])
    with patch.object(repo, "claim_pending", return_value=docs), \
         patch.object(repo, "mark_delivered") as mark, \
         patch.object(repo, "release_failed") as release, \
         patch.object(service.push_service, "send_push_batch"), \
         patch.object(service.realtime_bus, "publish_inbox_events", return_value=False):
        assert dispatcher.drain_once() == 0
    mark.assert_not_called()
    release.assert_called_once()


def test_serialize_hides_delivery_bookkeeping():
    out = repo._serialize({"_id": "a", "delivery": {"claim": "tok"}, "createdAt": NOW})
    assert "delivery" not in out and out["id"] == "a"


def test_outbox_index_has_its_own_function_and_logs_failure(caplog):
    db = MagicMock()
    db.__getitem__.return_value.create_index.side_effect = RuntimeError("conflict")
    with patch.object(repo, "db", db), caplog.at_level("WARNING"):
        repo.ensure_outbox_index()
    assert any("outbox" in r.getMessage() for r in caplog.records)
