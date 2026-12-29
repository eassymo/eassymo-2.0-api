#!/usr/bin/env python3
"""Out-of-band CLI to grant or revoke `super_admin` privileges.

Replaces HTTP `POST /admin/users/{uid}/super-admin` and consolidates
`scripts/set_super_admin.py` + `scripts/grant_super_admin_role.py`.

Usage:
  python -m scripts.manage_super_admin --uid <uid> --grant --actor ian --reason "launch bootstrap"
  python -m scripts.manage_super_admin --email ops@eassymo.mx --revoke --actor ian --reason "offboarding"
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from firebase_admin import auth

SUPER_ADMIN_ROLE = "super_admin"
SYSTEM_GROUP_SENTINEL = "eassymo_system"

ROLE_DOC: Dict[str, Any] = {
    "value": SUPER_ADMIN_ROLE,
    "description": "Super Admin",
    "all_grants": True,
    "grants": [],
    "pov": "ambos",
    "entity_types": [],
    "function": "admin",
    "assignable_by_group_admins": False,
    "active": True,
    "is_system": True,
    "display": False,
}


def _resolve_service_account_path(path: str) -> str:
    candidate = os.path.abspath(os.path.expanduser(path))
    if os.path.isfile(candidate):
        return candidate
    if not candidate.endswith(".json") and os.path.isfile(candidate + ".json"):
        return candidate + ".json"
    raise FileNotFoundError(f"Service account file not found: {path}")


def _init_firebase(service_account_path: Optional[str] = None) -> None:
    import firebase_admin
    from firebase_admin import credentials

    if firebase_admin._apps:
        return

    if service_account_path:
        resolved = _resolve_service_account_path(service_account_path)
        cred = credentials.Certificate(resolved)
        firebase_admin.initialize_app(cred)
        return

    import app.utils.firebase_admin  # noqa: F401


def _normalize_phone(phone: str) -> str:
    cleaned = phone.strip().replace(" ", "").replace("-", "")
    if not cleaned.startswith("+"):
        cleaned = f"+{cleaned}"
    return cleaned


def _resolve_uid(
    email: Optional[str], phone: Optional[str], uid: Optional[str]
) -> str:
    if uid:
        return uid.strip()
    if email:
        return auth.get_user_by_email(email.strip()).uid
    if phone:
        return auth.get_user_by_phone_number(_normalize_phone(phone)).uid
    raise ValueError("Provide --uid, --email, or --phone")


def user_group_ids(db: Any, uid: str) -> List[str]:
    groups = {
        str(g["_id"])
        for g in db["groups"].find(
            {"$or": [{"owner": uid}, {"users": uid}]}, {"_id": 1}
        )
    }
    for user in db["Users"].find({"uid": uid}, {"groups": 1}):
        for g in user.get("groups") or []:
            groups.add(str(g.get("_id", g)) if isinstance(g, dict) else str(g))
    return sorted(g for g in groups if g)


def execute_super_admin_change(
    db: Any,
    *,
    target_uid: str,
    grant: bool,
    actor: str,
    reason: str,
    dry_run: bool = False,
) -> Dict[str, Any]:
    clean_actor = (actor or "").strip()
    clean_reason = (reason or "").strip()
    clean_uid = (target_uid or "").strip()
    if not clean_uid:
        raise ValueError("target_uid is required")
    if not clean_actor:
        raise ValueError("actor is required")
    if not clean_reason:
        raise ValueError("reason is required")

    groups = user_group_ids(db, clean_uid)
    target_groups = groups if groups else [SYSTEM_GROUP_SENTINEL]

    summary: Dict[str, Any] = {
        "uid": clean_uid,
        "super_admin": bool(grant),
        "actor": f"cli:{clean_actor}",
        "reason": clean_reason,
        "groups": target_groups if grant else groups,
        "dry_run": bool(dry_run),
    }

    if dry_run:
        return summary

    now = datetime.now(timezone.utc)
    fb_user = auth.get_user(clean_uid)
    claims = dict(fb_user.custom_claims or {})
    if grant:
        claims["super_admin"] = True
    else:
        claims.pop("super_admin", None)

    auth.set_custom_user_claims(clean_uid, claims or None)
    auth.revoke_refresh_tokens(clean_uid)

    db["Users"].update_one(
        {"uid": clean_uid},
        {"$set": {"super_admin": bool(grant), "updated_at": now}},
    )

    if grant:
        db["Roles"].update_one(
            {"value": SUPER_ADMIN_ROLE},
            {
                "$set": {
                    **ROLE_DOC,
                    "updated_at": now,
                    "updated_by": f"cli:{clean_actor}",
                }
            },
            upsert=True,
        )
        existing_active = {
            str(r["group"])
            for r in db["UserRoles"].find(
                {"user_uid": clean_uid, "role": SUPER_ADMIN_ROLE, "active": True},
                {"group": 1},
            )
        }
        new_rows = [
            {
                "user_uid": clean_uid,
                "group": g,
                "role": SUPER_ADMIN_ROLE,
                "active": True,
                "created_at": now,
            }
            for g in target_groups
            if g not in existing_active
        ]
        if new_rows:
            db["UserRoles"].insert_many(new_rows)
        summary["roles_added"] = [r["group"] for r in new_rows]
    else:
        res = db["UserRoles"].update_many(
            {"user_uid": clean_uid, "role": SUPER_ADMIN_ROLE, "active": True},
            {"$set": {"active": False, "updated_at": now}},
        )
        summary["roles_deactivated"] = getattr(res, "modified_count", 0)

    db["AdminAuditLog"].insert_one(
        {
            "admin_uid": f"cli:{clean_actor}",
            "action": "grant_super_admin" if grant else "revoke_super_admin",
            "entity_type": "user",
            "entity_id": clean_uid,
            "payload": {
                "grant": bool(grant),
                "reason": clean_reason,
                "groups": target_groups if grant else groups,
            },
            "created_at": now,
        }
    )

    return summary


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Grant or revoke super_admin claim and sync Users/Roles/UserRoles with audit logging."
    )
    parser.add_argument("--service-account", help="Path to Firebase service account JSON")
    parser.add_argument("--uid", help="Firebase user uid")
    parser.add_argument("--email", help="Firebase user email")
    parser.add_argument("--phone", help="Firebase user phone in E.164 format")
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--grant", action="store_true", help="Grant super_admin")
    action.add_argument("--revoke", action="store_true", help="Revoke super_admin")
    parser.add_argument("--actor", required=True, help="Operator performing the change")
    parser.add_argument("--reason", required=True, help="Non-empty audit reason")
    parser.add_argument("--dry-run", action="store_true", help="Preview without writing")
    args = parser.parse_args()

    if not (args.uid or args.email or args.phone):
        parser.error("Provide one of --uid, --email, or --phone")
    if not args.reason.strip():
        parser.error("--reason must be non-empty")

    _init_firebase(args.service_account)
    target_uid = _resolve_uid(args.email, args.phone, args.uid)

    from app.config import database

    result = execute_super_admin_change(
        database.db,
        target_uid=target_uid,
        grant=bool(args.grant),
        actor=args.actor,
        reason=args.reason,
        dry_run=bool(args.dry_run),
    )
    print(result)


if __name__ == "__main__":
    main()
