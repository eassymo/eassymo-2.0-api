import csv
from datetime import datetime, timezone
from unittest.mock import patch

import pytest

from scripts.whatsapp_transcript_shadow_report import (
    CSV_COLUMNS,
    _csv_safe,
    build_shadow_report_row,
    main,
)


def test_csv_safe_escapes_formula_prefixes():
    assert _csv_safe("=SUM(A1:A2)") == "'=SUM(A1:A2)"
    assert _csv_safe("+5217779313704") == "'+5217779313704"
    assert _csv_safe("-100") == "'-100"
    assert _csv_safe("@cmd") == "'@cmd"
    assert _csv_safe("\tcmd") == "'\tcmd"
    assert _csv_safe("\rcmd") == "'\rcmd"
    assert _csv_safe("Jetta 2015") == "Jetta 2015"
    assert _csv_safe(None) == ""


def test_build_shadow_report_row_joins_folio_and_inbound_texts():
    shadow = {
        "created_at": datetime(2026, 12, 28, 15, 30, tzinfo=timezone.utc),
        "group_id": "g1",
        "burst_id": "b1",
        "folio_id": "f1",
        "seconds": 18.2,
        "cut": True,
        "provider": "groq",
        "text": "=HYPERLINK('http://evil') balatas",
    }
    folio = {
        "vehicle": {"year": "2015", "maker": "Volkswagen", "model": "Jetta"},
        "pieces": [{"name": "balatas delanteras"}, {"tipoParteDescripcion": "discos"}],
    }
    inbound_docs = [
        {"direction": "inbound", "body": "+hola necesito"},
        {"direction": "inbound", "body": "balatas para jetta"},
        {"direction": "outbound", "body": "Borrador listo"},
        {"direction": "inbound", "body": ""},
    ]

    row = build_shadow_report_row(shadow, folio, inbound_docs)

    assert list(row.keys()) == CSV_COLUMNS
    assert row["created_at"] == "2026-12-28T15:30:00+00:00"
    assert row["group_id"] == "g1"
    assert row["burst_id"] == "b1"
    assert row["folio_id"] == "f1"
    assert row["seconds"] == 18.2
    assert row["cut"] is True
    assert row["provider"] == "groq"
    assert row["transcript"] == "'=HYPERLINK('http://evil') balatas"
    assert row["vehicle"] == "2015 Volkswagen Jetta"
    assert row["pieces"] == "balatas delanteras; discos"
    assert row["inbound_texts"] == "'+hola necesito | balatas para jetta"


def test_build_shadow_report_row_handles_missing_folio_and_inbound():
    row = build_shadow_report_row(
        {"burst_id": "b2", "text": "hola"},
        None,
        [],
    )
    assert row["folio_id"] == ""
    assert row["vehicle"] == ""
    assert row["pieces"] == ""
    assert row["inbound_texts"] == ""
    assert row["cut"] is False


def test_main_writes_csv_with_headers(tmp_path):
    out_file = tmp_path / "shadow.csv"
    shadow_doc = {
        "created_at": datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc),
        "group_id": "g1",
        "burst_id": "b1",
        "folio_id": "f1",
        "seconds": 7.5,
        "cut": False,
        "provider": "groq",
        "text": "@formula balatas",
    }
    folio_doc = {
        "vehicle": {"year": "2018", "maker": "Nissan", "model": "Versa"},
        "pieces": [{"name": "filtro de aire"}],
    }
    fake_cursor = MagicListCursor(
        [{"direction": "inbound", "body": "versa 2018 filtro"}]
    )

    with (
        patch("scripts.whatsapp_transcript_shadow_report.shadow_repo") as mock_shadow,
        patch("scripts.whatsapp_transcript_shadow_report.folio_repo") as mock_folio,
        patch("scripts.whatsapp_transcript_shadow_report.inbound_repo") as mock_inbound,
    ):
        mock_shadow.list_since.return_value = [shadow_doc]
        mock_folio.find_by_id.return_value = folio_doc
        mock_inbound._col.return_value.find.return_value = fake_cursor

        main(["--since", "2026-12-20", "--out", str(out_file)])

    with out_file.open(encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))

    assert len(rows) == 1
    assert rows[0]["transcript"] == "'@formula balatas"
    assert rows[0]["vehicle"] == "2018 Nissan Versa"
    assert rows[0]["pieces"] == "filtro de aire"
    assert rows[0]["inbound_texts"] == "versa 2018 filtro"


@pytest.mark.parametrize("bad_text", ["\n=cmd", " =SUM(A1:A2)", "  +1", "\t@foo"])
def test_csv_safe_neutralizes_leading_newline_and_whitespace_formulas(bad_text):
    row = build_shadow_report_row({"burst_id": "b3", "text": bad_text}, None, [])
    assert row["transcript"].startswith("'")


class MagicListCursor(list):
    def sort(self, *_args, **_kwargs):
        return self
