"""Strict Pydantic v2 domain models shared across Gateway, Guardrails, and Simulator."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class ChatMessage(BaseModel):
    """Single message in an OpenAI-compatible chat completion request."""

    model_config = ConfigDict(extra="allow")

    role: Literal["system", "user", "assistant", "tool"]
    content: str = Field(min_length=1, max_length=256_000)
    name: str | None = None


class ChatCompletionRequest(BaseModel):
    """OpenAI-compatible /v1/chat/completions payload with strict bounds."""

    model_config = ConfigDict(extra="allow")

    model: str = Field(min_length=1, max_length=128)
    messages: list[ChatMessage] = Field(min_length=1, max_length=128)
    max_tokens: int | None = Field(default=512, ge=1, le=32768)
    temperature: float = Field(default=0.7, ge=0.0, le=2.0)
    top_p: float = Field(default=1.0, ge=0.0, le=1.0)
    stream: bool = False
    stream_options: dict[str, Any] | None = None
    user: str | None = None


class TokenUsage(BaseModel):
    """Token consumption summary returned by vLLM or estimated at boundary."""

    prompt_tokens: int = Field(ge=0)
    completion_tokens: int = Field(ge=0)
    total_tokens: int = Field(ge=0)


class ChatChoice(BaseModel):
    """Single completion choice."""

    index: int = 0
    message: ChatMessage
    finish_reason: str | None = "stop"


class ChatCompletionResponse(BaseModel):
    """OpenAI-compatible non-streaming completion response."""

    model_config = ConfigDict(extra="allow")

    id: str
    object: Literal["chat.completion"] = "chat.completion"
    created: int
    model: str
    choices: list[ChatChoice]
    usage: TokenUsage | None = None


class GuardrailFinding(BaseModel):
    """Individual safety/security rule violation or redaction event."""

    category: Literal["prompt_injection", "jailbreak", "pii", "topic_violation", "toxicity"]
    rule_id: str
    severity: Literal["low", "medium", "high", "critical"]
    detail: str
    action: Literal["block", "redact", "warn"]


class GuardrailInputRequest(BaseModel):
    """Request to evaluate input messages before GPU inference."""

    profile: str = "enterprise-strict"
    messages: list[ChatMessage]
    tenant_id: str | None = None
    redact_pii: bool = True


class GuardrailOutputRequest(BaseModel):
    """Request to evaluate an incremental or complete completion chunk."""

    profile: str = "enterprise-strict"
    text: str
    is_final: bool = False
    redact_pii: bool = True


class GuardrailVerdict(BaseModel):
    """Outcome returned by NeMo Guardrails / policy engine."""

    allowed: bool
    blocked_reason: str | None = None
    findings: list[GuardrailFinding] = Field(default_factory=list)
    sanitized_messages: list[ChatMessage] | None = None
    sanitized_text: str | None = None
    latency_ms: float = Field(ge=0.0)
    backend: str


class ModelPricingConfig(BaseModel):
    """Per-model token pricing and GPU instance cost benchmark."""

    input_per_1m_usd: float = Field(ge=0.0)
    output_per_1m_usd: float = Field(ge=0.0)
    gpu_instance_type: str = "g5.xlarge"
    gpu_hourly_spot_usd: float = Field(ge=0.0)
    gpu_hourly_ondemand_usd: float = Field(ge=0.0)
    expected_concurrent_streams: int = Field(default=16, ge=1)


class UpstreamTargetConfig(BaseModel):
    """Ordered inference backend target inside a model failover chain."""

    name: str
    base_url: str
    model_id: str
    priority: int = Field(ge=1)
    tier: Literal["self_hosted_spot", "self_hosted_warm", "external_fallback"] = "self_hosted_spot"
    timeout_seconds: float = Field(default=30.0, gt=0.0)
    api_key_env: str | None = None


class ModelRouteConfig(BaseModel):
    """Model alias configuration, SLA bounds, pricing, and failover targets."""

    upstream_model: str
    context_window: int = Field(default=8192, ge=256)
    max_output_tokens: int = Field(default=2048, ge=1)
    guardrail_profile: str = "enterprise-strict"
    sla_first_token_timeout_seconds: float = Field(default=4.0, gt=0.1)
    pricing: ModelPricingConfig
    targets: list[UpstreamTargetConfig] = Field(min_length=1)


class TenantPolicy(BaseModel):
    """Virtual API key policy enforcing RPM, TPM, and monthly USD caps."""

    tenant_id: str
    virtual_key: str
    rpm_limit: int = Field(ge=1)
    tpm_limit: int = Field(ge=1)
    monthly_budget_usd: float = Field(ge=0.0)
    allowed_models: list[str]
    failover_mode: Literal["sla_fast_failover", "wait_for_scale_from_zero"] = "sla_fast_failover"


class CostBreakdown(BaseModel):
    """FinOps attribution combining token-equivalent and Spot GPU savings metrics."""

    token_cost_usd: float = Field(ge=0.0)
    amortized_spot_gpu_cost_usd: float = Field(ge=0.0)
    amortized_ondemand_gpu_cost_usd: float = Field(ge=0.0)
    spot_savings_usd: float = Field(ge=0.0)
    effective_billed_usd: float = Field(ge=0.0)


class TenantUsageSnapshot(BaseModel):
    """Real-time tenant consumption snapshot for FinOps reporting."""

    tenant_id: str
    rpm_used: int
    rpm_limit: int
    tpm_used: int
    tpm_limit: int
    monthly_spend_usd: float
    monthly_budget_usd: float
    remaining_budget_usd: float
