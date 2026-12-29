"""Export shadow-mode WhatsApp voice-note transcripts alongside linked folios.

Usage:
    python -m scripts.whatsapp_transcript_shadow_report --since 2026-12-20 --out shadow.csv
"""

import argparse
import csv
from datetime import datetime, timezone
from typing import Any, List, Optional, Sequence

from app.repositories import MostradorFolioRepository as folio_repo
from app.repositories import WhatsappInboundRepository as inbound_repo
from app.repositories import WhatsappTranscriptShadowRepository as shadow_repo

CSV_COLUMNS = [
    "created_at",
    "group_id",
    "burst_id",
    "folio_id",
    "seconds",
    "cut",
    "provider",
    "transcript",
    "vehicle",
    "pieces",
    "inbound_texts",
]

_FORMULA_PREFIXES = ("\n", "=", "+", "-", "@", "\t", "\r")
_FORMULA_CHARS = ("=", "+", "-", "@")


def _csv_safe(value: Any) -> str:
    if value is None:
        return ""
    text = str(value)
    if text and (
        text.startswith(_FORMULA_PREFIXES)
        or text.lstrip(" \t\r\n").startswith(_FORMULA_CHARS)
    ):
        return "'" + text
    return text


def _format_created_at(value: Any) -> str:
    if isinstance(value, datetime):
        dt = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return dt.isoformat()
    return str(value or "")


def _vehicle_label(folio: Optional[dict]) -> str:
    vehicle = (folio or {}).get("vehicle") or {}
    parts = [
        str(vehicle.get(key)).strip()
        for key in ("year", "maker", "model")
        if vehicle.get(key)
    ]
    return " ".join(parts)


def _pieces_label(folio: Optional[dict]) -> str:
    names: List[str] = []
    for piece in (folio or {}).get("pieces") or []:
        name = str(piece.get("name") or piece.get("tipoParteDescripcion") or "").strip()
        if name:
            names.append(name)
    return "; ".join(names)


def _inbound_texts_label(inbound_docs: Sequence[dict]) -> str:
    texts: List[str] = []
    for doc in inbound_docs or []:
        if doc.get("direction") == "outbound":
            continue
        body = str(doc.get("body") or "").strip()
        if body:
            texts.append(body)
    return " | ".join(texts)


def build_shadow_report_row(
    shadow_doc: dict,
    folio: Optional[dict],
    inbound_docs: Sequence[dict],
) -> dict:
    return {
        "created_at": _csv_safe(_format_created_at(shadow_doc.get("created_at"))),
        "group_id": _csv_safe(shadow_doc.get("group_id") or ""),
        "burst_id": _csv_safe(shadow_doc.get("burst_id") or ""),
        "folio_id": _csv_safe(shadow_doc.get("folio_id") or ""),
        "seconds": shadow_doc.get("seconds", ""),
        "cut": bool(shadow_doc.get("cut")),
        "provider": _csv_safe(shadow_doc.get("provider") or ""),
        "transcript": _csv_safe(shadow_doc.get("text") or ""),
        "vehicle": _csv_safe(_vehicle_label(folio)),
        "pieces": _csv_safe(_pieces_label(folio)),
        "inbound_texts": _csv_safe(_inbound_texts_label(inbound_docs)),
    }


def _parse_since(raw: str) -> datetime:
    return datetime.strptime(raw.strip(), "%Y-%m-%d").replace(tzinfo=timezone.utc)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Export shadow-mode WhatsApp voice-note transcripts to CSV."
    )
    parser.add_argument(
        "--since",
        required=True,
        help="Start date (inclusive) in YYYY-MM-DD format (UTC).",
    )
    parser.add_argument(
        "--out",
        required=True,
        help="Output CSV file path.",
    )
    args = parser.parse_args(argv)

    since_dt = _parse_since(args.since)
    shadow_docs = shadow_repo.list_since(since_dt)

    with open(args.out, "w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=CSV_COLUMNS)
        writer.writeheader()
        for doc in shadow_docs:
            folio_id = str(doc.get("folio_id") or "").strip()
            folio = folio_repo.find_by_id(folio_id) if folio_id else None
            burst_id = str(doc.get("burst_id") or "").strip()
            inbound_docs: List[dict] = []
            if burst_id:
                inbound_docs = list(
                    inbound_repo._col()
                    .find({"burst_id": burst_id})
                    .sort("created_at", 1)
                )
            writer.writerow(build_shadow_report_row(doc, folio, inbound_docs))

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
