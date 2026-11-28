"""Explicit migration between the local registry and scoped LiteLLM memory."""

from __future__ import annotations

import json
import os
import re
import tempfile
from collections import Counter
from collections.abc import Callable
from pathlib import Path

from config import ConfigError
from litellm_memory import ConflictError, LiteLLMMemoryBackend, RecordError
from litellm_transport import LiteLLMError


def import_registry(
    source: Path, *, persona: str, mapped_persona: str, project: str,
    open_lane: Callable[[str], LiteLLMMemoryBackend], dry_run: bool,
) -> dict:
    counts = Counter(dict.fromkeys(("created", "would-create", "identical", "conflict", "error"), 0))
    issues = []
    backends = {}
    seen = {}
    try:
        # Binary iteration lets an invalid UTF-8 line be reported without hiding later rows.
        with source.open("rb") as stream:
            for lineno, line in enumerate(stream, 1):
                if not line.strip():
                    continue
                try:
                    record = json.loads(line)
                    if not isinstance(record, dict) or record.get("persona", persona) not in (persona, mapped_persona):
                        raise RecordError("invalid record or persona")
                    lane = record.get("project", "global" if record.get("type") == "user" else project)
                    if not isinstance(lane, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", lane):
                        raise RecordError("invalid project label")
                    record = dict(record, persona=mapped_persona, project=lane)
                    identity = (lane, record.get("id"))
                    if not isinstance(identity[1], str) or not identity[1]:
                        raise RecordError("invalid record ID")
                    canonical = json.dumps(record, sort_keys=True, ensure_ascii=True, allow_nan=False)
                    previous = seen.get(identity)
                    if previous is not None and previous[0] != canonical:
                        raise ConflictError()
                    if previous is not None and previous[1] is not None:
                        outcome = "identical"
                    else:
                        seen[identity] = (canonical, None)
                        if lane not in backends:
                            backends[lane] = open_lane(lane)
                        outcome = backends[lane].import_record(record, dry_run=dry_run)
                        seen[identity] = (canonical, outcome)
                except LiteLLMError as error:
                    outcome = "conflict" if error.status == 409 else "error"
                    issues.append({"line": lineno, "outcome": outcome, "reason": str(error)})
                except ConfigError as error:
                    outcome = "error"
                    issues.append({"line": lineno, "outcome": outcome, "reason": str(error)})
                except (ValueError, UnicodeError, RecursionError):
                    outcome = "error"
                    issues.append({"line": lineno, "outcome": outcome, "reason": "invalid registry record"})
                counts[outcome] += 1
    except FileNotFoundError:
        raise ConfigError("memory import: local memories.jsonl is missing; initialize the local registry first") from None
    except OSError:
        raise ConfigError("memory import: could not read local memories.jsonl") from None
    finally:
        for backend in backends.values():
            backend.close()
    return {"dry_run": dry_run, "counts": dict(counts), "issues": issues}


def export_registry(backend: LiteLLMMemoryBackend, destination: Path) -> int:
    """Publish a complete private JSONL file without replacing an existing path."""
    if os.path.lexists(destination):
        raise ConfigError("memory export: output already exists")
    records = backend.export_records()
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=destination.parent, prefix=".memory-export-", delete=False,
        ) as output:
            temporary = output.name
            for record in records:
                output.write(json.dumps(record, ensure_ascii=True, allow_nan=False) + "\n")
            output.flush()
            os.fsync(output.fileno())
        # Atomic publication with no clobber even if a second exporter wins the race.
        os.link(temporary, destination)
    except FileExistsError:
        raise ConfigError("memory export: output already exists") from None
    except OSError:
        raise ConfigError("memory export: could not publish output file") from None
    finally:
        if temporary is not None:
            os.unlink(temporary)
    return len(records)
