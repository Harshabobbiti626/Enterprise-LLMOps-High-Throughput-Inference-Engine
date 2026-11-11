# API Contracts & FinOps Telemetry Specification

## 1. Inference Endpoint (`POST /v1/chat/completions`)
OpenAI-compatible REST & Server-Sent Events (SSE) interface.

### Request Headers
| Header | Required | Description |
| :--- | :---: | :--- |
| `Authorization` | Yes | `Bearer <virtual_api_key>` mapped to a tenant policy in `config/gateway-routes.yaml` |
| `traceparent` | No | W3C Trace Context propagated end-to-end into Guardrails, vLLM, and Langfuse |
| `X-Request-Id` | No | Client correlation ID (auto-generated UUIDv4 if omitted) |

### Response Headers
| Header | Description |
| :--- | :--- |
| `X-Trace-Id` | OpenTelemetry 32-hex trace ID correlated with Langfuse |
| `X-Target-Served` | Upstream target ID that served the response (e.g. `kserve-llama3-primary`) |
| `X-Failover-Triggered` | `true` if circuit breaker or SLA timeout triggered fallback routing |
| `X-Estimated-Cost-USD` | Computed inference cost in USD |
| `X-Remaining-Budget-USD` | Remaining monthly tenant budget after request reconciliation |

### Error Envelope (RFC 7807 Problem Details)
All `4xx`/`5xx` errors return `application/problem+json`:
```json
{
  "type": "https://llmops.internal/errors/prompt-injection-blocked",
  "title": "Prompt Rejected by Security Guardrails",
  "status": 400,
  "detail": "Input rail detected instruction-override injection pattern.",
  "instance": "/v1/chat/completions",
  "trace_id": "4bf92f3577b34da6a3ce929d0e0e4736",
  "error_code": "GUARDRAIL_INPUT_BLOCKED",
  "findings": ["prompt_injection:ignore_previous_instructions"]
}
```

## 2. FinOps Usage Endpoint (`GET /v1/finops/usage/{tenant_id}`)
Returns current RPM, TPM, monthly USD spend, remaining budget, and Spot compute savings for the authenticated tenant.

