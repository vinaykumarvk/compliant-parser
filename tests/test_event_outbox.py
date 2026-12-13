"""ADR-006 P6-05 (D-P6-5): audit.event.v1 through the transactional outbox and the Pub/Sub relay."""

from __future__ import annotations

import asyncio
import json
import os
import re
import tempfile
import unittest
import uuid
from pathlib import Path

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from audit import (
    AuditRequestContext,
    _audit_ctx,
    audit_decision,
    log_audit_event,
    note_record_node,
)
from event_outbox import (
    EventContractError,
    OutboxRelay,
    build_audit_envelope,
    correlation_id_for,
    enqueue_event,
    envelope_attributes,
)
from models import EventOutbox
from tests.conftest import AsyncTestCase

REPO = Path(__file__).resolve().parents[1]
SCHEMAS = REPO / ".platform-conformance" / "schemas"
TOKEN_SUB = "0b6f3f8e-7f53-4d6f-9d38-1e5c2f0a9b11"


def _principal(nodes=("ap.d01.s011",), tenant="ap"):
    return {
        "sub": "local-profile-id",
        "platform_sub": TOKEN_SUB,
        "preferred_username": "kit.station",
        "roles": ["SHO"],
        "scope": {"tenant": tenant, "nodes": list(nodes)},
    }


def _validate_with_catalogue_schemas(envelope: dict) -> None:
    """platform.event-envelope.v1 + topics/audit.event.v1 (vendored byte-identical copies of the catalogue)."""
    from jsonschema import Draft202012Validator, FormatChecker

    env_schema = json.loads((SCHEMAS / "platform.event-envelope.v1.json").read_text())
    topic_schema = json.loads((SCHEMAS / "topics" / "audit.event.v1.json").read_text())
    checker = FormatChecker()
    Draft202012Validator(env_schema, format_checker=checker).validate(envelope)
    Draft202012Validator(topic_schema, format_checker=checker).validate(envelope["data"])


class TestAuditEnvelope(unittest.TestCase):
    def _envelope(self, **overrides):
        args = dict(
            audit_id=str(uuid.uuid4()),
            action="Upload",
            outcome="success",
            resource_type="cases",
            resource_id="kit-case-station",
            actor_sub=TOKEN_SUB,
            tenant="ap",
            scope_nodes=["ap.d01.s011"],
            correlation_id="kitcorr-0123456789abcdef01234567",
        )
        args.update(overrides)
        return build_audit_envelope(**args)

    def test_envelope_validates_against_catalogue_schemas(self):
        env = self._envelope(reason_code="forbidden")
        _validate_with_catalogue_schemas(env)
        self.assertEqual(env["schema"], "audit.event.v1")
        self.assertEqual(env["producer"], "iqw")
        self.assertEqual(env["event_key"], f"iqw:audit:{env['data']['audit_id']}")
        self.assertEqual(env["actor"], {"sub": TOKEN_SUB, "kind": "user"})
        self.assertEqual(env["scope"], {"tenant": "ap", "nodes": ["ap.d01.s011"]})
        self.assertEqual(env["data"]["reason_code"], "FORBIDDEN")
        self.assertEqual(uuid.UUID(env["event_id"]).version, 4)

    def test_data_has_ids_and_classification_only(self):
        env = self._envelope()
        self.assertEqual(set(env["data"]), {"audit_id", "action", "outcome", "resource"})
        self.assertEqual(env["data"]["action"], "cases.upload")
        self.assertEqual(env["data"]["resource"], {"type": "cases", "id": "kit-case-station"})

    def test_service_actor_and_default_scope_without_principal(self):
        env = self._envelope(actor_sub=None, tenant=None, scope_nodes=None)
        _validate_with_catalogue_schemas(env)
        self.assertEqual(env["actor"], {"sub": "iqw", "kind": "service"})
        self.assertEqual(env["scope"], {"tenant": "ap", "nodes": ["ap"]})

    def test_names_are_normalised_to_catalogue_patterns(self):
        env = self._envelope(action="kb-entries.Promote!", resource_type="KB Entries", resource_id="a b/c")
        _validate_with_catalogue_schemas(env)
        self.assertEqual(env["data"]["action"], "kb_entries.promote")
        self.assertEqual(env["data"]["resource"], {"type": "kb_entries", "id": "a_b_c"})

    def test_audit_id_must_be_uuid(self):
        with self.assertRaises(EventContractError):
            self._envelope(audit_id="not-a-uuid")

    def test_correlation_id_prefers_request_header_then_trace_id(self):
        self.assertEqual(correlation_id_for("kitcorr-0123456789abcdef01234567"), "kitcorr-0123456789abcdef01234567")
        trace = "4bf92f3577b34da6a3ce929d0e0e4736"
        self.assertEqual(correlation_id_for("bad id!", f"00-{trace}-00f067aa0ba902b7-01"), trace)
        self.assertEqual(correlation_id_for(None, f"00-{trace}-00f067aa0ba902b7-01"), trace)
        self.assertRegex(correlation_id_for(None, None), r"^[A-Za-z0-9-]{16,64}$")

    def test_pubsub_attributes(self):
        env = self._envelope()
        self.assertEqual(envelope_attributes(env), {
            "schema": "audit.event.v1", "producer": "iqw", "event_id": env["event_id"],
            "correlation_id": env["correlation_id"],
        })


class TestAuditDecision(unittest.TestCase):
    def test_case_create_is_audited_as_success(self):
        d = audit_decision("POST", "/api/v1/cases/", 201, "/api/v1/cases/", {})
        self.assertEqual((d.event_action, d.outcome, d.action_type), ("cases.create", "success", "Upload"))

    def test_forbidden_write_is_denied(self):
        d = audit_decision("POST", "/api/v1/admin/kb-entries", 403, "/api/v1/admin/kb-entries", {})
        self.assertEqual((d.event_action, d.outcome, d.reason_code), ("kb_entries.create", "denied", "FORBIDDEN"))

    def test_out_of_scope_record_404_is_denied(self):
        d = audit_decision("GET", "/api/history/r1", 404, "/api/history/{record_id}", {"record_id": "r1"})
        self.assertEqual((d.outcome, d.reason_code, d.resource_id, d.action_type),
                         ("denied", "NOT_FOUND_OR_OUT_OF_SCOPE", "r1", "Read"))
        d = audit_decision("GET", "/api/v1/cases/c1/timeline", 404, "/api/v1/cases/{case_id}/timeline", {"case_id": "c1"})
        self.assertEqual(d.outcome, "denied")

    def test_every_personal_detail_read_is_audited(self):
        for route, params in (
            ("/api/history/{record_id}", {"record_id": "r1"}),
            ("/api/v1/cases/{case_id}", {"case_id": "c1"}),
            ("/api/rewrite-requests/{rewrite_request_id}", {"rewrite_request_id": "w1"}),
            ("/api/v1/documents/{document_id}/content", {"document_id": "d1"}),
        ):
            d = audit_decision("GET", route, 200, route, params)
            self.assertIsNotNone(d, route)
            self.assertEqual((d.action_type, d.outcome), ("Read", "success"))
            self.assertTrue(d.event_action.endswith("read"), d.event_action)
        d = audit_decision("GET", "/api/v1/documents/d1/content", 200, "/api/v1/documents/{document_id}/content", {"document_id": "d1"})
        self.assertEqual((d.event_action, d.resource_type, d.resource_id), ("documents.content_read", "documents", "d1"))

    def test_exports_status_changes_and_document_writes(self):
        d = audit_decision("GET", "/api/history/r1/pdf", 200, "/api/history/{record_id}/pdf", {"record_id": "r1"})
        self.assertEqual((d.action_type, d.event_action), ("Export", "history.export"))
        d = audit_decision("GET", "/api/v1/generated-documents/g1/export", 200, "/api/v1/generated-documents/{doc_id}/export", {"doc_id": "g1"})
        self.assertEqual(d.event_action, "generated_documents.export")
        d = audit_decision("PATCH", "/api/v1/cases/c1/status", 200, "/api/v1/cases/{case_id}/status", {"case_id": "c1"})
        self.assertEqual((d.event_action, d.resource_id), ("cases.status_change", "c1"))
        d = audit_decision("POST", "/api/v1/cases/c1/documents", 201, "/api/v1/cases/{case_id}/documents", {"case_id": "c1"})
        self.assertEqual(d.event_action, "cases.documents")
        d = audit_decision("DELETE", "/api/history/r1", 200, "/api/history/{record_id}", {"record_id": "r1"})
        self.assertEqual((d.action_type, d.event_action), ("Delete", "history.delete"))
        d = audit_decision("POST", "/api/v1/kis/facts/f1:approve", 200, "/api/v1/admin/kis/facts/{fact_id}:approve", {"fact_id": "f1"})
        self.assertEqual(d.event_action, "facts.approve")

    def test_plain_lists_and_health_are_not_audited(self):
        self.assertIsNone(audit_decision("GET", "/api/v1/cases/", 200, "/api/v1/cases/", {}))
        self.assertIsNone(audit_decision("GET", "/api/health", 200, "/api/health", {}))
        self.assertIsNone(audit_decision("GET", "/health", 200, "/health", {}))
        self.assertIsNone(audit_decision("GET", "/api/v1/cases/", 401, "/api/v1/cases/", {}))


class TestAuditRowAndEventShareTheTransaction(AsyncTestCase):
    async def test_log_audit_event_enqueues_one_event_in_the_same_session(self):
        ctx = AuditRequestContext(state={"platform_principal": _principal()},
                                  correlation_id="kitcorr-0123456789abcdef01234567")
        token = _audit_ctx.set(ctx)
        try:
            note_record_node("ap.d01.s011")
            entry = await log_audit_event("u1", "Upload", "cases", "kit-case-station", db=self.db,
                                          event_action="cases.create", outcome="success")
        finally:
            _audit_ctx.reset(token)
        rows = list(self.db._store.get("event_outbox", {}).values())
        self.assertEqual(len(rows), 1)
        env = rows[0].envelope
        _validate_with_catalogue_schemas(env)
        self.assertEqual(env["data"]["audit_id"], entry["id"])
        self.assertEqual(rows[0].event_key, f"iqw:audit:{entry['id']}")
        self.assertEqual(rows[0].ordering_key, entry["id"])
        self.assertEqual(env["correlation_id"], "kitcorr-0123456789abcdef01234567")
        self.assertEqual(env["actor"], {"sub": TOKEN_SUB, "kind": "user"})
        self.assertEqual(env["scope"], {"tenant": "ap", "nodes": ["ap.d01.s011"]})
        self.assertEqual(ctx.events, 1)

    async def test_token_nodes_when_no_record_node(self):
        ctx = AuditRequestContext(state={"platform_principal": _principal(nodes=("ap.d01", "ap.d02"))})
        token = _audit_ctx.set(ctx)
        try:
            await log_audit_event("u1", "KB_Update", "admin", None, details={"status_code": 403}, db=self.db)
        finally:
            _audit_ctx.reset(token)
        env = list(self.db._store["event_outbox"].values())[0].envelope
        self.assertEqual(env["scope"]["nodes"], ["ap.d01", "ap.d02"])
        self.assertEqual(env["data"]["outcome"], "denied")
        self.assertRegex(env["correlation_id"], r"^[A-Za-z0-9-]{16,64}$")


class _FakeTransport:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.sent: list[tuple[str, dict, dict]] = []

    async def publish(self, topic, payload, attributes):
        if self.fail:
            raise RuntimeError("emulator unavailable")
        self.sent.append((topic, json.loads(payload), attributes))
        return str(len(self.sent))


class TestOutboxRelay(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.engine = create_async_engine(f"sqlite+aiosqlite:///{self._tmp.name}/outbox.db")
        from migrations import MIGRATIONS, _migration_event_outbox

        self.assertIn(("20261213_003_event_outbox", _migration_event_outbox), MIGRATIONS)
        for _ in range(2):  # the migration is idempotent: a second run changes nothing
            async with self.engine.begin() as conn:
                await _migration_event_outbox(conn)
        self.factory = async_sessionmaker(self.engine, class_=AsyncSession, expire_on_commit=False)

    async def asyncTearDown(self):
        await self.engine.dispose()
        self._tmp.cleanup()

    def _env(self):
        return build_audit_envelope(audit_id=str(uuid.uuid4()), action="cases.create", outcome="success",
                                    resource_type="cases", resource_id="c1", actor_sub=TOKEN_SUB, tenant="ap",
                                    scope_nodes=["ap.d01.s011"], correlation_id="kitcorr-0123456789abcdef01234567")

    async def _pending(self):
        async with self.factory() as s:
            return (await s.execute(sa.select(sa.func.count()).select_from(EventOutbox).where(EventOutbox.published_at.is_(None)))).scalar()

    async def test_migration_creates_event_outbox(self):
        async with self.engine.connect() as conn:
            cols = await conn.run_sync(lambda c: {col["name"] for col in sa.inspect(c).get_columns("event_outbox")})
        self.assertTrue({"id", "topic", "event_key", "ordering_key", "envelope", "created_at", "published_at",
                         "attempts", "last_error"} <= cols)

    async def test_relay_publishes_committed_rows_once(self):
        envs = [self._env(), self._env()]
        async with self.factory() as s:
            for e in envs:
                enqueue_event(s, e)
            await s.commit()
        transport = _FakeTransport()
        relay = OutboxRelay(self.factory, transport)
        self.assertEqual(await relay.sweep(), {"published": 2, "failed": 0})
        self.assertEqual([m[1]["event_id"] for m in transport.sent], [e["event_id"] for e in envs])
        self.assertEqual({m[0] for m in transport.sent}, {"audit.event.v1"})
        self.assertEqual(transport.sent[0][2]["producer"], "iqw")
        self.assertEqual(await relay.sweep(), {"published": 0, "failed": 0})
        self.assertEqual(await self._pending(), 0)

    async def test_rolled_back_transaction_publishes_nothing(self):
        async with self.factory() as s:
            enqueue_event(s, self._env())
            await s.flush()
            await s.rollback()
        transport = _FakeTransport()
        self.assertEqual(await OutboxRelay(self.factory, transport).sweep(), {"published": 0, "failed": 0})
        self.assertEqual(transport.sent, [])

    async def test_failed_publish_is_retried_and_recorded(self):
        async with self.factory() as s:
            enqueue_event(s, self._env())
            await s.commit()
        failing = _FakeTransport(fail=True)
        relay = OutboxRelay(self.factory, failing, max_attempts=2)
        self.assertEqual(await relay.sweep(), {"published": 0, "failed": 1})
        async with self.factory() as s:
            row = (await s.execute(sa.select(EventOutbox))).scalars().one()
            self.assertEqual(row.attempts, 1)
            self.assertIn("emulator unavailable", row.last_error)
        ok = _FakeTransport()
        self.assertEqual(await OutboxRelay(self.factory, ok, max_attempts=2).sweep(), {"published": 1, "failed": 0})
        self.assertEqual(await self._pending(), 0)

    async def test_row_past_max_attempts_is_held(self):
        async with self.factory() as s:
            enqueue_event(s, self._env())
            await s.commit()
        await OutboxRelay(self.factory, _FakeTransport(fail=True), max_attempts=1).sweep()
        ok = _FakeTransport()
        self.assertEqual(await OutboxRelay(self.factory, ok, max_attempts=1).sweep(), {"published": 0, "failed": 0})
        self.assertEqual(ok.sent, [])

    async def test_duplicate_event_key_is_rejected(self):
        env = self._env()
        async with self.factory() as s:
            enqueue_event(s, env)
            await s.commit()
        dup = dict(env, event_id=str(uuid.uuid4()))
        with self.assertRaises(sa.exc.IntegrityError):
            async with self.factory() as s:
                enqueue_event(s, dup)
                await s.commit()


@unittest.skipUnless(os.getenv("PUBSUB_EMULATOR_HOST"), "needs a Pub/Sub emulator (CI starts one)")
class TestPubSubTransportAgainstEmulator(unittest.IsolatedAsyncioTestCase):
    async def test_publish_reaches_a_subscription(self):
        from google.cloud import pubsub_v1

        from event_outbox import PubSubTransport

        project = os.getenv("PUBSUB_PROJECT_ID") or "iqw-tests"
        transport = PubSubTransport(project_id=project)
        publisher = pubsub_v1.PublisherClient()
        subscriber = pubsub_v1.SubscriberClient()
        topic_path = publisher.topic_path(project, "audit.event.v1")
        transport._ensure_topic(topic_path)
        sub_path = subscriber.subscription_path(project, f"iqw-test-{uuid.uuid4().hex[:8]}")
        subscriber.create_subscription(request={"name": sub_path, "topic": topic_path})
        env = build_audit_envelope(audit_id=str(uuid.uuid4()), action="cases.create", outcome="success",
                                   resource_type="cases", resource_id="c1", actor_sub=TOKEN_SUB, tenant="ap",
                                   scope_nodes=["ap"], correlation_id="kitcorr-0123456789abcdef01234567")
        await transport.publish("audit.event.v1", json.dumps(env).encode(), envelope_attributes(env))
        got = []
        for _ in range(20):
            resp = subscriber.pull(request={"subscription": sub_path, "max_messages": 10}, timeout=5)
            got += [json.loads(m.message.data) for m in resp.received_messages]
            if got:
                break
            await asyncio.sleep(0.5)
        subscriber.delete_subscription(request={"subscription": sub_path})
        self.assertEqual([g["event_id"] for g in got], [env["event_id"]])


if __name__ == "__main__":
    unittest.main()
