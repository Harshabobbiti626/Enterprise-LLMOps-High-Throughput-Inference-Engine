"""Live Observability, FinOps, and Interactive Playground Dashboard aggregation."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import httpx
from prometheus_client import REGISTRY

from services.gateway.budget import BudgetStore
from services.gateway.circuit_breaker import CircuitBreakerRegistry
from services.gateway.config import GatewayRegistry, GatewaySettings

_METRIC_LINE_RE = re.compile(
    r"^([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{([^}]*)\})?\s+([-+]?[0-9]*\.?[0-9]+(?:[eE][-+]?[0-9]+)?)$"
)
DASHBOARD_HTML = (Path(__file__).parent / "static" / "dashboard.html").read_text(encoding="utf-8")


def parse_prometheus_text(raw: str) -> list[tuple[str, str, float]]:
    """Parse Prometheus exposition lines into (metric_name, labels, value) tuples."""
    parsed: list[tuple[str, str, float]] = []
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = _METRIC_LINE_RE.match(stripped)
        if match:
            parsed.append((match.group(1), match.group(2) or "", float(match.group(3))))
    return parsed


def _sum_local_metric(metric_name: str) -> float:
    total = 0.0
    for metric in REGISTRY.collect():
        for sample in metric.samples:
            if sample.name == metric_name:
                total += float(sample.value)
    return total


def _avg_histogram_ms(base_name: str) -> float | None:
    count = _sum_local_metric(f"{base_name}_count")
    if count <= 0:
        return None
    total_sec = _sum_local_metric(f"{base_name}_sum")
    return round((total_sec / count) * 1000.0, 2)


def _avg_histogram_raw(base_name: str) -> float | None:
    count = _sum_local_metric(f"{base_name}_count")
    if count <= 0:
        return None
    return round(_sum_local_metric(f"{base_name}_sum") / count, 2)


async def collect_observability_summary(
    *,
    http_client: httpx.AsyncClient,
    settings: GatewaySettings,
    route_registry: GatewayRegistry,
    budget_store: BudgetStore,
    breakers: CircuitBreakerRegistry,
) -> dict[str, Any]:
    """Aggregate live metrics, circuit breaker states, and downstream vLLM/Guardrails health."""
    seen_targets: dict[str, str] = {}
    for route in route_registry.models.values():
        for target in route.targets:
            base = target.base_url.rstrip("/")
            if base.endswith("/v1"):
                base = base[:-3]
            seen_targets.setdefault(target.name, base)

    upstream_status: list[dict[str, Any]] = []
    breaker_snapshot = breakers.snapshot()

    async def _probe_service(name: str, base_url: str, *, is_vllm: bool) -> dict[str, Any]:
        healthy = False
        kv_cache = None
        gen_tokens = 0.0
        running = 0.0
        guardrail_checks = 0.0
        try:
            health_resp = await http_client.get(f"{base_url}/healthz", timeout=1.5)
            healthy = health_resp.status_code == 200
        except httpx.HTTPError:
            healthy = False

        try:
            metrics_resp = await http_client.get(f"{base_url}/metrics", timeout=1.5)
            if metrics_resp.status_code == 200:
                for m_name, _, m_val in parse_prometheus_text(metrics_resp.text):
                    if is_vllm:
                        if m_name == "vllm:kv_cache_usage_perc":
                            kv_cache = round(m_val * 100.0, 1)
                        elif m_name == "vllm:generation_tokens_total":
                            gen_tokens += m_val
                        elif m_name == "vllm:num_requests_running":
                            running += m_val
                    elif m_name == "guardrails_checks_total":
                        guardrail_checks += m_val
        except httpx.HTTPError:
            pass

        return {
            "name": name,
            "base_url": base_url,
            "healthy": healthy,
            "circuit_state": breaker_snapshot.get(name, "closed"),
            "kv_cache_pct": kv_cache,
            "generation_tokens": int(gen_tokens),
            "running_requests": int(running),
            "guardrail_checks": int(guardrail_checks),
        }

    guard_probe = await _probe_service(
        "nemo-guardrails", settings.guardrails_url.rstrip("/"), is_vllm=False
    )
    upstream_status.append(guard_probe)
    for t_name, t_base in seen_targets.items():
        upstream_status.append(await _probe_service(t_name, t_base, is_vllm=True))

    tenant_snapshots = [
        (await budget_store.get_usage(policy)).model_dump()
        for policy in route_registry.tenants_by_id.values()
    ]

    return {
        "gateway": {
            "status": "healthy",
            "requests_total": int(_sum_local_metric("gateway_requests_total")),
            "failovers_total": int(_sum_local_metric("gateway_failovers_total")),
            "guardrail_blocks_total": int(_sum_local_metric("gateway_guardrail_blocks_total")),
            "avg_ttft_ms": _avg_histogram_ms("gateway_ttft_seconds"),
            "avg_tps": _avg_histogram_raw("gateway_tokens_per_second"),
            "total_cost_usd": round(_sum_local_metric("gateway_cost_usd_total"), 8),
            "spot_savings_usd": round(_sum_local_metric("gateway_spot_savings_usd_total"), 8),
        },
        "services": upstream_status,
        "tenants": tenant_snapshots,
        "models": list(route_registry.models.keys()),
    }
