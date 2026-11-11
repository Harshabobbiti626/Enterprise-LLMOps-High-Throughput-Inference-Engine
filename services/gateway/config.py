"""Gateway configuration loader with ${VAR:-default} YAML interpolation."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel
from pydantic_settings import BaseSettings, SettingsConfigDict

from services.shared.schemas import ModelRouteConfig, TenantPolicy

_ENV_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


class GatewaySettings(BaseSettings):
    """Runtime settings for the Enterprise AI Gateway."""

    model_config = SettingsConfigDict(env_prefix="", extra="ignore")

    environment: str = "local"
    routes_config_path: str = "config/gateway-routes.yaml"
    budget_store_backend: str = "memory"
    redis_url: str = "redis://localhost:6379/0"

    guardrails_url: str = "http://localhost:8081"
    guardrails_timeout_seconds: float = 2.5
    gateway_strict_guardrails: bool = True
    gateway_enable_output_stream_guardrails: bool = True

    gateway_request_timeout_seconds: float = 60.0
    gateway_first_token_sla_seconds: float = 4.0

    circuit_failure_threshold: int = 3
    circuit_recovery_timeout_seconds: float = 20.0
    circuit_half_open_max_calls: int = 2

    otel_service_name: str = "llmops-ai-gateway"
    otel_exporter_otlp_endpoint: str = ""


class GatewayRegistry(BaseModel):
    """Validated model routes and tenant virtual-key policies."""

    models: dict[str, ModelRouteConfig]
    tenants_by_key: dict[str, TenantPolicy]
    tenants_by_id: dict[str, TenantPolicy]

    def resolve_tenant(self, authorization_header: str | None) -> TenantPolicy | None:
        """Resolve bearer virtual key into a TenantPolicy."""
        if not authorization_header:
            return None
        parts = authorization_header.strip().split(" ", 1)
        if len(parts) != 2 or parts[0].lower() != "bearer":
            return None
        return self.tenants_by_key.get(parts[1].strip())


def _interpolate_env_vars(node: Any) -> Any:
    """Recursively resolve ${VAR:-default} placeholders in loaded YAML structures."""
    if isinstance(node, str):

        def _replace(match: re.Match[str]) -> str:
            var_name = match.group(1)
            default_val = match.group(2) if match.group(2) is not None else ""
            return os.getenv(var_name, default_val)

        return _ENV_PATTERN.sub(_replace, node)
    if isinstance(node, list):
        return [_interpolate_env_vars(item) for item in node]
    if isinstance(node, dict):
        return {k: _interpolate_env_vars(v) for k, v in node.items()}
    return node


def load_gateway_registry(path: str | Path) -> GatewayRegistry:
    """Load and validate routing, failover, pricing, and tenant policies from YAML."""
    raw_text = Path(path).read_text(encoding="utf-8")
    parsed = yaml.safe_load(raw_text) or {}
    resolved = _interpolate_env_vars(parsed)

    models_raw = resolved.get("models", {})
    models: dict[str, ModelRouteConfig] = {}
    for alias, cfg in models_raw.items():
        route = ModelRouteConfig.model_validate(cfg)
        route.targets.sort(key=lambda t: t.priority)
        models[alias] = route

    tenants_by_key: dict[str, TenantPolicy] = {}
    tenants_by_id: dict[str, TenantPolicy] = {}
    for tenant_raw in resolved.get("tenants", []):
        policy = TenantPolicy.model_validate(tenant_raw)
        tenants_by_key[policy.virtual_key] = policy
        tenants_by_id[policy.tenant_id] = policy

    return GatewayRegistry(
        models=models,
        tenants_by_key=tenants_by_key,
        tenants_by_id=tenants_by_id,
    )
