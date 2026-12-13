"""Create path budget: reads and writes per send do not grow with sellers; commissioner side loop is gone."""
from contextlib import ExitStack
from unittest.mock import MagicMock, patch

import pytest

from app.schemas.PartRequest import PartRequest
from app.services import PartRequestService as prs
from app.services import SellerReachService as reach
from tests.test_seller_reach_create import FakeReachRepo, NOW


def _request(n_parts, n_sellers, commissioner_group=None):
    return PartRequest(
        creatorGroup="buyer-g",
        creatorUser="buyer-u",
        vehicleId="veh-1",
        subscribedSellers=[f"s{i}" for i in range(n_sellers)],
        subscribedFollowers=[],
        partList=[{"name": f"part-{i}"} for i in range(n_parts)],
        fulfillment_type="pickup",
        status="Created",
        commissioner_group=commissioner_group,
    )


class Budget:
    """Fake edges with call counters; the compatibility services run for real."""

    def __init__(self, commissioner_ids=()):
        self.commissioner_ids = list(commissioner_ids)
        self.inserted = []
        self.find_by_group_ids = MagicMock(return_value={})
        self.limits_for = MagicMock(side_effect=reach.limits_for)
        self.insert_many = MagicMock(side_effect=lambda docs: self.inserted.extend(docs))
        self.insert = MagicMock()
        self.fanout = MagicMock()
        self.send_notification = MagicMock()
        self.notification_create = MagicMock()

    def __enter__(self):
        self.stack = ExitStack()
        p = self.stack.enter_context
        p(patch.object(reach, "repo", FakeReachRepo(wide_per_day=5)))
        p(patch.object(reach, "limits_for", self.limits_for))
        p(patch("app.repositories.GroupConfigRepository.find_by_group_ids", self.find_by_group_ids))
        p(patch.object(prs.groupCarRepository, "find_by_id", return_value=None))
        p(patch.object(prs.groupRepository, "find_by_id", return_value=None))
        p(patch.object(prs, "_commissioner_reach", return_value=list(self.commissioner_ids)))
        p(patch.object(prs, "expand_subscribed_sellers_with_accepted_comisionados", side_effect=lambda s, c=None: list(s)))
        p(patch.object(prs.partRequestRepository, "insert_many", self.insert_many))
        p(patch.object(prs.partRequestRepository, "insert", self.insert))
        p(patch.object(prs.partRequestRepository, "find",
                       side_effect=lambda flt, proj: [d for d in self.inserted if d["_id"] in flt["_id"]["$in"]]))
        p(patch.object(prs.partRequestRepository, "delete_by_ids"))
        p(patch("app.services.notification_fanout.fanout_part_request_created", self.fanout))
        p(patch.object(prs.chatRepository, "insert_missing_for_requests", return_value=0))
        p(patch.object(prs.chatRepository, "delete_by_request_ids"))
        p(patch("app.utils.notifications.send_notification", self.send_notification))
        p(patch("app.services.NotificationService.create", self.notification_create))
        p(patch.object(prs, "_now", return_value=NOW))
        p(patch.object(prs.GroupConfigService, "include_followers", return_value=True))
        return self

    def __exit__(self, *exc):
        return self.stack.__exit__(*exc)


def _counts(b):
    return (b.find_by_group_ids.call_count, b.limits_for.call_count,
            b.insert_many.call_count, b.insert.call_count)


def test_create_budget_constant_in_sellers():
    with Budget() as wide:
        prs.insert(_request(5, 40))
    with Budget() as narrow:
        prs.insert(_request(5, 4))
    assert _counts(wide) == _counts(narrow) == (1, 1, 1, 0)


def test_commissioner_create_sends_no_per_user_notices():
    with Budget(commissioner_ids=["near-1", "near-2"]) as b:
        prs.insert(_request(2, 3, commissioner_group="comm-g"), user_token="tok")
    b.send_notification.assert_not_called()
    b.notification_create.assert_not_called()
    parts = b.fanout.call_args.kwargs["part_requests"]
    assert len(parts) == 2
    for part in parts:
        assert {"near-1", "near-2"} <= set(part["subscribedSellers"])


def test_commissioner_far_store_gets_nothing():
    # _commissioner_reach only returns stores within 500 m; "far" is not returned.
    with Budget(commissioner_ids=["near-1"]) as b:
        prs.insert(_request(2, 3, commissioner_group="comm-g"), user_token="tok")
    for part in b.fanout.call_args.kwargs["part_requests"]:
        assert "far-1" not in part["subscribedSellers"]
    b.send_notification.assert_not_called()


def test_commissioner_reach_returns_store_ids_only_and_skips_user_lookup():
    from types import SimpleNamespace
    near = SimpleNamespace(id="near-1")
    with patch.object(prs, "__find_commissioner_group_connections",
                      return_value={"commissioner_groups_from_lists": [near]}):
        assert prs._commissioner_reach("buyer-g", "comm-g") == ["near-1"]
    assert prs._commissioner_reach("buyer-g", None) == []
    with patch.object(prs.groupRepository, "find_by_id", return_value={"_id": "buyer-g", "name": "Buyer", "location": {"type": "Point", "coordinates": [0, 0]}}), \
         patch.object(prs.listRepository, "find_all_groups_in_user_lists", return_value=[{"all_groups": ["near-1", "far-1"]}]), \
         patch.object(prs.groupRepository, "find_within_radius", return_value=[]), \
         patch.object(prs.groupService, "find_users_by_groups_ids_v2") as users:
        prs._commissioner_reach("buyer-g", "comm-g")
    users.assert_not_called()
