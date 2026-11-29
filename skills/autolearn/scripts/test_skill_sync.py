"""Tests for A10 managed skill synchronization.

The fake hub is a local HTTP server so the real ``SkillsHubClient`` and
transport pagination/ETag handling are exercised; the archives are synthetic
ZIPs built by the production manifest builder.
"""

import io
import json
import os
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

import pytest

import skill_sync
from config import ConfigError, load_config
from skill_manifest import archive_digest, build_skill_archive, read_skill_archive
from skill_sync import SyncPaths, run_sync, run_sync_locked

KEY_ENV = "AUTOLEARN_LITELLM_STORAGE_KEY_SYNC"
KEY = "synthetic-sync-storage-key-never-logged"
PRIVATE = "private payload that must never leak"


def _manifest(name: str, body: str = "Body.") -> str:
    return (
        "---\n"
        f"name: {name}\n"
        "description: A synthetic managed skill\n"
        "created_by: autolearn\n"
        'created_at: "2026-01-01"\n'
        "---\n"
        f"\n# {name}\n\n{body}\n"
    )


def _raw_archive(name: str, text: str) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("SKILL.md", text)
    return buffer.getvalue()


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        target = urlsplit(self.path)
        path = unquote(target.path)
        query = parse_qs(target.query)
        self.server.calls.append((self.command, path, query, dict(self.headers)))
        if self.headers.get("Authorization") != f"Bearer {KEY}":
            self._send(401, {"error": {"message": PRIVATE}})
            return
        if self.server.offline:
            self._send(503, {"error": {"message": PRIVATE}})
            return

        if path == "/skill-hub/skills":
            offset = int(query.get("offset", ["0"])[0])
            limit = min(int(query.get("limit", ["50"])[0]), self.server.page_size)
            rows = [self.server.public(name) for name in sorted(self.server.skills)]
            if self.server.strip_list_digest:
                for row in rows:
                    row.pop("digest", None)
            page = rows[offset : offset + limit]
            nxt = offset + len(page) if offset + len(page) < len(rows) else None
            self._send(200, {"skills": page, "count": len(rows), "next_offset": nxt, "tags": []})
            return

        prefix = "/skill-hub/skills/"
        if path.startswith(prefix) and path.endswith("/archive"):
            name = path[len(prefix) : -len("/archive")]
            skill = self.server.skills.get(name)
            if skill is None:
                self._send(404, {"error": {"message": PRIVATE}})
                return
            if self.server.fail_archive is not None:
                status = self.server.fail_archive
                self.server.fail_archive = None
                self._send(status, {"error": {"message": PRIVATE}}, headers={"Retry-After": "0"})
                return
            digest = query.get("digest", [None])[0]
            if digest is not None and not self.server.ignore_digest and digest != skill["digest"]:
                self._send(404, {"error": {"message": PRIVATE}})
                return
            etag = '"' + skill["digest"] + '"'
            if self.server.bad_etag:
                etag = '"sha256:not-the-body"'
            self._send(200, skill["archive"], content_type="application/zip", headers={"ETag": etag})
            return

        if path.startswith(prefix):
            name = path[len(prefix) :]
            skill = self.server.skills.get(name)
            if skill is not None and "/" not in name:
                self._send(200, self.server.public(name))
                return

        self._send(404, {"error": {"message": PRIVATE}})

    def _send(self, status, payload, *, content_type="application/json", headers=None):
        body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)


class FakeHub(ThreadingHTTPServer):
    def __init__(self):
        super().__init__(("127.0.0.1", 0), _Handler)
        self.skills = {}
        self.calls = []
        self.page_size = 50
        self.offline = False
        self.fail_archive = None
        self.ignore_digest = False
        self.bad_etag = False
        self.strip_list_digest = False

    def add(self, name, text=None, *, version="1.0.0", updated_at="2026-01-01T00:00:00+00:00", **fields):
        text = text if text is not None else _manifest(name)
        archive = build_skill_archive(text)
        skill = {
            "id": f"id-{name}",
            "name": name,
            "description": "A synthetic managed skill",
            "version": version,
            "updated_at": updated_at,
            "visibility": "public",
            "digest": archive_digest(archive),
            "archive": archive,
            "text": read_skill_archive(archive, expected_name=name),
        }
        skill.update(fields)
        self.skills[name] = skill
        return skill

    def public(self, name):
        skill = self.skills[name]
        return {key: value for key, value in skill.items() if key not in {"archive", "text"}}

    def archive_calls(self, name=None):
        calls = [call for call in self.calls if call[1].endswith("/archive")]
        if name is not None:
            calls = [call for call in calls if call[1] == f"/skill-hub/skills/{name}/archive"]
        return calls


@pytest.fixture
def hub(tmp_path, monkeypatch):
    proxy = FakeHub()
    thread = threading.Thread(target=proxy.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    monkeypatch.setenv(KEY_ENV, KEY)
    monkeypatch.delenv("AUTOLEARN_SYNC_API_KEY", raising=False)
    config = load_config(
        tmp_path,
        environ={
            "AUTOLEARN_SKILLS_BACKEND": "litellm",
            "AUTOLEARN_LITELLM_BASE_URL": f"http://127.0.0.1:{proxy.server_port}",
            "AUTOLEARN_LITELLM_STORAGE_KEY_REF": f"env:{KEY_ENV}",
            "AUTOLEARN_LITELLM_MAX_RETRIES": "0",
            "AUTOLEARN_LITELLM_BACKOFF_INITIAL_SECONDS": "0",
        },
    )
    try:
        yield proxy, config
    finally:
        proxy.shutdown()
        proxy.server_close()


def _paths(tmp_path: Path) -> SyncPaths:
    return SyncPaths.for_persona(tmp_path / "personas" / "default", tmp_path / "discovery")


def _seed_usage(paths: SyncPaths, name: str, *, created_by="autolearn", **fields) -> None:
    paths.skills_dir.mkdir(parents=True, exist_ok=True)
    usage = {}
    if paths.usage_file.exists():
        usage = json.loads(paths.usage_file.read_text())
    usage[name] = {"created_by": created_by, "created_at": "2026-01-01", "state": "active", **fields}
    paths.usage_file.write_text(json.dumps(usage))


def _seed_manual_skill(paths: SyncPaths, name: str, text: str) -> None:
    _seed_usage(paths, name, created_by="tracked-manual")
    directory = paths.skills_dir / name
    directory.mkdir(parents=True)
    (directory / "SKILL.md").write_text(text)


def _read_state(paths: SyncPaths) -> dict:
    return json.loads(paths.state_file.read_text())


def _run(config, paths, **kwargs):
    kwargs.setdefault("persona", "default")
    kwargs.setdefault("project", "global")
    return run_sync(config, paths, **kwargs)


def test_first_download_installs_and_links(hub, tmp_path):
    proxy, config = hub
    proxy.add("first-skill")
    paths = _paths(tmp_path)
    _seed_usage(paths, "first-skill")

    report = _run(config, paths)

    assert report.exit_code == 0
    assert [entry.action for entry in report.entries] == ["installed"], report.entries
    installed = paths.skills_dir / "first-skill" / "SKILL.md"
    assert installed.read_text() == proxy.skills["first-skill"]["text"], (
        installed.read_text(), proxy.skills["first-skill"]["text"])
    link = paths.discovery_dir / "first-skill"
    assert link.is_symlink() and link.resolve() == (paths.skills_dir / "first-skill").resolve()
    state = _read_state(paths)
    assert state["skills"]["first-skill"]["digest"] == proxy.skills["first-skill"]["digest"], (
        state["skills"]["first-skill"], proxy.skills["first-skill"]["digest"])
    assert state["skills"]["first-skill"]["last_good"]["path"].endswith("/skills/first-skill")
    usage = json.loads(paths.usage_file.read_text())
    assert usage["first-skill"]["created_by"] == "autolearn"
    assert usage["first-skill"]["synced_digest"] == proxy.skills["first-skill"]["digest"]
    assert (list(paths.skills_dir.glob(".sync-*.tmp")) + list(paths.skills_dir.glob(".sync-*.old"))) == []
    assert all(call[0] == "GET" for call in proxy.calls)


def test_unchanged_run_is_a_noop_without_download(hub, tmp_path):
    proxy, config = hub
    proxy.add("steady-skill")
    paths = _paths(tmp_path)
    _seed_usage(paths, "steady-skill")
    _run(config, paths)
    downloads = len(proxy.archive_calls("steady-skill"))

    report = _run(config, paths)

    assert [entry.action for entry in report.entries] == ["unchanged"], report.entries
    assert len(proxy.archive_calls("steady-skill")) == downloads
    assert report.exit_code == 0


def test_detail_metadata_supplies_missing_list_digest(hub, tmp_path):
    proxy, config = hub
    proxy.add("detail-skill")
    proxy.strip_list_digest = True
    paths = _paths(tmp_path)
    _seed_usage(paths, "detail-skill")

    report = _run(config, paths)

    assert [entry.action for entry in report.entries] == ["installed"], report.entries
    assert any(call[1] == "/skill-hub/skills/detail-skill" for call in proxy.calls)
    assert _read_state(paths)["skills"]["detail-skill"]["digest"] == proxy.skills["detail-skill"]["digest"]

    downloads = len(proxy.archive_calls("detail-skill"))
    report = _run(config, paths)
    assert [entry.action for entry in report.entries] == ["unchanged"], report.entries
    assert len(proxy.archive_calls("detail-skill")) == downloads


def test_unchanged_metadata_with_changed_content_digest_updates(hub, tmp_path):
    proxy, config = hub
    proxy.add("moving-skill", version="1.0.0")
    paths = _paths(tmp_path)
    _seed_usage(paths, "moving-skill")
    _run(config, paths)

    proxy.add("moving-skill", _manifest("moving-skill", "New body."), version="2.0.0",
              updated_at="2026-02-01T00:00:00+00:00")
    report = _run(config, paths)

    assert [entry.action for entry in report.entries] == ["updated"], report.entries
    assert (paths.skills_dir / "moving-skill" / "SKILL.md").read_text() == proxy.skills["moving-skill"]["text"]
    assert _read_state(paths)["skills"]["moving-skill"]["version"] == "2.0.0"
    assert (list(paths.skills_dir.glob(".sync-*.tmp")) + list(paths.skills_dir.glob(".sync-*.old"))) == []


def test_new_revision_with_same_content_is_metadata_only(hub, tmp_path):
    proxy, config = hub
    proxy.add("same-skill")
    paths = _paths(tmp_path)
    _seed_usage(paths, "same-skill")
    _run(config, paths)
    before = (paths.skills_dir / "same-skill" / "SKILL.md").stat().st_ino

    proxy.add("same-skill", version="1.0.1", updated_at="2026-03-01T00:00:00+00:00")
    report = _run(config, paths)

    assert [entry.action for entry in report.entries] == ["metadata"], report.entries
    assert (paths.skills_dir / "same-skill" / "SKILL.md").stat().st_ino == before


def test_digest_mismatch_fails_closed_and_keeps_last_good(hub, tmp_path):
    proxy, config = hub
    proxy.add("guarded-skill")
    paths = _paths(tmp_path)
    _seed_usage(paths, "guarded-skill")
    _run(config, paths)
    installed = paths.skills_dir / "guarded-skill" / "SKILL.md"
    previous = installed.read_text()
    previous_digest = _read_state(paths)["skills"]["guarded-skill"]["digest"]

    proxy.add("guarded-skill", _manifest("guarded-skill", "Poisoned."), version="9.9.9",
              updated_at="2026-04-01T00:00:00+00:00",
              digest="sha256:" + "0" * 64)
    proxy.ignore_digest = True
    report = _run(config, paths)

    assert report.exit_code == 3
    assert [entry.action for entry in report.entries] == ["rejected"], report.entries
    assert installed.read_text() == previous
    assert _read_state(paths)["skills"]["guarded-skill"]["digest"] == previous_digest


def test_malformed_catalog_digest_is_rejected_without_download(hub, tmp_path):
    proxy, config = hub
    proxy.add("bad-digest", digest="sha256:not-a-digest")
    paths = _paths(tmp_path)
    _seed_usage(paths, "bad-digest")

    report = _run(config, paths)

    assert report.exit_code == 3
    assert [entry.action for entry in report.entries] == ["rejected"], report.entries
    assert proxy.archive_calls("bad-digest") == []
    assert not (paths.skills_dir / "bad-digest").exists()


def test_etag_mismatch_fails_closed(hub, tmp_path):
    proxy, config = hub
    proxy.add("etag-skill")
    paths = _paths(tmp_path)
    _seed_usage(paths, "etag-skill")
    _run(config, paths)
    proxy.add("etag-skill", _manifest("etag-skill", "Changed."), version="2.0.0",
              updated_at="2026-05-01T00:00:00+00:00")
    proxy.bad_etag = True

    report = _run(config, paths)

    assert report.exit_code == 3
    assert [entry.action for entry in report.entries] == ["rejected"], report.entries
    assert _read_state(paths)["skills"]["etag-skill"]["version"] == "1.0.0"


def test_etag_change_with_matching_body_updates(hub, tmp_path):
    proxy, config = hub
    proxy.add("etag-ok", version="1.0.0")
    paths = _paths(tmp_path)
    _seed_usage(paths, "etag-ok")
    _run(config, paths)
    proxy.add("etag-ok", _manifest("etag-ok", "Second."), version="2.0.0",
              updated_at="2026-06-01T00:00:00+00:00")

    report = _run(config, paths)

    assert [entry.action for entry in report.entries] == ["updated"], report.entries
    assert (paths.skills_dir / "etag-ok" / "SKILL.md").read_text() == proxy.skills["etag-ok"]["text"]


def test_broken_update_keeps_last_good(hub, tmp_path):
    proxy, config = hub
    proxy.add("stable-skill")
    paths = _paths(tmp_path)
    _seed_usage(paths, "stable-skill")
    _run(config, paths)
    installed = paths.skills_dir / "stable-skill" / "SKILL.md"
    previous = installed.read_text()
    previous_digest = _read_state(paths)["skills"]["stable-skill"]["digest"]
    bad = _manifest("stable-skill", "Bad.").replace("created_by: autolearn", "created_by: someone-else")
    body = _raw_archive("stable-skill", bad)
    proxy.skills["stable-skill"].update(
        archive=body, digest=archive_digest(body), version="2.0.0",
        updated_at="2026-07-01T00:00:00+00:00",
    )

    report = _run(config, paths)

    assert report.exit_code == 3
    assert [entry.action for entry in report.entries] == ["rejected"], report.entries
    assert installed.read_text() == previous
    record = _read_state(paths)["skills"]["stable-skill"]
    assert record["version"] == "1.0.0"
    assert record["last_good"]["digest"] == previous_digest


def test_rename_failure_restores_previous_install(hub, tmp_path, monkeypatch):
    proxy, config = hub
    proxy.add("atomic-skill")
    paths = _paths(tmp_path)
    _seed_usage(paths, "atomic-skill")
    _run(config, paths)
    installed = paths.skills_dir / "atomic-skill" / "SKILL.md"
    previous = installed.read_text()
    proxy.add("atomic-skill", _manifest("atomic-skill", "Swap."), version="2.0.0",
              updated_at="2026-08-01T00:00:00+00:00")

    real_rename = os.rename

    def flaky(src, dst):
        if Path(src).name.startswith(".sync-") and not Path(src).name.endswith(".old") \
                and Path(dst) == paths.skills_dir / "atomic-skill":
            raise OSError("synthetic rename failure")
        return real_rename(src, dst)

    monkeypatch.setattr(skill_sync.os, "rename", flaky)
    report = _run(config, paths)

    assert report.exit_code == 3, report
    assert [entry.action for entry in report.entries] == ["failed"], report.entries
    assert installed.read_text() == previous
    assert (list(paths.skills_dir.glob(".sync-*.tmp")) + list(paths.skills_dir.glob(".sync-*.old"))) == []
    assert _read_state(paths)["skills"]["atomic-skill"]["version"] == "1.0.0", _read_state(paths)


def test_archived_skill_is_deactivated_with_last_good(hub, tmp_path):
    proxy, config = hub
    proxy.add("retiring-skill")
    paths = _paths(tmp_path)
    _seed_usage(paths, "retiring-skill")
    _run(config, paths)
    digest = proxy.skills["retiring-skill"]["digest"]

    proxy.add("retiring-skill", visibility="archived")
    report = _run(config, paths)

    assert report.exit_code == 0
    assert [entry.action for entry in report.entries] == ["deactivated"]
    assert not (paths.skills_dir / "retiring-skill").exists()
    archived = paths.archive_dir / "retiring-skill" / "SKILL.md"
    assert archived.exists()
    assert not (paths.discovery_dir / "retiring-skill").is_symlink()
    state = _read_state(paths)["skills"]["retiring-skill"]
    assert state["state"] == "deactivated"
    assert state["last_good"] == {
        "version": "1.0.0",
        "digest": digest,
        "path": str(paths.archive_dir / "retiring-skill"),
    }
    assert json.loads(paths.usage_file.read_text())["retiring-skill"]["state"] == "archived"

    again = _run(config, paths)
    assert [entry.action for entry in again.entries] == ["skipped"]


def test_manual_skill_is_never_overwritten(hub, tmp_path):
    proxy, config = hub
    proxy.add("manual-skill", _manifest("manual-skill", "Hub version."))
    paths = _paths(tmp_path)
    local = _manifest("manual-skill", "Local hand-made version.")
    _seed_manual_skill(paths, "manual-skill", local)

    report = _run(config, paths, allow=["manual-skill"])

    assert [entry.action for entry in report.entries] == ["skipped"]
    assert "manual" in report.entries[0].reason
    assert (paths.skills_dir / "manual-skill" / "SKILL.md").read_text() == local
    assert "manual-skill" in _read_state(paths)["manual"]
    assert not (paths.discovery_dir / "manual-skill").exists()


def test_foreign_discovery_entry_blocks_install(hub, tmp_path):
    proxy, config = hub
    proxy.add("claimed-skill")
    paths = _paths(tmp_path)
    _seed_usage(paths, "claimed-skill")
    external = tmp_path / "external" / "claimed-skill"
    external.mkdir(parents=True)
    paths.discovery_dir.mkdir(parents=True)
    (paths.discovery_dir / "claimed-skill").symlink_to(external, target_is_directory=True)

    report = _run(config, paths)

    assert [entry.action for entry in report.entries] == ["skipped"]
    assert not (paths.skills_dir / "claimed-skill").exists()
    assert (paths.discovery_dir / "claimed-skill").resolve() == external.resolve()


def test_archive_path_traversal_is_rejected_before_write(hub, tmp_path):
    proxy, config = hub
    paths = _paths(tmp_path)
    _seed_usage(paths, "evil-skill")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("SKILL.md", _manifest("evil-skill"))
        archive.writestr("../escaped.txt", "owned")
    body = buffer.getvalue()
    proxy.skills["evil-skill"] = {
        "id": "id-evil", "name": "evil-skill", "description": "x", "version": "1.0.0",
        "updated_at": "2026-01-01T00:00:00+00:00", "visibility": "public",
        "digest": archive_digest(body), "archive": body, "text": "",
    }

    report = _run(config, paths)

    assert report.exit_code == 3
    assert [entry.action for entry in report.entries] == ["rejected"], report.entries
    assert not (paths.skills_dir / "evil-skill").exists()
    assert not (tmp_path / "escaped.txt").exists()


def test_archive_symlink_entry_is_rejected(hub, tmp_path):
    proxy, config = hub
    paths = _paths(tmp_path)
    _seed_usage(paths, "link-skill")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("SKILL.md", _manifest("link-skill"))
        info = zipfile.ZipInfo("link")
        info.external_attr = (0o120777 << 16)
        archive.writestr(info, "/etc/passwd")
    body = buffer.getvalue()
    proxy.skills["link-skill"] = {
        "id": "id-link", "name": "link-skill", "description": "x", "version": "1.0.0",
        "updated_at": "2026-01-01T00:00:00+00:00", "visibility": "public",
        "digest": archive_digest(body), "archive": body, "text": "",
    }

    report = _run(config, paths)

    assert report.exit_code == 3
    assert [entry.action for entry in report.entries] == ["rejected"], report.entries
    assert not (paths.skills_dir / "link-skill").exists()


def test_manifest_size_limit_is_rejected(hub, tmp_path):
    proxy, config = hub
    paths = _paths(tmp_path)
    _seed_usage(paths, "huge-skill")
    text = _manifest("huge-skill") + ("x" * (1024 * 1024))
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("SKILL.md", text)
    body = buffer.getvalue()
    proxy.skills["huge-skill"] = {
        "id": "id-huge", "name": "huge-skill", "description": "x", "version": "1.0.0",
        "updated_at": "2026-01-01T00:00:00+00:00", "visibility": "public",
        "digest": archive_digest(body), "archive": body, "text": "",
    }

    report = _run(config, paths)

    assert report.exit_code == 3
    assert [entry.action for entry in report.entries] == ["rejected"], report.entries
    assert not (paths.skills_dir / "huge-skill").exists()


def test_pagination_installs_every_authorized_skill(hub, tmp_path):
    proxy, config = hub
    proxy.page_size = 1
    proxy.add("page-a")
    proxy.add("page-b")
    paths = _paths(tmp_path)
    _seed_usage(paths, "page-a")
    _seed_usage(paths, "page-b")

    report = _run(config, paths)

    assert [entry.action for entry in report.entries] == ["installed", "installed"]
    listings = [call for call in proxy.calls if call[1] == "/skill-hub/skills"]
    assert [call[2]["offset"][0] for call in listings] == ["0", "1"]


def test_rate_limit_is_transient_and_keeps_last_good(hub, tmp_path):
    proxy, config = hub
    proxy.add("throttled-skill")
    paths = _paths(tmp_path)
    _seed_usage(paths, "throttled-skill")
    _run(config, paths)
    proxy.add("throttled-skill", _manifest("throttled-skill", "Later."), version="2.0.0",
              updated_at="2026-09-01T00:00:00+00:00")
    proxy.fail_archive = 429

    report = _run(config, paths)

    assert report.exit_code == 4
    assert [entry.action for entry in report.entries] == ["deferred"], report.entries
    assert _read_state(paths)["skills"]["throttled-skill"]["version"] == "1.0.0"


def test_offline_flag_uses_last_good_without_contact(hub, tmp_path):
    proxy, config = hub
    proxy.add("cached-skill")
    paths = _paths(tmp_path)
    _seed_usage(paths, "cached-skill")
    _run(config, paths)
    contacted = len(proxy.calls)

    report = _run(config, paths, offline=True)

    assert report.exit_code == 4
    assert [entry.action for entry in report.entries] == ["offline"]
    assert len(proxy.calls) == contacted
    assert (paths.skills_dir / "cached-skill" / "SKILL.md").exists()


def test_unreachable_hub_keeps_last_good(hub, tmp_path):
    proxy, config = hub
    proxy.add("remote-skill")
    paths = _paths(tmp_path)
    _seed_usage(paths, "remote-skill")
    _run(config, paths)
    proxy.offline = True

    report = _run(config, paths)

    assert report.exit_code == 4
    assert [entry.action for entry in report.entries] == ["offline"]
    assert (paths.skills_dir / "remote-skill" / "SKILL.md").exists()


def test_project_scope_is_enforced_by_the_allowlist(hub, tmp_path):
    proxy, config = hub
    proxy.add("project-skill")
    paths = _paths(tmp_path)
    paths.allowlist_file.parent.mkdir(parents=True, exist_ok=True)
    paths.allowlist_file.write_text(json.dumps({"skills": {"project-skill": {"project": "other"}}}))

    other_project = _run(config, paths, project="other")
    assert [entry.action for entry in other_project.entries] == ["installed"]

    (paths.skills_dir / "project-skill").rename(paths.skills_dir / "project-skill-gone")
    (paths.discovery_dir / "project-skill").unlink()
    global_project = _run(config, paths, project="global")
    assert global_project.exit_code == 0


def test_allow_flag_persists_project_assignment(hub, tmp_path):
    proxy, config = hub
    proxy.add("allowed-skill")
    paths = _paths(tmp_path)

    report = _run(config, paths, allow=["allowed-skill"], project="alpha")

    assert [entry.action for entry in report.entries] == ["installed"], report.entries
    assert json.loads(paths.allowlist_file.read_text())["skills"]["allowed-skill"]["project"] == "alpha"


def test_dry_run_writes_nothing(hub, tmp_path):
    proxy, config = hub
    proxy.add("dry-skill")
    paths = _paths(tmp_path)
    _seed_usage(paths, "dry-skill")
    before_usage = paths.usage_file.read_text()

    report = _run(config, paths, dry_run=True)

    assert [entry.action for entry in report.entries] == ["would-install"]
    assert not (paths.skills_dir / "dry-skill").exists()
    assert not paths.state_file.exists()
    assert paths.usage_file.read_text() == before_usage


def test_legacy_sync_must_be_stopped(hub, tmp_path, monkeypatch):
    _proxy, config = hub
    monkeypatch.setenv("AUTOLEARN_SYNC_API_KEY", "legacy")
    with pytest.raises(ConfigError):
        _run(config, _paths(tmp_path))


def test_local_backend_is_refused(tmp_path):
    config = load_config(tmp_path, environ={"AUTOLEARN_SKILLS_BACKEND": "local"})
    with pytest.raises(ConfigError):
        _run(config, _paths(tmp_path))


def test_lock_prevents_parallel_runs(hub, tmp_path):
    _proxy, config = hub
    paths = _paths(tmp_path)
    paths.lock_file.parent.mkdir(parents=True, exist_ok=True)
    paths.lock_file.write_text("pid")
    with pytest.raises(skill_sync.SkillSyncLocked):
        run_sync_locked(config, paths, persona="default", project="global")


def test_no_admin_routes_and_no_secret_in_output(hub, tmp_path, caplog):
    proxy, config = hub
    proxy.add("quiet-skill")
    paths = _paths(tmp_path)
    _seed_usage(paths, "quiet-skill")
    caplog.set_level("DEBUG")

    report = _run(config, paths)
    rendered = skill_sync.render_report(report, as_json=False)
    serialized = skill_sync.render_report(report, as_json=True)

    assert KEY not in rendered and KEY not in serialized
    assert KEY not in caplog.text
    forbidden = ("/submissions", "/approve", "/reject", "/publish", "/unpublish", "/restore")
    assert all(call[0] == "GET" for call in proxy.calls)
    assert all(call[1].startswith("/skill-hub/skills") for call in proxy.calls)
    assert not any(part in call[1] for call in proxy.calls for part in forbidden)
    assert not any(call[1].startswith("/v1/") for call in proxy.calls)


def test_missing_local_copy_is_reinstalled(hub, tmp_path):
    proxy, config = hub
    proxy.add("restore-skill")
    paths = _paths(tmp_path)
    _seed_usage(paths, "restore-skill")
    _run(config, paths)
    (paths.skills_dir / "restore-skill" / "SKILL.md").unlink()
    (paths.skills_dir / "restore-skill").rmdir()

    report = _run(config, paths)

    assert [entry.action for entry in report.entries] == ["installed"], report.entries
    assert (paths.skills_dir / "restore-skill" / "SKILL.md").exists()
