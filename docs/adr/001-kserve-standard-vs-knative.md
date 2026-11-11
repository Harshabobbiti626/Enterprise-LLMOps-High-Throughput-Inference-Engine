# ADR-001: KServe Standard Mode + KEDA HTTP Add-On vs. Knative Serving

- **Status:** Accepted
- **Date:** 2026-11-11
- **Decision Makers:** Platform Architecture & ML Infrastructure

## Context
KServe supports two primary Kubernetes deployment topologies for `InferenceService`:
1. **Knative Mode:** Built-in `queue-proxy` sidecar, Knative Activator for scale-from-zero request buffering, and Istio/Knative ingress routing.
2. **Standard Mode (formerly `RawDeployment`):** Direct Kubernetes `Deployment`, `Service`, and HPA/KEDA integration without Knative CRDs or mandatory sidecars.

Large Language Model serving via vLLM already manages internal continuous batching queues (`max_num_seqs`) and requires multi-GB shared memory (`/dev/shm`), long startup probes for tensor loading, and zero-copy SSE streaming.

## Decision
We adopt **KServe Standard Mode (`serving.kserve.io/deploymentMode: Standard`)** paired with:
- **KEDA HTTP Add-On (`HTTPScaledObject`)** for `0 -> 1` request interception and scale-from-zero buffering.
- **KEDA Prometheus `ScaledObject`** targeting `vllm:num_requests_waiting` and `vllm:kv_cache_usage_perc` for `1 -> N` queue-depth and memory-aware horizontal scaling.
- **Gateway API Inference Extension (`InferencePool`)** for KV-cache and queue-aware endpoint picking across warm replicas.

## Consequences
### Pros
- Eliminates Knative `queue-proxy` double-buffering on high-throughput SSE token streams.
- Avoids Istio/Knative CRD operational weight while preserving clean scale-to-zero semantics.
- Unlocks native Kubernetes `Deployment` controls (`preStop` Spot drain hooks, `/dev/shm` sizing, GPU topology).

### Cons & Mitigations
- *Con:* Standard KEDA Prometheus triggers alone cannot wake a `0`-replica Deployment because `/metrics` is unreachable when no pods exist.
- *Mitigation:* `HTTPScaledObject` provides the HTTP interceptor for `0 -> 1` activation, and the AI Gateway enforces first-token SLA failover to a warm backup endpoint if a strict-SLA tenant hits a cold-starting pool.

## Alternatives Considered
- **Knative Mode:** Simpler out-of-the-box activator, but harder to tune SSE streaming buffers and mixes KPA concurrency metrics poorly with vLLM continuous batching.
- **Static `minReplicas: 1` everywhere:** Eliminates cold starts, but wastes ~$700–$4,000/month per idle GPU model in non-24/7 or multi-model environments.

