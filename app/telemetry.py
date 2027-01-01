"""Traces with OpenTelemetry. They are off until an OTLP endpoint is configured."""
import logging
import os
from collections.abc import Iterator, Sequence
from contextlib import contextmanager

import httpx
from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter, SpanExportResult
from opentelemetry.trace import Link, Span, SpanKind, Status, StatusCode
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from sqlalchemy import Engine

from app.db.database import engine

logger = logging.getLogger("relaygrid.telemetry")
trace_context = TraceContextTextMapPropagator()

# The only attributes that leave the process. The instrumentations collect more:
# whole URLs, which can hold a query or the secret of a destination, and SQL.
EXPORTED_ATTRIBUTES = frozenset(
    {
        "db.namespace",
        "db.operation.name",
        "db.system.name",
        "error.type",
        "http.request.method",
        "http.response.status_code",
        "http.route",
        "relaygrid.attempt.number",
        "relaygrid.delivery.outcome",
        "relaygrid.event.id",
        "server.address",
        "server.port",
    }
)


class AllowListExporter(SpanExporter):
    """Hands on spans with nothing but EXPORTED_ATTRIBUTES.

    Events and the message of an error are left out too. A database error can
    quote the payload.
    """

    def __init__(self, exporter: SpanExporter) -> None:
        self.exporter = exporter

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        return self.exporter.export([self.clean(span) for span in spans])

    @staticmethod
    def clean(span: ReadableSpan) -> ReadableSpan:
        return ReadableSpan(
            name=span.name,
            context=span.context,
            parent=span.parent,
            resource=span.resource,
            attributes={key: value for key, value in (span.attributes or {}).items() if key in EXPORTED_ATTRIBUTES},
            links=[Link(link.context) for link in span.links],
            kind=span.kind,
            status=Status(span.status.status_code),
            start_time=span.start_time,
            end_time=span.end_time,
            instrumentation_scope=span.instrumentation_scope,
        )

    def shutdown(self) -> None:
        self.exporter.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return self.exporter.force_flush(timeout_millis)


def start(service: str) -> TracerProvider | None:
    """Exports traces if an endpoint is configured, with the standard OTEL_ variables.

    Without one there are no spans, and requests get no trace headers.
    """
    endpoint = os.getenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT") or os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT")
    if not endpoint or os.getenv("OTEL_SDK_DISABLED", "").strip().lower() == "true":
        return None
    try:
        name = {} if os.getenv("OTEL_SERVICE_NAME") else {"service.name": service}
        provider = TracerProvider(resource=Resource.create(name))
        provider.add_span_processor(BatchSpanProcessor(AllowListExporter(OTLPSpanExporter())))
        instrument_database(engine, provider)
        trace.set_tracer_provider(provider)
    except Exception:
        # RelayGrid works without traces.
        logger.exception("tracing_setup_failed")
        return None
    return provider


def enabled() -> bool:
    return isinstance(trace.get_tracer_provider(), TracerProvider)


def instrument_database(target: Engine, provider: TracerProvider) -> None:
    # The names that FastAPI uses too, instead of the older ones.
    os.environ.setdefault("OTEL_SEMCONV_STABILITY_OPT_IN", "http,database")
    SQLAlchemyInstrumentor().instrument(engine=target, tracer_provider=provider)


def instrument_client(client: httpx.Client) -> None:
    """Gives every request of the client a span, and the standard trace headers."""
    if enabled():
        HTTPXClientInstrumentor.instrument_client(client)


@contextmanager
def span(name: str, kind: SpanKind = SpanKind.INTERNAL, **options) -> Iterator[Span]:
    """A span that is current inside the block. It fails with the block."""
    tracer = trace.get_tracer("relaygrid")
    with tracer.start_as_current_span(
        name, kind=kind, record_exception=False, set_status_on_exception=False, **options
    ) as current:
        try:
            yield current
        except Exception as error:
            current.set_attribute("error.type", type(error).__qualname__)
            current.set_status(StatusCode.ERROR)
            raise


def traceparent() -> str | None:
    """The current trace as the W3C header, to continue it later. None without one."""
    carrier: dict[str, str] = {}
    trace_context.inject(carrier)
    return carrier.get("traceparent")


def current_ids() -> tuple[str | None, str | None]:
    """The active trace_id and span_id as lowercase hex, for log correlation."""
    # A stored traceparent gives a valid context even when this process does not trace.
    if not enabled():
        return None, None
    context = trace.get_current_span().get_span_context()
    if not context.is_valid:
        return None, None
    return format(context.trace_id, "032x"), format(context.span_id, "016x")


def parent(header: str | None) -> Context:
    """The context to continue a stored trace. Without one a new trace starts."""
    return trace_context.extract({"traceparent": header} if header else {}, Context())


def links(header: str | None) -> list[Link]:
    stored = trace.get_current_span(parent(header)).get_span_context()
    return [Link(stored)] if stored.is_valid else []
