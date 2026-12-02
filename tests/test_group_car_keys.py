import pytest
from fastapi import HTTPException

from app.services import group_car_keys as keys


def test_plate_key_normalizes():
    assert keys.plate_key("RTX 482-b") == "RTX482B"


def test_plate_key_out_of_range_is_none():
    assert keys.plate_key("ab") is None
    assert keys.plate_key("A" * 11) is None
    assert keys.plate_key(None) is None


def test_validate_plate_returns_key_or_422():
    assert keys.validate_plate("rtx-482-b") == "RTX482B"
    with pytest.raises(HTTPException) as err:
        keys.validate_plate("ab")
    assert err.value.status_code == 422
    assert err.value.detail["code"] == "plate_invalid"


def test_vin_key_normalizes():
    assert keys.vin_key(" 3n1-cn7ad5kl812345 ") == "3N1CN7AD5KL812345".upper()
    assert keys.validate_vin(" 3n1-cn7ad5kl812345 ") == "3N1CN7AD5KL812345"


@pytest.mark.parametrize("raw", ["3N1CN7AD5KL81234I", "3N1CN7AD5KL8123", "3N1CN7AD5KL8123456", "", None])
def test_validate_vin_rejects(raw):
    with pytest.raises(HTTPException) as err:
        keys.validate_vin(raw)
    assert err.value.status_code == 422
    assert err.value.detail["code"] == "vin_invalid"
