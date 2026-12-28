"""Unread counts are computed inside MongoDB and answer exactly as the message-loading versions did."""
from unittest.mock import patch

import pytest
from fastapi import HTTPException

from app.repositories import ChatRepository as chat_repo
from app.repositories import ConversationRepository as conv_repo
from app.services import ChatService as chat_svc
from app.services import ConversationService as conv_svc
from scripts.perf_parity_legacy import to_be_read_v2_legacy

G, UID = "g1", "u1"


def test_unread_summary_uses_count_path():
    with patch.object(conv_svc, "repo") as repo, patch.object(conv_svc, "_build_items") as build:
        repo.request_ids_for_group.return_value = ["r1", "r2"]
        repo.order_ids_for_group.return_value = ["o1"]
        repo.count_unread_chats.return_value = 3
        assert conv_svc.unread_summary(G, UID) == {"unread_conversations": 3}
    repo.count_unread_chats.assert_called_once_with(["r1", "r2"], ["o1"], "u1-g1", "None-g1")
    build.assert_not_called()


def test_unread_summary_empty_group_is_zero_without_query():
    with patch.object(conv_repo, "database") as db:
        assert conv_repo.count_unread_chats([], [], "u1-g1", "None-g1") == 0
        db.db.__getitem__.return_value.aggregate.assert_not_called()
    with patch.object(conv_svc, "repo") as repo:
        repo.request_ids_for_group.return_value = []
        repo.order_ids_for_group.return_value = []
        repo.count_unread_chats.return_value = 0
        assert conv_svc.unread_summary(G, UID) == {"unread_conversations": 0}


def test_unread_summary_400s_like_before():
    with patch.object(conv_svc, "repo") as repo:
        repo.request_ids_for_group.return_value = ["r1"]
        repo.order_ids_for_group.return_value = []
        for uid, gid in [("", G), (UID, "None"), (UID, "")]:
            with pytest.raises(HTTPException) as err:
                conv_svc.unread_summary(gid, uid)
            assert err.value.status_code == 400


def test_to_be_read_v2_keeps_shape():
    with patch.object(chat_svc, "chatRepository") as repo:
        repo.unread_by_chat.return_value = [("r1", 2)]
        assert chat_svc.to_be_read_v2(["r1", "r2"], G, UID, skip_authz=True) == {"r1": 2, "r2": 0}
    repo.unread_by_chat.assert_called_once_with(["r1", "r2"], "requestId", "u1-g1", "None-g1")


def test_to_be_read_v2_duplicate_chat_later_wins_and_matches_legacy():
    ids = ["r1", "r2"]
    chats = [
        {"requestId": "r1", "messages": [{"usersThatRead": {}}, {"usersThatRead": {"u1-g1": True}},
                                         {"usersThatRead": {"None-g1": True}}, {}]},
        {"requestId": "r1", "messages": [{}]},
    ]
    with patch.object(chat_svc, "chatRepository") as repo:
        repo.unread_by_chat.return_value = [("r1", 2), ("r1", 1)]
        new = chat_svc.to_be_read_v2(ids, G, UID, skip_authz=True)
    with patch("scripts.perf_parity_legacy.chatRepository") as legacy_repo:
        legacy_repo.find_by_request_ids.return_value = chats
        old = to_be_read_v2_legacy(ids, G, UID)
    assert new == old == {"r1": 1, "r2": 0}


def test_to_be_read_v2_order_type_and_400():
    with patch.object(chat_svc, "chatRepository") as repo:
        repo.unread_by_chat.return_value = [("o1", 4)]
        assert chat_svc.to_be_read_v2(["o1"], G, UID, "order", skip_authz=True) == {"o1": 4}
        repo.unread_by_chat.assert_called_once_with(["o1"], "orderId", "u1-g1", "None-g1")
    for uid, gid in [("", G), (UID, None), (UID, "None")]:
        with pytest.raises(HTTPException) as err:
            chat_svc.to_be_read_v2(["r1"], gid, uid)
        assert err.value.status_code == 400


def test_pipeline_honours_legacy_key():
    with patch.object(chat_repo, "database") as db:
        coll = db.db.__getitem__.return_value
        coll.aggregate.return_value = []
        chat_repo.unread_by_chat(["r1"], "requestId", "u1-g1", "None-g1")
        text = repr(coll.aggregate.call_args.args[0])
    assert "u1-g1" in text and "None-g1" in text and "$getField" in text
    with patch.object(conv_repo, "database") as db:
        coll = db.db.__getitem__.return_value
        coll.aggregate.return_value = iter([{"n": 2}])
        assert conv_repo.count_unread_chats(["r1"], ["o1"], "u1-g1", "None-g1") == 2
        pipeline = coll.aggregate.call_args.args[0]
    text = repr(pipeline)
    assert "u1-g1" in text and "None-g1" in text and "$getField" in text
    assert pipeline[0] == {"$match": {"$or": [
        {"requestId": {"$in": ["r1"]}},
        {"requestId": {"$in": [None, ""]}, "orderId": {"$in": ["o1"]}},
    ]}}


def test_count_with_no_result_row_is_zero():
    with patch.object(conv_repo, "database") as db:
        db.db.__getitem__.return_value.aggregate.return_value = iter([])
        assert conv_repo.count_unread_chats(["r1"], [], "k", "l") == 0
