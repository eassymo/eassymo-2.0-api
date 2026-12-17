"""Additive migration for Actividad grants & role templates.

1. Updates `grants` collection metadata for `reports.view` when still at legacy values
   ("Ver reportes" -> "Ver actividad", frame_ref="SCC.R.2"), without overwriting custom edits.
2. Additively adds the new `reports.view*` grants (`$addToSet`) to existing `Roles` documents
   that already have a `grants` list for:
   - Templates: tpl.v.admin, tpl.c.admin, tpl.c.admin_privado, tpl.c.gestor,
                tpl.v.vendedor, tpl.c.comprador
   - Legacy roles: legacy.standard ("214", "322", "324", "326", "327"),
                   legacy.with_wa_draft ("212", "213"), and "legacy_member"
   Custom owner edits on those roles are preserved.

Usage:
  python -m scripts.grant_actividad_to_roles            # dry run: reads only
  python -m scripts.grant_actividad_to_roles --apply    # writes
"""
import argparse
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from app.authz import grant_keys as g
from app.authz.legacy_roles import LEGACY_VALUE_TO_SET, role_data
from app.repositories.RolesRepository import value_variants

LEGACY_MEMBER = "legacy_member"

ACTIVIDAD_GRANTS: Tuple[str, ...] = (
    g.REPORTS_VIEW,
    g.REPORTS_VIEW_ALL,
    g.REPORTS_VIEW_AMOUNTS,
    g.REPORTS_VIEW_MARKET,
    g.REPORTS_VIEW_COMMISSIONER,
    g.REPORTS_VIEW_CALLCENTER,
)
_ACTIVIDAD_SET = frozenset(ACTIVIDAD_GRANTS)

LEGACY_REPORTS_VIEW_NAME = "Ver reportes"
LEGACY_REPORTS_VIEW_DESCRIPTION = "Ver transacciones, métricas y reputación"
NEW_REPORTS_VIEW_NAME = "Ver actividad"
NEW_REPORTS_VIEW_DESCRIPTION = "Abrir Actividad (resumen, historial y búsqueda)"
NEW_REPORTS_VIEW_FRAME_REF = "SCC.R.2"

TARGET_TEMPLATES: Tuple[str, ...] = (
    "tpl.v.admin",
    "tpl.c.admin",
    "tpl.c.admin_privado",
    "tpl.c.gestor",
    "tpl.v.vendedor",
    "tpl.c.comprador",
)
_LEGACY_SETS = {"legacy.standard", "legacy.with_wa_draft"}


def expected_grants_by_role_value() -> Dict[str, List[str]]:
    """Map each target role `value` to the ordered list of Actividad grants it should receive."""
    data = role_data()
    out: Dict[str, List[str]] = {}
    for tpl_id in TARGET_TEMPLATES:
        tpl_grants = set(data[tpl_id]["grants"])
        out[tpl_id] = [k for k in ACTIVIDAD_GRANTS if k in tpl_grants]
    for legacy_val, set_id in LEGACY_VALUE_TO_SET.items():
        if set_id in _LEGACY_SETS:
            set_grants = set(data[set_id]["grants"])
            out[legacy_val] = [k for k in ACTIVIDAD_GRANTS if k in set_grants]
    std_grants = set(data["legacy.standard"]["grants"])
    out[LEGACY_MEMBER] = [k for k in ACTIVIDAD_GRANTS if k in std_grants]
    return out


def plan_grant_metadata_update(grants_coll) -> Optional[Dict[str, Any]]:
    """Plan metadata update for `reports.view` when fields are still at legacy defaults."""
    doc = grants_coll.find_one({"key": g.REPORTS_VIEW})
    if not doc:
        return None
    updates: Dict[str, Any] = {}
    if doc.get("name") == LEGACY_REPORTS_VIEW_NAME:
        updates["name"] = NEW_REPORTS_VIEW_NAME
    if doc.get("description") == LEGACY_REPORTS_VIEW_DESCRIPTION:
        updates["description"] = NEW_REPORTS_VIEW_DESCRIPTION
    if doc.get("frame_ref") in (None, ""):
        updates["frame_ref"] = NEW_REPORTS_VIEW_FRAME_REF
    return updates or None


def plan_role_updates(roles: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Return additive `$addToSet` plans for target roles that already carry a `grants` list."""
    by_value = expected_grants_by_role_value()
    planned: List[Dict[str, Any]] = []
    for role in roles:
        grants = role.get("grants")
        if not isinstance(grants, list):
            continue
        val_str = str(role.get("value")).strip()
        expected = by_value.get(val_str)
        if not expected:
            continue
        missing = [k for k in expected if k not in grants]
        if missing:
            planned.append({
                "_id": role["_id"],
                "value": role.get("value"),
                "add_grants": missing,
            })
    return planned


def plan(db) -> Dict[str, Any]:
    """Inspect `grants` and `Roles` and build the idempotent additive migration plan."""
    by_value = expected_grants_by_role_value()
    all_values = value_variants(tuple(by_value.keys()))
    roles = list(db["Roles"].find({"value": {"$in": all_values}}, {"value": 1, "grants": 1}))
    return {
        "grant_update": plan_grant_metadata_update(db["grants"]),
        "role_updates": plan_role_updates(roles),
        "roles_inspected": len(roles),
    }


def apply(db, migration_plan: Dict[str, Any]) -> Dict[str, int]:
    """Execute the planned grant metadata and additive role updates."""
    now = datetime.now(timezone.utc)
    grant_updated = 0
    grant_update = migration_plan.get("grant_update")
    if grant_update:
        db["grants"].update_one(
            {"key": g.REPORTS_VIEW},
            {"$set": {**grant_update, "updated_at": now}},
        )
        grant_updated = 1

    roles_updated = 0
    for item in migration_plan.get("role_updates") or []:
        add_grants = item.get("add_grants") or []
        if not add_grants:
            continue
        db["Roles"].update_one(
            {"_id": item["_id"]},
            {
                "$addToSet": {"grants": {"$each": add_grants}},
                "$set": {"updated_at": now, "updated_by": "migration"},
            },
        )
        roles_updated += 1

    return {"grants_updated": grant_updated, "roles_updated": roles_updated}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true", help="report only (this is the default)")
    parser.add_argument("--apply", action="store_true", help="write changes")
    args = parser.parse_args()

    from app.config import database
    from app.services import authz

    db = database.db
    migration_plan = plan(db)
    print(f"reports.view metadata update: {migration_plan['grant_update'] or 'none (already updated or missing)'}")
    print(
        f"Target Roles inspected: {migration_plan['roles_inspected']}; "
        f"to update: {len(migration_plan['role_updates'])}"
    )
    for item in migration_plan["role_updates"]:
        print(f"  role value={item['value']} id={item['_id']} add={item['add_grants']}")

    if args.apply and not args.dry_run:
        counts = apply(db, migration_plan)
        authz.invalidate_caches()
        print(f"Applied: {counts['grants_updated']} grant doc, {counts['roles_updated']} roles.")
    else:
        print("Dry run: nothing written. Re-run with --apply to write.")


if __name__ == "__main__":
    main()
