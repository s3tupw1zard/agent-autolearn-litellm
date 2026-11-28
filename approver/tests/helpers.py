"""Fake Skills Hub and archive builders for approver tests."""

from __future__ import annotations

import hashlib
import io
import json
import os
import stat
import threading
import time
import zipfile
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from approver.config import Settings, load_settings

SUBMITTER_KEY = "submitter-key-synthetic"
ADMIN_KEY = "admin-key-synthetic"


def skill_md(
    name: str = "example-skill",
    *,
    description: str = "A small synthetic skill.",
    created_by: str = "autolearn",
    created_at: str = "2026-01-02T03:04:05Z",
    body: str = "# Example\n\nDo the synthetic thing.\n",
    verify: str | None = None,
) -> str:
    lines = [
        "---",
        f'name: "{name}"',
        f'description: "{description}"',
        f'created_by: "{created_by}"',
        f'created_at: "{created_at}"',
    ]
    if verify is not None:
        lines.append("verify:")
        lines.append(f'  command: "{verify}"')
        lines.append("  expect_exit: 0")
    lines.append("---")
    return "\n".join(lines) + "\n" + body


def build_zip(
    entries: dict[str, bytes | str],
    *,
    modes: dict[str, int] | None = None,
    create_system: int = 3,
) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, content in entries.items():
            raw = content.encode("utf-8") if isinstance(content, str) else content
            info = zipfile.ZipInfo(name)
            info.create_system = create_system
            info.external_attr = ((modes or {}).get(name, 0o100644) & 0xFFFF) << 16
            info.date_time = (1980, 1, 1, 0, 0, 0)
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, raw)
    return buffer.getvalue()


def valid_archive(name: str = "example-skill", **kwargs: Any) -> bytes:
    return build_zip({"SKILL.md": skill_md(name, **kwargs)})


def sha256_digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


@dataclass
class FakeCall:
    method: str
    path: str
    query: dict[str, list[str]]
    role: str | None
    body: bytes


class FakeHub:
    """A minimal, thread-safe stand-in for the documented Skills Hub routes."""

    def __init__(
        self,
        *,
        submissions: list[dict[str, Any]] | None = None,
        archives: dict[str, bytes] | None = None,
        skills: dict[str, dict[str, Any]] | None = None,
        delay: float = 0.0,
        max_inflight: int | None = None,
    ) -> None:
        self.submissions = {item["id"]: dict(item) for item in submissions or []}
        self.archives = dict(archives or {})
        self.skills = {name: dict(skill) for name, skill in (skills or {}).items()}
        self.delay = delay
        self.max_inflight_limit = max_inflight
        self.inflight = 0
        self.peak_inflight = 0
        self.calls: list[FakeCall] = []
        self.lock = threading.RLock()
        self.bad_etag = False
        self.keep_pending = False
        self.conflict_on_approve = False
        self.conflict_on_reject = False
        self.approve_response: dict[str, Any] | None = None
        self.reject_response: dict[str, Any] | None = None
        self.delete_skill_on_approve = False
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        assert self._server is not None
        host, port = self._server.server_address
        return f"http://{host}:{port}"

    def start(self) -> "FakeHub":
        hub = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: Any) -> None:
                pass

            def _handle(self) -> None:
                with hub.lock:
                    hub.inflight += 1
                    hub.peak_inflight = max(hub.peak_inflight, hub.inflight)
                try:
                    if hub.delay:
                        time.sleep(hub.delay)
                    hub._dispatch(self)
                finally:
                    with hub.lock:
                        hub.inflight -= 1

            do_GET = _handle
            do_PUT = _handle
            do_POST = _handle
            do_DELETE = _handle

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def __enter__(self) -> "FakeHub":
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.stop()

    def _reply(self, handler: BaseHTTPRequestHandler, status: int, payload: Any, headers: dict[str, str] | None = None) -> None:
        body = json.dumps(payload).encode("utf-8")
        handler.send_response(status)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(body)))
        for key, value in (headers or {}).items():
            handler.send_header(key, value)
        handler.end_headers()
        handler.wfile.write(body)

    def _binary(self, handler: BaseHTTPRequestHandler, status: int, body: bytes, headers: dict[str, str] | None = None) -> None:
        handler.send_response(status)
        handler.send_header("Content-Type", "application/zip")
        handler.send_header("Content-Length", str(len(body)))
        for key, value in (headers or {}).items():
            handler.send_header(key, value)
        handler.end_headers()
        handler.wfile.write(body)

    def _role(self, handler: BaseHTTPRequestHandler) -> str | None:
        header = handler.headers.get("Authorization", "")
        if header == f"Bearer {ADMIN_KEY}":
            return "admin"
        if header == f"Bearer {SUBMITTER_KEY}":
            return "submitter"
        return None

    def _dispatch(self, handler: BaseHTTPRequestHandler) -> None:
        split = urlsplit(handler.path)
        path = unquote(split.path)
        query = parse_qs(split.query)
        role = self._role(handler)
        length = int(handler.headers.get("Content-Length", "0") or 0)
        body = handler.rfile.read(length) if length else b""
        with self.lock:
            self.calls.append(FakeCall(handler.command, path, query, role, body))
        if role is None:
            self._reply(handler, 401, {"error": {"message": "invalid key"}})
            return

        if handler.command == "GET" and path == "/skill-hub/submissions":
            if role not in {"submitter", "admin"}:
                self._reply(handler, 403, {"error": {"message": "forbidden"}})
                return
            with self.lock:
                pending = [
                    dict(item)
                    for item in self.submissions.values()
                    if item.get("status") == "pending"
                ]
            offset = int(query.get("offset", ["0"])[0])
            limit = int(query.get("limit", ["20"])[0])
            page = pending[offset : offset + limit]
            self._reply(
                handler,
                200,
                {
                    "submissions": page,
                    "count": len(pending),
                    "has_more": offset + len(page) < len(pending),
                },
            )
            return

        if handler.command == "GET" and path.startswith("/skill-hub/submissions/"):
            rest = path[len("/skill-hub/submissions/") :]
            if rest.endswith("/archive"):
                submission_id = rest[: -len("/archive")]
                with self.lock:
                    archive = self.archives.get(submission_id)
                if archive is None:
                    self._reply(handler, 404, {"error": {"message": "archive not found"}})
                    return
                etag = '"' + sha256_digest(archive) + '"'
                if self.bad_etag:
                    etag = '"sha256:deadbeef"'
                self._binary(handler, 200, archive, {"ETag": etag, "Cache-Control": "private, no-store"})
                return
            submission_id = rest
            with self.lock:
                submission = self.submissions.get(submission_id)
                if submission is None:
                    self._reply(handler, 404, {"error": {"message": "not found"}})
                    return
                current = None
                if submission.get("operation") == "update":
                    current = self.skills.get(submission["skill_name"])
                self._reply(handler, 200, {"submission": dict(submission), "current_skill": current})
            return

        if handler.command == "PUT" and path.startswith("/skill-hub/submissions/"):
            if role != "admin":
                self._reply(handler, 403, {"error": {"message": "admin role required"}})
                return
            tail = path[len("/skill-hub/submissions/") :]
            submission_id, _, action = tail.rpartition("/")
            if action not in {"approve", "reject"}:
                self._reply(handler, 404, {"error": {"message": "unknown route"}})
                return
            try:
                payload = json.loads(body.decode("utf-8")) if body else {}
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._reply(handler, 400, {"error": {"message": "invalid body"}})
                return
            with self.lock:
                submission = self.submissions.get(submission_id)
                if submission is None:
                    self._reply(handler, 404, {"error": {"message": "not found"}})
                    return
                expected = payload.get("expected_revision", 0)
                if (
                    expected != submission.get("revision")
                    or submission.get("status") != "pending"
                ):
                    self._reply(handler, 409, {"error": {"message": "stale revision"}})
                    return
                if action == "approve":
                    if self.conflict_on_approve:
                        self._reply(handler, 409, {"error": {"message": "stale revision"}})
                        return
                    if self.approve_response is not None:
                        if self.delete_skill_on_approve:
                            self.skills.pop(submission["skill_name"], None)
                        self._reply(handler, 200, self.approve_response)
                        return
                    submission["status"] = "approved"
                    submission["revision"] = int(submission.get("revision", 0)) + 1
                    name = submission["skill_name"]
                    skill = {
                        "id": f"skill-{name}",
                        "name": name,
                        "created_by": "autolearn",
                        "updated_at": "2026-01-02T03:04:06Z",
                        **self.skills.get(name, {}),
                    }
                    self.skills[name] = skill
                    if not self.keep_pending:
                        self.submissions[submission_id] = submission
                    self._reply(
                        handler,
                        200,
                        {
                            "action": "approved",
                            "submission": dict(submission),
                            "skill": skill,
                        },
                    )
                else:
                    if self.conflict_on_reject:
                        self._reply(handler, 409, {"error": {"message": "stale revision"}})
                        return
                    submission["status"] = "rejected"
                    submission["revision"] = int(submission.get("revision", 0)) + 1
                    self._reply(
                        handler,
                        200,
                        {
                            "action": "rejected",
                            "submission": dict(submission),
                            "skill": None,
                        },
                    )
            return

        if handler.command == "GET" and path.startswith("/skill-hub/skills/"):
            name = path[len("/skill-hub/skills/") :]
            with self.lock:
                skill = self.skills.get(name)
            if skill is None:
                self._reply(handler, 404, {"error": {"message": "not found"}})
                return
            self._reply(handler, 200, {"skill": skill})
            return

        if handler.command == "POST" and "/versions/" in path and path.endswith("/restore"):
            if role != "admin":
                self._reply(handler, 403, {"error": {"message": "admin role required"}})
                return
            self._reply(handler, 200, {"skill": path.split("/")[4], "restored": True})
            return

        self._reply(handler, 404, {"error": {"message": "unknown route"}})

    def calls_for(self, method: str, *, contains: str = "", role: str | None = None) -> list[FakeCall]:
        with self.lock:
            return [
                call
                for call in self.calls
                if call.method == method
                and contains in call.path
                and (role is None or call.role == role)
            ]


def make_settings(
    hub: FakeHub,
    tmp_path: Path,
    *,
    allowlist: str = "example-skill\n",
    **overrides: str,
) -> Settings:
    allowlist_path = tmp_path / "allowlist.txt"
    allowlist_path.write_text(allowlist, encoding="utf-8")
    os.environ["APPROVER_LITELLM_ADMIN_KEY"] = ADMIN_KEY
    os.environ["APPROVER_LITELLM_SUBMITTER_KEY"] = SUBMITTER_KEY
    environ = {
        "APPROVER_LITELLM_BASE_URL": hub.url,
        "APPROVER_LITELLM_ADMIN_KEY": ADMIN_KEY,
        "APPROVER_LITELLM_SUBMITTER_KEY": SUBMITTER_KEY,
        "APPROVER_ALLOWLIST_FILE": str(allowlist_path),
        "APPROVER_STATE_FILE": str(tmp_path / "state.json"),
        **overrides,
    }
    return load_settings(environ=environ, base_dir=tmp_path)


def submission(
    submission_id: str = "sub-1",
    *,
    name: str = "example-skill",
    revision: int = 0,
    status: str = "pending",
    operation: str = "create",
    submitted_by: str = "autolearn",
    has_archive: bool = True,
    current_skill: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": submission_id,
        "skill_name": name,
        "operation": operation,
        "status": status,
        "submitted_by": submitted_by,
        "has_archive": has_archive,
        "revision": revision,
        "created_at": "2026-01-02T03:04:05Z",
        "can_edit": status == "pending",
    }
    if current_skill is not None:
        payload["base_skill_id"] = current_skill.get("id")
        payload["base_updated_at"] = current_skill.get("updated_at")
    return payload


def managed_skill(
    name: str = "example-skill",
    *,
    created_by: str = "autolearn",
    archived: bool = False,
) -> dict[str, Any]:
    return {
        "id": f"skill-{name}",
        "name": name,
        "created_by": created_by,
        "updated_at": "2026-01-02T03:04:06Z",
        "archived": archived,
    }


def symlink_zip() -> bytes:
    return build_zip(
        {
            "SKILL.md": skill_md(),
            "link": b"../outside",
        },
        modes={"link": stat.S_IFLNK | 0o777},
    )


def executable_zip() -> bytes:
    return build_zip(
        {"SKILL.md": skill_md(), "run.sh": b"#!/bin/sh\necho hello\n"},
        modes={"run.sh": 0o100755},
    )


def binary_zip() -> bytes:
    return build_zip({"SKILL.md": skill_md(), "tool.bin": b"\x7fELF" + b"\x00" * 16})
