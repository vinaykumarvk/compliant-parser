from __future__ import annotations

"""Transactional outbox and Pub/Sub relay for IQW platform events (ADR-006 D-P6-5).

Python twin of policing-apps packages/api-core/src/events/{envelope,outbox,audit}.ts:

- ``build_audit_envelope`` assembles an ``audit.event.v1`` message on the platform envelope
  (platform.event-envelope.v1, producer ``iqw``). ``data`` carries ids and classification only — never PII.
- ``enqueue_event`` adds the envelope to ``event_outbox`` in the caller's session, so it commits or rolls back with the
  audit row it describes (the table is created by migration 20261213_003_event_outbox).
- ``OutboxRelay`` publishes committed, unpublished rows in order. With ``EVENT_TRANSPORT=pubsub`` it uses
  google-cloud-pubsub (which honours ``PUBSUB_EMULATOR_HOST``) in project ``PUBSUB_PROJECT_ID``; the Pub/Sub topic id
  is the platform topic name (``audit.event.v1``). A failed publish increments ``attempts``, keeps ``last_error`` and
  leaves the row for the next sweep. Any other transport value leaves rows in the table (nothing leaves the process).
"""

import asyncio
import json
import logging
import os
import re
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Optional

import sqlalchemy as sa

logger = logging.getLogger(__name__)

PRODUCER = "iqw"
AUDIT_EVENT_TOPIC = "audit.event.v1"
DEFAULT_TENANT = "ap"
DEFAULT_NODES = ("ap",)

UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
CORRELATION_RE = re.compile(r"^[A-Za-z0-9-]{16,64}$")
TRACEPARENT_RE = re.compile(r"^[0-9a-f]{2}-([0-9a-f]{32})-[0-9a-f]{16}-[0-9a-f]{2}$")
NODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$")
TENANT_RE = re.compile(r"^[a-z][a-z0-9]*(-[a-z0-9]+)*$")
ACTOR_RE = re.compile(r"^[A-Za-z0-9._:@-]+$")
ACTION_RE = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z0-9_]+)+$")
RESOURCE_TYPE_RE = re.compile(r"^[a-z][a-z0-9]*(_[a-z0-9]+)*$")
RESOURCE_ID_RE = re.compile(r"^[A-Za-z0-9._:-]+$")
REASON_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")
EVENT_KEY_RE = re.compile(r"^[A-Za-z0-9._:-]+$")
OUTCOMES = ("success", "denied", "error")


class EventContractError(ValueError):
    """An envelope that would not validate against platform.event-envelope.v1 / audit.event.v1."""


# ---------------------------------------------------------------------------
# Normalisation (catalogue patterns)
# ---------------------------------------------------------------------------

def _slug(value: str) -> str:
    return re.sub(r"_+", "_", re.sub(r"[^a-z0-9]+", "_", value.lower())).strip("_")


def audit_resource_type(raw: Optional[str]) -> str:
    """resource.type: ``^[a-z][a-z0-9]*(_[a-z0-9]+)*$`` ("kb-entries" → "kb_entries"; empty → "unknown")."""
    s = _slug(str(raw or ""))
    if not s:
        return "unknown"
    s = s if s[0].isalpha() else f"r_{s}"
    return s[:64].rstrip("_")


def audit_resource_id(raw: Optional[str]) -> str:
    """resource.id: ``^[A-Za-z0-9._:-]+$``, at most 128 characters (empty → "none")."""
    s = re.sub(r"[^A-Za-z0-9._:-]+", "_", str(raw or "")).strip("_")[:128]
    return s or "none"


def audit_action(raw: str, resource_type: Optional[str] = None) -> str:
    """action: lower.dot form ``^[a-z][a-z0-9_]*(\\.[a-z0-9_]+)+$``, at most 96 characters. A single-segment action is
    qualified by the resource type ("create" on "cases" → "cases.create")."""
    parts = [p for p in (_slug(x) for x in str(raw or "").split(".")) if p]
    if not parts:
        parts = ["action"]
    if len(parts) == 1:
        parts.insert(0, audit_resource_type(resource_type or "audit"))
    if not parts[0][0].isalpha():
        parts[0] = f"a_{parts[0]}"
    out = ".".join(parts)
    if len(out) > 96:
        out = f"{parts[0][:40]}.{parts[-1][:40]}"
    return out


def outcome_of_status(status_code: Optional[int]) -> str:
    """2xx/3xx success; 401, 403, 429 denied; anything else error."""
    s = int(status_code or 0)
    if 200 <= s < 400:
        return "success"
    if s in (401, 403, 429):
        return "denied"
    return "error"


def correlation_id_for(inbound: Optional[str], traceparent: Optional[str] = None) -> str:
    """The request's X-Correlation-Id when it fits the envelope pattern, else the W3C trace id (from the inbound
    ``traceparent`` or the current span), else a fresh 32-hex trace-style id."""
    if inbound and CORRELATION_RE.match(inbound.strip()):
        return inbound.strip()
    if traceparent:
        m = TRACEPARENT_RE.match(traceparent.strip().lower())
        if m and m.group(1) != "0" * 32:
            return m.group(1)
    trace_id = _current_trace_id()
    return trace_id or secrets.token_hex(16)


def _current_trace_id() -> Optional[str]:
    try:
        from opentelemetry import trace

        ctx = trace.get_current_span().get_span_context()
        if ctx is not None and ctx.is_valid:
            return format(ctx.trace_id, "032x")
    except Exception:  # pragma: no cover - tracing never breaks auditing
        pass
    return None


def _scope(tenant: Optional[str], nodes: Optional[Iterable[str]]) -> dict[str, Any]:
    clean: list[str] = []
    for n in nodes or []:
        if isinstance(n, str) and 0 < len(n) <= 64 and NODE_RE.match(n) and n not in clean:
            clean.append(n)
    t = tenant if isinstance(tenant, str) and TENANT_RE.match(tenant) else DEFAULT_TENANT
    return {"tenant": t, "nodes": clean or list(DEFAULT_NODES)}


def _actor(sub: Optional[str]) -> dict[str, str]:
    s = re.sub(r"[^A-Za-z0-9._:@-]+", "_", str(sub or ""))[:128]
    if s and s not in ("anonymous", "system"):
        return {"sub": s, "kind": "user"}
    return {"sub": PRODUCER, "kind": "service"}


def _iso(ts: Optional[datetime]) -> str:
    ts = ts or datetime.now(timezone.utc)
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


# ---------------------------------------------------------------------------
# Envelope
# ---------------------------------------------------------------------------

def build_audit_envelope(
    *,
    audit_id: str,
    action: str,
    outcome: str,
    resource_type: Optional[str],
    resource_id: Optional[str],
    actor_sub: Optional[str],
    tenant: Optional[str],
    scope_nodes: Optional[Iterable[str]],
    correlation_id: Optional[str],
    reason_code: Optional[str] = None,
    occurred_at: Optional[datetime] = None,
) -> dict[str, Any]:
    """The audit.event.v1 platform envelope for one local audit row (event_key ``iqw:audit:<audit_id>``)."""
    audit_id = str(audit_id).lower()
    if not UUID_RE.match(audit_id):
        raise EventContractError(f"audit_id must be a uuid, got {audit_id!r}")
    rtype = audit_resource_type(resource_type)
    data: dict[str, Any] = {
        "audit_id": audit_id,
        "action": audit_action(action, rtype),
        "outcome": outcome,
        "resource": {"type": rtype, "id": audit_resource_id(resource_id)},
    }
    reason = re.sub(r"[^A-Z0-9_]+", "_", str(reason_code or "").upper())[:64]
    if REASON_RE.match(reason):
        data["reason_code"] = reason
    envelope = {
        "event_id": str(uuid.uuid4()),
        "event_key": f"{PRODUCER}:audit:{audit_id}",
        "schema": AUDIT_EVENT_TOPIC,
        "occurred_at": _iso(occurred_at),
        "producer": PRODUCER,
        "correlation_id": correlation_id if correlation_id and CORRELATION_RE.match(correlation_id) else correlation_id_for(None),
        "actor": _actor(actor_sub),
        "scope": _scope(tenant, scope_nodes),
        "data": data,
    }
    validate_audit_envelope(envelope)
    return envelope


def validate_audit_envelope(envelope: dict[str, Any]) -> None:
    """Structural check against platform.event-envelope.v1 + audit.event.v1 (the full JSON Schemas are applied in the
    tests and by the conformance kit). Raises EventContractError."""
    allowed = {"event_id", "event_key", "schema", "occurred_at", "producer", "correlation_id", "causation_id", "actor",
               "scope", "data_classification", "data"}
    errors: list[str] = []
    if set(envelope) - allowed:
        errors.append(f"unknown keys {sorted(set(envelope) - allowed)}")
    if not UUID_RE.match(str(envelope.get("event_id", ""))):
        errors.append("event_id")
    key = str(envelope.get("event_key", ""))
    if not (1 <= len(key) <= 256 and EVENT_KEY_RE.match(key)):
        errors.append("event_key")
    if envelope.get("schema") != AUDIT_EVENT_TOPIC:
        errors.append("schema")
    if envelope.get("producer") != PRODUCER:
        errors.append("producer")
    if not CORRELATION_RE.match(str(envelope.get("correlation_id", ""))):
        errors.append("correlation_id")
    actor = envelope.get("actor") or {}
    if set(actor) != {"sub", "kind"} or actor.get("kind") not in ("user", "service") or not ACTOR_RE.match(str(actor.get("sub", ""))):
        errors.append("actor")
    scope = envelope.get("scope") or {}
    nodes = scope.get("nodes")
    if (set(scope) != {"tenant", "nodes"} or not TENANT_RE.match(str(scope.get("tenant", ""))) or not isinstance(nodes, list)
            or not nodes or len(set(nodes)) != len(nodes) or not all(isinstance(n, str) and 0 < len(n) <= 64 and NODE_RE.match(n) for n in nodes)):
        errors.append("scope")
    data = envelope.get("data") or {}
    if set(data) - {"audit_id", "action", "outcome", "resource", "reason_code"}:
        errors.append("data keys")
    if not UUID_RE.match(str(data.get("audit_id", ""))):
        errors.append("data.audit_id")
    action = str(data.get("action", ""))
    if not (ACTION_RE.match(action) and len(action) <= 96):
        errors.append("data.action")
    if data.get("outcome") not in OUTCOMES:
        errors.append("data.outcome")
    res = data.get("resource") or {}
    if (set(res) != {"type", "id"} or not RESOURCE_TYPE_RE.match(str(res.get("type", "")))
            or not (1 <= len(str(res.get("id", ""))) <= 128 and RESOURCE_ID_RE.match(str(res.get("id", ""))))):
        errors.append("data.resource")
    if "reason_code" in data and not REASON_RE.match(str(data["reason_code"])):
        errors.append("data.reason_code")
    if errors:
        raise EventContractError("audit.event.v1 envelope invalid: " + ", ".join(errors))


def ordering_key_of(envelope: dict[str, Any]) -> str:
    """audit.event.v1 is keyed by data.audit_id (catalogue events.json)."""
    return str(envelope["data"]["audit_id"])


# ---------------------------------------------------------------------------
# Outbox write (caller's transaction)
# ---------------------------------------------------------------------------

_last_enqueued_at: Optional[datetime] = None


def _enqueue_time() -> datetime:
    """Strictly increasing within the process, so the relay's created_at order is the enqueue order."""
    global _last_enqueued_at
    now = datetime.now(timezone.utc)
    if _last_enqueued_at is not None and now <= _last_enqueued_at:
        now = _last_enqueued_at + timedelta(microseconds=1)
    _last_enqueued_at = now
    return now


def enqueue_event(db: Any, envelope: dict[str, Any]) -> Any:
    """Add the envelope to event_outbox in the caller's session (flushed and committed with the caller's work)."""
    from models import EventOutbox

    validate_audit_envelope(envelope)
    row = EventOutbox(
        id=envelope["event_id"],
        topic=envelope["schema"],
        event_key=envelope["event_key"],
        ordering_key=ordering_key_of(envelope),
        envelope=envelope,
        created_at=_enqueue_time(),
        attempts=0,
    )
    db.add(row)
    return row


# ---------------------------------------------------------------------------
# Relay
# ---------------------------------------------------------------------------

def event_transport() -> str:
    return (os.getenv("EVENT_TRANSPORT") or "").strip().lower()


def pubsub_project_id() -> str:
    return (os.getenv("PUBSUB_PROJECT_ID") or os.getenv("GOOGLE_CLOUD_PROJECT") or "").strip()


class PubSubTransport:
    """google-cloud-pubsub publisher; the topic id is the platform topic name. PUBSUB_EMULATOR_HOST is honoured by
    the client library itself (no credentials are needed against the emulator)."""

    def __init__(self, project_id: Optional[str] = None, publish_timeout: float = 10.0) -> None:
        from google.cloud import pubsub_v1

        self.project_id = project_id or pubsub_project_id()
        if not self.project_id:
            raise RuntimeError("EVENT_TRANSPORT=pubsub needs PUBSUB_PROJECT_ID")
        self._client = pubsub_v1.PublisherClient()
        self._timeout = publish_timeout
        self._known_topics: set[str] = set()

    def _ensure_topic(self, topic_path: str) -> None:
        if topic_path in self._known_topics:
            return
        from google.api_core import exceptions as gexc

        try:
            self._client.get_topic(request={"topic": topic_path})
        except gexc.NotFound:
            try:
                self._client.create_topic(request={"name": topic_path})
            except gexc.AlreadyExists:
                pass
        except gexc.PermissionDenied:
            pass  # publish-only identity: the topic is provisioned by the platform
        self._known_topics.add(topic_path)

    def publish_sync(self, topic: str, payload: bytes, attributes: dict[str, str]) -> str:
        topic_path = self._client.topic_path(self.project_id, topic)
        self._ensure_topic(topic_path)
        return self._client.publish(topic_path, payload, **attributes).result(timeout=self._timeout)

    async def publish(self, topic: str, payload: bytes, attributes: dict[str, str]) -> str:
        return await asyncio.to_thread(self.publish_sync, topic, payload, attributes)


def envelope_attributes(envelope: dict[str, Any]) -> dict[str, str]:
    """Pub/Sub attributes carried by every published envelope (as api-core envelopeHeaders)."""
    return {
        "schema": str(envelope.get("schema")),
        "producer": str(envelope.get("producer")),
        "event_id": str(envelope.get("event_id")),
        "correlation_id": str(envelope.get("correlation_id")),
    }


class OutboxRelay:
    """Publishes unpublished event_outbox rows oldest first. One sweep runs at a time per database (a transaction
    advisory lock on PostgreSQL; rows are claimed FOR UPDATE SKIP LOCKED). A row that failed ``max_attempts`` times is
    held (and holds the later rows of its ordering key)."""

    LOCK_KEY = "iqw.event_outbox"

    def __init__(self, session_factory: Any, transport: Any, *, batch_size: int = 100, max_attempts: int = 20,
                 interval_seconds: float = 0.5) -> None:
        self._factory = session_factory
        self._transport = transport
        self._batch = max(1, batch_size)
        self._max_attempts = max(1, max_attempts)
        self._interval = max(0.05, interval_seconds)
        self._task: Optional[asyncio.Task] = None
        self._stop = asyncio.Event()
        self._wake = asyncio.Event()

    async def sweep(self) -> dict[str, int]:
        from models import EventOutbox

        published = failed = 0
        async with self._factory() as session:
            postgres = session.bind is not None and session.bind.dialect.name == "postgresql"
            if postgres:
                got = (await session.execute(sa.text("SELECT pg_try_advisory_xact_lock(hashtext(:k))"), {"k": self.LOCK_KEY})).scalar()
                if not got:
                    await session.commit()
                    return {"published": 0, "failed": 0}
            stmt = (
                sa.select(EventOutbox)
                .where(EventOutbox.published_at.is_(None), EventOutbox.attempts < self._max_attempts)
                .order_by(EventOutbox.created_at, EventOutbox.id)
                .limit(self._batch)
            )
            if postgres:
                stmt = stmt.with_for_update(skip_locked=True)
            rows = list((await session.execute(stmt)).scalars().all())
            held_keys = set()
            if rows:
                held = await session.execute(
                    sa.select(EventOutbox.topic, EventOutbox.ordering_key).where(
                        EventOutbox.published_at.is_(None), EventOutbox.attempts >= self._max_attempts
                    )
                )
                held_keys = {(t, k) for t, k in held.all()}
            for row in rows:
                key = (row.topic, row.ordering_key)
                if key in held_keys:
                    continue
                envelope = row.envelope if isinstance(row.envelope, dict) else json.loads(row.envelope)
                try:
                    payload = json.dumps(envelope, separators=(",", ":")).encode("utf-8")
                    await self._transport.publish(row.topic, payload, envelope_attributes(envelope))
                    row.published_at = datetime.now(timezone.utc)
                    published += 1
                except Exception as exc:  # the row stays pending; later rows of its key wait for it
                    held_keys.add(key)
                    failed += 1
                    row.attempts = int(row.attempts or 0) + 1
                    row.last_error = f"{type(exc).__name__}: {exc}"[:2000]
                    log = logger.error if row.attempts >= self._max_attempts else logger.warning
                    log("event.outbox.publish_failed topic=%s event_key=%s attempts=%s error=%s",
                        row.topic, row.event_key, row.attempts, type(exc).__name__)
            await session.commit()
        return {"published": published, "failed": failed}

    def kick(self) -> None:
        self._wake.set()

    async def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                result = await self.sweep()
                if result["published"] + result["failed"] >= self._batch:
                    continue  # a full batch: more may be waiting
            except Exception as exc:
                logger.error("event.outbox.sweep_failed error=%s", type(exc).__name__)
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=self._interval)
            except asyncio.TimeoutError:
                pass
            self._wake.clear()

    def start(self) -> None:
        if self._task is None:
            self._stop.clear()
            self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=15)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self._task.cancel()
            self._task = None


_relay: Optional[OutboxRelay] = None


async def start_relay() -> Optional[OutboxRelay]:
    """Start the relay when EVENT_TRANSPORT=pubsub (app lifespan). Other transports keep events in the outbox."""
    global _relay
    transport = event_transport()
    if transport != "pubsub":
        if transport:
            logger.warning("EVENT_TRANSPORT=%s is not supported; events stay in event_outbox", transport)
        return None
    from database import get_session_factory

    _relay = OutboxRelay(await get_session_factory(), PubSubTransport())
    _relay.start()
    logger.info("event outbox relay started (pubsub)")
    return _relay


async def stop_relay() -> None:
    global _relay
    if _relay is not None:
        await _relay.stop()
        _relay = None


def kick_relay() -> None:
    """Ask the relay to sweep soon (after a commit that enqueued events)."""
    if _relay is not None:
        _relay.kick()
