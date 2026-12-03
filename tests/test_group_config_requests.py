"""Store setting requests.include_followers: default, owner-only PUT, append-only history,
isolation from the other GroupConfig sections."""
from unittest.mock import patch

import pytest
from bson import ObjectId

import main
from app.repositories import GroupConfigRepository as repo
from app.schemas.GroupConfig import ArmadorasConfigUpdate
from app.services import GroupConfigService as service
from tests.asgi_client import AsgiClient

GROUP = str(ObjectId())
OWNER = "owner-uid"
SELLER = "seller-uid"


class FakeCollection:
    """In-memory stand-in for the group_configs collection ($set, $push, $setOnInsert, upsert)."""

    def __init__(self):
        self.docs = []

    def find_one(self, flt, projection=None):
        return next((d for d in self.docs if d["group_id"] == flt["group_id"]), None)

    @staticmethod
    def _walk(doc, dotted):
        *parents, leaf = dotted.split(".")
        for part in parents:
            doc = doc.setdefault(part, {})
        return doc, leaf

    def find_one_and_update(self, flt, update, upsert=False, return_document=None):
        doc = self.find_one(flt)
        if doc is None:
            doc = {"_id": ObjectId(), **update.get("$setOnInsert", {})}
            self.docs.append(doc)
        for key, value in update.get("$set", {}).items():
            self._walk(doc, key)[0][self._walk(doc, key)[1]] = value
        for key, value in update.get("$push", {}).items():
            parent, leaf = self._walk(doc, key)
            parent.setdefault(leaf, []).append(value)
        return doc


@pytest.fixture
def collection():
    fake = FakeCollection()
    with patch.object(repo, "db", fake):
        yield fake


def _caller(uid):
    async def verify(request):
        request.state.user = {"uid": uid}
        return request.state.user
    return verify


def _client(uid):
    return patch.object(main, "verify_token", side_effect=_caller(uid))


def _put(uid, value):
    with _client(uid), patch("app.dependencies.group_auth.groupRepository.find_by_id", return_value={"owner": OWNER}):
        return AsgiClient(main.app).request("PUT", f"/group-config/{GROUP}/requests", json={"include_followers": value})


def test_default_is_true_without_config(collection):
    assert service.include_followers(GROUP) is True


def test_stored_doc_without_requests_reports_true(collection):
    collection.docs.append({"_id": ObjectId(), "group_id": GROUP, "armadoras": {"is_exclusive": True, "selected": []}})
    assert service.include_followers(GROUP) is True
    assert service.get_by_group_id(GROUP).requests.include_followers is True


def test_read_failure_or_bad_value_fails_open(collection):
    collection.docs.append({"_id": ObjectId(), "group_id": GROUP, "requests": {"include_followers": "nope"}})
    assert service.include_followers(GROUP) is True
    with patch.object(collection, "find_one", side_effect=RuntimeError("mongo down")):
        assert service.include_followers(GROUP) is True


def test_put_without_auth_is_401(collection):
    denied = main.HTTPException(status_code=401, detail="no")
    with patch.object(main, "verify_token", side_effect=denied):
        res = AsgiClient(main.app).request("PUT", f"/group-config/{GROUP}/requests", json={"include_followers": False})
    assert res.status_code == 401
    assert collection.docs == []


def test_get_returns_default_requests_block(collection):
    body = service.get_by_group_id(GROUP).toJson()
    assert body["requests"]["include_followers"] is True
    assert body["requests"]["history"] == []


def test_owner_put_false_records_history(collection):
    res = _put(OWNER, False)
    assert res.status_code == 200
    requests_block = res.json()["body"]["requests"]
    assert requests_block["include_followers"] is False
    assert requests_block["updated_by"] == OWNER
    assert requests_block["updated_at"]
    assert len(requests_block["history"]) == 1
    assert requests_block["history"][0]["by"] == OWNER
    assert requests_block["history"][0]["include_followers"] is False
    assert service.include_followers(GROUP) is False


def test_history_is_append_only(collection):
    _put(OWNER, False)
    res = _put(OWNER, True)
    history = res.json()["body"]["requests"]["history"]
    assert [h["include_followers"] for h in history] == [False, True]


def test_non_owner_gets_403_and_nothing_is_written(collection):
    res = _put(SELLER, False)
    assert res.status_code == 403
    assert collection.docs == []


def test_other_sections_do_not_wipe_requests_and_vice_versa(collection):
    _put(OWNER, False)
    service.upsert_armadoras(GROUP, ArmadorasConfigUpdate(is_exclusive=True, selected=[]))
    config = service.get_by_group_id(GROUP)
    assert config.requests.include_followers is False
    assert config.armadoras.is_exclusive is True
    _put(OWNER, True)
    config = service.get_by_group_id(GROUP)
    assert config.armadoras.is_exclusive is True
    assert config.requests.include_followers is True
