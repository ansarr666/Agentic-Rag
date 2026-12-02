"""OpenTelemetry-compatible tracing & runtime observability for Agentic RAG.

Uses the OpenTelemetry SDK automatically when installed and enabled
(`OTEL_EXPORTER_OTLP_ENDPOINT` or `OTEL_TRACES_ENABLED=true`), and always emits
lightweight structured span telemetry via Python logging without requiring external
collector infrastructure.
"""

import contextvars
import logging
import os
import threading
import time
import uuid
from contextlib import contextmanager
from typing import Any, Dict, Iterator, Optional

logger = logging.getLogger("pipeline.telemetry")

_current_trace_id: contextvars.ContextVar[str] = contextvars.ContextVar("rag_trace_id", default="")
_current_span_id: contextvars.ContextVar[str] = contextvars.ContextVar("rag_span_id", default="")

_metrics_lock = threading.Lock()
_metrics: Dict[str, Any] = {
    "queries_total": 0,
    "stream_queries_total": 0,
    "cache_hits": 0,
    "errors_total": 0,
    "total_latency_ms": 0.0,
    "stage_counts": {},
}

_otel_tracer = None
_otel_init_done = False
_otel_init_lock = threading.Lock()


def _get_otel_tracer():
    """Lazily initialize OpenTelemetry tracer if SDK is installed and configured."""
    global _otel_tracer, _otel_init_done
    if _otel_init_done:
        return _otel_tracer
    with _otel_init_lock:
        if _otel_init_done:
            return _otel_tracer
        _otel_init_done = True
        enabled = bool(
            os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip()
            or os.getenv("OTEL_TRACES_ENABLED", "").lower() in ("true", "1", "yes")
        )
        if not enabled:
            return None
        try:
            from opentelemetry import trace
            from opentelemetry.sdk.resources import Resource
            from opentelemetry.sdk.trace import TracerProvider
            from opentelemetry.sdk.trace.export import BatchSpanProcessor, ConsoleSpanExporter

            service_name = os.getenv("OTEL_SERVICE_NAME", "orionsoft-agentic-rag")
            provider = TracerProvider(resource=Resource.create({"service.name": service_name}))
            endpoint = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip()
            if endpoint:
                from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
                provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint)))
            else:
                provider.add_span_processor(BatchSpanProcessor(ConsoleSpanExporter()))
            trace.set_tracer_provider(provider)
            _otel_tracer = trace.get_tracer(service_name)
            logger.info("OpenTelemetry tracing initialized for service '%s'.", service_name)
        except Exception as exc:
            logger.debug("OpenTelemetry SDK unavailable (%s); using structured JSON span logging.", exc)
            _otel_tracer = None
        return _otel_tracer


def current_trace_id() -> str:
    """Return the active trace ID for the current execution context, if any."""
    return _current_trace_id.get()


def set_trace_id(trace_id: Optional[str] = None) -> str:
    """Ensure a trace ID is bound to the current context and return it."""
    tid = (trace_id or "").strip() or uuid.uuid4().hex
    _current_trace_id.set(tid)
    return tid


def record_query_metric(latency_ms: float, cache_hit: bool = False, stream: bool = False, error: bool = False) -> None:
    """Record thread-safe query telemetry counters."""
    with _metrics_lock:
        _metrics["queries_total"] += 1
        if stream:
            _metrics["stream_queries_total"] += 1
        if cache_hit:
            _metrics["cache_hits"] += 1
        if error:
            _metrics["errors_total"] += 1
        _metrics["total_latency_ms"] += float(latency_ms)


def get_telemetry_summary() -> Dict[str, Any]:
    """Return aggregate runtime telemetry counters."""
    with _metrics_lock:
        total = _metrics["queries_total"]
        avg_lat = round(_metrics["total_latency_ms"] / total, 2) if total > 0 else 0.0
        cache_rate = round((_metrics["cache_hits"] / total) * 100.0, 2) if total > 0 else 0.0
        return {
            "queries_total": total,
            "stream_queries_total": _metrics["stream_queries_total"],
            "cache_hits": _metrics["cache_hits"],
            "cache_hit_rate_pct": cache_rate,
            "errors_total": _metrics["errors_total"],
            "avg_latency_ms": avg_lat,
            "otel_sdk_active": _get_otel_tracer() is not None,
        }


@contextmanager
def trace_span(name: str, attributes: Optional[Dict[str, Any]] = None) -> Iterator[Dict[str, Any]]:
    """Trace an execution stage with trace/span IDs, duration_ms, and safe attributes."""
    parent_span_id = _current_span_id.get()
    trace_id = _current_trace_id.get() or uuid.uuid4().hex
    span_id = uuid.uuid4().hex[:16]

    t_token = _current_trace_id.set(trace_id)
    s_token = _current_span_id.set(span_id)
    span_attrs: Dict[str, Any] = dict(attributes or {})
    start = time.perf_counter()
    status = "ok"

    tracer = _get_otel_tracer()
    otel_ctx = tracer.start_as_current_span(name) if tracer is not None else None
    otel_span = otel_ctx.__enter__() if otel_ctx is not None else None

    try:
        yield span_attrs
    except Exception as exc:
        status = "error"
        span_attrs["error.type"] = type(exc).__name__
        if otel_span is not None:
            try:
                otel_span.record_exception(exc)
            except Exception:
                pass
        raise
    finally:
        duration_ms = round((time.perf_counter() - start) * 1000.0, 2)
        if otel_span is not None:
            try:
                for k, v in span_attrs.items():
                    if isinstance(v, (str, bool, int, float)):
                        otel_span.set_attribute(k, v)
                otel_span.set_attribute("duration_ms", duration_ms)
            except Exception:
                pass
            otel_ctx.__exit__(None, None, None)

        with _metrics_lock:
            counts = _metrics["stage_counts"]
            counts[name] = counts.get(name, 0) + 1

        logger.debug(
            "span=%s trace_id=%s span_id=%s parent_span_id=%s status=%s duration_ms=%.2f attrs=%s",
            name,
            trace_id,
            span_id,
            parent_span_id or "-",
            status,
            duration_ms,
            span_attrs,
        )
        _current_span_id.reset(s_token)
        _current_trace_id.reset(t_token)
