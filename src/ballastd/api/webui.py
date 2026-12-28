"""The built-in web GUI: static files served by the daemon itself.

``GET /ui`` is a single page that calls the ordinary HTTP API from the browser, so
it has no privileges of its own: every figure and action passes the same bearer
scopes and browser checks as any other client.

The files are the same for every caller and hold no secret, so they are readable
without a token (the page has to load before it can ask for one). They are listed
one by one, never looked up on disk from a request path, and read once at startup.
"""

from __future__ import annotations

from importlib.resources import files
from typing import Final

from fastapi import FastAPI
from fastapi.responses import Response
from starlette.exceptions import HTTPException

__all__ = ["CONTENT_SECURITY_POLICY", "UI_PATHS", "install_ui"]

CONTENT_SECURITY_POLICY: Final = (
    "default-src 'self'; script-src 'self'; style-src 'self'; object-src 'none'; "
    "frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
)

_HEADERS: Final = {
    "Content-Security-Policy": CONTENT_SECURITY_POLICY,
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-cache",
}

_PAGE: Final = "index.html"
_ASSETS: Final = {
    "app.js": "text/javascript",
    "environments.js": "text/javascript",
    "machines.js": "text/javascript",
    "pairing.js": "text/javascript",
    "signin.js": "text/javascript",
    "qr.js": "text/javascript",
    "phone.js": "text/javascript",
    "tour.js": "text/javascript",
    "start.js": "text/javascript",
    "advanced.js": "text/javascript",
    "dom.js": "text/javascript",
    "charts.js": "text/javascript",
    "visual.js": "text/javascript",
    "detail.js": "text/javascript",
    "memory.js": "text/javascript",
    "owners.js": "text/javascript",
    "starting.js": "text/javascript",
    "live.js": "text/javascript",
    "recorder.js": "text/javascript",
    "advise.js": "text/javascript",
    "tuning.js": "text/javascript",
    "ownership.js": "text/javascript",
    "map.js": "text/javascript",
    "suggestions.js": "text/javascript",
    "style.css": "text/css",
    "memory.css": "text/css",
    "fleet.css": "text/css",
    "setup.css": "text/css",
    "guard-panels.css": "text/css",
    "status-green.png": "image/png",
    "status-amber.png": "image/png",
    "status-red.png": "image/png",
}

UI_PATHS: Final = frozenset({"/ui", "/ui/", *(f"/ui/assets/{name}" for name in _ASSETS)})


def _read(name: str) -> bytes:
    return files("ballastd").joinpath("web", name).read_bytes()


def install_ui(app: FastAPI) -> None:
    """Add ``GET /ui`` and ``GET /ui/assets/{name}``."""
    page = _read(_PAGE)
    assets = {name: (_read(name), media_type) for name, media_type in _ASSETS.items()}

    @app.get("/ui", include_in_schema=False)
    async def ui() -> Response:
        return Response(page, media_type="text/html", headers=_HEADERS)

    @app.get("/ui/assets/{name}", include_in_schema=False)
    async def ui_asset(name: str) -> Response:
        if name not in assets:
            raise HTTPException(404)
        content, media_type = assets[name]
        return Response(content, media_type=media_type, headers=_HEADERS)
