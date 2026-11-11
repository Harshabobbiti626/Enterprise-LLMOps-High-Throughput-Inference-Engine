"""Core NeMo Guardrails orchestration and incremental SSE streaming window validator."""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any, Protocol

from services.guardrails.detectors import redact_pii, scan_input_security, scan_output_security
from services.shared.schemas import (
    ChatMessage,
    GuardrailFinding,
    GuardrailInputRequest,
    GuardrailOutputRequest,
    GuardrailVerdict,
)


class RailBackend(Protocol):
    """Strategy interface allowing native NeMo Guardrails or deterministic hybrid execution."""

    name: str

    async def evaluate_input(self, messages: list[ChatMessage]) -> list[GuardrailFinding]: ...

    async def evaluate_output(self, text: str) -> list[GuardrailFinding]: ...


class HybridPolicyBackend:
    """Fast cascaded deterministic + heuristic security rail engine."""

    name = "hybrid-policy"

    async def evaluate_input(self, messages: list[ChatMessage]) -> list[GuardrailFinding]:
        findings: list[GuardrailFinding] = []
        for msg in messages:
            if msg.role in {"user", "tool"}:
                findings.extend(scan_input_security(msg.content))
        return findings

    async def evaluate_output(self, text: str) -> list[GuardrailFinding]:
        return scan_output_security(text)


class NemoRailBackend:
    """Production NVIDIA NeMo Guardrails (LLMRails) backend backed by Colang configs."""

    name = "nemo-guardrails"

    def __init__(self, config_dir: str | Path) -> None:
        from nemoguardrails import LLMRails, RailsConfig

        self._config = RailsConfig.from_path(str(config_dir))
        self._rails: Any = LLMRails(self._config)
        self._fallback = HybridPolicyBackend()

    async def evaluate_input(self, messages: list[ChatMessage]) -> list[GuardrailFinding]:
        findings = await self._fallback.evaluate_input(messages)
        if findings:
            return findings

        payload = [{"role": m.role, "content": m.content} for m in messages]
        result = await self._rails.generate_async(
            messages=payload,
            options={"rails": ["input"]},
        )
        content = str(result.get("content", "")) if isinstance(result, dict) else str(result)
        if "blocked by enterprise security guardrails" in content.lower():
            findings.append(
                GuardrailFinding(
                    category="prompt_injection",
                    rule_id="NEMO-COLANG-INPUT",
                    severity="high",
                    detail="NeMo Guardrails Colang input flow triggered refusal.",
                    action="block",
                )
            )
        return findings

    async def evaluate_output(self, text: str) -> list[GuardrailFinding]:
        return await self._fallback.evaluate_output(text)


class GuardrailEngine:
    """Executes input sanitization/blocking and incremental streaming output validation."""

    def __init__(self, backend: RailBackend | None = None) -> None:
        self._backend = backend or self._build_default_backend()

    @staticmethod
    def _build_default_backend() -> RailBackend:
        backend_mode = os.getenv("GUARDRAILS_BACKEND", "hybrid").strip().lower()
        config_dir = os.getenv("GUARDRAILS_CONFIG_DIR", "services/guardrails/config")
        if backend_mode == "nemo":
            try:
                return NemoRailBackend(config_dir)
            except ImportError:
                return HybridPolicyBackend()
        return HybridPolicyBackend()

    async def check_input(self, req: GuardrailInputRequest) -> GuardrailVerdict:
        """Evaluate input messages, redact PII if configured, and block malicious prompts."""
        started = time.perf_counter()
        findings = await self._backend.evaluate_input(req.messages)
        sanitized_messages: list[ChatMessage] = []

        for msg in req.messages:
            if req.redact_pii:
                clean_content, pii_findings = redact_pii(msg.content)
                findings.extend(pii_findings)
                sanitized_messages.append(
                    ChatMessage(role=msg.role, content=clean_content, name=msg.name)
                )
            else:
                sanitized_messages.append(msg)

        blocking = [f for f in findings if f.action == "block"]
        latency_ms = (time.perf_counter() - started) * 1000.0
        return GuardrailVerdict(
            allowed=len(blocking) == 0,
            blocked_reason=blocking[0].detail if blocking else None,
            findings=findings,
            sanitized_messages=sanitized_messages,
            latency_ms=round(latency_ms, 3),
            backend=self._backend.name,
        )

    async def check_output(self, req: GuardrailOutputRequest) -> GuardrailVerdict:
        """Evaluate generated output chunks for secret leakage and PII."""
        started = time.perf_counter()
        findings = await self._backend.evaluate_output(req.text)
        sanitized_text = req.text

        if req.redact_pii:
            sanitized_text, pii_findings = redact_pii(req.text)
            findings.extend(pii_findings)

        blocking = [f for f in findings if f.action == "block"]
        latency_ms = (time.perf_counter() - started) * 1000.0
        return GuardrailVerdict(
            allowed=len(blocking) == 0,
            blocked_reason=blocking[0].detail if blocking else None,
            findings=findings,
            sanitized_text=sanitized_text,
            latency_ms=round(latency_ms, 3),
            backend=self._backend.name,
        )


class StreamingWindowValidator:
    """Sliding-window validator preserving TTFT while catching cross-chunk output leaks."""

    def __init__(
        self,
        engine: GuardrailEngine,
        *,
        window_chars: int = 512,
        overlap_chars: int = 96,
        redact_pii: bool = True,
    ) -> None:
        self._engine = engine
        self._window_chars = max(64, window_chars)
        self._overlap_chars = min(max(16, overlap_chars), self._window_chars // 2)
        self._redact_pii = redact_pii
        self._buffer = ""
        self._processed_chars = 0

    async def push_delta(self, delta: str, *, is_final: bool = False) -> GuardrailVerdict | None:
        """Append delta text and evaluate once window fills or stream finishes."""
        self._buffer += delta
        should_scan = is_final or (len(self._buffer) - self._processed_chars >= self._window_chars)
        if not should_scan or not self._buffer:
            return None

        scan_slice = self._buffer[max(0, self._processed_chars - self._overlap_chars) :]
        verdict = await self._engine.check_output(
            GuardrailOutputRequest(
                text=scan_slice,
                is_final=is_final,
                redact_pii=self._redact_pii,
            )
        )
        self._processed_chars = len(self._buffer)
        if len(self._buffer) > self._window_chars * 2:
            keep = self._overlap_chars
            self._buffer = self._buffer[-keep:]
            self._processed_chars = len(self._buffer)
        return verdict
