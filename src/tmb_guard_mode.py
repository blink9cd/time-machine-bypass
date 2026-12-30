"""``--mode guard``: give an existing volume's empty mount point the guard setup now sets.

A volume set up before the mount-point guard existed (``tmb_guard``), or with
``--no-guard``, has a writable folder under its mount, so a write to the path while
the volume is not mounted lands on the parent volume, inside its snapshots. ``chflags``
cannot reach that folder through the mount (it would reach the volume's root), so a
mounted volume is unmounted first, the folder made immutable, and the volume mounted
again, ``nobrowse``, as every mount but a new volume's first is.

With nothing mounted at the folder the flag can be read and set where it is: an
immutable folder needs nothing, and any other is guarded in place, the volume left
unmounted as it was found. A mounted volume hides the flag, so whether the folder
under it is guarded is known only once the unmount has uncovered it; one found
immutable then is left as it is, and the volume mounted again.

The uncovered folder must be empty: anything in it was written while the volume was
not mounted, and the guard would freeze it there while the mount hid it.

No step runs ``tmutil`` or reads Time Machine's list, so, unlike setup, resize and
teardown, this mode makes no Full Disk Access check.

Entry point assumptions: ``run_guard`` is the ``MODES`` handler, called with resolved
options; every command goes through the ``Host``, and the folder's entries are listed
directly.
"""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Optional, TextIO

import stdio_utf8
import tmb_commands
import tmb_fstab
import tmb_guard
import tmb_macos
import tmb_unmount
from tmb_errors import EXIT_OK, ToolError
from tmb_host import COMMAND_TIMEOUT, Host, format_argv
from tmb_options import Options
from tmb_plan import Step, command_step, render, run_plan, safe_diagnostic
from tmb_resize_confirm import unmounted

#: What an immutable folder with nothing mounted on it prints, instead of any step.
ALREADY_GUARDED = "{path} is already immutable: nothing to do."
#: Printed under step 2 when the folder the unmount uncovered is already immutable.
_ALREADY_UNDER = "     {path} is already immutable: nothing to change"
#: Follows the guard step's command: it may find nothing to change.
_UNLESS = "(unless it is already immutable)"
_DESCRIBE_MOUNTED = (
    "Guard: unmount volume {uuid} from {path}, make the empty folder under it "
    "immutable (chflags uchg), and mount the volume again, nobrowse."
)
_DESCRIBE_UNMOUNTED = (
    "Guard: nothing is mounted at {path}, so make the folder immutable (chflags uchg) "
    "where it is; the volume is left unmounted."
)
_QUIT_WRITERS = (
    "Quit anything that writes to {path} first: the volume is unmounted for a moment, "
    "and a busy volume is waited out, never forced."
)
#: Follows a refused unmount: the usual cause, and how to find it.
_BUSY_HINT = (
    "Nothing was changed, so nothing needs undoing: quit what has {path} open "
    "(lsof +D {quoted} lists what), then run guard again."
)
#: What an entry in the uncovered folder means, and what to do about it.
_HOLDS_ENTRIES = (
    "{path} holds {names}, written while the volume was not mounted: the guard would "
    "freeze {them} and the mount would hide {them}; {clear}move {them} out of {path}, "
    "then {then}"
)
_CLEAR_FIRST = "clear the guard with {command}, then "
#: How the refusal ends: as a refusal before any step, or as step 2's failure.
_THEN_AGAIN = "run guard again"
_THEN_RECOVER = (
    "run the recovery commands below, which mount the volume again, and guard again"
)
_DONE_MOUNTED = (
    "The folder under {path} is immutable now, and the volume is mounted over it "
    "again. status reads the guard only while the volume is not mounted; check the "
    "volume with:"
)
_DONE_UNMOUNTED = (
    "{path} is immutable now, so a write there fails; its volume is still not "
    "mounted. See why with:"
)


@dataclass(frozen=True)
class GuardJob:
    """What validation established: the folder, its volume and whether it is mounted."""

    path: Path
    fstab: Path
    #: The volume mounted at the folder, as diskutil spells it, or the fstab's if none.
    uuid: str
    mounted: bool


# -- validate --------------------------------------------------------------------------


def _require_entry(text: str, path: Path, fstab: Path) -> tmb_fstab.FstabEntry:
    """The fstab line mounting a volume at *path*, or a refusal, worded as status's."""
    entry = tmb_fstab.entry_for(text, path)
    if entry is None:
        raise ToolError(
            f"not configured: no {fstab} line mounts a volume at {path}: nothing to guard"
        )
    return entry


def _require_folder(path: Path) -> None:
    """Refuse a path that is not a real folder (symlinks refused, not followed)."""
    try:
        st = os.lstat(path)
    except OSError as exc:
        raise ToolError(f"{path} is not a folder") from exc
    if not stat.S_ISDIR(st.st_mode):
        raise ToolError(f"{path} is not a folder")


def _require_same_volume(host: Host, path: Path, entry: tmb_fstab.FstabEntry) -> str:
    """The UUID of the volume mounted at *path*, which must be the one the fstab names."""
    mounted = tmb_macos.require_apfs(
        tmb_macos.volume_info(host, path), path
    ).volume_uuid
    if not tmb_fstab.same_uuid(mounted, entry.volume_id):
        raise ToolError(
            f"the volume mounted at {path} is {mounted}, but the fstab names "
            f"{entry.volume_id}: check which volume this is before unmounting it"
        )
    return mounted


def _require_no_retired(text: str, path: Path, fstab: Path) -> None:
    """Refuse while a previous resize's retired volume is still pending deletion."""
    if tmb_fstab.marker_for(text, path) is not None:
        raise ToolError(
            f"a resize of {path} left a retired volume to delete: run "
            f"{tmb_commands.finish_command(path, fstab)} first"
        )


def validate(opts: Options, host: Host) -> GuardJob:
    """Every check guard needs before its first step, in the order they depend."""
    path = opts.path
    text = tmb_fstab.read_fstab(host, opts.fstab)
    entry = _require_entry(text, path, opts.fstab)
    _require_folder(path)
    mounted = tmb_fstab.is_mount_point(path, host.device_of)
    uuid = _require_same_volume(host, path, entry) if mounted else entry.volume_id
    _require_no_retired(text, path, opts.fstab)
    return GuardJob(path, opts.fstab, uuid, mounted)


def require_empty(host: Host, path: Path, then: str) -> None:
    """Refuse a folder holding anything, which the guard would freeze and a mount hide.

    *then* ends the advice. A folder already guarded refuses moving its entries out,
    so the advice then clears the guard first, as setup's does.
    """
    names = sorted(os.listdir(path))
    if not names:
        return
    clear = ""
    if tmb_guard.is_guarded(host.flags_of(path)):
        command = format_argv(tmb_guard.unguard_argv(path))
        clear = _CLEAR_FIRST.format(command=command)
    them = "it" if len(names) == 1 else "them"
    raise ToolError(
        _HOLDS_ENTRIES.format(
            path=path, names=", ".join(names), them=them, clear=clear, then=then
        )
    )


def _nothing_to_do(host: Host, job: GuardJob) -> bool:
    """Whether an unmounted folder is already guarded; refuse one holding anything.

    A mounted volume hides the folder, its flag and its entries alike (what P lists
    then is the volume's), so for one this is always False: its plan finds out once
    the unmount has uncovered the folder. The emptiness check comes first, so a
    guarded folder holding entries the next mount would hide is refused too.
    """
    if job.mounted:
        return False
    require_empty(host, job.path, _THEN_AGAIN)
    return tmb_guard.is_guarded(host.flags_of(job.path))


# -- plan ------------------------------------------------------------------------------


def _unmount_step(host: Host, job: GuardJob) -> Step:
    """Step 1: unmount the volume, waiting out a busy one, confirmed by ``st_dev``.

    Its recovery, the mount, is printed only while the volume is off the folder: an
    unmount that did not take leaves nothing to mount again.
    """

    def recover() -> Optional[str]:
        if tmb_fstab.is_mount_point(job.path, host.device_of):
            return None
        return render(tmb_unmount.mount_argv(job.path, job.uuid))

    return tmb_unmount.unmount_step(
        host,
        job.path,
        recover=recover,
        confirm=unmounted(host, job.path),
        hint=_BUSY_HINT.format(path=job.path, quoted=render([str(job.path)])),
    )


@dataclass
class _Ran:
    """How far the guard step got, so its undo prints only after a failed confirm.

    A completed guard is never undone: a later failure leaves the volume off the
    folder, exactly when the guard should stay, and a mount over it still works.
    """

    chflags: bool = False
    completed: bool = False


def _guard_step(host: Host, job: GuardJob, out: TextIO) -> Step:
    """Step 2 (step 1 when nothing was mounted): make the uncovered folder immutable.

    Refused first if the folder holds anything. A folder already immutable is left as
    it is, which reading its flag confirms. Only a ``chflags`` whose read-back failed
    prints ``chflags nouchg`` as its undo; once confirmed, the guard stays.
    """
    inner = tmb_guard.guard_step(host, job.path)
    ran = _Ran()
    then = _THEN_RECOVER if job.mounted else _THEN_AGAIN

    def act() -> None:
        require_empty(host, job.path, then)
        if tmb_guard.is_guarded(host.flags_of(job.path)):
            stdio_utf8.print_escaped(
                safe_diagnostic(_ALREADY_UNDER.format(path=job.path)), out
            )
            return
        # Set before the command: a confirm that fails after it ran still prints
        # the undo, since the flag may have taken.
        ran.chflags = True
        inner.action()
        ran.completed = True

    def recover() -> Optional[str]:
        failed_confirm = ran.chflags and not ran.completed
        return inner.recovery_line() if failed_confirm else None

    return Step(f"{inner.shown()} {_UNLESS}", act, recover)


def _mount_step(host: Host, job: GuardJob) -> Step:
    """Step 3: mount the volume again, nobrowse; confirmed by ``st_dev`` and its UUID.

    Refused first if the folder gained entries while unmounted (e.g. while ``sudo``
    waited for a password), so the mount never hides them.
    """

    def mounted() -> None:
        if not tmb_fstab.is_mount_point(job.path, host.device_of):
            raise ToolError(f"{job.path} is not mounted after diskutil mount")
        info = tmb_macos.volume_info(host, job.path)
        found = tmb_macos.require_apfs(info, job.path).volume_uuid
        if not tmb_fstab.same_uuid(found, job.uuid):
            raise ToolError(f"{job.path} is volume {found}, not {job.uuid}")

    step = command_step(
        host,
        tmb_unmount.mount_argv(job.path, job.uuid),
        COMMAND_TIMEOUT,
        recover=tmb_unmount.unmount_argv(job.path),
        confirm=mounted,
    )

    def act() -> None:
        require_empty(host, job.path, _THEN_RECOVER)
        step.action()

    return replace(step, action=act)


def plan_guard(job: GuardJob, host: Host, out: TextIO) -> list[Step]:
    """The steps: the guard alone, or between an unmount and a mount when mounted."""
    guard = _guard_step(host, job, out)
    if not job.mounted:
        return [guard]
    return [_unmount_step(host, job), guard, _mount_step(host, job)]


# -- run -------------------------------------------------------------------------------


def _print_intro(job: GuardJob, out: TextIO) -> None:
    """What the run will do, and, for a mounted volume, to quit what writes there."""
    if not job.mounted:
        stdio_utf8.print_escaped(
            safe_diagnostic(_DESCRIBE_UNMOUNTED.format(path=job.path)), out
        )
        return
    stdio_utf8.print_escaped(
        safe_diagnostic(_DESCRIBE_MOUNTED.format(uuid=job.uuid, path=job.path)), out
    )
    stdio_utf8.print_escaped(safe_diagnostic(_QUIT_WRITERS.format(path=job.path)), out)


def _print_done(job: GuardJob, out: TextIO) -> None:
    """What the run left, and the status command to check it with."""
    done = _DONE_MOUNTED if job.mounted else _DONE_UNMOUNTED
    stdio_utf8.print_escaped(safe_diagnostic(done.format(path=job.path)), out)
    stdio_utf8.print_escaped(
        f"  {tmb_commands.status_command(job.path, job.fstab)}", out
    )


def run_guard(opts: Options, host: Host, out: TextIO) -> int:
    """The ``guard`` handler: validate, print or perform the steps, then say so.

    A refusal raises ``ToolError`` before anything changes; the entry point turns it
    into exit 2. A failed step returns ``EXIT_FAIL`` once its recovery is printed.
    """
    job = validate(opts, host)
    if _nothing_to_do(host, job):
        stdio_utf8.print_escaped(
            safe_diagnostic(ALREADY_GUARDED.format(path=job.path)), out
        )
        return EXIT_OK
    _print_intro(job, out)
    code = run_plan(plan_guard(job, host, out), opts.apply, out)
    if opts.apply and code == EXIT_OK:
        _print_done(job, out)
    return code
