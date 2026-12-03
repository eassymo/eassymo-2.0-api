"""Normalized keys for a garage car: plate and VIN, used for search and per-shop uniqueness."""
import re
from typing import Optional

from fastapi import HTTPException, status

PLATE_MIN, PLATE_MAX = 5, 10
_VIN_RE = re.compile(r"^[A-HJ-NPR-Z0-9]{17}$")
_NOT_ALNUM = re.compile(r"[^A-Z0-9]")
_SPACE_DASH = re.compile(r"[\s-]")


def plate_key(raw: Optional[str]) -> Optional[str]:
    """Uppercase, only A-Z0-9, 5-10 characters; None when empty or out of range."""
    if not raw:
        return None
    key = _NOT_ALNUM.sub("", str(raw).upper())
    return key if PLATE_MIN <= len(key) <= PLATE_MAX else None


def vin_key(raw: Optional[str]) -> Optional[str]:
    """Uppercase without spaces or dashes; None when it is not a valid 17-character VIN."""
    if not raw:
        return None
    key = _SPACE_DASH.sub("", str(raw).upper())
    return key if _VIN_RE.match(key) else None


def validate_plate(raw: Optional[str]) -> str:
    key = plate_key(raw)
    if key is None:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail={"code": "plate_invalid"})
    return key


def validate_vin(raw: Optional[str]) -> str:
    key = vin_key(raw)
    if key is None:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail={"code": "vin_invalid"})
    return key
