"""platform_token: the platform at+jwt verifier, the pp_at_iqw cookie / Bearer dependency and the profile upsert
(ADR-006 D-P6-3, CF-TOKEN)."""

from __future__ import annotations

import base64
import json
import time
import unittest
from unittest.mock import AsyncMock, patch

import jwt
from cryptography.hazmat.primitives import serialization
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

import platform_token
from platform_token import (
    PlatformTokenConfig,
    PlatformTokenError,
    build_principal,
    is_allowed_jwks_url,
    primary_role,
    upsert_profile,
    verify_access_token,
)
from tests.conftest import AsyncTestCase, MockAsyncSession
from tests.platform_tokens import (
    OTHER_KEY,
    TEST_KEY,
    TEST_KID,
    FakeJwkClient,
    claims,
    mint,
    patch_platform_tokens,
)

CONFIG = PlatformTokenConfig(jwks_url="http://kit:4100/jwks.json")


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _resolver(kid: str):
    return FakeJwkClient().get_signing_key(kid).key


def _verify(token: str, **kw):
    return verify_access_token(token, CONFIG, signing_key_resolver=_resolver, **kw)


def _code(token: str, **kw) -> str:
    with unittest.TestCase().assertRaises(PlatformTokenError) as ctx:
        _verify(token, **kw)
    return ctx.exception.code


class VerifyAccessTokenTests(unittest.TestCase):
    """The CF-TOKEN cases of the conformance kit (kit-contract section 4), plus the claim checks."""

    def test_valid_token_is_accepted(self) -> None:
        payload = _verify(mint(roles=["SHO"], username="kit.valid"))
        self.assertEqual(payload["preferred_username"], "kit.valid")
        self.assertEqual(payload["roles"], ["SHO"])

    def test_alg_none_is_invalid(self) -> None:
        header = _b64(json.dumps({"alg": "none", "typ": "at+jwt", "kid": TEST_KID}).encode())
        body = _b64(json.dumps(claims()).encode())
        self.assertEqual(_code(f"{header}.{body}."), "TOKEN_INVALID")

    def test_hs256_with_the_public_key_bytes_is_invalid(self) -> None:
        raw = TEST_KEY.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        header = {"alg": "HS256", "typ": "at+jwt", "kid": TEST_KID}
        body = _b64(json.dumps(claims()).encode())
        head = _b64(json.dumps(header).encode())
        import hashlib
        import hmac

        sig = _b64(hmac.new(raw, f"{head}.{body}".encode(), hashlib.sha256).digest())
        self.assertEqual(_code(f"{head}.{body}.{sig}"), "TOKEN_INVALID")

    def test_wrong_typ_is_token_type(self) -> None:
        self.assertEqual(_code(mint(typ="JWT")), "TOKEN_TYPE")

    def test_delegation_token_is_token_type(self) -> None:
        self.assertEqual(_code(mint(claims(act={"sub": "unlisted-service"}), typ="dlg+jwt")), "TOKEN_TYPE")

    def test_wrong_issuer_is_invalid(self) -> None:
        self.assertEqual(_code(mint(iss="someone-else")), "TOKEN_INVALID")

    def test_wrong_audience(self) -> None:
        self.assertEqual(_code(mint(aud="dopams")), "TOKEN_AUDIENCE")

    def test_audience_array_is_rejected_even_with_iqw(self) -> None:
        self.assertEqual(_code(mint(aud=["iqw"])), "TOKEN_AUDIENCE")

    def test_expired(self) -> None:
        now = int(time.time())
        self.assertEqual(_code(mint(iat=now - 900, exp=now - 600)), "TOKEN_EXPIRED")

    def test_exp_within_the_30s_tolerance_is_accepted(self) -> None:
        now = int(time.time())
        _verify(mint(iat=now - 290, exp=now + 10), now=now + 25)

    def test_iat_older_than_330s_is_expired(self) -> None:
        now = int(time.time())
        self.assertEqual(_code(mint(iat=now, exp=now + 300), now=now + 331), "TOKEN_EXPIRED")

    def test_nbf_in_the_future_is_invalid(self) -> None:
        self.assertEqual(_code(mint(nbf=int(time.time()) + 600)), "TOKEN_INVALID")

    def test_unknown_kid_is_invalid(self) -> None:
        self.assertEqual(_code(mint(key=OTHER_KEY, kid="another-kid")), "TOKEN_INVALID")

    def test_missing_kid_is_invalid(self) -> None:
        self.assertEqual(_code(mint(kid=None)), "TOKEN_INVALID")

    def test_bad_signature_with_published_kid_is_invalid(self) -> None:
        self.assertEqual(_code(mint(key=OTHER_KEY)), "TOKEN_INVALID")

    def test_tampered_payload_is_invalid(self) -> None:
        head, _body, sig = mint(roles=["IO"]).split(".")
        forged = _b64(json.dumps(claims(roles=["System_Admin"])).encode())
        self.assertEqual(_code(f"{head}.{forged}.{sig}"), "TOKEN_INVALID")

    def test_embedded_key_header_is_invalid(self) -> None:
        token = jwt.encode(claims(), TEST_KEY, algorithm="EdDSA", headers={"typ": "at+jwt", "kid": TEST_KID, "jku": "http://evil"})
        self.assertEqual(_code(token), "TOKEN_INVALID")

    def test_garbage_and_empty_are_invalid(self) -> None:
        for token in ("", "abc", "a.b", "a.b.c.d", "x" * 9000):
            self.assertEqual(_code(token), "TOKEN_INVALID", token[:10])

    def test_missing_claims_are_invalid(self) -> None:
        for broken in (
            {"preferred_username": ""},
            {"roles": "SHO"},
            {"scope": {"tenant": "ap"}},
            {"sub": None},
        ):
            self.assertEqual(_code(mint(claims(**broken))), "TOKEN_INVALID", broken)

    def test_lifetime_longer_than_300s_is_invalid(self) -> None:
        now = int(time.time())
        self.assertEqual(_code(mint(iat=now, exp=now + 3600)), "TOKEN_INVALID")

    def test_jwks_client_used_when_no_resolver(self) -> None:
        with patch("platform_token._jwk_client", lambda _url: FakeJwkClient()), patch.dict(
            "os.environ", {"APP_ENV": "test"}
        ):
            payload = verify_access_token(mint(), CONFIG)
        self.assertEqual(payload["aud"], "iqw")

    def test_disallowed_jwks_url_fails_closed(self) -> None:
        with patch("platform_token._jwk_client", lambda _url: FakeJwkClient()), patch.dict(
            "os.environ", {"APP_ENV": "production"}
        ):
            with self.assertRaises(PlatformTokenError) as ctx:
                verify_access_token(mint(), CONFIG)
        self.assertEqual(ctx.exception.code, "TOKEN_INVALID")

    def test_real_pyjwkclient_is_configured_with_caching(self) -> None:
        platform_token.reset_caches()
        try:
            client = platform_token._jwk_client("https://platform.example/jwks.json")
            self.assertIsInstance(client, jwt.PyJWKClient)
            self.assertIs(client, platform_token._jwk_client("https://platform.example/jwks.json"))
        finally:
            platform_token.reset_caches()


class JwksUrlRuleTests(unittest.TestCase):
    """Mirror of authz isAllowedJwksUrl."""

    def test_https_always(self) -> None:
        self.assertTrue(is_allowed_jwks_url("https://platform.example/jwks.json", "production"))

    def test_plain_http_only_in_dev_or_test_on_a_single_label_host(self) -> None:
        self.assertTrue(is_allowed_jwks_url("http://kit:4100/jwks.json", "test"))
        self.assertTrue(is_allowed_jwks_url("http://localhost:4100/jwks.json", "development"))
        self.assertFalse(is_allowed_jwks_url("http://kit:4100/jwks.json", "production"))
        self.assertFalse(is_allowed_jwks_url("http://kit:4100/jwks.json", ""))
        self.assertFalse(is_allowed_jwks_url("http://platform.example/jwks.json", "test"))

    def test_credentials_and_other_schemes_refused(self) -> None:
        self.assertFalse(is_allowed_jwks_url("https://u:p@platform.example/jwks.json", "test"))
        self.assertFalse(is_allowed_jwks_url("file:///etc/jwks.json", "test"))


class PrincipalTests(unittest.TestCase):
    def test_primary_role_prefers_highest_privilege(self) -> None:
        self.assertEqual(primary_role(["IO", "SHO"]), "SHO")
        self.assertEqual(primary_role(["Custom_Role"]), "Custom_Role")
        self.assertEqual(primary_role([]), "")

    def test_principal_carries_profile_id_roles_and_scope(self) -> None:
        principal = build_principal(claims(username="kit.station", roles=["IO", "SHO"]), "profile-1")
        self.assertEqual(principal["sub"], "profile-1")
        self.assertEqual(principal["role"], "SHO")
        self.assertEqual(principal["roles"], ["IO", "SHO"])
        self.assertEqual(principal["scope"], {"tenant": "ap", "nodes": ["ap.d01.s011"]})
        self.assertEqual(principal["preferred_username"], "kit.station")


class DependencyTests(unittest.TestCase):
    """The FastAPI wiring: pp_at_iqw cookie or Bearer, 401 bodies, every /api route guarded."""

    def setUp(self) -> None:
        self._stack = patch_platform_tokens(profile_id="profile-9")
        app = FastAPI(dependencies=[Depends(platform_token.api_token_guard)])
        platform_token.install(app)

        @app.get("/api/whoami")
        async def whoami(principal: dict = Depends(platform_token.platform_principal)) -> dict:
            return principal

        @app.get("/api/open-looking")
        async def open_looking() -> dict:
            return {"ok": True}

        @app.get("/health")
        async def health() -> dict:
            return {"ok": True}

        self.client = TestClient(app)

    def tearDown(self) -> None:
        self._stack.close()

    def test_bearer_token(self) -> None:
        resp = self.client.get("/api/whoami", headers={"Authorization": f"Bearer {mint(username='kit.bearer')}"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["sub"], "profile-9")
        self.assertEqual(resp.json()["preferred_username"], "kit.bearer")

    def test_pp_at_iqw_cookie(self) -> None:
        self.client.cookies.set("pp_at_iqw", mint(username="kit.cookie"))
        resp = self.client.get("/api/whoami")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["preferred_username"], "kit.cookie")

    def test_no_token_is_401_token_missing(self) -> None:
        resp = self.client.get("/api/whoami")
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(resp.json(), {"error": {"code": "TOKEN_MISSING"}})

    def test_every_api_route_is_guarded(self) -> None:
        self.assertEqual(self.client.get("/api/open-looking").status_code, 401)
        self.assertEqual(self.client.get("/health").status_code, 200)

    def test_error_codes_reach_the_body(self) -> None:
        now = int(time.time())
        for token, code in (
            (mint(aud="dopams"), "TOKEN_AUDIENCE"),
            (mint(typ="JWT"), "TOKEN_TYPE"),
            (mint(iat=now - 900, exp=now - 600), "TOKEN_EXPIRED"),
            (mint(key=OTHER_KEY), "TOKEN_INVALID"),
        ):
            resp = self.client.get("/api/whoami", headers={"Authorization": f"Bearer {token}"})
            self.assertEqual(resp.status_code, 401)
            self.assertEqual(resp.json(), {"error": {"code": code}})

    def test_non_bearer_authorization_is_invalid(self) -> None:
        resp = self.client.get("/api/whoami", headers={"Authorization": "Basic a2l0OnByb2Jl"})
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(resp.json(), {"error": {"code": "TOKEN_INVALID"}})


class _FactoryCM:
    def __init__(self, session: MockAsyncSession) -> None:
        self.session = session

    def __call__(self):
        return self

    async def __aenter__(self) -> MockAsyncSession:
        return self.session

    async def __aexit__(self, *exc) -> None:
        return None


class UpsertProfileTests(AsyncTestCase):
    """OD-1 / D-P6-3: users are profiles keyed by the platform username."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        platform_token.reset_caches()
        self._patch = patch("database.get_session_factory", new=AsyncMock(return_value=_FactoryCM(self.db)))
        self._patch.start()

    async def asyncTearDown(self) -> None:
        self._patch.stop()
        platform_token.reset_caches()
        await super().asyncTearDown()

    async def test_first_request_inserts_profile_from_token(self) -> None:
        from models import User

        user_id = await upsert_profile(claims(username="kit.new", roles=["IO"], name="Kit Officer"))
        row = await self.db.get(User, user_id)
        self.assertEqual(row.platform_username, "kit.new")
        self.assertEqual(row.employee_id, "kit.new")
        self.assertEqual(row.full_name, "Kit Officer")
        self.assertEqual(row.role, "IO")
        self.assertFalse(hasattr(row, "password_hash"))

    async def test_existing_profile_is_reused_and_follows_the_token(self) -> None:
        from models import User

        existing = User(id="u-1", employee_id="EMP001", platform_username="EMP001", full_name="Old", role="IO", is_active=True)
        self.db.add(existing)
        user_id = await upsert_profile(claims(username="EMP001", roles=["SHO"], name="New Name"))
        self.assertEqual(user_id, "u-1")
        self.assertEqual(existing.full_name, "New Name")
        self.assertEqual(existing.role, "SHO")

    async def test_unknown_token_role_keeps_local_role(self) -> None:
        from models import User

        existing = User(id="u-2", employee_id="E2", platform_username="E2", full_name="X", role="IO", is_active=True)
        self.db.add(existing)
        await upsert_profile(claims(username="E2", roles=["Custom_Role"]))
        self.assertEqual(existing.role, "IO")

    async def test_employee_id_collision_gets_a_prefixed_employee_id(self) -> None:
        from models import User

        self.db.add(User(id="u-3", employee_id="kit.dup", platform_username="someone.else", full_name="Y", role="IO", is_active=True))
        user_id = await upsert_profile(claims(username="kit.dup"))
        row = await self.db.get(User, user_id)
        self.assertNotEqual(user_id, "u-3")
        self.assertEqual(row.employee_id, "platform:kit.dup")
        self.assertEqual(row.platform_username, "kit.dup")


if __name__ == "__main__":
    unittest.main()
