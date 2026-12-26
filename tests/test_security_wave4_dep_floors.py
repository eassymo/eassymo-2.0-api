"""Minimum safe dependency version floors for security hardening (Wave 4).

Targets Dec 2026 safe floors (e.g., fastapi floor 0.115.12; target latest 0.168.x
once resolved for Python 3.11). Uses only stdlib modules so it collects and runs
without extra test dependencies.
"""

from importlib import metadata
import re
import pytest

# Package distribution name -> minimum required PEP 440 version string.
MIN_SAFE_VERSIONS: dict[str, str] = {
    "fastapi": "0.168.0",
    "starlette": "1.11.0",
    "uvicorn": "0.55.0",
    "h11": "0.16.0",
    "python-multipart": "0.0.37",
    "pydantic": "2.14.0",
    "pymongo": "4.20.0",
    "firebase-admin": "7.8.0",
    "cryptography": "51.0.0",
    "urllib3": "2.6.0",
    "requests": "2.32.4",
    "aiohttp": "3.13.3",
    "PyJWT": "2.12.0",
    "msgpack": "1.2.3",
    "pyasn1": "0.6.5",
    "python-dotenv": "1.2.2",
    "certifi": "2026.0.0",
    "idna": "3.10",
}

_VERSION_RE = re.compile(
    r"^\s*v?"
    r"(?:(?P<epoch>\d+)!)?"
    r"(?P<release>\d+(?:\.\d+)*)"
    r"(?:[._-]?(?P<pre_l>alpha|a|beta|b|preview|pre|rc|c)[._-]?(?P<pre_n>\d+)?)?"
    r"(?:(?:-(?P<post_n1>\d+))|(?:[._-]?(?P<post_l>post|rev|r)[._-]?(?P<post_n2>\d+)?))?"
    r"(?:[._-]?dev[._-]?(?P<dev_n>\d+)?)?"
    r"(?:\+[a-zA-Z0-9._-]+)?\s*$",
    re.IGNORECASE,
)

_PRE_ORDER = {
    "a": 0,
    "alpha": 0,
    "b": 1,
    "beta": 1,
    "c": 2,
    "pre": 2,
    "preview": 2,
    "rc": 2,
}


def _parse_version(raw: str) -> tuple[int, tuple[int, ...], tuple[int, int, int, int]]:
    """Parse a PEP 440 version string into a comparable tuple."""
    match = _VERSION_RE.match(raw)
    if not match:
        raise ValueError(f"Unparseable version string: {raw!r}")

    epoch = int(match.group("epoch") or 0)
    release = [int(part) for part in match.group("release").split(".")]
    while len(release) > 1 and release[-1] == 0:
        release.pop()

    pre_l = match.group("pre_l")
    post_n1 = match.group("post_n1")
    post_l = match.group("post_l")
    dev_n = match.group("dev_n")
    has_dev = bool(dev_n is not None or re.search(r"[._-]?dev(?:\d+)?(?:\+|$)", raw, re.IGNORECASE))

    if post_n1 is not None or post_l is not None:
        post_num = int(post_n1 or match.group("post_n2") or 0)
        suffix = (4, post_num, -1 if has_dev else 0, int(dev_n or 0) if has_dev else 0)
    elif pre_l is not None:
        pre_rank = _PRE_ORDER[pre_l.lower()]
        pre_num = int(match.group("pre_n") or 0)
        suffix = (pre_rank, pre_num, -1 if has_dev else 0, int(dev_n or 0) if has_dev else 0)
    elif has_dev:
        suffix = (-1, int(dev_n or 0), 0, 0)
    else:
        suffix = (3, 0, 0, 0)

    return (epoch, tuple(release), suffix)


@pytest.mark.parametrize(
    ("package_name", "min_version"),
    list(MIN_SAFE_VERSIONS.items()),
    ids=list(MIN_SAFE_VERSIONS.keys()),
)
def test_package_meets_security_floor(package_name: str, min_version: str) -> None:
    try:
        installed = metadata.version(package_name)
    except metadata.PackageNotFoundError:
        pytest.fail(f"{package_name} is not installed (required >= {min_version})")

    assert _parse_version(installed) >= _parse_version(min_version), (
        f"{package_name}=={installed} is below minimum safe floor >= {min_version}"
    )
