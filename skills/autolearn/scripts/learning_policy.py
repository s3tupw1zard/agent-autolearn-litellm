"""Deterministic learning policy for the memory-vs-skill decision.

The learning loop already has one recurrence rule: a pattern becomes a skill
candidate only after it recurs across ``proposer_min_sessions`` distinct
sessions, and a pending proposal is promoted only after its resolution passes
falsification (``proposer.py``). This module does not add a second learning
path. It names that rule in one place, produces a small auditable decision
record (signal, repetition, benefit) and keeps the check free of model calls.

Local mode is unchanged: the CLI keeps its existing behavior. LiteLLM mode uses
``decide_skill`` before a skill is created and writes the record to the local,
append-only ``learning-decisions.jsonl`` persona file. That file is an audit
trail, not a store that drives learning.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from privacy import chmod_private, sanitize

RECURRENCE_MIN_SESSIONS = 3
DECISIONS_FILE = "learning-decisions.jsonl"
MAX_SIGNAL_CHARS = 500


def recurrence_threshold(config: dict | None = None) -> int:
    """Return the cross-session threshold, reusing the proposer's setting."""
    value = (config or {}).get("proposer_min_sessions", RECURRENCE_MIN_SESSIONS)
    return int(value)


def decide_skill(
    *,
    signal: str,
    sessions_count: int,
    threshold: int = RECURRENCE_MIN_SESSIONS,
    mode: str = "local",
    existing_skill: str | None = None,
    benefit: str = "",
) -> dict:
    """Classify a candidate as an existing-skill patch, a new skill or a memory.

    The decision is deterministic and makes no model call. ``existing_skill``
    wins because patching an existing skill is preferred over creating a new
    one. A new skill requires ``sessions_count >= threshold``; every one-off
    pattern is routed to the explicit memory or wiki path instead.
    """
    signal = (signal or "").strip()[:MAX_SIGNAL_CHARS]
    if existing_skill:
        decision = "patch"
        rationale = (
            f"an existing skill ({existing_skill}) covers this pattern; patch it "
            "instead of creating another skill"
        )
    elif sessions_count >= threshold:
        decision = "skill"
        rationale = (
            f"pattern recurred in {sessions_count} sessions (threshold {threshold}); "
            "it is eligible for one skill change"
        )
    else:
        decision = "memory"
        rationale = (
            f"pattern seen in {sessions_count} session(s), below the {threshold}-session "
            "threshold; record it as memory or a wiki pattern, not a skill"
        )
    return {
        "signal": signal,
        "sessions_count": int(sessions_count),
        "threshold": int(threshold),
        "benefit": (benefit or "").strip()[:MAX_SIGNAL_CHARS],
        "decision": decision,
        "rationale": rationale,
        "mode": mode,
    }


def append_decision(persona_dir: Path, record: dict, *, source: str, skill: str = "") -> Path:
    """Append one decision record to the local audit trail.

    The file is local in every mode (like proposals and the wiki); it records
    why a skill was or was not created, without becoming input to the learning
    loop.
    """
    path = Path(persona_dir) / DECISIONS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    entry = {
        "recorded_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "source": source,
        **record,
    }
    # The audit trail is local, but it must not copy secrets, URLs or paths.
    for field in ("signal", "benefit", "rationale"):
        if isinstance(entry.get(field), str):
            entry[field] = sanitize(entry[field])[:MAX_SIGNAL_CHARS]
    if skill:
        entry["skill"] = skill
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False, sort_keys=True) + "\n")
    chmod_private(path)
    return path
