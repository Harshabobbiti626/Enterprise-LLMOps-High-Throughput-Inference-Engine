"""OpenAI-compatible vLLM simulator emitting authentic vllm:* metrics and OTLP spans."""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import StreamingResponse
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest
from pydantic import BaseModel

from services.shared.cost import estimate_messages_prompt_tokens
from services.shared.schemas import ChatCompletionRequest
from services.shared.telemetry import configure_telemetry, extract_trace_context, get_tracer

configure_telemetry(os.getenv("OTEL_SERVICE_NAME", "vllm-simulator"))
_TRACER = get_tracer(__name__)

VLLM_TTFT_SECONDS = Histogram(
    "vllm:time_to_first_token_seconds",
    "Histogram of time to first token in seconds",
    ["model_name"],
    buckets=(0.01, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0),
)
VLLM_ITL_SECONDS = Histogram(
    "vllm:inter_token_latency_seconds",
    "Histogram of inter-token latency in seconds",
    ["model_name"],
    buckets=(0.005, 0.01, 0.02, 0.035, 0.05, 0.1, 0.25),
)
VLLM_PROMPT_TOKENS = Counter(
    "vllm:prompt_tokens_total",
    "Number of prefill tokens processed",
    ["model_name"],
)
VLLM_GENERATION_TOKENS = Counter(
    "vllm:generation_tokens_total",
    "Number of generation tokens produced",
    ["model_name"],
)
VLLM_REQUESTS_RUNNING = Gauge(
    "vllm:num_requests_running",
    "Number of requests currently running on GPU",
    ["model_name"],
)
VLLM_REQUESTS_WAITING = Gauge(
    "vllm:num_requests_waiting",
    "Number of requests waiting in scheduler queue",
    ["model_name"],
)
VLLM_KV_CACHE_USAGE = Gauge(
    "vllm:kv_cache_usage_perc",
    "KV-cache utilization ratio between 0.0 and 1.0",
    ["model_name"],
)


class FaultInjectionConfig(BaseModel):
    """Runtime fault injection settings for chaos & Spot interruption tests."""

    inject_http_503: bool = False
    extra_ttft_ms: float = 0.0
    itl_ms: float = 12.0
    forced_response_text: str | None = None


@dataclass
class SimulatorState:
    model_name: str
    fault: FaultInjectionConfig


def create_app(model_name: str | None = None) -> FastAPI:
    """Create a vLLM-compatible simulator FastAPI app."""
    served_model: str = (
        model_name
        if model_name is not None
        else os.getenv("SIMULATOR_MODEL_NAME") or "meta-llama/Meta-Llama-3.1-8B-Instruct"
    )
    base_ttft_ms = float(os.getenv("SIMULATOR_BASE_TTFT_MS", "35"))
    base_itl_ms = float(os.getenv("SIMULATOR_BASE_ITL_MS", "12"))
    state = SimulatorState(
        model_name=served_model,
        fault=FaultInjectionConfig(itl_ms=base_itl_ms),
    )

    app = FastAPI(title=f"vLLM Simulator ({served_model})", version="1.0.0")

    @app.get("/health")
    @app.get("/healthz")
    async def health() -> dict[str, str]:
        if state.fault.inject_http_503:
            raise HTTPException(status_code=503, detail="Simulated Spot interruption draining")
        return {"status": "ok", "model": state.model_name}

    @app.get("/metrics")
    async def metrics() -> Response:
        return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)

    @app.post("/admin/fault")
    async def set_fault(cfg: FaultInjectionConfig) -> FaultInjectionConfig:
        state.fault = cfg
        return state.fault

    @app.get("/v1/models")
    async def list_models() -> dict[str, object]:
        return {
            "object": "list",
            "data": [{"id": state.model_name, "object": "model", "owned_by": "vllm-simulator"}],
        }

    @app.post("/v1/chat/completions", response_model=None)
    async def chat_completions(payload: ChatCompletionRequest, request: Request) -> object:
        if state.fault.inject_http_503:
            raise HTTPException(
                status_code=503,
                detail="Simulated GPU Spot instance preemption in progress.",
            )

        ctx = extract_trace_context(request.headers)
        prompt_tokens = estimate_messages_prompt_tokens([m.content for m in payload.messages])
        reply_text = (
            state.fault.forced_response_text
            or f"High-throughput response from {payload.model}: PagedAttention and continuous "
            f"batching enabled for prompt ({prompt_tokens} tokens)."
        )
        words = reply_text.split(" ")
        max_tokens = min(payload.max_tokens or 64, len(words))
        tokens_to_emit = words[:max_tokens]
        completion_tokens = len(tokens_to_emit)

        ttft_seconds = (base_ttft_ms + state.fault.extra_ttft_ms) / 1000.0
        itl_seconds = max(0.001, state.fault.itl_ms / 1000.0)

        if not payload.stream:
            with _TRACER.start_as_current_span("vllm.generate", context=ctx) as span:
                VLLM_REQUESTS_RUNNING.labels(model_name=state.model_name).inc()
                VLLM_KV_CACHE_USAGE.labels(model_name=state.model_name).set(0.24)
                try:
                    await asyncio.sleep(ttft_seconds + itl_seconds * completion_tokens)
                finally:
                    VLLM_REQUESTS_RUNNING.labels(model_name=state.model_name).dec()
                    VLLM_KV_CACHE_USAGE.labels(model_name=state.model_name).set(0.05)

                VLLM_TTFT_SECONDS.labels(model_name=state.model_name).observe(ttft_seconds)
                VLLM_PROMPT_TOKENS.labels(model_name=state.model_name).inc(prompt_tokens)
                VLLM_GENERATION_TOKENS.labels(model_name=state.model_name).inc(completion_tokens)
                span.set_attributes(
                    {
                        "gen_ai.request.model": payload.model,
                        "gen_ai.usage.input_tokens": prompt_tokens,
                        "gen_ai.usage.output_tokens": completion_tokens,
                    }
                )
                return {
                    "id": f"chatcmpl-{uuid.uuid4().hex[:12]}",
                    "object": "chat.completion",
                    "created": int(time.time()),
                    "model": payload.model,
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": " ".join(tokens_to_emit)},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {
                        "prompt_tokens": prompt_tokens,
                        "completion_tokens": completion_tokens,
                        "total_tokens": prompt_tokens + completion_tokens,
                    },
                }

        async def _stream() -> AsyncIterator[bytes]:
            cmpl_id = f"chatcmpl-{uuid.uuid4().hex[:12]}"
            created = int(time.time())
            with _TRACER.start_as_current_span("vllm.stream_generate", context=ctx) as span:
                VLLM_REQUESTS_RUNNING.labels(model_name=state.model_name).inc()
                VLLM_KV_CACHE_USAGE.labels(model_name=state.model_name).set(0.32)
                try:
                    await asyncio.sleep(ttft_seconds)
                    VLLM_TTFT_SECONDS.labels(model_name=state.model_name).observe(ttft_seconds)
                    VLLM_PROMPT_TOKENS.labels(model_name=state.model_name).inc(prompt_tokens)

                    for i, token in enumerate(tokens_to_emit):
                        piece = token if i == 0 else f" {token}"
                        chunk = {
                            "id": cmpl_id,
                            "object": "chat.completion.chunk",
                            "created": created,
                            "model": payload.model,
                            "choices": [
                                {"index": 0, "delta": {"content": piece}, "finish_reason": None}
                            ],
                        }
                        yield f"data: {json.dumps(chunk)}\n\n".encode()
                        VLLM_ITL_SECONDS.labels(model_name=state.model_name).observe(itl_seconds)
                        VLLM_GENERATION_TOKENS.labels(model_name=state.model_name).inc()
                        await asyncio.sleep(itl_seconds)

                    final_chunk = {
                        "id": cmpl_id,
                        "object": "chat.completion.chunk",
                        "created": created,
                        "model": payload.model,
                        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                        "usage": {
                            "prompt_tokens": prompt_tokens,
                            "completion_tokens": completion_tokens,
                            "total_tokens": prompt_tokens + completion_tokens,
                        },
                    }
                    yield f"data: {json.dumps(final_chunk)}\n\n".encode()
                    yield b"data: [DONE]\n\n"
                    span.set_attributes(
                        {
                            "gen_ai.request.model": payload.model,
                            "gen_ai.usage.input_tokens": prompt_tokens,
                            "gen_ai.usage.output_tokens": completion_tokens,
                        }
                    )
                finally:
                    VLLM_REQUESTS_RUNNING.labels(model_name=state.model_name).dec()
                    VLLM_KV_CACHE_USAGE.labels(model_name=state.model_name).set(0.05)

        return StreamingResponse(_stream(), media_type="text/event-stream")

    return app


app = create_app()
