"""Optional supplementary review advisor.

An advisor may only add findings.  It can never approve, remove a finding, or
replace the deterministic review.  The feature is off by default and has no
built-in network implementation; an operator must inject one explicitly.
"""

from __future__ import annotations

from typing import Protocol, Sequence

from .config import Settings
from .errors import ConfigError
from .findings import Finding
from .manifest import SkillDocument


class Advisor(Protocol):
    """A supplementary reviewer that returns additional findings."""

    def review(self, document: SkillDocument, digest: str) -> Sequence[Finding]:
        ...


class NullAdvisor:
    """The default advisor: no opinion, no network calls."""

    def review(self, document: SkillDocument, digest: str) -> Sequence[Finding]:
        return ()


def build_advisor(settings: Settings, advisor: Advisor | None = None) -> Advisor:
    """Return an explicitly supplied advisor or the safe no-op default.

    Enabling ``APPROVER_LLM_ENABLED`` without supplying an implementation is a
    configuration error rather than a silently disabled feature.
    """

    if advisor is not None:
        return advisor
    if settings.llm_enabled:
        raise ConfigError(
            "APPROVER_LLM_ENABLED is set but no supplementary advisor is configured"
        )
    return NullAdvisor()
