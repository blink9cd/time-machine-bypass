"""``--mode cleanup-aside``: remove the folder setup set aside, once its copy is proven.

After ``setup`` moves a folder onto its own APFS volume, the original folder stays beside
it, renamed (``<name>.bypass-aside-<YYYYmmddHHMMSS>``). Setup writes the fstab line before
it copies the data, so a mounted, configured volume does not show that the copy finished:
the aside may still be the only copy. This mode therefore compares the two itself, and
refuses unless every entry of the aside is on the volume with the same kind, the same link
target and the same bytes. Entries only the volume holds are newer work and do not matter.
A folder that has changed since setup is refused too, naming the first difference: only
its owner can say whether the older version is still wanted.

Entry point assumptions: called on macOS as a non-root user with resolved ``opts.path``.
"""

from __future__ import annotations

import filecmp
import os
import shutil
import stat
from pathlib import Path
from typing import Optional, TextIO

import tmb_fstab
import tmb_macos
from tmb_aside import ASIDE_INFIX, asides_beside
from tmb_errors import ToolError
from tmb_host import Host, format_argv
from tmb_options import Options
from tmb_plan import ConfirmFailed, Step, run_plan
from tmb_walk import (
    KIND_DIR,
    KIND_FILE,
    VOLUME_OWN,
    Manifest,
    manifest_difference,
    tree_manifest,
)


def _require_volume(opts: Options, host: Host) -> None:
    """Refuse unless the volume the fstab names is the one mounted at the folder."""
    if not tmb_fstab.is_mount_point(opts.path, host.device_of):
        raise ToolError(
            f"nothing is mounted at {opts.path}: verify the bypass volume is "
            "mounted before removing the aside backup"
        )
    entry = tmb_fstab.entry_for(tmb_fstab.read_fstab(host, opts.fstab), opts.path)
    if entry is None:
        raise ToolError(
            f"the fstab at {opts.fstab} has no line for {opts.path}: run status to "
            "verify setup before removing the aside backup"
        )
    info = tmb_macos.volume_info(host, opts.path)
    apfs = tmb_macos.require_apfs(info, opts.path)
    if not tmb_fstab.same_uuid(apfs.volume_uuid, entry.volume_id):
        raise ToolError(
            f"{opts.path} holds volume {apfs.volume_uuid}, "
            f"but the fstab names {entry.volume_id}"
        )


def _only_aside(path: Path) -> Path:
    """The one aside beside *path*; none, or more than one, is a ``ToolError``."""
    found = asides_beside(path)
    if not found:
        raise ToolError(
            f"no aside backup folder found beside {path} "
            f"(expected {path.name}{ASIDE_INFIX}<timestamp>)"
        )
    if len(found) > 1:
        names = ", ".join(str(aside) for aside in found)
        raise ToolError(
            f"more than one aside backup is beside {path}: {names}; an earlier setup "
            "may not have finished, so check each and remove them yourself"
        )
    return found[0]


def _aside_identity(aside: Path, host: Host) -> tuple[int, int]:
    """The device and inode of *aside*, once it is the user's own plain folder."""
    found = os.lstat(aside)
    if not stat.S_ISDIR(found.st_mode):
        raise ToolError(
            f"{aside} is not a folder (refusing to remove a symlink or file)"
        )
    uid = host.getuid()
    if found.st_uid != uid:
        raise ToolError(
            f"{aside} is not owned by you (user {uid}); refusing to remove it"
        )
    return found.st_dev, found.st_ino


def _require_no_mounts(aside: Path, entries: Manifest, host: Host) -> None:
    """Refuse when *aside*, or a folder inside it, is a mount point."""
    folders = [aside / entry.path for entry in entries if entry.kind == KIND_DIR]
    for folder in (aside, *folders):
        if tmb_fstab.is_mount_point(folder, host.device_of):
            raise ToolError(
                f"{folder} is a mount point; refusing to remove a mounted volume"
            )


def _content_difference(aside: Path, path: Path, entries: Manifest) -> Optional[str]:
    """The first file whose bytes differ between the two folders, or None."""
    for entry in entries:
        if entry.kind != KIND_FILE:
            continue
        try:
            same = filecmp.cmp(aside / entry.path, path / entry.path, shallow=False)
        except OSError as exc:
            return f"could not compare {entry.path}: {exc}"
        if not same:
            return f"different contents: {entry.path}"
    return None


def _require_copied(aside: Path, path: Path, entries: Manifest) -> None:
    """Refuse unless every one of the aside's *entries* is on the volume, unchanged."""
    # As setup's own check: macOS's entries at the volume's root are not part of the
    # copy, and some are root-only, so skip those the aside does not hold itself.
    own = VOLUME_OWN - set(os.listdir(aside))
    on_volume = set(tree_manifest(path, skip_top=own))
    shared = tuple(entry for entry in entries if entry in on_volume)
    difference = manifest_difference(entries, shared) or _content_difference(
        aside, path, entries
    )
    if difference is not None:
        raise ToolError(
            f"{aside} is not all on the volume at {path}: {difference}; nothing was "
            "removed. The copy may not have finished, or you may have changed the "
            "folder since setup. If you no longer need the original, delete it "
            f"yourself: {format_argv(['rm', '-rf', str(aside)])}"
        )


def _remove_step(
    opts: Options,
    host: Host,
    aside: Path,
    identity: tuple[int, int],
    entries: Manifest,
) -> Step:
    """The step removing *aside*, still the folder checked, and confirming it is gone."""

    def remove() -> None:
        # The comparison can take long, so what it relied on is read again first.
        _require_volume(opts, host)
        if _aside_identity(aside, host) != identity:
            raise ToolError(f"{aside} changed since it was checked: not removed")
        current = tree_manifest(aside)
        _require_no_mounts(aside, current, host)
        difference = manifest_difference(entries, current)
        if difference is not None:
            raise ToolError(
                f"{aside} changed since it was checked ({difference}): not removed"
            )
        shutil.rmtree(aside)
        if os.path.lexists(aside):  # pragma: no cover - defensive post-rmtree guard
            raise ConfirmFailed(f"{aside} still exists after removal")

    return Step(format_argv(["rm", "-rf", str(aside)]), remove)


def run_cleanup_aside(opts: Options, host: Host, out: TextIO) -> int:
    """Prove the aside is all on the mounted volume, then print or run its removal."""
    _require_volume(opts, host)
    aside = _only_aside(opts.path)
    identity = _aside_identity(aside, host)
    entries = tree_manifest(aside)
    _require_no_mounts(aside, entries, host)
    _require_copied(aside, opts.path, entries)
    print(f"Every entry of {aside} is on the volume at {opts.path}.", file=out)
    return run_plan(
        [_remove_step(opts, host, aside, identity, entries)], opts.apply, out
    )
