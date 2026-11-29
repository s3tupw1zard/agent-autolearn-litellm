# Shared LiteLLM HTTP transport (A03)

[`skills/autolearn/scripts/litellm_transport.py`](../../../skills/autolearn/scripts/litellm_transport.py)
targets the [LiteLLM **1.111.0** source contract](contracts.md). Construct
`LiteLLMTransport(config)` with an `AutolearnConfig`. The Python standard
library is sufficient; the installer and the Legacy Sync client's existing
`requests` dependency are unchanged.

## Requests

- `request_json(method, path, *, query=None, body=…, headers=None, idempotent=None, versioned=True)`
  serializes an optional JSON body and returns the decoded response (`None` for
  HEAD, 204, 205 or JSON `null`). `upload(method, path, *, body, content_type, …)`
  sends caller-prepared bytes, including multipart, once and returns JSON.
  `with client.stream(path, …) as chunks:` yields binary GET chunks. A caller
  must exhaust the iterator and validate the expected digest before considering
  an archive usable; release it by exiting the context even on error.
- Pass a path starting with `/` and pass query parameters separately as a
  mapping or ordered pairs. Repeated values from lists or tuples are encoded
  separately. `/memory` maps to `/v1/memory`; an explicit `/v1/memory` is
  preserved. Pass `versioned=False` to address `/skill-hub/skills` at the
  origin root. Build relative paths for downloads, including when the API
  returns absolute URLs. Percent-encode dynamic segments that contain reserved
  delimiters. Authority-like paths, dot segments, embedded raw `?`/`#`,
  backslashes, control characters and malformed escapes are rejected.
- Only `storage_key_ref` is resolved, once per attempt, just before use.
  Missing origin/reference or an unavailable credential raises `ConfigError`;
  invalid request arguments raise `ValueError`. The client controls
  `Authorization`, `Host`, framing, `Accept-Encoding` and `Content-Type`. It
  connects directly to the configured origin with verified HTTPS (HTTP only
  for loopback), ignores ambient HTTP proxies and does not follow 3xx.
- The default ceilings are **4 MiB JSON** and **16 MiB binary stream** per
  response, adjustable via `json_limit` and `stream_limit`. Error envelopes
  are limited to the lesser of the request's ceiling and the JSON ceiling.
  The transport requests identity encoding and rejects unsupported content
  coding and ambiguous framing. Chunked trailers must be terminated and are
  capped at 64 KiB. Close-delimited bodies use EOF as their delimiter.

One client reuses one HTTP/1.1 connection when a response is drained. Attempts
are serialized across threads, including while a stream is being consumed.
Use and exit each stream in the same thread. Exit an active stream before
starting another request or calling `close()` in that thread. Early stream exit
or invalid framing discards the connection. The client is a context manager;
`close()` releases the socket and a subsequent call can reconnect. Backoff
sleeps happen outside the connection lock.

The configured connect timeout applies to TCP/TLS socket operations; the read
timeout applies to socket I/O after connection, including sending the request.
These are socket timeouts. They do not bound platform DNS lookup, lock wait,
or the total duration of a slowly progressing response.

`litellm.deadline_seconds` (default 60, range 1–3600) adds that missing bound:
one monotonic deadline per logical request, covering every retry, connection,
write, header read and each body read. The connect timeout and the socket read
timeout are clamped to the remaining budget before each phase. Expiry raises
`ErrorKind.DEADLINE` with the current `phase`; it is never retried. Before a
retry sleep the transport checks whether `now + max(retry_after, backoff)`
would exceed the deadline and raises immediately instead of sleeping. A slow
trickle therefore cannot turn into a retry storm.

## Errors and retries

`LiteLLMError` exposes `kind`, optional HTTP `status`, `phase` for wire errors
(`connect`, `write`, `read`), optional `error_type`, `error_code` and
`retry_after` in seconds, and `retryable`. Inspect `status` to distinguish 401,
403, 409, 429 and individual 5xx. An HTTP error stays an HTTP error if its
envelope is absent, malformed, too large or unreadable. Optional `error.type`
and `error.code` are untrusted bounded tokens (or an integer code); values
containing the storage credential are omitted. `error.message`, response
reason text, raw exceptions and redirect locations are never exposed in the
exception message. DEBUG logs contain only method, redacted path (`/v1/…` or
`/…`), status if known, and attempt duration. Path segments can contain record
identifiers, so they are redacted along with queries.

- Only 429, 500, 502, 503, 504, connection failures and socket timeouts are
  retryable. The other structured kinds are `redirect`, `tls`, `protocol`,
  `truncated`, `invalid_json`, `response_too_large`, `pagination_limit` and
  the non-retryable `deadline`.
- GET, HEAD and OPTIONS are retry-eligible by default. All other JSON methods
  require explicit `idempotent=True`; `idempotent=False` opts out even for
  reads. Raw uploads never retry. A08 should also leave JSON imports unmarked.
  A stream stops retrying as soon as it has exposed any bytes.
- `max_retries` counts extra attempts. Exponential backoff doubles from
  `backoff_initial_seconds` up to `backoff_max_seconds`; `sleep` and the
  wall `clock` are injectable. A valid `Retry-After` delay (integer seconds
  or HTTP date) is a minimum. If it exceeds `backoff_max_seconds`, the call
  returns the HTTP error without retrying early. `retryable` reports eligibility
  regardless of remaining attempts or wait budget.
- Offline calls raise a typed wire error when unavailable. No cache or local
  fallback is consulted, including with `offline: read_cache` until a
  higher-level cache is implemented.

## Pagination and adapter handoff

- `iter_pages("/memory", items_key="memories", …)` starts at `page=1` with
  `page_size=50` (allowed 1–500). It yields nonempty lists and stops at the
  first empty list; it does not trust the server's separate `total` count.
- `iter_offsets("/skill-hub/skills", items_key="skills", versioned=False, …)`
  starts at `offset=0` with `limit=50` (allowed 1–100). It stops on an empty
  list or `next_offset: null`. A nonempty page requires `next_offset` to be
  null or an integer strictly greater than the current offset. The Skills Hub
  submissions endpoint uses `has_more`; this cursor helper does not interpret
  that different contract.
- Both reject missing/non-list item fields, too many items in a page, and
  caller filters that override the pagination controls. `max_pages` can be
  lowered from the hard cap of 100 logical pages (each request has bounded
  retries). Exhausting the cap before the end raises `pagination_limit`;
  callers can already have seen partial results. There is no snapshot or
  deduplication guarantee.

A04 owns user scope, immutable event keys and authorized conflict read-back.
A08 owns archive validation and safe installation, including discarding partial
downloads. The transport assumes a restricted storage virtual key; it has no
admin-route or model discovery dependency. A09 owns the separate approval
service. Route grants, ingress limits, payload roundtrips and deployed behavior
still need to be verified with restricted identities before activation.
