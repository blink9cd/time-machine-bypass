"""Tests for ``--mode cleanup-aside``: verified removal of setup's aside backup."""

from __future__ import annotations

import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from typing import Tuple
from unittest import mock

import time_machine_bypass as cli
import tmb_aside
import tmb_cleanup_aside
import tmb_fstab
from tmb_errors import EXIT_FAIL, EXIT_OK, EXIT_USAGE, ToolError
from tests import fake_host
from tests.test_tmb_setup_apply import ApplyFixture


class _CleanupAsideCase(unittest.TestCase):
    def setUp(self) -> None:
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.tmp = Path(os.path.realpath(holder.name))
        self.folder = self.tmp / "work"
        self.folder.mkdir()
        self.fstab = self.tmp / "fstab"
        real_uid = os.lstat(self.folder).st_uid
        if real_uid == 0:
            # Windows reports st_uid == 0 for every path, which collides with the root guard.
            self.owner_uid = 501
            real_lstat = os.lstat

            def _lstat_owned(path: object) -> fake_host.OwnedStat:
                return fake_host.owned_stat(real_lstat(path), self.owner_uid)  # type: ignore[arg-type]

            patcher = mock.patch.object(tmb_cleanup_aside.os, "lstat", _lstat_owned)
            patcher.start()
            self.addCleanup(patcher.stop)
        else:
            self.owner_uid = real_uid
        self.fake = fake_host.FakeHost(self.tmp, uid=self.owner_uid)

    def _configure_mounted(self, *, mounted_uuid: str = fake_host.FAKE_UUID_1) -> None:
        self.fake.mount(self.folder)
        self.fake.respond_info(
            self.folder, mount_point=str(self.folder), volume_uuid=mounted_uuid
        )
        line = tmb_fstab.render_line(fake_host.FAKE_UUID_1, self.folder)
        self.fstab.write_bytes((line + "\n").encode("utf-8"))

    def _make_aside(self, stamp: str = "20261016120000") -> Path:
        aside = self.tmp / f"work.bypass-aside-{stamp}"
        aside.mkdir()
        (aside / "old.txt").write_bytes(b"backup")
        # What a finished setup leaves: the same entry on the mounted volume.
        (self.folder / "old.txt").write_bytes(b"backup")
        return aside

    def _run(self, *extra: str) -> Tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(
                [
                    "--mode",
                    "cleanup-aside",
                    "--path",
                    str(self.folder),
                    "--fstab",
                    str(self.fstab),
                    *extra,
                ],
                host=self.fake,
            )
        return code, out.getvalue(), err.getvalue()


class CleanupAsideTest(_CleanupAsideCase):
    def test_dry_run_prints_removal_step_without_deleting(self) -> None:
        self._configure_mounted()
        aside = self._make_aside()
        code, out, err = self._run()
        self.assertEqual(code, EXIT_OK, err)
        self.assertIn(str(aside), out)
        self.assertIn("--apply", out)
        self.assertTrue(aside.is_dir())

    def test_an_aside_left_under_the_tools_former_name_is_removed_too(self) -> None:
        """A setup run before the rename must still be possible to clean up."""
        self._configure_mounted()
        former = self.tmp / "work.snapfree-aside-20261016120001"
        former.mkdir()
        code, _, err = self._run("--apply")
        self.assertEqual(code, EXIT_OK, err)
        self.assertFalse(former.exists())

    def _refused(self, aside: Path, *named: str) -> None:
        """Both runs refuse with every *named* text, and *aside* is still whole."""
        for extra in ([], ["--apply"]):
            code, out, err = self._run(*extra)
            self.assertEqual(code, EXIT_USAGE, out)
            for text in named:
                self.assertIn(text, err)
            self.assertTrue((aside / "old.txt").is_file())

    def test_refuses_an_aside_whose_copy_never_finished(self) -> None:
        """The fstab line is written before the copy, so a mount proves nothing."""
        self._configure_mounted()
        aside = self._make_aside()
        (self.folder / "old.txt").unlink()
        self._refused(aside, "old.txt", "not in the copy", "nothing was removed")

    def test_refuses_an_aside_with_a_half_copied_file(self) -> None:
        self._configure_mounted()
        aside = self._make_aside()
        (self.folder / "old.txt").write_bytes(b"back")
        self._refused(aside, "old.txt")

    def test_refuses_an_aside_whose_file_differs_at_the_same_size(self) -> None:
        self._configure_mounted()
        aside = self._make_aside()
        (self.folder / "old.txt").write_bytes(b"BACKUP")
        self._refused(aside, "old.txt", "different contents")

    def test_a_file_that_cannot_be_compared_is_a_refusal(self) -> None:
        self._configure_mounted()
        aside = self._make_aside()
        with mock.patch.object(
            tmb_cleanup_aside.filecmp, "cmp", side_effect=PermissionError("denied")
        ):
            self._refused(aside, "old.txt", "denied")

    def test_a_parent_that_cannot_be_listed_is_a_refusal(self) -> None:
        self._configure_mounted()
        aside = self._make_aside()
        with mock.patch.object(
            tmb_aside.os, "listdir", side_effect=PermissionError(13, "denied")
        ):
            self._refused(aside, "could not list", "denied")

    def test_new_files_on_the_volume_do_not_stop_the_removal(self) -> None:
        self._configure_mounted()
        aside = self._make_aside()
        for root in (aside, self.folder):
            (root / "sub").mkdir()
        (self.folder / "later.txt").write_bytes(b"made since")
        code, _out, err = self._run("--apply")
        self.assertEqual(code, EXIT_OK, err)
        self.assertFalse(aside.exists())
        self.assertTrue((self.folder / "later.txt").is_file())

    def test_more_than_one_aside_is_refused_and_each_is_named(self) -> None:
        self._configure_mounted()
        aside = self._make_aside()
        second = self._make_aside("20261016120001")
        self._refused(aside, str(aside), str(second))
        self.assertTrue(second.is_dir())

    def test_a_volume_mounted_inside_the_aside_is_refused(self) -> None:
        self._configure_mounted()
        aside = self._make_aside()
        for root in (aside, self.folder):
            (root / "inner").mkdir()
        self.fake.mount(aside / "inner")
        self._refused(aside, str(aside / "inner"), "mount point")

    def test_an_aside_swapped_after_the_check_is_not_removed(self) -> None:
        self._configure_mounted()
        aside = self._make_aside()
        real = tmb_cleanup_aside.run_plan

        def swap_then_run(*args: object) -> int:
            aside.rename(self.tmp / "moved")
            aside.mkdir()
            return real(*args)  # type: ignore[arg-type]

        with mock.patch.object(tmb_cleanup_aside, "run_plan", swap_then_run):
            code, out, _err = self._run("--apply")
        self.assertEqual(code, EXIT_FAIL)
        self.assertIn("changed since it was checked", out)
        self.assertTrue(aside.is_dir())

    def test_a_volume_unmounted_after_the_check_stops_the_removal(self) -> None:
        self._configure_mounted()
        aside = self._make_aside()
        real = tmb_cleanup_aside.run_plan

        def unmount_then_run(*args: object) -> int:
            self.fake.unmount(self.folder)
            return real(*args)  # type: ignore[arg-type]

        with mock.patch.object(tmb_cleanup_aside, "run_plan", unmount_then_run):
            code, out, _err = self._run("--apply")
        self.assertEqual(code, EXIT_FAIL)
        self.assertIn("nothing is mounted", out)
        self.assertTrue(aside.is_dir())

    def test_a_mount_inside_aside_after_the_check_stops_the_removal(self) -> None:
        self._configure_mounted()
        aside = self._make_aside()
        for root in (aside, self.folder):
            (root / "inner").mkdir()
        real = tmb_cleanup_aside.run_plan

        def mount_inside_then_run(*args: object) -> int:
            self.fake.mount(aside / "inner")
            return real(*args)  # type: ignore[arg-type]

        with mock.patch.object(tmb_cleanup_aside, "run_plan", mount_inside_then_run):
            code, out, _err = self._run("--apply")
        self.assertEqual(code, EXIT_FAIL)
        self.assertIn("mount point", out)
        self.assertTrue((aside / "old.txt").is_file())

    def test_a_new_file_inside_aside_after_the_check_stops_the_removal(self) -> None:
        self._configure_mounted()
        aside = self._make_aside()
        real = tmb_cleanup_aside.run_plan

        def add_file_then_run(*args: object) -> int:
            (aside / "uncopied.txt").write_bytes(b"new")
            return real(*args)  # type: ignore[arg-type]

        with mock.patch.object(tmb_cleanup_aside, "run_plan", add_file_then_run):
            code, out, _err = self._run("--apply")
        self.assertEqual(code, EXIT_FAIL)
        self.assertIn("changed since it was checked", out)
        self.assertIn("uncopied.txt", out)
        self.assertTrue((aside / "uncopied.txt").is_file())

    def test_an_fstab_that_is_not_utf8_is_a_refusal(self) -> None:
        self._configure_mounted()
        aside = self._make_aside()
        self.fstab.write_bytes(b"\xff\xfe")
        self._refused(aside, "could not read")

    def test_apply_removes_only_matching_aside_and_leaves_unrelated_siblings(
        self,
    ) -> None:
        self._configure_mounted()
        aside = self._make_aside()
        other = self.tmp / "other.bypass-aside-20261016120000"
        other.mkdir()
        bad_stamp = self.tmp / "work.bypass-aside-bad"
        bad_stamp.mkdir()

        code, out, err = self._run("--apply")
        self.assertEqual(code, EXIT_OK, err)
        self.assertFalse(aside.exists())
        self.assertTrue(other.is_dir())
        self.assertTrue(bad_stamp.is_dir())
        self.assertIn(str(aside), out)

    def test_refuses_when_path_is_not_mounted(self) -> None:
        self._make_aside()
        line = tmb_fstab.render_line(fake_host.FAKE_UUID_1, self.folder)
        self.fstab.write_bytes((line + "\n").encode("utf-8"))
        code, _out, err = self._run("--apply")
        self.assertEqual(code, EXIT_USAGE)
        self.assertIn("mounted", err)

    def test_refuses_when_mounted_volume_uuid_does_not_match_fstab(self) -> None:
        self._configure_mounted(mounted_uuid=fake_host.FAKE_UUID_2)
        aside = self._make_aside()
        code, _out, err = self._run("--apply")
        self.assertEqual(code, EXIT_USAGE)
        self.assertIn(fake_host.FAKE_UUID_2, err)
        self.assertTrue(aside.is_dir())

    def test_refuses_when_fstab_missing_or_has_no_line(self) -> None:
        self.fake.mount(self.folder)
        self._make_aside()
        code, _out, err = self._run()
        self.assertEqual(code, EXIT_USAGE)
        self.assertIn("fstab", err)

        self.fstab.write_bytes(b"# empty\n")
        code2, _out2, err2 = self._run()
        self.assertEqual(code2, EXIT_USAGE)
        self.assertIn("fstab", err2)

    def test_refuses_when_no_aside_folder_exists(self) -> None:
        self._configure_mounted()
        code, _out, err = self._run()
        self.assertEqual(code, EXIT_USAGE)
        self.assertIn("aside", err)

    def test_refuses_symlink_file_mount_point_or_wrong_owner(self) -> None:
        self._configure_mounted()
        # Symlink aside
        bad_link = self.tmp / "work.bypass-aside-20261016120000"
        bad_link.symlink_to(self.folder)
        code, _out, err = self._run()
        self.assertEqual(code, EXIT_USAGE)
        self.assertIn("not a folder", err)
        bad_link.unlink()

        # Regular file aside
        bad_file = self.tmp / "work.bypass-aside-20261016120000"
        bad_file.write_bytes(b"not a dir")
        code_f, _out_f, err_f = self._run()
        self.assertEqual(code_f, EXIT_USAGE)
        self.assertIn("not a folder", err_f)
        bad_file.unlink()

        # Mount-point aside
        aside = self._make_aside()
        self.fake.mount(aside)
        code_m, _out_m, err_m = self._run("--apply")
        self.assertEqual(code_m, EXIT_USAGE)
        self.assertIn("mount point", err_m)
        self.assertTrue(aside.is_dir())
        self.fake.unmount(aside)

        # Wrong owner
        self.fake = fake_host.FakeHost(self.tmp, uid=self.owner_uid + 1)
        self._configure_mounted()
        code_o, _out_o, err_o = self._run()
        self.assertEqual(code_o, EXIT_USAGE)
        self.assertIn("not owned", err_o)
        self.assertTrue(aside.is_dir())

    def test_mount_point_aside_is_refused_before_walking_manifest(self) -> None:
        self._configure_mounted()
        aside = self._make_aside()
        self.fake.mount(aside)
        with mock.patch.object(tmb_cleanup_aside, "tree_manifest") as walked:
            code, _out, err = self._run("--apply")
        self.assertEqual(code, EXIT_USAGE)
        self.assertIn("mount point", err)
        walked.assert_not_called()

    def test_symlink_directory_inside_aside_is_not_treated_as_mount(self) -> None:
        self._configure_mounted()
        aside = self._make_aside()
        target = self.tmp / "external"
        target.mkdir()
        (aside / "linkdir").symlink_to(target, target_is_directory=True)
        (self.folder / "linkdir").symlink_to(target, target_is_directory=True)
        code, _out, err = self._run("--apply")
        self.assertEqual(code, EXIT_OK, err)
        self.assertFalse(aside.exists())

    def test_in_place_same_size_edit_after_check_stops_removal(self) -> None:
        self._configure_mounted()
        aside = self._make_aside()
        real = tmb_cleanup_aside.run_plan

        def edit_in_place(*args: object) -> int:
            (aside / "old.txt").write_bytes(b"BACKUP")
            return real(*args)  # type: ignore[arg-type]

        with mock.patch.object(tmb_cleanup_aside, "run_plan", edit_in_place):
            code, out, _err = self._run("--apply")
        self.assertEqual(code, EXIT_FAIL)
        self.assertIn(f"{aside} and the volume at {self.folder} no longer match", out)
        self.assertIn("different contents", out)
        self.assertEqual((aside / "old.txt").read_bytes(), b"BACKUP")

    def test_cached_same_size_and_mtime_edit_after_check_stops_removal(self) -> None:
        """Clearing filecmp's cache catches an edit that kept both size and mtime."""
        self._configure_mounted()
        aside = self._make_aside()
        target = aside / "old.txt"
        original_stat = target.stat()
        real = tmb_cleanup_aside.run_plan

        def edit_preserving_mtime(*args: object) -> int:
            target.write_bytes(b"BACKUP")
            os.utime(target, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
            return real(*args)  # type: ignore[arg-type]

        with mock.patch.object(tmb_cleanup_aside, "run_plan", edit_preserving_mtime):
            code, out, _err = self._run("--apply")
        self.assertEqual(code, EXIT_FAIL)
        self.assertIn(f"{aside} and the volume at {self.folder} no longer match", out)
        self.assertIn("different contents", out)
        self.assertEqual(target.read_bytes(), b"BACKUP")

    def test_volume_symlink_changed_after_check_stops_removal(self) -> None:
        """Re-verification checks the volume's manifest, not only regular-file bytes."""
        self._configure_mounted()
        aside = self._make_aside()
        (aside / "link").symlink_to("target-a")
        (self.folder / "link").symlink_to("target-a")
        real = tmb_cleanup_aside.run_plan

        def retarget_on_volume(*args: object) -> int:
            (self.folder / "link").unlink()
            (self.folder / "link").symlink_to("target-b")
            return real(*args)  # type: ignore[arg-type]

        with mock.patch.object(tmb_cleanup_aside, "run_plan", retarget_on_volume):
            code, out, _err = self._run("--apply")
        self.assertEqual(code, EXIT_FAIL)
        self.assertIn(f"the volume at {self.folder} changed since it was checked", out)
        self.assertIn("link", out)
        self.assertTrue((aside / "link").is_symlink())


class UnfinishedSetupTest(ApplyFixture):
    """The state a real setup leaves when its copy step fails."""

    def test_the_only_copy_survives_a_setup_whose_copy_failed(self) -> None:
        self.script_apply()
        self.fail_next("ditto")
        code, _out = self.run_setup(self.options(apply=True))
        self.assertEqual(code, EXIT_FAIL)
        self.fake.respond_info(
            self.folder, mount_point=str(self.folder), volume_uuid=fake_host.FAKE_UUID_2
        )
        with self.assertRaisesRegex(ToolError, "not all on the volume"):
            tmb_cleanup_aside.run_cleanup_aside(
                self.options(mode="cleanup-aside", apply=True), self.fake, io.StringIO()
            )
        self.assertEqual((self.aside / "a.txt").read_bytes(), b"hello")


if __name__ == "__main__":
    unittest.main()
