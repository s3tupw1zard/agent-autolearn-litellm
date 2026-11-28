"""LiteLLM memory records and immutable, causally merged field changes."""

from __future__ import annotations

import json
import time
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256

from config import AutolearnConfig, ConfigError
from litellm_transport import ErrorKind, LiteLLMError, LiteLLMTransport
from memory_queue import MemoryQueue, QueuedWriteError, is_temporary
from privacy import sanitize, truncate_utf8, utf8_len
from registry import new_record, slugify_text, today


_MEMORY = "/memory"
_PAGE_SIZE = 16
_MAX_PAGES = 65
_MAX_ROWS = 1_024
_MAX_REQUEST_BYTES = 64 * 1024
_RECALL_MAX_PAGES = 16
_MUTABLE = frozenset({
    "pinned", "status", "evicted_at", "reinforcements", "last_reinforced",
    "reinforced_at", "reinforced_count", "reinforcement_count", "retention", "retention_score",
    "tier", "scored_at", "updated_at",
})


class ConflictError(LiteLLMError):
    """An occupied key or incompatible field changes that cannot be merged."""

    def __init__(self):
        super().__init__(ErrorKind.HTTP, status=409)
        self.args = ("LiteLLM memory: conflicting record or learning events (status 409)",)


class RecordError(ValueError):
    """A sanitized error in a caller-supplied record or mutation."""


def _json(value) -> str:
    try:
        return json.dumps(value, sort_keys=True, ensure_ascii=True, allow_nan=False)
    except (TypeError, ValueError, RecursionError, OverflowError):
        pass
    raise RecordError("LiteLLM memory: expected JSON data")


def _digest(value) -> str:
    # Escape Unicode before hashing and keep labels, paths and text off the wire key.
    return sha256(_json(value).encode("ascii")).hexdigest()[:32]


def _text(value) -> bool:
    return isinstance(value, str) and bool(value)


class _Record(dict):
    """A detached dict with its original fields for computing caller intent."""

    def __init__(self, data: dict, generation: str):
        super().__init__(data)
        self.generation = generation
        self.original = {name: _json(value) for name, value in data.items()}


@dataclass(frozen=True)
class _Scope:
    user: str
    team: str | None
    project: str
    prefix: str

    def includes(self, row: dict) -> bool:
        return (
            _text(row.get("user_id")) and "team_id" in row
            and row["team_id"] == self.team
            and (self.team is not None or row["user_id"] == self.user)
        )


@dataclass(frozen=True)
class _Row:
    key: str
    generation: str
    owner: str
    value: str
    data: dict


@dataclass
class _State:
    row: _Row
    record: _Record
    heads: dict[str, list[str]]
    days: list[str]


def _consolidate(base: _Row, events: list[_Row]) -> _State:
    """A field's causal successors supersede it; incompatible siblings conflict."""
    versions = defaultdict(dict)
    days = set()
    for event in events:
        data = event.data
        if data["generation"] != base.generation:
            continue
        if "day" in data:
            days.add(data["day"])
            continue
        event_id = event.key.rsplit("/", 1)[-1]
        for field, change in data["fields"].items():
            versions[field][event_id] = (change, data["seen_days"])

    record = dict(base.data)
    heads = {}
    observed = {}
    for field, entries in versions.items():
        superseded = {parent for change, _ in entries.values() for parent in change["parents"]}
        if not superseded <= entries.keys():
            # Offset pagination may have skipped a parent; never apply a partial chain.
            raise LiteLLMError(ErrorKind.PROTOCOL)
        heads[field] = sorted(entries.keys() - superseded)
        if not heads[field]:
            raise LiteLLMError(ErrorKind.PROTOCOL)
        candidates = [entries[head] for head in heads[field]]
        values = {_json(change["value"]) for change, _ in candidates}
        if len(values) != 1:
            raise ConflictError()
        record[field] = candidates[0][0]["value"]
        # An append is hidden only if every equally valued head already saw it.
        observed[field] = set.intersection(*(set(seen) for _, seen in candidates))

    if new_days := days - observed.get("reinforcements", set()):
        history = record.get("reinforcements") or []
        if not isinstance(history, list) or not all(_text(day) for day in history):
            raise LiteLLMError(ErrorKind.PROTOCOL)
        appended = sorted(new_days - set(history))
        if appended:
            record["reinforcements"] = history + appended
            appended_days = set(appended)
            for field in ("last_reinforced", "reinforced_at"):
                unseen = appended_days - observed.get(field, set())
                if unseen and (field == "last_reinforced" or field in record):
                    record[field] = max(unseen)
            for field in ("reinforced_count", "reinforcement_count"):
                if type(record.get(field)) is int:
                    record[field] += len(appended_days - observed.get(field, set()))
    if record.get("status") == "evicted" and days - observed.get("status", set()):
        record.update(status="active", evicted_at=None)
    return _State(base, _Record(record, base.generation), heads, sorted(days))


class LiteLLMMemoryBackend:
    """One immutable base row per memory and one row per learning event."""

    def __init__(
        self, config: AutolearnConfig, persona: str, project: str = "global",
        *, on_write: Callable[[], None] | None = None, deadline: float | None = None,
        queue: MemoryQueue | None = None,
    ):
        if not _text(persona) or not _text(project):
            raise ConfigError("memory identity: expected non-empty persona and project labels")
        mapped_persona = config.identity.projects.get(project)
        if mapped_persona is not None and mapped_persona != persona:
            raise ConfigError("memory identity: project does not map to the selected persona")
        self._persona = config.identity.personas.get(persona, persona)
        self._project = project
        self.recall_global = project != "global" and config.identity.projects.get("global", persona) == persona
        self._mode = config.memory.scope
        self._on_write = on_write
        self._deadline = deadline
        self._transport = LiteLLMTransport(config)
        self._queue = queue
        self._key_ref = config.litellm.storage_key_ref
        self._origin = config.litellm.base_url
        self._queue_target = _digest([self._origin, self._mode, self._persona, self._project])
        # Bottleneck for every central write: one record's free text may not
        # exceed the configured token budget (tokens are enforced as UTF-8 bytes).
        self._record_bytes = max(1, config.budgets.max_record_tokens) * 4

    def close(self) -> None:
        self._transport.close()

    def _scope(self) -> _Scope:
        # Self-introspection: no key in the URL or plaintext credential in the result we use.
        result = self._request("GET", "/key/info", versioned=False)
        info = result.get("info") if isinstance(result, dict) else None
        if not isinstance(info, dict) or not _text(info.get("user_id")) or "team_id" not in info:
            raise ConfigError("memory scope: a user-bound restricted storage key is required")
        user, team = info["user_id"], info["team_id"]
        if self._mode == "user" and team is not None:
            raise ConfigError("memory.scope user: storage key must not be bound to a team")
        if self._mode == "team" and not _text(team):
            raise ConfigError("memory.scope team: storage key must be bound to a team")
        principal = _digest([self._mode, team if team is not None else user])
        prefix = f"v1/{principal}/{_digest(self._persona)}/{_digest(self._project)}/mem/"
        return _Scope(user, team, self._project, prefix)

    def _check_deadline(self) -> None:
        if self._deadline is not None and time.monotonic() >= self._deadline:
            raise LiteLLMError(ErrorKind.TIMEOUT)

    def _request(self, method, *args, **kwargs):
        self._check_deadline()
        mutation = self._on_write if method in ("POST", "DELETE") else None
        try:
            return self._transport.request_json(method, *args, **kwargs)
        except LiteLLMError as error:
            # The upstream may put private data even in nominal error-code fields.
            sanitized = LiteLLMError(
                error.kind, status=error.status, phase=error.phase,
                retryable=error.retryable, retry_after=error.retry_after,
            )
        finally:
            # A timeout or invalid response can follow a committed mutation.
            if mutation is not None:
                mutation()
        raise sanitized

    @staticmethod
    def _key(scope: _Scope, id: str) -> str:
        if not _text(id):
            raise RecordError("LiteLLM memory: expected a non-empty record ID")
        return scope.prefix + _digest(id)

    def _matches_namespace(self, record: dict, project: str) -> bool:
        return (
            record.get("persona", self._persona) == self._persona
            and record.get("project", project) == project
        )

    def _decode(self, wire, scope: _Scope, prefix: str) -> _Row | None:
        if not isinstance(wire, dict) or not _text(wire.get("key")):
            raise LiteLLMError(ErrorKind.PROTOCOL)
        key = wire["key"]
        if not key.startswith(prefix) or not scope.includes(wire):
            return None
        metadata = wire.get("metadata")
        if not isinstance(metadata, dict) or metadata.keys() != {"schema_version", "record"}:
            raise LiteLLMError(ErrorKind.PROTOCOL)
        version, data = metadata["schema_version"], metadata["record"]
        if type(version) is not int or version != 1 or not isinstance(data, dict):
            raise LiteLLMError(ErrorKind.PROTOCOL)
        generation = wire.get("memory_id")
        value = wire.get("value")
        if not _text(generation) or not isinstance(value, str) or not _text(data.get("id")):
            raise LiteLLMError(ErrorKind.PROTOCOL)
        base_key = self._key(scope, data["id"])
        if "/evt/" in key:
            if key != f"{base_key}/evt/{_digest(data)}" or value != "" or not self._valid_event(data):
                raise LiteLLMError(ErrorKind.PROTOCOL)
        elif key != base_key or not self._matches_namespace(data, scope.project):
            return None
        elif data.get("text") != value:
            raise LiteLLMError(ErrorKind.PROTOCOL)
        return _Row(key, generation, wire["user_id"], value, data)

    @staticmethod
    def _valid_event(data: dict) -> bool:
        if not _text(data.get("generation")):
            return False
        if "day" in data:
            return _text(data["day"]) and set(data) == {"id", "generation", "day"}
        fields, days = data.get("fields"), data.get("seen_days")
        return (
            isinstance(days, list) and all(_text(day) for day in days)
            and isinstance(fields, dict) and bool(fields) and fields.keys() <= _MUTABLE
            and all(
                isinstance(change, dict) and "value" in change
                and isinstance(change.get("parents"), list) and all(_text(p) for p in change["parents"])
                for change in fields.values()
            )
        )

    def _fetch(self, key: str, scope: _Scope, *, after_conflict: bool = False) -> _Row | None:
        try:
            wire = self._request("GET", f"{_MEMORY}/{key}")
        except LiteLLMError as error:
            if error.status == 404:
                return None
            raise
        try:
            row = self._decode(wire, scope, key)
        except (LiteLLMError, RecordError):
            if not after_conflict:
                raise
            # An occupied row that isn't valid in our schema can't be an exact replay.
        else:
            return row if row is not None and row.key == key else None
        raise ConflictError()

    def _rows(self, scope: _Scope, prefix: str, *, max_pages: int = _MAX_PAGES) -> dict[str, _Row]:
        rows = {}
        fetched = 0
        self._check_deadline()
        try:
            for page in self._transport.iter_pages(
                _MEMORY, items_key="memories", query={"key_prefix": prefix},
                page_size=_PAGE_SIZE, max_pages=max_pages,
            ):
                self._check_deadline()
                fetched += len(page)
                if fetched > _MAX_ROWS:
                    raise LiteLLMError(ErrorKind.PAGINATION_LIMIT)
                for wire in page:
                    row = self._decode(wire, scope, prefix)
                    if row is not None:
                        previous = rows.setdefault(row.key, row)
                        if previous != row or _json(previous.data) != _json(row.data):
                            raise ConflictError()
        except LiteLLMError as error:
            if error.error_type is None and error.error_code is None:
                raise
            sanitized = LiteLLMError(
                error.kind, status=error.status, phase=error.phase,
                retryable=error.retryable, retry_after=error.retry_after,
            )
        else:
            self._check_deadline()
            return rows
        raise sanitized

    def _state(self, id: str, scope: _Scope) -> _State | None:
        base = self._fetch(self._key(scope, id), scope)
        if base is None:
            return None
        return _consolidate(base, self._events(base, self._rows(scope, base.key + "/evt/").values()))

    @staticmethod
    def _events(base: _Row, rows) -> list[_Row]:
        # Team visibility does not confer write authority on a teammate's entity.
        return [row for row in rows if row.owner == base.owner]

    def _collection(self, scope: _Scope, *, max_pages: int = _MAX_PAGES):
        rows = self._rows(scope, scope.prefix, max_pages=max_pages)
        events = defaultdict(list)
        for key, row in rows.items():
            if "/evt/" in key:
                events[key.split("/evt/", 1)[0]].append(row)
        for key, row in sorted(rows.items()):
            if "/evt/" not in key:
                yield _consolidate(row, self._events(row, events[key])).record, row.owner

    def load(self) -> list[dict]:
        return [record for record, _ in self._collection(self._scope())]

    def recall(self) -> list[tuple[str, dict]]:
        """Read the selected project and persona-global lane under one verified scope."""
        scope = self._scope()
        scopes = [scope]
        if self.recall_global:
            prefix = scope.prefix.rsplit("/", 3)[0] + f"/{_digest('global')}/mem/"
            scopes.append(_Scope(scope.user, scope.team, "global", prefix))
        records = []
        for lane in scopes:
            for record, owner in self._collection(lane, max_pages=_RECALL_MAX_PAGES):
                self._check_deadline()
                if record.get("status") != "active" or not self._matches_namespace(record, lane.project):
                    continue
                if lane.project != "global":
                    category = "project"
                elif record.get("type") == "user":
                    if owner != scope.user:
                        continue
                    category = "preferences"
                else:
                    category = "persona" if record.get("type") == "memory" else "other"
                records.append((category, record))
        return records

    def load_active(self) -> list[dict]:
        return [record for record in self.load() if record.get("status") == "active"]

    def get(self, id: str) -> dict | None:
        state = self._state(id, self._scope())
        return state.record if state is not None else None

    def find_by_text(self, text: str) -> dict | None:
        record = self.get(slugify_text(text))
        return record if record is not None and record["text"].strip() == text.strip() else None

    def _clean_record(self, record: dict) -> dict:
        """Remove secrets, URLs and paths from central free text and topics.

        Raises RecordError when the caller-supplied text already exceeds the
        configured record byte budget: silently shrinking an oversized
        capture would hide a caller bug. Sanitization only removes content,
        so the written value always fits afterwards.
        """
        result = dict(record)
        text = result.get("text")
        if isinstance(text, str):
            if utf8_len(text) > self._record_bytes:
                raise RecordError("LiteLLM memory: record text exceeds the byte limit")
            result["text"] = sanitize(text, collapse=False)
        topics = result.get("topics")
        if isinstance(topics, list):
            result["topics"] = [
                sanitize(topic, collapse=False) if isinstance(topic, str) else topic
                for topic in topics
            ]
        fields = result.get("fields")
        if isinstance(fields, dict):
            cleaned_fields = {}
            for name, entry in fields.items():
                if isinstance(entry, dict) and name in ("text", "topics"):
                    value = entry.get("value")
                    if isinstance(value, str) and name == "text":
                        if utf8_len(value) > self._record_bytes:
                            raise RecordError("LiteLLM memory: record text exceeds the byte limit")
                        entry = {**entry, "value": sanitize(value, collapse=False)}
                    elif isinstance(value, list) and name == "topics":
                        entry = {**entry, "value": [
                            sanitize(item, collapse=False) if isinstance(item, str) else item
                            for item in value
                        ]}
                cleaned_fields[name] = entry
            result["fields"] = cleaned_fields
        return result

    def _create_body(self, scope: _Scope, key: str, value: str, data: dict) -> dict:
        if utf8_len(value) > self._record_bytes:
            raise RecordError("LiteLLM memory: record text exceeds the byte limit")
        body = {
            "key": key, "value": value, "metadata": {"schema_version": 1, "record": data},
            "user_id": scope.user, "team_id": scope.team,
        }
        if len(_json(body)) > _MAX_REQUEST_BYTES:
            raise RecordError("LiteLLM memory: request exceeds the byte limit")
        return body

    def _create(self, scope: _Scope, key: str, value: str, data: dict) -> tuple[_Row, bool]:
        data = self._clean_record(data)
        if isinstance(data.get("text"), str):
            value = data["text"]
        body = self._create_body(scope, key, value, data)
        try:
            wire = self._request("POST", _MEMORY, body=body, idempotent=True)
        except LiteLLMError as error:
            if error.status != 409:
                if self._queue is not None and is_temporary(error):
                    self._enqueue(self._principal(scope), data, event="/evt/" in key, cause=error)
                raise
        else:
            row = self._decode(wire, scope, key)
            if row is None or row.key != key or row.owner != scope.user:
                raise LiteLLMError(ErrorKind.PROTOCOL)
            if row.value != value or _json(row.data) != _json(data):
                raise LiteLLMError(ErrorKind.PROTOCOL)
            return row, True
        row = self._fetch(key, scope, after_conflict=True)
        if row is None or ("/evt/" in key and row.owner != scope.user):
            raise ConflictError()
        if row.value != value or _json(row.data) != _json(data):
            raise ConflictError()
        return row, False

    def _credential_id(self) -> str:
        secret = self._key_ref.resolve()
        if secret is None:
            raise ConfigError("memory queue: storage credential is unavailable")
        return _digest([self._origin, self._mode, secret.reveal()])

    @staticmethod
    def _principal(scope: _Scope) -> str:
        return _digest([scope.user, scope.team])

    def _remember_scope(self, scope: _Scope) -> None:
        if self._queue is not None:
            self._queue.remember(self._credential_id(), self._principal(scope))

    def _enqueue(self, principal: str, data: dict, *, event: bool, cause: LiteLLMError) -> None:
        self._queue.enqueue({
            "target": self._queue_target, "project": self._project, "principal": principal,
            "event": event, "data": data,
        })
        raise QueuedWriteError(cause) from None

    def replay_write(self, write: dict) -> None:
        """Verify the original scope and replay the exact base or causal event."""
        if write.get("target") != self._queue_target:
            raise ConfigError("memory queue: queued write belongs to a different proxy or identity mapping")
        scope = self._scope()
        if write.get("principal") != self._principal(scope):
            raise ConfigError("memory queue: authenticated identity differs from queued write")
        data = write.get("data")
        event = write.get("event")
        if not isinstance(data, dict) or not _text(data.get("id")) or type(event) is not bool:
            raise ConfigError("memory queue: invalid write entry")
        if not event:
            key, value = self._record_address(scope, data)
            current = self._fetch(key, scope, after_conflict=True)
            if current is None:
                self._create(scope, key, value, data)
                current = self._fetch(key, scope, after_conflict=True)
            if current is None or current.value != value or _json(current.data) != _json(data):
                raise ConflictError()
            return
        if not self._valid_event(data):
            raise ConfigError("memory queue: invalid learning event")
        state = self._state(data["id"], scope)
        if state is None or state.row.generation != data["generation"]:
            raise ConflictError()
        self._assert_owner(scope, state.row)
        key = f"{state.row.key}/evt/{_digest(data)}"
        current = self._fetch(key, scope, after_conflict=True)
        if current is not None:
            if current.owner != scope.user or _json(current.data) != _json(data):
                raise ConflictError()
            return
        for field, change in data.get("fields", {}).items():
            if state.heads.get(field, []) != change["parents"]:
                raise ConflictError()
        self._create(scope, key, "", data)
        confirmed = self._fetch(key, scope, after_conflict=True)
        if confirmed is None or confirmed.owner != scope.user or _json(confirmed.data) != _json(data):
            raise ConflictError()
        # Surface a newly visible concurrent conflict rather than reporting success.
        updated = self._state(data["id"], scope)
        if updated is None or updated.row.generation != data["generation"]:
            raise ConflictError()

    def _create_record(self, scope: _Scope, record: dict) -> _Record:
        key, value = self._record_address(scope, record)
        row, _ = self._create(scope, key, value, record)
        return _Record(row.data, row.generation)

    def _record_address(self, scope: _Scope, record: dict) -> tuple[str, str]:
        if not isinstance(record.get("text"), str) or not self._matches_namespace(record, scope.project):
            raise RecordError("LiteLLM memory: invalid record text or namespace")
        return self._key(scope, record.get("id")), record["text"]

    def _labeled(self, record: dict) -> dict:
        return dict(record, persona=self._persona, project=self._project)

    def import_record(self, record: dict, *, dry_run: bool = False) -> str:
        """Import a materialized registry record without merging into an occupied key."""
        scope = self._scope()
        record = self._clean_record(record)
        key, value = self._record_address(scope, record)
        record = self._labeled(record)
        canonical = _json(record)
        self._create_body(scope, key, value, record)
        current = self._state(record["id"], scope)
        if current is not None:
            if _json(self._labeled(current.record)) != canonical:
                raise ConflictError()
            return "identical"
        if dry_run:
            return "would-create"
        self._remember_scope(scope)
        _, created = self._create(scope, key, value, record)
        current = self._state(record["id"], scope)
        if current is None:
            raise LiteLLMError(ErrorKind.PROTOCOL)
        if _json(self._labeled(current.record)) != canonical:
            raise ConflictError()
        return "created" if created else "identical"

    def export_records(self) -> list[dict]:
        return [self._labeled(record) for record in self.load()]

    def add(self, text: str, type: str = "memory", pinned: bool = False,
            topics: list[str] | None = None) -> dict:
        record = self._clean_record(new_record(text, type, pinned=pinned, topics=topics))
        scope = None
        try:
            scope = self._scope()
            state = self._state(record["id"], scope)
        except LiteLLMError as error:
            if self._queue is not None and is_temporary(error):
                principal = self._principal(scope) if scope is not None else self._queue.remembered(self._credential_id())
                if principal is not None:
                    if len(_json(record)) > _MAX_REQUEST_BYTES:
                        raise RecordError("LiteLLM memory: request exceeds the byte limit") from None
                    self._enqueue(principal, record, event=False, cause=error)
            raise
        self._remember_scope(scope)
        if state is None:
            return self._create_record(scope, record)
        if any(state.row.data.get(field) != record[field] for field in ("text", "type", "topics", "pinned")):
            raise ConflictError()
        return state.record

    @staticmethod
    def _assert_owner(scope: _Scope, row: _Row) -> None:
        if scope.user != row.owner:
            raise LiteLLMError(ErrorKind.HTTP, status=403)

    def _event(self, scope: _Scope, state: _State, **change) -> None:
        self._assert_owner(scope, state.row)
        data = {"id": state.record["id"], "generation": state.row.generation, **change}
        self._create(scope, f"{state.row.key}/evt/{_digest(data)}", "", data)

    def reinforce(self, id: str, when: str | None = None) -> dict | None:
        when = when or today()
        if not _text(when):
            raise RecordError("LiteLLM memory: expected a reinforcement date")
        scope = self._scope()
        state = self._state(id, scope)
        if state is None:
            return None
        self._event(scope, state, day=when)
        updated = self._state(id, scope)
        return updated.record if updated is not None else None

    def _merge(self, scope: _Scope, state: _State, changes: dict) -> None:
        current = state.record
        fields = {}
        for name, value in changes.items():
            if name in current and _json(current[name]) == _json(value):
                continue
            if name not in _MUTABLE:
                raise ConflictError()
            fields[name] = {"value": value, "parents": state.heads.get(name, [])}
        if fields:
            self._event(scope, state, fields=fields, seen_days=state.days)

    def _update(self, scope: _Scope, record: dict) -> None:
        state = self._state(record.get("id"), scope)
        if isinstance(record, _Record):
            if state is None or record.generation != state.row.generation:
                raise ConflictError()
            changes = {name: value for name, value in record.items() if _json(value) != record.original.get(name)}
            for name, value in changes.items():
                current = state.record.original.get(name)
                if current not in (record.original.get(name), _json(value)):
                    raise ConflictError()
        else:
            changes = record
        if state is None:
            self._create_record(scope, record)
        else:
            self._merge(scope, state, changes)

    def update(self, record: dict) -> None:
        self._update(self._scope(), record)

    def save(self, records: list[dict]) -> None:
        if records:
            scope = self._scope()
            for record in records:
                self._update(scope, record)

    def set_pinned(self, id: str, value: bool) -> None:
        scope = self._scope()
        if state := self._state(id, scope):
            self._merge(scope, state, {"pinned": bool(value)})

    def set_status(self, id: str, status: str, when: str | None = None) -> None:
        scope = self._scope()
        if state := self._state(id, scope):
            self._merge(scope, state, {"status": status, "evicted_at": when if status == "evicted" else None})

    def _delete(self, scope: _Scope, row: _Row) -> bool:
        self._assert_owner(scope, row)
        try:
            result = self._request("DELETE", f"{_MEMORY}/{row.key}")
        except LiteLLMError as error:
            if error.status == 404:
                return False
            raise
        if not isinstance(result, dict) or result.get("key") != row.key or result.get("deleted") is not True:
            raise LiteLLMError(ErrorKind.PROTOCOL)
        return True

    def remove(self, id: str) -> bool:
        """Hard delete an owned base and observed event rows; retry cleans up orphans."""
        scope = self._scope()
        key = self._key(scope, id)
        base = self._fetch(key, scope)
        if base is not None:
            self._assert_owner(scope, base)
        events = self._rows(scope, key + "/evt/")
        removed = self._delete(scope, base) if base is not None else False
        for row in events.values():
            if row.owner == scope.user:
                removed = self._delete(scope, row) or removed
        return removed
