"""``--mode status``: nine read-only checks that a folder's own volume is set up right.

Each check prints one line, ``ok|WARN|FAIL <check>: <detail>``. FAIL means the state
is known to be wrong; WARN means it needs a look but is not known to be wrong (no quota,
use near the quota, a retired volume still kept, or a state that could not be read).
A host command that fails inside a check becomes that check's FAIL line rather than
ending the run, so one denied read still leaves the other checks reported.

When nothing is mounted at the folder, the volume checks are skipped: they would read
the parent volume and report on the wrong thing. The mount-point guard check is the
other way round: it reads the folder's flag only then, since a mount hides it.

Status never changes anything: it runs only ``diskutil info``, ``diskutil apfs list``,
``tmutil isexcluded`` and ``mdutil -s``, reads the folder's flags with ``lstat``, and
never runs ``sudo``.

Entry point assumptions: ``run_status`` is the ``MODES`` handler; ``opts.path`` is
already resolved through symlinks, and every host read goes through ``host``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Callable, Optional, TextIO

import stdio_utf8
import tmb_commands
import tmb_fstab
import tmb_guard
import tmb_macos
from tmb_check import FAIL, OK, WARN, CheckLine
from tmb_errors import EXIT_FAIL, EXIT_OK, EXIT_USAGE, ToolError
from tmb_host import Host
from tmb_options import Options
from tmb_size import format_size

#: The checks, in the order they print.
FSTAB_LINE = "fstab line"
MOUNTED = "mounted"
RIGHT_VOLUME = "right volume"
TM_EXCLUDED = "Time Machine excluded"
SPOTLIGHT_OFF = "Spotlight off"
OWNERSHIP = "ownership honored"
QUOTA_USE = "use against quota"
RETIRED_PENDING = "retired volume pending"
#: What the volume checks say when they cannot run.
_NOT_MOUNTED = "skipped (not mounted)"
_NO_APFS_INFO = "skipped (no APFS volume info)"
_PERCENT = 100


def _guarded(check: str, read: Callable[[], CheckLine]) -> CheckLine:
    """*read*'s line, or a FAIL line for *check* carrying the host error it raised."""
    try:
        return read()
    except ToolError as exc:
        return CheckLine(FAIL, check, str(exc))


def _mounted_check(host: Host, path: Path) -> CheckLine:
    """Check 2: something is mounted at *path*, read from ``st_dev``, never ``df``."""
    try:
        mounted = tmb_fstab.is_mount_point(path, host.device_of)
    except OSError as exc:
        return CheckLine(FAIL, MOUNTED, f"could not read the device of {path}: {exc}")
    if mounted:
        return CheckLine(OK, MOUNTED, f"a volume is mounted at {path}")
    return CheckLine(
        FAIL, MOUNTED, f"nothing is mounted at {path}: it is on its parent's volume"
    )


def _right_volume_check(
    host: Host, path: Path, entry: tmb_fstab.FstabEntry
) -> tuple[CheckLine, Optional[tmb_macos.ApfsInfo]]:
    """Check 4: the mounted volume is the fstab's; also its APFS info, if readable."""
    try:
        info = tmb_macos.volume_info(host, path)
        apfs = tmb_macos.require_apfs(info, path)
    except ToolError as exc:
        return CheckLine(FAIL, RIGHT_VOLUME, str(exc)), None
    expected = entry.volume_id
    if not tmb_fstab.same_uuid(apfs.volume_uuid, expected):
        detail = (
            f"{path} holds volume {apfs.volume_uuid}, but the fstab names {expected}"
        )
        return CheckLine(FAIL, RIGHT_VOLUME, detail), apfs
    return CheckLine(OK, RIGHT_VOLUME, f"{apfs.volume_uuid} ({info.name})"), apfs


def _excluded_line(host: Host, path: Path) -> CheckLine:
    """Check 5: Time Machine excludes *path*.

    It proves the outcome, not its cause: Time Machine treats a volume mounted nobrowse
    as excluded with or without an exclusion of its own, and ``isexcluded`` says so.
    The explicit exclusion lives in ``ExcludedVolumeUUIDs``, which setup and resize
    read under sudo, needing Full Disk Access, to confirm it; status never runs sudo.
    """
    if tmb_macos.is_excluded(host, path):
        return CheckLine(OK, TM_EXCLUDED, f"{path} is excluded")
    return CheckLine(FAIL, TM_EXCLUDED, f"{path} is not excluded from backups")


def _spotlight_line(host: Host, path: Path) -> CheckLine:
    """Check 6: Spotlight does not index the volume; unclear mdutil text is unknown."""
    disabled = tmb_macos.spotlight_disabled(host, path)
    if disabled is None:
        return CheckLine(WARN, SPOTLIGHT_OFF, "unknown: mdutil -s said neither")
    if disabled:
        return CheckLine(OK, SPOTLIGHT_OFF, "indexing is disabled")
    return CheckLine(FAIL, SPOTLIGHT_OFF, "indexing is enabled")


def _ownership_line(apfs: tmb_macos.ApfsInfo) -> CheckLine:
    """Check 7: the volume honors file ownership."""
    if apfs.ownership_enabled:
        return CheckLine(OK, OWNERSHIP, "ownership is enabled")
    return CheckLine(FAIL, OWNERSHIP, "ownership is ignored on this volume")


def _quota_detail(in_use: int, quota: int) -> str:
    """Use against quota for a person, the percentage in whole numbers."""
    percent = in_use * _PERCENT // quota
    return f"{format_size(in_use)} of {format_size(quota)} ({percent}%)"


def _quota_line(host: Host, uuid: str, warn_percent: int) -> CheckLine:
    """Check 8: the volume's use against its quota, from ``diskutil apfs list``."""
    found = tmb_macos.find_volume(tmb_macos.apfs_containers(host), uuid)
    if found is None:
        return CheckLine(
            FAIL, QUOTA_USE, f"diskutil apfs list reports no volume {uuid}"
        )
    volume = found[1]
    if volume.quota == 0:
        return CheckLine(
            WARN, QUOTA_USE, f"no quota ({format_size(volume.in_use)} used)"
        )
    detail = _quota_detail(volume.in_use, volume.quota)
    # Integer math, so the boundary is exact: no float rounds 89.99% up to 90%.
    if volume.in_use * _PERCENT >= warn_percent * volume.quota:
        return CheckLine(WARN, QUOTA_USE, f"{detail}, at or over {warn_percent}%")
    return CheckLine(OK, QUOTA_USE, detail)


def _apfs_checks(
    host: Host, apfs: Optional[tmb_macos.ApfsInfo], warn_percent: int
) -> list[CheckLine]:
    """Checks 7 and 8, which need the volume's APFS info, or their skip lines."""
    if apfs is None:
        return [
            CheckLine(WARN, check, _NO_APFS_INFO) for check in (OWNERSHIP, QUOTA_USE)
        ]
    uuid = apfs.volume_uuid
    return [
        _ownership_line(apfs),
        _guarded(QUOTA_USE, lambda: _quota_line(host, uuid, warn_percent)),
    ]


def _volume_checks(
    opts: Options, host: Host, entry: tmb_fstab.FstabEntry
) -> list[CheckLine]:
    """Checks 2 to 8: the mount, its guard, then what the mounted volume reports."""
    path = opts.path
    mounted = _mounted_check(host, path)
    guard = tmb_guard.guard_check(
        path, host.flags_of, mounted=mounted.level == OK, fstab=opts.fstab
    )
    if mounted.level != OK:
        skipped = (RIGHT_VOLUME, TM_EXCLUDED, SPOTLIGHT_OFF, OWNERSHIP, QUOTA_USE)
        return [
            mounted,
            guard,
            *(CheckLine(WARN, check, _NOT_MOUNTED) for check in skipped),
        ]
    volume, apfs = _right_volume_check(host, path, entry)
    return [
        mounted,
        guard,
        volume,
        _guarded(TM_EXCLUDED, lambda: _excluded_line(host, path)),
        _guarded(SPOTLIGHT_OFF, lambda: _spotlight_line(host, path)),
        *_apfs_checks(host, apfs, opts.warn_percent),
    ]


def _retired_check(text: str, path: Path, fstab: Path) -> CheckLine:
    """Check 9: no volume a resize retired is still waiting for ``--finish``."""
    marker = tmb_fstab.marker_for(text, path)
    if marker is None:
        return CheckLine(OK, RETIRED_PENDING, "none")
    finish = tmb_commands.finish_command(path, fstab)
    detail = (
        f"volume {marker.uuid}, retired by a resize, is kept; delete it with {finish}"
    )
    return CheckLine(WARN, RETIRED_PENDING, detail)


def _not_configured(opts: Options) -> CheckLine:
    """Check 1's line when the fstab has no line for the folder."""
    detail = f"not configured: no {opts.fstab} line mounts a volume at {opts.path}"
    return CheckLine(FAIL, FSTAB_LINE, detail)


def run_status(opts: Options, host: Host, out: TextIO) -> int:
    """Print the nine checks; exit 0 all ok, 1 any WARN or FAIL, 2 not configured."""
    text = tmb_fstab.read_fstab(host, opts.fstab)
    entry = tmb_fstab.entry_for(text, opts.path)
    if entry is None:
        stdio_utf8.print_escaped(_not_configured(opts).render(), out)
        return EXIT_USAGE
    lines = [
        CheckLine(OK, FSTAB_LINE, f"{entry.spec} at {opts.path}"),
        *_volume_checks(opts, host, entry),
        _retired_check(text, opts.path, opts.fstab),
    ]
    for line in lines:
        stdio_utf8.print_escaped(line.render(), out)
    return EXIT_OK if all(line.level == OK for line in lines) else EXIT_FAIL
