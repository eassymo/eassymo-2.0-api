import json
from pathlib import Path
from unittest.mock import MagicMock

from app.authz.grant_keys import ALL_KEYS
from app.repositories import GrantRepository

CATALOG = Path(__file__).resolve().parents[1] / "scripts" / "data" / "grants_catalog.json"


def _catalog():
    return json.loads(CATALOG.read_text(encoding="utf-8"))


def test_all_keys_match_catalog_json():
    catalog = _catalog()
    assert len(catalog) == 65
    assert ALL_KEYS == frozenset(g["key"] for g in catalog)


def test_actividad_grants_in_catalog():
    by_key = {g["key"]: g for g in _catalog()}
    rv = by_key["reports.view"]
    assert rv["name"] == "Ver actividad"
    assert rv["description"] == "Abrir Actividad (resumen, historial y búsqueda)"
    assert rv["frame_ref"] == "SCC.R.2"

    expected_new = {
        "reports.view_all": None,
        "reports.view_amounts": None,
        "reports.view_market": "SCC.R.2.M",
        "reports.view_commissioner": None,
        "reports.view_callcenter": None,
    }
    for key, frame_ref in expected_new.items():
        entry = by_key[key]
        assert entry["area"] == "Precios y reportes"
        assert entry["type"] == "visibility"
        assert entry["pov"] == "ambos"
        assert entry["implemented"] is True
        assert entry["active"] is True
        assert entry["frame_ref"] == frame_ref


def test_upsert_missing_inserts_only_new_keys():
    coll = MagicMock()
    coll.find.return_value = [{"key": "offers.accept"}]
    docs = [
        {"key": "offers.accept", "name": "edited elsewhere"},
        {"key": "offers.create", "name": "Crear Ofertas"},
    ]
    inserted = GrantRepository.upsert_missing(docs, collection=coll)
    assert inserted == 1
    (args, _), = coll.insert_many.call_args_list
    assert [d["key"] for d in args[0]] == ["offers.create"]


def test_upsert_missing_noop_when_all_present():
    coll = MagicMock()
    coll.find.return_value = [{"key": "offers.accept"}]
    assert GrantRepository.upsert_missing([{"key": "offers.accept"}], collection=coll) == 0
    coll.insert_many.assert_not_called()


def test_active_keys_reads_only_active():
    coll = MagicMock()
    coll.find.return_value = [{"key": "a"}, {"key": "b"}]
    assert GrantRepository.active_keys(collection=coll) == {"a", "b"}
    assert coll.find.call_args[0][0] == {"active": {"$ne": False}}


def test_manage_vehicles_points_at_a_frame_that_exists():
    frames = json.loads((CATALOG.parent / "frames_catalog.json").read_text(encoding="utf-8"))
    codes = {f["code"] for f in (frames["frames"] if isinstance(frames, dict) else frames)}
    grant = next(g for g in _catalog() if g["key"] == "store.manage_vehicles")
    assert grant["frame_ref"] == "C.N3.S1.G1"
    assert grant["frame_ref"] in codes
