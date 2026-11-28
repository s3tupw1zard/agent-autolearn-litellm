import json
import subprocess
import sys
from pathlib import Path

import pytest

from config import ConfigError, load_config
from litellm_memory import LiteLLMMemoryBackend
from storage import open_memory_backend, open_skills_backend


def test_local_memory_backend_preserves_registry_semantics(tmp_path):
    persona = tmp_path / "default"
    backend = open_memory_backend(load_config(tmp_path, environ={}), persona)
    memory = backend.add("Remember this", pinned=True, topics=["testing"])
    assert backend.add("Remember this") == memory
    user = backend.add("Prefer the local store", type="user")
    assert backend.load_active() == [memory, user]
    assert backend.find_by_text("Remember this") == memory
    assert json.loads((persona / "memories.jsonl").read_text().splitlines()[0]) == memory

    memory_id = memory["id"]
    backend.set_pinned(memory_id, False)
    backend.set_status(memory_id, "evicted", "2026-01-01")
    assert backend.load_active() == [user]
    restored = backend.reinforce(memory_id, "2026-01-02")
    assert restored["status"] == "active"
    assert restored["pinned"] is False
    restored["score"] = 2
    backend.update(restored)
    assert backend.get(memory_id) == restored
    assert backend.remove(user["id"])
    assert not backend.remove(user["id"])
    backend.save([])
    assert backend.load() == []


def skill_paths(tmp_path):
    skills = tmp_path / "skills"
    return skills, skills / ".archive", skills / ".usage.json"


def test_local_skills_backend_preserves_content_and_usage(tmp_path):
    skills, archive, usage_file = skill_paths(tmp_path)
    archive.mkdir(parents=True)
    backend = open_skills_backend(load_config(tmp_path, environ={}), skills, archive, usage_file)
    assert backend.load_usage() == {}
    usage_file.write_text("not JSON")
    assert backend.load_usage() == {}
    backend.create("local-skill", "# Existing skill\n")
    with pytest.raises(FileExistsError):
        backend.create("local-skill", "duplicate")
    backend.replace("local-skill", backend.read("local-skill") + "\n- New rule\n")
    assert (skills / "local-skill" / "SKILL.md").read_text() == "# Existing skill\n\n- New rule\n"
    backend.save_usage({"local-skill": {"description": "Überblick"}})
    assert "Überblick" in usage_file.read_text()
    assert backend.load_usage()["local-skill"]["description"] == "Überblick"
    backend.archive("local-skill")
    assert (archive / "local-skill" / "SKILL.md").exists()
    with pytest.raises(FileNotFoundError):
        backend.read("local-skill")
    backend.create("local-skill", "new revision")
    with pytest.raises(FileExistsError):
        backend.archive("local-skill")


@pytest.mark.parametrize("name", ["", "..", "../outside", "/root", r"C:\root", r"nested\name"])
def test_skill_paths_reject_non_slug_names(tmp_path, name):
    backend = open_skills_backend(load_config(tmp_path, environ={}), *skill_paths(tmp_path))
    with pytest.raises(ConfigError, match="expected a non-empty slug"):
        backend.create(name, "")
    assert not (tmp_path / "skills").exists()


def test_skill_paths_reject_content_symlinks_outside_the_store(tmp_path):
    skills, archive, usage = skill_paths(tmp_path)
    skill = skills / "sample"
    skill.mkdir(parents=True)
    outside = tmp_path / "outside.md"
    outside.write_text("original")
    (skill / "SKILL.md").symlink_to(outside)
    backend = open_skills_backend(load_config(tmp_path, environ={}), skills, archive, usage)
    with pytest.raises(ConfigError, match="path inside the configured store"):
        backend.replace("sample", "cannot escape")
    assert outside.read_text() == "original"


@pytest.mark.parametrize("family", ["memory", "skills"])
def test_remote_selection_fails_closed_without_affecting_other_backend(tmp_path, monkeypatch, family):
    ref = "AUTOLEARN_LITELLM_STORAGE_KEY_FAKE"
    settings = tmp_path / "litellm.yaml"
    settings.write_text(f"{family}: {{backend: litellm}}\n")
    persona = tmp_path / "persona"
    memory = lambda config: open_memory_backend(config, persona)
    skills = lambda config: open_skills_backend(config, *skill_paths(tmp_path))
    selected, other = (memory, skills) if family == "memory" else (skills, memory)

    with pytest.raises(ConfigError, match=rf"{family}.*not configured: storage credential"):
        selected(load_config(tmp_path, environ={}))

    with settings.open("a") as file:
        file.write(f"litellm:\n  storage_key_ref: env:{ref}\n")
    config = load_config(tmp_path, environ={})
    monkeypatch.delenv(ref, raising=False)
    with pytest.raises(ConfigError, match=rf"{family}.*not configured: storage credential") as error:
        selected(config)
    assert ref not in str(error.value)

    monkeypatch.setenv(ref, "storage-fake")
    with pytest.raises(ConfigError, match=rf"{family}.*not configured: base URL"):
        selected(config)
    with settings.open("a") as file:
        file.write("  base_url: https://proxy.example\n")
    config = load_config(tmp_path, environ={})
    if family == "memory":
        backend = selected(config)
        assert isinstance(backend, LiteLLMMemoryBackend)
        backend.close()
    else:
        with pytest.raises(ConfigError, match=rf"{family}.*not available yet") as error:
            selected(config)
        assert "storage-fake" not in str(error.value)
    assert not persona.exists()
    assert not (tmp_path / "skills").exists()
    assert other(config)


def run_cli(home, *args):
    return subprocess.run(
        [sys.executable, str(Path(__file__).with_name("autolearn.py")), *args],
        env={"AUTOLEARN_HOME": str(home), "AGENTS_SKILLS_DIR": str(home / "discovery"), "HOME": str(home)},
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize(("family", "command", "other"), [
    ("memory", ("memory", "add", "never persisted"), ("skill", "list")),
    ("skills", ("skill", "create", "never persisted", "no writes"), ("memory", "list")),
    ("memory", ("ui", "--no-browser"), ("skill", "list")),
    ("memory", ("curator", "run"), ("skill", "list")),
])
def test_cli_remote_failure_precedes_local_initialization(tmp_path, family, command, other):
    (tmp_path / "litellm.yaml").write_text(f"{family}: {{backend: litellm}}\n")
    result = run_cli(tmp_path, *command)
    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr == (
        f"Autolearn configuration error: {family} LiteLLM backend not configured: "
        "storage credential is unavailable\n"
    )
    assert list(tmp_path.iterdir()) == [tmp_path / "litellm.yaml"]
    assert run_cli(tmp_path, *other).returncode == 0


def test_cli_rejects_persona_paths_before_creating_store(tmp_path):
    result = run_cli(tmp_path, "memory", "--persona", "../outside", "add", "never persisted")
    assert result.returncode == 1
    assert "persona: expected a name inside the local persona store" in result.stderr
    assert "../outside" not in result.stderr
    assert list(tmp_path.iterdir()) == []


def test_cli_still_reads_legacy_flat_memory(tmp_path):
    (tmp_path / "memory.md").write_text("# Autolearn Memory\n\n- Legacy entry\n")
    result = run_cli(tmp_path, "memory", "add", "New entry")
    assert result.returncode == 0, result.stderr
    records = (tmp_path / "personas" / "default" / "memories.jsonl").read_text().splitlines()
    assert [json.loads(record)["text"] for record in records] == ["Legacy entry", "New entry"]


def test_cli_default_uses_existing_persona_files(tmp_path):
    for args, expected in [
        (("memory", "add", "Existing workflow"), "Memory updated: Existing workflow"),
        (("user", "add", "Prefer local"), "User profile updated: Prefer local"),
        (("memory", "compose"), "memory.context.md"),
        (("skill", "create", "Example Skill", "Description"), "Created skill: example-skill"),
        (("skill", "patch", "Example Skill", "Instructions", "New rule"), "Patched skill: example-skill"),
        (("skill", "list"), "example-skill [active] uses=0 patches=1"),
        (("skill", "archive", "Example Skill"), "Archived skill: example-skill"),
    ]:
        result = run_cli(tmp_path, *args)
        assert result.returncode == 0, result.stderr
        assert expected in result.stdout
    persona = tmp_path / "personas" / "default"
    assert (persona / "memories.jsonl").exists()
    assert "Existing workflow" in (persona / "memory.context.md").read_text()
    skills = persona / "skills"
    assert "- New rule" in (skills / ".archive" / "example-skill" / "SKILL.md").read_text()
    assert json.loads((skills / ".usage.json").read_text())["example-skill"]["state"] == "archived"
    assert not (tmp_path / "discovery" / "example-skill").is_symlink()
