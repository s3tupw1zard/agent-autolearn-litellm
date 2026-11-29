"""Synchronous, origin-bound HTTP transport for LiteLLM storage adapters."""

from __future__ import annotations

import http.client
import json
import logging
import os
import re
import ssl
import time
from collections.abc import Callable, Generator, Iterator, Mapping, Sequence
from contextlib import closing, contextmanager
from datetime import timezone
from email.utils import parsedate_to_datetime
from enum import StrEnum
from threading import RLock
from urllib.parse import quote, unquote_to_bytes, urlencode, urlsplit

from config import AutolearnConfig, ConfigError, ResolvedSecret, validate_litellm_origin


_LOG = logging.getLogger(__name__)
_DEFAULT_BASE = "/v1"
_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "POST", "PUT", "PATCH", "DELETE"})
_RETRY_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
_RESERVED_HEADERS = frozenset({
    "accept-encoding", "authorization", "connection", "content-length", "content-type", "host",
    "proxy-authorization", "proxy-connection", "te", "trailer", "transfer-encoding", "upgrade",
})
_CHUNK_SIZE = 64 * 1024
_MAX_PAGES = 100
_NO_BODY = object()
_INVALID_JSON = object()

Query = Mapping[str, object] | Sequence[tuple[str, object]]


class ErrorKind(StrEnum):
    HTTP = "http"
    REDIRECT = "redirect"
    TIMEOUT = "timeout"
    DEADLINE = "deadline"
    CONNECTION = "connection"
    TLS = "tls"
    PROTOCOL = "protocol"
    TRUNCATED = "truncated"
    RESPONSE_TOO_LARGE = "response_too_large"
    INVALID_JSON = "invalid_json"
    PAGINATION_LIMIT = "pagination_limit"


_ERROR_MESSAGES = {
    ErrorKind.HTTP: "HTTP error",
    ErrorKind.REDIRECT: "redirect is not allowed",
    ErrorKind.TIMEOUT: "request timed out",
    ErrorKind.DEADLINE: "request deadline exceeded",
    ErrorKind.CONNECTION: "connection unavailable",
    ErrorKind.TLS: "TLS failure",
    ErrorKind.PROTOCOL: "invalid HTTP response or pagination data",
    ErrorKind.TRUNCATED: "response ended before the declared body was complete",
    ErrorKind.RESPONSE_TOO_LARGE: "response exceeds the byte limit",
    ErrorKind.INVALID_JSON: "response was not valid JSON",
    ErrorKind.PAGINATION_LIMIT: "pagination did not finish within the page limit",
}


class LiteLLMError(Exception):
    """Sanitized failure; retryable describes eligibility, not remaining attempts."""

    def __init__(
        self, kind: ErrorKind, *, status: int | None = None, retryable: bool = False,
        phase: str | None = None, error_type: str | None = None,
        error_code: str | int | None = None, retry_after: float | None = None,
    ):
        self.kind = kind
        self.status = status
        self.retryable = retryable
        self.phase = phase
        self.error_type = error_type
        self.error_code = error_code
        self.retry_after = retry_after
        text = f"LiteLLM: {_ERROR_MESSAGES[kind]}"
        if status is not None:
            text += f" (status {status})"
        super().__init__(text)


def _target(path: str, query: Query | None, versioned: bool) -> tuple[str, str]:
    if not isinstance(path, str) or not path.startswith("/") or any(c in path for c in "?#"):
        raise ValueError("LiteLLM path must start with '/' and exclude query and fragment")
    if re.search(r"%(?![0-9a-fA-F]{2})", path):
        raise ValueError("LiteLLM path contains an invalid percent escape")
    try:
        decoded = unquote_to_bytes(path)
        if (decoded.startswith(b"//") or re.search(rb"[\x00-\x1f\x7f\\]", decoded)
                or {b".", b".."}.intersection(decoded.split(b"/"))):
            raise ValueError
        encoded = quote(path, safe="/%")
        params = urlencode(query or (), doseq=True, quote_via=quote)
    except (TypeError, ValueError, OverflowError):
        pass
    else:
        if versioned and encoded != _DEFAULT_BASE and not encoded.startswith(f"{_DEFAULT_BASE}/"):
            encoded = _DEFAULT_BASE + encoded
        # URL segments can be memory IDs or skill names. Never log supplied segments.
        log_path = f"{_DEFAULT_BASE}/…" if encoded.startswith(f"{_DEFAULT_BASE}/") else "/…"
        if encoded == _DEFAULT_BASE:
            log_path = _DEFAULT_BASE
        return (f"{encoded}?{params}" if params else encoded), log_path
    raise ValueError("LiteLLM path or query contains invalid data")


def _valid_header_value(value: str) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[\t -~]*", value) is not None


def _request_headers(headers: Mapping[str, str] | None, content_type: str | None) -> dict[str, str]:
    result = {"Accept-Encoding": "identity"}
    for name, value in (headers or {}).items():
        if (not isinstance(name, str) or not re.fullmatch(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+", name)
                or name.lower() in _RESERVED_HEADERS or not _valid_header_value(value)):
            raise ValueError("LiteLLM request contains a reserved or invalid header")
        result[name] = value
    if content_type is not None:
        result["Content-Type"] = content_type
    return result


def _reject_constant(_value: str) -> None:
    raise ValueError


def _decode_json(data: bytes):
    try:
        return json.loads(data, parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        return _INVALID_JSON


def _retry_after(value: str | None, clock: Callable[[], float]) -> float | None:
    if value is None:
        return None
    value = value.strip()
    if re.fullmatch(r"[0-9]+", value):
        return float(value)
    try:
        date = parsedate_to_datetime(value)
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        return max(0.0, date.timestamp() - clock())
    except (ValueError, OverflowError, OSError):
        return None


def _error_metadata(data: bytes, secret: ResolvedSecret) -> tuple[str | None, str | int | None]:
    result = _decode_json(data)
    fields = result.get("error") if isinstance(result, dict) else None
    if not isinstance(fields, dict):
        return None, None
    error_type = _safe_error_token(fields.get("type"), secret)
    code = fields.get("code")
    if type(code) is int and -(2**31) <= code < 2**31 and secret.reveal() not in str(code):
        return error_type, code
    return error_type, _safe_error_token(code, secret)


def _safe_error_token(value, secret: ResolvedSecret) -> str | None:
    if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,80}", value) and secret.reveal() not in value:
        return value
    return None


class _Response(http.client.HTTPResponse):
    def _read_and_discard_trailer(self) -> None:
        # http.client treats EOF here as success. Require the final blank line
        # so an interrupted chunked download cannot look complete.
        remaining = _CHUNK_SIZE
        while remaining > 0:
            line = self.fp.readline(remaining + 1)
            remaining -= len(line)
            if remaining < 0:
                break
            if not line or not line.endswith(b"\r\n"):
                raise http.client.IncompleteRead(b"")
            if line == b"\r\n":
                return
        raise LiteLLMError(ErrorKind.RESPONSE_TOO_LARGE)


class LiteLLMTransport:
    """One keep-alive connection; attempts and active streams are serialized."""

    def __init__(
        self, config: AutolearnConfig, *, key_role: str = "storage",
        json_limit: int = 4 * 1024 * 1024,
        stream_limit: int = 16 * 1024 * 1024,
        sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        environ: Mapping[str, str] | None = None,
    ):
        if key_role not in ("storage", "model"):
            raise ValueError("LiteLLM credential role must be 'storage' or 'model'")
        settings = config.litellm
        origin = validate_litellm_origin(settings.base_url)
        if origin is None:
            raise ConfigError("litellm.base_url: missing proxy origin")
        key_ref = settings.storage_key_ref if key_role == "storage" else settings.model_key_ref
        if key_ref is None:
            raise ConfigError(f"litellm.{key_role}_key_ref: missing {key_role} credential reference")
        for limit in (json_limit, stream_limit):
            if type(limit) is not int or limit < 1:
                raise ValueError("LiteLLM response limits must be positive byte counts")
        self._origin = urlsplit(origin)
        self._key_ref = key_ref
        self._key_role = key_role
        self._key_label = f"litellm.{key_role}_key_ref"
        self._environ = os.environ if environ is None else environ
        self._connect_timeout = settings.connect_timeout_seconds
        self._read_timeout = settings.read_timeout_seconds
        self._deadline = settings.deadline_seconds
        self._max_retries = settings.max_retries
        self._backoff_initial = settings.backoff_initial_seconds
        self._backoff_max = settings.backoff_max_seconds
        self._json_limit = json_limit
        self._stream_limit = stream_limit
        self._sleep = sleep
        self._clock = clock
        self._monotonic = monotonic
        self._lock = RLock()
        self._active = False
        self._connection: http.client.HTTPConnection | None = None

    def __enter__(self) -> LiteLLMTransport:
        return self

    def __exit__(self, *_exc):
        self.close()

    def close(self) -> None:
        """Release the socket. Later requests may open a new connection."""
        with self._exclusive():
            self._disconnect()

    @contextmanager
    def _exclusive(self):
        with self._lock:
            if self._active:
                raise RuntimeError("Exit the active LiteLLM stream before using this client again")
            self._active = True
            try:
                yield
            finally:
                self._active = False

    def request_json(
        self, method: str, path: str, *, query: Query | None = None, body=_NO_BODY,
        headers: Mapping[str, str] | None = None, idempotent: bool | None = None, versioned: bool = True,
    ):
        """Send optional JSON and decode a bounded JSON response."""
        payload = None
        content_type = None
        if body is not _NO_BODY:
            try:
                payload = json.dumps(body, allow_nan=False).encode("utf-8")
            except (TypeError, ValueError, RecursionError, OverflowError):
                pass
            if payload is None:
                raise ValueError("LiteLLM request body is not JSON serializable")
            content_type = "application/json"
        chunks = self._request(
            method, path, query, _request_headers(headers, content_type), payload,
            idempotent=idempotent, versioned=versioned, streaming=False,
        )
        return self._json_result(method, chunks)

    def upload(
        self, method: str, path: str, *, body: bytes, content_type: str,
        query: Query | None = None, headers: Mapping[str, str] | None = None, versioned: bool = True,
    ):
        """Send a prepared binary or multipart body once and decode the JSON reply."""
        if not isinstance(method, str) or method.upper() not in {"POST", "PUT", "PATCH"}:
            raise ValueError("LiteLLM upload requires POST, PUT or PATCH")
        if not isinstance(body, bytes) or not _valid_header_value(content_type) or not content_type.strip():
            raise ValueError("LiteLLM upload requires bytes and a valid content type")
        chunks = self._request(
            method, path, query, _request_headers(headers, content_type), body,
            idempotent=False, versioned=versioned, streaming=False,
        )
        return self._json_result(method, chunks)

    @contextmanager
    def stream(
        self, path: str, *, query: Query | None = None, headers: Mapping[str, str] | None = None,
        versioned: bool = True,
    ) -> Iterator[Iterator[bytes]]:
        """Yield GET body chunks. Exit the context to release an unfinished response."""
        chunks = self._request(
            "GET", path, query, _request_headers(headers, None), None,
            idempotent=None, versioned=versioned, streaming=True,
        )
        with closing(chunks):
            yield (chunk for _, chunk in chunks)

    def download(
        self, path: str, *, query: Query | None = None, headers: Mapping[str, str] | None = None,
        versioned: bool = True,
    ) -> tuple[bytes, dict[str, object]]:
        """GET a bounded binary response and return its body plus status/headers."""
        meta: dict[str, object] = {}
        chunks = self._request(
            "GET", path, query, _request_headers(headers, None), None,
            idempotent=None, versioned=versioned, streaming=True, meta=meta,
        )
        body = bytearray()
        with closing(chunks):
            for _, chunk in chunks:
                body.extend(chunk)
        return bytes(body), meta

    @staticmethod
    def _json_result(method: str, chunks: Generator[tuple[int, bytes], None, None]):
        with closing(chunks):
            status, payload = next(chunks)
        if method.upper() == "HEAD" or status in (204, 205):
            return None
        result = _decode_json(payload)
        if result is _INVALID_JSON:
            raise LiteLLMError(ErrorKind.INVALID_JSON, status=status)
        return result

    def _connect(self, deadline: float) -> http.client.HTTPConnection:
        remaining = deadline - self._monotonic()
        if remaining <= 0:
            raise LiteLLMError(ErrorKind.DEADLINE, phase="connect")
        connect_timeout = min(self._connect_timeout, remaining)
        if self._connection is None:
            # Keep IPv6 brackets so http.client can distinguish an address
            # without an explicit port from a host:port pair.
            authority = self._origin.netloc
            if self._origin.scheme == "https":
                # Use the platform trust store without enabling SSLKEYLOGFILE.
                context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                context.load_default_certs()
                context.set_alpn_protocols(["http/1.1"])
                connection = http.client.HTTPSConnection(
                    authority, timeout=connect_timeout, context=context,
                )
            else:
                connection = http.client.HTTPConnection(authority, timeout=connect_timeout)
            connection.set_debuglevel(0)
            connection.auto_open = False
            connection.response_class = _Response
            self._connection = connection
        if self._connection.sock is None:
            self._connection.timeout = connect_timeout
            self._connection.connect()
        self._connection.sock.settimeout(min(self._read_timeout, max(remaining, 0.001)))
        return self._connection

    def _check_deadline(self, deadline: float, phase: str) -> float:
        remaining = deadline - self._monotonic()
        if remaining <= 0:
            raise LiteLLMError(ErrorKind.DEADLINE, phase=phase)
        if self._connection is not None and self._connection.sock is not None:
            self._connection.sock.settimeout(min(self._read_timeout, max(remaining, 0.001)))
        return remaining

    def _disconnect(self) -> None:
        if self._connection is not None:
            connection, self._connection = self._connection, None
            connection.close()

    def _request(
        self, method: str, path: str, query: Query | None, headers: dict[str, str], body: bytes | None,
        *, idempotent: bool | None, versioned: bool, streaming: bool,
        meta: dict[str, object] | None = None,
    ) -> Generator[tuple[int, bytes], None, None]:
        if not isinstance(method, str) or method.upper() not in _METHODS:
            raise ValueError("LiteLLM request method is not supported")
        if idempotent is not None and type(idempotent) is not bool:
            raise ValueError("LiteLLM idempotent flag must be boolean")
        method = method.upper()
        target, log_path = _target(path, query, versioned)
        can_retry = method in _RETRY_METHODS if idempotent is None else idempotent
        limit = self._stream_limit if streaming else self._json_limit
        # One deadline per logical request, including every retry: a proxy that
        # trickles bytes cannot keep a call alive by resetting socket timeouts.
        deadline = self._monotonic() + self._deadline

        for attempt in range(1 + self._max_retries):
            with self._exclusive():
                secret = self._key_ref.resolve(self._environ)
                if secret is None:
                    raise ConfigError(
                        f"{self._key_label}: {self._key_role} credential is unavailable"
                    )
                start = time.monotonic()
                status = None
                response = None
                completed = delivered = False
                failure = None
                result = None
                phase = "connect"
                try:
                    connection = self._connect(deadline)
                    self._check_deadline(deadline, "write")
                    phase = "write"
                    connection.request(method, target, body, {**headers, "Authorization": f"Bearer {secret.reveal()}"})
                    phase = "read"
                    self._check_deadline(deadline, "read")
                    response = connection.getresponse()
                    status = response.status
                    if meta is not None:
                        meta["status"] = status
                        meta["headers"] = {name.lower(): value for name, value in response.getheaders()}
                    if 300 <= status < 400:
                        failure = LiteLLMError(ErrorKind.REDIRECT, status=status)
                    elif 400 <= status < 600:
                        failure, completed = self._http_error(
                            response, method, secret, can_retry, min(limit, self._json_limit), deadline,
                        )
                    elif not 200 <= status < 300:
                        failure = LiteLLMError(ErrorKind.PROTOCOL, status=status)
                    else:
                        secret = None
                        if streaming:
                            for chunk in self._body(response, method, limit, deadline):
                                delivered = True
                                yield status, chunk
                        else:
                            result = status, b"".join(self._body(response, method, limit, deadline))
                        completed = True
                except LiteLLMError as error:
                    # Keep public errors independent of wire/parser exceptions and their frames.
                    failure = LiteLLMError(error.kind, status=status, phase=phase)
                except (OSError, http.client.HTTPException) as error:
                    kind = self._wire_error(error)
                    if kind is ErrorKind.TIMEOUT and self._monotonic() >= deadline:
                        kind = ErrorKind.DEADLINE
                    failure = LiteLLMError(
                        kind, status=status, phase=phase,
                        retryable=can_retry and not delivered and kind in (ErrorKind.TIMEOUT, ErrorKind.CONNECTION),
                    )
                finally:
                    secret = None
                    if response is not None:
                        response.close()
                    if not completed:
                        self._disconnect()
                    _LOG.debug("%s %s %s %.3fs", method, log_path, status or "-", time.monotonic() - start)

            if failure is None:
                if result is not None:
                    yield result
                return
            wait = failure.retry_after or 0.0
            if failure.kind is ErrorKind.DEADLINE:
                raise failure
            if not failure.retryable or attempt >= self._max_retries or wait > self._backoff_max:
                raise failure
            backoff = min(self._backoff_max, self._backoff_initial * (2 ** attempt))
            if self._monotonic() + max(wait, backoff) >= deadline:
                raise LiteLLMError(ErrorKind.DEADLINE, status=failure.status, phase=failure.phase)
            self._sleep(max(wait, backoff))

    @staticmethod
    def _wire_error(error: OSError | http.client.HTTPException) -> ErrorKind:
        if isinstance(error, TimeoutError):
            return ErrorKind.TIMEOUT
        if isinstance(error, ssl.SSLError):
            return ErrorKind.TLS
        if isinstance(error, http.client.IncompleteRead):
            return ErrorKind.TRUNCATED
        if isinstance(error, OSError):
            return ErrorKind.CONNECTION
        return ErrorKind.PROTOCOL

    def _http_error(
        self, response: http.client.HTTPResponse, method: str, secret: ResolvedSecret, can_retry: bool,
        limit: int, deadline: float | None = None,
    ) -> tuple[LiteLLMError, bool]:
        status = response.status
        wait = _retry_after(response.getheader("Retry-After"), self._clock) if status in _RETRY_STATUSES else None
        completed = False
        error_type = error_code = None
        try:
            data = b"".join(self._body(response, method, limit, deadline))
        except (LiteLLMError, OSError, http.client.HTTPException):
            # An unreadable error envelope must not mask the HTTP status.
            pass
        else:
            completed = True
            error_type, error_code = _error_metadata(data, secret)
        return LiteLLMError(
            ErrorKind.HTTP, status=status, retryable=can_retry and status in _RETRY_STATUSES,
            error_type=error_type, error_code=error_code, retry_after=wait,
        ), completed

    def _body(
        self, response: http.client.HTTPResponse, method: str, limit: int,
        deadline: float | None = None,
    ) -> Iterator[bytes]:
        lengths = [value.strip(" \t") for value in response.headers.get_all("Content-Length", [])]
        transfer = [value.lower() for value in response.headers.get_all("Transfer-Encoding", [])]
        encoding = [value.strip(" \t").lower() for value in response.headers.get_all("Content-Encoding", [])]
        if (len(lengths) > 1 or any(not re.fullmatch(r"[0-9]+", length) for length in lengths)
                or (transfer and (lengths or transfer != ["chunked"])) or encoding not in ([], ["identity"])):
            raise LiteLLMError(ErrorKind.PROTOCOL)
        if method == "HEAD" or response.status == 204:
            if response.status == 204 and (transfer or lengths not in ([], ["0"])):
                raise LiteLLMError(ErrorKind.PROTOCOL)
            return
        if lengths and (response.length is None or response.length > limit):
            raise LiteLLMError(ErrorKind.RESPONSE_TOO_LARGE)
        remaining = limit
        while True:
            if deadline is not None:
                self._check_deadline(deadline, "read")
            chunk = response.read1(min(_CHUNK_SIZE, remaining + 1))
            if not chunk:
                break
            if response.status == 205:
                raise LiteLLMError(ErrorKind.PROTOCOL)
            remaining -= len(chunk)
            if remaining < 0:
                raise LiteLLMError(ErrorKind.RESPONSE_TOO_LARGE)
            yield chunk
        if response.length not in (None, 0):
            raise LiteLLMError(ErrorKind.TRUNCATED)

    def iter_pages(
        self, path: str, *, items_key: str, query: Mapping[str, object] | None = None,
        page: int = 1, page_size: int = 50, max_pages: int = _MAX_PAGES, versioned: bool = True,
    ) -> Iterator[list]:
        """Yield nonempty lists from numbered pages until the first empty page."""
        yield from self._paginate(
            path, items_key, query, ("page", "page_size"), page, page_size, max_pages, versioned,
        )

    def iter_offsets(
        self, path: str, *, items_key: str, query: Mapping[str, object] | None = None,
        offset: int = 0, limit: int = 50, max_pages: int = _MAX_PAGES, versioned: bool = True,
    ) -> Iterator[list]:
        """Yield nonempty lists using a strictly increasing next_offset cursor."""
        yield from self._paginate(
            path, items_key, query, ("offset", "limit"), offset, limit, max_pages, versioned,
        )

    def _paginate(
        self, path: str, items_key: str, query: Mapping[str, object] | None, controls: tuple[str, str],
        start: int, size: int, max_pages: int, versioned: bool,
    ) -> Iterator[list]:
        position_key, size_key = controls
        by_offset = position_key == "offset"
        if (type(start) is not int or start < (0 if by_offset else 1)
                or type(size) is not int or not 1 <= size <= (100 if by_offset else 500)
                or type(max_pages) is not int or not 1 <= max_pages <= _MAX_PAGES):
            raise ValueError("LiteLLM pagination arguments are out of bounds")
        if not isinstance(items_key, str) or not items_key:
            raise ValueError("LiteLLM pagination requires a result list key")
        params = dict(query or {})
        if params.keys() & set(controls):
            raise ValueError("LiteLLM pagination controls must use the named arguments")
        position = start
        for _ in range(max_pages):
            data = self.request_json(
                "GET", path, query={**params, position_key: position, size_key: size}, versioned=versioned,
            )
            items = data.get(items_key) if isinstance(data, dict) else None
            if not isinstance(items, list) or len(items) > size:
                raise LiteLLMError(ErrorKind.PROTOCOL)
            if not items:
                return
            next_position = data.get("next_offset", _NO_BODY) if by_offset else position + 1
            if next_position is not None and (type(next_position) is not int or next_position <= position):
                raise LiteLLMError(ErrorKind.PROTOCOL)
            yield items
            if next_position is None:
                return
            position = next_position
        raise LiteLLMError(ErrorKind.PAGINATION_LIMIT)
