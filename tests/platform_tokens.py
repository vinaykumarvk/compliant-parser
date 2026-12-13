"""Test-only platform access tokens (ADR-006 D-P6-3).

IQW accepts only platform at+jwt tokens. Tests mint them here with a throwaway Ed25519 key generated per process and
point platform_token at it, so no test needs a JWKS server or a database to authenticate.
"""

from __future__ import annotations

import base64
import json
import time
import uuid
from contextlib import ExitStack
from typing import Any, Optional
from unittest.mock import AsyncMock, patch

import jwt
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

import platform_token

TEST_KID = "test-kid-1"
TEST_KEY = Ed25519PrivateKey.generate()
OTHER_KEY = Ed25519PrivateKey.generate()  # never published
TEST_JWKS_URL = "http://kit:4100/jwks.json"
TEST_PROFILE_ID = "00000000-0000-4000-8000-0000000000aa"


class _SigningKey:
    def __init__(self, key: Any) -> None:
        self.key = key


class FakeJwkClient:
    """Stands in for PyJWKClient: knows exactly one kid."""

    def __init__(self, keys: Optional[dict[str, Any]] = None) -> None:
        self.keys = keys or {TEST_KID: TEST_KEY.public_key()}

    def get_signing_key(self, kid: str) -> _SigningKey:
        if kid not in self.keys:
            raise jwt.PyJWKClientError(f'Unable to find a signing key that matches: "{kid}"')
        return _SigningKey(self.keys[kid])


def claims(
    username: str = "test.officer",
    roles: Optional[list[str]] = None,
    nodes: Optional[list[str]] = None,
    **overrides: Any,
) -> dict[str, Any]:
    now = int(time.time())
    node_list = nodes if nodes is not None else ["ap.d01.s011"]
    payload: dict[str, Any] = {
        "iss": "platform-api",
        "aud": "iqw",
        "sub": str(uuid.uuid4()),
        "preferred_username": username,
        "roles": roles if roles is not None else ["SHO"],
        "scope": {"tenant": "ap", "nodes": node_list},
        "postings": [{"path": n, "rank": None, "rank_level": None, "designation": None} for n in node_list],
        "sid": str(uuid.uuid4()),
        "auth_time": now,
        "iat": now,
        "exp": now + 300,
        "jti": str(uuid.uuid4()),
    }
    payload.update(overrides)
    return payload


def mint(
    payload: Optional[dict[str, Any]] = None,
    *,
    key: Any = None,
    kid: Optional[str] = TEST_KID,
    typ: str = "at+jwt",
    alg: str = "EdDSA",
    **claim_overrides: Any,
) -> str:
    body = payload if payload is not None else claims(**claim_overrides)
    header: dict[str, Any] = {"alg": alg, "typ": typ}
    if kid is not None:
        header["kid"] = kid
    signing_input = f"{_b64url(json.dumps(header).encode())}.{_b64url(json.dumps(body).encode())}"
    signature = (key if key is not None else TEST_KEY).sign(signing_input.encode("ascii"))
    return f"{signing_input}.{_b64url(signature)}"


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def bearer(**claim_overrides: Any) -> dict[str, str]:
    return {"Authorization": f"Bearer {mint(**claim_overrides)}"}


def patch_platform_tokens(profile_id: str = TEST_PROFILE_ID) -> ExitStack:
    """Patch platform_token to trust the test key and to resolve every caller to ``profile_id`` (no database).

    Returns an ExitStack; call ``.close()`` (or use it as a context manager) to undo.
    """
    stack = ExitStack()
    platform_token.reset_caches()
    stack.enter_context(patch.dict("os.environ", {"PLATFORM_TOKEN_JWKS_URL": TEST_JWKS_URL, "APP_ENV": "test"}))
    stack.enter_context(patch("platform_token._jwk_client", lambda _url: FakeJwkClient()))
    stack.enter_context(patch("platform_token.upsert_profile", new=AsyncMock(return_value=profile_id)))
    stack.callback(platform_token.reset_caches)
    return stack
