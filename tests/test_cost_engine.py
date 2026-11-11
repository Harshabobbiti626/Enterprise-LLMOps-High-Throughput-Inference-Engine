from __future__ import annotations

from services.shared.cost import (
    compute_request_cost,
    estimate_messages_prompt_tokens,
    estimate_token_count,
)
from services.shared.schemas import ModelPricingConfig, TokenUsage


def test_token_estimation_bounds() -> None:
    assert estimate_token_count("") == 0
    assert estimate_token_count("abcd") == 1
    assert estimate_token_count("a" * 40) == 10
    prompt_est = estimate_messages_prompt_tokens(["hello", "world"])
    assert prompt_est > 4


def test_compute_request_cost_spot_vs_external() -> None:
    pricing = ModelPricingConfig(
        input_per_1m_usd=0.08,
        output_per_1m_usd=0.16,
        gpu_instance_type="g5.xlarge",
        gpu_hourly_spot_usd=0.36,
        gpu_hourly_ondemand_usd=1.006,
        expected_concurrent_streams=16,
    )
    usage = TokenUsage(prompt_tokens=1000, completion_tokens=500, total_tokens=1500)

    spot = compute_request_cost(pricing, usage, duration_seconds=2.0, tier="self_hosted_spot")
    assert spot.token_cost_usd > 0
    assert spot.amortized_spot_gpu_cost_usd < spot.amortized_ondemand_gpu_cost_usd
    assert spot.spot_savings_usd > 0
    assert spot.effective_billed_usd == max(spot.token_cost_usd, spot.amortized_spot_gpu_cost_usd)

    fallback = compute_request_cost(pricing, usage, duration_seconds=2.0, tier="external_fallback")
    assert fallback.spot_savings_usd == 0.0
    assert fallback.effective_billed_usd == fallback.token_cost_usd
