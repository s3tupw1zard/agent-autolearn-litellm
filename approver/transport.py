"""Minimal, origin-bound HTTP client for the approver.

Only the operations the approver needs are implemented: JSON GET/PUT/POST and
a bounded binary GET.  Each request uses a fresh connection, redirects are not
followed, ``Content-Encoding`` must be identity, and only idempotent GETs are
retried.  Logs contain the method, path without query, status and duration; no
headers, bodies, credentials or response payloads are logged.
"""

from __future__ import annotations

import http.client
import json
import logging
import re
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urlencode, urlsplit

from .config import SecretRef
from .errors import (
    AuthError,
    ConflictError,
    HttpError,
    NotFoundError,
    ProtocolError,
)

_RETRYABLE_STATUS = frozenset({408, 429, 500, 502, 503, 504})
_ERROR_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_PATH_TOKEN_RE = re.compile(r"^[A-Za-z0-9._~!$&'()*+,;=:@%/-]+$")


def _retry_after_seconds(value: str | None) -> float | None:
    if not value:
        return None
    token = value.strip()
    try:
        seconds = float(token)
    except ValueError:
        try:
            when = parsedate_to_datetime(token)
        except (TypeError, ValueError, OverflowError):
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        seconds = (when - datetime.now(timezone.utc)).total_seconds()
    if seconds < 0:
        return 0.0
    return min(seconds, 30.0)


class HttpClient:
    """A small client bound to one LiteLLM origin and one credential reference."""

    def __init__(
        self,
        base_url: str,
        key_ref: SecretRef,
        *,
        timeout: float = 10.0,
        max_retries: int = 2,
        backoff_base: float = 0.5,
        sleep: Any = time.sleep,
        monotonic: Any = time.monotonic,
        json_limit: int = 4 * 1024 * 1024,
        binary_limit: int = 16 * 1024 * 1024,
        logger: logging.Logger | None = None,
    ) -> None:
        parts = urlsplit(base_url)
        if parts.scheme not in {"http", "https"} or not parts.hostname:
            raise ProtocolError("invalid LiteLLM origin")
        self._scheme = parts.scheme
        self._host = parts.hostname
        self._port = parts.port
        self._key_ref = key_ref
        self._timeout = timeout
        self._max_retries = max(0, max_retries)
        self._backoff_base = max(0.0, backoff_base)
        self._sleep = sleep
        self._monotonic = monotonic
        self._json_limit = json_limit
        self._binary_limit = binary_limit
        self._logger = logger or logging.getLogger("approver.http")

    # ------------------------------------------------------------------ paths
    def _target(self, path: str, query: dict[str, Any] | None) -> str:
        if not isinstance(path, str) or not path.startswith("/"):
            raise ProtocolError("request path must be absolute")
        if any(ch in path for ch in "\r\n\t #?\\"):
            raise ProtocolError("request path contains a forbidden character")
        if "//" in path:
            raise ProtocolError("request path contains an empty segment")
        if any(segment in {".", ".."} for segment in path.split("/")):
            raise ProtocolError("request path contains a traversal segment")
        if not _PATH_TOKEN_RE.fullmatch(path):
            raise ProtocolError("request path contains an unsafe character")
        index = 0
        while index < len(path):
            if path[index] == "%":
                if index + 2 >= len(path) or not all(
                    ch in "0123456789abcdefABCDEF" for ch in path[index + 1 : index + 3]
                ):
                    raise ProtocolError("request path contains an invalid escape")
                index += 3
            else:
                index += 1
        if query:
            filtered = [(str(k), str(v)) for k, v in query.items() if v is not None]
            if filtered:
                path = f"{path}?{urlencode(filtered, doseq=True)}"
        return path

    def _connection(self) -> http.client.HTTPConnection:
        if self._scheme == "https":
            return http.client.HTTPSConnection(
                self._host, self._port, timeout=self._timeout
            )
        return http.client.HTTPConnection(self._host, self._port, timeout=self._timeout)

    def _delay(self, attempt: int, retry_after: float | None) -> float:
        if retry_after is not None:
            return retry_after
        return min(self._backoff_base * (2 ** attempt), 8.0)

    def _log(self, method: str, path: str, status: int, started: float) -> None:
        clean = path.split("?", 1)[0]
        if len(clean) > 160:
            clean = clean[:157] + "..."
        elapsed_ms = (self._monotonic() - started) * 1000.0
        self._logger.debug(
            "http method=%s path=%s status=%s duration_ms=%.1f",
            method,
            clean,
            status,
            elapsed_ms,
        )

    def _error_type(self, raw: bytes) -> str | None:
        try:
            data = json.loads(raw[:65536].decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None
        if not isinstance(data, dict):
            return None
        error = data.get("error")
        candidates: list[Any] = []
        if isinstance(error, dict):
            candidates.extend([error.get("type"), error.get("code")])
        candidates.extend([data.get("error_type"), data.get("code")])
        for candidate in candidates:
            if isinstance(candidate, str) and _ERROR_TOKEN_RE.fullmatch(candidate):
                return candidate
        return None

    def _raise_for_status(
        self,
        status: int,
        headers: dict[str, str],
        raw: bytes,
    ) -> None:
        retry_after = _retry_after_seconds(headers.get("retry-after"))
        error_type = self._error_type(raw)
        if status in {301, 302, 303, 307, 308}:
            raise HttpError(status, "unexpected redirect", error_type=error_type)
        if status == 409:
            raise ConflictError()
        if status == 404:
            raise NotFoundError()
        if status in {401, 403}:
            raise AuthError(status)
        if status == 413:
            raise HttpError(413, "archive or request too large", error_type=error_type)
        if status == 422:
            raise HttpError(
                422, "invalid archive or request", error_type=error_type
            )
        if status == 429:
            raise HttpError(
                429,
                "rate limited",
                retry_after=retry_after,
                error_type=error_type,
            )
        if status == 503:
            raise HttpError(
                503,
                "service unavailable",
                retry_after=retry_after,
                error_type=error_type,
            )
        raise HttpError(status, "request failed", error_type=error_type)

    def _perform(
        self,
        method: str,
        path: str,
        *,
        body: bytes | None,
        query: dict[str, Any] | None,
        idempotent: bool,
        read_limit: int,
        content_type: str | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        target = self._target(path, query)
        key = self._key_ref.resolve()
        if key is None:
            raise HttpError(0, "credential is not available")
        headers = {
            "Authorization": f"Bearer {key}",
            "Accept": "application/json",
            "Accept-Encoding": "identity",
            "Connection": "close",
            "User-Agent": "autolearn-approver/0.1",
        }
        if body is not None:
            headers["Content-Type"] = content_type or "application/json"
            headers["Content-Length"] = str(len(body))

        attempt = 0
        while True:
            started = self._monotonic()
            connection: http.client.HTTPConnection | None = None
            try:
                connection = self._connection()
                connection.request(method, target, body=body, headers=headers)
                response = connection.getresponse()
                status = response.status
                response_headers = {
                    name.lower(): value for name, value in response.getheaders()
                }
                encoding = response_headers.get("content-encoding", "").strip().lower()
                if encoding and encoding != "identity":
                    raise ProtocolError("unexpected content encoding")
                declared = response_headers.get("content-length")
                if declared is not None:
                    try:
                        declared_size = int(declared)
                    except ValueError as exc:
                        raise ProtocolError("invalid response length") from exc
                    if declared_size < 0:
                        raise ProtocolError("invalid response length")
                    if 200 <= status < 300 and declared_size > read_limit:
                        raise ProtocolError("response exceeds the configured limit")
                raw = response.read(read_limit + 1)
                if len(raw) > read_limit:
                    if 200 <= status < 300:
                        raise ProtocolError("response exceeds the configured limit")
                    raw = raw[:65536]
                self._log(method, target, status, started)
            except ProtocolError:
                raise
            except (TimeoutError, OSError, http.client.HTTPException) as exc:
                if idempotent and attempt < self._max_retries:
                    self._sleep(self._delay(attempt, None))
                    attempt += 1
                    continue
                raise HttpError(0, f"transport error: {type(exc).__name__}") from None
            finally:
                if connection is not None:
                    connection.close()

            if (
                status in _RETRYABLE_STATUS
                and idempotent
                and attempt < self._max_retries
            ):
                retry_after = _retry_after_seconds(response_headers.get("retry-after"))
                self._sleep(self._delay(attempt, retry_after))
                attempt += 1
                continue
            return status, response_headers, raw

    # ------------------------------------------------------------------ public
    def request_json(
        self,
        method: str,
        path: str,
        *,
        query: dict[str, Any] | None = None,
        body: Any | None = None,
        idempotent: bool | None = None,
    ) -> Any:
        method = method.upper()
        if method not in {"GET", "PUT", "POST"}:
            raise ProtocolError("unsupported HTTP method")
        if method == "GET" and body is not None:
            raise ProtocolError("GET requests must not have a body")
        payload = None
        if body is not None:
            payload = json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode(
                "utf-8"
            )
        if idempotent is None:
            idempotent = method == "GET"
        status, headers, raw = self._perform(
            method,
            path,
            body=payload,
            query=query,
            idempotent=idempotent,
            read_limit=self._json_limit,
        )
        if not 200 <= status < 300:
            self._raise_for_status(status, headers, raw)
        if not raw:
            return None
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ProtocolError("response is not valid JSON") from exc

    def download(
        self,
        path: str,
        *,
        query: dict[str, Any] | None = None,
        max_bytes: int = 10 * 1024 * 1024 + 1,
    ) -> tuple[bytes, str | None]:
        status, headers, raw = self._perform(
            "GET",
            path,
            body=None,
            query=query,
            idempotent=True,
            read_limit=max_bytes,
        )
        if not 200 <= status < 300:
            self._raise_for_status(status, headers, raw)
        if len(raw) > max_bytes:
            raise ProtocolError("download exceeds the configured limit")
        return raw, headers.get("etag")

    def close(self) -> None:
        """No persistent connection is retained."""
