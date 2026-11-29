import io
import stat
import zipfile

import pytest

from skill_manifest import (
    MANIFEST_NAME,
    SkillFormatError,
    archive_digest,
    build_skill_archive,
    extract_skill_archive,
    parse_skill,
    project_skill,
    read_skill_archive,
)

BODY = "\n# Sample Skill\n\nKeep this body byte-for-byte.   \n"
SAMPLE = f"""---
name: sample-skill
description: |
  A useful skill
created_by: autolearn
created_at: "2026-01-01"
verify:
  command: "pytest -q"
  expect_exit: 0
---
{BODY}"""


def test_projection_keeps_the_body_and_the_supported_frontmatter():
    markdown = parse_skill(SAMPLE)
    assert markdown.name == "sample-skill"
    assert markdown.description == "A useful skill\n"
    assert markdown.created_by == "autolearn"
    assert markdown.created_at == "2026-01-01"
    assert markdown.verify == {"command": "pytest -q", "expect_exit": 0}
    assert markdown.body == BODY
    assert markdown.text.endswith(BODY)
    assert project_skill(SAMPLE) == markdown.text
    assert project_skill(markdown.text) == markdown.text


def test_projection_without_verify_is_still_deterministic():
    source = """---
created_at: "2026-01-01"
created_by: autolearn
description: Plain description
name: plain-skill
---

Body.
"""
    first = project_skill(source)
    assert "verify:" not in first
    assert 'description: "Plain description"' in first
    assert project_skill(first) == first


@pytest.mark.parametrize(
    ("source", "message"),
    [
        ("# no frontmatter\n", "delimited by ---"),
        (SAMPLE.replace("name: sample-skill", "name: Bad Name"), "lowercase slug"),
        (SAMPLE.replace("name: sample-skill", "name: sample-skill\nclaims: []"), "unsupported field"),
        (SAMPLE.replace("description: |\n  A useful skill", 'description: ""'), "description"),
        (SAMPLE.replace("created_by: autolearn", "created_by: manual"), "created_by"),
        (SAMPLE.replace('created_at: "2026-01-01"', 'created_at: "not-a-date"'), "created_at"),
        (SAMPLE.replace("  expect_exit: 0", "  expect_exit: 0\n  extra: true"), "unsupported verify"),
        (SAMPLE.replace("  command: \"pytest -q\"", "  command: \"\""), "verify.command"),
        (SAMPLE.replace("  expect_exit: 0", "  expect_exit: true"), "verify.expect_exit"),
    ],
)
def test_projection_rejects_unpublished_frontmatter(source, message):
    with pytest.raises(SkillFormatError, match=message):
        project_skill(source)


def test_projection_rejects_a_mismatched_expected_name_and_long_description():
    with pytest.raises(SkillFormatError, match="expected 'other-skill'"):
        project_skill(SAMPLE, expected_name="other-skill")
    too_long = SAMPLE.replace("  A useful skill", "  " + "x" * 1025)
    with pytest.raises(SkillFormatError, match="at most 1024"):
        project_skill(too_long)


def test_archive_is_reproducible_and_contains_only_the_root_manifest():
    first = build_skill_archive(SAMPLE, expected_name="sample-skill")
    second = build_skill_archive(SAMPLE, expected_name="sample-skill")
    assert first == second
    assert archive_digest(first).startswith("sha256:")
    with zipfile.ZipFile(io.BytesIO(first)) as archive:
        infos = archive.infolist()
        assert [info.filename for info in infos] == [MANIFEST_NAME]
        assert infos[0].date_time == (1980, 1, 1, 0, 0, 0)
        assert infos[0].external_attr >> 16 == 0o644
        assert archive.read(MANIFEST_NAME).decode() == parse_skill(SAMPLE).text
    assert read_skill_archive(first, expected_name="sample-skill") == parse_skill(SAMPLE).text


def zip_bytes(entries):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in entries:
            archive.writestr(name, data)
    return buffer.getvalue()


def test_extract_accepts_supporting_files_but_managed_installs_do_not():
    packed = zip_bytes([("SKILL.md", b"---\nname: sample-skill\ndescription: x\ncreated_by: autolearn\ncreated_at: 2026-01-01\n---\n"), ("extra.txt", b"data")])
    files = extract_skill_archive(packed)
    assert set(files) == {"SKILL.md", "extra.txt"}
    with pytest.raises(SkillFormatError, match="only allows SKILL.md"):
        extract_skill_archive(packed, only_manifest=True)


@pytest.mark.parametrize(
    ("entries", "message"),
    [
        ([("extra.txt", b"data")], "SKILL.md"),
        ([("../SKILL.md", b"data")], "dot segments"),
        ([("/absolute/SKILL.md", b"data")], "relative POSIX"),
        ([("nested\\SKILL.md", b"data")], "relative POSIX"),
        ([("C:/SKILL.md", b"data")], "relative POSIX"),
        ([("skills//SKILL.md", b"data")], "relative POSIX"),
        ([("SKILL.md", b"one"), ("skill.md", b"two")], "duplicate"),
        ([("SKILL.md", b"a" * (1024 * 1024 + 1))], "at most 1 MiB"),
    ],
)
def test_extract_rejects_unsafe_or_oversized_archives(entries, message):
    with pytest.raises(SkillFormatError, match=message):
        extract_skill_archive(zip_bytes(entries))


@pytest.mark.parametrize(
    ("entries", "message"),
    [
        ([], "between 1 and 1000"),
        ([("nested/SKILL.md", b"data")], "SKILL.md at the archive root"),
        ([("empty/", b"")], "SKILL.md at the archive root"),
    ],
)
def test_extract_requires_a_root_manifest(entries, message):
    with pytest.raises(SkillFormatError, match=message):
        extract_skill_archive(zip_bytes(entries))

def test_extract_rejects_a_declared_unpacked_size_above_fifty_mebibytes():
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        archive.writestr("SKILL.md", b"\0" * (26 * 1024 * 1024))
        archive.writestr("extra.bin", b"\0" * (25 * 1024 * 1024))
    packed = buffer.getvalue()
    assert len(packed) < 10 * 1024 * 1024
    with pytest.raises(SkillFormatError, match="unpacked size"):
        extract_skill_archive(packed)

def test_extract_rejects_symlinks_encryption_and_too_many_entries():
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        info = zipfile.ZipInfo("SKILL.md")
        info.create_system = 3
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        archive.writestr(info, b"target")
    with pytest.raises(SkillFormatError, match="regular files"):
        extract_skill_archive(buffer.getvalue())

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("SKILL.md", b"data")
    encrypted = bytearray(buffer.getvalue())
    local = encrypted.index(b"PK\x03\x04")
    encrypted[local + 6] |= 1
    central = encrypted.index(b"PK\x01\x02")
    encrypted[central + 8] |= 1
    with pytest.raises(SkillFormatError, match="encrypted"):
        extract_skill_archive(bytes(encrypted))

    with pytest.raises(SkillFormatError, match="1000 entries"):
        extract_skill_archive(zip_bytes([(f"file-{index}.txt", b"x") for index in range(1001)]))


def test_extract_rejects_more_than_ten_mebibytes_before_parsing():
    with pytest.raises(SkillFormatError, match="compressed size"):
        extract_skill_archive(b"x" * (10 * 1024 * 1024 + 1))
