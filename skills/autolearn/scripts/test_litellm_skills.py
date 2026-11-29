import json
import re
import sqlite3
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

import pytest

from config import ConfigError, load_config
from litellm_skills import (
    LiteLLMSkillsBackend,
    SkillsConflictError,
    SkillsHubClient,
    SkillsHubError,
    SkillNotFoundError,
    SkillProtocolError,
)
from skill_manifest import build_skill_archive, project_skill, read_skill_archive
from storage import open_skills_backend

KEY_ENV = "AUTOLEARN_LITELLM_STORAGE_KEY_HUB"
KEY = "fake-litellm-storage-key"
PRIVATE = "private synthetic skill /outside/personal"

BODY = "\n# Sample Skill\n\nKeep this body byte-for-byte.\n"
SKILL_TEXT = f"""---
name: sample-skill
description: |
  A useful skill
created_by: autolearn
created_at: "2026-01-01"
---
{BODY}"""
OTHER_TEXT = SKILL_TEXT.replace("sample-skill", "other-skill").replace("A useful skill", "Another skill")


def _skill(name, text, version="1.0.0", updated_at="2026-01-01T00:00:00+00:00"):
    return {
        "id": f"id-{name}",
        "name": name,
        "description": "A useful skill\n",
        "version": version,
        "updated_at": updated_at,
        "created_at": "2026-01-01T00:00:00+00:00",
        "created_by": "server-user",
        "approved_by": None,
        "published_by": None,
        "security_scan_passed": True,
        "visibility": "public",
        "source": {"source": "archive"},
        "download_url": f"/skill-hub/skills/{name}/archive",
        "content_url": f"/skill-hub/skills/{name}/content",
        "domain": None,
        "namespace": None,
        "keywords": ["testing"],
        "download_count": 0,
        "content": text,
        "archive": build_skill_archive(text),
        "versions": [
            {
                "id": f"version-{index}",
                "version": version,
                "description": "A useful skill\n",
                "manifest": {"name": name},
                "published_at": "2026-01-01T00:00:00+00:00",
                "published_by": "server-user",
                "content_kind": "stored_archive",
                "download_url": f"/skill-hub/skills/{name}/versions/version-{index}/archive",
                "archive": build_skill_archive(text),
            }
            for index in range(3)
        ],
    }


def _public(skill):
    return {key: value for key, value in skill.items() if key not in {"content", "archive", "versions"}}


def _multipart(content_type, body):
    boundary = re.search(r"boundary=([^;]+)", content_type or "")
    assert boundary is not None
    marker = b"--" + boundary.group(1).strip().strip('"').encode()
    fields, files = {}, {}
    for part in body.split(marker):
        part = part.strip(b"\r\n")
        if not part or part == b"--" or b"\r\n\r\n" not in part:
            continue
        head, data = part.split(b"\r\n\r\n", 1)
        if data.endswith(b"\r\n"):
            data = data[:-2]
        match = re.search(rb'name="([^"]+)"', head)
        assert match is not None
        name = match.group(1).decode()
        if b"filename=" in head:
            files[name] = data
        else:
            fields[name] = data.decode()
    return fields, files


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def handle_request(self):
        target = urlsplit(self.path)
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        path = unquote(target.path)
        query = parse_qs(target.query)
        self.server.calls.append((self.command, path, query, dict(self.headers), body))
        if self.headers.get("Authorization") != f"Bearer {KEY}":
            self._send(401, {"error": {"message": PRIVATE}})
            return
        if self.server.fail_once:
            method, expected, status = self.server.fail_once[0]
            if (self.command, path) == (method, expected):
                self.server.fail_once.pop(0)
                headers = {"Retry-After": "0"} if status == 429 else {}
                self._send(status, {"error": {"message": PRIVATE}}, headers=headers)
                return
        status, payload, content_type, headers = self.server.dispatch(
            self.command, path, query, body, dict(self.headers)
        )
        self._send(status, payload, content_type=content_type, headers=headers)

    def _send(self, status, payload, *, content_type="application/json", headers=None):
        if isinstance(payload, (dict, list)):
            payload = json.dumps(payload).encode()
        elif isinstance(payload, str):
            payload = payload.encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(payload)

    do_GET = do_POST = do_PUT = do_DELETE = handle_request


class Proxy(ThreadingHTTPServer):
    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.skills = {
            "sample-skill": _skill("sample-skill", SKILL_TEXT),
            "other-skill": _skill("other-skill", OTHER_TEXT, version="2.0.0"),
            "third-skill": _skill("third-skill", SKILL_TEXT.replace("sample-skill", "third-skill")),
        }
        self.submissions = {
            "sub-1": self._submission("sub-1", "sample-skill", 0),
            "sub-2": self._submission("sub-2", "other-skill", 2),
        }
        self.calls = []
        self.fail_once = []
        self.pending = False
        self.conflict = False
        self.bad_etag = False
        self.no_etag = False
        self.version_pages = None
        self.last_upload = None

    @staticmethod
    def _submission(submission_id, name, revision):
        return {
            "id": submission_id,
            "skill_name": name,
            "operation": "update",
            "status": "pending_review",
            "proposal": {"name": name, "description": "A useful skill\n", "version": "1.1.0"},
            "has_archive": True,
            "submitted_by": "server-user",
            "created_at": "2026-01-01T00:00:00+00:00",
            "base_skill_id": f"id-{name}",
            "base_updated_at": "2026-01-01T00:00:00+00:00",
            "reviewed_by": None,
            "reviewed_at": None,
            "rejection_reason": None,
            "revision": revision,
            "can_edit": True,
        }

    def _bump(self):
        self.tick = getattr(self, "tick", 0) + 1
        return f"2026-02-{1 + self.tick:02d}T00:00:00+00:00"

    def _pending_response(self, name, operation):
        submission_id = f"sub-upload-{len(self.submissions) + 1}"
        self.submissions[submission_id] = self._submission(submission_id, name, 0) | {"operation": operation}
        return {
            "status": "pending_review",
            "action": "submitted",
            "submission_id": submission_id,
            "proposal": {"name": name, "description": "A useful skill\n", "version": "1.1.0"},
        }

    def _apply(self, name, archive, fields, *, updating):
        content = read_skill_archive(archive)
        existing = self.skills.get(name)
        if self.conflict:
            return 409, {"error": {"message": "stale"}}, "application/json", {}
        if updating and "expected_updated_at" in fields and fields["expected_updated_at"] != existing["updated_at"]:
            return 409, {"error": {"message": "stale"}}, "application/json", {}
        if not updating and existing is not None:
            return 409, {"error": {"message": "exists"}}, "application/json", {}
        updated_at = self._bump()
        if existing is None:
            existing = _skill(name, content, version=fields.get("version") or "0.1.0", updated_at=updated_at)
            self.skills[name] = existing
        else:
            existing.update(content=content, archive=archive, updated_at=updated_at)
            if fields.get("version"):
                existing["version"] = fields["version"]
        return None

    def dispatch(self, method, path, query, body, request_headers):
        def one(key, default=None):
            values = query.get(key)
            return default if not values else values[0]

        if method == "GET" and path == "/skill-hub/skills":
            needle = one("query", "").casefold()
            tag = one("tag", "").casefold()
            allowed = [
                skill
                for skill in self.skills.values()
                if needle in f"{skill['name']} {skill['description']}".casefold()
                and (not tag or tag in skill["keywords"])
            ]
            allowed.sort(key=lambda item: item["name"])
            offset, limit = int(one("offset", 0)), int(one("limit", 50))
            page = allowed[offset : offset + limit]
            return (
                200,
                {
                    "skills": [_public(skill) for skill in page],
                    "count": len(allowed),
                    "next_offset": offset + limit if offset + limit < len(allowed) else None,
                    "tags": ["testing"],
                },
                "application/json",
                {},
            )
        if method == "GET" and path == "/skill-hub/submissions":
            status = one("status")
            rows = [row for row in self.submissions.values() if status is None or row["status"] == status]
            offset, limit = int(one("offset", 0)), int(one("limit", 20))
            page = rows[offset : offset + limit]
            return (
                200,
                {
                    "submissions": page,
                    "count": len(page),
                    "has_more": offset + len(page) < len(rows),
                },
                "application/json",
                {},
            )
        if method == "POST" and path == "/skill-hub/skills/upload":
            fields, files = _multipart(request_headers.get("Content-Type", ""), body)
            archive = files["file"]
            self.last_upload = (fields, archive)
            name = read_skill_archive(archive).split("name: ", 1)[1].split("\n", 1)[0]
            if self.pending:
                return 200, self._pending_response(name, "create"), "application/json", {}
            error = self._apply(name, archive, fields, updating=False)
            if error:
                return error
            return 200, _public(self.skills[name]), "application/json", {}
        if method == "PUT" and path.endswith("/upload") and path.startswith("/skill-hub/skills/"):
            name = path.split("/")[3]
            fields, files = _multipart(request_headers.get("Content-Type", ""), body)
            archive = files["file"]
            self.last_upload = (fields, archive)
            if self.pending:
                return 200, self._pending_response(name, "update"), "application/json", {}
            error = self._apply(name, archive, fields, updating=True)
            if error:
                return error
            return 200, _public(self.skills[name]), "application/json", {}
        if method == "PUT" and path.startswith("/skill-hub/skills/") and "/" not in path[18:]:
            name = path.split("/")[3]
            fields = json.loads(body or b"{}")
            existing = self.skills.get(name)
            if existing is None:
                return 404, {}, "application/json", {}
            if fields.get("expected_updated_at") != existing["updated_at"]:
                return 409, {}, "application/json", {}
            if "version" in fields:
                existing["version"] = fields["version"]
            if "description" in fields:
                existing["description"] = fields["description"]
            existing["updated_at"] = self._bump()
            return 200, _public(existing), "application/json", {}
        if method == "POST" and path.startswith("/skill-hub/skills/") and path.endswith("/restore"):
            parts = path[len("/skill-hub/skills/") :].split("/")
            skill = self.skills.get(parts[0])
            fields = json.loads(body or b"{}")
            if skill is None:
                return 404, {}, "application/json", {}
            if (
                fields.get("expected_skill_id") != skill["id"]
                or fields.get("expected_updated_at") != skill["updated_at"]
            ):
                return 409, {}, "application/json", {}
            return 200, _public(skill), "application/json", {}
        if method == "POST" and path.startswith("/skill-hub/skills/") and path.endswith(("/publish", "/unpublish")):
            name = path.split("/")[3]
            return 200, _public(self.skills[name]), "application/json", {}
        if method == "DELETE" and path.startswith("/skill-hub/skills/"):
            name = path.split("/")[3]
            self.skills.pop(name, None)
            return 204, b"", "application/json", {}
        if method == "GET" and path.startswith("/skill-hub/skills/"):
            parts = path[len("/skill-hub/skills/") :].split("/")
            name = parts[0]
            skill = self.skills.get(name)
            if skill is None:
                return 404, {}, "application/json", {}
            if len(parts) == 1:
                return 200, _public(skill), "application/json", {}
            if parts[1] == "content":
                return 200, skill["content"], "text/markdown", {"Cache-Control": "private, no-store"}
            if parts[1] == "archive":
                if one("digest") is not None and one("digest") != _etag(skill["archive"]):
                    return 404, {}, "application/json", {}
                etag = '"' + arch_digest(skill["archive"]) + '"'
                if self.bad_etag:
                    etag = '"sha256:wrong"'
                return 200, skill["archive"], "application/zip", {} if self.no_etag else {"ETag": etag}
            if parts[1] == "downloads":
                return 200, {"downloads": []}, "application/json", {}
            if parts[1] == "versions":
                if len(parts) == 2:
                    offset, limit = int(one("offset", 0)), int(one("limit", 20))
                    if self.version_pages is not None:
                        return 200, self.version_pages(offset), "application/json", {}
                    versions = skill["versions"]
                    page = versions[offset : offset + limit]
                    return (
                        200,
                        {
                            "versions": [{key: value for key, value in item.items() if key != "archive"} for item in page],
                            "next_offset": offset + limit if offset + limit < len(versions) else None,
                        },
                        "application/json",
                        {},
                    )
                version = next((item for item in skill["versions"] if item["id"] == parts[2]), None)
                if version is None:
                    return 404, {}, "application/json", {}
                if len(parts) == 3:
                    return 200, {key: value for key, value in version.items() if key != "archive"}, "application/json", {}
                if len(parts) == 4 and parts[3] == "archive":
                    etag = '"' + arch_digest(version["archive"]) + '"'
                    if self.bad_etag:
                        etag = '"sha256:wrong"'
                    return 200, version["archive"], "application/zip", {} if self.no_etag else {"ETag": etag}
        if method == "GET" and path.startswith("/skill-hub/submissions/"):
            parts = path[len("/skill-hub/submissions/") :].split("/")
            submission = self.submissions.get(parts[0])
            if submission is None:
                return 404, {}, "application/json", {}
            if len(parts) == 1:
                return 200, {"submission": submission, "current_skill": self.skills.get(submission["skill_name"]) and _public(self.skills[submission["skill_name"]])}, "application/json", {}
            if len(parts) == 2 and parts[1] == "archive":
                skill = self.skills.get(submission["skill_name"])
                archive = skill["archive"]
                return 200, archive, "application/zip", {"ETag": '"' + arch_digest(archive) + '"'}
        if method == "PUT" and path.startswith("/skill-hub/submissions/"):
            parts = path[len("/skill-hub/submissions/") :].split("/")
            submission = self.submissions.get(parts[0])
            if submission is None:
                return 404, {}, "application/json", {}
            fields = json.loads(body or b"{}") if not path.endswith("/upload") else _multipart(request_headers.get("Content-Type", ""), body)[0]
            revision = int(fields.get("expected_revision", -1))
            if revision != submission["revision"]:
                return 409, {}, "application/json", {}
            if len(parts) == 1:
                return 200, submission, "application/json", {}
            if parts[1] == "withdraw":
                submission["status"] = "withdrawn"
                submission["revision"] += 1
                return 200, submission, "application/json", {}
            if parts[1] in ("approve", "reject"):
                submission["revision"] += 1
                return (
                    200,
                    {
                        "status": "success",
                        "action": "approved" if parts[1] == "approve" else "rejected",
                        "submission": submission,
                        "skill": None,
                    },
                    "application/json",
                    {},
                )
            if parts[1] == "upload":
                return 200, submission, "application/json", {}
        return 404, {}, "application/json", {}


def arch_digest(data):
    import hashlib

    return "sha256:" + hashlib.sha256(data).hexdigest()


def _etag(data):
    return arch_digest(data)


@pytest.fixture
def hub(tmp_path, monkeypatch):
    proxy = Proxy()
    thread = threading.Thread(target=proxy.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    origin = f"http://127.0.0.1:{proxy.server_port}"
    monkeypatch.setenv(KEY_ENV, KEY)
    config = load_config(
        tmp_path,
        environ={
            "AUTOLEARN_SKILLS_BACKEND": "litellm",
            "AUTOLEARN_LITELLM_BASE_URL": origin,
            "AUTOLEARN_LITELLM_STORAGE_KEY_REF": f"env:{KEY_ENV}",
            "AUTOLEARN_LITELLM_BACKOFF_INITIAL_SECONDS": "0",
        },
    )
    clients = []
    backends = []

    def client(**kwargs):
        value = SkillsHubClient(config, **kwargs)
        clients.append(value)
        return value

    def backend(**kwargs):
        value = LiteLLMSkillsBackend(
            config, tmp_path / "skills", tmp_path / "skills" / ".archive",
            tmp_path / "skills" / ".usage.json", **kwargs,
        )
        backends.append(value)
        return value

    try:
        yield proxy, config, client, backend
    finally:
        for value in clients + backends:
            value.close()
        proxy.shutdown()
        proxy.server_close()


def test_list_skills_walks_its_own_cursor_and_never_uses_the_v1_prefix(hub):
    proxy, _config, client, _backend = hub
    skills = client().list_skills(page_size=2)
    assert [skill["name"] for skill in skills] == ["other-skill", "sample-skill", "third-skill"]
    calls = [call for call in proxy.calls if call[1] == "/skill-hub/skills"]
    assert len(calls) == 2
    assert [call[2]["offset"][0] for call in calls] == ["0", "2"]
    assert all(call[1].startswith("/skill-hub/") for call in calls)


def test_list_submissions_uses_offset_plus_page_length_not_next_offset(hub):
    proxy, _config, client, _backend = hub
    submissions = client().list_submissions(page_size=1)
    assert [item["id"] for item in submissions] == ["sub-1", "sub-2"]
    calls = [call for call in proxy.calls if call[1] == "/skill-hub/submissions"]
    assert [call[2]["offset"][0] for call in calls] == ["0", "1"]


def test_duplicate_submission_ids_are_a_protocol_error(hub):
    proxy, _config, client, _backend = hub
    original = proxy.dispatch

    def repeated(method, path, query, body, request_headers):
        status, payload, content_type, headers = original(method, path, query, body, request_headers)
        if path == "/skill-hub/submissions":
            payload = dict(payload)
            payload["submissions"] = [payload["submissions"][0], payload["submissions"][0]]
            payload["has_more"] = True
        return status, payload, content_type, headers

    proxy.dispatch = repeated
    with pytest.raises(SkillProtocolError, match="repeated"):
        client().list_submissions(page_size=2)


def test_upload_builds_a_deterministic_markdown_archive(hub):
    proxy, _config, client, _backend = hub
    proxy.pending = True
    archive = build_skill_archive(SKILL_TEXT, expected_name="sample-skill")
    result = client().upload_skill(archive, version="1.2.3")
    assert result["status"] == "pending_review"
    fields, uploaded = proxy.last_upload
    assert fields["version"] == "1.2.3"
    assert uploaded == archive
    assert read_skill_archive(uploaded) == project_skill(SKILL_TEXT)


def test_pending_create_keeps_local_authoring_and_install_roots_untouched(hub, tmp_path):
    proxy, _config, _client, backend = hub
    proxy.pending = True
    value = backend()
    value.create("new-skill", SKILL_TEXT.replace("sample-skill", "new-skill"))
    assert value.last_mutation["submission_id"]
    assert not (tmp_path / "skills" / "new-skill").exists()
    assert not (tmp_path / "skills" / ".archive").exists()
    assert not value.usage_file.exists()


def test_create_collision_is_a_file_exists_error(hub):
    _proxy, _config, _client, backend = hub
    with pytest.raises(FileExistsError):
        backend().create("sample-skill", SKILL_TEXT)


def test_replace_sends_the_read_revision_and_a_conflict_never_overwrites(hub):
    proxy, _config, _client, backend = hub
    value = backend()
    value.save_usage({"sample-skill": {"created_by": "autolearn"}})
    original = proxy.skills["sample-skill"]["content"]
    value.replace("sample-skill", SKILL_TEXT.replace("Keep this body", "Updated body"))
    put = next(call for call in proxy.calls if call[0] == "PUT" and call[1].endswith("/upload"))
    parsed = _multipart(put[3]["Content-Type"], put[4])
    assert parsed[0]["expected_updated_at"] == "2026-01-01T00:00:00+00:00"
    assert proxy.skills["sample-skill"]["content"] != original

    proxy.skills["sample-skill"]["updated_at"] = "2026-03-01T00:00:00+00:00"
    proxy.conflict = True
    with pytest.raises(SkillsConflictError, match="reload"):
        value.replace("sample-skill", SKILL_TEXT.replace("Keep this body", "Blind overwrite"))
    assert "Blind overwrite" not in proxy.skills["sample-skill"]["content"]


def test_read_and_missing_skill(hub):
    _proxy, _config, _client, backend = hub
    value = backend()
    value.save_usage({
        "sample-skill": {"created_by": "autolearn"},
        "missing-skill": {"created_by": "autolearn"},
    })
    assert value.read("sample-skill") == SKILL_TEXT
    with pytest.raises(FileNotFoundError):
        value.read("missing-skill")


def test_versions_paginate_and_archives_match_their_etag(hub):
    proxy, _config, client, _backend = hub
    value = client()
    versions = value.versions("sample-skill", page_size=2)
    assert [version["id"] for version in versions] == ["version-0", "version-1", "version-2"]
    archive = value.version_archive("sample-skill", "version-1")
    assert archive.digest == arch_digest(archive.body)
    assert archive.etag == '"' + archive.digest + '"'
    proxy.bad_etag = True
    with pytest.raises(SkillProtocolError, match="ETag"):
        value.version_archive("sample-skill", "version-1")


def test_version_pagination_guards_repeats_empty_pages_and_bad_shapes(hub):
    proxy, _config, client, _backend = hub
    value = client()
    cases = (
        (lambda offset: {"versions": [{"id": "version-0"}], "next_offset": 0}, "did not advance"),
        (
            lambda offset: {"versions": [{"id": "version-0"}], "next_offset": offset + 1},
            "repeated an id",
        ),
        (lambda offset: {"versions": [], "next_offset": 1}, "advanced on an empty page"),
        (lambda offset: {"versions": None, "next_offset": None}, "missing 'versions'"),
    )
    for pages, message in cases:
        proxy.version_pages = pages
        with pytest.raises(SkillProtocolError, match=message):
            value.versions("sample-skill", page_size=1)

def test_downloads_and_invalid_utf8_content_are_typed(hub):
    proxy, _config, client, _backend = hub
    value = client()
    assert value.downloads("sample-skill") == {"downloads": []}
    proxy.skills["sample-skill"]["content"] = b"\xff\xfe\x00binary"
    with pytest.raises(SkillProtocolError, match="UTF-8"):
        value.content("sample-skill")

def test_archive_without_a_digest_etag_fails_closed(hub):
    proxy, _config, client, _backend = hub
    value = client()
    proxy.no_etag = True
    with pytest.raises(SkillProtocolError, match="missing its digest ETag"):
        value.download_archive("sample-skill")
    with pytest.raises(SkillProtocolError, match="missing its digest ETag"):
        value.version_archive("sample-skill", "version-1")

def test_submission_edits_and_archive_replacement_bind_the_revision(hub):
    proxy, _config, client, _backend = hub
    value = client()
    edited = value.edit_submission("sub-1", expected_revision=0, version="1.1.0", description="Edited")
    assert edited["revision"] == 0
    call = next(call for call in proxy.calls
                if call[0] == "PUT" and call[1] == "/skill-hub/submissions/sub-1")
    assert json.loads(call[4]) == {"expected_revision": 0, "version": "1.1.0", "description": "Edited"}
    with pytest.raises(SkillsConflictError):
        value.edit_submission("sub-1", expected_revision=7, description="stale")

    archive = build_skill_archive(SKILL_TEXT)
    replaced = value.replace_submission_archive("sub-1", archive, expected_revision=0, version="1.2.0")
    assert replaced["id"] == "sub-1"
    upload = next(call for call in proxy.calls if call[0] == "PUT" and call[1].endswith("/upload"))
    fields, files = _multipart(upload[3]["Content-Type"], upload[4])
    assert fields == {"expected_revision": "0", "version": "1.2.0"}
    assert files["file"] == archive
    with pytest.raises(SkillsConflictError):
        value.replace_submission_archive("sub-1", archive, expected_revision=9)

def test_multipart_fields_reject_header_injection_before_sending(hub):
    proxy, _config, client, _backend = hub
    value = client()
    archive = build_skill_archive(SKILL_TEXT)
    for version in ("1.0.0\r\nX-Injected: yes", "1.0.0\nX-Injected: yes"):
        with pytest.raises(ValueError, match="single-line"):
            value.upload_skill(archive, version=version)
    with pytest.raises(ValueError, match="single-line"):
        value.replace_skill(
            "sample-skill", archive, expected_updated_at="2026-01-01T00:00:00+00:00\r\nX-Injected: yes"
        )
    assert proxy.calls == []

def test_download_with_a_digest_filter_and_archive_validation(hub):
    proxy, _config, client, _backend = hub
    value = client()
    archive = value.download_archive("sample-skill")
    assert archive.digest == arch_digest(archive.body)
    with pytest.raises(SkillNotFoundError):
        value.download_archive("sample-skill", digest="sha256:" + "0" * 64)


def test_archive_is_local_only_and_never_calls_an_admin_route(hub):
    proxy, _config, _client, backend = hub
    value = backend()
    value.save_usage({"sample-skill": {"created_by": "autolearn"}})
    value.archive("sample-skill")
    assert value.last_mutation == {"status": "archived_locally"}
    assert not [call for call in proxy.calls if call[0] != "GET"]


def test_manual_skills_are_never_published_or_replaced(hub):
    proxy, _config, _client, backend = hub
    value = backend()
    value.save_usage({"sample-skill": {"created_by": "tracked-manual"}})
    with pytest.raises(ConfigError, match="only skills created by autolearn"):
        value.replace("sample-skill", SKILL_TEXT)
    assert not [call for call in proxy.calls if call[0] == "PUT"]


def test_admin_routes_are_refused_without_the_isolated_flag(hub):
    proxy, _config, client, _backend = hub
    value = client()
    for action in (
        lambda: value.publish_skill("sample-skill"),
        lambda: value.unpublish_skill("sample-skill"),
        lambda: value.delete_skill("sample-skill"),
        lambda: value.approve_submission("sub-1", expected_revision=0),
        lambda: value.reject_submission("sub-1", expected_revision=0),
        lambda: value.restore_version(
            "sample-skill", "version-0", expected_skill_id="id-sample-skill", expected_updated_at=None
        ),
    ):
        with pytest.raises(ConfigError, match="isolated admin approver"):
            action()
    assert not proxy.calls


def test_admin_approval_sends_the_exact_reviewed_revision(hub):
    proxy, _config, client, _backend = hub
    value = client(allow_admin_routes=True)
    result = value.approve_submission("sub-2", expected_revision=2)
    assert result["action"] == "approved"
    call = next(call for call in proxy.calls if call[1].endswith("/approve"))
    assert json.loads(call[4]) == {"expected_revision": 2}


def test_withdraw_sends_the_revision_and_stale_revisions_conflict(hub):
    _proxy, _config, client, _backend = hub
    value = client()
    withdrawn = value.withdraw_submission("sub-1", expected_revision=0)
    assert withdrawn["status"] == "withdrawn"
    with pytest.raises(SkillsConflictError):
        value.withdraw_submission("sub-1", expected_revision=0)


def test_metadata_edit_is_revision_checked(hub):
    proxy, _config, client, _backend = hub
    value = client()
    updated = value.edit_metadata(
        "sample-skill",
        expected_updated_at="2026-01-01T00:00:00+00:00",
        description="Updated description",
    )
    assert updated["description"] == "Updated description"
    assert proxy.skills["sample-skill"]["description"] == "Updated description"
    with pytest.raises(SkillsConflictError):
        value.edit_metadata(
            "sample-skill",
            expected_updated_at="2026-01-01T00:00:00+00:00",
            description="Stale overwrite",
        )


def test_admin_reject_records_the_reason_and_exact_revision(hub):
    proxy, _config, client, _backend = hub
    value = client(allow_admin_routes=True)
    result = value.reject_submission("sub-1", expected_revision=0, reason="needs a verify section")
    assert result["action"] == "rejected"
    call = next(call for call in proxy.calls if call[1].endswith("/reject"))
    assert json.loads(call[4]) == {"expected_revision": 0, "reason": "needs a verify section"}


def test_admin_restore_binds_the_exact_base_and_version(hub):
    proxy, _config, client, _backend = hub
    value = client(allow_admin_routes=True)
    result = value.restore_version(
        "sample-skill",
        "version-1",
        expected_skill_id="id-sample-skill",
        expected_updated_at="2026-01-01T00:00:00+00:00",
        version="2.0.0",
    )
    assert result["name"] == "sample-skill"
    call = next(call for call in proxy.calls if call[1].endswith("/restore"))
    assert json.loads(call[4]) == {
        "expected_skill_id": "id-sample-skill",
        "expected_updated_at": "2026-01-01T00:00:00+00:00",
        "version": "2.0.0",
    }


def test_get_retries_429_but_an_upload_does_not(hub):
    proxy, _config, client, _backend = hub
    proxy.fail_once = [("GET", "/skill-hub/skills", 429)]
    assert client().list_skills(page_size=50)
    assert len([call for call in proxy.calls if call[1] == "/skill-hub/skills"]) == 2

    proxy.calls.clear()
    proxy.fail_once = [("POST", "/skill-hub/skills/upload", 429)]
    with pytest.raises(SkillsHubError, match="rate limit") as error:
        client().upload_skill(build_skill_archive(SKILL_TEXT))
    assert error.value.status == 429
    assert len([call for call in proxy.calls if call[1] == "/skill-hub/skills/upload"]) == 1


def test_errors_never_log_the_key_or_a_skill_name(hub, caplog):
    proxy, _config, client, _backend = hub
    caplog.set_level("DEBUG")
    client().list_skills()
    assert KEY not in caplog.text
    assert "sample-skill" not in caplog.text
    assert PRIVATE not in caplog.text


def run_cli(home, port, *args):
    env = {
        "AUTOLEARN_HOME": str(home),
        "AGENTS_SKILLS_DIR": str(home / "discovery"),
        "HOME": str(home),
        "AUTOLEARN_SKILLS_BACKEND": "litellm",
        "AUTOLEARN_LITELLM_BASE_URL": f"http://127.0.0.1:{port}",
        "AUTOLEARN_LITELLM_STORAGE_KEY_REF": f"env:{KEY_ENV}",
        KEY_ENV: KEY,
    }
    return subprocess.run(
        [sys.executable, str(Path(__file__).with_name("autolearn.py")), *args],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_cli_remote_create_reports_review_and_writes_no_local_skill(hub, tmp_path):
    proxy, _config, _client, _backend = hub
    proxy.pending = True
    evidence = "run the project test suite before committing changes"
    persona = tmp_path / "personas" / "default"
    persona.mkdir(parents=True)
    conn = sqlite3.connect(persona / "search.db")
    conn.execute(
        "CREATE TABLE session_text_content("
        "rowid INTEGER PRIMARY KEY, session_id TEXT NOT NULL, message_id TEXT NOT NULL, "
        "role TEXT NOT NULL, text TEXT NOT NULL, project TEXT NOT NULL DEFAULT '', "
        "timestamp INTEGER NOT NULL);"
    )
    for i in range(3):
        conn.execute(
            "INSERT INTO session_text_content(rowid, session_id, message_id, role, text, project, timestamp) "
            "VALUES (?,?,?,?,?,?,?)",
            [i, f"s{i}", f"s{i}-m0", "user", evidence, "", i],
        )
    conn.commit()
    conn.close()
    result = run_cli(tmp_path, proxy.server_port, "skill", "create", "Remote Skill",
                     "Description", "--recurrence-evidence", evidence)
    assert result.returncode == 0, result.stderr
    assert "Submitted skill for review: remote-skill" in result.stdout
    skill_dir = tmp_path / "personas" / "default" / "skills" / "remote-skill"
    assert not (skill_dir / "SKILL.md").exists()
    assert not (tmp_path / "discovery" / "remote-skill").exists()
    usage = json.loads((tmp_path / "personas" / "default" / "skills" / ".usage.json").read_text())
    assert usage["remote-skill"]["created_by"] == "autolearn"
