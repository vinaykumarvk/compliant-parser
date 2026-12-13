"""ADR-006 D-P2-5 for IQW: the old host redirects to the one URL.

The platform edge (platform-web) forwards the IQW UI mount /iqw/ with "X-Platform-Edge: 1". When PLATFORM_EDGE_ORIGIN
is set (production), a UI request that did not come through the edge, i.e. a bookmark of
police-complaints.adssoftek.com, is answered 301 <PLATFORM_EDGE_ORIGIN>/iqw/. API calls (/api/...), which the edge
forwards without that header, and the platform probes /health and /ready are never redirected. Without
PLATFORM_EDGE_ORIGIN (local stack, tests) nothing changes.
"""
from __future__ import annotations

import os

from starlette.responses import RedirectResponse
from starlette.types import ASGIApp, Receive, Scope, Send

_EXEMPT_PREFIXES = ("/api/",)
_EXEMPT_PATHS = frozenset({"/api", "/health", "/ready"})


def edge_origin() -> str:
    return os.getenv("PLATFORM_EDGE_ORIGIN", "").strip().rstrip("/")


class EdgeRedirectMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        origin = edge_origin()
        if scope["type"] != "http" or not origin:
            await self.app(scope, receive, send)
            return
        path = scope.get("path") or "/"
        if path in _EXEMPT_PATHS or path.startswith(_EXEMPT_PREFIXES):
            await self.app(scope, receive, send)
            return
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers") or []}
        if headers.get("x-platform-edge") == "1":
            await self.app(scope, receive, send)
            return
        await RedirectResponse(url=f"{origin}/iqw/", status_code=301)(scope, receive, send)
