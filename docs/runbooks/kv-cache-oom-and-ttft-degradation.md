# Runbook: KV-Cache Saturation, OOM & TTFT Degradation

## 1. Symptoms
- `vllm:kv_cache_usage_perc` sustains `> 0.90` for > 5 minutes.
- `vllm:time_to_first_token_seconds` p95 exceeds SLA (`> 350ms` for 8B, `> 800ms` for 70B).
- `vllm:num_requests_waiting` climbs without horizontal pod scale-out.

## 2. Root Causes & Immediate Actions
1. **Prompt Flood / Unbounded Contexts:** Check Grafana panel *Prompt Token Distribution*. Enforce tighter `max_output_tokens` and `context_window` limits in `config/gateway-routes.yaml`.
2. **KEDA Scale-Out Stalled:** Verify KEDA `ScaledObject` status:
   ```bash
   kubectl describe scaledobject vllm-llama3-8b-scaler -n llm-inference
   ```
   Check if `maxReplicas` or Karpenter `NodePool` GPU `limits.nvidia.com/gpu` quota has been reached.
3. **Prefix Cache Misses:** Ensure clients send consistent system prompt prefixes and `--enable-prefix-caching` is enabled in `servingruntime-vllm.yaml`.
4. **VRAM Preemptions:** Lower `--gpu-memory-utilization` slightly (e.g., `0.90` -> `0.85`) if CUDA graph capture or LoRA buffers cause sporadic OOMs on specific GPU SKUs, or increase `tensor-parallel-size`.

