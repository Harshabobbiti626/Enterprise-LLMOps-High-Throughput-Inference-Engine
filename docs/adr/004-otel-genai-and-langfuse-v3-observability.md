# ADR-004: OpenTelemetry GenAI Telemetry & Langfuse v3 Observability

- **Status:** Accepted
- **Date:** 2026-11-11

## Context
Traditional APM stacks track HTTP status codes and latency, but miss LLM-specific SLIs: Time to First Token (TTFT), Inter-Token Latency (ITL/TPOT), Tokens Per Second (TPS), KV-cache saturation, guardrail block rates, failover routing paths, and multi-tenant FinOps attribution (token cost vs. Spot GPU compute cost).

## Decision
1. **W3C `traceparent` + OTel GenAI Semantic Conventions:** Instrument the AI Gateway, NeMo Guardrails service, and vLLM (`--otlp-traces-endpoint`) with unified OTLP spans carrying `gen_ai.*` and custom FinOps attributes (`llm.ttft_ms`, `llm.tps`, `llm.cost_usd`, `llm.gpu_spot_savings_usd`, `llm.failover.triggered`).
2. **Buffered OTel Collector Fan-Out:** All services emit OTLP/HTTP to a cluster OpenTelemetry Collector (`batch` + `memory_limiter` processors) that also scrapes vLLM's `/metrics` endpoint.
3. **Dual Backend Split:**
   - **Prometheus + Grafana:** Sub-second infra & GPU metrics (`vllm:time_to_first_token_seconds`, `vllm:kv_cache_usage_perc`, `vllm:num_requests_waiting`, Gateway circuit breaker state).
   - **Langfuse v3 (`/api/public/otel`):** Self-hosted ClickHouse + PostgreSQL + Redis/Valkey + S3 deployment for high-throughput prompt/trace inspection, cost analytics, and evaluation datasets.

## Consequences
- Zero vendor lock-in: telemetry relies on OpenTelemetry standards rather than proprietary SDK coupling inside inference pods.
- Non-blocking telemetry guarantees OTLP collector slowness never degrades inference availability.

