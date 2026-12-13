from __future__ import annotations

"""Tracing and correlation for IQW (ADR-006 D-P6-4, CF-TRACE).

- W3C trace context: FastAPIInstrumentor continues an inbound ``traceparent`` in the request span; outbound calls to
  CCTNS, OCR and KIS (urllib) and any httpx client carry ``traceparent`` onwards (HTTPXClientInstrumentor,
  URLLibInstrumentor).
- Spans are exported over OTLP/HTTP only when OTEL_EXPORTER_OTLP_ENDPOINT is set (and OTEL_TRACES_EXPORTER is not
  ``none``); otherwise nothing leaves the process.
- X-Correlation-Id: taken from the request when well formed, generated otherwise; available to the code as
  ``current_correlation_id()``, set on the request span, echoed on the response and sent on outbound urllib calls.
"""

import contextvars
import logging
import os
import re
import uuid
from typing import Any, Optional

logger = logging.getLogger(__name__)

CORRELATION_HEADER = "X-Correlation-Id"
_CORRELATION_HEADER_BYTES = CORRELATION_HEADER.lower().encode("latin-1")
_CORRELATION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
SERVICE_NAME = "iqw"

_correlation_id: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar("iqw_correlation_id", default=None)
_state = {"provider": None, "http_clients": False}


def current_correlation_id() -> Optional[str]:
    """The X-Correlation-Id of the request being served (None outside a request)."""
    return _correlation_id.get()


def _valid_correlation_id(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    value = value.strip()
    return value if _CORRELATION_RE.match(value) else None


class CorrelationIdMiddleware:
    """Pure ASGI middleware: accept or mint the correlation id and echo it on every HTTP response."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        inbound = None
        for name, raw in scope.get("headers") or []:
            if name.lower() == _CORRELATION_HEADER_BYTES:
                inbound = raw.decode("latin-1")
                break
        correlation_id = _valid_correlation_id(inbound) or f"iqw-{uuid.uuid4().hex}"
        scope.setdefault("state", {})["correlation_id"] = correlation_id
        token = _correlation_id.set(correlation_id)
        _tag_current_span(correlation_id)

        async def send_with_header(message: dict) -> None:
            if message.get("type") == "http.response.start":
                headers = [(k, v) for k, v in (message.get("headers") or []) if k.lower() != _CORRELATION_HEADER_BYTES]
                headers.append((_CORRELATION_HEADER_BYTES, correlation_id.encode("latin-1")))
                message = {**message, "headers": headers}
            await send(message)

        try:
            await self.app(scope, receive, send_with_header)
        finally:
            _correlation_id.reset(token)


def _tag_current_span(correlation_id: str) -> None:
    try:
        from opentelemetry import trace

        span = trace.get_current_span()
        if span is not None and span.is_recording():
            span.set_attribute("correlation_id", correlation_id)
    except Exception:  # pragma: no cover - tracing never breaks a request
        pass


def _server_request_hook(span: Any, scope: dict) -> None:
    """Request span: record the inbound correlation id (the middleware may run inside or outside this span)."""
    if span is None or not span.is_recording():
        return
    correlation_id = (scope.get("state") or {}).get("correlation_id")
    if not correlation_id:
        for name, raw in scope.get("headers") or []:
            if name.lower() == _CORRELATION_HEADER_BYTES:
                correlation_id = _valid_correlation_id(raw.decode("latin-1"))
                break
    if correlation_id:
        span.set_attribute("correlation_id", correlation_id)


def _exporter_enabled() -> bool:
    endpoint = (os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT") or os.getenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT") or "").strip()
    exporter = (os.getenv("OTEL_TRACES_EXPORTER") or "otlp").strip().lower()
    return bool(endpoint) and exporter != "none"


def _configure_provider() -> None:
    """Install an SDK tracer provider exporting over OTLP/HTTP, once, only when an endpoint is configured."""
    if _state["provider"] is not None or not _exporter_enabled():
        return
    from opentelemetry import trace
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    resource = Resource.create({"service.name": os.getenv("OTEL_SERVICE_NAME") or SERVICE_NAME})
    provider = TracerProvider(resource=resource)
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))  # endpoint, headers, delay from OTEL_* env
    trace.set_tracer_provider(provider)
    _state["provider"] = provider
    logger.info("OpenTelemetry trace export enabled (OTLP/HTTP)")


def _outbound_request_hook(_span: Any, request: Any) -> None:
    """urllib: carry the correlation id to CCTNS / OCR / KIS alongside traceparent."""
    correlation_id = current_correlation_id()
    if correlation_id and hasattr(request, "add_header") and not request.has_header(CORRELATION_HEADER.capitalize()):
        request.add_header(CORRELATION_HEADER, correlation_id)


def _instrument_http_clients() -> None:
    if _state["http_clients"]:
        return
    from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
    from opentelemetry.instrumentation.urllib import URLLibInstrumentor

    HTTPXClientInstrumentor().instrument()
    URLLibInstrumentor().instrument(request_hook=_outbound_request_hook)
    _state["http_clients"] = True


def setup_telemetry(app: Any) -> None:
    """Instrument the FastAPI app (inbound traceparent), outbound HTTP clients, and the correlation id middleware."""
    try:
        _configure_provider()
    except Exception:
        logger.exception("OpenTelemetry exporter setup failed; continuing without trace export")
    try:
        from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

        FastAPIInstrumentor.instrument_app(
            app, excluded_urls="/health,/ready", server_request_hook=_server_request_hook
        )
    except Exception:
        logger.exception("FastAPI instrumentation failed; continuing without request spans")
    try:
        _instrument_http_clients()
    except Exception:
        logger.exception("HTTP client instrumentation failed; outbound calls will not carry trace context")
    # Added last, so it is the outermost middleware: the id is set before the request span starts and echoed on
    # every response, including errors raised by inner middleware.
    app.add_middleware(CorrelationIdMiddleware)


def shutdown_telemetry() -> None:
    provider = _state.get("provider")
    if provider is not None:
        try:
            provider.shutdown()
        except Exception:  # pragma: no cover
            pass
