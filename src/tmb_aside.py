"""The names of the folders setup sets aside, and finding the ones beside a folder.

Setup renames the original folder aside before anything is copied, so until its copy
step has finished an aside may hold the only copy of the data. Setup looks for one
left by an earlier run before it starts, and ``cleanup-aside`` looks for the one to
remove; both read the same two forms from here.

Entry point assumptions: *path* is resolved, and its parent folder can be listed.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from tmb_errors import ToolError

#: The original folder is renamed to its own name plus this and a stamp.
ASIDE_INFIX = ".bypass-aside-"
#: What setup used when the tool was called apfs_tm_snapfree: read, never written, so a
#: folder set aside then is still found.
_FORMER_ASIDE_INFIX = ".snapfree-aside-"


def _aside_pattern(folder_name: str) -> re.Pattern[str]:
    """Match ``<folder_name>.bypass-aside-<14 digits>``, or its former form, exactly."""
    infix = f"(?:{re.escape(ASIDE_INFIX)}|{re.escape(_FORMER_ASIDE_INFIX)})"
    return re.compile(re.escape(folder_name) + infix + r"[0-9]{14}\Z")


def asides_beside(path: Path) -> list[Path]:
    """Every entry beside *path* named as an aside of it, sorted."""
    pattern = _aside_pattern(path.name)
    try:
        names = os.listdir(path.parent)
    except OSError as exc:
        raise ToolError(f"could not list {path.parent}: {exc.strerror or exc}") from exc
    return sorted(path.parent / name for name in names if pattern.fullmatch(name))


def check_no_earlier_aside(path: Path) -> None:
    """Refuse when an earlier setup's aside is still beside *path*.

    That setup may have stopped before its copy finished. Its data is then only in the
    aside, and *path* is the empty folder left in its place, which this run would move
    onto a volume as if it were the data.
    """
    found = asides_beside(path)
    if found:
        raise ToolError(
            f"{found[0]} already exists: an earlier setup left it, and it may hold the "
            f"only copy of your data. Compare it with {path}, then put it back or move "
            "it elsewhere, and run setup again"
        )


def aside_for(path: Path, stamp: str) -> Path:
    """Where the original folder is renamed to."""
    return path.with_name(f"{path.name}{ASIDE_INFIX}{stamp}")
