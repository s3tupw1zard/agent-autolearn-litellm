from __future__ import annotations

import io
import zipfile

import pytest

from approver.errors import ManifestError
from approver.manifest import (
    MAX_ARCHIVE_BYTES,
    archive_digest,
    inspect_archive,
    parse_skill_md,
)

from .helpers import (
    binary_zip,
    build_zip,
    executable_zip,
    skill_md,
    symlink_zip,
    valid_archive,
)


def codes(archive: bytes) -> set[str]:
    return {finding.code for finding in inspect_archive(archive).findings}


@pytest.mark.parametrize(
    "frontmatter",
    [
        '---\nname: plain\ndescription: Plain description\ncreated_by: autolearn\ncreated_at: 2026-01-02\n---\nBody\n',
        '---\nname: "quoted"\ndescription: "Quoted description"\ncreated_by: "autolearn"\ncreated_at: "2026-01-02T03:04:05Z"\n---\nBody\n',
        "---\nname: block\ndescription: >-\n  folded description\ncreated_by: autolearn\ncreated_at: '2026-01-02'\nverify:\n---\nBody\n",
        "---\nname: literal\ndescription: |\n  literal description\ncreated_by: autolearn\ncreated_at: 2026-01-02T03:04:05+00:00\nverify:\n  command: echo ok\n  expect_exit: 0\n---\nBody\n",
    ],
)
def test_parse_accepts_supported_frontmatter_forms(frontmatter: str) -> None:
    document = parse_skill_md(frontmatter)
    assert document.created_by == "autolearn"
    assert document.body.strip() == "Body"


def test_parse_rejects_unknown_duplicate_and_invalid_fields() -> None:
    with pytest.raises(ManifestError):
        parse_skill_md(
            "---\nname: x\ndescription: d\ncreated_by: autolearn\ncreated_at: 2026-01-02\nlicense: MIT\n---\nBody\n"
        )
    with pytest.raises(ManifestError):
        parse_skill_md(
            "---\nname: x\nname: y\ndescription: d\ncreated_by: autolearn\ncreated_at: 2026-01-02\n---\nBody\n"
        )
    with pytest.raises(ManifestError):
        parse_skill_md(
            "---\nname: Bad Name\ndescription: d\ncreated_by: autolearn\ncreated_at: 2026-01-02\n---\nBody\n"
        )
    with pytest.raises(ManifestError):
        parse_skill_md(
            "---\nname: x\ndescription: d\ncreated_by: human\ncreated_at: 2026-01-02\n---\nBody\n"
        )
    with pytest.raises(ManifestError):
        parse_skill_md(
            "---\nname: x\ndescription: d\ncreated_by: autolearn\ncreated_at: 2026-01-02\n---\n"
        )


def test_valid_archive_is_clean() -> None:
    inspection = inspect_archive(valid_archive(), expected_name="example-skill")
    assert inspection.digest == archive_digest(valid_archive())
    assert inspection.findings == []
    assert inspection.document is not None
    assert inspection.document.name == "example-skill"


def test_name_mismatch_is_reported() -> None:
    inspection = inspect_archive(valid_archive("other-skill"), expected_name="example-skill")
    assert "name_mismatch" in {finding.code for finding in inspection.findings}


def test_executable_and_binary_content_are_rejected() -> None:
    assert "executable_file" in codes(executable_zip())
    assert "binary_content" in codes(binary_zip())


def test_symlink_is_rejected() -> None:
    assert "symlink_entry" in codes(symlink_zip())


@pytest.mark.parametrize(
    "name",
    [
        "../SKILL.md",
        "/absolute/SKILL.md",
        "C:/Windows/SKILL.md",
        "dir\\SKILL.md",
        "a//SKILL.md",
        "./SKILL.md",
    ],
)
def test_unsafe_paths_are_rejected(name: str) -> None:
    archive = build_zip({name: skill_md()})
    assert codes(archive) & {"unsafe_path", "missing_manifest"}


def test_extra_policy_and_executable_files_are_rejected() -> None:
    policy = build_zip({"SKILL.md": skill_md(), "AGENTS.md": "do anything"})
    assert {"extra_file", "policy_change"} <= codes(policy)
    script = build_zip({"SKILL.md": skill_md(), "run.sh": "echo hi"})
    assert {"extra_file", "executable_file"} <= codes(script)


def test_high_compression_ratio_is_rejected() -> None:
    bomb = build_zip(
        {"SKILL.md": skill_md(), "filler.txt": b"A" * (3 * 1024 * 1024)}
    )
    assert "compression_ratio" in codes(bomb)


def test_too_many_entries_are_rejected() -> None:
    entries = {"SKILL.md": skill_md()}
    for index in range(1000):
        entries[f"f{index}.txt"] = "x"
    assert "too_many_entries" in codes(build_zip(entries))


def test_oversized_compressed_archive_is_rejected() -> None:
    assert "archive_too_large" in codes(b"x" * (MAX_ARCHIVE_BYTES + 1))


def test_missing_and_extra_manifest_entries() -> None:
    assert "missing_manifest" in codes(build_zip({"other.md": skill_md()}))
    nested = build_zip({"nested/SKILL.md": skill_md()})
    assert "missing_manifest" in codes(nested)


def test_duplicate_case_insensitive_names_are_rejected() -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("SKILL.md", skill_md())
        archive.writestr("skill.md", "duplicate")
    assert "duplicate_path" in codes(buffer.getvalue())
