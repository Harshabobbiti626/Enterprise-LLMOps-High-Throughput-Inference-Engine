"""Atomic per-tenant RPM, TPM, and monthly USD FinOps budget enforcement."""

from __future__ import annotations

import asyncio
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol

from services.shared.errors import QuotaExceededError
from services.shared.schemas import TenantPolicy, TenantUsageSnapshot

_RESERVE_LUA = """
local rpm_key = KEYS[1]
local tpm_key = KEYS[2]
local usd_key = KEYS[3]

local rpm_limit = tonumber(ARGV[1])
local tpm_limit = tonumber(ARGV[2])
local usd_limit = tonumber(ARGV[3])
local est_tokens = tonumber(ARGV[4])
local est_usd = tonumber(ARGV[5])
local minute_ttl = tonumber(ARGV[6])

local cur_rpm = tonumber(redis.call('GET', rpm_key) or '0')
local cur_tpm = tonumber(redis.call('GET', tpm_key) or '0')
local cur_usd = tonumber(redis.call('GET', usd_key) or '0')

if (cur_rpm + 1) > rpm_limit then
    return {0, 'RPM_EXCEEDED', cur_rpm, cur_tpm, cur_usd}
end
if (cur_tpm + est_tokens) > tpm_limit then
    return {0, 'TPM_EXCEEDED', cur_rpm, cur_tpm, cur_usd}
end
if (cur_usd + est_usd) > usd_limit then
    return {0, 'BUDGET_EXCEEDED', cur_rpm, cur_tpm, cur_usd}
end

local new_rpm = redis.call('INCR', rpm_key)
if new_rpm == 1 then
    redis.call('EXPIRE', rpm_key, minute_ttl)
end

local new_tpm = redis.call('INCRBY', tpm_key, est_tokens)
if redis.call('TTL', tpm_key) < 0 then
    redis.call('EXPIRE', tpm_key, minute_ttl)
end

local new_usd = redis.call('INCRBYFLOAT', usd_key, est_usd)
return {1, 'OK', new_rpm, new_tpm, tonumber(new_usd)}
"""


class BudgetStore(Protocol):
    """Interface for tenant rate limit and monthly spend ledgers."""

    async def check_and_reserve(
        self,
        policy: TenantPolicy,
        *,
        estimated_tokens: int,
        estimated_usd: float,
    ) -> None: ...

    async def reconcile(
        self,
        policy: TenantPolicy,
        *,
        reserved_tokens: int,
        actual_tokens: int,
        reserved_usd: float,
        actual_usd: float,
    ) -> TenantUsageSnapshot: ...

    async def get_usage(self, policy: TenantPolicy) -> TenantUsageSnapshot: ...


@dataclass
class _TenantBucket:
    request_timestamps: deque[float] = field(default_factory=deque)
    token_events: deque[tuple[float, int]] = field(default_factory=deque)
    month_key: str = ""
    monthly_spend_usd: float = 0.0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class InMemoryBudgetStore:
    """Concurrency-safe 60s sliding-window ledger used in tests and single-node dev runs."""

    _WINDOW_SECONDS = 60.0

    def __init__(self) -> None:
        self._buckets: dict[str, _TenantBucket] = {}

    def _get_bucket(self, tenant_id: str) -> _TenantBucket:
        bucket = self._buckets.get(tenant_id)
        if bucket is None:
            bucket = _TenantBucket()
            self._buckets[tenant_id] = bucket
        return bucket

    @classmethod
    def _roll_windows(cls, bucket: _TenantBucket) -> float:
        now_mono = time.monotonic()
        cutoff = now_mono - cls._WINDOW_SECONDS
        while bucket.request_timestamps and bucket.request_timestamps[0] <= cutoff:
            bucket.request_timestamps.popleft()
        while bucket.token_events and bucket.token_events[0][0] <= cutoff:
            bucket.token_events.popleft()

        month_key = datetime.now(UTC).strftime("%Y-%m")
        if bucket.month_key != month_key:
            bucket.month_key = month_key
            bucket.monthly_spend_usd = 0.0
        return now_mono

    async def check_and_reserve(
        self,
        policy: TenantPolicy,
        *,
        estimated_tokens: int,
        estimated_usd: float,
    ) -> None:
        bucket = self._get_bucket(policy.tenant_id)
        async with bucket.lock:
            now_mono = self._roll_windows(bucket)
            rpm_used = len(bucket.request_timestamps)
            tpm_used = sum(tokens for _, tokens in bucket.token_events)
            if rpm_used + 1 > policy.rpm_limit:
                raise QuotaExceededError(
                    f"Tenant '{policy.tenant_id}' exceeded RPM limit ({policy.rpm_limit}/min).",
                    headers={"Retry-After": "60"},
                )
            if tpm_used + estimated_tokens > policy.tpm_limit:
                raise QuotaExceededError(
                    f"Tenant '{policy.tenant_id}' exceeded TPM limit ({policy.tpm_limit}/min).",
                    headers={"Retry-After": "60"},
                )
            if bucket.monthly_spend_usd + estimated_usd > policy.monthly_budget_usd:
                raise QuotaExceededError(
                    f"Tenant '{policy.tenant_id}' exhausted monthly budget "
                    f"(${policy.monthly_budget_usd:.2f}).",
                    headers={"Retry-After": "3600"},
                )
            bucket.request_timestamps.append(now_mono)
            bucket.token_events.append((now_mono, estimated_tokens))
            bucket.monthly_spend_usd += estimated_usd

    async def reconcile(
        self,
        policy: TenantPolicy,
        *,
        reserved_tokens: int,
        actual_tokens: int,
        reserved_usd: float,
        actual_usd: float,
    ) -> TenantUsageSnapshot:
        bucket = self._get_bucket(policy.tenant_id)
        async with bucket.lock:
            now_mono = self._roll_windows(bucket)
            delta = actual_tokens - reserved_tokens
            if delta != 0:
                bucket.token_events.append((now_mono, delta))
            bucket.monthly_spend_usd = max(
                0.0, bucket.monthly_spend_usd - reserved_usd + actual_usd
            )
            return self._snapshot(policy, bucket)

    async def get_usage(self, policy: TenantPolicy) -> TenantUsageSnapshot:
        bucket = self._get_bucket(policy.tenant_id)
        async with bucket.lock:
            self._roll_windows(bucket)
            return self._snapshot(policy, bucket)

    @staticmethod
    def _snapshot(policy: TenantPolicy, bucket: _TenantBucket) -> TenantUsageSnapshot:
        remaining = max(0.0, policy.monthly_budget_usd - bucket.monthly_spend_usd)
        tpm_used = max(0, sum(tokens for _, tokens in bucket.token_events))
        return TenantUsageSnapshot(
            tenant_id=policy.tenant_id,
            rpm_used=len(bucket.request_timestamps),
            rpm_limit=policy.rpm_limit,
            tpm_used=tpm_used,
            tpm_limit=policy.tpm_limit,
            monthly_spend_usd=round(bucket.monthly_spend_usd, 6),
            monthly_budget_usd=policy.monthly_budget_usd,
            remaining_budget_usd=round(remaining, 6),
        )


class RedisBudgetStore:
    """Atomic Redis Lua-backed FinOps quota store for multi-replica Gateway pods."""

    def __init__(self, redis_client: Any) -> None:
        self._redis = redis_client
        self._reserve_script = self._redis.register_script(_RESERVE_LUA)

    @staticmethod
    def _keys(tenant_id: str) -> tuple[str, str, str]:
        now = datetime.now(UTC)
        minute_epoch = int(time.time() // 60)
        month_key = now.strftime("%Y-%m")
        return (
            f"finops:{tenant_id}:rpm:{minute_epoch}",
            f"finops:{tenant_id}:tpm:{minute_epoch}",
            f"finops:{tenant_id}:usd:{month_key}",
        )

    async def check_and_reserve(
        self,
        policy: TenantPolicy,
        *,
        estimated_tokens: int,
        estimated_usd: float,
    ) -> None:
        rpm_key, tpm_key, usd_key = self._keys(policy.tenant_id)
        res = await self._reserve_script(
            keys=[rpm_key, tpm_key, usd_key],
            args=[
                policy.rpm_limit,
                policy.tpm_limit,
                policy.monthly_budget_usd,
                estimated_tokens,
                estimated_usd,
                65,
            ],
        )
        allowed = int(res[0]) == 1
        reason = res[1].decode() if isinstance(res[1], bytes) else str(res[1])
        if not allowed:
            retry_after = "3600" if reason == "BUDGET_EXCEEDED" else "60"
            raise QuotaExceededError(
                f"Tenant '{policy.tenant_id}' quota check failed: {reason}.",
                headers={"Retry-After": retry_after},
                metadata={"reason": reason},
            )

    async def reconcile(
        self,
        policy: TenantPolicy,
        *,
        reserved_tokens: int,
        actual_tokens: int,
        reserved_usd: float,
        actual_usd: float,
    ) -> TenantUsageSnapshot:
        _, tpm_key, usd_key = self._keys(policy.tenant_id)
        token_delta = actual_tokens - reserved_tokens
        usd_delta = actual_usd - reserved_usd
        if token_delta != 0:
            await self._redis.incrby(tpm_key, token_delta)
        if abs(usd_delta) > 1e-10:
            await self._redis.incrbyfloat(usd_key, usd_delta)
        return await self.get_usage(policy)

    async def get_usage(self, policy: TenantPolicy) -> TenantUsageSnapshot:
        rpm_key, tpm_key, usd_key = self._keys(policy.tenant_id)
        raw_rpm, raw_tpm, raw_usd = await self._redis.mget(rpm_key, tpm_key, usd_key)
        rpm_used = int(raw_rpm or 0)
        tpm_used = int(raw_tpm or 0)
        spend_usd = max(0.0, float(raw_usd or 0.0))
        remaining = max(0.0, policy.monthly_budget_usd - spend_usd)
        return TenantUsageSnapshot(
            tenant_id=policy.tenant_id,
            rpm_used=rpm_used,
            rpm_limit=policy.rpm_limit,
            tpm_used=tpm_used,
            tpm_limit=policy.tpm_limit,
            monthly_spend_usd=round(spend_usd, 6),
            monthly_budget_usd=policy.monthly_budget_usd,
            remaining_budget_usd=round(remaining, 6),
        )
