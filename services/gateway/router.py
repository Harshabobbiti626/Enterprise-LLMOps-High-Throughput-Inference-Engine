"""Failover routing engine, Guardrails HTTP client, SSE proxy, and FinOps reconciliation."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import random
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import httpx
from prometheus_client import Counter, Gauge, Histogram

from services.gateway.budget import BudgetStore
from services.gateway.circuit_breaker import CircuitBreakerRegistry, CircuitState
from services.gateway.config import GatewaySettings
from services.guardrails.engine import GuardrailEngine, StreamingWindowValidator
from services.shared.cost import (
    compute_request_cost,
    estimate_messages_prompt_tokens,
    estimate_token_count,
)
from services.shared.errors import GuardrailBlockedError, UpstreamUnavailableError
from services.shared.schemas import (
    ChatCompletionRequest,
    ChatMessage,
    CostBreakdown,
    GuardrailInputRequest,
    GuardrailVerdict,
    ModelRouteConfig,
    TenantPolicy,
    TokenUsage,
    UpstreamTargetConfig,
)
from services.shared.telemetry import (
    current_trace_id_hex,
    get_tracer,
    inject_trace_headers,
    set_genai_span_attributes,
)

_TRACER = get_tracer(__name__)

GATEWAY_REQUESTS_TOTAL = Counter(
    "gateway_requests_total",
    "Total chat completion requests handled by status and target",
    ["model", "tenant_id", "target", "status", "failover"],
)
GATEWAY_FAILOVERS_TOTAL = Counter(
    "gateway_failovers_total",
    "Total failover transitions from primary to secondary/fallback targets",
    ["model", "from_target", "to_target", "reason"],
)
GATEWAY_GUARDRAIL_BLOCKS_TOTAL = Counter(
    "gateway_guardrail_blocks_total",
    "Requests blocked by NeMo Guardrails before or during inference",
    ["phase", "tenant_id"],
)
GATEWAY_TTFT_SECONDS = Histogram(
    "gateway_ttft_seconds",
    "End-to-end Time to First Token observed at AI Gateway",
    ["model", "target"],
    buckets=(0.05, 0.1, 0.2, 0.35, 0.5, 0.8, 1.5, 3.0, 6.0, 15.0),
)
GATEWAY_TPS = Histogram(
    "gateway_tokens_per_second",
    "Output token generation throughput per completed stream",
    ["model", "target"],
    buckets=(5, 10, 20, 35, 50, 75, 100, 150, 250),
)
GATEWAY_COST_USD_TOTAL = Counter(
    "gateway_cost_usd_total",
    "Accumulated inference cost in USD by tenant and model",
    ["tenant_id", "model", "tier"],
)
GATEWAY_SPOT_SAVINGS_USD_TOTAL = Counter(
    "gateway_spot_savings_usd_total",
    "Accumulated compute savings from GPU Spot instances vs On-Demand",
    ["model"],
)
GATEWAY_CIRCUIT_STATE = Gauge(
    "gateway_circuit_breaker_open",
    "1 when circuit breaker is OPEN for target, 0 otherwise",
    ["target"],
)


@dataclass
class InferenceExecutionResult:
    """Completed non-streaming execution bundle with FinOps metadata."""

    payload: dict[str, Any]
    target_name: str
    failover_triggered: bool
    cost: CostBreakdown
    remaining_budget_usd: float
    ttft_ms: float
    tps: float


class GuardrailsClient:
    """Async client calling the NeMo Guardrails microservice with graceful fallback option."""

    def __init__(
        self,
        http_client: httpx.AsyncClient,
        settings: GatewaySettings,
        *,
        local_engine: GuardrailEngine | None = None,
    ) -> None:
        self._http = http_client
        self._settings = settings
        self._local_engine = local_engine or GuardrailEngine()

    async def check_input(
        self,
        *,
        profile: str,
        messages: list[ChatMessage],
        tenant_id: str,
    ) -> GuardrailVerdict:
        req = GuardrailInputRequest(
            profile=profile,
            messages=messages,
            tenant_id=tenant_id,
            redact_pii=True,
        )
        headers = inject_trace_headers()
        url = f"{self._settings.guardrails_url.rstrip('/')}/v1/guardrails/input"
        try:
            resp = await self._http.post(
                url,
                json=req.model_dump(),
                headers=headers,
                timeout=self._settings.guardrails_timeout_seconds,
            )
            resp.raise_for_status()
            return GuardrailVerdict.model_validate(resp.json())
        except (httpx.HTTPError, ValueError) as exc:
            if self._settings.gateway_strict_guardrails:
                # Fall back to embedded local GuardrailEngine rather than failing open.
                return await self._local_engine.check_input(req)
            raise GuardrailBlockedError(f"Guardrails service unreachable: {exc}") from exc

    def new_stream_validator(self) -> StreamingWindowValidator:
        return StreamingWindowValidator(
            self._local_engine,
            window_chars=512,
            overlap_chars=96,
            redact_pii=True,
        )


def _target_headers(target: UpstreamTargetConfig) -> dict[str, str]:
    headers: dict[str, str] = {"Content-Type": "application/json"}
    if target.api_key_env:
        token = os.getenv(target.api_key_env, "").strip()
        if token:
            headers["Authorization"] = f"Bearer {token}"
    return inject_trace_headers(headers)


def _compute_backoff_seconds(attempt: int) -> float:
    base = 0.08 * (2**attempt)
    return random.uniform(0.0, min(0.5, base))  # noqa: S311


class FailoverRouter:
    """Orchestrates pre-flight Guardrails, FinOps budgets, circuit breakers, and SSE failover."""

    def __init__(
        self,
        *,
        http_client: httpx.AsyncClient,
        settings: GatewaySettings,
        budget_store: BudgetStore,
        circuit_breakers: CircuitBreakerRegistry,
        guardrails: GuardrailsClient,
        event_buffer: Any | None = None,
    ) -> None:
        self._http = http_client
        self._settings = settings
        self._budgets = budget_store
        self._breakers = circuit_breakers
        self._guardrails = guardrails
        self._event_buffer = event_buffer

    async def prepare_request(
        self,
        req: ChatCompletionRequest,
        route: ModelRouteConfig,
        tenant: TenantPolicy,
    ) -> tuple[list[ChatMessage], int, float]:
        """Run FinOps budget reservation and NeMo Guardrails input checks before GPU compute."""
        est_prompt = estimate_messages_prompt_tokens([m.content for m in req.messages])
        est_completion = min(req.max_tokens or 256, route.max_output_tokens)
        est_tokens = est_prompt + est_completion
        est_cost = compute_request_cost(
            route.pricing,
            TokenUsage(
                prompt_tokens=est_prompt,
                completion_tokens=est_completion,
                total_tokens=est_tokens,
            ),
            duration_seconds=1.0,
        ).effective_billed_usd

        await self._budgets.check_and_reserve(
            tenant,
            estimated_tokens=est_tokens,
            estimated_usd=est_cost,
        )

        with _TRACER.start_as_current_span("gateway.guardrails.input") as gspan:
            verdict = await self._guardrails.check_input(
                profile=route.guardrail_profile,
                messages=req.messages,
                tenant_id=tenant.tenant_id,
            )
            gspan.set_attributes(
                {
                    "guardrails.allowed": verdict.allowed,
                    "guardrails.backend": verdict.backend,
                    "guardrails.latency_ms": verdict.latency_ms,
                }
            )
            if not verdict.allowed:
                GATEWAY_GUARDRAIL_BLOCKS_TOTAL.labels(
                    phase="input", tenant_id=tenant.tenant_id
                ).inc()
                if self._event_buffer is not None:
                    self._event_buffer.record(
                        event_type="guardrail_blocked",
                        model=req.model,
                        tenant_id=tenant.tenant_id,
                        target="nemo-guardrails",
                        status_code=400,
                        failover=False,
                        trace_id=current_trace_id_hex(),
                    )
                await self._budgets.reconcile(
                    tenant,
                    reserved_tokens=est_tokens,
                    actual_tokens=0,
                    reserved_usd=est_cost,
                    actual_usd=0.0,
                )
                raise GuardrailBlockedError(
                    verdict.blocked_reason or "Prompt blocked by enterprise security guardrails.",
                    metadata={"findings": [f.model_dump() for f in verdict.findings]},
                )

        sanitized = verdict.sanitized_messages or req.messages
        return sanitized, est_tokens, est_cost

    def _select_targets(self, route: ModelRouteConfig) -> list[UpstreamTargetConfig]:
        """Return targets ordered with closed/half-open breakers first, open breakers skipped."""
        eligible: list[UpstreamTargetConfig] = []
        for target in route.targets:
            cb = self._breakers.get(target.name)
            is_open = cb.state == CircuitState.OPEN
            GATEWAY_CIRCUIT_STATE.labels(target=target.name).set(1.0 if is_open else 0.0)
            if cb.allow_request():
                eligible.append(target)
        return eligible

    async def execute_completion(
        self,
        req: ChatCompletionRequest,
        route: ModelRouteConfig,
        tenant: TenantPolicy,
        *,
        sanitized_messages: list[ChatMessage],
        reserved_tokens: int,
        reserved_usd: float,
    ) -> InferenceExecutionResult:
        """Execute non-streaming completion across ordered targets with failover."""
        targets = self._select_targets(route)
        if not targets:
            await self._budgets.reconcile(
                tenant,
                reserved_tokens=reserved_tokens,
                actual_tokens=0,
                reserved_usd=reserved_usd,
                actual_usd=0.0,
            )
            raise UpstreamUnavailableError("All upstream inference circuit breakers are OPEN.")

        last_error: str = "unknown error"
        first_target_name = targets[0].name

        for idx, target in enumerate(targets):
            breaker = self._breakers.get(target.name)
            is_failover = idx > 0 or target.priority > 1
            if idx > 0:
                GATEWAY_FAILOVERS_TOTAL.labels(
                    model=req.model,
                    from_target=targets[idx - 1].name,
                    to_target=target.name,
                    reason=last_error[:64],
                ).inc()

            url = f"{target.base_url.rstrip('/')}/chat/completions"
            body = req.model_dump(exclude_none=True)
            body["model"] = target.model_id
            body["messages"] = [m.model_dump(exclude_none=True) for m in sanitized_messages]
            body["stream"] = False
            body["max_tokens"] = min(req.max_tokens or 512, route.max_output_tokens)

            started = time.perf_counter()
            for retry in range(2):
                try:
                    resp = await self._http.post(
                        url,
                        json=body,
                        headers=_target_headers(target),
                        timeout=target.timeout_seconds,
                    )
                    if resp.status_code in {429, 500, 502, 503, 504}:
                        last_error = f"http_{resp.status_code}"
                        if retry == 0:
                            await asyncio.sleep(_compute_backoff_seconds(retry))
                            continue
                        breaker.record_failure()
                        break

                    resp.raise_for_status()
                    data = resp.json()
                    elapsed = max(0.001, time.perf_counter() - started)
                    breaker.record_success()
                    GATEWAY_CIRCUIT_STATE.labels(target=target.name).set(0.0)

                    return await self._finalize_completion(
                        data=data,
                        req=req,
                        route=route,
                        tenant=tenant,
                        target=target,
                        elapsed_seconds=elapsed,
                        failover_triggered=is_failover or target.name != first_target_name,
                        reserved_tokens=reserved_tokens,
                        reserved_usd=reserved_usd,
                    )
                except (httpx.TimeoutException, httpx.ConnectError, httpx.ReadError) as exc:
                    last_error = type(exc).__name__
                    if retry == 0:
                        await asyncio.sleep(_compute_backoff_seconds(retry))
                        continue
                    breaker.record_failure()
                    GATEWAY_CIRCUIT_STATE.labels(target=target.name).set(
                        1.0 if breaker.state == CircuitState.OPEN else 0.0
                    )

        await self._budgets.reconcile(
            tenant,
            reserved_tokens=reserved_tokens,
            actual_tokens=0,
            reserved_usd=reserved_usd,
            actual_usd=0.0,
        )
        GATEWAY_REQUESTS_TOTAL.labels(
            model=req.model,
            tenant_id=tenant.tenant_id,
            target="none",
            status="503",
            failover="true",
        ).inc()
        raise UpstreamUnavailableError(
            f"All inference targets exhausted for '{req.model}'. Last failure: {last_error}."
        )

    async def _finalize_completion(
        self,
        *,
        data: dict[str, Any],
        req: ChatCompletionRequest,
        route: ModelRouteConfig,
        tenant: TenantPolicy,
        target: UpstreamTargetConfig,
        elapsed_seconds: float,
        failover_triggered: bool,
        reserved_tokens: int,
        reserved_usd: float,
    ) -> InferenceExecutionResult:
        usage_raw = data.get("usage") or {}
        prompt_tokens = int(usage_raw.get("prompt_tokens", reserved_tokens // 2))
        completion_tokens = int(usage_raw.get("completion_tokens", 0))
        if completion_tokens == 0 and data.get("choices"):
            content = str(data["choices"][0].get("message", {}).get("content", ""))
            completion_tokens = estimate_token_count(content)

        usage = TokenUsage(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=prompt_tokens + completion_tokens,
        )
        cost = compute_request_cost(
            route.pricing,
            usage,
            duration_seconds=elapsed_seconds,
            tier=target.tier,
        )
        snapshot = await self._budgets.reconcile(
            tenant,
            reserved_tokens=reserved_tokens,
            actual_tokens=usage.total_tokens,
            reserved_usd=reserved_usd,
            actual_usd=cost.effective_billed_usd,
        )

        ttft_ms = elapsed_seconds * 1000.0
        tps = completion_tokens / max(0.001, elapsed_seconds)

        self._record_telemetry(
            model=req.model,
            tenant=tenant,
            target=target,
            usage=usage,
            cost=cost,
            ttft_ms=ttft_ms,
            tps=tps,
            failover_triggered=failover_triggered,
        )
        return InferenceExecutionResult(
            payload=data,
            target_name=target.name,
            failover_triggered=failover_triggered,
            cost=cost,
            remaining_budget_usd=snapshot.remaining_budget_usd,
            ttft_ms=round(ttft_ms, 2),
            tps=round(tps, 2),
        )

    async def stream_completion(
        self,
        req: ChatCompletionRequest,
        route: ModelRouteConfig,
        tenant: TenantPolicy,
        *,
        sanitized_messages: list[ChatMessage],
        reserved_tokens: int,
        reserved_usd: float,
    ) -> tuple[AsyncIterator[bytes], UpstreamTargetConfig, bool]:
        """Connect to the best healthy target with first-token SLA failover before streaming."""
        targets = self._select_targets(route)
        if not targets:
            await self._budgets.reconcile(
                tenant,
                reserved_tokens=reserved_tokens,
                actual_tokens=0,
                reserved_usd=reserved_usd,
                actual_usd=0.0,
            )
            raise UpstreamUnavailableError("All upstream inference circuit breakers are OPEN.")

        first_token_sla = (
            route.sla_first_token_timeout_seconds
            if tenant.failover_mode == "sla_fast_failover"
            else target_max_timeout(targets[0].timeout_seconds)
        )

        last_error = "upstream_unavailable"
        for idx, target in enumerate(targets):
            breaker = self._breakers.get(target.name)
            is_failover = idx > 0 or target.priority > 1
            target_first_token_timeout = (
                first_token_sla if target.tier == "self_hosted_spot" else target.timeout_seconds
            )
            if idx > 0:
                GATEWAY_FAILOVERS_TOTAL.labels(
                    model=req.model,
                    from_target=targets[idx - 1].name,
                    to_target=target.name,
                    reason=last_error[:64],
                ).inc()

            url = f"{target.base_url.rstrip('/')}/chat/completions"
            body = req.model_dump(exclude_none=True)
            body["model"] = target.model_id
            body["messages"] = [m.model_dump(exclude_none=True) for m in sanitized_messages]
            body["stream"] = True
            body["stream_options"] = {"include_usage": True}
            body["max_tokens"] = min(req.max_tokens or 512, route.max_output_tokens)

            started = time.perf_counter()
            deadline = time.monotonic() + target_first_token_timeout
            stream_ctx = self._http.stream(
                "POST",
                url,
                json=body,
                headers=_target_headers(target),
                timeout=target.timeout_seconds,
            )
            try:
                remaining = max(0.01, deadline - time.monotonic())
                resp = await asyncio.wait_for(stream_ctx.__aenter__(), timeout=remaining)
            except (
                TimeoutError,
                httpx.TimeoutException,
                httpx.ConnectError,
                httpx.ReadError,
            ) as exc:
                last_error = f"connect_{type(exc).__name__}"
                with contextlib.suppress(Exception):
                    await stream_ctx.__aexit__(None, None, None)
                breaker.record_failure()
                continue

            if resp.status_code in {429, 500, 502, 503, 504}:
                last_error = f"http_{resp.status_code}"
                await stream_ctx.__aexit__(None, None, None)
                breaker.record_failure()
                continue

            line_iter = resp.aiter_lines()
            try:
                remaining = max(0.01, deadline - time.monotonic())
                first_line = await asyncio.wait_for(anext(line_iter), timeout=remaining)
            except (StopAsyncIteration, TimeoutError, httpx.HTTPError) as exc:
                last_error = f"first_token_{type(exc).__name__}"
                await stream_ctx.__aexit__(None, None, None)
                breaker.record_failure()
                continue

            breaker.record_success()
            first_token_time = time.perf_counter()
            ttft_ms = (first_token_time - started) * 1000.0

            async def _sse_generator(
                bound_ctx: Any = stream_ctx,
                bound_iter: AsyncIterator[str] = line_iter,
                bound_first: str = first_line,
                bound_target: UpstreamTargetConfig = target,
                bound_started: float = started,
                bound_ttft_ms: float = ttft_ms,
                bound_failover: bool = is_failover,
            ) -> AsyncIterator[bytes]:
                validator = (
                    self._guardrails.new_stream_validator()
                    if self._settings.gateway_enable_output_stream_guardrails
                    else None
                )
                accumulated_chars = 0
                observed_usage: TokenUsage | None = None

                try:
                    lines_to_emit = [bound_first]
                    for line in lines_to_emit:
                        chunk_bytes, delta_text, parsed_usage = _process_sse_line(line)
                        if parsed_usage is not None:
                            observed_usage = parsed_usage
                        if delta_text:
                            accumulated_chars += len(delta_text)
                            if validator is not None:
                                verdict = await validator.push_delta(delta_text)
                                if verdict is not None and not verdict.allowed:
                                    GATEWAY_GUARDRAIL_BLOCKS_TOTAL.labels(
                                        phase="output_stream", tenant_id=tenant.tenant_id
                                    ).inc()
                                    yield _guardrail_abort_sse_chunk(
                                        verdict.blocked_reason or "Output guardrail violation"
                                    )
                                    yield b"data: [DONE]\n\n"
                                    return
                        if chunk_bytes:
                            yield chunk_bytes

                    async for line in bound_iter:
                        chunk_bytes, delta_text, parsed_usage = _process_sse_line(line)
                        if parsed_usage is not None:
                            observed_usage = parsed_usage
                        if delta_text:
                            accumulated_chars += len(delta_text)
                            if validator is not None:
                                verdict = await validator.push_delta(delta_text)
                                if verdict is not None and not verdict.allowed:
                                    GATEWAY_GUARDRAIL_BLOCKS_TOTAL.labels(
                                        phase="output_stream", tenant_id=tenant.tenant_id
                                    ).inc()
                                    yield _guardrail_abort_sse_chunk(
                                        verdict.blocked_reason or "Output guardrail violation"
                                    )
                                    yield b"data: [DONE]\n\n"
                                    return
                        if chunk_bytes:
                            yield chunk_bytes

                    if validator is not None:
                        final_verdict = await validator.push_delta("", is_final=True)
                        if final_verdict is not None and not final_verdict.allowed:
                            GATEWAY_GUARDRAIL_BLOCKS_TOTAL.labels(
                                phase="output_stream", tenant_id=tenant.tenant_id
                            ).inc()
                            yield _guardrail_abort_sse_chunk(
                                final_verdict.blocked_reason or "Output guardrail violation"
                            )
                finally:
                    await bound_ctx.__aexit__(None, None, None)
                    total_elapsed = max(0.001, time.perf_counter() - bound_started)
                    completion_tokens = (
                        observed_usage.completion_tokens
                        if observed_usage is not None
                        else max(1, accumulated_chars // 4)
                    )
                    prompt_tokens = (
                        observed_usage.prompt_tokens
                        if observed_usage is not None
                        else estimate_messages_prompt_tokens(
                            [m.content for m in sanitized_messages]
                        )
                    )
                    usage = TokenUsage(
                        prompt_tokens=prompt_tokens,
                        completion_tokens=completion_tokens,
                        total_tokens=prompt_tokens + completion_tokens,
                    )
                    cost = compute_request_cost(
                        route.pricing,
                        usage,
                        duration_seconds=total_elapsed,
                        tier=bound_target.tier,
                    )
                    await self._budgets.reconcile(
                        tenant,
                        reserved_tokens=reserved_tokens,
                        actual_tokens=usage.total_tokens,
                        reserved_usd=reserved_usd,
                        actual_usd=cost.effective_billed_usd,
                    )
                    decode_secs = max(0.001, total_elapsed - (bound_ttft_ms / 1000.0))
                    tps = completion_tokens / decode_secs
                    self._record_telemetry(
                        model=req.model,
                        tenant=tenant,
                        target=bound_target,
                        usage=usage,
                        cost=cost,
                        ttft_ms=bound_ttft_ms,
                        tps=tps,
                        failover_triggered=bound_failover,
                    )

            return _sse_generator(), target, is_failover

        await self._budgets.reconcile(
            tenant,
            reserved_tokens=reserved_tokens,
            actual_tokens=0,
            reserved_usd=reserved_usd,
            actual_usd=0.0,
        )
        raise UpstreamUnavailableError(
            f"All streaming inference targets failed for '{req.model}': {last_error}"
        )

    def _record_telemetry(
        self,
        *,
        model: str,
        tenant: TenantPolicy,
        target: UpstreamTargetConfig,
        usage: TokenUsage,
        cost: CostBreakdown,
        ttft_ms: float,
        tps: float,
        failover_triggered: bool,
    ) -> None:
        GATEWAY_REQUESTS_TOTAL.labels(
            model=model,
            tenant_id=tenant.tenant_id,
            target=target.name,
            status="200",
            failover=str(failover_triggered).lower(),
        ).inc()
        GATEWAY_TTFT_SECONDS.labels(model=model, target=target.name).observe(ttft_ms / 1000.0)
        GATEWAY_TPS.labels(model=model, target=target.name).observe(tps)
        GATEWAY_COST_USD_TOTAL.labels(
            tenant_id=tenant.tenant_id, model=model, tier=target.tier
        ).inc(cost.effective_billed_usd)
        if cost.spot_savings_usd > 0:
            GATEWAY_SPOT_SAVINGS_USD_TOTAL.labels(model=model).inc(cost.spot_savings_usd)

        if self._event_buffer is not None:
            self._event_buffer.record(
                event_type="completion",
                model=model,
                tenant_id=tenant.tenant_id,
                target=target.name,
                status_code=200,
                failover=failover_triggered,
                ttft_ms=ttft_ms,
                tps=tps,
                tokens=usage.total_tokens,
                cost_usd=cost.effective_billed_usd,
                trace_id=current_trace_id_hex(),
            )

        from opentelemetry import trace

        span = trace.get_current_span()
        set_genai_span_attributes(
            span,
            model=model,
            tenant_id=tenant.tenant_id,
            target_name=target.name,
            prompt_tokens=usage.prompt_tokens,
            completion_tokens=usage.completion_tokens,
            ttft_ms=ttft_ms,
            tps=tps,
            cost_usd=cost.effective_billed_usd,
            spot_savings_usd=cost.spot_savings_usd,
            failover_triggered=failover_triggered,
        )


def target_max_timeout(timeout_seconds: float) -> float:
    return max(timeout_seconds, 300.0)


def _process_sse_line(line: str) -> tuple[bytes, str, TokenUsage | None]:
    if not line:
        return b"", "", None
    if not line.startswith("data:"):
        return f"{line}\n".encode(), "", None
    raw_data = line[5:].strip()
    if raw_data == "[DONE]":
        return b"data: [DONE]\n\n", "", None

    delta_text = ""
    usage: TokenUsage | None = None
    try:
        parsed = json.loads(raw_data)
        choices = parsed.get("choices") or []
        if choices:
            delta_text = str(choices[0].get("delta", {}).get("content", "") or "")
        if parsed.get("usage"):
            u = parsed["usage"]
            usage = TokenUsage(
                prompt_tokens=int(u.get("prompt_tokens", 0)),
                completion_tokens=int(u.get("completion_tokens", 0)),
                total_tokens=int(u.get("total_tokens", 0)),
            )
    except ValueError:
        pass

    return f"data: {raw_data}\n\n".encode(), delta_text, usage


def _guardrail_abort_sse_chunk(reason: str) -> bytes:
    payload = {
        "id": "chatcmpl-guardrail-abort",
        "object": "chat.completion.chunk",
        "choices": [
            {
                "index": 0,
                "delta": {"content": f"\n\n[Stream terminated by Security Guardrails: {reason}]"},
                "finish_reason": "content_filter",
            }
        ],
    }
    return f"data: {json.dumps(payload)}\n\n".encode()
