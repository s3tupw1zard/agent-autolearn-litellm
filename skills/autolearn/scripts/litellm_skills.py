"""LiteLLM Skills Hub client and the remote SkillsBackend adapter.

The client only calls routes implemented by litellm 1.111.0 under
``/skill-hub``.  Administrative routes are present but gated: the agent key is
never allowed to approve, publish, unpublish, delete or restore.
"""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping

from config import AutolearnConfig, ConfigError
from litellm_transport import ErrorKind, LiteLLMError, LiteLLMTransport
from privacy import find_secret
from skill_manifest import (
    MAX_ARCHIVE_BYTES,
    SkillFormatError,
    archive_digest,
    build_skill_archive,
    extract_skill_archive,
    parse_skill,
    validate_skill_name,
)

SKILLS_PATH = "/skill-hub/skills"
SUBMISSIONS_PATH = "/skill-hub/submissions"
_MAX_PAGES = 100


class SkillsHubError(LiteLLMError):
    """A Skills Hub failure with a sanitized, actionable message."""

    def __init__(self, message: str, *, status: int | None = None):
        super().__init__(ErrorKind.HTTP if status is not None else ErrorKind.PROTOCOL, status=status)
        self.message = message

    def __str__(self) -> str:
        return self.message


class SkillsConflictError(SkillsHubError):
    """The remote skill or submission changed since it was read."""

    def __init__(self) -> None:
        super().__init__(
            "LiteLLM skills: the remote skill or submission changed; reload before retrying (status 409)",
            status=409,
        )


class SkillNotFoundError(SkillsHubError):
    """The requested skill, version or submission is not visible."""

    def __init__(self) -> None:
        super().__init__("LiteLLM skills: the requested skill or submission was not found (status 404)", status=404)


class SkillProtocolError(SkillsHubError):
    """The proxy returned a payload outside the confirmed Skills Hub contract."""

    def __init__(self, message: str) -> None:
        super().__init__(f"LiteLLM skills: {message}")


@dataclass(frozen=True, slots=True)
class DownloadedArchive:
    body: bytes
    digest: str
    etag: str


class SkillsHubClient:
    """Typed access to the litellm 1.111.0 Skills Hub routes."""

    def __init__(self, config: AutolearnConfig, *, allow_admin_routes: bool = False):
        self._transport = LiteLLMTransport(config)
        self._allow_admin_routes = allow_admin_routes

    def close(self) -> None:
        self._transport.close()

    # ---- skills ---------------------------------------------------------

    def list_skills(
        self,
        *,
        query: str | None = None,
        tag: str | None = None,
        security_scan_passed: bool | None = None,
        sort_by: str | None = None,
        sort_order: str | None = None,
        page_size: int = 50,
    ) -> list[dict[str, Any]]:
        _page_size(page_size)
        params: dict[str, Any] = {"offset": 0, "limit": page_size}
        if query is not None:
            params["query"] = query
        if tag is not None:
            params["tag"] = tag
        if security_scan_passed is not None:
            params["security_scan_passed"] = security_scan_passed
        if sort_by is not None:
            params["sort_by"] = sort_by
        if sort_order is not None:
            params["sort_order"] = sort_order

        skills: list[dict[str, Any]] = []
        seen: set[str] = set()
        offset = 0
        for page_number in range(_MAX_PAGES):
            params["offset"] = offset
            data = self._get(SKILLS_PATH, params)
            page = data.get("skills")
            if not isinstance(page, list):
                raise SkillProtocolError("skill list response is missing 'skills'")
            for item in page:
                skill = _skill_response(item)
                name = skill["name"]
                if name in seen:
                    raise SkillProtocolError("skill list pagination repeated a name")
                seen.add(name)
                skills.append(skill)
            next_offset = data.get("next_offset")
            if next_offset is None:
                return skills
            if type(next_offset) is not int or next_offset <= offset:
                raise SkillProtocolError("skill list pagination did not advance")
            if not page:
                raise SkillProtocolError("skill list pagination advanced on an empty page")
            offset = next_offset
            if page_number + 1 >= _MAX_PAGES:
                raise SkillProtocolError("skill list exceeded the pagination safety limit")
        raise SkillProtocolError("skill list exceeded the pagination safety limit")

    def get_skill(self, name: str) -> dict[str, Any] | None:
        try:
            return _skill_response(self._get(_skill_path(name)))
        except SkillNotFoundError:
            return None

    def content(self, name: str) -> str:
        body, _meta = self._download(_skill_path(name, "content"))
        try:
            return body.decode("utf-8")
        except UnicodeDecodeError:
            raise SkillProtocolError("SKILL.md content is not valid UTF-8") from None

    def download_archive(self, name: str, *, digest: str | None = None) -> DownloadedArchive:
        result = self._archive(_skill_path(name, "archive"), digest=digest)
        return result

    def upload_skill(self, archive: bytes, *, version: str | None = None) -> dict[str, Any]:
        _archive_size(archive)
        fields = {} if version is None else {"version": version}
        return _mutation_response(self._upload("POST", SKILLS_PATH + "/upload", archive, fields))

    def replace_skill(
        self,
        name: str,
        archive: bytes,
        *,
        expected_updated_at: str | datetime,
        version: str | None = None,
    ) -> dict[str, Any]:
        _archive_size(archive)
        fields = {"expected_updated_at": _timestamp(expected_updated_at)}
        if version is not None:
            fields["version"] = version
        return _mutation_response(self._upload("PUT", _skill_path(name, "upload"), archive, fields))

    def edit_metadata(
        self,
        name: str,
        *,
        expected_updated_at: str | datetime,
        version: str | None = None,
        description: str | None = None,
        domain: str | None = None,
        namespace: str | None = None,
        keywords: tuple[str, ...] | list[str] | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"expected_updated_at": _timestamp(expected_updated_at)}
        for key, value in (
            ("version", version),
            ("description", description),
            ("domain", domain),
            ("namespace", namespace),
            ("keywords", keywords),
        ):
            if value is not None:
                body[key] = list(value) if key == "keywords" else value
        return _mutation_response(self._call("PUT", _skill_path(name), body))

    def versions(self, name: str, *, page_size: int = 20) -> list[dict[str, Any]]:
        _page_size(page_size)
        path = _skill_path(name, "versions")
        versions: list[dict[str, Any]] = []
        seen: set[str] = set()
        offset = 0
        for _ in range(_MAX_PAGES):
            data = self._get(path, {"offset": offset, "limit": page_size})
            page = data.get("versions")
            if not isinstance(page, list):
                raise SkillProtocolError("version list response is missing 'versions'")
            for item in page:
                version = _mapping(item, "version")
                version_id = version.get("id")
                if not isinstance(version_id, str) or not version_id:
                    raise SkillProtocolError("version response is missing 'id'")
                if version_id in seen:
                    raise SkillProtocolError("version pagination repeated an id")
                seen.add(version_id)
                versions.append(version)
            next_offset = data.get("next_offset")
            if next_offset is None:
                return versions
            if type(next_offset) is not int or next_offset <= offset:
                raise SkillProtocolError("version pagination did not advance")
            if not page:
                raise SkillProtocolError("version pagination advanced on an empty page")
            offset = next_offset
        raise SkillProtocolError("version list exceeded the pagination safety limit")

    def version(self, name: str, version_id: str) -> dict[str, Any]:
        return _mapping(
            self._get(_skill_path(name, f"versions/{_segment(version_id)}")),
            "version",
        )

    def version_archive(self, name: str, version_id: str) -> DownloadedArchive:
        return self._archive(_skill_path(name, f"versions/{_segment(version_id)}/archive"))

    def downloads(self, name: str) -> dict[str, Any]:
        return _mapping(self._get(_skill_path(name, "downloads")), "downloads")

    # ---- submissions ----------------------------------------------------

    def list_submissions(self, *, status: str | None = None, page_size: int = 20) -> list[dict[str, Any]]:
        _page_size(page_size)
        params: dict[str, Any] = {"offset": 0, "limit": page_size}
        if status is not None:
            params["status"] = status
        submissions: list[dict[str, Any]] = []
        seen: set[str] = set()
        offset = 0
        for _ in range(_MAX_PAGES):
            params["offset"] = offset
            data = self._get(SUBMISSIONS_PATH, params)
            page = data.get("submissions")
            has_more = data.get("has_more")
            if not isinstance(page, list) or type(has_more) is not bool:
                raise SkillProtocolError("submission list response is missing 'submissions' or 'has_more'")
            for item in page:
                submission = _mapping(item, "submission")
                submission_id = submission.get("id")
                if not isinstance(submission_id, str) or not submission_id:
                    raise SkillProtocolError("submission response is missing 'id'")
                if submission_id in seen:
                    raise SkillProtocolError("submission pagination repeated an id")
                seen.add(submission_id)
                submissions.append(submission)
            if not has_more:
                return submissions
            if not page:
                raise SkillProtocolError("submission pagination reported more pages but returned none")
            offset += len(page)
        raise SkillProtocolError("submission list exceeded the pagination safety limit")

    def get_submission(self, submission_id: str) -> dict[str, Any]:
        return _mapping(self._get(_submission_path(submission_id)), "submission detail")

    def submission_archive(self, submission_id: str) -> DownloadedArchive:
        return self._archive(_submission_path(submission_id, "archive"))

    def edit_submission(
        self,
        submission_id: str,
        *,
        expected_revision: int,
        version: str | None = None,
        description: str | None = None,
        domain: str | None = None,
        namespace: str | None = None,
        keywords: tuple[str, ...] | list[str] | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"expected_revision": _revision(expected_revision)}
        for key, value in (
            ("version", version),
            ("description", description),
            ("domain", domain),
            ("namespace", namespace),
            ("keywords", keywords),
        ):
            if value is not None:
                body[key] = list(value) if key == "keywords" else value
        return _mapping(self._call("PUT", _submission_path(submission_id), body), "submission")

    def replace_submission_archive(
        self,
        submission_id: str,
        archive: bytes,
        *,
        expected_revision: int,
        version: str | None = None,
    ) -> dict[str, Any]:
        _archive_size(archive)
        fields = {"expected_revision": str(_revision(expected_revision))}
        if version is not None:
            fields["version"] = version
        return _mapping(
            self._upload("PUT", _submission_path(submission_id, "upload"), archive, fields),
            "submission",
        )

    def withdraw_submission(self, submission_id: str, *, expected_revision: int) -> dict[str, Any]:
        body = {"expected_revision": _revision(expected_revision)}
        return _mapping(self._call("PUT", _submission_path(submission_id, "withdraw"), body), "submission")

    def approve_submission(self, submission_id: str, *, expected_revision: int) -> dict[str, Any]:
        self._admin_only("approving a skill submission")
        body = {"expected_revision": _revision(expected_revision)}
        return _mapping(self._call("PUT", _submission_path(submission_id, "approve"), body), "review")

    def reject_submission(
        self, submission_id: str, *, expected_revision: int, reason: str | None = None
    ) -> dict[str, Any]:
        self._admin_only("rejecting a skill submission")
        body: dict[str, Any] = {"expected_revision": _revision(expected_revision)}
        if reason is not None:
            body["reason"] = reason
        return _mapping(self._call("PUT", _submission_path(submission_id, "reject"), body), "review")

    # ---- administrative operations --------------------------------------

    def publish_skill(self, name: str) -> dict[str, Any]:
        self._admin_only("publishing a skill")
        return _skill_response(self._call("POST", _skill_path(name, "publish")))

    def unpublish_skill(self, name: str) -> dict[str, Any]:
        self._admin_only("unpublishing a skill")
        return _skill_response(self._call("POST", _skill_path(name, "unpublish")))

    def delete_skill(self, name: str) -> None:
        self._admin_only("deleting a skill")
        self._call("DELETE", _skill_path(name))

    def restore_version(
        self,
        name: str,
        version_id: str,
        *,
        expected_skill_id: str,
        expected_updated_at: str | datetime | None,
        version: str | None = None,
    ) -> dict[str, Any]:
        self._admin_only("restoring a skill version")
        body: dict[str, Any] = {
            "expected_skill_id": expected_skill_id,
            "expected_updated_at": (
                None if expected_updated_at is None else _timestamp(expected_updated_at)
            ),
        }
        if version is not None:
            body["version"] = version
        path = _skill_path(name, f"versions/{_segment(version_id)}/restore")
        return _skill_response(self._call("POST", path, body))

    # ---- internals ------------------------------------------------------

    def _admin_only(self, action: str) -> None:
        if not self._allow_admin_routes:
            raise ConfigError(
                "skills LiteLLM backend: "
                f"{action} requires the isolated admin approver; "
                "the agent storage key must not perform it"
            )

    def _get(self, path: str, query: Mapping[str, Any] | None = None) -> dict[str, Any]:
        return _mapping(self._call("GET", path, query=query), "response")

    def _call(
        self,
        method: str,
        path: str,
        body: Mapping[str, Any] | None = None,
        *,
        query: Mapping[str, Any] | None = None,
    ) -> Any:
        try:
            if body is None:
                return self._transport.request_json(method, path, query=query, versioned=False)
            return self._transport.request_json(
                method, path, query=query, body=dict(body), idempotent=False, versioned=False
            )
        except LiteLLMError as error:
            raise self._translate(error) from None

    def _upload(self, method: str, path: str, archive: bytes, fields: Mapping[str, str]) -> Any:
        body, content_type = _multipart(fields, archive)
        try:
            return self._transport.upload(
                method,
                path,
                body=body,
                content_type=content_type,
                versioned=False,
            )
        except LiteLLMError as error:
            raise self._translate(error) from None

    def _download(self, path: str) -> tuple[bytes, dict[str, object]]:
        try:
            return self._transport.download(path, versioned=False)
        except LiteLLMError as error:
            raise self._translate(error) from None

    def _archive(self, path: str, *, digest: str | None = None) -> DownloadedArchive:
        query = None if digest is None else {"digest": digest}
        try:
            body, meta = self._transport.download(path, query=query, versioned=False)
        except LiteLLMError as error:
            raise self._translate(error) from None
        computed = archive_digest(body)
        headers = meta.get("headers")
        etag = headers.get("etag") if isinstance(headers, dict) else None
        if not isinstance(etag, str) or not etag:
            raise SkillProtocolError("archive response is missing its digest ETag")
        if etag.strip('"') != computed:
            raise SkillProtocolError("archive body does not match the response ETag")
        if digest is not None and digest != computed:
            raise SkillProtocolError("archive body does not match the requested digest")
        try:
            extract_skill_archive(body)
        except SkillFormatError as error:
            raise SkillProtocolError(str(error)) from None
        return DownloadedArchive(body=body, digest=computed, etag=etag)

    @staticmethod
    def _translate(error: LiteLLMError) -> LiteLLMError:
        status = error.status
        if status == 409:
            return SkillsConflictError()
        if status == 404:
            return SkillNotFoundError()
        if status == 401:
            return SkillsHubError("LiteLLM skills: the storage key was rejected (status 401)", status=401)
        if status == 403:
            return SkillsHubError(
                "LiteLLM skills: the storage key may not perform this Skills Hub action (status 403)",
                status=403,
            )
        if status == 413:
            return SkillsHubError("LiteLLM skills: the archive is larger than 10 MiB (status 413)", status=413)
        if status == 422:
            return SkillsHubError(
                "LiteLLM skills: the archive or SKILL.md was rejected by the hub (status 422)",
                status=422,
            )
        if status == 429:
            retry = error.retry_after
            suffix = "" if retry is None else f"; retry after {int(retry)}s"
            return SkillsHubError(f"LiteLLM skills: upload rate limit reached{suffix} (status 429)", status=429)
        if status == 503:
            return SkillsHubError(
                "LiteLLM skills: the hub is unavailable; it requires a connected database "
                "and the default v3 rate limiter (status 503)",
                status=503,
            )
        return error


class LiteLLMSkillsBackend:
    """SkillsBackend backed by the LiteLLM Hub; usage metadata stays local."""

    is_local = False
    is_remote = True

    def __init__(
        self,
        config: AutolearnConfig,
        skills_dir: Path,
        archive_dir: Path,
        usage_file: Path,
        *,
        client: SkillsHubClient | None = None,
        allow_admin_routes: bool = False,
    ):
        self.skills_dir = Path(skills_dir)
        self.archive_dir = Path(archive_dir)
        self.usage_file = Path(usage_file)
        self._client = client or SkillsHubClient(config, allow_admin_routes=allow_admin_routes)
        self.last_mutation: dict[str, Any] | None = None

    def close(self) -> None:
        self._client.close()

    def create(self, name: str, content: str) -> None:
        _require_name(name)
        if name in self.load_usage():
            raise FileExistsError
        _require_no_secret(content)
        archive = build_skill_archive(content, expected_name=name)
        try:
            self.last_mutation = self._client.upload_skill(archive)
        except SkillsConflictError:
            raise FileExistsError from None

    def read(self, name: str) -> str:
        _require_name(name)
        self._require_managed(name)
        try:
            content = self._client.content(name)
        except SkillNotFoundError:
            raise FileNotFoundError from None
        parse_skill(content, expected_name=name)
        return content

    def replace(self, name: str, content: str) -> None:
        _require_name(name)
        self._require_managed(name)
        current = self._client.get_skill(name)
        if current is None:
            raise FileNotFoundError
        updated_at = current.get("updated_at")
        if not isinstance(updated_at, str) or not updated_at:
            raise SkillProtocolError("the published skill has no updated_at revision")
        _require_no_secret(content)
        archive = build_skill_archive(content, expected_name=name)
        self.last_mutation = self._client.replace_skill(
            name, archive, expected_updated_at=updated_at
        )

    def archive(self, name: str) -> None:
        """Deactivate locally; remote unpublish/delete belongs to the admin approver."""
        _require_name(name)
        self._require_managed(name)
        self.last_mutation = {"status": "archived_locally"}

    def load_usage(self) -> dict:
        if self.usage_file.exists():
            try:
                data = json.loads(self.usage_file.read_text())
            except (json.JSONDecodeError, OSError):
                pass
            else:
                if isinstance(data, dict):
                    return data
        return {}

    def save_usage(self, data: dict) -> None:
        self.usage_file.parent.mkdir(parents=True, exist_ok=True)
        self.usage_file.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")

    def is_managed(self, name: str) -> bool:
        entry = self.load_usage().get(name)
        return isinstance(entry, dict) and entry.get("created_by") == "autolearn"

    def managed_skills(self, *, active_only: bool = False) -> list[str]:
        result = []
        for name, entry in sorted(self.load_usage().items()):
            if not isinstance(entry, dict) or entry.get("created_by") != "autolearn":
                continue
            if active_only and entry.get("state") == "archived":
                continue
            result.append(name)
        return result

    def _require_managed(self, name: str) -> None:
        if not self.is_managed(name):
            raise ConfigError(
                "skills LiteLLM backend: only skills created by autolearn may be published or synced"
            )


def _require_name(name: str) -> None:
    try:
        validate_skill_name(name)
    except SkillFormatError as error:
        raise ConfigError(str(error)) from None


def _require_no_secret(content: str) -> None:
    """Keep credential-shaped material out of the central skills hub."""
    if find_secret(content):
        raise SkillProtocolError("SKILL.md contains a credential-shaped string")


def _mapping(value: Any, context: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise SkillProtocolError(f"{context} must be a JSON object")
    return value


def _skill_response(value: Any) -> dict[str, Any]:
    skill = _mapping(value, "skill")
    name = skill.get("name")
    if not isinstance(name, str) or not name:
        raise SkillProtocolError("skill response is missing 'name'")
    return skill


def _mutation_response(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise SkillProtocolError("skill mutation response must be a JSON object")
    if value.get("status") == "pending_review":
        if not isinstance(value.get("submission_id"), str):
            raise SkillProtocolError("pending skill response is missing 'submission_id'")
        return value
    return _skill_response(value)


def _skill_path(name: str, suffix: str = "") -> str:
    _require_name(name)
    path = f"{SKILLS_PATH}/{_segment(name)}"
    return path if not suffix else f"{path}/{suffix}"


def _submission_path(submission_id: str, suffix: str = "") -> str:
    path = f"{SUBMISSIONS_PATH}/{_segment(submission_id)}"
    return path if not suffix else f"{path}/{suffix}"


def _segment(value: str) -> str:
    if not isinstance(value, str) or not value:
        raise SkillProtocolError("a path segment must be a non-empty string")
    from urllib.parse import quote

    return quote(value, safe="")


def _archive_size(archive: bytes) -> None:
    if not isinstance(archive, bytes) or len(archive) > MAX_ARCHIVE_BYTES:
        raise SkillFormatError("skill archive: compressed size must be at most 10 MiB")


def _page_size(value: int) -> None:
    if type(value) is not int or not 1 <= value <= 100:
        raise ValueError("Skills Hub page size must be between 1 and 100")


def _revision(value: int) -> int:
    if type(value) is not int or value < 0:
        raise ValueError("Skills Hub expected_revision must be a non-negative integer")
    return value


def _timestamp(value: str | datetime) -> str:
    if isinstance(value, datetime):
        return value.isoformat()
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Skills Hub expected_updated_at must be an ISO timestamp")
    return value


def _multipart(fields: Mapping[str, str], archive: bytes) -> tuple[bytes, str]:
    boundary = "autolearn-" + uuid.uuid4().hex
    chunks: list[bytes] = []
    for name, value in fields.items():
        if not re.fullmatch(r"[a-z_]+", name) or not isinstance(value, str):
            raise ValueError("Skills Hub multipart fields must be lowercase identifiers")
        if "\r" in value or "\n" in value:
            raise ValueError("Skills Hub multipart field values must be single-line")
        chunks.append(
            (
                f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'
                f"{value}\r\n"
            ).encode("utf-8")
        )
    chunks.append(
        (
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; '
            'filename="skill.zip"\r\nContent-Type: application/zip\r\n\r\n'
        ).encode("ascii")
    )
    chunks.append(archive)
    chunks.append(b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode("ascii"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"
