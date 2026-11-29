"""Independent storage boundaries for memory records and skill content."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Literal, Protocol

from config import AutolearnConfig, ConfigError
from litellm_memory import LiteLLMMemoryBackend
from litellm_skills import LiteLLMSkillsBackend
from memory_queue import MemoryQueue
from registry import MemoryRegistry


class MemoryBackend(Protocol):
    """Registry semantics used by the CLI, retention and context composition."""

    def load(self) -> list[dict]: ...
    def load_active(self) -> list[dict]: ...
    def get(self, id: str) -> dict | None: ...
    def find_by_text(self, text: str) -> dict | None: ...
    def add(self, text: str, type: str = "memory", pinned: bool = False,
            topics: list[str] | None = None) -> dict: ...
    def reinforce(self, id: str, when: str | None = None) -> dict | None: ...
    def update(self, record: dict) -> None: ...
    def remove(self, id: str) -> bool: ...
    def set_pinned(self, id: str, value: bool) -> None: ...
    def set_status(self, id: str, status: str, when: str | None = None) -> None: ...
    def save(self, records: list[dict]) -> None: ...


class SkillsBackend(Protocol):
    """Skill Markdown and usage metadata; distribution and approval are separate."""

    def create(self, name: str, content: str) -> None: ...
    def read(self, name: str) -> str: ...
    def replace(self, name: str, content: str) -> None: ...
    def archive(self, name: str) -> None: ...
    def load_usage(self) -> dict: ...
    def save_usage(self, data: dict) -> None: ...


class LocalSkillsBackend:
    """Use the existing skill directories and .usage.json representation."""

    is_local = True

    def __init__(self, skills_dir: Path, archive_dir: Path, usage_file: Path):
        self.skills_dir = skills_dir
        self.archive_dir = archive_dir
        self.usage_file = usage_file

    @staticmethod
    def _skill_dir(root: Path, name: str) -> Path:
        if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name):
            raise ConfigError("skill name: expected a non-empty slug")
        path = root / name
        if not path.resolve().is_relative_to(root.resolve()):
            raise ConfigError("skill directory: expected a path inside the configured store")
        return path

    def _skill_file(self, name: str) -> Path:
        path = self._skill_dir(self.skills_dir, name) / "SKILL.md"
        if not path.resolve().is_relative_to(self.skills_dir.resolve()):
            raise ConfigError("skill content: expected a path inside the configured store")
        return path

    def create(self, name: str, content: str) -> None:
        path = self._skill_file(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("x") as skill:
            skill.write(content)

    def read(self, name: str) -> str:
        path = self._skill_file(name)
        if not path.exists():
            raise FileNotFoundError
        return path.read_text()

    def replace(self, name: str, content: str) -> None:
        self._skill_file(name).write_text(content)

    def archive(self, name: str) -> None:
        source = self._skill_dir(self.skills_dir, name)
        if not source.exists():
            raise FileNotFoundError
        dest = self._skill_dir(self.archive_dir, name)
        if dest.exists():
            raise FileExistsError
        source.rename(dest)

    def load_usage(self) -> dict:
        if self.usage_file.exists():
            try:
                return json.loads(self.usage_file.read_text())
            except (json.JSONDecodeError, OSError):
                pass
        return {}

    def save_usage(self, data: dict) -> None:
        self.usage_file.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def require_local_backend(config: AutolearnConfig, family: Literal["memory", "skills"]) -> None:
    selection = config.memory if family == "memory" else config.skills
    if selection.backend == "local":
        return
    _require_storage_settings(config, family)
    raise ConfigError(f"this command requires the local {family} backend")


def require_skills_backend(config: AutolearnConfig) -> None:
    """Fail closed before initialization when the remote Skills Hub is incomplete."""
    if config.skills.backend == "litellm":
        _require_storage_settings(config, "skills")


def _require_storage_settings(config: AutolearnConfig, family: str) -> None:
    ref = config.litellm.storage_key_ref
    if ref is None or ref.resolve() is None:
        raise ConfigError(f"{family} LiteLLM backend not configured: storage credential is unavailable")
    if config.litellm.base_url is None:
        raise ConfigError(f"{family} LiteLLM backend not configured: base URL is missing")


def open_memory_backend(
    config: AutolearnConfig, persona_dir: Path, *, project: str = "global",
    on_write: Callable[[], None] | None = None,
    queue: MemoryQueue | None = None,
) -> MemoryBackend:
    if config.memory.backend == "local":
        return MemoryRegistry(persona_dir)
    return open_remote_memory(config, persona_dir, project=project, on_write=on_write, queue=queue)


def open_remote_memory(
    config: AutolearnConfig, persona_dir: Path, *, project: str,
    on_write: Callable[[], None] | None = None,
    queue: MemoryQueue | None = None,
) -> LiteLLMMemoryBackend:
    _require_storage_settings(config, "memory")
    return LiteLLMMemoryBackend(config, Path(persona_dir).name, project, on_write=on_write, queue=queue)


def open_skills_backend(
    config: AutolearnConfig, skills_dir: Path, archive_dir: Path, usage_file: Path
) -> SkillsBackend:
    if config.skills.backend == "local":
        return LocalSkillsBackend(skills_dir, archive_dir, usage_file)
    _require_storage_settings(config, "skills")
    return LiteLLMSkillsBackend(config, skills_dir, archive_dir, usage_file)
