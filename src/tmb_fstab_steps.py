"""The plan step that rewrites the fstab and reads it back, shared by the modes.

It lives apart from ``tmb_fstab`` so that library keeps to text, the fstab file and
the mount check, with no dependency on the plan machinery: another tool can import
``tmb_fstab`` alone.

Entry point assumptions: called by the mode modules while they build a plan; the step
runs through the ``Host`` it is handed.
"""

from __future__ import annotations

from pathlib import Path
from typing import Callable

import stdio_utf8
from tmb_errors import ToolError
from tmb_fstab import describe_rewrite, read_fstab, replace_fstab, restore_command
from tmb_host import Host
from tmb_plan import Step, confirmed


def fstab_step(
    host: Host,
    fstab: Path,
    what: str,
    edit: Callable[[str], str],
    took: Callable[[str], bool],
) -> Step:
    """A step rewriting *fstab* with *edit*, then re-reading it until *took* holds.

    The text is read again when the step runs, not when the plan is built, so an
    edit made in between is kept. A rewrite that cannot be read back is a
    ``ConfirmFailed``: the fstab may already have been replaced, so the recovery
    block prints this step's restore command too.
    """

    def verify() -> None:
        if not took(read_fstab(host, fstab)):
            raise ToolError(
                f"{fstab} does not show the change ({what}) after the rewrite"
            )

    def act() -> None:
        replace_fstab(host, fstab, edit(read_fstab(host, fstab)))
        confirmed(verify)

    commands = " && ".join(describe_rewrite(fstab, backup=True))
    shown_fstab = stdio_utf8.spell_unsafe(str(fstab))
    shown_what = stdio_utf8.spell_unsafe(what)
    return Step(
        f"in {shown_fstab}, {shown_what}: {commands}",
        act,
        restore_command(fstab),
    )
