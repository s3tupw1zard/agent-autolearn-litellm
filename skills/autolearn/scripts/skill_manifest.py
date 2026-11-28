"""Canonical SKILL.md projection and deterministic Agent Skills archives.

The Skills Hub accepts a ZIP with ``SKILL.md`` at its root.  Autolearn only
publishes the subset of frontmatter it owns and always keeps the Markdown body
byte-for-byte unchanged.  The ZIP writer and the archive reader enforce the
server-side limits locally, so the client fails closed before uploading or
installing an archive that the proxy would reject.
"""

from __future__ import annotations

import io
import json
import re
import stat
import zipfile
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import PurePosixPath
from typing import Any

MAX_ARCHIVE_BYTES = 10 * 1024 * 1024
MAX_UNPACKED_BYTES = 50 * 1024 * 1024
MAX_ARCHIVE_ENTRIES = 1000
MAX_SKILL_FILE_BYTES = 10 * 1024 * 1024
MAX_MANIFEST_BYTES = 1024 * 1024
MANIFEST_NAME = "SKILL.md"
NAME_PATTERN = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*\Z")
MAX_NAME_LENGTH = 64
MAX_DESCRIPTION_LENGTH = 1024

_FRONTMATTER = re.compile(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.DOTALL)
_ALLOWED_FIELDS = frozenset({"name", "description", "created_by", "created_at", "verify"})
_ALLOWED_VERIFY_FIELDS = frozenset({"command", "expect_exit"})
_DRIVE_PATTERN = re.compile(r"^[A-Za-z]:")
_ZIP_TIMESTAMP = (1980, 1, 1, 0, 0, 0)
_ZIP_MODE = 0o644
_SKIPPED_NAMES = frozenset({"__MACOSX", ".DS_Store"})
_ZIP_ERRORS = (
    zipfile.BadZipFile,
    OSError,
    RuntimeError,
    EOFError,
    UnicodeError,
    ValueError,
)


class SkillFormatError(ValueError):
    """A SKILL.md document or archive does not match the published contract."""


@dataclass(frozen=True, slots=True)
class SkillMarkdown:
    """The frontmatter Autolearn may publish and the untouched Markdown body."""

    name: str
    description: str
    created_by: str
    created_at: str
    verify: dict[str, Any] | None
    body: str
    text: str


def validate_skill_name(name: str) -> str:
    """Return a valid Agent Skills name or raise a clear format error."""
    if not isinstance(name, str) or not NAME_PATTERN.fullmatch(name) or len(name) > MAX_NAME_LENGTH:
        raise SkillFormatError("SKILL.md name: expected a lowercase slug of at most 64 characters")
    return name


def split_frontmatter(content: str) -> tuple[dict[str, Any], str]:
    """Return parsed YAML frontmatter and the exact text that follows it."""
    if not isinstance(content, str):
        raise SkillFormatError("SKILL.md: expected Markdown text")
    match = _FRONTMATTER.match(content)
    if match is None:
        raise SkillFormatError("SKILL.md: expected YAML frontmatter delimited by ---")
    try:
        import yaml
    except ImportError:  # pragma: no cover - the autolearn runtime ships PyYAML
        raise SkillFormatError("SKILL.md: PyYAML is required to read frontmatter") from None
    try:
        data = yaml.safe_load(match.group(1))
    except yaml.YAMLError:
        raise SkillFormatError("SKILL.md frontmatter: expected valid YAML") from None
    if not isinstance(data, dict) or any(not isinstance(key, str) for key in data):
        raise SkillFormatError("SKILL.md frontmatter: expected a YAML mapping")
    return data, content[match.end():]


def parse_skill(content: str, *, expected_name: str | None = None) -> SkillMarkdown:
    """Parse and validate the exact frontmatter Autolearn publishes."""
    fields, body = split_frontmatter(content)
    extra = sorted(set(fields) - _ALLOWED_FIELDS)
    if extra:
        raise SkillFormatError(
            "SKILL.md frontmatter: unsupported field(s) " + ", ".join(repr(name) for name in extra)
        )

    name = fields.get("name")
    if not isinstance(name, str):
        raise SkillFormatError("SKILL.md frontmatter: name must be a string")
    validate_skill_name(name)
    if expected_name is not None and name != expected_name:
        raise SkillFormatError(f"SKILL.md name: expected {expected_name!r}, found {name!r}")

    description = fields.get("description")
    if not isinstance(description, str) or not description.strip():
        raise SkillFormatError("SKILL.md frontmatter: description must be a non-empty string")
    if len(description) > MAX_DESCRIPTION_LENGTH:
        raise SkillFormatError("SKILL.md frontmatter: description must be at most 1024 characters")

    created_by = fields.get("created_by")
    if created_by != "autolearn":
        raise SkillFormatError("SKILL.md frontmatter: created_by must be 'autolearn'")

    created_at = fields.get("created_at")
    if isinstance(created_at, (date, datetime)):
        created_at = created_at.isoformat()
    if not isinstance(created_at, str) or not created_at.strip():
        raise SkillFormatError("SKILL.md frontmatter: created_at must be an ISO date or timestamp")
    try:
        datetime.fromisoformat(created_at.replace("Z", "+00:00"))
    except ValueError:
        raise SkillFormatError("SKILL.md frontmatter: created_at must be an ISO date or timestamp") from None

    verify = _parse_verify(fields.get("verify"))
    markdown = SkillMarkdown(
        name=name,
        description=description,
        created_by=created_by,
        created_at=created_at,
        verify=verify,
        body=body,
        text=_render(name, description, created_by, created_at, verify, body),
    )
    return markdown


def project_skill(content: str, *, expected_name: str | None = None) -> str:
    """Return canonical frontmatter followed by the unchanged Markdown body."""
    return parse_skill(content, expected_name=expected_name).text


def _parse_verify(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise SkillFormatError("SKILL.md frontmatter: verify must be a mapping")
    extra = sorted(set(value) - _ALLOWED_VERIFY_FIELDS)
    if extra:
        raise SkillFormatError(
            "SKILL.md frontmatter: unsupported verify field(s) " + ", ".join(repr(name) for name in extra)
        )
    command = value.get("command")
    if not isinstance(command, str) or not command.strip():
        raise SkillFormatError("SKILL.md frontmatter: verify.command must be a non-empty string")
    expect_exit = value.get("expect_exit")
    if type(expect_exit) is not int:
        raise SkillFormatError("SKILL.md frontmatter: verify.expect_exit must be an integer")
    return {"command": command, "expect_exit": expect_exit}


def _render(
    name: str,
    description: str,
    created_by: str,
    created_at: str,
    verify: dict[str, Any] | None,
    body: str,
) -> str:
    lines = [
        "---",
        f"name: {name}",
        f"description: {_yaml_string(description)}",
        f"created_by: {_yaml_string(created_by)}",
        f"created_at: {_yaml_string(created_at)}",
    ]
    if verify is not None:
        lines.extend(
            (
                "verify:",
                f"  command: {_yaml_string(verify['command'])}",
                f"  expect_exit: {verify['expect_exit']}",
            )
        )
    lines.append("---")
    return "\n".join(lines) + "\n" + body


def _yaml_string(value: str) -> str:
    # JSON string escapes are valid YAML double-quoted scalars and keep the
    # output deterministic across writers.
    return json.dumps(value, ensure_ascii=False)


def build_skill_archive(content: str, *, expected_name: str | None = None) -> bytes:
    """Build a reproducible ZIP containing only a root ``SKILL.md``."""
    markdown = parse_skill(content, expected_name=expected_name)
    data = markdown.text.encode("utf-8")
    if len(data) > MAX_MANIFEST_BYTES:
        raise SkillFormatError("SKILL.md: manifest must be at most 1 MiB")

    buffer = io.BytesIO()
    info = zipfile.ZipInfo(MANIFEST_NAME, date_time=_ZIP_TIMESTAMP)
    info.compress_type = zipfile.ZIP_DEFLATED
    info.create_system = 3
    info.external_attr = _ZIP_MODE << 16
    with zipfile.ZipFile(buffer, mode="w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        archive.writestr(info, data)
    packed = buffer.getvalue()
    if len(packed) > MAX_ARCHIVE_BYTES:
        raise SkillFormatError("skill archive: compressed size must be at most 10 MiB")
    return packed


def archive_digest(data: bytes) -> str:
    """Return the digest form used by Skills Hub ETags and download filters."""
    import hashlib

    return "sha256:" + hashlib.sha256(data).hexdigest()


def read_skill_archive(data: bytes, *, expected_name: str | None = None) -> str:
    """Validate a downloaded archive and return its root SKILL.md text."""
    files = extract_skill_archive(data, only_manifest=True)
    try:
        content = files[MANIFEST_NAME].decode("utf-8")
    except UnicodeDecodeError:
        raise SkillFormatError("skill archive: SKILL.md must be valid UTF-8") from None
    parse_skill(content, expected_name=expected_name)
    return content


def extract_skill_archive(data: bytes, *, only_manifest: bool = False) -> dict[str, bytes]:
    """Return safe members of an Agent Skills archive or raise SkillFormatError."""
    if not isinstance(data, bytes) or len(data) > MAX_ARCHIVE_BYTES:
        raise SkillFormatError("skill archive: compressed size must be at most 10 MiB")
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            infos = archive.infolist()
            if not infos or len(infos) > MAX_ARCHIVE_ENTRIES:
                raise SkillFormatError("skill archive: expected between 1 and 1000 entries")
            if sum(info.file_size for info in infos) > MAX_UNPACKED_BYTES:
                raise SkillFormatError("skill archive: unpacked size must be at most 50 MiB")

            files: dict[str, bytes] = {}
            seen: set[str] = set()
            unpacked = 0
            for info in infos:
                path = _safe_member_path(info)
                if path is None:
                    continue
                if info.is_dir():
                    continue
                key = path.casefold()
                if key in seen:
                    raise SkillFormatError("skill archive: duplicate entry names")
                seen.add(key)
                if info.file_size > MAX_SKILL_FILE_BYTES:
                    raise SkillFormatError("skill archive: each file must be at most 10 MiB")
                if info.flag_bits & 0x1:
                    raise SkillFormatError("skill archive: encrypted entries are not supported")
                mode = info.external_attr >> 16
                if info.create_system == 3 and stat.S_IFMT(mode) not in (0, stat.S_IFREG):
                    raise SkillFormatError("skill archive: entries must be regular files")
                with archive.open(info) as member:
                    content = member.read(MAX_SKILL_FILE_BYTES + 1)
                if len(content) > MAX_SKILL_FILE_BYTES:
                    raise SkillFormatError("skill archive: each file must be at most 10 MiB")
                unpacked += len(content)
                if unpacked > MAX_UNPACKED_BYTES:
                    raise SkillFormatError("skill archive: unpacked size must be at most 50 MiB")
                files[path] = content
    except SkillFormatError:
        raise
    except _ZIP_ERRORS:
        raise SkillFormatError("skill archive: expected a valid ZIP file") from None

    manifest = files.get(MANIFEST_NAME)
    if manifest is None:
        raise SkillFormatError("skill archive: expected SKILL.md at the archive root")
    if len(manifest) > MAX_MANIFEST_BYTES:
        raise SkillFormatError("skill archive: SKILL.md must be at most 1 MiB")
    if only_manifest and set(files) != {MANIFEST_NAME}:
        raise SkillFormatError("skill archive: automatic publishing only allows SKILL.md")
    return files


def _safe_member_path(info: zipfile.ZipInfo) -> str | None:
    name = info.filename
    if not isinstance(name, str) or not name or "\x00" in name or "\\" in name:
        raise SkillFormatError("skill archive: entry names must be relative POSIX paths")
    trimmed = name[:-1] if name.endswith("/") else name
    if not trimmed or trimmed.startswith("/") or "//" in trimmed or _DRIVE_PATTERN.match(trimmed):
        raise SkillFormatError("skill archive: entry names must be relative POSIX paths")
    parts = PurePosixPath(trimmed).parts
    if any(part in ("", ".", "..") for part in parts):
        raise SkillFormatError("skill archive: entry names must not contain dot segments")
    if parts[0] in _SKIPPED_NAMES or (len(parts) > 1 and parts[0] == "__MACOSX"):
        return None
    return trimmed
