import http from "k6/http";
import { check, sleep } from "k6";
import { Trend, Rate } from "k6/metrics";

const ttftTrend = new Trend("llm_gateway_ttft_ms", true);
const failoverRate = new Rate("llm_gateway_failover_rate");
const blockedRate = new Rate("llm_gateway_guardrail_block_rate");

export const options = {
  scenarios: {
    steady_inference_load: {
      executor: "ramping-vus",
      startVUs: 2,
      stages: [
        { duration: "20s", target: 10 },
        { duration: "40s", target: 25 },
        { duration: "20s", target: 0 },
      ],
    },
  },
  thresholds: {
    http_req_failed: ["rate<0.02"],
    llm_gateway_ttft_ms: ["p(95)<500"],
  },
};

const GATEWAY_URL = __ENV.GATEWAY_URL || "http://localhost:8080";
const API_KEY = __ENV.VIRTUAL_API_KEY || "vk-platform-eng-dev-001";

export default function () {
  const payload = JSON.stringify({
    model: "llama-3.1-8b-instruct",
    max_tokens: 64,
    stream: false,
    messages: [
      { role: "system", content: "You are a concise cloud infrastructure assistant." },
      { role: "user", content: "Explain why Karpenter uses Spot with On-Demand fallback." },
    ],
  });

  const res = http.post(`${GATEWAY_URL}/v1/chat/completions`, payload, {
    headers: {
      "Content-Type": "application/json",
      Authorization: `Bearer ${API_KEY}`,
    },
    timeout: "30s",
  });

  check(res, {
    "status is 200": (r) => r.status === 200,
    "has trace header": (r) => Boolean(r.headers["X-Trace-Id"]),
  });

  const ttftHeader = Number(res.headers["X-Ttft-Ms"] || res.timings.waiting);
  if (!Number.isNaN(ttftHeader)) {
    ttftTrend.add(ttftHeader);
  }
  failoverRate.add(res.headers["X-Failover-Triggered"] === "true");
  blockedRate.add(res.status === 400);

  sleep(0.2);
}

