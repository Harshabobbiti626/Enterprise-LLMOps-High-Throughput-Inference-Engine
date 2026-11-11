"""OpenTelemetry tracing initialization, W3C traceparent helpers, and GenAI attributes."""

from __future__ import annotations

import os
from typing import Any

from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.propagate import extract, inject
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor,
    ConsoleSpanExporter,
    SimpleSpanProcessor,
    SpanExporter,
)

_CONFIGURED_PROVIDERS: dict[str, TracerProvider] = {}


def configure_telemetry(
    service_name: str,
    *,
    otlp_endpoint: str | None = None,
    enable_console: bool = False,
    custom_exporter: SpanExporter | None = None,
) -> TracerProvider:
    """Initialize or attach exporters to the OpenTelemetry TracerProvider."""
    existing = trace.get_tracer_provider()
    if isinstance(existing, TracerProvider):
        if custom_exporter is not None:
            existing.add_span_processor(SimpleSpanProcessor(custom_exporter))
        _CONFIGURED_PROVIDERS[service_name] = existing
        return existing

    if service_name in _CONFIGURED_PROVIDERS and custom_exporter is None:
        return _CONFIGURED_PROVIDERS[service_name]

    resource = Resource.create(
        {
            "service.name": service_name,
            "deployment.environment": os.getenv("ENVIRONMENT", "local"),
        }
    )
    provider = TracerProvider(resource=resource)

    if custom_exporter is not None:
        provider.add_span_processor(SimpleSpanProcessor(custom_exporter))
    else:
        endpoint = otlp_endpoint or os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip()
        if endpoint:
            traces_url = endpoint.rstrip("/")
            if not traces_url.endswith("/v1/traces"):
                traces_url = f"{traces_url}/v1/traces"
            provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=traces_url)))

        if enable_console or os.getenv("OTEL_ENABLE_CONSOLE_EXPORTER", "").lower() == "true":
            provider.add_span_processor(BatchSpanProcessor(ConsoleSpanExporter()))

    trace.set_tracer_provider(provider)
    _CONFIGURED_PROVIDERS[service_name] = provider
    return provider


def get_tracer(name: str) -> trace.Tracer:
    """Return an OpenTelemetry tracer for the given module name."""
    return trace.get_tracer(name)


def current_trace_id_hex() -> str | None:
    """Return the active 32-hex OpenTelemetry trace ID if a valid span is recording."""
    span = trace.get_current_span()
    ctx = span.get_span_context()
    if ctx is None or not ctx.is_valid:
        return None
    return f"{ctx.trace_id:032x}"


def inject_trace_headers(headers: dict[str, str] | None = None) -> dict[str, str]:
    """Inject W3C traceparent/tracestate headers for downstream Guardrails and vLLM calls."""
    carrier: dict[str, str] = dict(headers) if headers else {}
    inject(carrier)
    return carrier


def extract_trace_context(headers: Any) -> Any:
    """Extract W3C trace context from inbound HTTP request headers."""
    normalized = {str(k).lower(): str(v) for k, v in headers.items()}
    return extract(normalized)


def set_genai_span_attributes(
    span: trace.Span,
    *,
    model: str,
    tenant_id: str,
    target_name: str,
    prompt_tokens: int,
    completion_tokens: int,
    ttft_ms: float | None,
    tps: float | None,
    cost_usd: float,
    spot_savings_usd: float,
    failover_triggered: bool,
    guardrail_blocked: bool = False,
) -> None:
    """Attach OpenTelemetry GenAI semantic conventions and Langfuse-compatible attributes."""
    attrs: dict[str, Any] = {
        "gen_ai.system": "vllm",
        "gen_ai.request.model": model,
        "gen_ai.usage.input_tokens": prompt_tokens,
        "gen_ai.usage.output_tokens": completion_tokens,
        "gen_ai.usage.total_tokens": prompt_tokens + completion_tokens,
        "llm.target.name": target_name,
        "llm.cost_usd": round(cost_usd, 8),
        "llm.gpu_spot_savings_usd": round(spot_savings_usd, 8),
        "llm.failover.triggered": failover_triggered,
        "llm.guardrails.blocked": guardrail_blocked,
        "langfuse.user.id": tenant_id,
        "langfuse.trace.metadata.target": target_name,
        "langfuse.trace.metadata.failover": str(failover_triggered).lower(),
        "langfuse.trace.metadata.cost_usd": round(cost_usd, 8),
    }
    if ttft_ms is not None:
        attrs["llm.ttft_ms"] = round(ttft_ms, 2)
    if tps is not None:
        attrs["llm.tps"] = round(tps, 2)
    span.set_attributes(attrs)
