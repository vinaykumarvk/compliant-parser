"""ADR-006 P6 follow-up: the users.role CHECK constraint is rebuilt to accept every UserRole (production's dated from
the first schema and rejected SHO / Zone_Officer / Senior_Command profiles)."""
import asyncio
import unittest

import migrations
from models import UserRole


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return self._rows


class _FakePgConn:
    """Records SQL; answers the constraint lookup with production's old constraint name."""

    class dialect:  # noqa: N801 - mirrors AsyncConnection.dialect
        name = "postgresql"

    def __init__(self):
        self.sql: list[str] = []

    async def execute(self, statement, *args, **kwargs):
        text = str(statement)
        self.sql.append(text)
        if "FROM pg_constraint" in text:
            return _Result([("userrole",)])
        return _Result([])


class _FakeSqliteConn(_FakePgConn):
    class dialect:  # noqa: N801
        name = "sqlite"


class UserRoleConstraintMigrationTest(unittest.TestCase):
    def setUp(self):
        self._orig = migrations._table_exists

        async def _exists(conn, table):
            return table == "users"

        migrations._table_exists = _exists

    def tearDown(self):
        migrations._table_exists = self._orig

    def test_registered_after_the_phase6_migrations(self):
        versions = [v for v, _ in migrations.MIGRATIONS]
        self.assertIn("20261213_005_userrole_constraint", versions)
        self.assertGreater(versions.index("20261213_005_userrole_constraint"), versions.index("20261213_004_audit_action_read"))

    def test_rebuilds_the_constraint_with_every_role(self):
        conn = _FakePgConn()
        asyncio.run(migrations._migration_userrole_constraint(conn))
        self.assertTrue(any('DROP CONSTRAINT IF EXISTS "userrole"' in s for s in conn.sql))
        add = [s for s in conn.sql if "ADD CONSTRAINT userrole" in s]
        self.assertEqual(len(add), 1)
        for role in UserRole:
            self.assertIn(f"'{role.value}'", add[0])
        for role in ("SHO", "Zone_Officer", "Senior_Command"):
            self.assertIn(f"'{role}'", add[0])

    def test_widens_enum_columns_to_the_model_width(self):
        conn = _FakePgConn()

        async def _exists(conn_, table):
            return table in ("users", "cases")

        migrations._table_exists = _exists
        asyncio.run(migrations._migration_enum_column_widths(conn))
        from models import Base

        role_w = Base.metadata.tables["users"].c["role"].type.length
        status_w = Base.metadata.tables["cases"].c["status"].type.length
        self.assertGreaterEqual(role_w, max(len(r.value) for r in UserRole))
        self.assertGreaterEqual(role_w, len("Senior_Command"))
        self.assertGreaterEqual(status_w, 20)
        self.assertEqual(
            conn.sql,
            [
                f"ALTER TABLE users ALTER COLUMN role TYPE VARCHAR({role_w})",
                f"ALTER TABLE cases ALTER COLUMN status TYPE VARCHAR({status_w})",
            ],
        )
        versions = [v for v, _ in migrations.MIGRATIONS]
        self.assertGreater(versions.index("20261213_006_enum_column_widths"), versions.index("20261213_005_userrole_constraint"))

    def test_sqlite_is_left_alone(self):
        conn = _FakeSqliteConn()
        asyncio.run(migrations._migration_userrole_constraint(conn))
        asyncio.run(migrations._migration_enum_column_widths(conn))
        self.assertEqual(conn.sql, [])


if __name__ == "__main__":
    unittest.main()
