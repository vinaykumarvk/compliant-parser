"""Tests for Phase 2 RBAC on top of the platform principal (ADR-006 D-P6-3: no local sign-in)."""

from __future__ import annotations

import asyncio
import unittest

from fastapi import HTTPException

from auth import (
    PERMISSIONS,
    require_permission,
    require_role,
)


class TestPermissions(unittest.TestCase):
    def test_all_permissions_have_roles(self):
        for perm, roles in PERMISSIONS.items():
            self.assertIsInstance(roles, list)
            self.assertGreater(len(roles), 0, f"{perm} has no roles")

    def test_io_can_create_case(self):
        self.assertIn("IO", PERMISSIONS["create_case"])

    def test_clerk_can_create_case(self):
        self.assertIn("Clerk", PERMISSIONS["create_case"])

    def test_system_admin_can_manage_users(self):
        self.assertIn("System_Admin", PERMISSIONS["manage_users"])

    def test_io_cannot_manage_users(self):
        self.assertNotIn("IO", PERMISSIONS["manage_users"])

    def test_require_permission_unknown_raises(self):
        with self.assertRaises(ValueError):
            require_permission("nonexistent_permission")


class TestRBAC(unittest.TestCase):
    """Test role-based access via require_role and require_permission."""

    def test_role_dependency_returns_callable(self):
        from auth import require_role
        dep = require_role("IO", "Clerk")
        self.assertTrue(callable(dep))

    def test_permission_dependency_returns_callable(self):
        dep = require_permission("create_case")
        self.assertTrue(callable(dep))

    def test_role_check_passes_on_any_token_role(self):
        dep = require_role("IO")
        principal = {"sub": "u-1", "role": "SHO", "roles": ["SHO", "IO"]}
        result = asyncio.run(dep(payload=principal))
        self.assertEqual(result["role"], "IO")
        self.assertEqual(result["sub"], "u-1")

    def test_role_check_denies_without_matching_role(self):
        dep = require_role("System_Admin")
        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(dep(payload={"sub": "u-1", "role": "IO", "roles": ["IO"]}))
        self.assertEqual(ctx.exception.status_code, 403)

    def test_permission_check_uses_token_roles(self):
        dep = require_permission("manage_kb")
        result = asyncio.run(dep(payload={"sub": "u-1", "role": "IO", "roles": ["IO", "AI_Admin"]}))
        self.assertEqual(result["role"], "AI_Admin")
        with self.assertRaises(HTTPException):
            asyncio.run(dep(payload={"sub": "u-1", "role": "IO", "roles": ["IO"]}))


if __name__ == "__main__":
    unittest.main()
