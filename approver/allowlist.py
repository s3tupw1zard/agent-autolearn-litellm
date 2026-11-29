"""Read-only allowlist of managed skill names."""

from __future__ import annotations

from pathlib import Path

from .errors import ConfigError
from .manifest import NAME_RE


def load_allowlist(path: Path | str) -> frozenset[str]:
    """Load a UTF-8 allowlist of lowercase skill slugs.

    Blank lines and lines beginning with ``#`` are ignored.  A missing,
    unreadable, or malformed file is a configuration error; an empty allowlist is
    valid and means the approver will not approve anything.  This module never
    writes to the file.
    """

    allowlist_path = Path(path)
    try:
        text = allowlist_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"allowlist file is not readable: {allowlist_path}") from exc
    names: set[str] = set()
    for line_number, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if not NAME_RE.fullmatch(line):
            raise ConfigError(
                f"allowlist line {line_number} is not a lowercase skill slug"
            )
        names.add(line)
    return frozenset(names)
