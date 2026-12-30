"""Tests for setup mode: its refusals, its dry run and the FileVault note.

The applied runs are in ``test_tmb_setup_apply.py``, which shares ``SetupFixture``. Every
case runs on a ``FakeHost``; the folder, its aside and the fstab are real files in the
test's own temporary folder, and no case reaches diskutil, tmutil, mdutil, sudo, ditto
or the machine's fstab.
"""

from __future__ import annotations

import dataclasses
import io
import os
import shlex
import sys
import tempfile
import unittest
from pathlib import Path
from typing import List, Optional, Tuple
from unittest import mock

import tmb_commands
import tmb_fstab
import tmb_macos
import tmb_plan
import tmb_setup
from tmb_errors import EXIT_OK, ToolError
from tmb_macos import APFS_LIST_ARGV
from tmb_options import Options
from tmb_size import SPACE_MARGIN
from tmb_walk import NEVER_INDEX
from tests import fake_host
from tests.fake_host import (
    FAKE_CONTAINER,
    FAKE_UUID_1,
    container_entry,
    volume_entry,
)

#: The quota every case asks for unless it says otherwise: 40g.
QUOTA = 40 * 10**9
#: The name setup derives for the folder "work".
VOLUME = "bypass-work"
#: The folder's mode, distinctive so a recreated folder is seen to keep it.
FOLDER_MODE = 0o777 if sys.platform == "win32" else 0o750
#: A line the fstab already holds, so a rewrite is seen to keep it.
EXISTING_LINE = "# an existing comment\n"


def q(path: object) -> str:
    """*path* shell-quoted, as the tool prints it."""
    return shlex.quote(str(path))


class SetupFixture(unittest.TestCase):
    """A temporary folder holding the folder to move, an fstab and a scripted host."""

    def setUp(self) -> None:
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.tmp = Path(os.path.realpath(holder.name))
        self.folder = self.tmp / "work"
        (self.folder / "sub").mkdir(parents=True)
        (self.folder / "a.txt").write_bytes(b"hello")
        (self.folder / "sub" / "b.txt").write_bytes(b"world!")
        os.symlink("a.txt", self.folder / "link")
        os.chmod(self.folder, FOLDER_MODE)
        self.fstab = self.tmp / "fstab"
        self.fstab.write_bytes(EXISTING_LINE.encode())
        self.aside = self.tmp / f"work.bypass-aside-{fake_host.FAKE_STAMP}"
        owner = os.stat(self.folder)
        # The test user's own IDs, read from a folder it made: os.getuid is POSIX-only.
        self.uid, self.gid = owner.st_uid, owner.st_gid
        self.fake = fake_host.FakeHost(self.tmp, uid=self.uid, gid=self.gid)

    def options(self, *, apply: bool = False, **changes: object) -> Options:
        """Setup's options for the folder, with *changes* applied."""
        fields = {
            "mode": "setup",
            "path": self.folder,
            "quota": QUOTA,
            "name": None,
            "fstab": self.fstab,
            "warn_percent": 90,
            "finish": False,
            "apply": apply,
        }
        fields.update(changes)
        return Options(**fields)  # type: ignore[arg-type]

    def script_validation(
        self,
        *,
        filesystem: str = "apfs",
        filevault: bool = False,
        free: int = fake_host.FAKE_FREE,
        volumes: Tuple[str, ...] = ("Data",),
    ) -> None:
        """Answer the two reads validation makes: the folder's volume and its container."""
        self.fake.respond_info(
            self.folder,
            once=True,
            mount_point="/",
            volume_uuid=FAKE_UUID_1,
            filesystem=filesystem,
            filevault=filevault,
            container_free=free,
        )
        entries = [volume_entry(uuid=FAKE_UUID_1, name=name) for name in volumes]
        self.fake.respond_apfs_list([container_entry(volumes=entries)], once=True)

    def run_setup(self, opts: Options) -> Tuple[int, str]:
        """Run setup; its exit code and what it printed."""
        out = io.StringIO()
        code = tmb_setup.run_setup(opts, self.fake, out)
        return code, out.getvalue()

    def refusal(self, opts: Optional[Options] = None) -> str:
        """The ToolError message setup refuses with."""
        with self.assertRaises(ToolError) as caught:
            self.run_setup(opts if opts is not None else self.options())
        return str(caught.exception)

    def read_only_calls(self) -> List[Tuple[str, ...]]:
        """The calls validation makes: nothing else may run in a dry run."""
        return [*self.fake.volume_reads(self.folder), APFS_LIST_ARGV]


class ValidationTest(SetupFixture):
    def test_a_missing_folder_is_refused(self) -> None:
        message = self.refusal(self.options(path=self.tmp / "absent"))
        self.assertIn("does not exist", message)
        self.assertEqual(self.fake.calls, [])

    def test_a_file_is_refused(self) -> None:
        plain = self.tmp / "plain.txt"
        plain.write_bytes(b"x")
        self.assertIn("not a folder", self.refusal(self.options(path=plain)))

    def test_a_folder_owned_by_someone_else_is_refused(self) -> None:
        self.fake = fake_host.FakeHost(self.tmp, uid=self.uid + 1, gid=self.gid)
        self.assertIn("not owned by", self.refusal())

    def test_a_mount_point_is_refused(self) -> None:
        self.fake.mount(self.folder)
        self.assertIn("already a mount point", self.refusal())

    def test_a_folder_the_fstab_already_names_is_refused(self) -> None:
        line = tmb_fstab.render_line(FAKE_UUID_1, self.folder)
        self.fstab.write_bytes(f"{line}\n".encode())
        self.assertIn("already has a line", self.refusal())
        self.assertEqual(self.fake.calls, [])

    def test_a_folder_off_apfs_is_refused(self) -> None:
        self.script_validation(filesystem="hfs")
        self.assertIn("not APFS", self.refusal())

    def test_a_volume_of_that_name_already_present_is_refused(self) -> None:
        self.script_validation(volumes=("Data", VOLUME))
        message = self.refusal()
        self.assertIn(VOLUME, message)
        self.assertIn("already", message)

    def test_data_at_the_quota_is_refused(self) -> None:
        self.script_validation()
        data = tmb_setup.tree_stats(self.folder).bytes
        self.assertIn("quota", self.refusal(self.options(quota=data)))

    def test_data_just_under_the_quota_is_accepted(self) -> None:
        self.script_validation()
        data = tmb_setup.tree_stats(self.folder).bytes
        code, _ = self.run_setup(self.options(quota=data + 1))
        self.assertEqual(code, EXIT_OK)

    def test_data_and_margin_past_the_free_space_is_refused(self) -> None:
        data = tmb_setup.tree_stats(self.folder).bytes
        self.script_validation(free=data + SPACE_MARGIN - 1)
        self.assertIn("free", self.refusal())

    def test_data_and_margin_exactly_the_free_space_is_accepted(self) -> None:
        data = tmb_setup.tree_stats(self.folder).bytes
        self.script_validation(free=data + SPACE_MARGIN)
        code, _ = self.run_setup(self.options())
        self.assertEqual(code, EXIT_OK)

    def test_an_aside_from_an_earlier_setup_is_refused(self) -> None:
        """It may hold the only copy, with an empty folder left in its place."""
        for infix in (".bypass-aside-", ".snapfree-aside-"):
            with self.subTest(infix=infix):
                earlier = self.tmp / f"work{infix}20250101000000"
                earlier.mkdir()
                self.script_validation()
                message = self.refusal()
                self.assertIn(str(earlier), message)
                self.assertIn("earlier setup", message)
                earlier.rmdir()

    def test_a_taken_aside_path_is_refused(self) -> None:
        self.aside.mkdir()
        self.script_validation()
        self.assertIn(str(self.aside), self.refusal())

    def test_a_spotlight_marker_with_content_is_refused(self) -> None:
        # Setup's own marker is an empty file; one holding something is the
        # operator's, and the copy would put it where the tool keeps its own.
        (self.folder / NEVER_INDEX).write_bytes(b"notes")
        self.script_validation()
        text = self.refusal()
        self.assertIn(str(self.folder / NEVER_INDEX), text)
        self.assertIn("is not the empty file", text)

    def test_no_quota_is_refused(self) -> None:
        self.assertIn("--quota", self.refusal(self.options(quota=None)))

    def test_an_fstab_that_is_not_utf8_is_refused(self) -> None:
        self.fstab.write_bytes(b"\xff\xfe")
        self.assertIn("could not read", self.refusal())


class DryRunTest(SetupFixture):
    def test_every_step_prints_and_nothing_changes(self) -> None:
        self.script_validation()
        code, out = self.run_setup(self.options())
        self.assertEqual(code, EXIT_OK)
        self.assertEqual(self.fake.calls, self.read_only_calls())
        placeholder = "<new-volume-uuid>"
        for expected in (
            f"  1. sudo diskutil apfs addVolume {FAKE_CONTAINER} APFS {VOLUME} "
            "-quota 40g -nomount",
            f"  2. mv {q(self.folder)} {q(self.aside)} && mkdir -m {FOLDER_MODE:04o} {q(self.folder)}",
            f"  3. sudo chflags -h uchg {q(self.folder)}",
            f"  4. sudo diskutil mount -mountPoint {q(self.folder)} {placeholder}",
            f"  5. sudo diskutil enableOwnership {q(self.folder)} "
            "(if ownership is ignored)",
            f"  6. sudo chown {self.uid}:{self.gid} {q(self.folder)} "
            f"&& sudo chmod {FOLDER_MODE:04o} {q(self.folder)}",
            f"  7. sudo tmutil addexclusion -v {q(self.folder)}",
            f"  8. touch {q(self.folder / NEVER_INDEX)} (as you: an empty file that "
            "keeps Spotlight off the volume once it mounts again)",
            f"  9. sudo diskutil unmount {q(self.folder)} && sudo diskutil mount "
            f"-mountOptions nobrowse -mountPoint {q(self.folder)} {placeholder}",
            f"  10. sudo mdutil -i off {q(self.folder)}",
            f"  11. add `UUID={placeholder} {self.folder.as_posix()} apfs rw,nobrowse` "
            f"to {self.fstab}:",
            f"  12. ditto {q(f'{self.aside}/')} {q(f'{self.folder}/')}",
            f"  13. keep {self.aside}, and print how to delete it after checking",
        ):
            self.assertIn(expected, out)
        for line in tmb_fstab.describe_rewrite(self.fstab, backup=True):
            self.assertIn(f"       {line}", out)
        self.assertIn("Dry run: nothing was changed.", out)
        self.assertTrue(self.folder.is_dir())
        self.assertFalse(self.aside.exists())
        self.assertEqual(self.fstab.read_text(encoding="utf-8"), EXISTING_LINE)
        self.assertNotIn("not be encrypted", out)

    def test_no_guard_leaves_the_guard_step_out(self) -> None:
        self.script_validation()
        _, out = self.run_setup(self.options(guard=False))
        self.assertNotIn("chflags", out)
        self.assertIn(f"  3. sudo diskutil mount -mountPoint {q(self.folder)} ", out)
        self.assertIn(f"  12. keep {self.aside}", out)

    def test_an_absent_fstab_prints_no_backup(self) -> None:
        self.fstab.unlink()
        self.script_validation()
        _, out = self.run_setup(self.options())
        self.assertNotIn(".time_machine_bypass.bak", out)
        self.assertFalse(self.fstab.exists())

    def test_name_overrides_the_volume_name(self) -> None:
        self.script_validation(volumes=("Data", VOLUME))
        _, out = self.run_setup(self.options(name="scratch"))
        self.assertIn("APFS scratch -quota 40g", out)

    def test_filevault_prints_the_note_before_the_steps(self) -> None:
        self.script_validation(filevault=True)
        _, out = self.run_setup(self.options())
        self.assertIn(f"{tmb_macos.FILEVAULT_NOTE.format(path=self.folder)}\n", out)
        self.assertLess(out.index("not be encrypted"), out.index("  1. "))


class HelpersTest(SetupFixture):
    def test_the_status_command_names_a_non_default_fstab(self) -> None:
        with mock.patch.object(tmb_commands.sys, "argv", ["time_machine_bypass.py"]):
            line = tmb_setup.status_command(self.options())
        self.assertEqual(
            line,
            f"python3 time_machine_bypass.py --mode status --path {q(self.folder)} "
            f"--fstab {q(self.fstab)}",
        )

    def test_the_status_command_leaves_out_the_default_fstab(self) -> None:
        opts = self.options(fstab=tmb_fstab.DEFAULT_FSTAB)
        with mock.patch.object(tmb_commands.sys, "argv", ["/some/where/tool.py"]):
            line = tmb_setup.status_command(opts)
        self.assertEqual(line, f"python3 tool.py --mode status --path {q(self.folder)}")

    def test_validate_refuses_volume_private_entry_at_top_of_folder(self) -> None:
        self.script_validation()
        (self.folder / ".Trashes").mkdir()
        with self.assertRaisesRegex(ToolError, "reserves at a volume root"):
            tmb_setup.validate(self.options(), self.fake)

    def test_move_aside_refuses_preexisting_aside_target(self) -> None:
        self.script_validation()
        facts = tmb_setup.validate(self.options(), self.fake)
        facts.aside.mkdir()
        with self.assertRaisesRegex(ToolError, "already exists"):
            tmb_setup._move_aside(facts)

    def test_prose_escapes_terminal_and_bidi_controls_in_setup_paths_and_uuid(
        self,
    ) -> None:
        self.script_validation(filevault=True)
        base = tmb_setup.validate(self.options(), self.fake)
        tainted = dataclasses.replace(
            base,
            path=self.tmp / "work\x1b[31m\u202e",
            aside=self.tmp / "aside\x1b[31m\u202e",
            fstab=self.tmp / "fstab\x1b[31m\u202e",
        )
        fstab_header = (
            tmb_setup._fstab_step(
                self.fake, tainted, tmb_plan.Slot("UUID-\x1b[31m-\u202e")
            )
            .shown()
            .splitlines()[0]
        )
        self.assertIn(r"UUID-\x1b[31m-\u202e", fstab_header)
        # encode_field octal-escapes C0 controls (\x1b -> \033); spell_unsafe handles \u202e.
        self.assertIn(r"work\033[31m\u202e", fstab_header)
        self.assertIn(r"fstab\x1b[31m\u202e", fstab_header)
        self.assertNotIn("\x1b", fstab_header)
        self.assertNotIn("\u202e", fstab_header)

        report_out = io.StringIO()
        report_step = tmb_setup._report_step(tainted, "status-cmd", report_out)
        report_step.action()
        for prose in (report_step.shown(), report_out.getvalue().splitlines()[0]):
            self.assertIn(r"aside\x1b[31m\u202e", prose)
            self.assertNotIn("\x1b", prose)
            self.assertNotIn("\u202e", prose)

        with mock.patch.object(tmb_setup, "validate", return_value=tainted):
            _, dry_out = self.run_setup(self.options())
        filevault_line = dry_out.splitlines()[0]
        self.assertIn(r"work\x1b[31m\u202e", filevault_line)
        self.assertNotIn("\x1b", filevault_line)
        self.assertNotIn("\u202e", filevault_line)


if __name__ == "__main__":
    unittest.main()
