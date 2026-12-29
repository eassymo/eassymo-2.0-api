"""Runtime API surface configuration (`public` | `admin` | `all`).

In production (`ENVIRONMENT` in `production`/`prod` or `RAILWAY_ENVIRONMENT==production`):
- Unset `API_SURFACE` defaults to `"public"` (fail-closed: `/admin/*` unmounted).
- `API_SURFACE=all` and any unknown value raise `RuntimeError` at startup.

Outside production:
- Unset `API_SURFACE` defaults to `"all"` so local dev serves both `:3000` and `:3001`.
"""

from __future__ import annotations

import os
from typing import Literal, Mapping, Optional

ApiSurface = Literal["public", "admin", "all"]

_VALID_SURFACES = ("public", "admin", "all")


def is_production_env(env: Optional[Mapping[str, str]] = None) -> bool:
    source = os.environ if env is None else env
    return (
        (source.get("ENVIRONMENT") or "").strip().lower() in ("production", "prod")
        or (source.get("RAILWAY_ENVIRONMENT") or "").strip().lower() == "production"
    )


def resolve_api_surface(env: Optional[Mapping[str, str]] = None) -> ApiSurface:
    source = os.environ if env is None else env
    raw = (source.get("API_SURFACE") or "").strip().lower()
    in_prod = is_production_env(source)

    if not raw:
        return "public" if in_prod else "all"

    if raw not in _VALID_SURFACES:
        raise RuntimeError(
            f"Invalid API_SURFACE={raw!r}. Expected one of: public, admin, all."
        )

    if in_prod and raw == "all":
        raise RuntimeError(
            "API_SURFACE=all is forbidden in production. Use 'public' or 'admin'."
        )

    return raw  # type: ignore[return-value]


def _effective_surface(surface: Optional[ApiSurface]) -> ApiSurface:
    if surface is None:
        return resolve_api_surface()
    if surface not in _VALID_SURFACES:
        raise RuntimeError(
            f"Invalid API_SURFACE={surface!r}. Expected one of: public, admin, all."
        )
    return surface


def mounts_public_routers(surface: Optional[ApiSurface] = None) -> bool:
    return _effective_surface(surface) in ("public", "all")


def mounts_admin_routers(surface: Optional[ApiSurface] = None) -> bool:
    return _effective_surface(surface) in ("admin", "all")


def runs_background_workers(surface: Optional[ApiSurface] = None) -> bool:
    return _effective_surface(surface) in ("public", "all")
