"""Strict SKILL.md and ZIP archive inspection.

This module deliberately uses only the Python standard library.  It mirrors the
server-side limits rather than trusting them, rejects anything that is not a
single low-risk Markdown manifest, and never executes archive content.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import io
import re
import stat
import zipfile
from dataclasses import dataclass
from typing import Any

from .errors import ManifestError
from .findings import Finding

MAX_ARCHIVE_BYTES = 10 * 1024 * 1024
MAX_UNPACKED_BYTES = 50 * 1024 * 1024
MAX_ARCHIVE_ENTRIES = 1000
MAX_SKILL_FILE_BYTES = 10 * 1024 * 1024
MAX_MANIFEST_BYTES = 1024 * 1024
MANIFEST_NAME = "SKILL.md"

NAME_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*\Z")
_FRONTMATTER_RE = re.compile(
    r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.DOTALL
)
_KEY_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_-]*):(?:[ \t]*(.*))?$")
_BLOCK_INDICATORS = frozenset({"|", "|-", "|+", ">", ">-", ">+"})
_ALLOWED_TOP = frozenset({"name", "description", "created_by", "created_at", "verify"})
_ALLOWED_VERIFY = frozenset({"command", "expect_exit"})

_POLICY_BASENAMES = frozenset(
    {
        "agents.md",
        "claude.md",
        "gemini.md",
        ".cursorrules",
        "opencode.json",
        "rules.yaml",
        "rules.yml",
        "config.yaml",
        "config.yml",
        "settings.json",
        ".env",
        "makefile",
        "install.sh",
        "setup.py",
        "pyproject.toml",
        "package.json",
        "package-lock.json",
        "dockerfile",
        "docker-compose.yml",
        "compose.yaml",
        "justfile",
        "taskfile.yml",
    }
)
_POLICY_PREFIXES = (
    ".github/",
    ".claude/",
    ".opencode/",
    ".git/",
    ".devcontainer/",
    "bin/",
    "scripts/",
    "hooks/",
)
_EXECUTABLE_EXTENSIONS = frozenset(
    {
        ".sh",
        ".bash",
        ".zsh",
        ".fish",
        ".ps1",
        ".bat",
        ".cmd",
        ".py",
        ".rb",
        ".pl",
        ".php",
        ".js",
        ".mjs",
        ".cjs",
        ".ts",
        ".jar",
        ".exe",
        ".dll",
        ".so",
        ".dylib",
        ".bin",
        ".elf",
        ".msi",
        ".deb",
        ".rpm",
        ".apk",
        ".wasm",
    }
)
_EXECUTABLE_MAGIC = (
    b"\x7fELF",
    b"MZ",
    b"\xfe\xed\xfa\xce",
    b"\xfe\xed\xfa\xcf",
    b"\xce\xfa\xed\xfe",
    b"\xcf\xfa\xed\xfe",
    b"\xca\xfe\xba\xbe",
)


@dataclass(frozen=True)
class SkillDocument:
    """A validated manifest and body."""

    name: str
    description: str
    created_by: str
    created_at: str
    verify: dict[str, Any] | None
    body: str
    raw_frontmatter: str


@dataclass
class ArchiveInspection:
    """The result of structural and manifest inspection."""

    digest: str
    files: dict[str, bytes]
    findings: list[Finding]
    document: SkillDocument | None
    manifest_text: str | None


def archive_digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------------------
# Frontmatter parsing


def _indent_of(line: str) -> int:
    count = 0
    for ch in line:
        if ch == " ":
            count += 1
        elif ch == "\t":
            raise ManifestError(
                "invalid_frontmatter", "frontmatter must not use tabs for indentation"
            )
        else:
            break
    return count


def _collect_entries(lines: list[str]) -> list[tuple[str, str, list[str]]]:
    entries: list[tuple[str, str, list[str]]] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        if not line.strip():
            index += 1
            continue
        if line.startswith("#"):
            index += 1
            continue
        if _indent_of(line) != 0:
            raise ManifestError(
                "invalid_frontmatter", "unexpected indentation in frontmatter"
            )
        match = _KEY_RE.match(line)
        if match is None:
            raise ManifestError("invalid_frontmatter", "invalid frontmatter line")
        key = match.group(1)
        rest = (match.group(2) or "").strip()
        block: list[str] = []
        index += 1
        while index < len(lines):
            following = lines[index]
            if not following.strip():
                block.append("")
                index += 1
                continue
            if _indent_of(following) == 0:
                break
            block.append(following)
            index += 1
        entries.append((key, rest, block))
    return entries


def _strip_block_indent(block: list[str]) -> list[str]:
    nonblank = [line for line in block if line.strip()]
    if not nonblank:
        return ["" for _ in block]
    base = min(_indent_of(line) for line in nonblank)
    result: list[str] = []
    for line in block:
        if not line.strip():
            result.append("")
            continue
        if _indent_of(line) < base:
            raise ManifestError(
                "invalid_frontmatter", "inconsistent frontmatter indentation"
            )
        result.append(line[base:])
    return result


def _parse_block_scalar(indicator: str, block: list[str]) -> str:
    stripped = _strip_block_indent(block)
    if indicator.startswith(">"):
        paragraphs: list[str] = []
        current: list[str] = []
        for line in stripped:
            if line == "":
                if current:
                    paragraphs.append(" ".join(current))
                    current = []
                else:
                    paragraphs.append("")
            else:
                current.append(line)
        if current:
            paragraphs.append(" ".join(current))
        text = "\n".join(paragraphs)
    else:
        text = "\n".join(stripped)
    chomp = indicator[-1] if len(indicator) > 1 else ""
    if chomp == "-":
        return text.rstrip("\n")
    if chomp == "+":
        return text
    return text.rstrip("\n") + ("\n" if text.strip() else "")


def _strip_plain_comment(value: str) -> str:
    for index, ch in enumerate(value):
        if ch == "#" and (index == 0 or value[index - 1].isspace()):
            return value[:index].rstrip()
    return value.strip()


def _parse_double_quoted(value: str) -> str:
    out: list[str] = []
    index = 1
    escapes = {
        "0": "\0",
        "a": "\a",
        "b": "\b",
        "t": "\t",
        "n": "\n",
        "v": "\v",
        "f": "\f",
        "r": "\r",
        "e": "\x1b",
        " ": " ",
        '"': '"',
        "/": "/",
        "\\": "\\",
        "N": "\x85",
        "_": "\xa0",
        "L": "\u2028",
        "P": "\u2029",
    }
    while index < len(value):
        ch = value[index]
        if ch == '"':
            tail = value[index + 1 :].strip()
            if tail and not tail.startswith("#"):
                raise ManifestError(
                    "invalid_frontmatter", "unexpected text after a quoted value"
                )
            return "".join(out)
        if ch == "\\":
            if index + 1 >= len(value):
                raise ManifestError(
                    "invalid_frontmatter", "unterminated escape in frontmatter"
                )
            escaped = value[index + 1]
            if escaped in escapes:
                out.append(escapes[escaped])
                index += 2
                continue
            if escaped in {"x", "u", "U"}:
                width = {"x": 2, "u": 4, "U": 8}[escaped]
                digits = value[index + 2 : index + 2 + width]
                if len(digits) != width or not all(
                    digit in "0123456789abcdefABCDEF" for digit in digits
                ):
                    raise ManifestError(
                        "invalid_frontmatter", "invalid unicode escape in frontmatter"
                    )
                out.append(chr(int(digits, 16)))
                index += 2 + width
                continue
            raise ManifestError(
                "invalid_frontmatter", "unsupported escape in frontmatter"
            )
        out.append(ch)
        index += 1
    raise ManifestError("invalid_frontmatter", "unterminated quoted value")


def _parse_single_quoted(value: str) -> str:
    out: list[str] = []
    index = 1
    while index < len(value):
        ch = value[index]
        if ch == "'":
            if index + 1 < len(value) and value[index + 1] == "'":
                out.append("'")
                index += 2
                continue
            tail = value[index + 1 :].strip()
            if tail and not tail.startswith("#"):
                raise ManifestError(
                    "invalid_frontmatter", "unexpected text after a quoted value"
                )
            return "".join(out)
        out.append(ch)
        index += 1
    raise ManifestError("invalid_frontmatter", "unterminated quoted value")


def _parse_value(key: str, rest: str, block: list[str]) -> Any:
    if rest in _BLOCK_INDICATORS:
        return _parse_block_scalar(rest, block)
    if rest:
        if any(line.strip() for line in block):
            raise ManifestError(
                "invalid_frontmatter", "unexpected indented content in frontmatter"
            )
        if rest.startswith('"'):
            return _parse_double_quoted(rest)
        if rest.startswith("'"):
            return _parse_single_quoted(rest)
        plain = _strip_plain_comment(rest)
        if key == "expect_exit" and re.fullmatch(r"-?[0-9]+", plain):
            return int(plain)
        return plain
    if key == "verify":
        if any(line.strip() for line in block):
            nested_lines = _strip_block_indent(block)
            nested: dict[str, Any] = {}
            for nested_key, nested_rest, nested_block in _collect_entries(nested_lines):
                if nested_key in nested:
                    raise ManifestError(
                        "invalid_frontmatter", "duplicate verify field"
                    )
                nested[nested_key] = _parse_value(
                    nested_key, nested_rest, nested_block
                )
            return nested
        return None
    if any(line.strip() for line in block):
        raise ManifestError(
            "invalid_frontmatter", f"unexpected indented content for {key}"
        )
    return None


def _validate_description(value: Any) -> str:
    if not isinstance(value, str):
        raise ManifestError("invalid_description", "description must be a string")
    text = value.strip()
    if not text:
        raise ManifestError("invalid_description", "description is required")
    if len(text) > 1024:
        raise ManifestError("invalid_description", "description is too long")
    for ch in text:
        if ch in {"\n", "\t"}:
            continue
        if ord(ch) < 32 or ord(ch) == 127:
            raise ManifestError(
                "invalid_description", "description contains a control character"
            )
    return text


def _validate_created_at(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ManifestError("invalid_created_at", "created_at must be a string")
    text = value.strip()
    try:
        _dt.date.fromisoformat(text)
        return text
    except ValueError:
        pass
    try:
        _dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
        return text
    except ValueError as exc:
        raise ManifestError(
            "invalid_created_at", "created_at must be an ISO date or timestamp"
        ) from exc


def _validate_verify(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ManifestError("invalid_verify", "verify must be a mapping")
    unknown = set(value) - _ALLOWED_VERIFY
    if unknown:
        raise ManifestError("invalid_verify", "verify contains an unknown field")
    if "command" not in value or "expect_exit" not in value:
        raise ManifestError(
            "invalid_verify", "verify requires command and expect_exit"
        )
    command = value["command"]
    if not isinstance(command, str) or not command.strip():
        raise ManifestError("invalid_verify", "verify.command must be a non-empty string")
    command = command.strip()
    if len(command) > 512 or any(ch in command for ch in "\r\n\0"):
        raise ManifestError("invalid_verify", "verify.command is not a single safe line")
    expect_exit = value["expect_exit"]
    if isinstance(expect_exit, bool) or not isinstance(expect_exit, int):
        raise ManifestError("invalid_verify", "verify.expect_exit must be an integer")
    return {"command": command, "expect_exit": expect_exit}


def parse_skill_md(text: str) -> SkillDocument:
    """Parse and validate a SKILL.md document.

    The accepted frontmatter is intentionally narrower than YAML: only the five
    documented fields, duplicate keys rejected, and a small deterministic subset
    of scalar syntax (plain, quoted, literal and folded block scalars).
    """

    if not isinstance(text, str):
        raise ManifestError("invalid_manifest", "SKILL.md must be text")
    if "\0" in text:
        raise ManifestError("binary_content", "SKILL.md contains binary data")
    if len(text.encode("utf-8")) > MAX_MANIFEST_BYTES:
        raise ManifestError("manifest_too_large", "SKILL.md exceeds the manifest limit")
    match = _FRONTMATTER_RE.match(text)
    if match is None:
        raise ManifestError(
            "invalid_frontmatter",
            "SKILL.md must start with a YAML frontmatter block",
        )
    frontmatter = match.group(1)
    lines = frontmatter.splitlines()
    values: dict[str, Any] = {}
    for key, rest, block in _collect_entries(lines):
        if key in values:
            raise ManifestError("invalid_frontmatter", "duplicate frontmatter field")
        if key not in _ALLOWED_TOP:
            raise ManifestError("invalid_frontmatter", "unknown frontmatter field")
        values[key] = _parse_value(key, rest, block)

    for required in ("name", "description", "created_by", "created_at"):
        if required not in values or values[required] is None:
            raise ManifestError(
                "invalid_frontmatter", f"missing required frontmatter field: {required}"
            )

    name = values["name"]
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        raise ManifestError("invalid_name", "name must be a lowercase slug")
    if len(name) > 64:
        raise ManifestError("invalid_name", "name is too long")
    created_by = values["created_by"]
    if created_by != "autolearn":
        raise ManifestError("invalid_created_by", "created_by must be autolearn")
    created_at = _validate_created_at(values["created_at"])
    description = _validate_description(values["description"])
    verify = _validate_verify(values.get("verify"))
    body = text[match.end() :]
    if not body.strip():
        raise ManifestError("empty_body", "SKILL.md body is empty")
    return SkillDocument(
        name=name,
        description=description,
        created_by=created_by,
        created_at=created_at,
        verify=verify,
        body=body,
        raw_frontmatter=frontmatter,
    )


# ---------------------------------------------------------------------------
# Archive inspection


def _safe_name(name: str) -> str:
    if not isinstance(name, str) or not name:
        raise ManifestError("unsafe_path", "archive entry has an empty name")
    if "\0" in name or "\\" in name:
        raise ManifestError("unsafe_path", "archive entry contains a forbidden character")
    if name.startswith("/") or re.match(r"^[A-Za-z]:", name):
        raise ManifestError("unsafe_path", "archive entry uses an absolute path")
    if "//" in name:
        raise ManifestError("unsafe_path", "archive entry contains an empty segment")
    for index, ch in enumerate(name):
        if ord(ch) < 32 or ord(ch) == 127:
            raise ManifestError(
                "unsafe_path", "archive entry contains a control character"
            )
    segments = name.split("/")
    for segment in segments:
        if segment in {".", ".."}:
            raise ManifestError("unsafe_path", "archive entry contains a traversal segment")
        if segment != segment.strip():
            raise ManifestError(
                "unsafe_path", "archive entry has leading or trailing whitespace"
            )
    if segments[-1] == "" and len(segments) == 1:
        raise ManifestError("unsafe_path", "archive entry is not a file")
    return name


def _is_policy_path(name: str) -> bool:
    lowered = name.casefold().rstrip("/")
    basename = lowered.rsplit("/", 1)[-1]
    if basename in _POLICY_BASENAMES:
        return True
    if lowered.endswith(".env") or "/.env." in f"/{lowered}":
        return True
    if any(lowered.startswith(prefix) for prefix in _POLICY_PREFIXES):
        return True
    return any(lowered.endswith(ext) for ext in _EXECUTABLE_EXTENSIONS)


def _looks_executable(name: str, content: bytes) -> bool:
    lowered = name.casefold()
    if any(lowered.endswith(ext) for ext in _EXECUTABLE_EXTENSIONS):
        return True
    if content.startswith(b"#!"):
        return True
    return any(content.startswith(magic) for magic in _EXECUTABLE_MAGIC)


def _binary_content(content: bytes) -> bool:
    if b"\0" in content:
        return True
    return any(content.startswith(magic) for magic in _EXECUTABLE_MAGIC)


def inspect_archive(data: bytes, expected_name: str | None = None) -> ArchiveInspection:
    """Inspect a ZIP archive without extracting it to disk."""

    digest = archive_digest(data)
    findings: list[Finding] = []
    files: dict[str, bytes] = {}
    document: SkillDocument | None = None
    manifest_text: str | None = None

    if len(data) > MAX_ARCHIVE_BYTES:
        findings.append(
            Finding("archive_too_large", "archive exceeds the compressed size limit")
        )
        return ArchiveInspection(digest, files, findings, document, manifest_text)
    if not data:
        findings.append(Finding("invalid_archive", "archive is empty"))
        return ArchiveInspection(digest, files, findings, document, manifest_text)
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except (zipfile.BadZipFile, OSError):
        findings.append(Finding("invalid_archive", "archive is not a valid ZIP file"))
        return ArchiveInspection(digest, files, findings, document, manifest_text)

    with archive:
        infos = archive.infolist()
        if len(infos) > MAX_ARCHIVE_ENTRIES:
            findings.append(
                Finding("too_many_entries", "archive contains too many entries")
            )
            return ArchiveInspection(digest, files, findings, document, manifest_text)
        # ZIP has no hardlink entry type.  Symlinks and special Unix modes are
        # rejected below, and duplicate/case-colliding names are rejected as the
        # available aliasing control.
        total_uncompressed = sum(int(info.file_size) for info in infos)
        if total_uncompressed > MAX_UNPACKED_BYTES:
            findings.append(
                Finding("unpacked_too_large", "archive expands beyond the size limit")
            )
            return ArchiveInspection(digest, files, findings, document, manifest_text)
        if (
            total_uncompressed > 2 * 1024 * 1024
            and total_uncompressed / max(1, len(data)) > 100
        ):
            findings.append(
                Finding("compression_ratio", "archive has an unsafe compression ratio")
            )

        seen: set[str] = set()
        read_total = 0
        for info in infos:
            try:
                name = _safe_name(info.filename)
            except ManifestError as exc:
                findings.append(Finding(exc.code, str(exc)))
                continue
            key = name.casefold()
            if key in seen:
                findings.append(
                    Finding("duplicate_path", "archive contains duplicate entry names")
                )
                continue
            seen.add(key)

            if info.flag_bits & 0x1:
                findings.append(
                    Finding("encrypted_entry", "archive contains an encrypted entry")
                )
                continue
            is_directory = info.is_dir() or name.endswith("/")
            mode = 0
            if info.create_system == 3:
                mode = (info.external_attr >> 16) & 0xFFFF
                file_type = stat.S_IFMT(mode)
                if file_type == stat.S_IFLNK:
                    findings.append(
                        Finding("symlink_entry", "archive contains a symbolic link")
                    )
                    continue
                if file_type not in {0, stat.S_IFREG, stat.S_IFDIR}:
                    findings.append(
                        Finding("special_file", "archive contains a special file")
                    )
                    continue
                if file_type == stat.S_IFDIR and not is_directory:
                    findings.append(
                        Finding("unsafe_path", "archive directory entry is inconsistent")
                    )
                    continue
                if file_type == stat.S_IFREG and is_directory:
                    findings.append(
                        Finding("unsafe_path", "archive file entry is inconsistent")
                    )
                    continue
                if not is_directory and mode & 0o111:
                    findings.append(
                        Finding("executable_file", "archive contains an executable file")
                    )
                if not is_directory and mode & 0o7000:
                    findings.append(
                        Finding("permission_bits", "archive sets special permission bits")
                    )
                if not is_directory and mode & 0o022:
                    findings.append(
                        Finding(
                            "insecure_mode",
                            "archive grants group or world write permission",
                        )
                    )

            if is_directory:
                if name.rstrip("/") != MANIFEST_NAME:
                    findings.append(
                        Finding("extra_file", "archive contains an unexpected entry")
                    )
                continue

            size = int(info.file_size)
            if size > MAX_SKILL_FILE_BYTES:
                findings.append(
                    Finding("file_too_large", "archive contains a file over the size limit")
                )
                continue
            if name == MANIFEST_NAME and size > MAX_MANIFEST_BYTES:
                findings.append(
                    Finding("manifest_too_large", "SKILL.md exceeds the manifest limit")
                )
            compressed = int(info.compress_size)
            if size > 512 * 1024 and (
                compressed == 0 or size / max(1, compressed) > 200
            ):
                findings.append(
                    Finding("compression_ratio", "archive entry has an unsafe compression ratio")
                )
            if read_total + size > MAX_UNPACKED_BYTES:
                findings.append(
                    Finding("unpacked_too_large", "archive expands beyond the size limit")
                )
                continue
            # Do not trust the declared size alone: a crafted entry can
            # understate it.  Spend from one cumulative unpacked-byte budget.
            remaining = max(0, MAX_UNPACKED_BYTES - read_total)
            read_limit = min(MAX_SKILL_FILE_BYTES, remaining)
            try:
                with archive.open(info) as handle:
                    content = handle.read(read_limit + 1)
            except (zipfile.BadZipFile, RuntimeError, OSError, ValueError):
                findings.append(
                    Finding("invalid_archive", "archive entry could not be read")
                )
                continue
            if len(content) > read_limit:
                finding = (
                    "file_too_large"
                    if remaining >= MAX_SKILL_FILE_BYTES
                    else "unpacked_too_large"
                )
                findings.append(
                    Finding(finding, "archive contains a file over the size limit")
                )
                continue
            read_total += len(content)
            files[name] = content

            if name != MANIFEST_NAME:
                findings.append(
                    Finding("extra_file", "archive contains an unexpected file")
                )
                if _is_policy_path(name):
                    findings.append(
                        Finding(
                            "policy_change",
                            "archive contains an agent policy or executable path",
                        )
                    )
                if _looks_executable(name, content):
                    findings.append(
                        Finding("executable_file", "archive contains executable content")
                    )
                if _binary_content(content):
                    findings.append(
                        Finding("binary_content", "archive contains binary content")
                    )

        manifest = files.get(MANIFEST_NAME)
        if manifest is None:
            findings.append(
                Finding("missing_manifest", "archive does not contain a root SKILL.md")
            )
        else:
            if _binary_content(manifest):
                findings.append(
                    Finding("binary_content", "SKILL.md contains binary content")
                )
            try:
                decoded = manifest.decode("utf-8")
            except UnicodeDecodeError:
                findings.append(
                    Finding("binary_content", "SKILL.md is not valid UTF-8 text")
                )
                findings.append(
                    Finding("invalid_manifest", "SKILL.md could not be parsed as text")
                )
            else:
                if len(manifest) <= MAX_MANIFEST_BYTES:
                    manifest_text = decoded
                    try:
                        document = parse_skill_md(decoded)
                    except ManifestError as exc:
                        findings.append(Finding(exc.code, str(exc)))
                else:
                    manifest_text = decoded[:MAX_MANIFEST_BYTES]
                if document is not None and expected_name is not None:
                    if document.name != expected_name:
                        findings.append(
                            Finding(
                                "name_mismatch",
                                "SKILL.md name does not match the submission",
                            )
                        )

    return ArchiveInspection(digest, files, findings, document, manifest_text)
