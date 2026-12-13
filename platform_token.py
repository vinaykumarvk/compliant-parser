from __future__ import annotations

"""Platform access-token verification for IQW (ADR-006 D-P6-3, CF-TOKEN).

IQW has no sign-in of its own. Every /api request carries the platform access token minted by platform-api for the
audience ``iqw``: the ``pp_at_iqw`` cookie (set by platform-api, sent by the browser through the edge) or an
``Authorization: Bearer`` header. This module verifies it the same way packages/authz verifyAccessToken does:

  header shape (alg EdDSA, kid present, no embedded key) -> signature (key from the platform JWKS by kid, EdDSA only)
  -> typ at+jwt -> iss -> aud (exactly the string "iqw") -> time (30 s tolerance, iat at most 300 s old) -> claims.

Every failure is a 401 with ``{"error": {"code": "TOKEN_INVALID" | "TOKEN_EXPIRED" | "TOKEN_AUDIENCE" |
"TOKEN_TYPE"}}`` (a missing token is TOKEN_MISSING, as the platform edge answers).

The verified token then resolves the caller's local profile (OD-1, D-P1-8): the ``users`` row whose
``platform_username`` equals the token's ``preferred_username``, inserted on first use. Roles always come from the
token; the local ``role`` column is informational only.
"""

import asyncio
import json
import logging
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Optional
from urllib.parse import urlparse

import jwt
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

logger = logging.getLogger(__name__)

ACCESS_TOKEN_COOKIE = "pp_at_iqw"
ACCESS_TOKEN_TYP = "at+jwt"
DEFAULT_ISSUER = "platform-api"
DEFAULT_AUDIENCE = "iqw"
CLOCK_TOLERANCE_SECONDS = 30
MAX_TOKEN_AGE_SECONDS = 300
ACCESS_TOKEN_TTL_SECONDS = 300
ACCESS_TOKEN_MAX_LENGTH = 8192
JWKS_CACHE_SECONDS = 300

_COMPACT_JWS_RE = re.compile(r"^[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$")
_FOREIGN_KEY_HEADERS = ("jwk", "jku", "x5u", "x5c", "x5t", "x5t#S256")
_LABEL_HOST_RE = re.compile(r"^[a-z0-9-]+$", re.IGNORECASE)

# Highest-privilege first: the single ``role`` handed to legacy call sites that read one role.
_ROLE_PRIORITY = (
    "System_Admin",
    "Admin",
    "AI_Admin",
    "Senior_Command",
    "Zone_Officer",
    "SHO",
    "IO",
    "Clerk",
)


class PlatformTokenError(Exception):
    """A request without a valid platform access token (always answered 401)."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class PlatformTokenConfig:
    jwks_url: str
    issuer: str = DEFAULT_ISSUER
    audience: str = DEFAULT_AUDIENCE


@dataclass
class _Cache:
    client: Any = None
    client_url: Optional[str] = None
    profiles: dict[str, tuple[float, str]] = field(default_factory=dict)


_cache = _Cache()
PROFILE_CACHE_SECONDS = 60


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

def _app_env() -> str:
    return (os.getenv("APP_ENV") or os.getenv("ENVIRONMENT") or "").strip().lower()


def is_allowed_jwks_url(url: str, app_env: Optional[str] = None) -> bool:
    """Mirror of authz isAllowedJwksUrl: https always; plain http only in development/test and only for a loopback
    host or a single-label service name (e.g. http://kit:4100 in the conformance kit); no credentials in the URL."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if parsed.username or parsed.password:
        return False
    if parsed.scheme == "https":
        return bool(parsed.hostname)
    if parsed.scheme != "http":
        return False
    env = _app_env() if app_env is None else app_env.strip().lower()
    if env not in {"development", "test"}:
        return False
    host = (parsed.hostname or "").strip("[]")
    return host in {"localhost", "127.0.0.1", "::1"} or bool(_LABEL_HOST_RE.match(host))


def load_config() -> PlatformTokenConfig:
    """Read PLATFORM_TOKEN_* from the environment. A missing or disallowed JWKS URL fails every request closed."""
    jwks_url = (os.getenv("PLATFORM_TOKEN_JWKS_URL") or "").strip()
    issuer = (os.getenv("PLATFORM_TOKEN_ISSUER") or DEFAULT_ISSUER).strip()
    audience = (os.getenv("PLATFORM_TOKEN_AUDIENCE") or DEFAULT_AUDIENCE).strip()
    return PlatformTokenConfig(jwks_url=jwks_url, issuer=issuer, audience=audience)


def _jwk_client(url: str) -> Any:
    if _cache.client is None or _cache.client_url != url:
        _cache.client = jwt.PyJWKClient(
            url,
            cache_jwk_set=True,
            lifespan=JWKS_CACHE_SECONDS,
            cache_keys=True,
            timeout=5,
        )
        _cache.client_url = url
    return _cache.client


def reset_caches() -> None:
    """Drop the JWKS client and the profile cache (tests, key rotation drills)."""
    _cache.client = None
    _cache.client_url = None
    _cache.profiles.clear()


# ---------------------------------------------------------------------------
# Verification
# ---------------------------------------------------------------------------

def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _str_list(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(v, str) and v for v in value)


def _claims_ok(p: dict[str, Any]) -> bool:
    if not isinstance(p.get("sub"), str) or not p["sub"]:
        return False
    username = p.get("preferred_username")
    if not isinstance(username, str) or not username.strip() or len(username) > 256:
        return False
    if not _str_list(p.get("roles")):
        return False
    scope = p.get("scope")
    if not isinstance(scope, dict) or not isinstance(scope.get("tenant"), str) or not _str_list(scope.get("nodes")):
        return False
    if "name" in p and p["name"] is not None and not isinstance(p["name"], str):
        return False
    if "act" in p:  # delegation tokens never reach a user-facing API
        return False
    return True


def verify_access_token(
    token: Any,
    config: Optional[PlatformTokenConfig] = None,
    *,
    now: Optional[float] = None,
    signing_key_resolver: Any = None,
) -> dict[str, Any]:
    """Verify a platform at+jwt and return its claims; raise PlatformTokenError(code) otherwise.

    ``signing_key_resolver(kid) -> key`` replaces the JWKS client (tests); it must raise for an unknown kid.
    """
    cfg = config or load_config()
    if not isinstance(token, str) or not token or len(token) > ACCESS_TOKEN_MAX_LENGTH:
        raise PlatformTokenError("TOKEN_INVALID")
    if not _COMPACT_JWS_RE.match(token):
        raise PlatformTokenError("TOKEN_INVALID")

    # 1. Header shape before any key lookup.
    try:
        header = jwt.get_unverified_header(token)
    except jwt.PyJWTError:
        raise PlatformTokenError("TOKEN_INVALID") from None
    kid = header.get("kid")
    if header.get("alg") != "EdDSA" or not isinstance(kid, str) or not kid:
        raise PlatformTokenError("TOKEN_INVALID")
    if any(h in header for h in _FOREIGN_KEY_HEADERS):
        raise PlatformTokenError("TOKEN_INVALID")

    # 2. Signature, EdDSA only, key chosen from the platform JWKS by kid.
    try:
        if signing_key_resolver is not None:
            key = signing_key_resolver(kid)
        else:
            if not cfg.jwks_url or not is_allowed_jwks_url(cfg.jwks_url):
                logger.error("PLATFORM_TOKEN_JWKS_URL is missing or not allowed in this environment")
                raise PlatformTokenError("TOKEN_INVALID")
            key = _jwk_client(cfg.jwks_url).get_signing_key(kid).key
        signed = jwt.PyJWS().decode_complete(token, key=key, algorithms=["EdDSA"])
    except PlatformTokenError:
        raise
    except Exception:  # unknown kid, JWKS unreachable, bad signature, malformed segments
        raise PlatformTokenError("TOKEN_INVALID") from None

    # 3. Token type: launch+jwt, dlg+jwt and plain JWTs are never access tokens.
    if header.get("typ") != ACCESS_TOKEN_TYP:
        raise PlatformTokenError("TOKEN_TYPE")

    try:
        payload = json.loads(signed["payload"].decode("utf-8"))
    except (ValueError, UnicodeDecodeError, AttributeError):
        raise PlatformTokenError("TOKEN_INVALID") from None
    if not isinstance(payload, dict):
        raise PlatformTokenError("TOKEN_INVALID")

    # 4. Issuer, then audience: exactly one audience string, ours.
    if payload.get("iss") != cfg.issuer:
        raise PlatformTokenError("TOKEN_INVALID")
    aud = payload.get("aud")
    if isinstance(aud, list):
        raise PlatformTokenError("TOKEN_AUDIENCE")
    if not isinstance(aud, str):
        raise PlatformTokenError("TOKEN_INVALID")
    if aud != cfg.audience:
        raise PlatformTokenError("TOKEN_AUDIENCE")

    # 5. Time, with the platform's 30 s tolerance.
    current = int(time.time() if now is None else now)
    tol = CLOCK_TOLERANCE_SECONDS
    exp, iat = payload.get("exp"), payload.get("iat")
    if not _is_int(exp) or not _is_int(iat):
        raise PlatformTokenError("TOKEN_INVALID")
    if exp + tol <= current:
        raise PlatformTokenError("TOKEN_EXPIRED")
    if current - iat > MAX_TOKEN_AGE_SECONDS + tol:
        raise PlatformTokenError("TOKEN_EXPIRED")
    if iat > current + tol or exp <= iat or exp - iat > ACCESS_TOKEN_TTL_SECONDS:
        raise PlatformTokenError("TOKEN_INVALID")
    nbf = payload.get("nbf")
    if nbf is not None and (not _is_int(nbf) or nbf > current + tol):
        raise PlatformTokenError("TOKEN_INVALID")
    for claim in ("auth_time", "stepup_at"):
        value = payload.get(claim)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value > current + tol:
            raise PlatformTokenError("TOKEN_INVALID")

    # 6. Claims shape.
    if not _claims_ok(payload):
        raise PlatformTokenError("TOKEN_INVALID")
    return payload


def extract_token(request: Request) -> Optional[str]:
    """Bearer header first, else the pp_at_iqw cookie."""
    auth_header = request.headers.get("authorization") or ""
    if auth_header:
        scheme, _, value = auth_header.partition(" ")
        if scheme.lower() == "bearer" and value.strip():
            return value.strip()
        raise PlatformTokenError("TOKEN_INVALID")
    cookie = request.cookies.get(ACCESS_TOKEN_COOKIE)
    return cookie or None


# ---------------------------------------------------------------------------
# Principal and profile
# ---------------------------------------------------------------------------

def primary_role(roles: list[str]) -> str:
    for role in _ROLE_PRIORITY:
        if role in roles:
            return role
    return roles[0] if roles else ""


async def upsert_profile(claims: dict[str, Any]) -> str:
    """Return the local users.id for the token's preferred_username, inserting the profile on first use.

    The name and the informational role column follow the token; nothing else on the row is touched.
    """
    import sqlalchemy as sa

    from database import get_session_factory
    from models import User, UserRole

    username = claims["preferred_username"].strip()
    cached = _cache.profiles.get(username)
    if cached and cached[0] > time.monotonic():
        return cached[1]

    roles = list(claims.get("roles") or [])
    valid_roles = {r.value for r in UserRole}
    local_role = next((r for r in _ROLE_PRIORITY if r in roles and r in valid_roles), None)
    if local_role is None:
        local_role = next((r for r in roles if r in valid_roles), None)
    full_name = (claims.get("name") or "").strip() or username

    factory = await get_session_factory()
    async with factory() as session:
        result = await session.execute(sa.select(User).where(User.platform_username == username))
        user = result.scalars().first()
        if user is None:
            employee_id = username
            taken = await session.execute(sa.select(User.id).where(User.employee_id == employee_id))
            if taken.first() is not None:
                employee_id = f"platform:{username}"
            user = User(
                id=str(uuid.uuid4()),
                employee_id=employee_id,
                platform_username=username,
                full_name=full_name,
                role=local_role or UserRole.Clerk.value,
                is_active=True,
            )
            session.add(user)
        else:
            user.full_name = full_name
            if local_role:
                user.role = local_role
        try:
            await session.commit()
        except Exception:
            # A concurrent first request inserted the same profile: use that row.
            await session.rollback()
            result = await session.execute(sa.select(User).where(User.platform_username == username))
            user = result.scalars().first()
            if user is None:
                raise
        user_id = str(user.id)

    _cache.profiles[username] = (time.monotonic() + PROFILE_CACHE_SECONDS, user_id)
    return user_id


def build_principal(claims: dict[str, Any], user_id: str) -> dict[str, Any]:
    roles = list(claims.get("roles") or [])
    scope = claims.get("scope") or {}
    return {
        "sub": user_id,
        "role": primary_role(roles),
        "roles": roles,
        "preferred_username": claims["preferred_username"],
        "name": claims.get("name") or claims["preferred_username"],
        "platform_sub": claims["sub"],
        "scope": {"tenant": scope.get("tenant"), "nodes": list(scope.get("nodes") or [])},
        "postings": claims.get("postings") or [],
        "type": "access",
    }


async def platform_principal(request: Request) -> dict[str, Any]:
    """FastAPI dependency: the verified caller of this request (cached on request.state)."""
    existing = getattr(request.state, "platform_principal", None)
    if existing is not None:
        return existing
    token = extract_token(request)
    if not token:
        raise PlatformTokenError("TOKEN_MISSING")
    claims = await asyncio.to_thread(verify_access_token, token)
    try:
        user_id = await upsert_profile(claims)
    except Exception:
        logger.exception("profile upsert failed for a verified platform token")
        raise
    principal = build_principal(claims, user_id)
    request.state.platform_principal = principal
    return principal


async def api_token_guard(request: Request) -> None:
    """App-wide dependency: every /api route requires a verified platform token."""
    path = request.url.path
    if path == "/api" or path.startswith("/api/"):
        await platform_principal(request)


async def _token_error_handler(_request: Request, exc: Exception) -> JSONResponse:
    code = exc.code if isinstance(exc, PlatformTokenError) else "TOKEN_INVALID"
    return JSONResponse(status_code=401, content={"error": {"code": code}}, headers={"Cache-Control": "no-store"})


def install(app: FastAPI) -> None:
    """Register the 401 handler for PlatformTokenError on the app."""
    app.add_exception_handler(PlatformTokenError, _token_error_handler)
