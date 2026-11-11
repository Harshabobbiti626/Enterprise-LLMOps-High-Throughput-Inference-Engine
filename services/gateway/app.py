"""FastAPI entrypoint for Enterprise AI Gateway with Virtual Keys, Budgets & OTel."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
import redis.asyncio as aioredis
from fastapi import FastAPI, Header, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from services.gateway.budget import BudgetStore, InMemoryBudgetStore, RedisBudgetStore
from services.gateway.circuit_breaker import CircuitBreakerRegistry
from services.gateway.config import GatewayRegistry, GatewaySettings, load_gateway_registry
from services.gateway.dashboard import (
    DASHBOARD_HTML,
    TelemetryEventBuffer,
    collect_observability_summary,
)
from services.gateway.router import FailoverRouter, GuardrailsClient
from services.guardrails.engine import GuardrailEngine
from services.shared.errors import (
    AuthenticationError,
    AuthorizationError,
    ModelNotFoundError,
    UpstreamUnavailableError,
    register_exception_handlers,
)
from services.shared.schemas import ChatCompletionRequest, TenantPolicy, TenantUsageSnapshot
from services.shared.telemetry import (
    configure_telemetry,
    current_trace_id_hex,
    extract_trace_context,
    get_tracer,
)

_TRACER = get_tracer(__name__)


def _build_budget_store(settings: GatewaySettings) -> tuple[BudgetStore, Any | None]:
    if settings.budget_store_backend.lower() == "redis":
        redis_cls: Any = aioredis.Redis
        client = redis_cls.from_url(settings.redis_url, decode_responses=False)
        return RedisBudgetStore(client), client
    return InMemoryBudgetStore(), None


def create_app(
    *,
    settings: GatewaySettings | None = None,
    registry: GatewayRegistry | None = None,
    budget_store: BudgetStore | None = None,
    http_client: httpx.AsyncClient | None = None,
    guardrail_engine: GuardrailEngine | None = None,
) -> FastAPI:
    """Construct an isolated, test-ready Enterprise AI Gateway application."""
    cfg = settings or GatewaySettings()
    configure_telemetry(cfg.otel_service_name, otlp_endpoint=cfg.otel_exporter_otlp_endpoint)

    route_registry = registry or load_gateway_registry(cfg.routes_config_path)
    store, redis_client = (
        (budget_store, None) if budget_store is not None else _build_budget_store(cfg)
    )
    breakers = CircuitBreakerRegistry(
        failure_threshold=cfg.circuit_failure_threshold,
        recovery_timeout_seconds=cfg.circuit_recovery_timeout_seconds,
        half_open_max_calls=cfg.circuit_half_open_max_calls,
    )
    owns_http = http_client is None
    client = http_client or httpx.AsyncClient(
        limits=httpx.Limits(max_connections=256, max_keepalive_connections=64),
        timeout=cfg.gateway_request_timeout_seconds,
    )
    event_buffer = TelemetryEventBuffer(maxlen=25)
    guard_client = GuardrailsClient(client, cfg, local_engine=guardrail_engine)
    router = FailoverRouter(
        http_client=client,
        settings=cfg,
        budget_store=store,
        circuit_breakers=breakers,
        guardrails=guard_client,
        event_buffer=event_buffer,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            if owns_http:
                await client.aclose()
            if redis_client is not None:
                await redis_client.aclose()

    app = FastAPI(
        title="Enterprise LLMOps AI Gateway",
        version="1.0.0",
        lifespan=lifespan,
    )
    register_exception_handlers(app)

    def _authenticate(authorization: str | None) -> TenantPolicy:
        tenant = route_registry.resolve_tenant(authorization)
        if tenant is None:
            raise AuthenticationError("Provide a valid Bearer virtual API key.")
        return tenant

    @app.get("/healthz")
    async def healthz() -> dict[str, Any]:
        return {
            "status": "ok",
            "service": "ai-gateway",
            "circuit_breakers": breakers.snapshot(),
        }

    @app.get("/readyz")
    async def readyz() -> dict[str, Any]:
        return {
            "status": "ready",
            "models_loaded": len(route_registry.models),
            "tenants_loaded": len(route_registry.tenants_by_id),
        }

    @app.get("/metrics")
    async def metrics() -> Response:
        return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)

    @app.get("/dashboard", response_class=HTMLResponse)
    async def dashboard() -> HTMLResponse:
        return HTMLResponse(content=DASHBOARD_HTML)

    @app.get("/v1/observability/summary")
    async def observability_summary() -> dict[str, Any]:
        return await collect_observability_summary(
            http_client=client,
            settings=cfg,
            route_registry=route_registry,
            budget_store=store,
            breakers=breakers,
            event_buffer=event_buffer,
        )

    @app.post("/v1/observability/fault")
    async def toggle_local_fault(payload: dict[str, Any]) -> dict[str, Any]:
        """Allow local/dev dashboard chaos testing against simulator primary target."""
        if cfg.environment.lower() not in {"local", "local-docker", "dev", "test"}:
            raise AuthorizationError("Fault injection proxy is disabled in production.")
        default_route = next(iter(route_registry.models.values()))
        primary_base = default_route.targets[0].base_url.rstrip("/")
        if primary_base.endswith("/v1"):
            primary_base = primary_base[:-3]
        try:
            resp = await client.post(f"{primary_base}/admin/fault", json=payload, timeout=2.0)
            resp.raise_for_status()
            return dict(resp.json())
        except httpx.HTTPError as exc:
            raise UpstreamUnavailableError(
                f"Failed to toggle simulator fault at {primary_base}: {exc}"
            ) from exc

    @app.get("/v1/models")
    async def list_models(authorization: str | None = Header(default=None)) -> dict[str, Any]:
        tenant = _authenticate(authorization)
        return {
            "object": "list",
            "data": [
                {
                    "id": alias,
                    "object": "model",
                    "owned_by": "enterprise-llmops",
                    "context_window": model_cfg.context_window,
                    "pricing_per_1m": {
                        "input_usd": model_cfg.pricing.input_per_1m_usd,
                        "output_usd": model_cfg.pricing.output_per_1m_usd,
                    },
                }
                for alias, model_cfg in route_registry.models.items()
                if alias in tenant.allowed_models
            ],
        }

    @app.get("/v1/finops/usage/{tenant_id}", response_model=TenantUsageSnapshot)
    async def get_tenant_usage(
        tenant_id: str, authorization: str | None = Header(default=None)
    ) -> TenantUsageSnapshot:
        tenant = _authenticate(authorization)
        if tenant.tenant_id != tenant_id:
            raise AuthorizationError("Virtual key cannot inspect a different tenant's usage.")
        return await store.get_usage(tenant)

    @app.post("/v1/chat/completions", response_model=None)
    async def chat_completions(
        payload: ChatCompletionRequest,
        request: Request,
        authorization: str | None = Header(default=None),
    ) -> Response:
        ctx = extract_trace_context(request.headers)
        with _TRACER.start_as_current_span("gateway.chat_completions", context=ctx) as span:
            tenant = _authenticate(authorization)
            route = route_registry.models.get(payload.model)
            if route is None:
                raise ModelNotFoundError(f"Model alias '{payload.model}' is not registered.")
            if payload.model not in tenant.allowed_models:
                raise AuthorizationError(
                    f"Tenant '{tenant.tenant_id}' is not authorized for '{payload.model}'."
                )

            sanitized_messages, est_tokens, est_cost = await router.prepare_request(
                payload, route, tenant
            )

            trace_id = current_trace_id_hex() or ""
            if payload.stream:
                sse_iter, target, failover = await router.stream_completion(
                    payload,
                    route,
                    tenant,
                    sanitized_messages=sanitized_messages,
                    reserved_tokens=est_tokens,
                    reserved_usd=est_cost,
                )
                return StreamingResponse(
                    sse_iter,
                    media_type="text/event-stream",
                    headers={
                        "Cache-Control": "no-cache",
                        "X-Trace-Id": trace_id,
                        "X-Target-Served": target.name,
                        "X-Failover-Triggered": str(failover).lower(),
                    },
                )

            result = await router.execute_completion(
                payload,
                route,
                tenant,
                sanitized_messages=sanitized_messages,
                reserved_tokens=est_tokens,
                reserved_usd=est_cost,
            )
            span.set_attribute("http.status_code", 200)
            return JSONResponse(
                content=result.payload,
                headers={
                    "X-Trace-Id": trace_id,
                    "X-Target-Served": result.target_name,
                    "X-Failover-Triggered": str(result.failover_triggered).lower(),
                    "X-Estimated-Cost-USD": f"{result.cost.effective_billed_usd:.8f}",
                    "X-Remaining-Budget-USD": f"{result.remaining_budget_usd:.6f}",
                    "X-TTFT-Ms": str(result.ttft_ms),
                    "X-Tokens-Per-Second": str(result.tps),
                },
            )

    return app


app = create_app()
