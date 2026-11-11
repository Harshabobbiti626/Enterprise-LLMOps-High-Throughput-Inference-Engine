# ADR-003: Streaming NeMo Guardrails & Cascaded Prompt Injection Defense

- **Status:** Accepted
- **Date:** 2026-11-11

## Context
Enterprise LLM gateways must block OWASP LLM01 prompt injections, jailbreaks, and PII exfiltration without ruining Time to First Token (TTFT) or buffering full SSE responses before delivering the first token to users.

## Decision
Implement a two-stage guardrail pipeline in `services/guardrails/`:
1. **Cascaded Input Rails (Pre-Inference):**
   - Stage 1 (< 3 ms): Deterministic regex & structural sanitization (email/SSN/API-key/JWT PII detection, obfuscated base64/hex payload inspection, role-delimiter injection signatures).
   - Stage 2 (~15–55 ms): NVIDIA NeMo Guardrails (`LLMRails` + Colang policies / guard classifier) when `GUARDRAILS_BACKEND=nemo`, or hybrid classifier evaluation.
   - Blocked prompts short-circuit immediately with RFC 7807 `400 Bad Request` before any vLLM GPU compute or token cost is incurred.
2. **Incremental Sliding-Window Output Rails (During SSE Streaming):**
   - Output tokens stream to the client immediately after prefill while a `StreamingWindowValidator` evaluates rolling windows (default 128 tokens with 24-token overlap) so cross-chunk leaks are detected and terminated cleanly without sacrificing TTFT.

## Consequences
- Preserves sub-50 ms guardrail latency overhead on benign requests.
- Eliminates wasted GPU prefill compute on adversarial inputs.
- Ensures PII is scrubbed before prompts/outputs enter OpenTelemetry spans or Langfuse traces.

