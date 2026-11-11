# Enterprise LLMOps & High-Throughput Inference Engine

[![CI](https://github.com/Harshabobbiti626/Enterprise-LLMOps-High-Throughput-Inference-Engine/actions/workflows/ci.yml/badge.svg)](https://github.com/Harshabobbiti626/Enterprise-LLMOps-High-Throughput-Inference-Engine/actions/workflows/ci.yml)
[![Python 3.11–3.13](https://img.shields.io/badge/python-3.11%20%7C%203.12%20%7C%203.13-blue.svg)](pyproject.toml)
[![Strict Mypy](https://img.shields.io/badge/types-mypy%20strict-success.svg)](pyproject.toml)
[![Ruff](https://img.shields.io/badge/lint-ruff-261230.svg)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

> **Production-grade Generative AI serving, runtime security, dynamic GPU Spot autoscaling, and FinOps observability platform** built with **vLLM**, **KServe**, **Karpenter v1**, **KEDA**, **NVIDIA NeMo Guardrails**, **OpenTelemetry**, and **Langfuse v3**.

Generative AI infrastructure and token cost governance are top bottlenecks for modern platform teams. This repository delivers both the **complete cloud-native control plane & Kubernetes/Terraform infrastructure** and a **runnable local/CI simulation stack with a live interactive FinOps dashboard**—verifiable end-to-end without requiring a live GPU cluster on your laptop.

---

## Architecture Overview

```mermaid
flowchart TD
    Client["Client / OpenAI SDK"] -->|HTTPS POST /v1/chat/completions| Ingress["AWS ALB / Gateway API (InferencePool EPP)"]
    Ingress --> Gateway["AI Gateway (FastAPI • Virtual Keys • Redis Lua Quotas • Circuit Breaker)"]

    Gateway -->|1. Cascaded Input Rail + PII Scrubbing| Guard["NeMo Guardrails Service (Colang + Injection Shield)"]
    Guard -->|Prompt Injection / Jailbreak: RFC 7807 HTTP 400| Gateway
    Guard -->|2. Sanitized Prompt| Router{"First-Token SLA & Failover Router"}

    Router -->|Primary Spot Pool| KEDA["KEDA HTTP Interceptor (0->1) + Prometheus Scaler (1->N)"]
    KEDA -->|Queue & KV-Cache Aware Scale| KServe["KServe InferenceService (vLLM • PagedAttention • Prefix Caching)"]
    KServe -->|runai_streamer via S3 VPC Gateway Endpoint| S3[("S3 Model Weights Registry")]
    Router -->|503 Preemption / Cold-Start SLA Timeout| Fallback["Warm Secondary vLLM / Managed API Fallback"]

    KServe -->|Scheduled With GPU Taints| Karpenter["Karpenter v1 NodePool (Bottlerocket NVIDIA • Spot + On-Demand Fallback)"]
    SQS["AWS EventBridge + SQS Interruption Queue"] -->|2-min Notice -> Graceful Pod Drain| Karpenter

    Gateway -.->|W3C traceparent + GenAI Cost Spans| OTel["OpenTelemetry Collector"]
    Guard -.->|Safety Findings & Latency Spans| OTel
    KServe -.->|"OTLP Traces + /metrics (TTFT, ITL, KV Cache)"| OTel

    OTel -->|OTLP HTTP /api/public/otel| Langfuse["Langfuse v3 (Web + Worker + ClickHouse + Postgres + Redis + S3)"]
    OTel -->|Prometheus Metrics| Grafana["Prometheus + Grafana Dashboards & SLO Alerts"]
```

---

## Real-World Production Failure Modes Solved

Most reference architectures glue vLLM, KServe, Karpenter, and Langfuse together without addressing four operational failure modes. This codebase explicitly engineers around each one:

| Production Failure Mode | Root Cause | Engineered Solution in This Repo |
| :--- | :--- | :--- |
| **Scale-to-Zero Prometheus Deadlock** | KEDA Prometheus scalers polling `vllm:num_requests_waiting` cannot wake `0 -> 1` pods because no pod exposes `/metrics` at zero replicas. | KServe **Standard Mode** paired with **KEDA `HTTPScaledObject`** buffers `0 -> 1` requests ([`keda-httpscaledobject-llama3.yaml`](infra/kserve/keda-httpscaledobject-llama3.yaml)), while Gateway **first-token SLA failover** shields latency-critical tenants during GPU cold starts ([`ADR-001`](docs/adr/001-kserve-standard-vs-knative.md)). |
| **Multi-GB Spot Cold-Start Bottleneck** | Serial `aws s3 cp` or Hugging Face Hub downloads across NAT gateways turn Spot replacements into multi-minute outages. | Same-region **S3 VPC Gateway Endpoint** + vLLM **`--load-format=runai_streamer`** streams `.safetensors` straight into VRAM on **Bottlerocket NVIDIA** nodes ([`servingruntime-vllm.yaml`](infra/kserve/servingruntime-vllm.yaml), [`ADR-002`](docs/adr/002-karpenter-spot-and-on-demand-fallback.md)). |
| **Guardrails Ruining Streaming TTFT** | Running full LLM-as-a-judge output rails buffers the entire completion before sending the first SSE token. | Cascaded deterministic + NeMo Colang input rails block OWASP LLM01 injections before prefill compute, and **`StreamingWindowValidator`** scans rolling token windows mid-stream ([`engine.py`](services/guardrails/engine.py), [`ADR-003`](docs/adr/003-streaming-nemo-guardrails-architecture.md)). |
| **Direct GPU Bypass & Quota Exhaustion** | Internal cluster workloads bypassing the AI Gateway skip virtual keys, USD budgets, and prompt-injection checks. | Kubernetes **`NetworkPolicy`** restricts vLLM port `8000` and Guardrails port `8081` strictly to `ai-gateway`, `keda`, and `llm-observability` ([`security-and-rbac.yaml`](infra/kserve/security-and-rbac.yaml)), while **Redis Lua scripts** enforce atomic RPM/TPM/USD reservations ([`budget.py`](services/gateway/budget.py)). |
| **High-Throughput OTel & Langfuse Scaling** | Legacy Postgres-only Langfuse setups choke under trace spikes; synchronous SDK calls slow inference handlers. | Non-blocking OTLP batch export with **W3C `traceparent`** across Gateway → Guardrails → vLLM into buffered OTel Collector + **Langfuse v3** (ClickHouse + Worker + Redis + S3) ([`ADR-004`](docs/adr/004-otel-genai-and-langfuse-v3-observability.md)). |

---

## Request Lifecycle & Failover Flow

```mermaid
sequenceDiagram
    autonumber
    participant C as Client
    participant GW as AI Gateway
    participant R as Redis Lua Ledger
    participant GR as NeMo Guardrails
    participant P as Primary vLLM (Spot)
    participant S as Secondary vLLM (Warm)

    C->>GW: POST /v1/chat/completions (Bearer vk-..., stream=true)
    GW->>R: Atomic check & reserve (RPM, TPM, Monthly USD)
    GW->>GR: POST /v1/guardrails/input (W3C traceparent)
    alt Prompt Injection / Jailbreak Detected
        GR-->>GW: allowed=false (PI-001 / JB-001)
        GW->>R: Reconcile reserved tokens/cost to 0
        GW-->>C: HTTP 400 application/problem+json (0 GPU tokens billed)
    else Clean / PII-Redacted Prompt
        GR-->>GW: allowed=true + sanitized messages
        GW->>P: Stream request (SLA first-token deadline)
        alt Primary 503 Spot Preemption or Cold-Start SLA Breach
            GW->>S: Transparent failover before first SSE byte sent
            S-->>GW: SSE token stream + usage
            GW-->>C: SSE stream (X-Failover-Triggered: true)
        else Primary Healthy
            P-->>GW: SSE token stream + usage
            GW-->>C: SSE stream (X-Target-Served: kserve-llama3-primary)
        end
        GW->>R: Reconcile actual tokens, USD cost & Spot savings
    end
```

---

## Interactive Live Dashboard & Observability UIs

The AI Gateway ships with a built-in, auto-refreshing **Live LLMOps & FinOps Control Dashboard** (`GET /dashboard` backed by `GET /v1/observability/summary`), giving instant visual telemetry even without Docker or Grafana:

- **Real-Time KPI Strip:** Total requests, average TTFT (ms), average TPS, Guardrail blocks, Failover events, Total USD spend, and Spot GPU compute savings.
- **Fleet Health & Circuit Breakers:** Live `/healthz`, circuit breaker state (`CLOSED` / `OPEN` / `HALF_OPEN`), KV-cache %, and generated token counters per upstream target.
- **Tenant FinOps Quotas:** Live RPM, TPM, monthly USD spend, and remaining budget per virtual API key.
- **Interactive Playground & Chaos Controls:** Trigger **Stream Completion (SSE)**, **Test Prompt Injection**, or **Simulate Spot 503** directly from the browser and watch the TTFT sparkline and OTel audit trace feed update in real time.

| Component / UI | Local Python Mode | Docker Compose Mode | Key Endpoints & Purpose |
| :--- | :--- | :--- | :--- |
| **Live LLMOps Dashboard** | `http://127.0.0.1:8090/dashboard` | `http://localhost:8080/dashboard` | Live KPIs, TTFT sparkline, fleet breakers, FinOps quotas, SSE & chaos playground |
| **AI Gateway API & Docs** | `http://127.0.0.1:8090/docs` | `http://localhost:8080/docs` | OpenAI `/v1/chat/completions`, `/v1/models`, `/v1/finops/usage/{id}`, `/healthz`, `/metrics` |
| **NeMo Guardrails Service** | `http://127.0.0.1:8091/docs` | `http://localhost:8081/docs` | `/v1/guardrails/input`, `/v1/guardrails/output`, `/metrics` |
| **Primary vLLM Simulator** | `http://127.0.0.1:8001/docs` | `http://localhost:8001/docs` | `vllm:*` metrics, `/admin/fault` chaos injection (`Llama-3.1-8B`) |
| **Secondary vLLM Simulator** | `http://127.0.0.1:8002/docs` | `http://localhost:8002/docs` | Warm failover target (`Mistral-7B`) & `/metrics` |
| **Grafana** | — | `http://localhost:3001` | Pre-provisioned [LLMOps Inference Dashboard](observability/grafana/dashboards/llmops-inference-dashboard.json) |
| **Prometheus** | — | `http://localhost:9090` | Scrape targets (`/targets`) & [SLO Alert Rules](observability/prometheus/alerts.yaml) (`/alerts`) |
| **Langfuse v3** *(`--profile langfuse`)* | — | `http://localhost:3000` | OTLP trace explorer, token/cost analytics, prompt audit trails |

---

## Quick Start

### Option A: Instant Local Dashboard & Live Smoke Verification (Windows / No Docker Required)

```powershell
uv sync --extra dev

# 1. Start all 4 services, run live smoke tests, and print dashboard URLs:
powershell -ExecutionPolicy Bypass -File scripts/start_local_dashboard.ps1

# 2. Or run the automated ephemeral live smoke test (starts, tests, and shuts down cleanly):
.venv\Scripts\python.exe scripts/smoke_local.py --launch

# 3. Run full quality, strict typing, coverage (>=85%), and OWASP LLM01 red-team gates:
powershell -ExecutionPolicy Bypass -File scripts/verify.ps1
```

### Option B: Full Containerized Stack (Docker Compose + OTel + Prometheus + Grafana + Langfuse v3)

```bash
cp .env.example .env
docker compose up --build -d

# Optional: include self-hosted Langfuse v3 (ClickHouse + Postgres + MinIO + Worker)
docker compose --profile langfuse up --build -d

# Verify live endpoints & run k6 streaming load test:
python scripts/smoke_local.py --gateway-url http://localhost:8080
k6 run benchmarks/k6/streaming-load-test.js
```

### Option C: Production AWS EKS Deployment (Terraform + Karpenter v1 + KServe + KEDA)

```bash
# 1. Provision VPC (with S3 Gateway Endpoint), EKS, Pod Identity, S3 Model Bucket, Karpenter, KEDA & KServe
cd infra/terraform
cp terraform.tfvars.example terraform.tfvars
terraform init && terraform apply

# 2. Apply Karpenter Bottlerocket GPU Spot NodePools, KServe ServingRuntime/InferenceServices & NetworkPolicies
kubectl apply -f infra/kserve/namespace.yaml
kubectl apply -f infra/karpenter/
kubectl apply -f infra/kserve/
kubectl apply -f infra/helm/k8s-app-deployments.yaml
kubectl apply -f observability/prometheus/servicemonitors.yaml

# 3. Deploy OTel Collector & Langfuse v3
helm upgrade --install otel-collector open-telemetry/opentelemetry-collector \
  -n llm-observability -f infra/helm/otel-collector-values.yaml
helm upgrade --install langfuse oci://ghcr.io/langfuse/langfuse-k8s/langfuse \
  -n llm-observability -f infra/helm/langfuse-v3-values.yaml

# 4. Port-forward Gateway & verify live traffic
kubectl port-forward svc/ai-gateway -n llm-inference 8080:80
python scripts/smoke_local.py --gateway-url http://localhost:8080 --gateway-only
```

---

## Verified Quality & Security Gates

All gates below were executed locally against the current codebase before push (and mirror [`.github/workflows/ci.yml`](.github/workflows/ci.yml)):

| Check | Scope | Observed Result |
| :--- | :--- | :--- |
| `ruff format --check` & `ruff check` | `services`, `tests`, `benchmarks`, `scripts` (`30` files) | **Passed** (`0` lint or formatting issues) |
| `mypy services` (`strict = true`) | `19` source modules | **Passed** (`Success: no issues found`) |
| `pytest --cov-fail-under=85` | Unit, Redis Lua fake, RFC 7807, ASGI & live TCP `uvicorn` SSE failover (`19` tests) | **19 passed** (`93.91%` statement coverage across `services`) |
| `benchmarks/redteam/run_eval.py` | OWASP LLM01 adversarial + benign PII corpus (`10` cases) | **1.00 catch rate**, `0` false positives (`p50: 0.087ms`, `p95: 0.137ms`) |
| `scripts/smoke_local.py --launch` | Live 4-service process startup, auth, injection block, SSE stream, Spot `503` failover, `/metrics` | **Passed** (`11/11` live checks in `5.75s`) |
| `terraform fmt -check` & `terraform validate` | `infra/terraform/` (`1.9.8`) | **Passed** (`Success! The configuration is valid.`) |
| `kubeconform -strict -ignore-missing-schemas` | `25` Kubernetes resources across `13` manifests (`v0.6.7`, K8s `1.31.0`) | **Passed** (`0` invalid, `0` errors) |

---

## Repository Map

```text
├── config/gateway-routes.yaml                 # Model aliases, failover chains, Spot/token pricing & tenant virtual keys
├── services/
│   ├── gateway/                               # FastAPI AI Gateway, circuit breaker, Redis Lua budgets, SSE proxy, /dashboard
│   ├── guardrails/                            # NeMo Guardrails Colang flows, injection/PII detectors & streaming window check
│   ├── simulator/                             # OpenAI-compatible vLLM mock emitting vllm:* metrics, OTLP & /admin/fault chaos
│   └── shared/                                # Pydantic v2 schemas, RFC 7807 errors, Spot FinOps cost engine, OTel propagation
├── infra/
│   ├── terraform/                             # AWS VPC + S3 Endpoint, EKS, Pod Identity, S3 Model Registry, Karpenter, KEDA, KServe
│   ├── karpenter/                             # Karpenter v1 Bottlerocket EC2NodeClass, Spot/On-Demand NodePool, GPU time-slicing
│   ├── kserve/                                # ServingRuntime (runai_streamer), InferenceServices, KEDA scalers, InferencePool, RBAC
│   └── helm/                                  # Langfuse v3 Helm values, OTel Collector values, App Deployments, HPA & PDBs
├── observability/
│   ├── otel-collector-config.yaml             # OTLP & Prometheus scrape -> Langfuse OTLP HTTP + Prometheus exporter
│   ├── prometheus/                            # Prometheus config, SLO alert rules & ServiceMonitor/PodMonitor CRDs
│   └── grafana/                               # Provisioned datasources & Enterprise LLMOps Grafana JSON dashboard
├── benchmarks/
│   ├── k6/streaming-load-test.js              # Concurrent k6 SSE latency & failover SLA test
│   └── redteam/                               # OWASP LLM01 prompt-injection & jailbreak evaluation suite
├── docs/
│   ├── adr/                                   # 4 Architecture Decision Records (KServe, Karpenter Spot, Guardrails, Langfuse v3)
│   ├── runbooks/                              # GPU Spot interruption/cold-start & KV-cache/TTFT degradation playbooks
│   └── api-contracts.md                       # OpenAI, FinOps headers & RFC 7807 error contracts
├── scripts/
│   ├── start_local_dashboard.ps1              # 1-command local Windows launcher for all 4 services + live /dashboard
│   ├── smoke_local.py                         # Automated live runtime check (--launch, Compose, or EKS --gateway-only)
│   └── verify.ps1                             # Complete local CI verification runner
└── tests/                                     # 19 unit, contract, manifest, ASGI & live TCP streaming tests
```

---

## Environment Variables Inventory

| Variable | Example | Description |
| :--- | :--- | :--- |
| `ENVIRONMENT` | `production` | Deployment tag; disables `/v1/observability/fault` chaos proxy in `production` |
| `BUDGET_STORE_BACKEND` | `redis` | `redis` (atomic Lua multi-pod ledger) or `memory` (sliding-window local store) |
| `REDIS_URL` | `redis://redis:6379/0` | Redis endpoint for per-tenant RPM/TPM/monthly USD budgets |
| `GUARDRAILS_URL` | `http://nemo-guardrails:8081` | NeMo Guardrails microservice URL |
| `GUARDRAILS_BACKEND` | `nemo` | `nemo` (`nemoguardrails.LLMRails`) or `hybrid` (zero-GPU deterministic cascade) |
| `PRIMARY_VLLM_URL` | `http://llama-3-8b-predictor:8000/v1` | Primary KServe vLLM OpenAI-compatible base URL |
| `SECONDARY_VLLM_URL` | `http://mistral-7b-predictor:8000/v1` | Warm secondary KServe vLLM base URL |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | `http://otel-collector:4318` | OpenTelemetry Collector OTLP/HTTP trace endpoint |
| `LANGFUSE_OTEL_AUTH_HEADER` | `Basic <base64_keys>` | Base64 `public:secret` header used by OTel Collector for Langfuse v3 |

---

## Troubleshooting Playbook (Top 5 Issues)

| Symptom | Root Cause | Resolution |
| :--- | :--- | :--- |
| **Scale-from-zero requests return `504 Gateway Timeout`** | Cold GPU Spot node + weight streaming exceeds ingress timeout | Confirm `HTTPScaledObject` `timeouts.request: 300s`, `--load-format=runai_streamer`, and `sla_fast_failover` for latency-sensitive tenants ([Runbook](docs/runbooks/gpu-spot-interruption-and-cold-start.md)). |
| **`InvalidBlockDeviceMapping` on Karpenter Bottlerocket GPU nodes** | Undersized EBS volumes for NVIDIA Bottlerocket layers | Keep `/dev/xvda` (`>= 20Gi`) and `/dev/xvdb` (`150Gi` `gp3`) in [`ec2nodeclass-gpu-bottlerocket.yaml`](infra/karpenter/ec2nodeclass-gpu-bottlerocket.yaml). |
| **`VllmKvCacheSaturation` alerts (`> 90%`)** | Large prompt bursts or disabled prefix caching | Keep `--enable-prefix-caching` enabled, tighten `max_output_tokens`, and verify KEDA/Karpenter GPU quotas ([Runbook](docs/runbooks/kv-cache-oom-and-ttft-degradation.md)). |
| **Benign prompts blocked with HTTP `400`** | Strict heuristic or Colang rule match | Inspect `metadata.findings[].rule_id` in the RFC 7807 payload and tune rules in [`security.co`](services/guardrails/config/rails/security.co). |
| **Missing traces in Langfuse UI** | Invalid `LANGFUSE_OTEL_AUTH_HEADER` or ClickHouse version mismatch | Check `otel-collector` logs and ensure ClickHouse meets Langfuse v3 requirements (`>= 24.3`). |
