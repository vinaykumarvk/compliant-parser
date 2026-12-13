from __future__ import annotations

"""Audit logging and document integrity utilities for the IQW platform."""

import contextvars
import hashlib
import json
import logging
import re
import uuid as _uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import sqlalchemy as sa
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import Response

from event_outbox import (
    audit_action,
    audit_resource_type,
    build_audit_envelope,
    correlation_id_for,
    enqueue_event,
    kick_relay,
    outcome_of_status,
)
from models import AuditLog

logger = logging.getLogger(__name__)
AUDIT_RETENTION_YEARS = 7


# ---------------------------------------------------------------------------
# Request audit context (ADR-006 D-P6-5)
# ---------------------------------------------------------------------------

@dataclass
class AuditRequestContext:
    """What the audit.event.v1 envelope needs from the request being served. ``state`` is the request's
    ``scope["state"]`` (platform_token stores the verified principal there); ``record_node`` is the hierarchy node of
    the record the request addressed, noted by the scope checks."""

    state: dict = field(default_factory=dict)
    correlation_id: Optional[str] = None
    traceparent: Optional[str] = None
    record_node: Optional[str] = None
    events: int = 0
    _resolved: Optional[str] = None

    def resolved_correlation_id(self) -> str:
        """The request's X-Correlation-Id, else its W3C trace id (fixed for the whole request)."""
        if self._resolved is None:
            self._resolved = correlation_id_for(self.correlation_id, self.traceparent)
        return self._resolved

    @property
    def principal(self) -> Optional[dict]:
        p = self.state.get("platform_principal") if isinstance(self.state, dict) else None
        return p if isinstance(p, dict) else None


_audit_ctx: contextvars.ContextVar[Optional[AuditRequestContext]] = contextvars.ContextVar("iqw_audit_ctx", default=None)


def current_audit_context() -> Optional[AuditRequestContext]:
    return _audit_ctx.get()


def note_record_node(node_path: Optional[str]) -> None:
    """Scope checks call this with the node of the record a request addresses (the event's scope.nodes)."""
    ctx = _audit_ctx.get()
    if ctx is not None and isinstance(node_path, str) and node_path:
        ctx.record_node = node_path


def _event_fields(ctx: Optional[AuditRequestContext]) -> dict[str, Any]:
    """actor / tenant / nodes / correlation for an event raised while serving ``ctx`` (None: the service acts)."""
    if ctx is None:
        return {"actor_sub": None, "tenant": None, "scope_nodes": None, "correlation_id": correlation_id_for(None)}
    principal = ctx.principal or {}
    scope = principal.get("scope") if isinstance(principal.get("scope"), dict) else {}
    token_nodes = [n for n in (scope.get("nodes") or []) if isinstance(n, str) and n]
    nodes = [ctx.record_node] if ctx.record_node else token_nodes
    return {
        "actor_sub": principal.get("platform_sub") or principal.get("preferred_username"),
        "tenant": scope.get("tenant"),
        "scope_nodes": nodes,
        "correlation_id": ctx.resolved_correlation_id(),
    }

# ---------------------------------------------------------------------------
# DEPRECATED: in-memory audit store — kept as an empty list for backward
# compatibility.  New code MUST use the async ORM functions below instead.
# This will be removed in a future release.
# ---------------------------------------------------------------------------
_audit_log_store: list[dict] = []


# ---------------------------------------------------------------------------
# SHA-256 helper
# ---------------------------------------------------------------------------

def compute_sha256(file_bytes: bytes) -> str:
    """Return the hex-encoded SHA-256 digest of *file_bytes*."""
    return hashlib.sha256(file_bytes).hexdigest()


# ---------------------------------------------------------------------------
# ORM → dict helper
# ---------------------------------------------------------------------------

def _audit_to_dict(entry: AuditLog) -> dict:
    """Convert an ``AuditLog`` ORM instance to a plain dict whose keys match
    the legacy in-memory format."""
    return {
        "id": entry.id,
        "user_id": entry.user_id,
        "action_type": entry.action_type.value if hasattr(entry.action_type, "value") else entry.action_type,
        "entity_type": entry.entity_type,
        "entity_id": entry.entity_id,
        "action_details": entry.action_details,
        "ip_address": entry.ip_address,
        "session_id": entry.session_id,
        "previous_hash": entry.previous_hash,
        "entry_hash": entry.entry_hash,
        "hash_algorithm": "sha256",
        "timestamp": entry.timestamp.isoformat() if entry.timestamp else None,
        "retention_years": AUDIT_RETENTION_YEARS,
    }


def _audit_action_value(action_type: Any) -> Any:
    return action_type.value if hasattr(action_type, "value") else action_type


def _audit_hash_material(entry: AuditLog, previous_hash: Optional[str]) -> dict[str, Any]:
    timestamp = entry.timestamp.isoformat() if entry.timestamp else None
    return {
        "id": entry.id,
        "user_id": entry.user_id,
        "action_type": _audit_action_value(entry.action_type),
        "entity_type": entry.entity_type,
        "entity_id": entry.entity_id,
        "action_details": entry.action_details,
        "ip_address": entry.ip_address,
        "session_id": entry.session_id,
        "timestamp": timestamp,
        "created_by": entry.created_by,
        "previous_hash": previous_hash,
    }


def compute_audit_entry_hash(entry: AuditLog, previous_hash: Optional[str] = None) -> str:
    """Return the canonical SHA-256 hash for one audit-log entry."""
    material = _audit_hash_material(entry, previous_hash)
    encoded = json.dumps(
        material,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


async def _latest_audit_hash(db: AsyncSession) -> Optional[str]:
    stmt = select(AuditLog).order_by(AuditLog.timestamp.desc(), AuditLog.id.desc()).limit(50)
    result = await db.execute(stmt)
    for entry in result.scalars().all():
        if entry.entry_hash:
            return entry.entry_hash
    return None


# ---------------------------------------------------------------------------
# Core audit-logging function
# ---------------------------------------------------------------------------

async def log_audit_event(
    user_id: Optional[str],
    action_type: str,
    entity_type: str,
    entity_id: Optional[str],
    details: Optional[dict] = None,
    ip_address: Optional[str] = None,
    session_id: Optional[str] = None,
    *,
    db: AsyncSession,
    event_action: Optional[str] = None,
    outcome: Optional[str] = None,
    reason_code: Optional[str] = None,
    resource_type: Optional[str] = None,
    resource_id: Optional[str] = None,
) -> dict:
    """Create an audit-log entry and persist it via the ORM.

    In the same session (so the same transaction) it enqueues the entry's audit.event.v1 on the event outbox
    (ADR-006 D-P6-5): actor, scope and correlation id come from the request being served, ``data`` holds only the
    audit id, action, outcome, resource type/id and an optional reason code.

    Returns the full entry dict so callers (or tests) can inspect it.
    """
    previous_hash = await _latest_audit_hash(db)
    entry = AuditLog(
        id=str(_uuid.uuid4()),
        user_id=user_id,
        action_type=action_type,
        entity_type=entity_type,
        entity_id=entity_id,
        action_details=details,
        ip_address=ip_address,
        session_id=session_id,
        previous_hash=previous_hash,
        timestamp=datetime.now(timezone.utc),
        created_by=user_id,
    )
    db.add(entry)
    await db.flush()
    entry.entry_hash = compute_audit_entry_hash(entry, previous_hash)
    status_code = details.get("status_code") if isinstance(details, dict) else None
    ctx = _audit_ctx.get()
    envelope = build_audit_envelope(
        audit_id=entry.id,
        action=event_action or str(_audit_action_value(action_type)),
        outcome=outcome or (outcome_of_status(status_code) if isinstance(status_code, int) else "success"),
        resource_type=resource_type or entity_type,
        resource_id=resource_id if resource_id is not None else entity_id,
        reason_code=reason_code,
        occurred_at=entry.timestamp,
        **_event_fields(ctx),
    )
    enqueue_event(db, envelope)
    if ctx is not None:
        ctx.events += 1
    await db.flush()
    logger.debug(
        "audit: %s %s %s/%s by user=%s",
        action_type, entity_type, entity_type, entity_id, user_id,
    )
    return _audit_to_dict(entry)


# ---------------------------------------------------------------------------
# Action-type inference from HTTP method + path
# ---------------------------------------------------------------------------

def infer_action_type(method: str, path: str) -> Optional[str]:
    """Map an HTTP method and URL path to a human-readable action type.

    Returns ``None`` for actions that should *not* be logged (e.g. plain GETs).
    """
    method = method.upper()

    if method == "POST":
        if "/auth/" in path:
            if "logout" in path:
                return "Logout"
            return "Login"
        if "/sign" in path:
            return "Sign"
        if "/promote" in path:
            return "Promote"
        if "/rollback" in path:
            return "Rollback"
        if "/admin/" in path or "/kb" in path:
            return "KB_Update"
        if "/analysis/" in path:
            return "AI_Analysis"
        if "/documents/generate" in path:
            return "Document_Generation"
        return "Upload"

    if method in ("PUT", "PATCH"):
        return "Edit"

    if method == "DELETE":
        return "Delete"

    if method == "GET":
        if "/export" in path:
            return "Export"
        return None  # don't log ordinary reads

    return None


# ---------------------------------------------------------------------------
# Path parsing helpers
# ---------------------------------------------------------------------------

_PATH_SEGMENT_RE = re.compile(
    r"/api/v1/(?P<entity_type>[a-z_]+)(?:/(?P<entity_id>[^/]+))?",
)


def _extract_entity(path: str) -> tuple[str, Optional[str]]:
    """Pull the entity type and optional entity id from a ``/api/v1/`` path."""
    m = _PATH_SEGMENT_RE.search(path)
    if m:
        return m.group("entity_type"), m.group("entity_id")
    return "unknown", None


def _principal_user_id(request: Request) -> Optional[str]:
    """The local profile id of the verified platform caller, set by platform_token on this request."""
    principal = getattr(request.state, "platform_principal", None)
    if isinstance(principal, dict):
        return principal.get("sub")
    return None


def _redacted_session_id(request_id: str, supplied_session_id: Optional[str], session_cookie: Optional[str]) -> str:
    """Return a non-secret audit correlation id.

    Raw session cookies and caller-supplied session ids are credential-adjacent
    values, so audit rows store only a short hash with a source prefix.
    """
    value = supplied_session_id or session_cookie
    if not value:
        return request_id
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:24]
    source = "header" if supplied_session_id else "cookie"
    return f"{source}-sha256:{digest}"


# ---------------------------------------------------------------------------
# Starlette middleware
# ---------------------------------------------------------------------------

# Routes whose GET returns a complaint's personal details (parsed complaint, petition, case file, document content):
# every read is audited (ADR-006 D-P6-5).
PERSONAL_DETAIL_READ_ROUTES = frozenset({
    "/api/history/{record_id}",
    "/api/rewrite-requests/{rewrite_request_id}",
    "/api/v1/cases/{case_id}",
    "/api/v1/cases/{case_id}/documents/{doc_id}",
    "/api/v1/cases/{case_id}/documents/{doc_id}/versions",
    "/api/v1/cases/{case_id}/documents/{left_doc_id}/diff/{right_doc_id}",
    "/api/v1/documents/{document_id}/content",
    "/api/v1/documents/{document_id}/ocr-review",
})
_EXPORT_SEGMENTS = frozenset({"export", "download", "pdf", "file"})
_MUTATING = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_METHOD_VERB = {"POST": "create", "PUT": "update", "PATCH": "update", "DELETE": "delete", "GET": "read"}


@dataclass(frozen=True)
class AuditDecision:
    action_type: str          # audit_logs.action_type (ActionTypeEnum)
    event_action: str         # audit.event.v1 data.action (lower.dot)
    outcome: str              # success | denied | error
    resource_type: str
    resource_id: Optional[str]
    reason_code: Optional[str] = None


def _route_parts(template: str, params: dict) -> tuple[str, Optional[str], list[str]]:
    """(resource type, resource id, trailing action segments) of a route template such as
    /api/v1/admin/kb-entries/{entry_id}/promote → ("kb-entries", <entry_id>, ["promote"])."""
    segs = [s for s in template.split("/") if s]
    while segs and segs[0] in ("api", "v1"):
        segs = segs[1:]
    rtype: Optional[str] = None
    rid: Optional[str] = None
    tail: list[str] = []
    for i, seg in enumerate(segs):
        if seg.startswith("{"):
            name, _, suffix = seg[1:].partition("}")
            if i > 0 and not segs[i - 1].startswith("{"):
                rtype = segs[i - 1].split(":", 1)[0]
                rid = params.get(name)
                if rid is not None:
                    rid = str(rid)
            tail = [suffix.lstrip(":")] if suffix.lstrip(":") else []
        else:
            tail.append(seg)
    if rtype is None:
        last = tail[-1] if tail else "api"
        base, _, verb = last.partition(":")
        rtype, tail = base, ([verb] if verb else [])
    elif tail and tail[0] == rtype:
        tail = tail[1:]
    expanded: list[str] = []
    for t in tail:
        expanded.extend(p for p in t.split(":") if p)
    return rtype, rid, expanded


def audit_decision(method: str, path: str, status_code: int, route_path: Optional[str], path_params: Optional[dict] = None) -> Optional[AuditDecision]:
    """Which requests are security-relevant (ADR-006 D-P6-5) and how they are recorded; None = not audited.

    - writes (POST/PUT/PATCH/DELETE) on /api routes: cases, documents, status changes, exports, admin changes;
    - exports (GET on an export/download/pdf/file route);
    - every read of a complaint's personal details (PERSONAL_DETAIL_READ_ROUTES);
    - denied requests: 403 anywhere under /api, 404 on a route addressing a scoped record (out of scope reads as 404).
    """
    method = method.upper()
    if not (path == "/api" or path.startswith("/api/")) or path in ("/api/health", "/api/v1/health"):
        return None
    if route_path is None:
        # No route matched (404/405). Only the historical /api/v1 write audit keeps these.
        if method in _MUTATING and path.startswith("/api/v1/"):
            action = infer_action_type(method, path)
            if action:
                entity_type, entity_id = _extract_entity(path)
                return AuditDecision(action, f"{entity_type}.{_METHOD_VERB[method]}", outcome_of_status(status_code),
                                     entity_type, entity_id)
        return None

    rtype, rid, tail = _route_parts(route_path, path_params or {})
    is_export = any(t in _EXPORT_SEGMENTS for t in tail)
    scoped_record = "{" in route_path
    denied = status_code == 403 or (status_code == 404 and scoped_record)
    personal_read = method == "GET" and route_path in PERSONAL_DETAIL_READ_ROUTES

    if method in _MUTATING:
        action_type = infer_action_type(method, path) or "Edit"
    elif method == "GET" and (is_export or personal_read or denied):
        action_type = "Export" if is_export else "Read"
    else:
        return None

    if tail == ["status"] and method in ("PUT", "PATCH"):
        verb = "status_change"
    elif is_export:
        verb = "export"
    elif tail and method == "POST":
        verb = "_".join(tail)
    elif tail:
        verb = "_".join(tail + [_METHOD_VERB.get(method, "request")])
    else:
        verb = _METHOD_VERB.get(method, "request")

    if denied:
        outcome = "denied"
        reason = "FORBIDDEN" if status_code == 403 else "NOT_FOUND_OR_OUT_OF_SCOPE"
    else:
        outcome = outcome_of_status(status_code)
        reason = {401: "UNAUTHENTICATED", 429: "RATE_LIMITED"}.get(status_code) if outcome == "denied" else None
        if outcome == "error":
            reason = f"HTTP_{status_code}"
    rtype = audit_resource_type(rtype)
    return AuditDecision(action_type, audit_action(f"{rtype}.{verb}", rtype), outcome, rtype, rid, reason)


class AuditMiddleware(BaseHTTPMiddleware):
    """Audit security-relevant API requests (audit_decision) after the response: one hash-chained audit_logs row and,
    in the same transaction, its audit.event.v1 on the event outbox. Also provides the request's audit context to
    audit rows written inside the route (log_audit_event in the request's own transaction)."""

    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        request_id = str(_uuid.uuid4())
        path = request.url.path

        if not (path == "/api" or path.startswith("/api/")):
            return await call_next(request)

        state = request.scope.setdefault("state", {})
        ctx = AuditRequestContext(
            state=state,
            correlation_id=request.headers.get("X-Correlation-Id"),
            traceparent=request.headers.get("traceparent"),
        )
        token = _audit_ctx.set(ctx)
        try:
            response = await call_next(request)
        finally:
            _audit_ctx.reset(token)
        response.headers["X-Request-Id"] = request_id

        route = request.scope.get("route")
        decision = audit_decision(
            request.method, path, response.status_code,
            getattr(route, "path", None) if route is not None else None,
            request.scope.get("path_params") or {},
        )
        if decision is None:
            if ctx.events:
                kick_relay()
            return response

        user_id = _principal_user_id(request)
        ip_address = request.client.host if request.client else None
        session_id = _redacted_session_id(
            request_id,
            request.headers.get("X-Session-Id"),
            request.cookies.get("session"),
        )

        token = _audit_ctx.set(ctx)
        try:
            from database import get_session_factory

            factory = await get_session_factory()
            async with factory() as session:
                entity_type, entity_id = _extract_entity(path)
                await log_audit_event(
                    user_id=user_id,
                    action_type=decision.action_type,
                    entity_type=entity_type,
                    entity_id=entity_id,
                    details={"status_code": response.status_code, "request_id": request_id},
                    ip_address=ip_address,
                    session_id=session_id,
                    db=session,
                    event_action=decision.event_action,
                    outcome=decision.outcome,
                    reason_code=decision.reason_code,
                    resource_type=decision.resource_type,
                    resource_id=decision.resource_id,
                )
                await session.commit()
            kick_relay()
        except Exception:
            logger.warning("Failed to persist audit log entry", exc_info=True)
        finally:
            _audit_ctx.reset(token)

        return response


# ---------------------------------------------------------------------------
# Search / retrieve helpers
# ---------------------------------------------------------------------------

async def search_audit_logs(
    filters: Optional[dict] = None,
    page: int = 1,
    page_size: int = 50,
    *,
    db: AsyncSession,
) -> dict:
    """Filter and paginate audit log entries from the database.

    Supported filter keys: ``date_from``, ``date_to``, ``user_id``,
    ``action_type``, ``entity_type``.
    """
    stmt = select(AuditLog)

    if filters:
        if filters.get("date_from"):
            stmt = stmt.where(AuditLog.timestamp >= filters["date_from"])
        if filters.get("date_to"):
            stmt = stmt.where(AuditLog.timestamp <= filters["date_to"])
        if filters.get("user_id"):
            stmt = stmt.where(AuditLog.user_id == filters["user_id"])
        if filters.get("action_type"):
            stmt = stmt.where(AuditLog.action_type == filters["action_type"])
        if filters.get("entity_type"):
            stmt = stmt.where(AuditLog.entity_type == filters["entity_type"])

    # Total count
    count_stmt = select(sa.func.count()).select_from(stmt.subquery())
    total = (await db.execute(count_stmt)).scalar() or 0

    # Paginate
    stmt = stmt.order_by(AuditLog.timestamp.desc())
    stmt = stmt.offset((page - 1) * page_size).limit(page_size)
    result = await db.execute(stmt)
    items = [_audit_to_dict(e) for e in result.scalars().all()]

    return {"items": items, "total": total, "page": page, "page_size": page_size}


async def get_audit_log(log_id: str, *, db: AsyncSession) -> Optional[dict]:
    """Return a single audit entry by its id, or ``None``."""
    entry = await db.get(AuditLog, log_id)
    return _audit_to_dict(entry) if entry else None


async def verify_audit_chain(*, db: AsyncSession) -> dict:
    """Verify hash continuity and entry integrity for all hashed audit rows."""
    result = await db.execute(select(AuditLog).order_by(AuditLog.timestamp.asc(), AuditLog.id.asc()))
    expected_previous: Optional[str] = None
    checked = 0
    legacy_unhashed = 0

    for entry in result.scalars().all():
        if not entry.entry_hash:
            legacy_unhashed += 1
            if checked == 0:
                expected_previous = None
            continue

        if entry.previous_hash != expected_previous:
            return {
                "verified": False,
                "checked": checked,
                "legacy_unhashed": legacy_unhashed,
                "first_bad_entry_id": entry.id,
                "reason": "previous_hash_mismatch",
                "expected_previous_hash": expected_previous,
                "actual_previous_hash": entry.previous_hash,
            }

        computed = compute_audit_entry_hash(entry, entry.previous_hash)
        if computed != entry.entry_hash:
            return {
                "verified": False,
                "checked": checked,
                "legacy_unhashed": legacy_unhashed,
                "first_bad_entry_id": entry.id,
                "reason": "entry_hash_mismatch",
                "expected_entry_hash": computed,
                "actual_entry_hash": entry.entry_hash,
            }

        expected_previous = entry.entry_hash
        checked += 1

    return {
        "verified": checked > 0,
        "checked": checked,
        "legacy_unhashed": legacy_unhashed,
        "first_bad_entry_id": None,
        "reason": None if checked else "no_hashed_audit_entries",
    }


# ---------------------------------------------------------------------------
# Retention purge (AC-019-5)
# ---------------------------------------------------------------------------


async def purge_expired_audit_logs(*, db: AsyncSession) -> dict:
    """Delete audit log entries older than the retention period.

    Returns a summary with the count of purged entries.
    Should be called by a scheduled job (e.g. daily cron / APScheduler).
    """
    cutoff = datetime.now(timezone.utc) - timedelta(days=AUDIT_RETENTION_YEARS * 365)
    stmt = select(sa.func.count()).select_from(AuditLog).where(AuditLog.timestamp < cutoff)
    result = await db.execute(stmt)
    count = result.scalar() or 0

    if count > 0:
        delete_stmt = sa.delete(AuditLog).where(AuditLog.timestamp < cutoff)
        await db.execute(delete_stmt)
        await db.flush()
        logger.info("Purged %d audit log entries older than %s (retention=%d years).",
                     count, cutoff.isoformat(), AUDIT_RETENTION_YEARS)

    return {
        "purged": count,
        "cutoff": cutoff.isoformat(),
        "retention_years": AUDIT_RETENTION_YEARS,
    }
