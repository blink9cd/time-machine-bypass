"""Tests for ``--mode guard``: its validation, its dry run, and its applied steps.

The folder and its fstab are real files in the test's own temporary directory; every
diskutil and chflags command is answered by the scripted host, which also stands in
for the volume's mount and for the folder's flags, so no test unmounts anything or
sets a real file flag.
"""

from __future__ import annotations

import io
import os
import shlex
import stat
import tempfile
import unittest
from pathlib import Path

import tmb_commands
import tmb_fstab
import tmb_guard_mode
import tmb_host
import tmb_unmount
from tmb_errors import EXIT_FAIL, EXIT_OK, ToolError
from tmb_options import Options
from tmb_plan import DRY_RUN_FOOTER
from tests import fake_host

VOLUME_UUID = fake_host.FAKE_UUID_1
OTHER_UUID = fake_host.FAKE_UUID_2
VOLUME_DEVICE = "disk9s7"
_DISSENT = b"Volume work on disk9s7 failed to unmount: dissented by PID 4242 (mds)\n"
_NOTHING_TO_UNDO = "(no completed step needs undoing)"


def recovery_lines(text: str) -> list[str]:
    """The recovery block's lines in run output *text*, stripped, header and footer cut."""
    block = text.split("\nRecovery", 1)[1].split("\n", 1)[1]
    body = block.split("Nothing was undone automatically", 1)[0]
    return [line.strip() for line in body.splitlines()]


class _GuardModeCase(unittest.TestCase):
    """A configured folder with its volume mounted, and a scripted host."""

    def setUp(self) -> None:
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.tmp = Path(os.path.realpath(holder.name))
        self.folder = self.tmp / "work"
        self.folder.mkdir()
        self.fstab = self.tmp / "fstab"
        self.write_fstab(tmb_fstab.render_line(VOLUME_UUID, self.folder) + "\n")
        self.fake = fake_host.FakeHost(self.tmp)
        self.fake.mount(self.folder)
        self.fake.respond_info(
            self.folder,
            mount_point=str(self.folder),
            volume_uuid=VOLUME_UUID,
            device=VOLUME_DEVICE,
        )
        self.out = io.StringIO()

    def write_fstab(self, text: str) -> None:
        self.fstab.write_bytes(text.encode("utf-8"))

    def opts(self, *, apply: bool = False) -> Options:
        return Options(
            mode="guard",
            path=self.folder,
            quota=None,
            name=None,
            fstab=self.fstab,
            warn_percent=90,
            finish=False,
            apply=apply,
        )

    def guard_run(self, *, apply: bool = False) -> int:
        return tmb_guard_mode.run_guard(self.opts(apply=apply), self.fake, self.out)

    # -- the commands, as the steps run them ------------------------------------------

    def unmount(self) -> tuple[str, ...]:
        return ("sudo", "diskutil", "unmount", str(self.folder))

    def uchg(self) -> tuple[str, ...]:
        return ("sudo", "chflags", "-h", "uchg", str(self.folder))

    def nouchg(self) -> tuple[str, ...]:
        return ("sudo", "chflags", "-h", "nouchg", str(self.folder))

    def mount(self) -> tuple[str, ...]:
        # Every item is a string here: the UUID is given, not a slot to fill.
        return tuple(
            str(item) for item in tmb_unmount.mount_argv(self.folder, VOLUME_UUID)
        )

    def script_apply(self) -> None:
        """Replies under which every step of an applied guard succeeds."""
        self.fake.respond(
            list(self.unmount()), effect=self.fake.unmount_effect(self.folder)
        )
        self.fake.emulate_chflags()
        self.fake.respond(
            list(self.mount()), effect=self.fake.mount_effect(self.folder)
        )

    def leave_unmounted(self) -> None:
        """Nothing mounted at the folder: it is on its parent's device again."""
        self.fake.unmount(self.folder)

    def guarded(self) -> bool:
        return bool(self.fake.flags_of(self.folder) & stat.UF_IMMUTABLE)

    def mounted(self) -> bool:
        return tmb_fstab.is_mount_point(self.folder, self.fake.device_of)


class ValidateTest(_GuardModeCase):
    def assert_refused(self, fragment: str) -> None:
        with self.assertRaises(ToolError) as caught:
            self.guard_run(apply=True)
        self.assertIn(fragment, str(caught.exception))
        self.assertNotIn(self.unmount(), self.fake.calls)
        self.assertNotIn(self.uchg(), self.fake.calls)

    def test_a_folder_the_fstab_does_not_name_is_not_configured(self) -> None:
        self.write_fstab("# no lines\n")
        self.assert_refused(
            f"not configured: no {self.fstab} line mounts a volume at {self.folder}"
        )
        self.assertEqual(self.fake.calls, [])

    def test_a_missing_folder_is_refused(self) -> None:
        self.leave_unmounted()
        self.folder.rmdir()
        self.assert_refused(f"{self.folder} is not a folder")

    def test_a_different_volume_mounted_there_is_refused(self) -> None:
        self.write_fstab(tmb_fstab.render_line(OTHER_UUID, self.folder) + "\n")
        self.assert_refused(
            f"the volume mounted at {self.folder} is {VOLUME_UUID}, but the fstab "
            f"names {OTHER_UUID}"
        )

    def test_a_uuid_in_another_case_is_the_same_volume(self) -> None:
        self.write_fstab(tmb_fstab.render_line(VOLUME_UUID.upper(), self.folder) + "\n")
        self.assertEqual(self.guard_run(), EXIT_OK)

    def test_a_retired_volume_pending_is_refused(self) -> None:
        line = tmb_fstab.render_line(VOLUME_UUID, self.folder)
        marker = tmb_fstab.render_marker(OTHER_UUID, self.folder)
        self.write_fstab(f"{line}\n{marker}\n")
        finish = tmb_commands.finish_command(self.folder, self.fstab)
        self.assert_refused(f"run {finish} first")

    def test_an_unmounted_folder_holding_entries_is_refused(self) -> None:
        self.leave_unmounted()
        (self.folder / "stray.txt").write_bytes(b"stray")
        self.assert_refused(
            f"{self.folder} holds stray.txt, written while the volume was not "
            "mounted: the guard would freeze it and the mount would hide it"
        )


class AlreadyGuardedTest(_GuardModeCase):
    def test_an_unmounted_guarded_folder_needs_nothing(self) -> None:
        self.leave_unmounted()
        self.fake.set_flags(self.folder, stat.UF_IMMUTABLE)
        self.assertEqual(self.guard_run(apply=True), EXIT_OK)
        self.assertEqual(self.fake.calls, [])
        text = self.out.getvalue()
        self.assertEqual(text, f"{self.folder} is already immutable: nothing to do.\n")

    def test_a_guarded_folder_holding_entries_is_refused(self) -> None:
        # The guard is in place, but the entries under it predate it, and the next
        # mount would hide them: they are moved out first, the guard cleared for that.
        self.leave_unmounted()
        (self.folder / "old.txt").write_bytes(b"old")
        self.fake.set_flags(self.folder, stat.UF_IMMUTABLE)
        with self.assertRaises(ToolError) as caught:
            self.guard_run()
        message = str(caught.exception)
        self.assertIn(f"{self.folder} holds old.txt", message)
        self.assertIn(
            f"clear the guard with {tmb_host.format_argv(self.nouchg())}, then move it out of "
            f"{self.folder}, then run guard again",
            message,
        )
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(self.out.getvalue(), "")


class DryRunTest(_GuardModeCase):
    def test_a_mounted_volume_plans_unmount_guard_and_mount(self) -> None:
        self.assertEqual(self.guard_run(), EXIT_OK)
        self.assertEqual(self.fake.calls, self.fake.volume_reads(self.folder))
        lines = self.out.getvalue().splitlines()
        self.assertEqual(
            lines[0],
            f"Guard: unmount volume {VOLUME_UUID} from {self.folder}, make the empty "
            "folder under it immutable (chflags uchg), and mount the volume again, "
            "nobrowse.",
        )
        self.assertTrue(
            lines[1].startswith(f"Quit anything that writes to {self.folder}")
        )
        self.assertEqual(
            lines[2:],
            [
                f"  1. {tmb_host.format_argv(self.unmount())}",
                f"  2. {tmb_host.format_argv(self.uchg())} (unless it is already immutable)",
                f"  3. {tmb_host.format_argv(self.mount())}",
                DRY_RUN_FOOTER,
            ],
        )

    def test_a_mounted_volume_holding_data_is_not_refused(self) -> None:
        # The entries are the volume's, seen through the mount, not the folder's.
        (self.folder / "data.txt").write_bytes(b"data")
        self.assertEqual(self.guard_run(), EXIT_OK)
        lines = self.out.getvalue().splitlines()
        self.assertEqual(
            [line.split(".")[0] for line in lines[2:5]], ["  1", "  2", "  3"]
        )

    def test_an_unmounted_folder_plans_the_guard_alone(self) -> None:
        self.leave_unmounted()
        self.assertEqual(self.guard_run(), EXIT_OK)
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(
            self.out.getvalue().splitlines(),
            [
                f"Guard: nothing is mounted at {self.folder}, so make the folder "
                "immutable (chflags uchg) where it is; the volume is left unmounted.",
                f"  1. {tmb_host.format_argv(self.uchg())} (unless it is already immutable)",
                DRY_RUN_FOOTER,
            ],
        )

    def test_no_full_disk_access_probe_is_made(self) -> None:
        # No step of this mode runs tmutil or reads Time Machine's list.
        self.fake.probe_error = PermissionError(1, "Operation not permitted")
        self.assertEqual(self.guard_run(), EXIT_OK)
        self.assertEqual(self.fake.probes, [])
        self.assertNotIn("Full Disk Access", self.out.getvalue())


class AppliedTest(_GuardModeCase):
    def test_every_step_runs_and_the_volume_is_back_over_a_guarded_folder(self) -> None:
        self.script_apply()
        self.assertEqual(self.guard_run(apply=True), EXIT_OK)
        reads = self.fake.volume_reads(self.folder)
        self.assertEqual(
            self.fake.calls,
            [*reads, self.unmount(), self.uchg(), self.mount(), *reads],
        )
        self.assertTrue(self.guarded())
        self.assertTrue(self.mounted())
        text = self.out.getvalue()
        self.assertIn("Done: all 3 steps completed.", text)
        status = tmb_commands.status_command(self.folder, self.fstab)
        self.assertTrue(text.endswith(f"  {status}\n"), text)
        self.assertIn("immutable now", text)

    def test_an_unmounted_folder_is_guarded_and_left_unmounted(self) -> None:
        self.leave_unmounted()
        self.fake.emulate_chflags()
        self.assertEqual(self.guard_run(apply=True), EXIT_OK)
        self.assertEqual(self.fake.calls, [self.uchg()])
        self.assertTrue(self.guarded())
        self.assertFalse(self.mounted())
        text = self.out.getvalue()
        self.assertIn("Done: all 1 steps completed.", text)
        self.assertIn("its volume is still not mounted", text)
        status = tmb_commands.status_command(self.folder, self.fstab)
        self.assertTrue(text.endswith(f"  {status}\n"), text)

    def test_a_folder_found_guarded_after_the_unmount_is_left_as_it_is(self) -> None:
        self.script_apply()

        def uncover(argv: tuple[str, ...]) -> None:
            self.fake.unmount(self.folder)
            self.fake.set_flags(self.folder, stat.UF_IMMUTABLE)

        self.fake.respond(list(self.unmount()), effect=uncover, once=True)
        self.assertEqual(self.guard_run(apply=True), EXIT_OK)
        self.assertNotIn(self.uchg(), self.fake.calls)
        self.assertIn(self.mount(), self.fake.calls)
        self.assertIn(
            f"     {self.folder} is already immutable: nothing to change",
            self.out.getvalue(),
        )

    def test_a_mounted_volume_holding_data_over_an_empty_folder_is_guarded(
        self,
    ) -> None:
        self.script_apply()
        (self.folder / "data.txt").write_bytes(b"data")

        def uncover(argv: tuple[str, ...]) -> None:
            # The volume's data leaves with it, uncovering the empty folder.
            (self.folder / "data.txt").unlink()
            self.fake.unmount(self.folder)

        self.fake.respond(list(self.unmount()), effect=uncover, once=True)
        self.assertEqual(self.guard_run(apply=True), EXIT_OK)
        steps = [call for call in self.fake.calls if call[0] == "sudo"]
        self.assertEqual(steps, [self.unmount(), self.uchg(), self.mount()])
        self.assertIn("Done: all 3 steps completed.", self.out.getvalue())

    def test_a_busy_volume_is_waited_out(self) -> None:
        self.script_apply()
        self.fake.respond(
            list(self.unmount()), returncode=1, stderr=_DISSENT, once=True
        )
        self.assertEqual(self.guard_run(apply=True), EXIT_OK)
        self.assertEqual(self.fake.sleeps, [tmb_unmount.UNMOUNT_RETRY_WAITS[0]])
        self.assertEqual(self.fake.calls.count(self.unmount()), 2)


class FailureTest(_GuardModeCase):
    def test_a_volume_still_busy_fails_step_1_with_nothing_to_undo(self) -> None:
        self.fake.respond(list(self.unmount()), returncode=1, stderr=_DISSENT)
        self.assertEqual(self.guard_run(apply=True), EXIT_FAIL)
        text = self.out.getvalue()
        quoted = shlex.quote(str(self.folder))
        self.assertIn("FAILED at step 1:", text)
        self.assertIn(f"lsof +D {quoted}", text)
        self.assertIn(
            f"Nothing was changed, so nothing needs undoing: quit what has "
            f"{self.folder} open (lsof +D {quoted} lists what), then run guard "
            "again.",
            text,
        )
        self.assertEqual(recovery_lines(text), [_NOTHING_TO_UNDO])
        self.assertTrue(self.mounted())

    def test_an_unmount_that_did_not_take_prints_no_mount(self) -> None:
        # Still mounted after a clean exit: mounting it again would be wrong.
        self.fake.respond(list(self.unmount()))
        self.assertEqual(self.guard_run(apply=True), EXIT_FAIL)
        text = self.out.getvalue()
        self.assertIn(f"FAILED at step 1: {self.folder} is still mounted", text)
        self.assertEqual(recovery_lines(text), [_NOTHING_TO_UNDO])
        self.assertTrue(self.mounted())

    def test_step_1_recovery_follows_the_mount_state(self) -> None:
        job = tmb_guard_mode.GuardJob(self.folder, self.fstab, VOLUME_UUID, True)
        step = tmb_guard_mode.plan_guard(job, self.fake, self.out)[0]
        self.assertIsNone(step.recovery_line())
        self.leave_unmounted()
        self.assertEqual(step.recovery_line(), tmb_host.format_argv(self.mount()))

    def test_entries_in_the_uncovered_folder_stop_the_run_before_the_guard(
        self,
    ) -> None:
        self.script_apply()

        def uncover(argv: tuple[str, ...]) -> None:
            self.fake.unmount(self.folder)
            (self.folder / "late.txt").write_bytes(b"late")
            (self.folder / "later.txt").write_bytes(b"later")

        self.fake.respond(list(self.unmount()), effect=uncover, once=True)
        self.assertEqual(self.guard_run(apply=True), EXIT_FAIL)
        text = self.out.getvalue()
        self.assertIn(
            f"FAILED at step 2: {self.folder} holds late.txt, later.txt, written "
            "while the volume was not mounted: the guard would freeze them and the "
            f"mount would hide them; move them out of {self.folder}",
            text,
        )
        self.assertNotIn("chflags nouchg", text)
        self.assertNotIn(self.uchg(), self.fake.calls)
        self.assertEqual(recovery_lines(text), [tmb_host.format_argv(self.mount())])

    def test_entries_under_a_guard_say_to_clear_it_first(self) -> None:
        self.script_apply()

        def uncover(argv: tuple[str, ...]) -> None:
            self.fake.unmount(self.folder)
            (self.folder / "late.txt").write_bytes(b"late")
            self.fake.set_flags(self.folder, stat.UF_IMMUTABLE)

        self.fake.respond(list(self.unmount()), effect=uncover, once=True)
        self.assertEqual(self.guard_run(apply=True), EXIT_FAIL)
        text = self.out.getvalue()
        self.assertIn(
            f"clear the guard with {tmb_host.format_argv(self.nouchg())}, then move it",
            text,
        )

    def test_a_flag_that_did_not_take_prints_its_own_undo_first(self) -> None:
        self.script_apply()
        self.fake.respond(list(self.uchg()))
        self.assertEqual(self.guard_run(apply=True), EXIT_FAIL)
        text = self.out.getvalue()
        self.assertIn(f"FAILED at step 2: {self.folder} is not immutable after", text)
        self.assertEqual(
            recovery_lines(text),
            [
                f"{tmb_host.format_argv(self.nouchg())}  # step 2's command ran",
                tmb_host.format_argv(self.mount()),
            ],
        )

    def test_a_failed_mount_keeps_the_guard_and_prints_only_the_mount(self) -> None:
        # The volume is off the folder now, exactly when the guard must stay; a
        # mount over an immutable folder still works.
        self.script_apply()
        self.fake.respond(list(self.mount()), returncode=1, stderr=b"no", once=True)
        self.assertEqual(self.guard_run(apply=True), EXIT_FAIL)
        text = self.out.getvalue()
        self.assertIn("FAILED at step 3:", text)
        self.assertEqual(recovery_lines(text), [tmb_host.format_argv(self.mount())])
        self.assertNotIn("nouchg", text)
        self.assertFalse(self.mounted())
        self.assertTrue(self.guarded())

    def test_a_mount_that_did_not_take_fails_its_confirm(self) -> None:
        self.script_apply()
        self.fake.respond(list(self.mount()), once=True)
        self.assertEqual(self.guard_run(apply=True), EXIT_FAIL)
        text = self.out.getvalue()
        self.assertIn(
            f"FAILED at step 3: {self.folder} is not mounted after diskutil mount", text
        )
        self.assertEqual(
            recovery_lines(text),
            [
                f"{tmb_host.format_argv(self.unmount())}  # step 3's command ran",
                tmb_host.format_argv(self.mount()),
            ],
        )

    def test_another_volume_mounted_fails_the_confirm(self) -> None:
        self.script_apply()

        def mount_other(argv: tuple[str, ...]) -> None:
            # The read after the mount finds another volume at the folder.
            self.fake.mount(self.folder)
            self.fake.respond_info(
                self.folder,
                mount_point=str(self.folder),
                volume_uuid=OTHER_UUID,
                device=VOLUME_DEVICE,
                once=True,
            )

        self.fake.respond(list(self.mount()), effect=mount_other, once=True)
        self.assertEqual(self.guard_run(apply=True), EXIT_FAIL)
        self.assertIn(
            f"FAILED at step 3: {self.folder} is volume {OTHER_UUID}, not {VOLUME_UUID}",
            self.out.getvalue(),
        )

    def test_a_symlink_to_a_folder_is_refused(self) -> None:
        target = self.tmp / "real_dir"
        target.mkdir()
        link = self.tmp / "link_dir"
        link.symlink_to(target)
        self.fstab.write_bytes(
            f"UUID={VOLUME_UUID} {link.as_posix()} apfs rw,nobrowse\n".encode("utf-8")
        )
        opts = Options(
            mode="guard",
            path=link,
            quota=None,
            name=None,
            fstab=self.fstab,
            warn_percent=90,
            finish=False,
            apply=False,
        )
        with self.assertRaises(ToolError) as caught:
            tmb_guard_mode.run_guard(opts, self.fake, self.out)
        self.assertIn("is not a folder", str(caught.exception))

    def test_entries_written_before_remount_refuse_step_3(self) -> None:
        self.script_apply()

        def guard_and_write(argv: tuple[str, ...]) -> None:
            self.fake._chflags(argv)
            (self.folder / "late.txt").write_bytes(b"x")

        self.fake.respond(list(self.uchg()), effect=guard_and_write, once=True)
        self.assertEqual(self.guard_run(apply=True), EXIT_FAIL)
        text = self.out.getvalue()
        self.assertIn("FAILED at step 3:", text)
        self.assertIn("late.txt", text)
        self.assertNotIn(self.mount(), self.fake.calls)


if __name__ == "__main__":  # pragma: no cover - direct run of this suite
    unittest.main()
