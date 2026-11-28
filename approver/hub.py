"""Role-separated client for the documented LiteLLM Skills Hub routes.

The submitter client performs every read.  The admin client exists only for the
three true-admin mutations: approve, reject and restore.  No route in this
module uploads or replaces skill content.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

from .config import Settings
from .errors import (
    ConfigError,
    ConflictError,
    NotFoundError,
    ProtocolError,
)
from .manifest import MAX_ARCHIVE_BYTES, archive_digest
from .transport import HttpClient

_QUOTED_ETAG_RE = re.compile(r'^"([^"]+)"$')
_SKILL_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


@dataclass(frozen=True)
class DownloadedArchive:
    body: bytes
    digest: str
    etag: str


@dataclass(frozen=True)
class SubmissionDetail:
    submission: dict[str, Any]
    current_skill: dict[str, Any] | None


@dataclass(frozen=True)
class ReviewOutcome:
    action: str
    submission: dict[str, Any]
    skill: dict[str, Any] | None


def _segment(value: str) -> str:
    return quote(value, safe="")


def _require_dict(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ProtocolError(f"{label} is not a JSON object")
    return value


def _require_string(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value:
        raise ProtocolError(f"{label} is not a non-empty string")
    return value


def _validate_submission(raw: Any, *, expected_id: str | None = None) -> dict[str, Any]:
    submission = _require_dict(raw, "submission")
    submission_id = _require_string(submission.get("id"), "submission.id")
    if expected_id is not None and submission_id != expected_id:
        raise ProtocolError("submission.id does not match the request")
    revision = submission.get("revision")
    if isinstance(revision, bool) or not isinstance(revision, int) or revision < 0:
        raise ProtocolError("submission.revision is not a non-negative integer")
    _require_string(submission.get("skill_name"), "submission.skill_name")
    _require_string(submission.get("status"), "submission.status")
    if "operation" in submission:
        _require_string(submission.get("operation"), "submission.operation")
    submitted_by = submission.get("submitted_by")
    if submitted_by is not None and not isinstance(submitted_by, str):
        raise ProtocolError("submission.submitted_by is not a string")
    if "has_archive" in submission and not isinstance(submission.get("has_archive"), bool):
        raise ProtocolError("submission.has_archive is not a boolean")
    for field in ("base_skill_id", "base_updated_at"):
        value = submission.get(field)
        if value is not None and not isinstance(value, str):
            raise ProtocolError(f"submission.{field} is not a string")
    return submission


class SkillsHub:
    """A Skills Hub client restricted to one credential role."""

    def __init__(self, settings: Settings, role: str, *, client: HttpClient | None = None) -> None:
        if role not in {"submitter", "admin"}:
            raise ValueError("role must be submitter or admin")
        self.settings = settings
        self.role = role
        key_ref = settings.admin_key_ref if role == "admin" else settings.submitter_key_ref
        self._client = client or HttpClient(
            settings.base_url,
            key_ref,
            timeout=settings.request_timeout,
            max_retries=settings.max_retries,
            backoff_base=settings.backoff_base,
        )

    def _require_admin(self) -> None:
        if self.role != "admin":
            raise ConfigError("this operation requires the dedicated admin client")

    def close(self) -> None:
        self._client.close()

    # ------------------------------------------------------------------ reads
    def list_pending(
        self,
        *,
        page_limit: int | None = None,
        max_submissions: int | None = None,
    ) -> list[dict[str, Any]]:
        limit = page_limit if page_limit is not None else self.settings.page_limit
        maximum = (
            max_submissions
            if max_submissions is not None
            else self.settings.max_submissions
        )
        if maximum <= 0:
            return []
        offset = 0
        collected: list[dict[str, Any]] = []
        seen: set[str] = set()
        for _ in range(100):
            data = _require_dict(
                self._client.request_json(
                    "GET",
                    "/skill-hub/submissions",
                    query={"status": "pending", "limit": limit, "offset": offset},
                ),
                "submission list",
            )
            page = data.get("submissions")
            if not isinstance(page, list):
                raise ProtocolError("submission list is missing a submissions array")
            has_more = data.get("has_more")
            if not isinstance(has_more, bool):
                raise ProtocolError("submission list is missing has_more")
            if not page and has_more:
                raise ProtocolError("empty submission page claims more results")
            for raw in page:
                submission = _validate_submission(raw)
                submission_id = submission["id"]
                if submission_id in seen:
                    raise ProtocolError("duplicate submission id in paginated results")
                seen.add(submission_id)
                if submission["status"] == "pending":
                    collected.append(submission)
                    if len(collected) >= maximum:
                        return collected
            if not has_more:
                return collected
            offset += len(page)
        raise ProtocolError("submission pagination exceeded the page limit")

    def get_submission(self, submission_id: str) -> SubmissionDetail:
        data = _require_dict(
            self._client.request_json(
                "GET", f"/skill-hub/submissions/{_segment(submission_id)}"
            ),
            "submission detail",
        )
        submission = _validate_submission(data.get("submission"), expected_id=submission_id)
        current = data.get("current_skill")
        if current is not None and not isinstance(current, dict):
            raise ProtocolError("submission detail current_skill is not an object")
        return SubmissionDetail(submission=submission, current_skill=current)

    def submission_archive(self, submission_id: str) -> DownloadedArchive:
        body, etag_header = self._client.download(
            f"/skill-hub/submissions/{_segment(submission_id)}/archive",
            max_bytes=MAX_ARCHIVE_BYTES + 1,
        )
        if len(body) > MAX_ARCHIVE_BYTES:
            raise ProtocolError("submission archive exceeds the size limit")
        digest = archive_digest(body)
        if not etag_header:
            raise ProtocolError("submission archive is missing an ETag")
        etag = etag_header.strip()
        match = _QUOTED_ETAG_RE.fullmatch(etag)
        if match is None:
            raise ProtocolError("submission archive ETag is not a quoted digest")
        if match.group(1) != digest:
            raise ProtocolError("submission archive digest does not match the ETag")
        return DownloadedArchive(body=body, digest=digest, etag=etag)

    def get_skill(self, name: str) -> dict[str, Any] | None:
        try:
            data = self._client.request_json(
                "GET", f"/skill-hub/skills/{_segment(name)}"
            )
        except NotFoundError:
            return None
        if not isinstance(data, dict):
            raise ProtocolError("skill response is not a JSON object")
        if isinstance(data.get("skill"), dict):
            skill = data["skill"]
        elif "name" in data:
            skill = data
        else:
            raise ProtocolError("skill response does not contain a skill")
        if skill.get("name") != name:
            raise ProtocolError("skill response name does not match the request")
        return skill

    # -------------------------------------------------------------- mutations
    def approve(self, submission_id: str, revision: int) -> ReviewOutcome:
        self._require_admin()
        data = _require_dict(
            self._client.request_json(
                "PUT",
                f"/skill-hub/submissions/{_segment(submission_id)}/approve",
                body={"expected_revision": int(revision)},
                idempotent=False,
            ),
            "approve response",
        )
        if data.get("action") != "approved":
            raise ProtocolError("approve response did not confirm approval")
        submission = _validate_submission(
            data.get("submission"), expected_id=submission_id
        )
        if submission.get("status") != "approved":
            raise ProtocolError("approve response submission is not approved")
        skill = data.get("skill")
        if skill is not None and not isinstance(skill, dict):
            raise ProtocolError("approve response skill is not an object")
        if skill is None or "created_by" not in skill:
            fetched = self.get_skill(submission["skill_name"])
            if fetched is None:
                raise ProtocolError("approved skill is not visible")
            skill = fetched
        if skill.get("name") != submission["skill_name"]:
            raise ProtocolError("approved skill name does not match the submission")
        if skill.get("created_by") != "autolearn":
            raise ProtocolError("approved skill is not managed by autolearn")
        return ReviewOutcome(action="approved", submission=submission, skill=skill)

    def reject(self, submission_id: str, revision: int, reason: str | None = None) -> ReviewOutcome:
        self._require_admin()
        body: dict[str, Any] = {"expected_revision": int(revision)}
        if reason:
            body["reason"] = reason
        data = _require_dict(
            self._client.request_json(
                "PUT",
                f"/skill-hub/submissions/{_segment(submission_id)}/reject",
                body=body,
                idempotent=False,
            ),
            "reject response",
        )
        if data.get("action") != "rejected":
            raise ProtocolError("reject response did not confirm rejection")
        submission = _validate_submission(
            data.get("submission"), expected_id=submission_id
        )
        if submission.get("status") != "rejected":
            raise ProtocolError("reject response submission is not rejected")
        return ReviewOutcome(action="rejected", submission=submission, skill=None)

    def restore(
        self,
        skill: str,
        version_id: str,
        *,
        expected_skill_id: str,
        expected_updated_at: str,
        version: str | None = None,
    ) -> dict[str, Any]:
        self._require_admin()
        if not _SKILL_NAME_RE.fullmatch(skill):
            raise ConfigError("restore requires a managed skill slug")
        body: dict[str, Any] = {
            "expected_skill_id": expected_skill_id,
            "expected_updated_at": expected_updated_at,
        }
        if version is not None:
            body["version"] = version
        data = _require_dict(
            self._client.request_json(
                "POST",
                f"/skill-hub/skills/{_segment(skill)}/versions/"
                f"{_segment(version_id)}/restore",
                body=body,
                idempotent=False,
            ),
            "restore response",
        )
        return data


__all__ = [
    "DownloadedArchive",
    "SkillsHub",
    "SubmissionDetail",
    "ReviewOutcome",
    "ConflictError",
]
