from __future__ import annotations

import asyncio
import json
import socket
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
import uvicorn
from services.gateway.app import create_app as create_gateway_app
from services.gateway.budget import InMemoryBudgetStore
from services.gateway.config import GatewaySettings, load_gateway_registry
from services.guardrails.app import create_app as create_guardrails_app
from services.simulator.app import FaultInjectionConfig
from services.simulator.app import create_app as create_simulator_app


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@asynccontextmanager
async def _run_uvicorn(app: object, port: int) -> AsyncIterator[str]:
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")  # type: ignore[arg-type]
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    base_url = f"http://127.0.0.1:{port}"
    try:
        async with httpx.AsyncClient() as probe:
            for _ in range(50):
                try:
                    resp = await probe.get(f"{base_url}/healthz", timeout=0.2)
                    if resp.status_code < 500:
                        break
                except httpx.HTTPError:
                    await asyncio.sleep(0.05)
        yield base_url
    finally:
        server.should_exit = True
        await task


@pytest.mark.integration
@pytest.mark.asyncio
async def test_live_tcp_sse_streaming_and_first_token_sla_failover(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    guard_port = _free_port()
    primary_port = _free_port()
    secondary_port = _free_port()
    gateway_port = _free_port()

    guard_app = create_guardrails_app()
    primary_app = create_simulator_app("meta-llama/Meta-Llama-3.1-8B-Instruct")
    secondary_app = create_simulator_app("mistralai/Mistral-7B-Instruct-v0.3")

    async with (
        _run_uvicorn(guard_app, guard_port) as guard_url,
        _run_uvicorn(primary_app, primary_port) as primary_url,
        _run_uvicorn(secondary_app, secondary_port) as secondary_url,
    ):
        monkeypatch.setenv("PRIMARY_VLLM_URL", f"{primary_url}/v1")
        monkeypatch.setenv("SECONDARY_VLLM_URL", f"{secondary_url}/v1")
        monkeypatch.setenv("FALLBACK_API_URL", f"{secondary_url}/v1")

        registry = load_gateway_registry(Path("config/gateway-routes.yaml"))
        registry.models["llama-3.1-8b-instruct"].sla_first_token_timeout_seconds = 0.25

        settings = GatewaySettings(
            budget_store_backend="memory",
            guardrails_url=guard_url,
            circuit_failure_threshold=3,
        )
        gateway_app = create_gateway_app(
            settings=settings,
            registry=registry,
            budget_store=InMemoryBudgetStore(),
        )

        async with (
            _run_uvicorn(gateway_app, gateway_port) as gateway_url,
            httpx.AsyncClient(base_url=gateway_url, timeout=15.0) as client,
        ):
            headers = {"Authorization": "Bearer vk-platform-eng-dev-001"}

            # 1. Warm live TCP SSE stream served by primary
            async with client.stream(
                "POST",
                "/v1/chat/completions",
                headers=headers,
                json={
                    "model": "llama-3.1-8b-instruct",
                    "stream": True,
                    "messages": [{"role": "user", "content": "Test live TCP streaming."}],
                },
            ) as resp:
                assert resp.status_code == 200
                assert resp.headers["X-Target-Served"] == "kserve-llama3-primary"
                assert resp.headers["X-Failover-Triggered"] == "false"
                body = (await resp.aread()).decode("utf-8")
                assert "data: [DONE]" in body

            # 2. Inject slow cold-start TTFT (600ms > 250ms SLA) on primary -> live TCP failover
            async with httpx.AsyncClient() as admin:
                await admin.post(
                    f"{primary_url}/admin/fault",
                    json=FaultInjectionConfig(extra_ttft_ms=600.0).model_dump(),
                )

            async with client.stream(
                "POST",
                "/v1/chat/completions",
                headers=headers,
                json={
                    "model": "llama-3.1-8b-instruct",
                    "stream": True,
                    "messages": [{"role": "user", "content": "Test real TCP SLA failover."}],
                },
            ) as failover_resp:
                assert failover_resp.status_code == 200
                assert failover_resp.headers["X-Failover-Triggered"] == "true"
                assert failover_resp.headers["X-Target-Served"] == "kserve-mistral-secondary"
                stream_text = (await failover_resp.aread()).decode("utf-8")
                assembled = "".join(
                    json.loads(ln[6:])["choices"][0]["delta"].get("content", "")
                    for ln in stream_text.splitlines()
                    if ln.startswith("data: ") and ln != "data: [DONE]"
                )
                assert "High-throughput response" in assembled
