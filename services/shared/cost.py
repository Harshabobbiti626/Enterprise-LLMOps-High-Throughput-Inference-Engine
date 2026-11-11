"""Token accounting and GPU-second Spot FinOps cost calculation engine."""

from __future__ import annotations

import math

from services.shared.schemas import CostBreakdown, ModelPricingConfig, TokenUsage


def estimate_token_count(text: str) -> int:
    """Fast heuristic token estimator (~4 chars/token) for pre-flight budget reservations."""
    if not text:
        return 0
    return max(1, math.ceil(len(text) / 4))


def estimate_messages_prompt_tokens(messages: list[str]) -> int:
    """Estimate total prompt tokens across chat messages including role framing overhead."""
    per_message_overhead = 4
    return sum(estimate_token_count(msg) + per_message_overhead for msg in messages) + 2


def compute_request_cost(
    pricing: ModelPricingConfig,
    usage: TokenUsage,
    *,
    duration_seconds: float,
    tier: str = "self_hosted_spot",
) -> CostBreakdown:
    """Compute token-equivalent USD cost and amortized Spot GPU savings for an inference call."""
    token_cost = (usage.prompt_tokens / 1_000_000.0) * pricing.input_per_1m_usd + (
        usage.completion_tokens / 1_000_000.0
    ) * pricing.output_per_1m_usd

    safe_duration = max(0.0, duration_seconds)
    concurrency = max(1, pricing.expected_concurrent_streams)
    spot_gpu_cost = (pricing.gpu_hourly_spot_usd / 3600.0) * safe_duration / concurrency
    ondemand_gpu_cost = (pricing.gpu_hourly_ondemand_usd / 3600.0) * safe_duration / concurrency

    if tier == "self_hosted_spot":
        spot_savings = max(0.0, ondemand_gpu_cost - spot_gpu_cost)
        effective_billed = max(token_cost, spot_gpu_cost)
    else:
        spot_savings = 0.0
        effective_billed = token_cost

    return CostBreakdown(
        token_cost_usd=round(token_cost, 8),
        amortized_spot_gpu_cost_usd=round(spot_gpu_cost, 8),
        amortized_ondemand_gpu_cost_usd=round(ondemand_gpu_cost, 8),
        spot_savings_usd=round(spot_savings, 8),
        effective_billed_usd=round(effective_billed, 8),
    )
