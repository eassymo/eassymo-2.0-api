from types import SimpleNamespace
from unittest.mock import patch

import pytest
from bson import ObjectId

from app.dependencies import group_auth
from app.services import AccessAdminService, authz
from scripts import perf_parity_legacy as legacy

GID = str(ObjectId())
ACTIVE = {"offers.create", "team.view", "reports.view", "eassymo.uom", "vehicles.manage"}
ROLES = {
    "adm": {"value": "adm", "grants": ["offers.create", "team.view", "eassymo.uom"]},
    "sup": {"value": "sup", "all_grants": True, "grants": []},
    "212": {"value": "212"},  # legacy role without a `grants` field
    "off": {"value": "off", "grants": ["reports.view"], "active": False},
}


class Db:
    """Counts every Mongo-facing call the permission check makes."""

    def __init__(self, group=None, user_groups=(), role_values=(), grants=ACTIVE):
        self.group = group
        self.user_groups = list(user_groups)
        self.role_values = list(role_values)
        self.grants = set(grants)
        self.calls = {"group": 0, "active_keys": 0, "user_roles": 0, "roles": 0}

    def find_group(self, *_a, **_k):
        self.calls["group"] += 1
        return self.group

    def active_keys(self):
        self.calls["active_keys"] += 1
        return set(self.grants)

    def user_roles(self, _filters):
        self.calls["user_roles"] += 1
        return [SimpleNamespace(role=v) for v in self.role_values]

    def roles(self, values):
        self.calls["roles"] += 1
        return [ROLES[v] for v in values if v in ROLES]


@pytest.fixture(autouse=True)
def clean_caches():
    authz.invalidate_caches()
    yield
    authz.invalidate_caches()


def install(db):
    stack = [
        patch.object(group_auth.groupRepository, "find_by_id", side_effect=db.find_group),
        patch.object(group_auth.userRepository, "find_one",
                     side_effect=lambda f: {"groups": db.user_groups} if db.user_groups else None),
        patch.object(group_auth.userRolesRepository, "find", side_effect=db.user_roles),
        patch.object(authz.GrantRepository, "active_keys", side_effect=db.active_keys),
        patch.object(authz.GrantRepository, "find", side_effect=lambda f: [{"key": "x"}] if db.grants else []),
        patch.object(authz.RolesRepository, "find_by_values", side_effect=db.roles),
        patch.object(authz.userRolesRepository, "find", side_effect=db.user_roles),
    ]
    for p in stack:
        p.start()
    return stack


@pytest.fixture
def mongo():
    started = []

    def make(**kwargs):
        db = Db(**kwargs)
        started.extend(install(db))
        return db

    yield make
    for p in started:
        p.stop()


def test_effective_grants_reads_group_once(mongo):
    db = mongo(group={"owner": "o", "users": ["u"]}, role_values=["adm"])
    authz.effective_grants("u", GID)
    assert db.calls["group"] == 1


def test_catalog_cached_within_ttl(mongo):
    db = mongo(group={"owner": "o", "users": ["u", "v"]})
    authz.effective_grants("u", GID)
    authz.effective_grants("v", GID)
    assert db.calls["active_keys"] == 1


def test_catalog_refreshes_after_ttl(mongo):
    db = mongo(group={"owner": "o", "users": ["u"]})
    with patch.object(authz.time, "monotonic", return_value=1000.0):
        authz.effective_grants("u", GID)
    with patch.object(authz.time, "monotonic", return_value=1000.0 + authz.CATALOG_TTL_SECONDS + 1):
        authz.effective_grants("u", GID)
    assert db.calls["active_keys"] == 2


def test_roles_cached_but_user_roles_and_group_never(mongo):
    db = mongo(group={"owner": "o", "users": ["u"]}, role_values=["adm"])
    authz.effective_grants("u", GID)
    authz.effective_grants("u", GID)
    assert db.calls["roles"] == 1
    assert db.calls["user_roles"] == 2
    assert db.calls["group"] == 2


def test_membership_change_is_immediate(mongo):
    db = mongo(group={"owner": "o", "users": ["u"]}, role_values=["adm"])
    assert "offers.create" in authz.effective_grants("u", GID)
    db.group = {"owner": "o", "users": []}
    db.role_values = []
    assert authz.effective_grants("u", GID) == frozenset()


def test_invalidate_after_grant_write(mongo):
    db = mongo(group={"owner": "o", "users": ["u"]}, role_values=["adm"])
    authz.effective_grants("u", GID)
    with patch.object(AccessAdminService, "_db") as fake_db, patch.object(AccessAdminService, "_log"), \
         patch.object(AccessAdminService, "_clean", side_effect=lambda d: d):
        coll = fake_db.return_value.__getitem__.return_value
        coll.find_one.return_value = {"key": "offers.create"}
        AccessAdminService.update_grant("admin", "offers.create", {"active": False})
    authz.effective_grants("u", GID)
    assert db.calls["active_keys"] == 2
    assert db.calls["roles"] == 2


def test_invalidate_after_role_write(mongo):
    db = mongo(group={"owner": "o", "users": ["u"]}, role_values=["adm"])
    authz.effective_grants("u", GID)
    with patch.object(AccessAdminService, "_db") as fake_db, patch.object(AccessAdminService, "_log"), \
         patch.object(AccessAdminService, "_role_or_404", return_value={"_id": 1, "value": "adm", "grants": []}), \
         patch.object(AccessAdminService, "_validate_role", return_value={"grants": ["team.view"]}), \
         patch.object(AccessAdminService, "_active_holders", return_value=[]), \
         patch.object(AccessAdminService, "_with_counts", side_effect=lambda d, c: d):
        fake_db.return_value.__getitem__.return_value.find_one.return_value = {}
        AccessAdminService.update_role("admin", "adm", {"grants": ["team.view"]})
    authz.effective_grants("u", GID)
    assert db.calls["roles"] == 2


SCENARIOS = {
    "owner": ("o", dict(group={"owner": "o", "users": []})),
    "super_admin": ("u", dict(group={"owner": "o", "users": ["u"]}, role_values=["sup"])),
    "legacy_role_without_grants": ("u", dict(group={"owner": "o", "users": ["u"]}, role_values=["212"])),
    "role_with_grants": ("u", dict(group={"owner": "o", "users": ["u"]}, role_values=["adm", "off"])),
    "inactive_role_only": ("u", dict(group={"owner": "o", "users": ["u"]}, role_values=["off"])),
    "member_without_roles": ("u", dict(group={"owner": "o", "users": ["u"]})),
    "member_by_user_groups": ("u", dict(group={"owner": "o", "users": []}, user_groups=[GID], role_values=["adm"])),
    "member_by_role_only": ("u", dict(group=None, role_values=["adm"])),
    "non_member": ("x", dict(group={"owner": "o", "users": ["u"]})),
    "missing_group_doc": ("x", dict(group=None)),
    "empty_catalog_falls_back": ("o", dict(group={"owner": "o", "users": []}, grants=())),
    "super_admin_empty_catalog": ("u", dict(group={"owner": "o", "users": ["u"]}, role_values=["sup"], grants=())),
}


@pytest.mark.parametrize("name", list(SCENARIOS))
def test_grants_unchanged_matrix(mongo, name):
    uid, kwargs = SCENARIOS[name]
    mongo(**kwargs)
    assert authz._compute(uid, GID) == legacy._compute_legacy(uid, GID)


def test_grants_unchanged_invalid_group_id(mongo):
    from bson.errors import InvalidId

    mongo(group=None)
    with patch.object(group_auth.groupRepository, "find_by_id", side_effect=InvalidId("bad")):
        assert authz._compute("u", "not-an-id") == legacy._compute_legacy("u", "not-an-id") == frozenset()


def test_group_doc_argument_skips_the_read():
    with patch.object(group_auth.groupRepository, "find_by_id") as find:
        doc = {"owner": "o", "users": ["u"]}
        assert group_auth.user_belongs_to_group("u", GID, group_doc=doc) is True
        assert group_auth.is_group_owner("o", GID, group_doc=doc) is True
        assert group_auth.is_group_owner("u", GID, group_doc=doc) is False
        find.assert_not_called()


def test_read_started_before_invalidation_is_not_cached(mongo):
    db = mongo(group={"owner": "o", "users": ["u"]}, role_values=["adm"])
    original = db.roles

    def roles_then_admin_write(values):
        found = original(values)
        authz.invalidate_caches()  # an admin write lands between the read and the store
        return found

    with patch.object(authz.RolesRepository, "find_by_values", side_effect=roles_then_admin_write):
        authz.effective_grants("u", GID)
    assert authz._roles_cache == {}

    def active_then_admin_write():
        found = db.active_keys()
        authz.invalidate_caches()
        return found

    with patch.object(authz.GrantRepository, "active_keys", side_effect=active_then_admin_write):
        authz.effective_grants("u", GID)
    assert authz._catalog_cache is None
