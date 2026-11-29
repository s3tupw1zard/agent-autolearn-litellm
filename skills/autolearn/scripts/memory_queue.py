"""Bounded local journal for prepared, idempotent LiteLLM memory writes."""

from __future__ import annotations

import json
import os
import tempfile
import time
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path

from config import ConfigError
from litellm_transport import ErrorKind, LiteLLMError


MAX_ENTRIES = 256
MAX_BYTES = 4 * 1024 * 1024
MAX_AGE = 7 * 24 * 60 * 60
_RESULTS = ("applied", "conflict", "rejected", "expired")


def is_temporary(error: LiteLLMError) -> bool:
    if error.status is not None:
        return error.status == 429 or 500 <= error.status <= 599
    return error.kind in (ErrorKind.CONNECTION, ErrorKind.TIMEOUT)


class QueuedWriteError(LiteLLMError):
    """The canonical write was saved locally; remote success is unconfirmed."""

    def __init__(self, cause: LiteLLMError):
        super().__init__(cause.kind, status=cause.status)
        self.args = (f"{self.args[0]}; memory write queued (run `autolearn queue flush`)",)


def _line(entry: dict) -> bytes:
    return (json.dumps(entry, ensure_ascii=True, sort_keys=True, allow_nan=False) + "\n").encode("ascii")


@contextmanager
def _exclusive(path: Path):
    fd = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "r+b") as lock:
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        yield


@dataclass
class _Journal:
    pending: dict = field(default_factory=dict)
    totals: Counter = field(default_factory=Counter)
    identity: dict | None = None
    size: int = 0
    torn_tail: bool = False


class MemoryQueue:
    """One FIFO per persona. Completed entries compact into count-only summaries."""

    def __init__(self, data_home: Path, persona: str):
        self.root = data_home / ".memory-queue"
        self.directory = self.root / persona
        self.path = self.directory / "writes.jsonl"

    @contextmanager
    def _locked(self):
        try:
            self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
            if self.root.is_symlink():
                raise OSError
            self.directory.mkdir(mode=0o700, exist_ok=True)
            if self.directory.is_symlink():
                raise OSError
            with _exclusive(self.directory / "lock"):
                yield self._read()
        except OSError:
            raise ConfigError("memory queue: local journal unavailable") from None

    def _read(self) -> _Journal:
        result = _Journal()
        try:
            fd = os.open(self.path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        except FileNotFoundError:
            return result
        with os.fdopen(fd, "rb") as stream:
            data = stream.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            raise ConfigError("memory queue: journal exceeds its byte limit")
        try:
            for index, line in enumerate(data.splitlines(keepends=True)):
                if not line.endswith(b"\n"):
                    result.torn_tail = True  # An interrupted append was never acknowledged.
                    break
                result.size += len(line)
                entry = json.loads(line)
                if set(entry) == {"id", "at", "write"} and isinstance(entry["write"], dict):
                    op_id = sha256(_line(entry["write"])).hexdigest()
                    if entry["id"] != op_id or op_id in result.pending or type(entry["at"]) is not int:
                        raise ValueError
                    result.pending[op_id] = entry
                elif set(entry) == {"done", "result"} and entry["result"] in _RESULTS:
                    del result.pending[entry["done"]]
                    result.totals[entry["result"]] += 1
                elif set(entry) == {"identity"} and isinstance(entry["identity"], dict):
                    result.identity = entry["identity"]
                elif index == 0 and set(entry) == {"totals"}:
                    totals = entry["totals"]
                    if not isinstance(totals, dict) or any(
                        key not in _RESULTS or type(value) is not int or value < 0 for key, value in totals.items()
                    ):
                        raise ValueError
                    result.totals.update(totals)
                else:
                    raise ValueError
        except (ValueError, TypeError, KeyError, RecursionError):
            raise ConfigError("memory queue: invalid journal") from None
        return result

    def _compact(self, journal: _Journal) -> None:
        lines = [_line({"totals": dict(journal.totals)})]
        if journal.identity is not None:
            lines.append(_line({"identity": journal.identity}))
        lines.extend(_line(entry) for entry in journal.pending.values())
        data = b"".join(lines)
        if len(data) > MAX_BYTES:
            raise ConfigError("memory queue: journal is full")
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=self.directory, prefix=".journal-", delete=False) as stream:
                temporary = stream.name
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
        finally:
            if temporary is not None:
                Path(temporary).unlink(missing_ok=True)
        journal.size = len(data)
        journal.torn_tail = False

    def _append(self, journal: _Journal, entry: dict, *, reserve: int = 0) -> None:
        data = _line(entry)
        if journal.torn_tail or journal.size + len(data) + reserve > MAX_BYTES:
            self._compact(journal)
        if journal.size + len(data) + reserve > MAX_BYTES:
            raise ConfigError("memory queue: journal is full; run `autolearn queue flush`")
        fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "ab") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        journal.size += len(data)

    def remember(self, credential: str, principal: str) -> None:
        identity = {"credential": credential, "principal": principal}
        with self._locked() as journal:
            if journal.identity != identity:
                journal.identity = identity
                self._compact(journal)

    def remembered(self, credential: str) -> str | None:
        if not self.path.exists():
            return None
        with self._locked() as journal:
            identity = journal.identity or {}
            return identity.get("principal") if identity.get("credential") == credential else None

    def enqueue(self, write: dict) -> None:
        op_id = sha256(_line(write)).hexdigest()
        with self._locked() as journal:
            if op_id in journal.pending:
                return
            if len(journal.pending) >= MAX_ENTRIES:
                raise ConfigError("memory queue: entry limit reached; run `autolearn queue flush`")
            entry = {"id": op_id, "at": int(time.time()), "write": write}
            # Leave enough space to acknowledge every pending entry.
            self._append(journal, entry, reserve=128 * (len(journal.pending) + 1))

    @staticmethod
    def _status(journal: _Journal, now: int) -> dict:
        ages = [max(0, now - entry["at"]) for entry in journal.pending.values()]
        return {
            "pending": len(ages),
            "expired": sum(age >= MAX_AGE for age in ages),
            "oldest_age_seconds": max(ages, default=0),
            "journal_bytes": journal.size,
            "interrupted_append": journal.torn_tail,
            "totals": {result: journal.totals[result] for result in _RESULTS},
            "limits": {"entries": MAX_ENTRIES, "bytes": MAX_BYTES, "age_seconds": MAX_AGE},
        }

    def status(self) -> dict:
        if self.path.exists():
            with self._locked() as journal:
                return self._status(journal, int(time.time()))
        return self._status(_Journal(), int(time.time()))

    def flush(self, replay) -> dict:
        results = []
        if not self.path.exists():
            return {"results": results, **self.status()}
        with self._locked() as journal:
            for op_id, entry in list(journal.pending.items()):
                reason = None
                if time.time() - entry["at"] >= MAX_AGE:
                    outcome = "expired"
                else:
                    try:
                        replay(entry["write"])
                    except ConfigError as error:
                        results.append({"id": op_id, "outcome": "blocked", "reason": str(error)})
                        break
                    except LiteLLMError as error:
                        reason = str(error)
                        if is_temporary(error):
                            results.append({"id": op_id, "outcome": "retry-later", "reason": reason})
                            break
                        outcome = "conflict" if error.status == 409 else "rejected"
                    else:
                        outcome = "applied"
                self._append(journal, {"done": op_id, "result": outcome})
                del journal.pending[op_id]
                journal.totals[outcome] += 1
                result = {"id": op_id, "outcome": outcome}
                if reason is not None:
                    result["reason"] = reason
                results.append(result)
                # Stop after permanent remote failure; no operation that follows it is attempted.
                if outcome in ("conflict", "rejected"):
                    break
            if any(item["outcome"] in _RESULTS for item in results):
                self._compact(journal)
            return {"results": results, **self._status(journal, int(time.time()))}
