"""Durable, fail-closed idempotency state for the approver."""

from __future__ import annotations

import copy
import errno
import json
import os
import tempfile
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .errors import ConfigError

STATE_VERSION = 1


@dataclass(frozen=True)
class CachedReview:
    decision: str
    reasons: tuple[str, ...]
    name: str
    policy_version: str


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class StateStore:
    """A small JSON state file protected by a process-local lock.

    A corrupt or unreadable state file is a configuration error: the approver
    stops instead of silently forgetting prior decisions.
    """

    def __init__(self, path: Path | str, *, max_entries: int = 5000) -> None:
        self._path = Path(path)
        self._max_entries = max(1, int(max_entries))
        self._lock = threading.RLock()
        self._data = self._load()

    @property
    def path(self) -> Path:
        return self._path

    def _empty(self) -> dict[str, Any]:
        return {"version": STATE_VERSION, "submissions": {}, "digests": {}}

    def _load(self) -> dict[str, Any]:
        if not self._path.exists():
            return self._empty()
        try:
            raw = self._path.read_text(encoding="utf-8")
            data = json.loads(raw)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ConfigError("approver state file is unreadable or corrupt") from exc
        if not isinstance(data, dict) or data.get("version") != STATE_VERSION:
            raise ConfigError("approver state file has an unsupported format")
        submissions = data.get("submissions")
        digests = data.get("digests")
        if not isinstance(submissions, dict) or not isinstance(digests, dict):
            raise ConfigError("approver state file has an unsupported format")
        for submission_id, entry in submissions.items():
            if not isinstance(submission_id, str) or not isinstance(entry, dict):
                raise ConfigError("approver state file has an invalid submission entry")
            if (
                not isinstance(entry.get("revision"), int)
                or isinstance(entry.get("revision"), bool)
                or not isinstance(entry.get("digest"), str)
                or not isinstance(entry.get("decision"), str)
                or not isinstance(entry.get("at"), str)
            ):
                raise ConfigError("approver state file has an invalid submission entry")
        for digest, entry in digests.items():
            if not isinstance(digest, str) or not isinstance(entry, dict):
                raise ConfigError("approver state file has an invalid digest entry")
            if not isinstance(entry.get("decision"), str):
                raise ConfigError("approver state file has an invalid digest entry")
            reasons = entry.get("reasons")
            if not isinstance(reasons, list) or not all(
                isinstance(reason, str) for reason in reasons
            ):
                raise ConfigError("approver state file has an invalid digest entry")
            if not isinstance(entry.get("policy_version"), str):
                raise ConfigError("approver state file has an invalid digest entry")
            if entry.get("name") is not None and not isinstance(entry.get("name"), str):
                raise ConfigError("approver state file has an invalid digest entry")
        return {"version": STATE_VERSION, "submissions": submissions, "digests": digests}

    def _save_locked(self) -> None:
        self._prune_locked()
        parent = self._path.parent
        try:
            parent.mkdir(parents=True, exist_ok=True)
            descriptor, temporary = tempfile.mkstemp(
                prefix=f".{self._path.name}.", dir=str(parent)
            )
            try:
                os.fchmod(descriptor, 0o600)
                with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                    json.dump(
                        self._data,
                        handle,
                        sort_keys=True,
                        separators=(",", ":"),
                    )
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temporary, self._path)
                os.chmod(self._path, 0o600)
                directory = os.open(str(parent), os.O_RDONLY)
                try:
                    try:
                        os.fsync(directory)
                    except OSError as exc:
                        # Some filesystems do not support fsync on directories.
                        if exc.errno not in {errno.EINVAL, errno.ENOTSUP}:
                            raise
                finally:
                    os.close(directory)
            except BaseException:
                try:
                    os.unlink(temporary)
                except OSError:
                    pass
                raise
        except OSError as exc:
            raise ConfigError("approver state file could not be written") from exc

    def _prune_locked(self) -> None:
        for section in ("submissions", "digests"):
            entries = self._data[section]
            if len(entries) <= self._max_entries:
                continue
            ordered = sorted(
                entries.items(),
                key=lambda item: str(item[1].get("at", "")),
            )
            remove = len(entries) - self._max_entries
            for key, _ in ordered[:remove]:
                del entries[key]

    def get_submission(self, submission_id: str, revision: int) -> dict[str, Any] | None:
        with self._lock:
            entry = self._data["submissions"].get(submission_id)
            if not isinstance(entry, dict):
                return None
            if entry.get("revision") != revision:
                return None
            return copy.deepcopy(entry)

    def record_submission(
        self,
        submission_id: str,
        revision: int,
        digest: str,
        decision: str,
        reasons: tuple[str, ...] | list[str] = (),
    ) -> None:
        with self._lock:
            self._data["submissions"][submission_id] = {
                "revision": int(revision),
                "digest": digest,
                "decision": decision,
                "reasons": list(reasons),
                "at": _now(),
            }
            self._save_locked()

    def cached_review(
        self,
        digest: str,
        name: str,
        policy_version: str,
    ) -> CachedReview | None:
        with self._lock:
            entry = self._data["digests"].get(digest)
            if not isinstance(entry, dict):
                return None
            if entry.get("decision") not in {"approved", "rejected"}:
                return None
            if entry.get("name") != name:
                return None
            if entry.get("policy_version") != policy_version:
                return None
            return CachedReview(
                decision=str(entry["decision"]),
                reasons=tuple(str(reason) for reason in entry.get("reasons", [])),
                name=name,
                policy_version=policy_version,
            )

    def remember_review(
        self,
        digest: str,
        decision: str,
        reasons: tuple[str, ...] | list[str],
        name: str,
        policy_version: str,
    ) -> None:
        if decision not in {"approved", "rejected"}:
            raise ConfigError("only terminal review decisions can be cached")
        with self._lock:
            self._data["digests"][digest] = {
                "decision": decision,
                "reasons": list(reasons),
                "name": name,
                "policy_version": policy_version,
                "at": _now(),
            }
            self._save_locked()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._data)
