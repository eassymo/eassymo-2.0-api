"""Read-only parity check: the rewritten read paths against their frozen pre-change copies on the database in .env.

  .venv/bin/python -m scripts.check_perf_parity --offers --unread

Each flag runs one check over real data and prints every difference. Exits 1 when there is any, 0 otherwise.
Nothing is written. Add a check by writing a `check_<name>() -> list[str]` and registering it in CHECKS.
"""
import argparse
import sys
from typing import Callable, Dict, List

from app.config import database


def _outcome(fn, *args):
    """The function's result, or ('raised', type name) so two versions that fail alike still compare equal."""
    try:
        return fn(*args)
    except Exception as exc:  # noqa: BLE001 - a raised error is part of the behaviour being compared
        return ("raised", type(exc).__name__)


def check_offers() -> List[str]:
    """/offer/offers-by-groups: the batched version against the per-store one, for every PartRequest."""
    from app.services.OfferService import find_request_offers_by_groups
    from scripts.perf_parity_legacy import find_request_offers_by_groups_legacy

    differences = []
    checked = 0
    for doc in database.db["PartRequests"].find({}, {"_id": 1}):
        request_id = str(doc["_id"])
        checked += 1
        new = _outcome(find_request_offers_by_groups, request_id)
        old = _outcome(find_request_offers_by_groups_legacy, request_id)
        if new != old:
            differences.append(f"offers: request {request_id} differs\n  legacy: {old}\n  new:    {new}")
    print(f"offers: checked {checked} part requests")
    return differences


def _group_uids(group: dict) -> List[str]:
    """Every uid that can act as a member of the group: users, owner and active UserRoles."""
    gid = str(group["_id"])
    uids = dict.fromkeys(str(u) for u in (group.get("users") or []) if u)
    if group.get("owner"):
        uids[str(group["owner"])] = None
    for role in database.db["UserRoles"].find({"group": gid, "active": True}, {"user_uid": 1}):
        if role.get("user_uid"):
            uids[str(role["user_uid"])] = None
    return list(uids)


def check_unread() -> List[str]:
    """/chat/unread-summary and /chat/to-be-read: the count done in MongoDB against the one that loads every message."""
    from app.services.ChatService import to_be_read_v2
    from app.services.ConversationService import unread_summary
    from scripts.perf_parity_legacy import to_be_read_v2_legacy, unread_summary_legacy

    differences = []
    summaries = 0
    to_be_read = 0
    for group in database.db["groups"].find({}, {"users": 1, "owner": 1}):
        gid = str(group["_id"])
        uids = _group_uids(group)
        for uid in uids:
            summaries += 1
            new = _outcome(unread_summary, gid, uid)
            old = _outcome(unread_summary_legacy, gid, uid)
            if new != old:
                differences.append(f"unread-summary: group {gid} uid {uid} differs\n  legacy: {old}\n  new:    {new}")
        request_ids = [str(r["_id"]) for r in database.db["PartRequests"].find(
            {"$or": [{"creatorGroup": gid}, {"subscribedSellers": gid}, {"subscribedFollowers": gid}]}, {"_id": 1})]
        order_ids = [str(o["_id"]) for o in database.db["Orders"].find(
            {"$or": [{"group": gid}, {"offer.group_id": gid}]}, {"_id": 1})]
        for uid in uids:
            for ids, kind in ((request_ids, "request"), (order_ids, "order")):
                if not ids:
                    continue
                to_be_read += 1
                new = _outcome(to_be_read_v2, ids, gid, uid, kind)
                old = _outcome(to_be_read_v2_legacy, ids, gid, uid, kind)
                if new != old:
                    differences.append(f"to-be-read: group {gid} uid {uid} type {kind} differs\n  legacy: {old}\n  new:    {new}")
    print(f"unread: checked {summaries} summaries and {to_be_read} to-be-read lists")
    return differences


CHECKS: Dict[str, Callable[[], List[str]]] = {
    "offers": check_offers,
    "unread": check_unread,
}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    for name in CHECKS:
        parser.add_argument(f"--{name}", action="store_true", help=f"run the {name} check")
    args = parser.parse_args()
    selected = [name for name in CHECKS if getattr(args, name)]
    if not selected:
        parser.error("choose at least one check: " + ", ".join(f"--{n}" for n in CHECKS))

    differences: List[str] = []
    for name in selected:
        differences.extend(CHECKS[name]())
    for line in differences:
        print(line)
    print(f"{len(differences)} differences")
    return 1 if differences else 0


if __name__ == "__main__":
    sys.exit(main())
