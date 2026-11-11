# Runbook: GPU Spot Interruption & Scale-From-Zero Cold Starts

## 1. Symptoms
- Gateway logs show increased `llm.failover.triggered=true` events or `503 Service Unavailable` from `kserve-*-primary`.
- Prometheus alert `KarpenterSpotInterruptionStorm` or `VllmColdStartSlow` fires.
- Requests for `batch-analytics` tenant queue beyond 30 seconds.

## 2. Diagnosis Checklist
1. **Inspect Karpenter Node & Interruption Events:**
   ```bash
   kubectl get nodeclaims -o wide
   kubectl logs -n karpenter -l app.kubernetes.io/name=karpenter --tail=100 | grep -iE "interrupt|spot|fallback"
   ```
2. **Check KServe Pod Readiness & Model Streaming Progress:**
   ```bash
   kubectl get pods -n llm-inference -w
   kubectl logs -n llm-inference -l serving.kserve.io/inferenceservice=llama-3-8b -c kserve-container --tail=100
   ```
3. **Verify S3 VPC Endpoint Connectivity (prevents slow NAT traversal):**
   ```bash
   aws ec2 describe-vpc-endpoints --filters Name=service-name,Values=com.amazonaws.us-east-1.s3
   ```

## 3. Remediation
- **If Spot capacity is exhausted in current AZs/instance types:** Verify `nodepool-gpu-spot.yaml` includes both `spot` and `on-demand` in `karpenter.sh/capacity-type` and spans multiple families (`g5.xlarge`, `g5.2xlarge`, `g6.xlarge`, `g6.2xlarge`).
- **If cold start exceeds 120s:** Confirm `--load-format=runai_streamer` is active in `ClusterServingRuntime` and model weights are stored uncompressed as `.safetensors` in the same-region S3 bucket.
- **If strict-SLA tenants observe timeouts during scale-up:** Confirm tenant `failover_mode` is set to `sla_fast_failover` in `config/gateway-routes.yaml` and `sla_first_token_timeout_seconds` matches downstream capacity.

