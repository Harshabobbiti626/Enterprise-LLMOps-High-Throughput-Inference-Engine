from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from services.gateway.app import create_app as create_gateway_app
from services.gateway.budget import InMemoryBudgetStore
from services.gateway.config import GatewaySettings, load_gateway_registry
from services.guardrails.app import create_app as create_guardrails_app
from services.simulator.app import FaultInjectionConfig
from services.simulator.app import create_app as create_simulator_app

from tests.test_gateway_failover_streaming import MultiServiceASGITransport


def _build_edge_stack(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[object, object, object, httpx.AsyncClient]:
    monkeypatch.setenv("PRIMARY_VLLM_URL", "http://vllm-primary:8000/v1")
    monkeypatch.setenv("SECONDARY_VLLM_URL", "http://vllm-secondary:8000/v1")
    monkeypatch.setenv("FALLBACK_API_URL", "http://vllm-secondary:8000/v1")

    guardrails_app = create_guardrails_app()
    primary_app = create_simulator_app("meta-llama/Meta-Llama-3.1-8B-Instruct")
    secondary_app = create_simulator_app("mistralai/Mistral-7B-Instruct-v0.3")

    transport = MultiServiceASGITransport(
        {
            "guardrails:8081": guardrails_app,
            "vllm-primary:8000": primary_app,
            "vllm-secondary:8000": secondary_app,
        }
    )
    outbound = httpx.AsyncClient(transport=transport)
    registry = load_gateway_registry(Path("config/gateway-routes.yaml"))
    settings = GatewaySettings(
        budget_store_backend="memory",
        guardrails_url="http://guardrails:8081",
        circuit_failure_threshold=1,
        circuit_recovery_timeout_seconds=60.0,
    )
    gateway = create_gateway_app(
        settings=settings,
        registry=registry,
        budget_store=InMemoryBudgetStore(),
        http_client=outbound,
    )
    return gateway, primary_app, secondary_app, outbound


@pytest.mark.asyncio
async def test_gateway_operational_endpoints_and_error_contracts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway_app, _, _, outbound = _build_edge_stack(monkeypatch)
    eng_headers = {"Authorization": "Bearer vk-platform-eng-dev-001"}
    batch_headers = {"Authorization": "Bearer vk-batch-analytics-002"}

    async with (
        outbound,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=gateway_app),  # type: ignore[arg-type]
            base_url="http://gateway",
        ) as client,
    ):
        assert (await client.get("/healthz")).status_code == 200
        assert (await client.get("/readyz")).json()["models_loaded"] == 3
        assert "gateway_requests_total" in (await client.get("/metrics")).text
        dash = await client.get("/dashboard")
        assert dash.status_code == 200
        assert "Enterprise LLMOps" in dash.text
        summary = await client.get("/v1/observability/summary")
        assert summary.status_code == 200
        assert "services" in summary.json()
        assert "tenants" in summary.json()
        assert "recent_events" in summary.json()

        fault_ok = await client.post(
            "/v1/observability/fault",
            json={"inject_http_503": False},
        )
        assert fault_ok.status_code == 200

        prod_settings = GatewaySettings(
            environment="production",
            budget_store_backend="memory",
            guardrails_url="http://guardrails:8081",
        )
        prod_app = create_gateway_app(
            settings=prod_settings,
            registry=load_gateway_registry(Path("config/gateway-routes.yaml")),
            budget_store=InMemoryBudgetStore(),
            http_client=outbound,
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=prod_app),  # type: ignore[arg-type]
            base_url="http://prod-gw",
        ) as prod_client:
            prod_fault = await prod_client.post(
                "/v1/observability/fault", json={"inject_http_503": True}
            )
            assert prod_fault.status_code == 403

        models = await client.get("/v1/models", headers=batch_headers)
        assert models.status_code == 200
        model_ids = [m["id"] for m in models.json()["data"]]
        assert "llama-3.1-70b-instruct" not in model_ids

        # 403 Forbidden model
        forbidden_model = await client.post(
            "/v1/chat/completions",
            headers=batch_headers,
            json={
                "model": "llama-3.1-70b-instruct",
                "messages": [{"role": "user", "content": "Hello"}],
            },
        )
        assert forbidden_model.status_code == 403
        assert forbidden_model.json()["error_code"] == "AUTHZ_MODEL_FORBIDDEN"

        # 403 Cross-tenant usage inspection
        cross_tenant = await client.get("/v1/finops/usage/batch-analytics", headers=eng_headers)
        assert cross_tenant.status_code == 403

        # 404 Model not found
        missing = await client.post(
            "/v1/chat/completions",
            headers=eng_headers,
            json={
                "model": "non-existent-model",
                "messages": [{"role": "user", "content": "Hello"}],
            },
        )
        assert missing.status_code == 404
        assert missing.json()["error_code"] == "MODEL_NOT_FOUND"

        # 422 Schema validation RFC 7807
        invalid = await client.post(
            "/v1/chat/completions",
            headers=eng_headers,
            json={"model": "llama-3.1-8b-instruct", "messages": []},
        )
        assert invalid.status_code == 422
        assert invalid.json()["error_code"] == "VALIDATION_ERROR"


@pytest.mark.asyncio
async def test_gateway_circuit_breaker_exhaustion_refunds_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway_app, primary_app, secondary_app, outbound = _build_edge_stack(monkeypatch)
    headers = {"Authorization": "Bearer vk-platform-eng-dev-001"}

    async with (
        outbound,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=gateway_app),  # type: ignore[arg-type]
            base_url="http://gateway",
        ) as client,
    ):
        for target_app in (primary_app, secondary_app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=target_app),  # type: ignore[arg-type]
                base_url="http://target",
            ) as t_client:
                await t_client.post(
                    "/admin/fault",
                    json=FaultInjectionConfig(inject_http_503=True).model_dump(),
                )

        # First call exhausts all targets and trips breakers OPEN -> 503
        first_fail = await client.post(
            "/v1/chat/completions",
            headers=headers,
            json={
                "model": "llama-3.1-8b-instruct",
                "messages": [{"role": "user", "content": "Check exhaustion"}],
            },
        )
        assert first_fail.status_code == 503
        assert first_fail.json()["error_code"] == "UPSTREAM_EXHAUSTED"

        # Second call immediately rejected because all circuit breakers are OPEN
        open_fail = await client.post(
            "/v1/chat/completions",
            headers=headers,
            json={
                "model": "llama-3.1-8b-instruct",
                "messages": [{"role": "user", "content": "Check open circuit"}],
            },
        )
        assert open_fail.status_code == 503

        # Monthly spend was refunded on failed executions
        usage = await client.get("/v1/finops/usage/platform-engineering", headers=headers)
        assert usage.json()["monthly_spend_usd"] == 0.0
