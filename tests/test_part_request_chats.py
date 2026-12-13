"""The server creates one chat per part with the part request; POST /chat is idempotent."""
from unittest.mock import MagicMock, patch

import pytest
from bson import ObjectId
from fastapi import HTTPException

from app.repositories import ChatRepository as chat_repo
from app.schemas.Chat import Chat
from app.services import ChatService as chat_service
from app.services import PartRequestService as prs
from tests.test_part_request_create_budget import Budget, _request


def test_create_makes_one_chat_per_part():
    with Budget() as b, patch.object(prs.chatRepository, "insert_missing_for_requests", return_value=3) as make:
        prs.insert(_request(3, 4))
    (pairs,), _ = make.call_args
    assert pairs == [(str(doc["_id"]), "buyer-g") for doc in b.inserted]
    assert len(pairs) == 3


def test_create_rollback_removes_chats():
    with Budget() as b, \
            patch.object(prs.chatRepository, "insert_missing_for_requests", side_effect=RuntimeError("down")), \
            patch.object(prs.chatRepository, "delete_by_request_ids") as drop, \
            patch.object(prs.partRequestRepository, "delete_by_ids") as drop_parts, \
            patch.object(prs.sellerReachService, "release") as release, \
            pytest.raises(HTTPException) as exc:
        prs.insert(_request(2, 4))
    assert exc.value.status_code == 500
    ids = [str(doc["_id"]) for doc in b.inserted]
    assert len(ids) == 2
    drop.assert_called_once_with(ids)
    assert sorted(map(str, drop_parts.call_args.args[0])) == sorted(ids)
    b.fanout.assert_not_called()


def test_insert_returns_existing_chat_for_request():
    existing = {"_id": ObjectId(), "requestId": "r1", "groupId": "g1", "messages": []}
    with patch.object(chat_service.chatRepository, "find", return_value=iter([existing])) as find, \
            patch.object(chat_service.chatRepository, "insert") as insert:
        out = chat_service.insert(Chat(requestId="r1", groupId="g1", messages=[]))
    find.assert_called_once_with({"requestId": "r1"})
    insert.assert_not_called()
    assert out["_id"] == str(existing["_id"])


def test_insert_creates_chat_when_none_exists():
    new_id = ObjectId()
    doc = {"_id": new_id, "requestId": "r1", "groupId": "g1", "messages": []}
    with patch.object(chat_service.chatRepository, "find", return_value=iter([])), \
            patch.object(chat_service.chatRepository, "insert", return_value=MagicMock(inserted_id=new_id)) as insert, \
            patch.object(chat_service.chatRepository, "find_by_id", return_value=doc):
        out = chat_service.insert(Chat(requestId="r1", groupId="g1", messages=[]))
    insert.assert_called_once()
    assert out["_id"] == str(new_id)


def test_insert_missing_skips_existing():
    inserted = MagicMock()
    coll = MagicMock()
    coll.find.return_value = [{"requestId": "r1"}]
    coll.insert_many = inserted
    with patch.object(chat_repo.database, "db", {"Chats": coll}):
        count = chat_repo.insert_missing_for_requests([("r1", "g"), ("r2", "g"), ("r3", "g")])
    assert count == 2
    (docs,), kwargs = inserted.call_args
    assert docs == [
        {"requestId": "r2", "messages": [], "groupId": "g"},
        {"requestId": "r3", "messages": [], "groupId": "g"},
    ]
    assert kwargs == {"ordered": True}
    assert coll.find.call_count == 1


def test_insert_missing_with_nothing_missing_writes_nothing():
    coll = MagicMock()
    coll.find.return_value = [{"requestId": "r1"}]
    with patch.object(chat_repo.database, "db", {"Chats": coll}):
        assert chat_repo.insert_missing_for_requests([("r1", "g")]) == 0
    coll.insert_many.assert_not_called()


def test_delete_by_request_ids():
    coll = MagicMock()
    with patch.object(chat_repo.database, "db", {"Chats": coll}):
        chat_repo.delete_by_request_ids(["r1", "r2"])
        chat_repo.delete_by_request_ids([])
    coll.delete_many.assert_called_once_with({"requestId": {"$in": ["r1", "r2"]}})
