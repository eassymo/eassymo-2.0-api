import sys
from unittest.mock import MagicMock

sys.modules.setdefault("app.config.database", MagicMock())

from bson import ObjectId

from scripts import grant_actividad_to_roles as mig


class FakeColl:
    def __init__(self, docs=None):
        self.docs = [{"_id": ObjectId(), **d} for d in (docs or [])]

    @staticmethod
    def _match(doc, filters):
        for k, v in filters.items():
            if isinstance(v, dict) and "$in" in v:
                if doc.get(k) not in v["$in"]:
                    return False
            elif doc.get(k) != v:
                return False
        return True

    def find(self, filters=None, projection=None):
        return [dict(d) for d in self.docs if self._match(d, filters or {})]

    def find_one(self, filters=None, projection=None):
        found = self.find(filters)
        return found[0] if found else None

    def update_one(self, filters, update, upsert=False):
        for d in self.docs:
            if self._match(d, filters):
                if "$set" in update:
                    d.update(update["$set"])
                if "$addToSet" in update:
                    for field, spec in update["$addToSet"].items():
                        lst = d.setdefault(field, [])
                        values = spec["$each"] if isinstance(spec, dict) and "$each" in spec else [spec]
                        for val in values:
                            if val not in lst:
                                lst.append(val)
                return


def _db(grants=None, roles=None):
    return {
        "grants": FakeColl(
            grants
            if grants is not None
            else [
                {
                    "key": "reports.view",
                    "name": "Ver reportes",
                    "description": "Ver transacciones, métricas y reputación",
                    "frame_ref": None,
                }
            ]
        ),
        "Roles": FakeColl(roles or []),
    }


def test_plan_updates_legacy_reports_view_metadata_only_when_legacy():
    db = _db()
    p = mig.plan(db)
    assert p["grant_update"] == {
        "name": "Ver actividad",
        "description": "Abrir Actividad (resumen, historial y búsqueda)",
        "frame_ref": "SCC.R.2",
    }

    # Custom super-admin edits are respected and never overwritten.
    db_custom = _db(
        grants=[
            {
                "key": "reports.view",
                "name": "Mi etiqueta custom",
                "description": "Descripción custom",
                "frame_ref": "SCC.R.2",
            }
        ]
    )
    assert mig.plan(db_custom)["grant_update"] is None


def test_plan_and_apply_grants_per_template_and_legacy_role():
    roles = [
        {"value": "tpl.v.admin", "grants": ["offers.create", "reports.view"]},
        {"value": "tpl.c.admin", "grants": ["requests.create", "reports.view"]},
        {"value": "tpl.c.admin_privado", "grants": ["requests.create", "reports.view"]},
        {"value": "tpl.c.gestor", "grants": ["requests.create", "reports.view"]},
        {"value": "tpl.v.vendedor", "grants": ["offers.create"]},
        {"value": "tpl.c.comprador", "grants": ["requests.create"]},
        {"value": "tpl.v.repartidor", "grants": ["deliveries.perform"]},
        {"value": "tpl.v.mecanico", "grants": ["offers.create"]},
        {"value": "tpl.c.almacenista", "grants": ["orders.receive"]},
        {"value": 212, "grants": ["reports.view", "whatsapp.create_draft"]},
        {"value": "214", "grants": ["reports.view", "custom.owner_grant"]},
        {"value": "legacy_member", "grants": ["reports.view"]},
        {"value": "215", "grants": ["deliveries.perform"]},
        {"value": "322", "name": "Unmigrated role without grants list"},
    ]
    db = _db(roles=roles)
    p = mig.plan(db)
    by_val = {str(item["value"]): item["add_grants"] for item in p["role_updates"]}

    for admin_tpl in ("tpl.v.admin", "tpl.c.admin", "tpl.c.admin_privado", "tpl.c.gestor"):
        assert set(by_val[admin_tpl]) == {
            "reports.view_all",
            "reports.view_amounts",
            "reports.view_market",
            "reports.view_commissioner",
            "reports.view_callcenter",
        }
    assert by_val["tpl.v.vendedor"] == ["reports.view", "reports.view_callcenter"]
    assert by_val["tpl.c.comprador"] == ["reports.view"]
    assert by_val["212"] == ["reports.view_all"]
    assert by_val["214"] == ["reports.view_all"]
    assert by_val["legacy_member"] == ["reports.view_all"]

    assert "tpl.v.repartidor" not in by_val
    assert "tpl.v.mecanico" not in by_val
    assert "tpl.c.almacenista" not in by_val
    assert "215" not in by_val
    assert "322" not in by_val

    res = mig.apply(db, p)
    assert res == {"grants_updated": 1, "roles_updated": 9}

    # Custom owner grant survived and legacy roles did NOT receive amounts/market/commissioner/callcenter.
    r214 = db["Roles"].find_one({"value": "214"})
    assert "custom.owner_grant" in r214["grants"]
    assert "reports.view_all" in r214["grants"]
    assert "reports.view_amounts" not in r214["grants"]
    assert "reports.view_market" not in r214["grants"]

    # Idempotent second run.
    p2 = mig.plan(db)
    assert p2["grant_update"] is None
    assert p2["role_updates"] == []
