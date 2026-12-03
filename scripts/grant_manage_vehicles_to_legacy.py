"""Give store.manage_vehicles to the legacy roles that keep today's full access (Garage design 11).

scripts/data/role_templates.json already lists it for legacy.standard and legacy.with_wa_draft (new installs and
the legacy_grants() safety net). This adds it to existing Roles documents of those values that already have a
`grants` list (migrate_roles_to_grants never overwrites those). 215 (Repartidor) and templates stay as they are.

Usage:
  python -m scripts.grant_manage_vehicles_to_legacy            # dry run: reads only
  python -m scripts.grant_manage_vehicles_to_legacy --apply    # writes
"""
import argparse
from datetime import datetime, timezone

from app.authz.legacy_roles import LEGACY_VALUE_TO_SET
from app.repositories.RolesRepository import value_variants

GRANT = "store.manage_vehicles"
LEGACY_MEMBER = "legacy_member"  # 'Miembro (legado)' carries the legacy.standard set
_SETS = {"legacy.standard", "legacy.with_wa_draft"}
TARGET_VALUES = tuple(sorted(v for v, s in LEGACY_VALUE_TO_SET.items() if s in _SETS)) + (LEGACY_MEMBER,)


def plan_role_updates(roles):
    """Roles of the target values that have a grants list without GRANT."""
    wanted = {str(v) for v in value_variants(TARGET_VALUES)}
    return [r for r in roles
            if str(r.get("value")) in wanted
            and isinstance(r.get("grants"), list) and GRANT not in r["grants"]]


def apply(db, roles):
    now = datetime.now(timezone.utc)
    for r in roles:
        db["Roles"].update_one(
            {"_id": r["_id"]},
            {"$addToSet": {"grants": GRANT}, "$set": {"updated_at": now, "updated_by": "migration"}},
        )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true", help="report only (this is the default)")
    parser.add_argument("--apply", action="store_true", help="write changes")
    args = parser.parse_args()

    from app.config import database
    db = database.db
    all_roles = list(db["Roles"].find({"value": {"$in": value_variants(TARGET_VALUES)}},
                                      {"value": 1, "grants": 1}))
    roles = plan_role_updates(all_roles)
    print(f"Legacy Roles found: {len(all_roles)}; with a grants list: "
          f"{sum(isinstance(r.get('grants'), list) for r in all_roles)}; to update: {len(roles)}")
    for r in roles:
        print(f"  role value={r['value']} id={r['_id']}")
    if args.apply and not args.dry_run:
        apply(db, roles)
        print("Applied.")
    else:
        print("Dry run: nothing written. Re-run with --apply to write.")


if __name__ == "__main__":
    main()
