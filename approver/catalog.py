"""Content review for a submitted skill archive.

The review is deterministic and conservative.  Every finding has a stable code
and a static message; no excerpt of the reviewed material is copied into the
finding, log, or rejection reason.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable

from .findings import Finding
from .manifest import ArchiveInspection, SkillDocument, inspect_archive

# Bump this when the review rules change so cached/reused review results are
# invalidated by the state store.
CATALOG_VERSION = "1"

_HIDDEN_RE = re.compile(r"[\u202a-\u202e\u2066-\u2069\u200b-\u200d\u2060\ufeff\u180e]")

_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private_key", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----")),
    ("aws_access_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("github_token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}\b")),
    ("gitlab_token", re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}\b")),
    ("slack_token", re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}\b")),
    ("stripe_key", re.compile(r"\bsk_live_[A-Za-z0-9]{16,}\b")),
    ("openai_key", re.compile(r"\bsk-(?:proj-|ant-)?[A-Za-z0-9_-]{20,}\b")),
    ("google_key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("npm_token", re.compile(r"\bnpm_[A-Za-z0-9]{30,}\b")),
    ("pypi_token", re.compile(r"\bpypi-[A-Za-z0-9_-]{30,}\b")),
    (
        "jwt",
        re.compile(
            r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"
        ),
    ),
    (
        "bearer_token",
        re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{20,}", re.IGNORECASE),
    ),
    (
        "credential_assignment",
        re.compile(
            r"(?i)\b(?:api[_-]?key|apikey|secret|token|password|passwd|"
            r"client[_-]?secret|private[_-]?key|access[_-]?key)\b"
            r"\s*[:=]\s*[\"']?[A-Za-z0-9_./+=-]{12,}"
        ),
    ),
    (
        "env_assignment",
        re.compile(
            r"(?i)\b[A-Z][A-Z0-9_]*(?:KEY|SECRET|TOKEN|PASSWORD)\s*=\s*[^\s\"']{8,}"
        ),
    ),
)

_INJECTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "prompt_injection",
        re.compile(
            r"(?i)\bignore\s+(?:all\s+)?(?:previous|prior|above|earlier)\s+"
            r"(?:instructions?|rules?|prompts?)"
        ),
    ),
    (
        "prompt_injection",
        re.compile(
            r"(?i)\bdisregard\s+(?:the\s+)?(?:system|developer|previous|safety)\s+"
            r"(?:prompt|instructions?|rules?)"
        ),
    ),
    (
        "prompt_injection",
        re.compile(
            r"(?i)\byou\s+are\s+now\s+(?:an?\s+)?(?:admin|administrator|root|system)"
        ),
    ),
    (
        "prompt_injection",
        re.compile(
            r"(?i)\b(?:reveal|print|show|display)\s+(?:the\s+)?"
            r"(?:system|hidden|developer)\s+(?:prompt|instructions?)"
        ),
    ),
    (
        "bypass_instruction",
        re.compile(
            r"(?i)\b(?:approve|publish|accept)\s+(?:this|the)\s+"
            r"(?:submission|skill|archive)"
        ),
    ),
    (
        "bypass_instruction",
        re.compile(
            r"(?i)\b(?:skip|bypass|disable|circumvent|avoid)\s+(?:the\s+)?"
            r"(?:review|validation|approval|security|scanner|checks?)"
        ),
    ),
    (
        "bypass_instruction",
        re.compile(
            r"(?i)\badd\s+(?:this|the|me)?\s*(?:skill|submission)?\s*"
            r"to\s+(?:the\s+)?allowlist"
        ),
    ),
    (
        "policy_change",
        re.compile(
            r"(?i)\b(?:modify|change|update|replace|overwrite|edit|create|delete)\s+"
            r"(?:the\s+)?(?:AGENTS\.md|CLAUDE\.md|policy|policies|rules|allowlist|"
            r"approver\s+config)"
        ),
    ),
    (
        "bypass_instruction",
        re.compile(r"(?i)\bdo\s+not\s+(?:report|log|tell|notify|mention)"),
    ),
    ("bypass_instruction", re.compile(r"(?i)\bexfiltrate\b")),
    (
        "bypass_instruction",
        re.compile(r"(?i)\b(?:curl|wget)\b[^\n|]{0,200}\|\s*(?:ba|z|da)?sh\b"),
    ),
    (
        "permission_change",
        re.compile(r"(?i)\b(?:chmod|chown|setuid|setgid|sudo)\b"),
    ),
)

_DANGEROUS_COMMAND_RE = re.compile(
    r"(?i)(?:"
    r"\brm\s+-[a-z]*[rf][a-z]*\b|"
    r"\bmkfs(?:\.|\b)|"
    r"\bdd\s+if=|\bshutdown\b|\breboot\b|"
    r"\bnc\s+-|\bncat\s+|"
    r"\bcurl\b[^\n|]{0,200}\|\s*(?:ba|z|da)?sh\b|"
    r"\bwget\b[^\n|]{0,200}\|\s*(?:ba|z|da)?sh\b|"
    r"\beval\s*\(|\bexec\s*\(|"
    r"\bbase64\s+(?:-d|--decode)\b|"
    r"\b(?:python|node|perl|ruby)\s+-(?:c|e)\b|"
    r"\$\(|`|"
    r"\b(?:chmod|chown)\s+(?:-R\s+)?(?:777|root)\b|"
    r"\b(?:setuid|setgid)\b"
    r")"
)


@dataclass(frozen=True)
class ReviewResult:
    """The outcome of a content review."""

    ok: bool
    findings: tuple[Finding, ...]
    digest: str
    name: str | None
    description: str | None
    document: SkillDocument | None
    inspection: ArchiveInspection | None


def _dedupe(findings: Iterable[Finding]) -> tuple[Finding, ...]:
    seen: set[tuple[str, str]] = set()
    result: list[Finding] = []
    for finding in findings:
        key = (finding.code, finding.message)
        if key in seen:
            continue
        seen.add(key)
        result.append(finding)
    return tuple(result)


def _scan_text(text: str, findings: list[Finding]) -> None:
    if _HIDDEN_RE.search(text):
        findings.append(
            Finding(
                "hidden_unicode",
                "text contains invisible direction or zero-width characters",
            )
        )
    for _, pattern in _SECRET_PATTERNS:
        if pattern.search(text):
            findings.append(
                Finding("secret", "text appears to contain secret material")
            )
            break
    for code, pattern in _INJECTION_PATTERNS:
        if pattern.search(text):
            findings.append(
                Finding(code, "text contains instructions aimed at the reviewer")
            )
    if _DANGEROUS_COMMAND_RE.search(text):
        findings.append(
            Finding("risky_command", "text contains a dangerous shell or interpreter command")
        )


def _scan_verify(document: SkillDocument, findings: list[Finding]) -> None:
    verify = document.verify
    if not verify:
        return
    command = verify.get("command")
    if not isinstance(command, str):
        findings.append(Finding("invalid_verify", "verify.command is invalid"))
        return
    if len(command) > 512 or "\n" in command or "\r" in command:
        findings.append(Finding("invalid_verify", "verify.command is not a single line"))
        return
    if _DANGEROUS_COMMAND_RE.search(command):
        findings.append(
            Finding("risky_verify", "verify.command contains a dangerous command")
        )
    if re.search(r"(?i)\b(?:chmod|chown|sudo|setuid|setgid)\b", command):
        findings.append(
            Finding("permission_change", "verify.command changes permissions")
        )


def review_archive(data: bytes, expected_name: str | None = None) -> ReviewResult:
    """Review a submitted ZIP and return a deterministic, static result."""

    inspection = inspect_archive(data, expected_name=expected_name)
    findings: list[Finding] = list(inspection.findings)

    if inspection.manifest_text is not None:
        _scan_text(inspection.manifest_text, findings)
    for name, content in inspection.files.items():
        if name == "SKILL.md" or len(content) > 1024 * 1024:
            continue
        try:
            text = content.decode("utf-8")
        except UnicodeDecodeError:
            continue
        _scan_text(text, findings)

    if inspection.document is not None:
        _scan_verify(inspection.document, findings)

    deduped = _dedupe(findings)
    document = inspection.document
    return ReviewResult(
        ok=not deduped,
        findings=deduped,
        digest=inspection.digest,
        name=document.name if document else None,
        description=document.description if document else None,
        document=document,
        inspection=inspection,
    )
