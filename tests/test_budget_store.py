from __future__ import annotations

from typing import Any

import pytest
from services.gateway.budget import InMemoryBudgetStore, RedisBudgetStore
from services.shared.errors import QuotaExceededError
from services.shared.schemas import TenantPolicy


class FakeRedisClient:
    """Minimal async Redis test double mimicking Lua script execution and counters."""

    def __init__(self) -> None:
        self.kv: dict[str, float | int] = {}

    def register_script(self, _script: str) -> Any:
        async def _run(*, keys: list[str], args: list[Any]) -> list[Any]:
            rpm_key, tpm_key, usd_key = keys
            rpm_limit, tpm_limit, usd_limit = int(args[0]), int(args[1]), float(args[2])
            est_tokens, est_usd = int(args[3]), float(args[4])

            cur_rpm = int(self.kv.get(rpm_key, 0))
            cur_tpm = int(self.kv.get(tpm_key, 0))
            cur_usd = float(self.kv.get(usd_key, 0.0))

            if cur_rpm + 1 > rpm_limit:
                return [0, b"RPM_EXCEEDED", cur_rpm, cur_tpm, cur_usd]
            if cur_tpm + est_tokens > tpm_limit:
                return [0, b"TPM_EXCEEDED", cur_rpm, cur_tpm, cur_usd]
            if cur_usd + est_usd > usd_limit:
                return [0, b"BUDGET_EXCEEDED", cur_rpm, cur_tpm, cur_usd]

            self.kv[rpm_key] = cur_rpm + 1
            self.kv[tpm_key] = cur_tpm + est_tokens
            self.kv[usd_key] = cur_usd + est_usd
            return [1, b"OK", self.kv[rpm_key], self.kv[tpm_key], self.kv[usd_key]]

        return _run

    async def incrby(self, key: str, amount: int) -> int:
        self.kv[key] = int(self.kv.get(key, 0)) + amount
        return int(self.kv[key])

    async def incrbyfloat(self, key: str, amount: float) -> float:
        self.kv[key] = float(self.kv.get(key, 0.0)) + amount
        return float(self.kv[key])

    async def mget(self, *keys: str) -> list[Any]:
        return [self.kv.get(k) for k in keys]


@pytest.mark.asyncio
async def test_inmemory_budget_store_enforces_rpm_tpm_and_monthly_usd() -> None:
    store = InMemoryBudgetStore()
    policy = TenantPolicy(
        tenant_id="tenant-a",
        virtual_key="vk-a",
        rpm_limit=2,
        tpm_limit=100,
        monthly_budget_usd=0.05,
        allowed_models=["llama-3.1-8b-instruct"],
    )

    await store.check_and_reserve(policy, estimated_tokens=40, estimated_usd=0.02)
    snapshot = await store.reconcile(
        policy,
        reserved_tokens=40,
        actual_tokens=30,
        reserved_usd=0.02,
        actual_usd=0.015,
    )
    assert snapshot.rpm_used == 1
    assert snapshot.tpm_used == 30
    assert snapshot.monthly_spend_usd == pytest.approx(0.015)

    # Exceed TPM
    with pytest.raises(QuotaExceededError, match="TPM limit"):
        await store.check_and_reserve(policy, estimated_tokens=80, estimated_usd=0.01)

    # Exceed Budget
    with pytest.raises(QuotaExceededError, match="monthly budget"):
        await store.check_and_reserve(policy, estimated_tokens=10, estimated_usd=0.04)

    # Second valid request hits RPM=2, third hits RPM limit
    await store.check_and_reserve(policy, estimated_tokens=10, estimated_usd=0.01)
    with pytest.raises(QuotaExceededError, match="RPM limit"):
        await store.check_and_reserve(policy, estimated_tokens=10, estimated_usd=0.001)


@pytest.mark.asyncio
async def test_redis_budget_store_lua_reservation_and_reconcile() -> None:
    store = RedisBudgetStore(FakeRedisClient())
    policy = TenantPolicy(
        tenant_id="tenant-redis",
        virtual_key="vk-redis",
        rpm_limit=2,
        tpm_limit=100,
        monthly_budget_usd=0.05,
        allowed_models=["llama-3.1-8b-instruct"],
    )

    await store.check_and_reserve(policy, estimated_tokens=50, estimated_usd=0.02)
    snapshot = await store.reconcile(
        policy,
        reserved_tokens=50,
        actual_tokens=30,
        reserved_usd=0.02,
        actual_usd=0.01,
    )
    assert snapshot.rpm_used == 1
    assert snapshot.tpm_used == 30
    assert snapshot.monthly_spend_usd == pytest.approx(0.01)

    with pytest.raises(QuotaExceededError, match="TPM_EXCEEDED"):
        await store.check_and_reserve(policy, estimated_tokens=90, estimated_usd=0.005)

    with pytest.raises(QuotaExceededError, match="BUDGET_EXCEEDED"):
        await store.check_and_reserve(policy, estimated_tokens=10, estimated_usd=0.05)

    await store.check_and_reserve(policy, estimated_tokens=10, estimated_usd=0.01)
    with pytest.raises(QuotaExceededError, match="RPM_EXCEEDED"):
        await store.check_and_reserve(policy, estimated_tokens=10, estimated_usd=0.001)
