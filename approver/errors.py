"""Sanitized error types used by the approver.

Messages in this module never contain request bodies, credential values, or
matched content: callers log codes and types, not payloads.
"""

from __future__ import annotations


class ApproverError(Exception):
    """Base class for all expected approver failures."""

    code = "approver_error"


class ConfigError(ApproverError):
    """The approver configuration is missing, unsafe, or inconsistent."""

    code = "config_error"


class ProtocolError(ApproverError):
    """LiteLLM returned a response that violates the documented contract."""

    code = "protocol_error"


class ManifestError(ApproverError):
    """A SKILL.md frontmatter block or archive entry is not valid."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


class HttpError(ApproverError):
    """A sanitized HTTP failure.

    ``status`` is 0 for transport failures.  ``retry_after`` is only set for a
    server-provided retry delay and ``error_type`` is a bounded token taken
    from the response envelope, never a message or body.
    """

    code = "http_error"

    def __init__(
        self,
        status: int,
        message: str,
        *,
        retry_after: float | None = None,
        error_type: str | None = None,
    ) -> None:
        self.status = status
        self.retry_after = retry_after
        self.error_type = error_type
        super().__init__(message)


class ConflictError(HttpError):
    """The server rejected a mutation because the resource changed."""

    code = "conflict"

    def __init__(self, message: str = "resource changed; reload required") -> None:
        super().__init__(409, message)


class NotFoundError(HttpError):
    """The requested resource does not exist."""

    code = "not_found"

    def __init__(self, message: str = "resource not found") -> None:
        super().__init__(404, message)


class AuthError(HttpError):
    """Authentication or authorization failed."""

    code = "auth_error"

    def __init__(self, status: int, message: str = "authentication or authorization failed") -> None:
        super().__init__(status, message)
