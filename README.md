# Enterprise LLMOps & High-Throughput Inference Engine

Production-grade Generative AI serving, security, dynamic GPU Spot autoscaling, and FinOps observability platform combining **vLLM**, **KServe**, **Karpenter v1**, **KEDA**, **NVIDIA NeMo Guardrails**, **OpenTelemetry**, and **Langfuse v3**.

---

## Architecture Overview

```mermaid
flowchart TD
    Client["Client / OpenAI SDK"] -->|POST /v1/chat/completions| Ingress["AWS ALB / Envoy Gateway"]
    Ingress --> Gateway["AI Gateway (FastAPI: Virtual Keys, Budgets, Circuit Breaker)"]

    Gateway -->|1. Input Rail + PII Redaction| Guard["NeMo Guardrails Service"]
    Guard -->|Prompt Injection: HTTP 400| Gateway
    Guard -->|2. Sanitized Prompt| Router{"SLA & Failover Router"}

    Router -->|Primary Spot Pool| KEDA["KEDA HTTP Interceptor / InferencePool"]
    KEDA -->|0->1 Activation & Queue Scale| KServe["KServe InferenceService (vLLM + runai_streamer)"]
    KServe -->|Stream Weights via VPC Endpoint| S3[("S3 Model Registry")]
    Router -->|503 / Cold-Start SLA Failover| Fallback["Warm Secondary vLLM / External API"]

    KServe -->|Scheduled On| Karpenter["Karpenter v1 NodePool (Bottlerocket GPU Spot + On-Demand Fallback)"]
    SQS["SQS Spot Interruption Queue"] -->|2-min Notice -> Graceful Drain| Karpenter

    Gateway -.->|OTLP + Cost Metadata| OTel["OpenTelemetry Collector"]
    Guard -.->|OTLP Safety Spans| OTel
    KServe -.->|"OTLP + /metrics (TTFT, ITL, KV Cache)"| OTel

    OTel -->|OTLP HTTP /api/public/otel| Langfuse["Langfuse v3 (ClickHouse + Postgres + Redis + S3)"]
    OTel -->|Prometheus Metrics| Grafana["Prometheus + Grafana Dashboards"]
```

---

## Key Architectural Guarantees

1. **High-Throughput Model Serving (`vLLM` + `KServe` + `runai_streamer`):**
   - KServe **Standard Mode** avoids Knative sidecar overhead on streaming SSE payloads ([`ADR-001`](docs/adr/001-kserve-standard-vs-knative.md)).
   - `ClusterServingRuntime` configures `--enable-prefix-caching`, PagedAttention KV-cache tuning, `/dev/shm` memory mounts, and `--load-format=runai_streamer` to stream Safetensors weights straight from S3 over an S3 VPC Gateway Endpoint.
2. **Dynamic GPU Spot Provisioning & Real Scale-to-Zero (`Karpenter v1` + `KEDA`):**
   - Karpenter v1 `NodePool` prioritizes GPU **Spot** (`g5`/`g6`) with automatic **On-Demand fallback** on Bottlerocket NVIDIA AMIs ([`ADR-002`](docs/adr/002-karpenter-spot-and-on-demand-fallback.md)).
   - KEDA `HTTPScaledObject` catches `0 -> 1` requests (solving the Prometheus-scraping-at-zero deadlock), while KEDA Prometheus `ScaledObject` scales `1 -> N` on `vllm:num_requests_waiting` and `vllm:kv_cache_usage_perc`.
3. **Security & Resilient Failover (`AI Gateway` + `NeMo Guardrails`):**
   - Cascaded deterministic + NeMo Colang input rails block prompt injections/jailbreaks before consuming GPU prefill compute and scrub PII before telemetry persistence ([`ADR-003`](docs/adr/003-streaming-nemo-guardrails-architecture.md)).
   - Sliding-window output validation catches cross-chunk secret leaks mid-stream without harming TTFT.
   - Circuit-breaker + First-Token SLA failover protects strict-SLA tenants during Spot preemptions or cold starts.
4. **End-to-End Observability & FinOps (`OpenTelemetry` + `Langfuse v3` + `Grafana`):**
   - W3C `traceparent` spans flow end-to-end from Gateway $\rightarrow$ Guardrails $\rightarrow$ vLLM into Langfuse v3 (`ClickHouse` + `Postgres` + `Redis` + `S3`) and Prometheus/Grafana ([`ADR-004`](docs/adr/004-otel-genai-and-langfuse-v3-observability.md)).
   - Atomic Redis Lua ledgers track per-tenant RPM, TPM, monthly USD caps, and Spot vs. On-Demand GPU savings.

---

## Quick Start in 3 Commands (Local Simulation & Verification)

### Option A: Python Dev & Live Verification Suite (No Docker/GPU Required)
```bash
uv sync --extra dev
uv run pytest --cov-fail-under=85
uv run python benchmarks/redteam/run_eval.py
uv run python scripts/smoke_local.py --launch
```
On Windows PowerShell, you can run all lint, type, coverage, and red-team gates via:
```powershell
powershell -ExecutionPolicy Bypass -File scripts/verify.ps1
```

### Option B: Full Multi-Container Stack (Gateway + Guardrails + vLLM Simulators + OTel + Prometheus + Grafana)
```bash
cp .env.example .env
docker compose up --build -d
# Optional: include self-hosted Langfuse v3 (ClickHouse + Postgres + Redis)
docker compose --profile langfuse up --build -d
```

Test an authenticated streaming completion:
```bash
curl -N http://localhost:8080/v1/chat/completions \
  -H "Authorization: Bearer vk-platform-eng-dev-001" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "llama-3.1-8b-instruct",
    "stream": true,
    "messages": [{"role": "user", "content": "Explain PagedAttention in 2 sentences."}]
  }'
```

Inspect FinOps usage & Grafana:
- **Gateway Swagger / Health:** `http://localhost:8080/docs`, `http://localhost:8080/healthz`
- **Grafana Dashboard:** `http://localhost:3001` (pre-provisioned *Enterprise LLMOps* dashboard)
- **Prometheus:** `http://localhost:9090`
- **Langfuse v3 (with `--profile langfuse`):** `http://localhost:3000`

---

## Production EKS Deployment

1. **Provision AWS VPC, S3 VPC Endpoint, EKS, Pod Identity & Karpenter/KEDA/KServe:**
   ```bash
   cd infra/terraform
   cp terraform.tfvars.example terraform.tfvars
   terraform init && terraform apply
   ```
2. **Apply Karpenter GPU Spot NodePools, KServe InferenceServices & Network Policies:**
   ```bash
   kubectl apply -f infra/kserve/namespace.yaml
   kubectl apply -f infra/karpenter/
   kubectl apply -f infra/kserve/
   kubectl apply -f infra/helm/k8s-app-deployments.yaml
   kubectl apply -f observability/prometheus/servicemonitors.yaml
   ```
   Then port-forward `ai-gateway` and verify live traffic:
   ```bash
   kubectl port-forward svc/ai-gateway -n llm-inference 8080:80
   python scripts/smoke_local.py --gateway-url http://localhost:8080 --gateway-only
   ```
3. **Deploy Observability (OTel Collector + Langfuse v3):**
   ```bash
   helm upgrade --install otel-collector open-telemetry/opentelemetry-collector \
     -n llm-observability -f infra/helm/otel-collector-values.yaml
   helm upgrade --install langfuse oci://ghcr.io/langfuse/langfuse-k8s/langfuse \
     -n llm-observability -f infra/helm/langfuse-v3-values.yaml
   ```

---

## Environment Variables Inventory

| Variable | Example | Description |
| :--- | :--- | :--- |
| `ENVIRONMENT` | `production` | Deployment environment tag attached to OTel resources |
| `BUDGET_STORE_BACKEND` | `redis` | `redis` (atomic Lua multi-pod ledger) or `memory` (local tests) |
| `REDIS_URL` | `redis://redis:6379/0` | Redis connection string for FinOps RPM/TPM/USD budgets |
| `GUARDRAILS_URL` | `http://nemo-guardrails:8081` | NeMo Guardrails microservice endpoint |
| `GUARDRAILS_BACKEND` | `nemo` | `nemo` (`nemoguardrails.LLMRails`) or `hybrid` (zero-GPU deterministic) |
| `PRIMARY_VLLM_URL` | `http://llama-3-8b-predictor:8000/v1` | Primary KServe vLLM OpenAI base URL |
| `SECONDARY_VLLM_URL` | `http://mistral-7b-predictor:8000/v1` | Warm secondary KServe vLLM base URL |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | `http://otel-collector:4318` | OTel Collector OTLP/HTTP ingestion endpoint |
| `LANGFUSE_OTEL_AUTH_HEADER` | `Basic <base64_keys>` | Base64 `public:secret` header used by OTel Collector for Langfuse |

---

## Troubleshooting Playbook (Top 5 Issues)

| Symptom | Root Cause | Resolution |
| :--- | :--- | :--- |
| **Scale-from-zero requests return `504 Gateway Timeout`** | Cold GPU Spot node + model download exceeds ingress timeout | Verify `HTTPScaledObject` `timeouts.request: 300s`, `--load-format=runai_streamer`, and `sla_fast_failover` for latency-critical tenants ([Runbook](docs/runbooks/gpu-spot-interruption-and-cold-start.md)). |
| **`InvalidBlockDeviceMapping` on Karpenter Bottlerocket GPU nodes** | Insufficient EBS volume size for NVIDIA Bottlerocket layers | Ensure `/dev/xvda` and `/dev/xvdb` in `ec2nodeclass-gpu-bottlerocket.yaml` meet minimum sizing (`>= 20Gi` / `150Gi`). |
| **Frequent `VllmKvCacheSaturation` alerts (`> 90%`)** | Large prompt bursts or missing prefix cache reuse | Enable `--enable-prefix-caching`, lower `max_num_seqs` or tighten `max_output_tokens`, and inspect KEDA scale-out limits ([Runbook](docs/runbooks/kv-cache-oom-and-ttft-degradation.md)). |
| **Benign prompts rejected with HTTP `400`** | Overly aggressive custom rail or embedded injection string | Inspect `findings[].rule_id` in the RFC 7807 response body and adjust Colang/rail profiles. |
| **Missing traces in Langfuse UI** | Incorrect `LANGFUSE_OTEL_AUTH_HEADER` or ClickHouse operator mismatch | Check `otel-collector` exporter logs and confirm Langfuse v3 ClickHouse meets `>= 24.3`. |

