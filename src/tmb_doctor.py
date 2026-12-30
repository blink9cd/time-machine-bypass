"""``--mode doctor``: read-only preflight checks for macOS, Python, tools, FDA, and APFS.

Each check prints one line using ``tmb_check.CheckLine`` (``ok|WARN|FAIL <check>: <detail>``)
with actionable fix instructions for any failed check. Exits 0 when ready, or 1 when
action is needed. Never mutates anything on the host.

Entry point assumptions: ``run_doctor`` is the ``MODES`` handler; every host read goes
through ``host`` so the suite is 100% host-isolated.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import TextIO

import stdio_utf8
import tmb_fstab
import tmb_host
import tmb_macos
import tmb_privacy
from tmb_check import FAIL, OK, WARN, CheckLine
from tmb_errors import EXIT_FAIL, EXIT_OK, ToolError
from tmb_host import Host
from tmb_options import Options

_DARWIN = "darwin"
_MIN_PYTHON = (3, 9, 0)
_ROOT_UID = 0
_REQUIRED_TOOLS = ("diskutil", "tmutil", "mdutil", "ditto", "sudo")
_FDA_SETTINGS = "System Settings > Privacy & Security > Full Disk Access"


def _platform_check(host: Host) -> CheckLine:
    """Verify the host is macOS."""
    if host.platform == _DARWIN:
        return CheckLine(OK, "platform", "macOS (darwin)")
    return CheckLine(
        FAIL,
        "platform",
        f"runs only on macOS (this is {host.platform}); run this tool on a Mac with APFS",
    )


def _python_check(host: Host) -> CheckLine:
    """Verify Python meets the 3.9+ floor."""
    ver = ".".join(str(part) for part in host.python_version)
    if host.python_version >= _MIN_PYTHON:
        return CheckLine(OK, "python", f"Python {ver} (>= 3.9 required)")
    return CheckLine(
        FAIL,
        "python",
        f"Python {ver} is too old; install Python 3.9 or newer "
        "(Xcode Command Line Tools provides 3.9+)",
    )


def _user_check(host: Host) -> CheckLine:
    """Verify the tool is run as a normal user rather than root."""
    uid = host.getuid()
    if uid != _ROOT_UID:
        return CheckLine(OK, "user", f"running as user {uid} (not root)")
    return CheckLine(
        FAIL,
        "user",
        "running as root; run as your normal user so sudo prompts only for privileged steps",
    )


def _tool_checks(host: Host) -> list[CheckLine]:
    """Verify required macOS disk/Time Machine binaries exist at their pinned paths."""
    lines: list[CheckLine] = []
    for name in _REQUIRED_TOOLS:
        pinned = tmb_host.MACOS_SYSTEM_TOOLS[name]
        if host.is_executable(Path(pinned)):
            lines.append(CheckLine(OK, name, pinned))
        else:
            lines.append(
                CheckLine(
                    FAIL,
                    name,
                    f"{pinned} not found or not executable; "
                    "verify macOS system tools are intact",
                )
            )
    return lines


def _fda_check(host: Host) -> CheckLine:
    """Verify Full Disk Access via the existing Time Machine plist read probe."""
    granted = tmb_privacy.full_disk_access(host)
    if granted is True:
        return CheckLine(
            OK,
            "Full Disk Access",
            f"granted (readable {tmb_privacy.TIME_MACHINE_PREFERENCES})",
        )
    if granted is False:
        app = tmb_privacy.terminal_app(host)
        return CheckLine(
            FAIL,
            "Full Disk Access",
            f"{app} lacks Full Disk Access; grant it in {_FDA_SETTINGS}, "
            f"then quit and reopen {app}",
        )
    return CheckLine(
        WARN,
        "Full Disk Access",
        "could not determine (Time Machine preferences not readable or not yet configured)",
    )


def _path_check(host: Host, path: Path) -> CheckLine:
    """Verify optional ``--path`` exists, is a folder, and lives on an APFS volume."""
    try:
        info_stat = os.lstat(path)
    except FileNotFoundError:
        return CheckLine(
            FAIL, "target path", f"{path} does not exist; pass an existing folder path"
        )
    except OSError as exc:
        return CheckLine(FAIL, "target path", f"could not inspect {path}: {exc}")
    if not stat.S_ISDIR(info_stat.st_mode):
        return CheckLine(
            FAIL, "target path", f"{path} is not a folder; pass a directory path"
        )
    try:
        mounted = tmb_fstab.is_mount_point(path, host.device_of)
    except OSError as exc:
        return CheckLine(
            FAIL, "target path", f"could not check mount state of {path}: {exc}"
        )
    if mounted:
        return CheckLine(
            WARN,
            "target path",
            f"a volume is already mounted at {path}, so setup would refuse it; "
            "check it with --mode status",
        )
    if info_stat.st_uid != host.getuid():
        return CheckLine(
            FAIL, "target path", f"{path} is not owned by you, so setup would refuse it"
        )
    try:
        info = tmb_macos.volume_info(host, path)
    except ToolError as exc:
        return CheckLine(FAIL, "target path", str(exc))
    try:
        apfs = tmb_macos.require_apfs(info, path)
    except ToolError as exc:
        return CheckLine(
            FAIL,
            "target path",
            f"{exc}; move the folder onto an APFS volume first",
        )
    return CheckLine(
        OK,
        "target path",
        f"{path} is on APFS container {apfs.container} ({info.name})",
    )


def run_doctor(opts: Options, host: Host, out: TextIO) -> int:
    """Run read-only preflight checks and return 0 if ready or 1 if action is needed."""
    lines: list[CheckLine] = [_platform_check(host), _python_check(host)]
    if host.platform == _DARWIN:
        lines.append(_user_check(host))
        lines.extend(_tool_checks(host))
        lines.append(_fda_check(host))
        if opts.path_given:
            lines.append(_path_check(host, opts.path))
    for line in lines:
        stdio_utf8.print_escaped(line.render(), out)
    return EXIT_FAIL if any(line.level == FAIL for line in lines) else EXIT_OK
