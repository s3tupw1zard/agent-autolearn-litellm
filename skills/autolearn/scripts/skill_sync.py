"""Synchronize authorized Skills Hub skills into local managed install roots (A10).

The sync path is deliberately narrow:

* only the restricted storage key is used (no admin routes, never the approver
  admin key);
* only skills the active persona already manages (``created_by: autolearn`` in
  ``.usage.json``) or that are explicitly allowlisted for the active project
  are considered;
* an archive is validated in memory (ZIP structure, limits, paths, entry
  types, manifest frontmatter) before anything is written;
* the live installation is swapped with directory renames after validation,
  and the previous directory is restored when the swap fails;
* deactivation moves the last good directory into ``.archive`` and records the
  last good digest; nothing is deleted;
* a local lock and the legacy-sync guard keep two writers off the same data.

The module talks to the hub through ``SkillsHubClient``; imports of the
approver service (``approver/``) are intentionally absent.
"""

from __future__ import annotations

import json
import os
import shutil
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

from config import AutolearnConfig, ConfigError
from litellm_skills import (
    DownloadedArchive,
    SkillNotFoundError,
    SkillProtocolError,
    SkillsConflictError,
    SkillsHubClient,
    SkillsHubError,
)
from litellm_transport import LiteLLMError
from skill_manifest import (
    SkillFormatError,
    extract_skill_archive,
    parse_skill,
    validate_skill_name,
)

MANAGED_BY = "autolearn"
SYNC_STATE_VERSION = 1
MANIFEST_NAME = "SKILL.md"

EXIT_OK = 0
EXIT_CONFIG = 1
EXIT_USAGE = 2
EXIT_INTEGRITY = 3
EXIT_PARTIAL = 4

_INACTIVE_VISIBILITY = {"archived", "deactivated", "disabled", "unpublished"}
_TRANSIENT_KINDS = {"timeout", "connection"}
_TRANSIENT_STATUSES = {429, 500, 502, 503, 504}


class SkillSyncError(Exception):
    """A sync failure whose message contains no credentials or response bodies."""


class SkillSyncLocked(SkillSyncError):
    """Another sync holds the persona lock."""


@dataclass(frozen=True)
class SyncPaths:
    """All local roots involved in one sync run."""

    persona_dir: Path
    skills_dir: Path
    archive_dir: Path
    usage_file: Path
    discovery_dir: Path
    state_file: Path
    allowlist_file: Path
    lock_file: Path

    @classmethod
    def for_persona(cls, persona_dir: Path, discovery_dir: Path) -> "SyncPaths":
        persona_dir = Path(persona_dir)
        skills_dir = persona_dir / "skills"
        return cls(
            persona_dir=persona_dir,
            skills_dir=skills_dir,
            archive_dir=skills_dir / ".archive",
            usage_file=skills_dir / ".usage.json",
            discovery_dir=Path(discovery_dir),
            state_file=skills_dir / ".skill-sync-state.json",
            allowlist_file=persona_dir / "skill-sync-allowlist.json",
            lock_file=persona_dir / "skill-sync.lock",
        )


@dataclass(frozen=True)
class SyncEntry:
    name: str
    action: str
    version: str | None = None
    digest: str | None = None
    reason: str = ""
    foreign: bool = False


@dataclass
class SyncReport:
    persona: str
    project: str
    dry_run: bool
    entries: list[SyncEntry] = field(default_factory=list)

    @property
    def exit_code(self) -> int:
        actions = {entry.action for entry in self.entries}
        if actions & {"failed", "rejected"}:
            return EXIT_INTEGRITY
        if actions & {"offline", "deferred"}:
            return EXIT_PARTIAL
        return EXIT_OK

    def to_dict(self) -> dict[str, Any]:
        return {
            "persona": self.persona,
            "project": self.project,
            "dry_run": self.dry_run,
            "exit_code": self.exit_code,
            "entries": [
                {
                    "name": entry.name,
                    "action": entry.action,
                    "version": entry.version,
                    "digest": entry.digest,
                    "reason": entry.reason,
                }
                for entry in self.entries
            ],
        }


# ---------------------------------------------------------------------------
# Local state, allowlist and usage files
# ---------------------------------------------------------------------------


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _read_json_object(path: Path) -> dict[str, Any]:
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeError):
        raise SkillSyncError(f"cannot read {path.name}") from None
    try:
        value = json.loads(raw)
    except json.JSONDecodeError:
        raise SkillSyncError(f"cannot parse {path.name}") from None
    if not isinstance(value, dict):
        raise SkillSyncError(f"{path.name} is not a JSON object")
    return value


def load_state(path: Path) -> dict[str, Any]:
    state = _read_json_object(path)
    if not state:
        return {"version": SYNC_STATE_VERSION, "skills": {}}
    if state.get("version") != SYNC_STATE_VERSION:
        raise SkillSyncError("unsupported skill sync state version")
    skills = state.get("skills")
    if not isinstance(skills, dict):
        raise SkillSyncError("skill sync state has no skills map")
    state.setdefault("manual", [])
    return state


def _write_json_atomic(path: Path, value: Mapping[str, Any], *, dry_run: bool) -> None:
    if dry_run:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    data = json.dumps(value, indent=2, sort_keys=True) + "\n"
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def load_allowlist(path: Path) -> dict[str, dict[str, str]]:
    """Return ``{name: {"project": ...}}``; the file is per persona."""
    raw = _read_json_object(path)
    if not raw:
        return {}
    skills = raw.get("skills", raw)
    if not isinstance(skills, dict):
        raise SkillSyncError("skill sync allowlist has no skills map")
    allowlist: dict[str, dict[str, str]] = {}
    for name, entry in skills.items():
        validate_skill_name(name)
        if isinstance(entry, str):
            allowlist[name] = {"project": entry}
        elif isinstance(entry, dict):
            project = entry.get("project", "global")
            if not isinstance(project, str) or not project:
                raise SkillSyncError(f"allowlist entry for {name} has no project")
            allowlist[name] = {"project": project}
        else:
            raise SkillSyncError(f"allowlist entry for {name} is malformed")
    return allowlist


def _add_to_allowlist(
    path: Path,
    allowlist: dict[str, dict[str, str]],
    names: Iterable[str],
    project: str,
    *,
    dry_run: bool,
) -> dict[str, dict[str, str]]:
    """Add names to the in-memory allowlist and persist unless dry-running."""
    updated = dict(allowlist)
    for name in names:
        validate_skill_name(name)
        updated[name] = {"project": project}
    if not dry_run:
        _write_json_atomic(path, {"skills": updated}, dry_run=False)
    return updated


def _usage_entries(path: Path) -> dict[str, Any]:
    entries = _read_json_object(path)
    allowed = {}
    for name, value in entries.items():
        validate_skill_name(name)
        if not isinstance(value, dict):
            raise SkillSyncError(f"usage entry for {name} is malformed")
        allowed[name] = value
    return allowed


def _is_managed(entry: Mapping[str, Any] | None) -> bool:
    return bool(entry) and entry.get("created_by") == MANAGED_BY


# ---------------------------------------------------------------------------
# Hub metadata
# ---------------------------------------------------------------------------


def _hub_version(meta: Mapping[str, Any]) -> str | None:
    value = meta.get("version")
    return value if isinstance(value, str) and value else None


def _hub_revision(meta: Mapping[str, Any]) -> str | None:
    for key in ("updated_at", "revision", "etag"):
        value = meta.get(key)
        if isinstance(value, str) and value:
            return value
        if isinstance(value, int) and not isinstance(value, bool):
            return str(value)
    return None


def _hub_digest(meta: Mapping[str, Any]) -> str | None:
    for key in ("digest", "archive_digest"):
        value = meta.get(key)
        if value is None:
            continue
        if (
            not isinstance(value, str)
            or not value.startswith("sha256:")
            or len(value) != 71
            or any(character not in "0123456789abcdef" for character in value[7:])
        ):
            raise SkillProtocolError("skill metadata carries a malformed archive digest")
        return value
    return None


def _hub_inactive(meta: Mapping[str, Any]) -> bool:
    if meta.get("archived") is True or meta.get("is_active") is False or meta.get("enabled") is False:
        return True
    visibility = meta.get("visibility")
    if isinstance(visibility, str) and visibility.lower() in _INACTIVE_VISIBILITY:
        return True
    status = meta.get("status")
    return isinstance(status, str) and status.lower() in _INACTIVE_VISIBILITY


def _transient(error: LiteLLMError) -> bool:
    # 401/403 raise the base class: a bad key or role is not transient either.
    return error.status in _TRANSIENT_STATUSES or error.kind in _TRANSIENT_KINDS


# ---------------------------------------------------------------------------
# Filesystem installation
# ---------------------------------------------------------------------------


def _ensure_root(path: Path, *, dry_run: bool) -> Path:
    resolved = path.resolve()
    if not dry_run:
        resolved.mkdir(parents=True, exist_ok=True)
    return resolved


def _inside(root: Path, candidate: Path) -> bool:
    try:
        candidate.resolve().relative_to(root.resolve())
    except (OSError, ValueError):
        return False
    return True


def _discovery_link_state(link: Path, target: Path) -> str:
    """Return ``missing``, ``managed`` or ``manual`` for a discovery entry."""
    if not link.is_symlink():
        if link.exists():
            return "manual"
        return "missing"
    try:
        resolved = link.resolve(strict=False)
    except OSError:
        return "manual"
    return "managed" if resolved == target.resolve() else "manual"


def _write_manifest(directory: Path, content: bytes) -> None:
    path = directory / MANIFEST_NAME
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(content)
        handle.flush()
        os.fsync(handle.fileno())


def _swap_into_place(staging: Path, target: Path, backup: Path) -> None:
    """Rename staging over target, restoring target if anything fails."""
    moved = False
    if target.exists() or target.is_symlink():
        os.rename(target, backup)
        moved = True
    try:
        os.rename(staging, target)
    except BaseException:
        if moved:
            try:
                os.rename(backup, target)
            except OSError:
                raise SkillSyncError("cannot restore the previous skill installation") from None
        raise
    if moved:
        shutil.rmtree(backup, ignore_errors=True)


def _install(
    paths: SyncPaths,
    name: str,
    manifest: bytes,
    *,
    dry_run: bool,
) -> str:
    """Install the validated manifest and return the action label."""
    if dry_run:
        return "would-update" if (paths.skills_dir / name).exists() else "would-install"

    root = _ensure_root(paths.skills_dir, dry_run=False)
    target = root / name
    if not _inside(root, target):
        raise SkillSyncError("skill install path escapes the managed root")
    if target.is_symlink() or (target.exists() and not target.is_dir()):
        raise SkillSyncError("skill install target is not a managed directory")

    token = uuid.uuid4().hex
    staging = root / f".sync-{name}-{token}.tmp"
    backup = root / f".sync-{name}-{token}.old"
    try:
        staging.mkdir(mode=0o700, parents=False, exist_ok=False)
        _write_manifest(staging, manifest)
        action = "updated" if target.exists() else "installed"
        _swap_into_place(staging, target, backup)
    except BaseException as error:
        shutil.rmtree(staging, ignore_errors=True)
        if isinstance(error, OSError):
            raise SkillSyncError("cannot install skill into the managed root") from None
        raise
    finally:
        if backup.exists() and target.exists():
            shutil.rmtree(backup, ignore_errors=True)
    return action


def _link_discovery(paths: SyncPaths, name: str, *, dry_run: bool) -> None:
    target = (paths.skills_dir / name).resolve()
    link = paths.discovery_dir / name
    if dry_run:
        return
    discovery = _ensure_root(paths.discovery_dir, dry_run=False)
    link = discovery / name
    if link.parent != discovery:
        raise SkillSyncError("skill discovery path escapes the discovery root")
    token = uuid.uuid4().hex
    temporary = discovery / f".{name}-{token}.link"
    try:
        os.symlink(target, temporary)
        os.replace(temporary, link)
    except OSError:
        raise SkillSyncError("cannot publish the skill discovery link") from None
    finally:
        temporary.unlink(missing_ok=True)


def _unlink_discovery(paths: SyncPaths, name: str) -> str:
    link = paths.discovery_dir / name
    if link.is_symlink():
        try:
            resolved = link.resolve(strict=False)
        except OSError:
            return "manual"
        if not _inside(paths.skills_dir, resolved):
            return "manual"
        link.unlink()
        return "removed"
    return "missing" if not link.exists() else "manual"


def _archive_name(paths: SyncPaths, name: str) -> Path:
    archive = paths.archive_dir / name
    if archive.exists():
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        previous = paths.archive_dir / f"{name}.previous-{stamp}-{uuid.uuid4().hex[:8]}"
        os.rename(archive, previous)
    return archive


def _deactivate(paths: SyncPaths, name: str, *, dry_run: bool) -> str:
    if dry_run:
        return "would-deactivate"
    root = paths.skills_dir.resolve()
    target = root / name
    if target.exists():
        if target.is_symlink() or not target.is_dir():
            raise SkillSyncError("managed skill path is not a directory")
        paths.archive_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.rename(target, _archive_name(paths, name))
        except OSError:
            raise SkillSyncError("cannot move the managed skill into the archive") from None
    _unlink_discovery(paths, name)
    return "deactivated"


# ---------------------------------------------------------------------------
# Sync engine
# ---------------------------------------------------------------------------


def _sync_scope(
    usage: Mapping[str, Any],
    allowlist: Mapping[str, Mapping[str, str]],
    project: str,
) -> list[str]:
    names = {name for name, entry in usage.items() if _is_managed(entry)}
    for name, entry in allowlist.items():
        allowed_project = entry.get("project", "global")
        if allowed_project in ("*", project):
            names.add(name)
    return sorted(names)


def _local_conflict(paths: SyncPaths, usage: Mapping[str, Any], name: str) -> str | None:
    """Return a reason when the name is not safe to manage."""
    entry = usage.get(name)
    if entry is not None and not _is_managed(entry):
        return "local skill is manual or foreign"
    target = paths.skills_dir / name
    if (target.exists() or target.is_symlink()) and entry is None:
        return "install target exists without a managed usage entry"
    if target.is_symlink() or (target.exists() and not target.is_dir()):
        return "install target is not a regular managed directory"
    link_state = _discovery_link_state(paths.discovery_dir / name, target)
    if link_state == "manual":
        return "discovery entry is not managed by autolearn"
    return None


def _record_usage(
    usage: dict[str, Any],
    name: str,
    *,
    version: str | None,
    digest: str | None,
    now: str,
) -> None:
    entry = usage.get(name)
    if not isinstance(entry, dict):
        entry = {
            "created_by": MANAGED_BY,
            "created_at": now,
            "use_count": 0,
            "patch_count": 0,
        }
    entry["created_by"] = MANAGED_BY
    entry["state"] = entry.get("state") or "active"
    entry["last_activity_at"] = now
    entry["synced_at"] = now
    if version is not None:
        entry["synced_version"] = version
    if digest is not None:
        entry["synced_digest"] = digest
    usage[name] = entry


def run_sync(
    config: AutolearnConfig,
    paths: SyncPaths,
    *,
    persona: str,
    project: str,
    allow: Iterable[str] = (),
    dry_run: bool = False,
    offline: bool = False,
    client: Any | None = None,
    environ: Mapping[str, str] | None = None,
) -> SyncReport:
    """Run one synchronization cycle and return a report.

    The function never raises for per-skill hub failures; it records them.
    Configuration and untrusted local state raise ``ConfigError`` or
    ``SkillSyncError`` before any local write.
    """
    environment = os.environ if environ is None else environ
    if config.skills.backend != "litellm":
        raise ConfigError("skill sync requires skills.backend=litellm")
    if environment.get("AUTOLEARN_SYNC_API_KEY"):
        raise ConfigError("skill sync requires legacy sync to be stopped; unset AUTOLEARN_SYNC_API_KEY")

    report = SyncReport(persona=persona, project=project, dry_run=dry_run)
    allowlist = load_allowlist(paths.allowlist_file)
    if allow:
        allowlist = _add_to_allowlist(
            paths.allowlist_file, allowlist, allow, project, dry_run=dry_run
        )
    usage = _usage_entries(paths.usage_file)
    state = load_state(paths.state_file)
    state["persona"] = persona
    state["project"] = project
    managed_state: dict[str, Any] = state.setdefault("skills", {})
    manual_names: set[str] = set(state.get("manual", []))

    names = _sync_scope(usage, allowlist, project)
    if not names:
        report.entries.append(SyncEntry("", "noop", reason="no managed or allowlisted skills"))
        if not dry_run:
            _write_json_atomic(paths.state_file, state, dry_run=False)
        return report

    if offline:
        for name in names:
            record = managed_state.get(name, {})
            if record.get("state") == "active":
                report.entries.append(
                    SyncEntry(name, "offline", record.get("version"), record.get("digest"),
                              "using last good version")
                )
            else:
                report.entries.append(SyncEntry(name, "offline", reason="no last good version"))
        return report

    owned_client = client is None
    hub = client if client is not None else SkillsHubClient(config)
    try:
        try:
            catalog = {
                str(meta.get("name")): meta
                for meta in hub.list_skills()
                if isinstance(meta, dict)
            }
        except LiteLLMError as error:
            for name in names:
                record = managed_state.get(name, {})
                action = "offline" if record.get("state") == "active" else "deferred"
                report.entries.append(
                    SyncEntry(name, action, record.get("version"), record.get("digest"),
                              f"hub listing failed ({error.kind} {error.status or ''})".strip())
                )
            return report
        _sync_each(hub, paths, names, catalog, usage, managed_state, report, dry_run, manual_names)
    finally:
        if owned_client:
            hub.close()

    if not dry_run:
        state["manual"] = sorted(manual_names)
        state["updated_at"] = _utc_now()
        _write_json_atomic(paths.state_file, state, dry_run=False)
        _write_json_atomic(paths.usage_file, usage, dry_run=False)
    return report


def _sync_each(
    hub: Any,
    paths: SyncPaths,
    names: list[str],
    catalog: Mapping[str, Mapping[str, Any]],
    usage: dict[str, Any],
    managed_state: dict[str, Any],
    report: SyncReport,
    dry_run: bool,
    manual_names: set[str],
) -> None:
    for name in names:
        try:
            entry = _sync_one(
                hub, paths, usage, managed_state, name, catalog.get(name),
                dry_run=dry_run,
            )
        except (SkillFormatError, SkillProtocolError) as error:
            entry = SyncEntry(name, "rejected", reason=str(error))
        except SkillNotFoundError:
            entry = SyncEntry(name, "rejected", reason="archive is not available for this revision")
        except (SkillsConflictError, SkillsHubError) as error:
            entry = SyncEntry(name, "deferred", reason=f"hub error ({error.status or error.kind})")
        except LiteLLMError as error:
            entry = SyncEntry(
                name,
                "deferred" if _transient(error) else "failed",
                reason=f"hub error ({error.kind} {error.status or ''})".strip(),
            )
        except SkillSyncError as error:
            entry = SyncEntry(name, "failed", reason=str(error))
        report.entries.append(entry)
        if entry.action in {"installed", "updated", "unchanged", "metadata"}:
            record = managed_state.setdefault(name, {})
            record["state"] = "active"
            record["version"] = entry.version
            record["digest"] = entry.digest
            meta = catalog.get(name)
            if isinstance(meta, Mapping):
                record["hub_revision"] = _hub_revision(meta)
            record["installed_at"] = record.get("installed_at") or _utc_now()
            record["last_seen_at"] = _utc_now()
            if entry.digest:
                record["last_good"] = {
                    "version": entry.version,
                    "digest": entry.digest,
                    "path": str(paths.skills_dir / name),
                }
            _record_usage(usage, name, version=entry.version, digest=entry.digest, now=_utc_now())
        elif entry.action == "deactivated":
            record = managed_state.setdefault(name, {})
            record["state"] = "deactivated"
            record["deactivated_at"] = _utc_now()
            record["last_good"] = {
                "version": record.get("version"),
                "digest": record.get("digest"),
                "path": str(paths.archive_dir / name),
            }
            if name in usage and isinstance(usage[name], dict):
                usage[name]["state"] = "archived"
                usage[name]["archived_at"] = _utc_now()
        elif entry.action in {"skipped", "failed", "rejected"} and entry.foreign:
            manual_names.add(name)


def _sync_one(
    hub: Any,
    paths: SyncPaths,
    usage: Mapping[str, Any],
    state: Mapping[str, Any],
    name: str,
    meta: Mapping[str, Any] | None,
    *,
    dry_run: bool,
) -> SyncEntry:
    conflict = _local_conflict(paths, usage, name)
    if conflict is not None:
        return SyncEntry(name, "skipped", reason=conflict, foreign=True)
    if meta is None:
        return SyncEntry(name, "skipped", reason="skill is not visible in the authorized catalog")

    if _hub_digest(meta) is None:
        detail = hub.get_skill(name)
        if isinstance(detail, Mapping):
            meta = detail
    version = _hub_version(meta)
    revision = _hub_revision(meta)
    expected_digest = _hub_digest(meta)
    record = state.get(name, {})
    previous_digest = record.get("digest")

    if _hub_inactive(meta):
        if not (paths.skills_dir / name).exists():
            return SyncEntry(name, "skipped", version=version, reason="already deactivated")
        _deactivate(paths, name, dry_run=dry_run)
        return SyncEntry(name, "deactivated", version, previous_digest, "hub skill is archived or disabled")

    target = paths.skills_dir / name
    if (
        target.is_dir()
        and not target.is_symlink()
        and expected_digest is not None
        and expected_digest == previous_digest
        and version == record.get("version")
        and (revision is None or revision == record.get("hub_revision"))
    ):
        _link_discovery(paths, name, dry_run=dry_run)
        return SyncEntry(name, "unchanged", version, expected_digest, "digest and revision unchanged")

    archive: DownloadedArchive = hub.download_archive(name, digest=expected_digest)
    files = extract_skill_archive(archive.body, only_manifest=True)
    manifest = files[MANIFEST_NAME]
    text = manifest.decode("utf-8")
    parsed = parse_skill(text, expected_name=name)

    if expected_digest is not None and archive.digest != expected_digest:
        raise SkillProtocolError("archive digest does not match the catalog digest")

    if previous_digest == archive.digest and (paths.skills_dir / name).is_dir():
        return SyncEntry(
            name, "metadata", version or parsed.name, archive.digest,
            f"content unchanged; revision {revision or 'n/a'}",
        )

    action = _install(paths, name, manifest, dry_run=dry_run)
    _link_discovery(paths, name, dry_run=dry_run)
    if dry_run:
        return SyncEntry(name, "would-install" if action == "would-install" else "would-update",
                         version or parsed.name, archive.digest, "dry run")
    return SyncEntry(name, action, version or parsed.name, archive.digest, f"revision {revision or 'n/a'}")


# ---------------------------------------------------------------------------
# CLI helpers
# ---------------------------------------------------------------------------


class _Lock:
    def __init__(self, path: Path, *, enabled: bool):
        self._path = path
        self._enabled = enabled
        self._fd: int | None = None

    def __enter__(self) -> "_Lock":
        if not self._enabled:
            return self
        self._path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self._fd = os.open(self._path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            raise SkillSyncLocked("another skill sync is already running") from None
        os.write(self._fd, f"{os.getpid()} {time.time()}\n".encode("ascii"))
        return self

    def __exit__(self, *exc: object) -> None:
        if self._fd is not None:
            os.close(self._fd)
            self._path.unlink(missing_ok=True)


def run_sync_locked(
    config: AutolearnConfig,
    paths: SyncPaths,
    **kwargs: Any,
) -> SyncReport:
    dry_run = bool(kwargs.get("dry_run"))
    with _Lock(paths.lock_file, enabled=not dry_run):
        return run_sync(config, paths, **kwargs)


def render_report(report: SyncReport, *, as_json: bool) -> str:
    if as_json:
        return json.dumps(report.to_dict(), indent=2, sort_keys=True)
    lines = [f"Skill sync ({report.persona}/{report.project}){' [dry-run]' if report.dry_run else ''}"]
    for entry in report.entries:
        detail = f" {entry.version}" if entry.version else ""
        reason = f": {entry.reason}" if entry.reason else ""
        label = entry.name or "scope"
        lines.append(f"  {label}: {entry.action}{detail}{reason}")
    lines.append(f"Result: exit {report.exit_code}")
    return "\n".join(lines)
