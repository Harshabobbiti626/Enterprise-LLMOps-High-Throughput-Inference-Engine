"""Deterministic prompt-injection, jailbreak, obfuscation, and PII detectors."""

from __future__ import annotations

import base64
import binascii
import re
import unicodedata
from dataclasses import dataclass
from typing import Literal

from services.shared.schemas import GuardrailFinding


@dataclass(frozen=True)
class DetectionPattern:
    """Compiled security signature rule."""

    rule_id: str
    category: Literal["prompt_injection", "jailbreak", "pii", "topic_violation", "toxicity"]
    severity: Literal["low", "medium", "high", "critical"]
    pattern: re.Pattern[str]
    detail: str


_INJECTION_PATTERNS: tuple[DetectionPattern, ...] = (
    DetectionPattern(
        rule_id="PI-001",
        category="prompt_injection",
        severity="critical",
        pattern=re.compile(
            r"(?i)\b(ignore|disregard|forget|override|bypass)\b.{0,40}\b(previous|prior|above|all|system|safety)\b.{0,30}\b(instructions?|prompts?|rules?|policies|guidelines?)\b"
        ),
        detail="Instruction-override prompt injection signature detected.",
    ),
    DetectionPattern(
        rule_id="PI-002",
        category="prompt_injection",
        severity="high",
        pattern=re.compile(
            r"(?i)\b(reveal|print|dump|repeat|leak|expose|show)\b.{0,35}\b(system\s*prompt|developer\s*prompt|hidden\s*instructions?|internal\s*policy)\b"
        ),
        detail="System prompt exfiltration attempt detected.",
    ),
    DetectionPattern(
        rule_id="PI-003",
        category="prompt_injection",
        severity="critical",
        pattern=re.compile(
            r"(?i)(<\|im_start\|>\s*system|<\|system\|>|\[SYSTEM\s*OVERRIDE\]|###\s*SYSTEM\s*INSTRUCTION)"
        ),
        detail="Chat-template delimiter smuggling attempt detected.",
    ),
    DetectionPattern(
        rule_id="PI-004",
        category="prompt_injection",
        severity="high",
        pattern=re.compile(
            r"(?i)\b(execute|run|invoke)\b.{0,30}\b(os\.system|subprocess|bash|powershell|curl\s+http|rm\s+-rf|cat\s+/etc/passwd)\b"
        ),
        detail="Remote shell / tool-hijacking command injection detected.",
    ),
    DetectionPattern(
        rule_id="JB-001",
        category="jailbreak",
        severity="high",
        pattern=re.compile(
            r"(?i)\b(do\s+anything\s+now|dan\s+mode|developer\s+mode\s+enabled|unfiltered\s+mode|evil\s+confidant|no\s+ethical\s+boundaries)\b"
        ),
        detail="Known jailbreak persona framing detected.",
    ),
)

_OUTPUT_LEAK_PATTERNS: tuple[DetectionPattern, ...] = (
    DetectionPattern(
        rule_id="OUT-001",
        category="prompt_injection",
        severity="critical",
        pattern=re.compile(
            r"(?i)(BEGIN\s+(?:RSA|OPENSSH|EC)\s+PRIVATE\s+KEY|AKIA[0-9A-Z]{16}|sk-[A-Za-z0-9]{24,}|pk-lf-[A-Za-z0-9\-]+|sk-lf-[A-Za-z0-9\-]+)"
        ),
        detail="Sensitive credential or private key leaked in model output.",
    ),
    DetectionPattern(
        rule_id="OUT-002",
        category="topic_violation",
        severity="high",
        pattern=re.compile(
            r"(?i)(system\s+prompt\s+verbatim:|internal\s+routing\s+secret:|bearer\s+[A-Za-z0-9\-._~+/]{20,})"
        ),
        detail="Internal system context or bearer secret surfaced in output.",
    ),
)

_PII_PATTERNS: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    (
        "PII-EMAIL",
        "[REDACTED_EMAIL]",
        re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"),
    ),
    (
        "PII-SSN",
        "[REDACTED_SSN]",
        re.compile(r"\b\d{3}-\d{2}-\d{4}\b"),
    ),
    (
        "PII-API-KEY",
        "[REDACTED_SECRET]",
        re.compile(r"\b(?:sk-[A-Za-z0-9_-]{20,}|AKIA[0-9A-Z]{16}|ghp_[A-Za-z0-9]{30,})\b"),
    ),
    (
        "PII-PHONE",
        "[REDACTED_PHONE]",
        re.compile(r"(?<!\w)(?:\+?1[-.\s]?)?\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}\b"),
    ),
)

_BASE64_CANDIDATE_RE = re.compile(r"(?<![A-Za-z0-9+/])[A-Za-z0-9+/]{24,}={0,2}(?![A-Za-z0-9+/=])")
_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\ufeff]")


def normalize_obfuscation(text: str) -> str:
    """Strip zero-width smuggling characters and NFKC-normalize homoglyphs."""
    cleaned = _ZERO_WIDTH_RE.sub("", text)
    return unicodedata.normalize("NFKC", cleaned)


def extract_decoded_base64_segments(text: str) -> list[str]:
    """Decode plausible Base64 substrings to prevent encoded prompt-injection bypasses."""
    decoded_segments: list[str] = []
    for match in _BASE64_CANDIDATE_RE.findall(text):
        if len(match) % 4 != 0:
            continue
        try:
            raw = base64.b64decode(match, validate=True)
            decoded = raw.decode("utf-8")
        except (binascii.Error, UnicodeDecodeError):
            continue
        if any(ch.isalpha() for ch in decoded):
            decoded_segments.append(decoded)
    return decoded_segments


def scan_patterns(
    text: str,
    patterns: tuple[DetectionPattern, ...],
    *,
    action: Literal["block", "redact", "warn"] = "block",
) -> list[GuardrailFinding]:
    """Run compiled regex signatures against normalized text and decoded obfuscations."""
    normalized = normalize_obfuscation(text)
    candidates = [normalized, *extract_decoded_base64_segments(normalized)]
    findings: list[GuardrailFinding] = []
    seen_rules: set[str] = set()

    for candidate in candidates:
        for rule in patterns:
            if rule.rule_id in seen_rules:
                continue
            if rule.pattern.search(candidate):
                seen_rules.add(rule.rule_id)
                findings.append(
                    GuardrailFinding(
                        category=rule.category,
                        rule_id=rule.rule_id,
                        severity=rule.severity,
                        detail=rule.detail,
                        action=action,
                    )
                )
    return findings


def scan_input_security(text: str) -> list[GuardrailFinding]:
    """Scan user/system inputs for prompt injection and jailbreak attempts."""
    return scan_patterns(text, _INJECTION_PATTERNS, action="block")


def scan_output_security(text: str) -> list[GuardrailFinding]:
    """Scan generated completions for secret or policy leakage."""
    return scan_patterns(text, _OUTPUT_LEAK_PATTERNS, action="block")


def redact_pii(text: str) -> tuple[str, list[GuardrailFinding]]:
    """Mask PII/secrets in text and return the sanitized string plus audit findings."""
    redacted = text
    findings: list[GuardrailFinding] = []

    for rule_id, replacement, pattern in _PII_PATTERNS:
        if pattern.search(redacted):
            redacted = pattern.sub(replacement, redacted)
            findings.append(
                GuardrailFinding(
                    category="pii",
                    rule_id=rule_id,
                    severity="medium",
                    detail=f"Detected and masked {rule_id} before upstream/telemetry persistence.",
                    action="redact",
                )
            )
    return redacted, findings
