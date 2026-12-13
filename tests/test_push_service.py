import sys
from unittest.mock import MagicMock, patch

import pytest

sys.modules.setdefault("app.config.database", MagicMock())

from firebase_admin import exceptions, messaging

from app.services import push_service

IPHONE_UA = "Mozilla/5.0 (iPhone; CPU iPhone OS 18_7 like Mac OS X) AppleWebKit/605.1.15"
MAC_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/131.0"


def _subs(*pairs):
    return [{"token": token, "userAgent": ua} for token, ua in pairs]


@pytest.fixture(autouse=True)
def delivery_on(monkeypatch):
    monkeypatch.setenv("PUSH_DELIVERY", "on")


@pytest.fixture
def repo():
    with patch.object(push_service, "pushSubscriptionRepository") as mocked:
        yield mocked


def test_sends_to_every_device_with_a_visible_high_urgency_notification(repo):
    repo.find_subscriptions_by_uid.return_value = _subs(("tok-iphone", IPHONE_UA), ("tok-mac", MAC_UA))
    with patch.object(push_service.messaging, "send", return_value="id") as send:
        sent = push_service.send_push_to_uid(
            "user-1", title="Franco 3 busca una pieza", body="Balatas", data={"navigateToUrl": "/x"}
        )

    assert sent == 2
    message = send.call_args_list[0].args[0]
    assert message.token == "tok-iphone"
    assert message.webpush.notification.title == "Franco 3 busca una pieza"
    # iOS delays or drops normal-urgency pushes on a locked phone.
    assert message.webpush.headers["Urgency"] == "high"
    assert message.data["navigateToUrl"] == "/x"
    repo.delete_tokens.assert_not_called()


@pytest.mark.parametrize(
    "error",
    [
        messaging.UnregisteredError("Requested entity was not found."),
        messaging.SenderIdMismatchError("SenderId mismatch"),
        exceptions.InvalidArgumentError("The registration token is not a valid FCM registration token"),
    ],
)
def test_prunes_tokens_fcm_says_are_dead(repo, error):
    repo.find_subscriptions_by_uid.return_value = _subs(("dead", IPHONE_UA), ("alive", MAC_UA))
    with patch.object(push_service.messaging, "send", side_effect=[error, "id"]):
        sent = push_service.send_push_to_uid("user-1", title="t", body="b")

    assert sent == 1
    repo.delete_tokens.assert_called_once_with(["dead"])


def test_keeps_tokens_on_errors_that_are_not_about_the_token(repo):
    repo.find_subscriptions_by_uid.return_value = _subs(("tok", IPHONE_UA))
    errors = [
        exceptions.InvalidArgumentError("Invalid JSON payload received."),
        exceptions.UnavailableError("FCM down"),
    ]
    with patch.object(push_service.messaging, "send", side_effect=errors):
        assert push_service.send_push_to_uid("user-1", title="t", body="b") == 0
        assert push_service.send_push_to_uid("user-1", title="t", body="b") == 0

    repo.delete_tokens.assert_not_called()


def test_report_names_each_device_without_the_token(repo):
    repo.find_subscriptions_by_uid.return_value = _subs(
        ("tok-iphone-abcdef12", IPHONE_UA), ("tok-mac-99999999", MAC_UA)
    )
    with patch.object(
        push_service.messaging, "send", side_effect=["id", messaging.UnregisteredError("gone")]
    ):
        report = push_service.send_push_report("user-1", title="t", body="b")

    assert [r["status"] for r in report] == ["sent", "removed"]
    assert report[0]["device"] == "iPhone · iOS 18.7"
    assert report[1]["device"] == "Mac · Chrome"
    assert report[0]["tokenTail"] == "abcdef12"
    assert all("tok-" not in str(r) for r in report)


def test_dry_run_validates_without_delivering_or_pruning(repo):
    repo.find_subscriptions_by_uid.return_value = _subs(("dead", IPHONE_UA))
    with patch.object(
        push_service.messaging, "send", side_effect=messaging.UnregisteredError("gone")
    ) as send:
        report = push_service.send_push_report("user-1", title="t", body="b", dry_run=True)

    assert send.call_args.kwargs == {"dry_run": True}
    assert report[0]["status"] == "removed"
    repo.delete_tokens.assert_not_called()


def test_no_devices_sends_nothing(repo):
    repo.find_subscriptions_by_uid.return_value = []
    with patch.object(push_service.messaging, "send") as send:
        assert push_service.send_push_to_uid("user-1", title="t", body="b") == 0
    send.assert_not_called()


@pytest.mark.parametrize("url", ["/notifications", "/offer-creator/abc123", None])
def test_message_passes_firebase_validation(url):
    """messaging.send encodes before sending; a relative WebpushFCMOptions.link made every send raise ValueError."""
    message = push_service._build_message("tok", "t", "b", push_service._stringify_data({"navigateToUrl": url}))
    encoded = messaging._MessagingService.encode_message(message)
    assert encoded["webpush"]["headers"]["Urgency"] == "high"
    # The app's service worker opens data.navigateToUrl on tap.
    assert (encoded.get("data") or {}).get("navigateToUrl") == url


@pytest.mark.parametrize(
    "env, delivers",
    [
        ({}, False),  # local Docker shares real users' tokens: never deliver by default
        ({"ENVIRONMENT": "production"}, True),
        ({"RAILWAY_ENVIRONMENT": "production"}, True),
        ({"ENVIRONMENT": "production", "PUSH_DELIVERY": "off"}, False),
        ({"PUSH_DELIVERY": "on"}, True),
    ],
)
def test_delivers_only_where_the_environment_allows(repo, monkeypatch, env, delivers):
    for key in ("ENVIRONMENT", "RAILWAY_ENVIRONMENT", "PUSH_DELIVERY"):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    repo.find_subscriptions_by_uid.return_value = _subs(("tok", IPHONE_UA))
    with patch.object(push_service.messaging, "send", return_value="id") as send:
        report = push_service.send_push_report("user-1", title="t", body="b")

    assert send.call_args.kwargs == ({} if delivers else {"dry_run": True})
    assert report[0]["dryRun"] is (not delivers)


def test_an_explicit_choice_beats_the_environment(repo, monkeypatch):
    monkeypatch.delenv("PUSH_DELIVERY", raising=False)
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    monkeypatch.delenv("RAILWAY_ENVIRONMENT", raising=False)
    repo.find_subscriptions_by_uid.return_value = _subs(("tok", IPHONE_UA))
    with patch.object(push_service.messaging, "send", return_value="id") as send:
        push_service.send_push_report("user-1", title="t", body="b", dry_run=False)
    assert send.call_args.kwargs == {}


def _batch_response(*exceptions_or_none):
    responses = []
    for exc in exceptions_or_none:
        response = MagicMock()
        response.success = exc is None
        response.exception = exc
        responses.append(response)
    batch = MagicMock()
    batch.responses = responses
    return batch


def _notif(owner="u1", **extra):
    return {"owner": owner, "type": "OFFER_CREATED", "message": "m", "uid": "n-" + owner, **extra}


def test_find_subscriptions_by_uids_groups_by_uid():
    from app.repositories import PushSubscriptionRepository as repo_module

    docs = [{"uid": "a", "token": "t1"}, {"uid": "b", "token": "t2"}, {"uid": "a", "token": "t3"}, {"uid": "a"}]
    with patch.object(repo_module, "db") as db:
        db.__getitem__.return_value.find.return_value = docs
        grouped = repo_module.find_subscriptions_by_uids(["a", "b"])

    assert {uid: [d["token"] for d in items] for uid, items in grouped.items()} == {"a": ["t1", "t3"], "b": ["t2"]}
    db.__getitem__.return_value.find.assert_called_once()
    assert db.__getitem__.return_value.find.call_args.args[0] == {"uid": {"$in": ["a", "b"]}}


def test_send_push_batch_chunks_of_500(repo):
    repo.find_subscriptions_by_uids.return_value = {"u1": [{"token": f"t{i}"} for i in range(600)]}
    with patch.object(push_service.messaging, "send_each") as send_each:
        send_each.side_effect = lambda msgs, dry_run: _batch_response(*[None] * len(msgs))
        result = push_service.send_push_batch([_notif()])

    assert [len(c.args[0]) for c in send_each.call_args_list] == [500, 100]
    assert result == {"sent": 600, "removed": 0, "failed": 0}
    repo.find_subscriptions_by_uids.assert_called_once_with(["u1"])


def test_send_push_batch_removes_dead_tokens_once(repo):
    repo.find_subscriptions_by_uids.return_value = {"u1": [{"token": "a"}, {"token": "b"}, {"token": "c"}]}
    dead = messaging.UnregisteredError("gone", None, None)
    with patch.object(push_service.messaging, "send_each", return_value=_batch_response(dead, dead, RuntimeError("x"))):
        result = push_service.send_push_batch([_notif()])

    assert result == {"sent": 0, "removed": 2, "failed": 1}
    repo.delete_tokens.assert_called_once_with(["a", "b"])


def test_send_push_batch_dry_run_keeps_tokens(repo, monkeypatch):
    monkeypatch.setenv("PUSH_DELIVERY", "off")
    repo.find_subscriptions_by_uids.return_value = {"u1": [{"token": "a"}]}
    dead = messaging.UnregisteredError("gone", None, None)
    with patch.object(push_service.messaging, "send_each", return_value=_batch_response(dead)) as send_each:
        push_service.send_push_batch([_notif()])

    assert send_each.call_args.kwargs["dry_run"] is True
    repo.delete_tokens.assert_not_called()


def test_send_push_batch_uses_notification_title(repo):
    repo.find_subscriptions_by_uids.return_value = {"u1": [{"token": "a"}], "u2": [{"token": "b"}]}
    with patch.object(push_service.messaging, "send_each", return_value=_batch_response(None, None)) as send_each:
        push_service.send_push_batch([
            _notif("u1", title="Franco 3 busca una pieza", body="Balatas", navigateToUrl="/x"),
            _notif("u2"),
            {"message": "no owner"},
        ])

    first, second = send_each.call_args.args[0]
    assert first.notification.title == "Franco 3 busca una pieza"
    assert first.notification.body == "Balatas"
    assert first.data["navigateToUrl"] == "/x"
    assert first.data["type"] == "OFFER_CREATED"
    assert second.notification.title == "Eassymo"
    assert second.notification.body == "m"
