"""Setup mode: move a folder onto a new APFS volume mounted at the same path.

``run_setup`` validates every precondition first (a refusal is a ``ToolError``, which
the entry point turns into exit 2), then builds the whole thirteen-step plan and hands it
to ``tmb_plan.run_plan``, which prints it as a dry run or performs it with ``--apply``.
The step numbers below count step 3, the mount-point guard; ``--no-guard`` leaves it out,
and each later step then numbers one lower.

The steps run in safe-failure order: the data stays recoverable after each one, and the
fstab is written only once the volume has been proven to mount. The original folder is
renamed aside and never deleted here; the last step prints how to delete it once
checked, and ``cleanup-aside`` deletes it once it has compared the two.
The new volume's UUID exists only after ``addVolume`` has run, so it lives in a
``Slot`` that step's confirm fills, and the steps after it read it as they print.

Entry point assumptions: called with resolved options on macOS as a non-root user; every
command goes through the ``Host``, and the folder, its aside and the copy check are
direct filesystem work on the user's own folder.
"""

from __future__ import annotations

import os
import shlex
import stat
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Optional, TextIO

import stdio_utf8
import tmb_commands
import tmb_fstab
import tmb_guard
import tmb_macos
import tmb_privacy
import tmb_spotlight
import tmb_unmount
from tmb_aside import aside_for, check_no_earlier_aside
from tmb_errors import ToolError
from tmb_host import COMMAND_TIMEOUT, COPY_TIMEOUT, Host, format_argv, run_checked
from tmb_options import Options, require_volume_name
from tmb_plan import Arg, ConfirmFailed, Slot, Step, command_step, confirmed, run_plan
from tmb_size import SPACE_MARGIN, format_size, quota_arg
from tmb_walk import (
    VOLUME_OWN,
    TreeStats,
    check_never_index,
    check_no_private_entries,
    manifest_difference,
    tree_manifest,
    tree_stats,
)

#: What the dry run shows until addVolume has run and its confirm read the UUID back.
UUID_PLACEHOLDER = "<new-volume-uuid>"
#: How far the fstab rewrite's commands are indented under their step's first line,
#: clear of the step number.
_REWRITE_INDENT = " " * 7


@dataclass(frozen=True)
class SetupFacts:
    """What validation established, and every value the plan is built from."""

    path: Path
    aside: Path
    fstab: Path
    fstab_exists: bool
    container: str
    name: str
    quota: int
    mode: int
    uid: int
    gid: int
    filevault: bool


# -- validate --------------------------------------------------------------------------


def _require_quota(opts: Options) -> int:
    """The quota; the entry point already requires it for setup, so this is a backstop."""
    if opts.quota is None:
        raise ToolError("setup needs --quota: the size ceiling of the new volume")
    return opts.quota


def _check_folder(path: Path, uid: int) -> os.stat_result:
    """*path*'s ``lstat``, once it is known to be a folder *uid* owns."""
    if not os.path.lexists(path):
        raise ToolError(f"{path} does not exist")
    info = os.lstat(path)
    if not stat.S_ISDIR(info.st_mode):
        raise ToolError(f"{path} is not a folder")
    if info.st_uid != uid:
        raise ToolError(
            f"{path} is not owned by you (user {uid}): setup restores ownership to "
            "the user running it"
        )
    return info


def _check_unconfigured(host: Host, path: Path, text: Optional[str]) -> None:
    """Refuse a folder something is mounted at, or one the fstab already names."""
    if tmb_fstab.is_mount_point(path, host.device_of):
        raise ToolError(f"{path} is already a mount point")
    if text is not None and tmb_fstab.entry_for(text, path) is not None:
        raise ToolError(f"the fstab already has a line mounting a volume at {path}")


def _check_name_free(host: Host, container: str, name: str) -> None:
    """Refuse a volume name the container already holds."""
    if tmb_macos.container_volumes(host, container).volumes_named(name):
        raise ToolError(
            f"a volume named {name} already exists in {container}: choose another "
            "with --name"
        )


def _check_space(data: TreeStats, quota: int, free: int) -> None:
    """Refuse data that does not fit the quota, or the container with the margin."""
    if data.bytes >= quota:
        raise ToolError(
            f"the folder holds {format_size(data.bytes)}, which does not fit under "
            f"the quota of {format_size(quota)}"
        )
    if data.bytes + SPACE_MARGIN > free:
        raise ToolError(
            f"the folder holds {format_size(data.bytes)}, and copying it needs that "
            f"plus {format_size(SPACE_MARGIN)} free; the container has "
            f"{format_size(free)} free"
        )


def validate(opts: Options, host: Host) -> SetupFacts:
    """Every precondition of setup, in the order they depend, or a ``ToolError``."""
    quota = _require_quota(opts)
    uid = host.getuid()
    folder = _check_folder(opts.path, uid)
    text = tmb_fstab.read_fstab_if_present(host, opts.fstab)
    _check_unconfigured(host, opts.path, text)
    check_no_earlier_aside(opts.path)
    apfs = tmb_macos.require_apfs(tmb_macos.volume_info(host, opts.path), opts.path)
    require_volume_name(opts.volume_name)
    _check_name_free(host, apfs.container, opts.volume_name)
    _check_space(tree_stats(opts.path), quota, apfs.container_free)
    check_no_private_entries(opts.path)
    check_never_index(opts.path)
    return SetupFacts(
        opts.path,
        aside_for(opts.path, host.now()),
        opts.fstab,
        text is not None,
        apfs.container,
        opts.volume_name,
        quota,
        stat.S_IMODE(folder.st_mode),
        uid,
        host.getgid(),
        apfs.filevault,
    )


# -- plan: steps 1 to 4, the volume, the guard and the mount ---------------------------


def _add_volume_step(host: Host, facts: SetupFacts, uuid: Slot) -> Step:
    """Step 1: create the volume unmounted; confirm exactly one has the name."""

    def found() -> None:
        named = tmb_macos.container_volumes(host, facts.container).volumes_named(
            facts.name
        )
        if len(named) != 1:
            raise ToolError(
                f"after addVolume, found {len(named)} volumes named {facts.name} in "
                f"{facts.container}, not one"
            )
        uuid.set(named[0].uuid)

    argv = ["sudo", "diskutil", "apfs", "addVolume", facts.container, "APFS"]
    argv += [facts.name, "-quota", quota_arg(facts.quota), "-nomount"]
    recover: list[Arg] = ["sudo", "diskutil", "apfs", "deleteVolume", uuid]
    return command_step(host, argv, COMMAND_TIMEOUT, recover=recover, confirm=found)


def _mode_text(mode: int) -> str:
    """A permission mode as chmod and mkdir take it: ``0750``."""
    return f"{mode:04o}"


def _put_back(facts: SetupFacts, *, exists: bool = True) -> str:
    """The command that undoes the rename aside.

    When ``facts.path`` exists, a bare ``mv`` would nest the aside inside it, so
    ``rmdir`` removes the empty recreation first; when ``facts.path`` is absent
    (``mkdir`` failed before creating it), a bare ``mv`` puts it back directly.
    """
    move = format_argv(["mv", str(facts.aside), str(facts.path)])
    if not exists:
        return move
    return f"{format_argv(['rmdir', str(facts.path)])} && {move}"


def _move_aside(facts: SetupFacts) -> None:
    """Rename the folder aside, then recreate it empty with its original mode."""
    if os.path.lexists(facts.aside):
        raise ToolError(f"{facts.aside} already exists: move it out of the way first")
    os.rename(facts.path, facts.aside)
    try:
        os.mkdir(facts.path, 0o700)
        os.chmod(facts.path, facts.mode)
    except OSError as exc:
        undo = _put_back(facts, exists=os.path.lexists(facts.path))
        raise ToolError(
            f"{facts.path} was moved to {facts.aside} but could not be recreated "
            f"({exc}); to put it back: {undo}"
        ) from exc


def _aside_step(facts: SetupFacts) -> Step:
    """Step 2: rename the folder aside (instant, same volume) and recreate it."""
    path, aside = shlex.quote(str(facts.path)), shlex.quote(str(facts.aside))
    display = f"mv {path} {aside} && mkdir -m {_mode_text(facts.mode)} {path}"
    return Step(display, lambda: _move_aside(facts), _put_back(facts))


def _require_empty(host: Host, facts: SetupFacts) -> None:
    """Refuse to mount over a folder that gained entries since it was recreated.

    The mount would hide them, and they are not in the aside the copy reads from. A
    guarded folder refuses their removal, so the advice then clears the guard first.
    """
    count = len(os.listdir(facts.path))
    if count:
        guarded = tmb_guard.is_guarded(host.flags_of(facts.path))
        unguard = format_argv(tmb_guard.unguard_argv(facts.path)) + ", then "
        word = "entry" if count == 1 else "entries"
        raise ToolError(
            f"{facts.path} holds {count} {word} written after it was recreated, "
            f"which the mount would hide: {unguard if guarded else ''}move them "
            f"back into {facts.aside}, then {_put_back(facts)}"
        )


def _require_still_empty(facts: SetupFacts) -> None:
    """Refuse to mount the volume again over entries written while it was unmounted.

    Step 9's remount uncovers the bare folder for a moment; anything written there
    then would be hidden by the mount, and is not in the aside the copy reads from.
    """
    names = sorted(os.listdir(facts.path))
    if names:
        them = "it" if len(names) == 1 else "them"
        raise ToolError(
            f"{facts.path} holds {', '.join(names)}, written while the volume was "
            f"unmounted, which the mount would hide: move {them} into {facts.aside}, "
            "then run the recovery commands below"
        )


def _refusing_entries(host: Host, facts: SetupFacts, step: Step) -> Step:
    """*step*, refused first if the folder gained entries since it was recreated."""

    def act() -> None:
        _require_empty(host, facts)
        step.action()

    return replace(step, action=act)


def _guard_step(host: Host, facts: SetupFacts) -> Step:
    """Step 3: make the empty folder immutable, refused first if it gained entries."""
    return _refusing_entries(host, facts, tmb_guard.guard_step(host, facts.path))


def _mount_step(host: Host, facts: SetupFacts, uuid: Slot) -> Step:
    """Step 4: mount the new volume at the folder, visible; confirm it is that volume.

    Visible so that step 7's exclusion takes, which it does not on a nobrowse mount;
    step 9 remounts it nobrowse.
    """

    def mounted() -> None:
        if not tmb_fstab.is_mount_point(facts.path, host.device_of):
            raise ToolError(f"{facts.path} is not mounted after diskutil mount")
        found = tmb_macos.volume_info(host, facts.path).volume_uuid
        if found != uuid.get():
            raise ToolError(f"{facts.path} is volume {found}, not {uuid.get()}")

    argv = tmb_unmount.mount_argv(facts.path, uuid, visible=True)
    recover = ["sudo", "diskutil", "unmount", str(facts.path)]
    step = command_step(host, argv, COMMAND_TIMEOUT, recover=recover, confirm=mounted)
    return _refusing_entries(host, facts, step)


# -- plan: steps 5 to 10, the volume's settings ----------------------------------------


def _ownership_honored(host: Host, path: Path) -> bool:
    """Whether the volume mounted at *path* honors file ownership."""
    return tmb_macos.require_apfs(
        tmb_macos.volume_info(host, path), path
    ).ownership_enabled


def _ownership_step(host: Host, facts: SetupFacts) -> Step:
    """Step 5: enable ownership, only if the mounted volume ignores it."""
    argv = ["sudo", "diskutil", "enableOwnership", str(facts.path)]

    def enable() -> None:
        if _ownership_honored(host, facts.path):
            return
        run_checked(host, argv, COMMAND_TIMEOUT)
        if not _ownership_honored(host, facts.path):
            raise ConfirmFailed(
                f"{facts.path} still ignores ownership after enableOwnership"
            )

    return Step(f"{format_argv(argv)} (if ownership is ignored)", enable)


def _owner_step(host: Host, facts: SetupFacts) -> Step:
    """Step 6: give the volume's root the folder's owner and mode; confirm by stat."""
    path, mode = str(facts.path), _mode_text(facts.mode)
    chown = ["sudo", "chown", f"{facts.uid}:{facts.gid}", path]
    chmod = ["sudo", "chmod", mode, path]

    def own() -> None:
        run_checked(host, chown, COMMAND_TIMEOUT)
        run_checked(host, chmod, COMMAND_TIMEOUT)
        info = os.stat(facts.path)
        seen = (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode))
        if seen != (facts.uid, facts.gid, facts.mode):
            raise ConfirmFailed(
                f"{path} has owner {seen[0]}:{seen[1]} and mode {_mode_text(seen[2])} "
                f"after chown and chmod, not {facts.uid}:{facts.gid} and {mode}"
            )

    return Step(f"{format_argv(chown)} && {format_argv(chmod)}", own)


def _exclusion_step(host: Host, facts: SetupFacts, uuid: Slot) -> Step:
    """Step 7: exclude the whole volume from Time Machine; confirm the exclusion.

    It runs while step 4's mount is still visible: on a nobrowse mount
    ``addexclusion -v`` exits 0 and lists nothing. Confirmed by Time
    Machine's own list of excluded volumes, never ``isexcluded``, which reports any
    nobrowse volume excluded, so it would pass once the volume is hidden whatever
    this did. No recovery of its own: every undo ends in deleting the volume, and a
    deleted volume's UUID left in the list is harmless.
    """
    argv = ["sudo", "tmutil", "addexclusion", "-v", str(facts.path)]
    return command_step(
        host,
        argv,
        COMMAND_TIMEOUT,
        confirm=lambda: tmb_macos.require_explicitly_excluded(host, uuid.get()),
    )


# -- plan: steps 11 to 13, the fstab, the copy and the report --------------------------


@dataclass
class _FstabSeen:
    """Whether the fstab existed when step 11 read it, so its recovery matches.

    Starts as validation saw it and is overwritten as the step reads the fstab just
    before rewriting it, because ``replace_fstab`` backs up only a file it finds then.
    """

    existed: bool


def _fstab_recovery(fstab: Path, seen: _FstabSeen) -> str:
    """How to put the fstab back: restore the backup, or remove a file setup created."""
    if seen.existed:
        return tmb_fstab.restore_command(fstab)
    return format_argv(["sudo", "rm", "--", str(fstab)])


def _confirm_fstab(host: Host, facts: SetupFacts, uuid: Slot) -> None:
    """Verify the rewritten fstab mounts *uuid* at *facts.path*."""
    entry = tmb_fstab.entry_for(tmb_fstab.read_fstab(host, facts.fstab), facts.path)
    if entry is None or entry.volume_id != uuid.get():
        raise ToolError(
            f"the fstab at {facts.fstab} does not mount {uuid.get()} at {facts.path}"
        )


def _write_fstab(host: Host, facts: SetupFacts, uuid: Slot, seen: _FstabSeen) -> None:
    """Append the volume's line to the fstab as it is now; confirm by re-reading."""
    text = tmb_fstab.read_fstab_if_present(host, facts.fstab)
    seen.existed = text is not None
    line = tmb_fstab.render_line(uuid.get(), facts.path)
    tmb_fstab.replace_fstab(host, facts.fstab, tmb_fstab.add_line(text or "", line))
    confirmed(lambda: _confirm_fstab(host, facts, uuid))


def _fstab_step(host: Host, facts: SetupFacts, uuid: Slot) -> Step:
    """Step 11: add the boot-time mount line, now the volume is proven to mount."""

    def describe() -> str:
        line = stdio_utf8.spell_unsafe(tmb_fstab.render_line(uuid.text(), facts.path))
        dest = stdio_utf8.spell_unsafe(str(facts.fstab))
        commands = tmb_fstab.describe_rewrite(facts.fstab, backup=facts.fstab_exists)
        rows = [f"add `{line}` to {dest}:"]
        rows += [f"{_REWRITE_INDENT}{command}" for command in commands]
        return "\n".join(rows)

    # The display is a function, worked out as the step prints, because it names
    # the slot inside a larger multi-line text, which an argv display cannot express.
    seen = _FstabSeen(facts.fstab_exists)
    return Step(
        describe,
        lambda: _write_fstab(host, facts, uuid, seen),
        lambda: _fstab_recovery(facts.fstab, seen),
    )


def _copy_step(host: Host, facts: SetupFacts) -> Step:
    """Step 12: copy the data back in as the user; confirm every entry matches."""

    def matches() -> None:
        # The new volume's root gains macOS's own entries once mounted (.fseventsd)
        # and the tool's Spotlight marker, which are not part of the copy; skip only
        # those the aside does not hold (an empty marker of its own is copied as is).
        own = VOLUME_OWN - set(os.listdir(facts.aside))
        want = tree_manifest(facts.aside)
        difference = manifest_difference(want, tree_manifest(facts.path, skip_top=own))
        if difference is not None:
            raise ToolError(
                f"the copy in {facts.path} does not match {facts.aside}: {difference}"
            )

    # No sudo: the user's own copy keeps the user's ownership on every file.
    argv = ["ditto", f"{facts.aside}/", f"{facts.path}/"]
    return command_step(host, argv, COPY_TIMEOUT, confirm=matches)


def status_command(opts: Options) -> str:
    """The status command to run after the next reboot, naming a non-default fstab."""
    return tmb_commands.status_command(opts.path, opts.fstab)


def _report_step(facts: SetupFacts, status: str, out: TextIO) -> Step:
    """Step 13: say where the original is and how to delete it; never delete it."""

    def report() -> None:
        for line in (
            stdio_utf8.spell_unsafe(f"The original folder is kept at {facts.aside}."),
            "Check the copy, then delete the original yourself:",
            f"  {format_argv(['rm', '-rf', str(facts.aside)])}",
            "After the next reboot, check the volume mounted:",
            f"  {status}",
        ):
            stdio_utf8.print_escaped(line, out)

    aside = stdio_utf8.spell_unsafe(str(facts.aside))
    return Step(f"keep {aside}, and print how to delete it after checking", report)


def plan(opts: Options, host: Host, facts: SetupFacts, out: TextIO) -> list[Step]:
    """The thirteen steps, in safe-failure order; the new UUID shared through one slot."""
    uuid = Slot(UUID_PLACEHOLDER)
    return [
        _add_volume_step(host, facts, uuid),
        _aside_step(facts),
        *([_guard_step(host, facts)] if opts.guard else []),
        _mount_step(host, facts, uuid),
        _ownership_step(host, facts),
        _owner_step(host, facts),
        # While the first mount is visible, so the exclusion takes.
        _exclusion_step(host, facts, uuid),
        tmb_spotlight.marker_step(facts.path),
        tmb_spotlight.remount_step(
            host, facts.path, uuid, before_mount=lambda: _require_still_empty(facts)
        ),
        tmb_spotlight.off_step(host, facts.path),
        _fstab_step(host, facts, uuid),
        _copy_step(host, facts),
        _report_step(facts, status_command(opts), out),
    ]


def run_setup(opts: Options, host: Host, out: TextIO) -> int:
    """Validate, print the FileVault note if it applies, then print or run the plan."""
    facts = validate(opts, host)
    tmb_privacy.check_full_disk_access(
        host, tmb_privacy.EXCLUDE_COMMAND, apply=opts.apply, out=out
    )
    if facts.filevault:
        stdio_utf8.print_escaped(
            stdio_utf8.spell_unsafe(tmb_macos.FILEVAULT_NOTE.format(path=facts.path)),
            out,
        )
    return run_plan(plan(opts, host, facts, out), opts.apply, out)
