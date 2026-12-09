"""
Repair PartRequests whose createdAt / updatedAt were stored as ISO text (an old write-back of toJson()).

Dry run (default) prints the count and ids. `--apply` sets the parsed datetimes (UTC).
  python -m scripts.fix_request_text_dates
  python -m scripts.fix_request_text_dates --apply
"""
import argparse
import sys
from datetime import datetime, timezone
from typing import Any, Dict, Optional

DATE_FIELDS = ("createdAt", "updatedAt")


def parse_text_date(value: str) -> datetime:
    """ISO text (`...Z` or with an offset) to an aware UTC datetime; text without a zone is UTC."""
    parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def convert_text_dates(doc: Dict[str, Any]) -> Dict[str, datetime]:
    """The `$set` that fixes one document: only the date fields stored as text. Empty when it is already fine."""
    changes: Dict[str, datetime] = {}
    for field in DATE_FIELDS:
        value = doc.get(field)
        if isinstance(value, str):
            changes[field] = parse_text_date(value)
    return changes


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="write the fix (default: dry run)")
    args = parser.parse_args(argv)

    from app.config.database import db  # imported late so the converters can be tested without a database

    text = {"$type": "string"}
    docs = list(db["PartRequests"].find(
        {"$or": [{field: text} for field in DATE_FIELDS]}, {field: 1 for field in DATE_FIELDS}))
    print(f"PartRequests with text dates: {len(docs)}")
    for doc in docs:
        print(f"  {doc['_id']}")
    if not args.apply:
        print("Dry run: nothing written. Pass --apply to fix them.")
        return 0

    fixed = 0
    for doc in docs:
        changes = convert_text_dates(doc)
        if changes:
            db["PartRequests"].update_one({"_id": doc["_id"]}, {"$set": changes})
            fixed += 1
    print(f"Fixed {fixed}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
