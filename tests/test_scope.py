"""Token scope for IQW data (ADR-006 D-P6-4, CF-SCOPE): scope.py and every caller of it.

is_within_scope mirrors packages/authz isWithinScope (node === p || node.startsWith(p + ".")); scope_clause is the
SQL form with LIKE wildcards escaped. A token without nodes sees nothing; the former Zone_Officer empty-jurisdiction
fail-open is gone.
"""

from __future__ import annotations

import asyncio
import json
import unittest
from pathlib import Path

import sqlalchemy as sa
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import scope
from scope import (
    TENANT_ROOT,
    home_node,
    is_within_scope,
    scope_clause,
    scope_nodes,
    station_node_mapping,
    station_node_path,
)


def principal(roles, nodes, sub="caller-1"):
    return {"sub": sub, "role": roles[0] if roles else "", "roles": list(roles), "scope": {"tenant": "ap", "nodes": list(nodes)}}


class IsWithinScopeTests(unittest.TestCase):
    def test_equal_and_descendant_nodes_are_within(self):
        self.assertTrue(is_within_scope("ap.d01", ["ap.d01"]))
        self.assertTrue(is_within_scope("ap.d01.s011", ["ap.d01"]))
        self.assertTrue(is_within_scope("ap.d01.s011", ["ap"]))

    def test_prefix_without_dot_is_not_within(self):
        self.assertFalse(is_within_scope("ap.d010", ["ap.d01"]))
        self.assertFalse(is_within_scope("apx", ["ap"]))

    def test_ancestor_and_sibling_are_not_within(self):
        self.assertFalse(is_within_scope("ap", ["ap.d01"]))
        self.assertFalse(is_within_scope("ap.d02.s021", ["ap.d01"]))

    def test_no_nodes_or_no_node_path_is_never_within(self):
        self.assertFalse(is_within_scope("ap", []))
        self.assertFalse(is_within_scope("ap", None))
        self.assertFalse(is_within_scope(None, ["ap"]))
        self.assertFalse(is_within_scope("", ["ap"]))

    def test_accepts_a_principal(self):
        self.assertTrue(is_within_scope("ap.d01.s011", principal(["SHO"], ["ap.d01.s011"])))
        self.assertFalse(is_within_scope("ap.d01.s011", {"sub": "x", "role": "Zone_Officer"}))  # no scope at all

    def test_scope_nodes_and_home_node(self):
        p = principal(["SP"], ["ap.d01", "ap.d01.s011"])
        self.assertEqual(scope_nodes(p), ["ap.d01", "ap.d01.s011"])
        self.assertEqual(home_node(p), "ap.d01.s011")
        self.assertEqual(home_node({}), TENANT_ROOT)


class ScopeClauseTests(unittest.TestCase):
    NODES = ["ap", "ap.d01", "ap.d01.s011", "ap.d010", "ap.d_1", "ap.dX1.s1", "ap.d%1", "ap.d991"]

    def setUp(self):
        self.engine = sa.create_engine("sqlite://")
        self.meta = sa.MetaData()
        self.t = sa.Table("rec", self.meta, sa.Column("id", sa.Integer, primary_key=True), sa.Column("node_path", sa.Text))
        self.meta.create_all(self.engine)
        with self.engine.begin() as conn:
            conn.execute(self.t.insert(), [{"id": i, "node_path": n} for i, n in enumerate(self.NODES)])

    def visible(self, nodes):
        with self.engine.connect() as conn:
            rows = conn.execute(sa.select(self.t.c.node_path).where(scope_clause(self.t.c.node_path, nodes)))
            return sorted(r.node_path for r in rows)

    def test_district_sees_itself_and_descendants_only(self):
        self.assertEqual(self.visible(["ap.d01"]), ["ap.d01", "ap.d01.s011"])

    def test_state_sees_everything(self):
        self.assertEqual(self.visible(["ap"]), sorted(self.NODES))

    def test_like_wildcards_are_escaped(self):
        self.assertEqual(self.visible(["ap.d_1"]), ["ap.d_1"])
        self.assertEqual(self.visible(["ap.d%1"]), ["ap.d%1"])

    def test_no_nodes_sees_nothing(self):
        self.assertEqual(self.visible([]), [])
        self.assertEqual(self.visible({"sub": "x", "role": "Zone_Officer"}), [])

    def test_sql_matches_python_rule(self):
        for nodes in (["ap"], ["ap.d01"], ["ap.d01.s011"], ["ap.d_1"], ["ap.d09"], ["ap.d01", "ap.d991"]):
            self.assertEqual(self.visible(nodes), sorted(n for n in self.NODES if is_within_scope(n, nodes)), nodes)


class StationMappingTests(unittest.TestCase):
    def test_committed_mapping_is_station_id_to_ap_node(self):
        path = Path(scope.__file__).resolve().parent / "data" / "iqw-station-nodes.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        stations = data["stations"]
        self.assertTrue(stations)
        for station_id, node in stations.items():
            self.assertRegex(node, r"^ap(\.[A-Za-z0-9_-]+)*$", station_id)
        self.assertEqual(station_node_mapping(), stations)

    def test_unmapped_station_is_tenant_root(self):
        self.assertEqual(station_node_path("no-such-station"), TENANT_ROOT)
        self.assertEqual(station_node_path(None), TENANT_ROOT)


class _SqliteCaseDb(unittest.IsolatedAsyncioTestCase):
    """A real (SQLite) database with the IQW case tables: proves the SQL the routes run, not a mock."""

    async def asyncSetUp(self):
        from models import Base, Case, CaseDocument, OffenceType, PoliceStation, User

        self.engine = create_async_engine("sqlite+aiosqlite://")
        tables = [User.__table__, PoliceStation.__table__, OffenceType.__table__, Case.__table__, CaseDocument.__table__]
        async with self.engine.begin() as conn:
            await conn.run_sync(lambda c: Base.metadata.create_all(c, tables=tables))
        self.Session = async_sessionmaker(self.engine, expire_on_commit=False)
        from models import CaseStatus, CaseType

        async with self.Session() as s:
            s.add_all(
                [
                    PoliceStation(id="kit-ps-s011", station_code="S011", name="S011", node_path="ap.d01.s011"),
                    PoliceStation(id="kit-ps-d01", station_code="D01", name="D01", node_path="ap.d01"),
                    PoliceStation(id="kit-ps-hq", station_code="HQ", name="HQ"),  # unmapped -> tenant root
                    PoliceStation(id="kit-ps-s021", station_code="S021", name="S021", node_path="ap.d02.s021"),
                ]
            )
            await s.flush()
            for cid, ps, io in (
                ("kit-case-station", "kit-ps-s011", "io-1"),
                ("kit-case-district", "kit-ps-d01", "io-2"),
                ("kit-case-state", "kit-ps-hq", "io-2"),
                ("kit-case-other", "kit-ps-s021", "io-2"),
                ("case-no-station", None, "io-2"),
            ):
                s.add(Case(id=cid, police_station_id=ps, io_id=io, created_by=io, case_type=CaseType.Petition, status=CaseStatus.Complaint_Received))
            await s.commit()

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def ids(self, user):
        from cases import list_cases

        async with self.Session() as s:
            out = await list_cases(user, {"page_size": 100}, db=s)
        return sorted(item["id"] for item in out["items"]), {item["id"]: item["node_path"] for item in out["items"]}


class ListCasesScopeTests(_SqliteCaseDb):
    async def test_unmapped_station_takes_the_tenant_root(self):
        from models import PoliceStation

        async with self.Session() as s:
            self.assertEqual((await s.get(PoliceStation, "kit-ps-hq")).node_path, TENANT_ROOT)

    async def test_station_district_state_other_matrix(self):
        self.assertEqual((await self.ids(principal(["SHO"], ["ap.d01.s011"])))[0], ["kit-case-station"])
        self.assertEqual(
            (await self.ids(principal(["Zone_Officer"], ["ap.d01"])))[0], ["kit-case-district", "kit-case-station"]
        )
        ids, nodes = await self.ids(principal(["Senior_Command"], ["ap"]))
        self.assertEqual(ids, sorted(["case-no-station", "kit-case-district", "kit-case-other", "kit-case-state", "kit-case-station"]))
        self.assertEqual(nodes["kit-case-station"], "ap.d01.s011")
        self.assertEqual(nodes["kit-case-state"], "ap")
        self.assertEqual(nodes["case-no-station"], "ap")
        self.assertEqual((await self.ids(principal(["Zone_Officer"], ["ap.d09"])))[0], [])

    async def test_zone_officer_with_no_ids_sees_nothing(self):
        """The former fail-open (senior_dashboard.py:418, a Zone_Officer with empty jurisdiction ids saw every
        station) is gone: no scope nodes -> no cases, for every role, admins included."""
        self.assertEqual((await self.ids({"sub": "z", "role": "Zone_Officer", "jurisdiction_ids": []}))[0], [])
        self.assertEqual((await self.ids(principal(["Zone_Officer"], [])))[0], [])
        self.assertEqual((await self.ids(principal(["System_Admin"], [])))[0], [])

    async def test_admin_role_does_not_widen_scope(self):
        self.assertEqual((await self.ids(principal(["System_Admin"], ["ap.d01.s011"])))[0], ["kit-case-station"])

    async def test_io_sees_only_own_cases_within_scope(self):
        self.assertEqual((await self.ids(principal(["IO"], ["ap.d01"], sub="io-1")))[0], ["kit-case-station"])
        self.assertEqual((await self.ids(principal(["IO"], ["ap.d02"], sub="io-1")))[0], [])

    async def test_direct_case_access_is_scoped(self):
        from cases import ensure_case_access, ensure_station_in_scope

        async with self.Session() as s:
            await ensure_case_access("kit-case-station", principal(["SHO"], ["ap.d01"]), s)
            for user in (principal(["SHO"], ["ap.d02"]), principal(["System_Admin"], []), {"sub": "z", "role": "Zone_Officer"}):
                with self.assertRaises(HTTPException) as ctx:
                    await ensure_case_access("kit-case-station", user, s)
                self.assertEqual(ctx.exception.status_code, 403)
            await ensure_station_in_scope("kit-ps-s011", principal(["SHO"], ["ap.d01.s011"]), s)
            with self.assertRaises(HTTPException):
                await ensure_station_in_scope("kit-ps-s021", principal(["SHO"], ["ap.d01.s011"]), s)


class DashboardScopeTests(unittest.TestCase):
    def station(self, sid, node):
        from models import PoliceStation

        return PoliceStation(id=sid, station_code=sid, name=sid, node_path=node)

    def test_zone_officer_without_ids_or_nodes_is_denied(self):
        from senior_dashboard import (
            DashboardAuthorizationError,
            _station_allowed_for_user,
            normalize_filters,
            resolve_dashboard_filters,
        )

        st = self.station("ps-a", "ap.d01.s011")
        self.assertFalse(_station_allowed_for_user({"sub": "z", "role": "Zone_Officer", "jurisdiction_ids": []}, st))
        self.assertFalse(_station_allowed_for_user({"sub": "z", "role": "Zone_Officer"}, st))
        with self.assertRaises(DashboardAuthorizationError):
            resolve_dashboard_filters({"sub": "z", "role": "Zone_Officer", "jurisdiction_ids": []}, normalize_filters(), [st])

    def test_station_allowed_follows_token_nodes(self):
        from senior_dashboard import _station_allowed_for_user

        st = self.station("ps-a", "ap.d01.s011")
        self.assertTrue(_station_allowed_for_user(principal(["Zone_Officer"], ["ap.d01"]), st))
        self.assertFalse(_station_allowed_for_user(principal(["Zone_Officer"], ["ap.d02"]), st))
        self.assertFalse(_station_allowed_for_user(principal(["Senior_Command"], ["ap.d02"]), st))

    def test_requested_station_outside_scope_is_refused(self):
        from senior_dashboard import DashboardAuthorizationError, normalize_filters, resolve_dashboard_filters

        stations = [self.station("ps-a", "ap.d01.s011"), self.station("ps-b", "ap.d02.s021")]
        user = principal(["SHO"], ["ap.d01.s011"])
        resolve_dashboard_filters(user, normalize_filters(police_station_id="ps-a"), stations)
        with self.assertRaises(DashboardAuthorizationError):
            resolve_dashboard_filters(user, normalize_filters(police_station_id="ps-b"), stations)

    def test_background_job_runs_with_captured_scope_only(self):
        from senior_dashboard import _user_payload_from_model

        self.assertEqual(_user_payload_from_model(None, "u1")["scope"], {"nodes": []})
        self.assertNotEqual(_user_payload_from_model(None, "u1")["role"], "System_Admin")
        self.assertEqual(_user_payload_from_model(None, "u1", ["ap.d01"])["scope"], {"nodes": ["ap.d01"]})


class KnowledgeScopeTests(unittest.TestCase):
    def test_case_kb_hits_are_tied_to_parse_records(self):
        from api_v1 import _kb_item_record_id

        rid = "0b0e4c52-0c3e-4f5c-9a55-1f2f3a4b5c6d"
        self.assertEqual(_kb_item_record_id({"source_uri": f"complaint-parser://history/{rid}"}), rid)
        self.assertEqual(_kb_item_record_id({"metadata": {"complaint_parser_record_id": rid}}), rid)
        self.assertIsNone(_kb_item_record_id({"source_uri": "https://example.invalid/x"}))

    def test_case_kb_filter_drops_out_of_scope_and_untied_hits(self):
        import api_v1

        engine = create_async_engine("sqlite+aiosqlite://")
        meta = sa.MetaData()
        pr = sa.Table("parse_records", meta, sa.Column("id", sa.Text, primary_key=True), sa.Column("node_path", sa.Text))

        async def run():
            async with engine.begin() as conn:
                await conn.run_sync(meta.create_all)
                await conn.execute(pr.insert(), [{"id": "r1", "node_path": "ap.d01.s011"}, {"id": "r2", "node_path": "ap.d02"}])
            hits = {
                "items": [
                    {"source_uri": "complaint-parser://history/r1"},
                    {"source_uri": "complaint-parser://history/r2"},
                    {"title": "no record"},
                ]
            }
            orig_engine, orig_table = api_v1.get_engine, api_v1.parse_records

            async def fake_engine():
                return engine

            api_v1.get_engine, api_v1.parse_records = fake_engine, pr
            try:
                return await api_v1._scope_case_kb_results(hits, principal(["SHO"], ["ap.d01"]), 5)
            finally:
                api_v1.get_engine, api_v1.parse_records = orig_engine, orig_table

        out = asyncio.run(run())
        self.assertEqual(out["items"], [{"source_uri": "complaint-parser://history/r1"}])
        asyncio.run(engine.dispose())


class TelemetryTests(unittest.TestCase):
    def make_client(self):
        from telemetry import setup_telemetry

        app = FastAPI()

        @app.get("/probe")
        async def probe():
            from telemetry import current_correlation_id

            return {"correlation_id": current_correlation_id()}

        setup_telemetry(app)
        return TestClient(app)

    def test_correlation_id_is_echoed_and_visible_to_the_handler(self):
        client = self.make_client()
        cid = "kitcorr-0123456789abcdef01234567"
        res = client.get("/probe", headers={"X-Correlation-Id": cid, "traceparent": "00-" + "a" * 32 + "-" + "b" * 16 + "-01"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.headers["X-Correlation-Id"], cid)
        self.assertEqual(res.json()["correlation_id"], cid)

    def test_missing_or_malformed_correlation_id_is_replaced(self):
        client = self.make_client()
        minted = client.get("/probe").headers["X-Correlation-Id"]
        self.assertRegex(minted, r"^iqw-[0-9a-f]{32}$")
        bad = client.get("/probe", headers={"X-Correlation-Id": "bad id\twith spaces"}).headers["X-Correlation-Id"]
        self.assertRegex(bad, r"^iqw-[0-9a-f]{32}$")


if __name__ == "__main__":
    unittest.main()
