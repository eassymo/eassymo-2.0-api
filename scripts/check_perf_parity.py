"""Read-only parity check: the rewritten read paths against their frozen pre-change copies on the database in .env.

  .venv/bin/python -m scripts.check_perf_parity --offers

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


CHECKS: Dict[str, Callable[[], List[str]]] = {
    "offers": check_offers,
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
