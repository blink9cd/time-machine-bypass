"""Tests for the mount-point guard: its two steps and its status check.

Every command is a scripted reply on the fake host, and a folder's flags are the fake's
own record, so no test sets a real file flag or runs ``chflags``.
"""

import io
import os
import stat
import tempfile
import unittest
from pathlib import Path
from typing import List
from unittest import mock

import tmb_commands
import tmb_guard
from tmb_check import OK, WARN
from tmb_errors import EXIT_FAIL, EXIT_OK
from tmb_host import COMMAND_TIMEOUT, format_argv
from tmb_plan import ConfirmFailed, run_plan
from tests import fake_host

#: A non-default fstab, which the printed guard command must carry.
_FSTAB = Path("/fake/fstab")


class _GuardCase(unittest.TestCase):
    def setUp(self) -> None:
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.tmp = Path(os.path.realpath(holder.name))
        self.folder = self.tmp / "scratch"
        self.folder.mkdir()
        self.fake = fake_host.FakeHost(self.tmp)

    def uchg(self) -> List[str]:
        return ["sudo", "chflags", "-h", "uchg", str(self.folder)]

    def nouchg(self) -> List[str]:
        return ["sudo", "chflags", "-h", "nouchg", str(self.folder)]


class GuardStepTest(_GuardCase):
    def test_it_shows_the_command_and_its_undo(self) -> None:
        step = tmb_guard.guard_step(self.fake, self.folder)
        self.assertEqual(step.shown(), format_argv(self.uchg()))
        self.assertEqual(step.recovery_line(), format_argv(self.nouchg()))

    def test_it_runs_chflags_and_sees_the_flag_set(self) -> None:
        self.fake.emulate_chflags()
        tmb_guard.guard_step(self.fake, self.folder).action()
        self.assertEqual(self.fake.calls, [tuple(self.uchg())])
        self.assertEqual(self.fake.timeouts, [COMMAND_TIMEOUT])
        self.assertTrue(tmb_guard.is_guarded(self.fake.flags_of(self.folder)))

    def test_a_flag_that_did_not_take_fails_its_confirm(self) -> None:
        self.fake.respond(self.uchg())
        with self.assertRaises(ConfirmFailed) as caught:
            tmb_guard.guard_step(self.fake, self.folder).action()
        self.assertIn(f"{self.folder} is not immutable after", str(caught.exception))

    def test_a_refused_chflags_fails_the_step_before_its_confirm(self) -> None:
        self.fake.respond(self.uchg(), returncode=1, stderr=b"denied")
        out = io.StringIO()
        code = run_plan([tmb_guard.guard_step(self.fake, self.folder)], True, out)
        self.assertEqual(code, EXIT_FAIL)
        self.assertIn("(no completed step needs undoing)", out.getvalue())


class UnguardStepTest(_GuardCase):
    def test_it_shows_the_command_and_has_no_undo_before_it_runs(self) -> None:
        step = tmb_guard.unguard_step(self.fake, self.folder)
        self.assertEqual(step.shown(), format_argv(self.nouchg()))
        self.assertIsNone(step.recovery_line())

    def test_clearing_a_guard_is_undone_by_setting_it_again(self) -> None:
        self.fake.set_flags(self.folder, stat.UF_IMMUTABLE)
        self.fake.emulate_chflags()
        step = tmb_guard.unguard_step(self.fake, self.folder)
        step.action()
        self.assertEqual(self.fake.calls, [tuple(self.nouchg())])
        self.assertEqual(self.fake.flags_of(self.folder), 0)
        self.assertEqual(step.recovery_line(), format_argv(self.uchg()))

    def test_an_unguarded_folder_is_left_with_no_undo(self) -> None:
        # A folder set up before the guard existed was never guarded: nouchg is
        # harmless there, and its undo must not add a guard the folder never had.
        self.fake.emulate_chflags()
        step = tmb_guard.unguard_step(self.fake, self.folder)
        step.action()
        self.assertIsNone(step.recovery_line())

    def test_a_guard_still_set_fails_its_confirm(self) -> None:
        self.fake.set_flags(self.folder, stat.UF_IMMUTABLE)
        self.fake.respond(self.nouchg())
        step = tmb_guard.unguard_step(self.fake, self.folder)
        out = io.StringIO()
        self.assertEqual(run_plan([step], True, out), EXIT_FAIL)
        text = out.getvalue()
        self.assertIn(f"{self.folder} is still immutable after", text)
        self.assertIn(f"  {format_argv(self.uchg())}  # step 1's command ran", text)

    def test_a_refused_chflags_fails_the_step(self) -> None:
        self.fake.respond(self.nouchg(), returncode=1, stderr=b"denied")
        out = io.StringIO()
        code = run_plan([tmb_guard.unguard_step(self.fake, self.folder)], True, out)
        self.assertEqual(code, EXIT_FAIL)

    def test_a_dry_run_reads_no_flags(self) -> None:
        out = io.StringIO()
        with mock.patch.object(self.fake, "flags_of") as flags_of:
            code = run_plan(
                [tmb_guard.unguard_step(self.fake, self.folder)], False, out
            )
        self.assertEqual(code, EXIT_OK)
        flags_of.assert_not_called()


class GuardCheckTest(_GuardCase):
    def test_mounted_it_is_ok_and_reads_nothing(self) -> None:
        def unreadable(_path: Path) -> int:
            raise AssertionError("the flag was read through a mount")

        line = tmb_guard.guard_check(
            self.folder, unreadable, mounted=True, fstab=_FSTAB
        )
        self.assertEqual((line.level, line.check), (OK, tmb_guard.GUARD_CHECK))
        self.assertIn("not readable while a volume is mounted", line.detail)

    def test_unmounted_and_guarded_is_ok(self) -> None:
        line = tmb_guard.guard_check(
            self.folder, lambda _path: stat.UF_IMMUTABLE, mounted=False, fstab=_FSTAB
        )
        self.assertEqual(line.level, OK)
        self.assertIn("immutable", line.detail)

    def test_unmounted_and_unguarded_needs_a_look(self) -> None:
        line = tmb_guard.guard_check(
            self.folder, lambda _path: 0, mounted=False, fstab=_FSTAB
        )
        self.assertEqual(line.level, WARN)
        self.assertIn("the empty mount point is not guarded", line.detail)
        # The guard needs the mode, not a bare chflags: through a mount it cannot reach.
        guard = tmb_commands.guard_command(self.folder, _FSTAB)
        self.assertTrue(line.detail.endswith(f"guard it with {guard}"), line.detail)
        self.assertNotIn("chflags", line.detail)

    def test_unreadable_flags_need_a_look(self) -> None:
        def refused(path: Path) -> int:
            raise PermissionError(f"denied: {path}")

        line = tmb_guard.guard_check(self.folder, refused, mounted=False, fstab=_FSTAB)
        self.assertEqual(line.level, WARN)
        self.assertIn(f"could not read the flags of {self.folder}", line.detail)


if __name__ == "__main__":
    unittest.main()
