import json
import logging
import ssl
import threading
import traceback
import unittest
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from config import ConfigError, load_config
from litellm_transport import ErrorKind, LiteLLMError, LiteLLMTransport


KEY_NAME = "AUTOLEARN_LITELLM_STORAGE_KEY"
KEY = "synthetic-storage-credential"
MODEL_KEY = "synthetic-model-credential"


def reply(status=200, data=None, headers=None):
    payload = json.dumps({} if data is None else data).encode()
    return status, {"Content-Length": str(len(payload)), **(headers or {})}, payload


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def handle(self):
        try:
            super().handle()
        except (BrokenPipeError, ConnectionResetError):
            # Size limits and intentional early stream exit can reset the socket.
            pass

    def log_message(self, *args):
        pass

    def handle_request(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        self.server.requests.append((self.command, self.path, self.headers, body))
        response = self.server.responses.popleft()
        if callable(response):
            response = response(self)
        if response is None:
            self.close_connection = True
            return
        status, headers, payload = response
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(payload)

    do_GET = do_HEAD = do_POST = do_PUT = do_DELETE = handle_request


class Server(ThreadingHTTPServer):
    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.requests = []
        self.responses = deque()
        self.connections = 0

    def get_request(self):
        connection = super().get_request()
        self.connections += 1
        return connection


class TransportTests(unittest.TestCase):
    def setUp(self):
        self.server = Server()
        thread = threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(thread.join, 2)
        self.addCleanup(self.server.shutdown)
        self.origin = f"http://127.0.0.1:{self.server.server_port}"
        home = TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.config = load_config(Path(home.name), environ={
            "AUTOLEARN_LITELLM_BASE_URL": self.origin,
            "AUTOLEARN_LITELLM_STORAGE_KEY_REF": f"env:{KEY_NAME}",
            "AUTOLEARN_LITELLM_MODEL_KEY_REF": "env:AUTOLEARN_LITELLM_MODEL_KEY",
            "AUTOLEARN_LITELLM_READ_TIMEOUT_SECONDS": "0.2",
        })
        self.env = self.enterContext(patch.dict("os.environ", {
            KEY_NAME: KEY,
            "AUTOLEARN_LITELLM_MODEL_KEY": MODEL_KEY,
        }))
        self.delays = []
        self.client = self.make_client()

    def make_client(self, config=None, **kwargs):
        client = LiteLLMTransport(
            self.config if config is None else config,
            sleep=self.delays.append, clock=lambda: 1_800_000_000, **kwargs,
        )
        self.addCleanup(client.close)
        return client

    def update_config(self, **settings):
        return replace(self.config, litellm=replace(self.config.litellm, **settings))

    def test_origin_path_query_and_role_scoped_auth(self):
        self.server.responses.extend((reply(), reply(), reply()))
        self.client.request_json("GET", "/mé m/key%2Fpart", query=[
            ("text", "sp ace/?#ü+"), ("repeat", ["x/y", "z"]), ("raw", "\r\n"),
        ], headers={"X-Test": "present"})
        self.client.request_json("GET", "/v1/memory")
        self.client.request_json("GET", "/skill-hub/skills", versioned=False)
        first, second, third = self.server.requests
        self.assertEqual(
            first[1],
            "/v1/m%C3%A9%20m/key%2Fpart?text=sp%20ace%2F%3F%23%C3%BC%2B&repeat=x%2Fy&repeat=z&raw=%0D%0A",
        )
        self.assertEqual(first[2]["X-Test"], "present")
        self.assertEqual(first[2]["Host"], f"127.0.0.1:{self.server.server_port}")
        self.assertEqual(first[2]["Authorization"], f"Bearer {KEY}")
        self.assertEqual(second[1], "/v1/memory")
        self.assertEqual(third[1], "/skill-hub/skills")

    def test_rejects_invalid_paths_and_header_injection_before_network(self):
        for path in (
            "", "https://example.invalid/a", "//example.invalid/a", "//user@host/a", "/%2fhost/a",
            "/\\host/a", "/%5Chost/a", "/a?key=x", "/a#fragment", "/x\r\nX-Inject: test",
            "/x%0d%0a", "/x%no", "/v1/%2e%2e/path",
        ):
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.client.request_json("GET", path)
        for headers in (
            {"X-Payload": "line\r\nX-Injected: yes"}, {"X\r\nInjected": "yes"}, {"host": "other"},
            {"Authorization": MODEL_KEY}, {"Content-Length": "20"}, {"Transfer-Encoding": "chunked"},
        ):
            with self.subTest(headers=tuple(headers)), self.assertRaises(ValueError):
                self.client.request_json("GET", "/test", headers=headers)
        self.assertEqual(self.server.connections, 0)

    def test_ipv6_origin_uses_default_port_when_omitted(self):
        seen = []

        def connect(connection):
            seen.append((connection.host, connection.port))
            raise ConnectionRefusedError

        client = self.make_client(self.update_config(base_url="http://[::1]", max_retries=0))
        with patch("http.client.HTTPConnection.connect", autospec=True, side_effect=connect):
            with self.assertRaises(LiteLLMError):
                client.request_json("GET", "/test")
        self.assertEqual(seen, [("::1", 80)])

    def test_missing_config_fails_and_resolution_is_lazy_per_attempt(self):
        for field, value in (
            ("base_url", None), ("base_url", "http://user@127.0.0.1"), ("storage_key_ref", None),
        ):
            with self.subTest(field=field), self.assertRaisesRegex(ConfigError, field):
                self.make_client(self.update_config(**{field: value}))
        with patch.dict("os.environ", {KEY_NAME: ""}):
            client = self.make_client()
            with self.assertRaisesRegex(ConfigError, "storage credential"):
                client.request_json("GET", "/test")
            self.assertEqual(self.server.connections, 0)
        self.server.responses.extend((reply(503), reply()))

        def rotate(delay):
            self.delays.append(delay)
            self.env[KEY_NAME] = "synthetic-rotated-key"

        with LiteLLMTransport(self.config, sleep=rotate) as client:
            client.request_json("GET", "/test")
        self.assertEqual([request[2]["Authorization"] for request in self.server.requests],
                         [f"Bearer {KEY}", "Bearer synthetic-rotated-key"])

    def test_redirect_never_makes_second_request(self):
        for target in ("/should-not-follow", f"{self.origin}/also-not-follow", "http://127.0.0.1:1/"):
            self.server.responses.append(reply(307, headers={"Location": target}))
            with self.assertRaises(LiteLLMError) as caught:
                self.client.request_json("GET", "/redirect")
            self.assertEqual(caught.exception.kind, ErrorKind.REDIRECT)
            self.assertEqual(caught.exception.status, 307)
            self.assertFalse(caught.exception.retryable)
        self.assertEqual([request[1] for request in self.server.requests], ["/v1/redirect"] * 3)
        self.assertEqual(self.delays, [])

    def test_http_status_and_error_metadata_are_distinct(self):
        client = self.make_client(self.update_config(max_retries=0))
        for status in (400, 401, 403, 404, 408, 409, 422, 429, 500, 501, 502, 503, 504, 505):
            with self.subTest(status=status):
                self.server.responses.append(reply(status, {"error": {
                    "message": "private payload", "type": "synthetic_error", "code": status,
                }}))
                with self.assertRaises(LiteLLMError) as caught:
                    client.request_json("GET", "/test")
                error = caught.exception
                self.assertEqual((error.kind, error.status), (ErrorKind.HTTP, status))
                self.assertEqual((error.error_type, error.error_code), ("synthetic_error", status))
                self.assertEqual(error.retryable, status in (429, 500, 502, 503, 504))
                self.assertNotIn("private payload", str(error))

    def test_retry_backoff_and_retry_after_seconds_and_date(self):
        self.server.responses.extend((
            reply(500), reply(502), reply(503, headers={"Retry-After": "2"}), reply(504), reply(),
        ))
        client = self.make_client(self.update_config(max_retries=4, backoff_max_seconds=3))
        self.assertEqual(client.request_json("GET", "/test"), {})
        self.assertEqual(self.delays, [0.5, 1.0, 2.0, 3.0])
        self.delays.clear()
        date = formatdate(1_800_000_004, usegmt=True)
        self.server.responses.extend((reply(503, headers={"Retry-After": "nonsense"}),
                                      reply(429, headers={"Retry-After": date}), reply()))
        self.client.request_json("GET", "/test")
        self.assertEqual(self.delays, [0.5, 4.0])

    def test_retry_after_beyond_wait_budget_is_not_retried_early(self):
        self.server.responses.append(reply(429, headers={"Retry-After": "60"}))
        with self.assertRaises(LiteLLMError) as caught:
            self.client.request_json("GET", "/test")
        self.assertEqual(caught.exception.retry_after, 60)
        self.assertTrue(caught.exception.retryable)
        self.assertEqual(len(self.server.requests), 1)
        self.assertEqual(self.delays, [])

    def test_no_retry_on_other_4xx_or_on_unmarked_mutations_or_upload(self):
        for status, method, kwargs in ((403, "GET", {}), (409, "GET", {}), (500, "POST", {}),
                                       (503, "PUT", {}), (429, "GET", {"idempotent": False})):
            with self.subTest(status=status, method=method):
                self.server.responses.append(reply(status))
                with self.assertRaises(LiteLLMError) as caught:
                    self.client.request_json(method, "/test", **kwargs)
                self.assertFalse(caught.exception.retryable)
        self.server.responses.append(reply(503))
        with self.assertRaises(LiteLLMError) as caught:
            self.client.upload("PUT", "/test", body=b"synthetic zip", content_type="application/zip")
        self.assertFalse(caught.exception.retryable)
        self.assertEqual(self.server.requests[-1][3], b"synthetic zip")
        self.assertEqual(len(self.server.requests), 6)
        self.assertEqual(self.delays, [])
        self.server.responses.extend((reply(503), reply(data={"ok": True})))
        self.assertEqual(self.client.request_json("POST", "/test", body={"data": "synthetic"},
                                                  idempotent=True), {"ok": True})
        self.assertEqual([r[3] for r in self.server.requests[-2:]], [b'{"data": "synthetic"}'] * 2)
        self.assertEqual(self.delays, [0.5])

    def test_failed_connection_retries_and_tls_failure_does_not(self):
        self.server.responses.extend((None, reply()))
        self.assertEqual(self.client.request_json("GET", "/test"), {})
        self.assertEqual((self.delays, self.server.connections), ([0.5], 2))
        with patch("http.client.HTTPSConnection.connect", side_effect=ssl.SSLError(KEY)):
            client = self.make_client(self.update_config(base_url=self.origin.replace("http:", "https:")))
            with self.assertRaises(LiteLLMError) as caught:
                client.request_json("GET", "/test")
        self.assertEqual(caught.exception.kind, ErrorKind.TLS)
        self.assertEqual(caught.exception.phase, "connect")
        self.assertFalse(caught.exception.retryable)
        self.assertIsNone(caught.exception.__context__)
        self.assertNotIn(KEY, str(caught.exception))

    def test_https_uses_the_platform_trust_store_without_pinning_or_keylog(self):
        contexts, alpn = [], []
        real_new = ssl.SSLContext.__new__

        def spy_new(cls, protocol=None):
            context = real_new(cls, protocol)
            contexts.append((protocol, context))
            return context

        with patch.dict("os.environ", {"SSLKEYLOGFILE": f"{self.origin}/keys.log"}), patch.object(
            ssl.SSLContext, "__new__", spy_new
        ), patch.object(
            ssl.SSLContext, "set_alpn_protocols", lambda context, protocols: alpn.append(list(protocols))
        ), patch("http.client.HTTPSConnection.connect", side_effect=ssl.SSLError(KEY)):
            client = self.make_client(self.update_config(base_url=self.origin.replace("http:", "https:")))
            with self.assertRaises(LiteLLMError) as caught:
                client.request_json("GET", "/test")
        self.assertEqual(caught.exception.kind, ErrorKind.TLS)
        self.assertEqual(self.server.connections, 0)
        protocol, context = contexts[-1]
        self.assertEqual(protocol, ssl.PROTOCOL_TLS_CLIENT)
        self.assertEqual(alpn, [["http/1.1"]])
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)
        # No legacy protocol fallback, no keylog sink, no pinned or injected CA set.
        self.assertGreaterEqual(context.minimum_version, ssl.TLSVersion.TLSv1_2)
        self.assertIsNone(context.keylog_filename)
        self.assertEqual(
            {cert["subject"] for cert in context.get_ca_certs()},
            {cert["subject"] for cert in ssl.create_default_context().get_ca_certs()},
        )

    def test_connect_phase_uses_connect_timeout_and_is_bounded(self):
        seen = []

        def connect(connection):
            seen.append(connection.timeout)
            raise TimeoutError(KEY)

        with patch("http.client.HTTPConnection.connect", autospec=True, side_effect=connect):
            with self.assertRaises(LiteLLMError) as caught:
                self.client.request_json("GET", "/test")
        self.assertEqual((caught.exception.kind, caught.exception.phase), (ErrorKind.TIMEOUT, "connect"))
        self.assertTrue(caught.exception.retryable)
        self.assertEqual(seen, [5.0, 5.0, 5.0])
        self.assertEqual(self.delays, [0.5, 1.0])
        self.assertEqual(self.server.connections, 0)

    def stall(self):
        release = threading.Event()
        self.addCleanup(release.set)

        def response(handler):
            release.wait(2)
            return None

        return response

    def stall_body(self, status=200):
        stall = self.stall()

        def response(handler):
            handler.send_response(status)
            handler.send_header("Content-Length", "10")
            handler.end_headers()
            handler.wfile.write(b"partial")
            return stall(handler)

        return response

    def test_read_timeout_is_structured_and_retried(self):
        self.server.responses.extend((self.stall(), self.stall_body(), reply()))
        self.client.request_json("GET", "/test")
        self.assertEqual(self.delays, [0.5, 1.0])
        self.server.responses.append(self.stall())
        with self.assertRaises(LiteLLMError) as caught:
            self.client.request_json("POST", "/test")
        self.assertEqual((caught.exception.kind, caught.exception.phase), (ErrorKind.TIMEOUT, "read"))
        self.assertFalse(caught.exception.retryable)
        self.server.responses.append(self.stall_body(status=403))
        with self.assertRaises(LiteLLMError) as caught:
            self.client.request_json("GET", "/test")
        self.assertEqual((caught.exception.kind, caught.exception.status), (ErrorKind.HTTP, 403))
        self.assertFalse(caught.exception.retryable)
        self.assertEqual(len(self.server.requests), 5)

    def test_json_protocol_truncation_size_and_parse_errors(self):
        client = self.make_client(json_limit=12, stream_limit=24)
        for expected, response in (
            (ErrorKind.TRUNCATED, (200, {"Content-Length": "10", "Connection": "close"}, b"{}")),
            (ErrorKind.TRUNCATED, (200, {"Transfer-Encoding": "chunked", "Connection": "close"}, b"3\r\nX")),
            (ErrorKind.TRUNCATED, (200, {"Transfer-Encoding": "chunked", "Connection": "close"}, b"2\r\n{}\r\n0\r\n")),
            (ErrorKind.RESPONSE_TOO_LARGE, (200, {"Content-Length": "13"}, b"x" * 13)),
            (ErrorKind.RESPONSE_TOO_LARGE, (200, {"Transfer-Encoding": "chunked"}, b"d\r\n" + b"x" * 13 + b"\r\n0\r\n\r\n")),
            (ErrorKind.INVALID_JSON, (200, {"Content-Length": "3"}, b"\xffx!")),
            (ErrorKind.INVALID_JSON, (200, {"Content-Length": "3"}, b"NaN")),
            (ErrorKind.PROTOCOL, (200, {"Content-Length": "3", "Content-Encoding": "gzip"}, b"abc")),
        ):
            with self.subTest(expected=expected):
                self.server.responses.append(response)
                with self.assertRaises(LiteLLMError) as caught:
                    client.request_json("GET", "/test")
                self.assertEqual((caught.exception.kind, caught.exception.status), (expected, 200))
                self.assertFalse(caught.exception.retryable)
        self.server.responses.extend(((204, {}, b""), (200, {"Content-Length": "100"}, b"")))
        self.assertIsNone(client.request_json("GET", "/test"))
        self.assertIsNone(client.request_json("HEAD", "/test"))
        self.assertEqual(self.delays, [])

    def test_stream_has_a_distinct_cap_and_can_close_early(self):
        client = self.make_client(json_limit=2, stream_limit=8)
        self.server.responses.append((200, {"Transfer-Encoding": "chunked"}, b"4\r\nabcd\r\n4\r\nefgh\r\n0\r\n\r\n"))
        with client.stream("/test") as chunks:
            self.assertEqual(b"".join(chunks), b"abcdefgh")
        self.server.responses.append((200, {"Content-Length": "9"}, b"abcdefghi"))
        with self.assertRaises(LiteLLMError) as caught:
            with client.stream("/test") as chunks:
                list(chunks)
        self.assertEqual(caught.exception.kind, ErrorKind.RESPONSE_TOO_LARGE)
        self.server.responses.extend((
            (200, {"Transfer-Encoding": "chunked"}, b"4\r\nabcd\r\n4\r\nefgh\r\n0\r\n\r\n"),
            reply(),
        ))
        with client.stream("/test") as chunks:
            self.assertEqual(next(chunks), b"abcd")
            with self.assertRaisesRegex(RuntimeError, "active LiteLLM stream"):
                client.request_json("GET", "/test")
            with self.assertRaisesRegex(RuntimeError, "active LiteLLM stream"):
                client.close()
        self.assertEqual(client.request_json("GET", "/test"), {})
        self.assertEqual(self.server.connections, 3)

    def test_stream_never_replays_after_exposing_body_bytes(self):
        self.server.responses.extend((reply(503), self.stall_body()))
        with self.assertRaises(LiteLLMError) as caught:
            with self.client.stream("/test") as chunks:
                self.assertEqual(next(chunks), b"partial")
                next(chunks)
        self.assertEqual(caught.exception.kind, ErrorKind.TIMEOUT)
        self.assertFalse(caught.exception.retryable)
        self.assertEqual(self.delays, [0.5])
        self.assertEqual(len(self.server.requests), 2)

    def test_keep_alive_reuses_socket_and_close_opens_a_new_one(self):
        self.server.responses.extend((reply(data={"one": 1}), reply(403), reply(), reply()))
        self.client.request_json("GET", "/test")
        with self.assertRaises(LiteLLMError):
            self.client.request_json("GET", "/test")
        self.client.request_json("GET", "/test")
        self.assertEqual(self.server.connections, 1)
        self.client.close()
        self.client.request_json("GET", "/test")
        self.assertEqual(self.server.connections, 2)

    def test_parallel_json_requests_share_a_connection(self):
        self.server.responses.extend(reply(data={"ok": True}) for _ in range(4))
        with ThreadPoolExecutor(max_workers=4) as workers:
            results = list(workers.map(lambda _: self.client.request_json("GET", "/test"), range(4)))
        self.assertEqual(results, [{"ok": True}] * 4)
        self.assertEqual(self.server.connections, 1)

    def test_logs_and_errors_never_expose_key_body_headers_query_or_dynamic_path(self):
        payload = "synthetic-sensitive-memory"
        self.server.responses.append(reply(409, {"error": {
            "message": f"{KEY} {payload}", "type": KEY, "code": f"echo:{KEY}",
        }}))
        query, headers = {"filter": payload}, {"X-Private": payload}
        with self.assertLogs("litellm_transport", logging.DEBUG) as logs:
            try:
                self.client.request_json("POST", f"/memory/{KEY}/{payload}", query=query,
                                         headers=headers, body={"content": payload})
            except LiteLLMError as error:
                self.assertEqual((error.error_type, error.error_code), (None, None))
                output = "".join(logs.output) + repr(self.client) + repr(error) + traceback.format_exc()
            else:
                self.fail("expected an HTTP error")
        for secret in (KEY, MODEL_KEY, KEY_NAME, payload, "Authorization", "X-Private", "filter"):
            self.assertNotIn(secret, output)
        self.assertRegex(logs.output[0], r"POST /v1/\S+ 409 \d+\.\d+s$")

    def test_numbered_pagination_stops_at_empty_page_and_preserves_query(self):
        self.server.responses.extend((
            reply(data={"items": [1], "total": 1}), reply(data={"items": [2]}), reply(data={"items": []}),
        ))
        pages = self.client.iter_pages("/items", items_key="items", query={"prefix": "x y"}, page_size=500)
        self.assertEqual(list(pages), [[1], [2]])
        self.assertEqual([r[1] for r in self.server.requests], [
            f"/v1/items?prefix=x%20y&page={i}&page_size=500" for i in (1, 2, 3)
        ])

    def test_offset_pagination_honors_next_offset_and_stops_on_empty_or_none(self):
        self.server.responses.extend((
            reply(data={"items": [1], "next_offset": 11}), reply(data={"items": [2], "next_offset": None}),
            reply(data={"items": [], "next_offset": 100}),
        ))
        for expected in ([[1], [2]], []):
            self.assertEqual(list(self.client.iter_offsets(
                "/other", items_key="items", versioned=False, limit=100,
            )), expected)
        self.assertEqual([r[1] for r in self.server.requests], [
            f"/other?offset={i}&limit=100" for i in (0, 11, 0)
        ])

    def test_pagination_never_loops_and_does_not_silently_truncate(self):
        self.server.responses.extend((reply(data={"items": [1]}), reply(data={"items": [2]})))
        pages = self.client.iter_pages("/items", items_key="items", max_pages=2)
        self.assertEqual((next(pages), next(pages)), ([1], [2]))
        with self.assertRaises(LiteLLMError) as caught:
            next(pages)
        self.assertEqual(caught.exception.kind, ErrorKind.PAGINATION_LIMIT)
        offset_replies = ((0, 5), (2, 2), (True, 2), ("3", 2), (-1, 2))
        for next_offset, offset in offset_replies:
            with self.subTest(next_offset=next_offset, offset=offset):
                self.server.responses.append(reply(data={"items": [1], "next_offset": next_offset}))
                with self.assertRaises(LiteLLMError) as caught:
                    next(self.client.iter_offsets("/items", items_key="items", offset=offset))
                self.assertEqual(caught.exception.kind, ErrorKind.PROTOCOL)
        self.assertEqual(len(self.server.requests), 7)

    def test_pagination_rejects_bad_bounds_controls_and_shape(self):
        for paginator, kwargs in (
            (self.client.iter_pages, {"page_size": 0}), (self.client.iter_pages, {"page_size": 501}),
            (self.client.iter_pages, {"page": 0}), (self.client.iter_pages, {"max_pages": 101}),
            (self.client.iter_pages, {"query": {"page": 5}}), (self.client.iter_offsets, {"limit": True}),
            (self.client.iter_offsets, {"limit": 101}), (self.client.iter_offsets, {"offset": -1}),
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                next(paginator("/items", items_key="items", **kwargs))
        self.assertEqual(self.server.requests, [])
        for payload in ({"items": "not a list"}, {"items": [1]}, {"items": [1, 2], "next_offset": None}):
            self.server.responses.append(reply(data=payload))
            with self.assertRaises(LiteLLMError) as caught:
                next(self.client.iter_offsets("/items", items_key="items", limit=1))
            self.assertEqual(caught.exception.kind, ErrorKind.PROTOCOL)

    def test_read_cache_mode_does_not_hide_offline_error(self):
        client = self.make_client(self.update_config(offline="read_cache", cache_ttl_seconds=60, max_retries=0))
        self.server.responses.append(None)
        with self.assertRaises(LiteLLMError) as caught:
            client.request_json("GET", "/test")
        self.assertEqual(caught.exception.kind, ErrorKind.CONNECTION)
        self.assertIn("unavailable", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
