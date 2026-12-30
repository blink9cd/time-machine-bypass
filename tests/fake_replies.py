"""The scripted command replies ``tests/fake_host.py``'s ``FakeHost`` is built on.

``ScriptedReplies`` holds the registered replies and picks the one that answers an argv:
the most specific match, an exact one before any prefix and a longer prefix before a
shorter, a once-only reply before a standing one of equal specificity (and used up by
that match), otherwise the earliest registered. No match raises ``UnscriptedCommand``.
The fake host's module docstring describes the behavior a suite relies on; this module
holds the reply-matching table it inherits from.

Entry point assumptions: imported by ``tests.fake_host``, which re-exports ``Effect``
and ``UnscriptedCommand``; ``src/`` is on ``sys.path`` (the tests package puts it there).
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Callable, Optional, Sequence

from tmb_host import RunResult

#: A reply's side effect, called with the argv; it may return a whole result instead.
Effect = Callable[[tuple[str, ...]], Optional[RunResult]]


class UnscriptedCommand(AssertionError):
    """The code under test ran a command no reply was registered for."""


@dataclass
class Reply:
    """One registered reply and how it matches."""

    argv: tuple[str, ...]
    prefix: bool
    once: bool
    returncode: int
    stdout: bytes
    stderr: bytes
    effect: Optional[Effect]

    def specificity(self, argv: tuple[str, ...]) -> Optional[int]:
        """How closely this reply matches *argv*: higher wins, None for no match."""
        if self.prefix:
            matched = argv[: len(self.argv)] == self.argv
            return len(self.argv) if matched else None
        # One above any prefix of the same argv, so an exact match always wins.
        return len(argv) + 1 if argv == self.argv else None


class ScriptedReplies:
    """The registered replies, and the choice of which one answers a command."""

    def __init__(self) -> None:
        """Start with no reply registered, so every command is unscripted."""
        self._replies: list[Reply] = []

    def respond(
        self,
        argv: Sequence[str],
        *,
        returncode: int = 0,
        stdout: bytes = b"",
        stderr: bytes = b"",
        effect: Optional[Effect] = None,
        prefix: bool = False,
        once: bool = False,
    ) -> None:
        """Register a reply for *argv* (or, with *prefix*, any argv starting with it)."""
        self._replies.append(
            Reply(tuple(argv), prefix, once, returncode, stdout, stderr, effect)
        )

    def _match(self, argv: tuple[str, ...]) -> Reply:
        """The reply that answers *argv*, using up a once-only one."""
        best: Optional[Reply] = None
        best_score = (-1, False)
        for reply in self._replies:
            specificity = reply.specificity(argv)
            # A once-only reply outranks a standing one of equal specificity, so a
            # test can queue "the next read says X" over a reply set up earlier.
            score = (-1 if specificity is None else specificity, reply.once)
            if specificity is not None and score > best_score:
                best, best_score = reply, score
        if best is None:
            raise UnscriptedCommand(f"no scripted reply for: {' '.join(argv)}")
        if best.once:
            self._replies.remove(best)
        return best


class OwnedStat:
    """Wrap an ``os.stat_result`` with a synthetic ``st_uid`` while keeping platform fields."""

    def __init__(self, inner: os.stat_result, uid: int) -> None:
        """Keep *inner* intact and override only ``st_uid``."""
        self._inner = inner
        self.st_uid = uid

    def __getattr__(self, name: str) -> object:
        """Delegate every other stat attribute to *inner*."""
        return getattr(self._inner, name)


def owned_stat(inner: os.stat_result, uid: int) -> OwnedStat:
    """Return a view of *inner* whose ``st_uid`` is *uid*."""
    return OwnedStat(inner, uid)
