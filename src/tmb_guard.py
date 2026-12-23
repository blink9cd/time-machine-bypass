"""The mount-point guard: the empty folder a volume mounts over, made immutable.

A volume that fails to mount does so silently, and whatever then writes to its path
writes into the plain folder underneath, on the parent volume and inside its snapshots.
Setup makes that folder immutable (``chflags uchg``) before the volume first mounts over
it, so such a write fails loudly instead. The flag belongs to the folder, not to the
volume: the mount hides it and leaves it in place, so it guards every later boot, and a
mount over an immutable folder still succeeds (macOS 27, seen live).

Teardown clears the flag before it removes or renames the uncovered folder, which an
immutable folder refuses. Status reads it only while nothing is mounted: through a mount,
``lstat`` describes the volume's root rather than the folder under it. For the same
reason ``chflags`` cannot set it through a mount, so a volume set up without the guard
gets it from ``--mode guard`` (``tmb_guard_mode``), which unmounts the volume first.

Entry point assumptions: the steps run through ``tmb_plan.run_plan`` with every command
on the ``Host``; the status check is handed the flag reader, so it never runs a command.
"""

from __future__ import annotations

import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from tmb_check import OK, WARN, CheckLine
from tmb_commands import guard_command
from tmb_errors import ToolError
from tmb_host import COMMAND_TIMEOUT, Host, run_checked
from tmb_plan import Step, command_step, confirmed, render

#: The flag ``chflags uchg`` sets: the user immutable flag, which forbids adding,
#: removing or renaming an entry in the folder, and renaming or removing the folder.
GUARD_FLAG = stat.UF_IMMUTABLE
#: The status check's name, as its line prints it.
GUARD_CHECK = "mount point guard"


def is_guarded(flags: int) -> bool:
    """Whether a folder with these file *flags* is immutable."""
    return bool(flags & GUARD_FLAG)


def guard_argv(path: Path) -> list[str]:
    """The command that guards *path*, without following a symlink."""
    return ["sudo", "chflags", "-h", "uchg", str(path)]


def unguard_argv(path: Path) -> list[str]:
    """The command that clears *path*'s guard, without following a symlink."""
    return ["sudo", "chflags", "-h", "nouchg", str(path)]


def guard_step(host: Host, path: Path) -> Step:
    """Make the empty folder at *path* immutable; confirm the flag is set.

    It runs before the volume first mounts over the folder, while the flag can still be
    read; its undo clears the flag, which the folder's own undo then needs.
    """

    def guarded() -> None:
        if not is_guarded(host.flags_of(path)):
            raise ToolError(f"{path} is not immutable after chflags uchg")

    return command_step(
        host,
        guard_argv(path),
        COMMAND_TIMEOUT,
        recover=unguard_argv(path),
        confirm=guarded,
    )


@dataclass
class _Seen:
    """Whether the folder was guarded when the unguard step read it."""

    guarded: bool = False


def unguard_step(host: Host, path: Path) -> Step:
    """Clear the guard of the uncovered folder at *path*; confirm the flag is gone.

    It runs on a folder that may never have been guarded (a volume set up before the
    guard existed, or with ``--no-guard``), where ``nouchg`` changes nothing. So the
    flag is read first, and the undo sets it again only if it was set.
    """
    seen = _Seen()

    def require_unguarded() -> None:
        if is_guarded(host.flags_of(path)):
            raise ToolError(f"{path} is still immutable after chflags nouchg")

    def unguard() -> None:
        seen.guarded = is_guarded(host.flags_of(path))
        run_checked(host, unguard_argv(path), COMMAND_TIMEOUT)
        confirmed(require_unguarded)

    def recover() -> Optional[str]:
        return render(guard_argv(path)) if seen.guarded else None

    return Step(unguard_argv(path), unguard, recover)


def guard_check(
    path: Path, flags_of: Callable[[Path], int], *, mounted: bool, fstab: Path
) -> CheckLine:
    """The status line for *path*'s guard, read through *flags_of* only if unmounted.

    While a volume is mounted the folder's flag cannot be seen, so the line is ok and
    says so: the guard matters only once the volume has failed to mount, which the
    ``mounted`` check reports on its own. A missing guard names the guard mode's
    command under *fstab*, which works whether or not the volume is mounted by then.
    """
    if mounted:
        return CheckLine(
            OK, GUARD_CHECK, "not readable while a volume is mounted over the folder"
        )
    try:
        flags = flags_of(path)
    except OSError as exc:
        return CheckLine(
            WARN, GUARD_CHECK, f"could not read the flags of {path}: {exc}"
        )
    if is_guarded(flags):
        return CheckLine(
            OK,
            GUARD_CHECK,
            "the empty mount point is immutable, so a write there fails",
        )
    return CheckLine(
        WARN,
        GUARD_CHECK,
        f"the empty mount point is not guarded, so a write to {path} lands on the "
        f"parent volume; guard it with {guard_command(path, fstab)}",
    )
