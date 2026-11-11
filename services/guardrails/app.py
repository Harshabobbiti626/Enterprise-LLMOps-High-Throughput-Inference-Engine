"""FastAPI service exposing NeMo Guardrails input, output, and OpenAI-compatible checks."""

from __future__ import annotations

import os
from typing import Any

from fastapi import FastAPI, Request, Response
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest

from services.guardrails.engine import GuardrailEngine
from services.shared.errors import GuardrailBlockedError, register_exception_handlers
from services.shared.schemas import (
    ChatCompletionRequest,
    GuardrailInputRequest,
    GuardrailOutputRequest,
    GuardrailVerdict,
)
from services.shared.telemetry import configure_telemetry, extract_trace_context, get_tracer

configure_telemetry(os.getenv("OTEL_SERVICE_NAME", "llmops-guardrails"))
_TRACER = get_tracer(__name__)

GUARDRAIL_CHECKS_TOTAL = Counter(
    "guardrails_checks_total",
    "Total guardrail checks executed by phase and outcome",
    ["phase", "outcome", "backend"],
)
GUARDRAIL_FINDINGS_TOTAL = Counter(
    "guardrails_findings_total",
    "Total security/PII findings detected by rule and category",
    ["category", "rule_id", "action"],
)
GUARDRAIL_LATENCY_SECONDS = Histogram(
    "guardrails_evaluation_duration_seconds",
    "Latency of guardrail input/output evaluation",
    ["phase"],
    buckets=(0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5),
)


def create_app(engine: GuardrailEngine | None = None) -> FastAPI:
    """Create configured Guardrails FastAPI application."""
    app = FastAPI(
        title="Enterprise NeMo Guardrails Service",
        version="1.0.0",
        docs_url="/docs",
    )
    register_exception_handlers(app)
    guard_engine = engine or GuardrailEngine()

    def _record_metrics(phase: str, verdict: GuardrailVerdict) -> None:
        outcome = "allowed" if verdict.allowed else "blocked"
        GUARDRAIL_CHECKS_TOTAL.labels(phase=phase, outcome=outcome, backend=verdict.backend).inc()
        GUARDRAIL_LATENCY_SECONDS.labels(phase=phase).observe(verdict.latency_ms / 1000.0)
        for finding in verdict.findings:
            GUARDRAIL_FINDINGS_TOTAL.labels(
                category=finding.category,
                rule_id=finding.rule_id,
                action=finding.action,
            ).inc()

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok", "service": "guardrails"}

    @app.get("/metrics")
    async def metrics() -> Response:
        return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)

    @app.post("/v1/guardrails/input", response_model=GuardrailVerdict)
    async def check_input(payload: GuardrailInputRequest, request: Request) -> GuardrailVerdict:
        ctx = extract_trace_context(request.headers)
        with _TRACER.start_as_current_span("guardrails.input", context=ctx) as span:
            verdict = await guard_engine.check_input(payload)
            _record_metrics("input", verdict)
            span.set_attributes(
                {
                    "guardrails.allowed": verdict.allowed,
                    "guardrails.backend": verdict.backend,
                    "guardrails.findings_count": len(verdict.findings),
                    "guardrails.latency_ms": verdict.latency_ms,
                }
            )
            return verdict

    @app.post("/v1/guardrails/output", response_model=GuardrailVerdict)
    async def check_output(payload: GuardrailOutputRequest, request: Request) -> GuardrailVerdict:
        ctx = extract_trace_context(request.headers)
        with _TRACER.start_as_current_span("guardrails.output", context=ctx) as span:
            verdict = await guard_engine.check_output(payload)
            _record_metrics("output", verdict)
            span.set_attributes(
                {
                    "guardrails.allowed": verdict.allowed,
                    "guardrails.backend": verdict.backend,
                    "guardrails.findings_count": len(verdict.findings),
                    "guardrails.latency_ms": verdict.latency_ms,
                }
            )
            return verdict

    @app.post("/v1/chat/completions")
    async def openai_guard_validate_only(
        payload: ChatCompletionRequest, request: Request
    ) -> dict[str, Any]:
        """OpenAI-compatible pre-flight validation endpoint for Envoy/external callers."""
        verdict = await check_input(
            GuardrailInputRequest(messages=payload.messages, redact_pii=True),
            request,
        )
        if not verdict.allowed:
            raise GuardrailBlockedError(
                verdict.blocked_reason or "Prompt rejected by Guardrails.",
                metadata={"findings": [f.model_dump() for f in verdict.findings]},
            )
        return {
            "status": "validated",
            "model": payload.model,
            "sanitized_messages": [
                m.model_dump() for m in (verdict.sanitized_messages or payload.messages)
            ],
        }

    return app


app = create_app()
