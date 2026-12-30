"""One status check's verdict, the line ``--mode status`` prints for it.

It lives apart from ``tmb_status`` so a check built in another module (the mount-point
guard's, in ``tmb_guard``) can return one without importing the status mode.

Entry point assumptions: pure definitions, imported by ``tmb_status`` and ``tmb_guard``.
"""

from __future__ import annotations

from dataclasses import dataclass

import stdio_utf8

#: The three levels a check line opens with.
OK = "ok"
WARN = "WARN"
FAIL = "FAIL"


@dataclass(frozen=True)
class CheckLine:
    """One check's verdict: its level, its name and what it found."""

    level: str
    check: str
    detail: str

    def render(self) -> str:
        """The line as printed; a multi-line detail is folded onto one line."""
        detail = stdio_utf8.spell_unsafe(" ".join(self.detail.splitlines()))
        return f"{self.level} {self.check}: {detail}"
