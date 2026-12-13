from __future__ import annotations

"""Role-based access control for the IQW platform.

IQW signs nobody in (ADR-006 OD-1, D-P6-3): the caller is the verified platform access token, resolved by
platform_token.platform_principal. Roles come from the token only; a caller may hold several, and a check passes when
any of them is allowed.
"""

from typing import Callable, Dict, Optional

from fastapi import Depends, Request

from platform_token import platform_principal


# ---------------------------------------------------------------------------
# Lazy import helpers (break circular dep with api_v1)
# ---------------------------------------------------------------------------

def _raise_api_error(code_name: str, message: str, field: Optional[str] = None) -> None:
    """Deferred import wrapper for api_v1.raise_api_error."""
    from api_v1 import ErrorCode, raise_api_error
    raise_api_error(ErrorCode[code_name], message, field)


# ---------------------------------------------------------------------------
# Permissions matrix
# ---------------------------------------------------------------------------

PERMISSIONS: Dict[str, list] = {
    "create_case": ["IO", "Clerk", "SHO", "System_Admin"],
    "transition_case_status": ["IO", "SHO", "System_Admin"],
    "upload_document": ["IO", "Clerk", "SHO", "System_Admin"],
    "run_quality_check": ["IO", "AI_Admin"],
    "run_section_recommendation": ["IO", "AI_Admin"],
    "run_congruence": ["IO", "AI_Admin"],
    "generate_document": ["IO"],
    "sign_document": ["IO"],
    "dismiss_alert": ["IO", "AI_Admin"],
    "view_own_analytics": ["IO"],
    "view_all_analytics": ["AI_Admin", "System_Admin"],
    "manage_kb": ["AI_Admin"],
    "manage_users": ["System_Admin"],
    "manage_config": ["System_Admin"],
    "upload_judgment": ["IO", "AI_Admin"],
    "access_ocr": ["IO", "Clerk", "AI_Admin"],
}


def _caller_roles(payload: dict) -> list[str]:
    roles = payload.get("roles")
    if isinstance(roles, list) and roles:
        return [r for r in roles if isinstance(r, str)]
    role = payload.get("role")
    return [role] if isinstance(role, str) and role else []


def _holding(payload: dict, allowed: tuple[str, ...] | list[str]) -> Optional[str]:
    """The caller's role that satisfies ``allowed`` (preferring the primary role), or None."""
    if payload.get("role") in allowed:
        return payload.get("role")
    return next((r for r in _caller_roles(payload) if r in allowed), None)


# ---------------------------------------------------------------------------
# FastAPI dependencies
# ---------------------------------------------------------------------------

async def require_auth(request: Request) -> dict:
    """FastAPI dependency — the verified platform caller (see platform_token)."""
    return await platform_principal(request)


def require_role(*roles: str) -> Callable:
    """Return a dependency that enforces the caller holds one of the listed roles."""

    async def _check(payload: dict = Depends(require_auth)) -> dict:
        held = _holding(payload, roles)
        if held is None:
            _raise_api_error(
                "AUTHORIZATION_ERROR",
                f"Role '{payload.get('role')}' is not authorized. "
                f"Required: {', '.join(roles)}",
            )
        return {**payload, "role": held}

    return _check


def require_permission(permission: str) -> Callable:
    """Return a dependency that checks the caller's roles against PERMISSIONS."""

    allowed_roles = PERMISSIONS.get(permission)
    if allowed_roles is None:
        raise ValueError(f"Unknown permission: {permission}")

    async def _check(payload: dict = Depends(require_auth)) -> dict:
        held = _holding(payload, allowed_roles)
        if held is None:
            _raise_api_error(
                "AUTHORIZATION_ERROR",
                f"Permission '{permission}' denied for role '{payload.get('role')}'",
            )
        return {**payload, "role": held}

    return _check
