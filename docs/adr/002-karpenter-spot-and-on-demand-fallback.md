# ADR-002: Karpenter v1 GPU Spot Provisioning with Bottlerocket & S3 Streaming

- **Status:** Accepted
- **Date:** 2026-11-11

## Context
Self-hosting 8B–70B models on AWS On-Demand GPU instances (`g5.xlarge`–`g5.12xlarge`) creates severe fixed infrastructure overhead. However, GPU Spot instances introduce two risks: (1) 2-minute EC2 interruption notices and (2) slow cold-start provisioning when downloading multi-gigabyte container images and model weights.

## Decision
1. **Karpenter v1 `NodePool` + `EC2NodeClass`:** Prioritize `karpenter.sh/capacity-type: ["spot", "on-demand"]` across diversified GPU families (`g5`, `g6`). Karpenter automatically falls back to On-Demand if regional Spot capacity is depleted.
2. **Bottlerocket OS (NVIDIA AMI):** Minimal, immutable container OS (`bottlerocket@latest`) with encrypted 100 GiB `gp3` EBS root/data volumes (`blockDeviceMappings`) to accelerate node boot and avoid `InvalidBlockDeviceMapping` failures.
3. **SQS Interruption Handling + Graceful Drain:** Terraform provisions an EventBridge $\rightarrow$ SQS interruption queue consumed natively by Karpenter, paired with pod `terminationGracePeriodSeconds: 120` so active SSE streams complete before pod eviction.
4. **`runai_streamer` over S3 VPC Gateway Endpoint:** Store Safetensors weights in regional S3 accessed via an S3 VPC Gateway Endpoint and streamed straight to GPU VRAM via `--load-format runai_streamer`.

## Consequences
### Pros
- Achieves 60–75% compute discount vs. On-Demand while maintaining availability via automatic On-Demand fallback.
- Avoids NAT Gateway data-processing charges for multi-GB model downloads.
- Slashes cold-start weight loading from minutes to tens of seconds by bypassing disk-then-RAM double copies.

### Cons & Mitigations
- *Con:* Spot interruptions during peak load still trigger temporary capacity dips.
- *Mitigation:* AI Gateway circuit breaker detects `503`/timeout signals and fails over in-flight/new requests to secondary warm vLLM deployments or managed APIs.

