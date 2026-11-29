"""Small shared value types for review findings."""

from __future__ import annotations

import re
from dataclasses import dataclass

_CODE_RE = re.compile(r"^[a-z0-9_]{1,64}$")


@dataclass(frozen=True)
class Finding:
    """A single, static review finding.

    ``message`` is a fixed explanation.  It deliberately contains no excerpt
    of the reviewed file so that logs and rejection reasons cannot leak the
    material that triggered the finding.
    """

    code: str
    message: str

    def __post_init__(self) -> None:
        if not _CODE_RE.fullmatch(self.code):
            raise ValueError("finding code must be a short lowercase identifier")
        if not self.message:
            raise ValueError("finding message must not be empty")
