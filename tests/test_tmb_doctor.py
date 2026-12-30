"""Tests for ``--mode doctor``: read-only preflight checks and actionable hints."""

from __future__ import annotations

import contextlib
import errno
import io
import os
import tempfile
import unittest
from pathlib import Path
from typing import Tuple
from unittest import mock

import time_machine_bypass as cli
import tmb_doctor
from tmb_errors import EXIT_FAIL, EXIT_OK, EXIT_USAGE, ToolError
from tests import fake_host


class _DoctorCase(unittest.TestCase):
    def setUp(self) -> None:
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.tmp = Path(os.path.realpath(holder.name))
        self.folder = self.tmp / "work"
        self.folder.mkdir()
        real_uid = os.lstat(self.folder).st_uid
        if real_uid == 0:
            uid = 501
            for fn_name in ("stat", "lstat"):
                real_fn = getattr(os, fn_name)

                def _wrap(
                    path: object,
                    *args: object,
                    _fn: object = real_fn,
                    **kwargs: object,
                ) -> fake_host.OwnedStat:
                    return fake_host.owned_stat(_fn(path, *args, **kwargs), uid)  # type: ignore[operator]

                patcher = mock.patch.object(tmb_doctor.os, fn_name, _wrap)
                patcher.start()
                self.addCleanup(patcher.stop)
        else:
            uid = real_uid
        self.fake = fake_host.FakeHost(self.tmp, uid=uid)

    def _run(self, *extra: str) -> Tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--mode", "doctor", *extra], host=self.fake)
        return code, out.getvalue(), err.getvalue()


class DoctorPreflightTest(_DoctorCase):
    def test_all_checks_pass_without_path(self) -> None:
        code, out, err = self._run()
        self.assertEqual(code, EXIT_OK, err)
        self.assertIn("ok platform:", out)
        self.assertIn("ok python:", out)
        self.assertIn("ok user:", out)
        self.assertIn("ok diskutil:", out)
        self.assertIn("ok tmutil:", out)
        for name in ("sudo", "ditto", "mdutil"):
            self.assertIn(f"ok {name}:", out)
        self.assertNotIn("hdiutil", out)
        self.assertIn("ok Full Disk Access:", out)
        self.assertNotIn("target path:", out)

    def test_non_macos_platform_fails_with_hint(self) -> None:
        self.fake = fake_host.FakeHost(self.tmp, platform="linux")
        code, out, _err = self._run()
        self.assertEqual(code, EXIT_FAIL)
        self.assertIn("FAIL platform:", out)
        self.assertIn("macOS", out)

    def test_old_python_version_fails_with_hint(self) -> None:
        self.fake.python_version = (3, 8, 12)
        code, out, _err = self._run()
        self.assertEqual(code, EXIT_FAIL)
        self.assertIn("FAIL python:", out)
        self.assertIn("3.9", out)

    def test_root_user_fails_with_hint(self) -> None:
        self.fake = fake_host.FakeHost(self.tmp, uid=0)
        code, out, _err = self._run()
        self.assertEqual(code, EXIT_FAIL)
        self.assertIn("FAIL user:", out)
        self.assertIn("root", out)

    def test_missing_binary_fails_with_hint(self) -> None:
        self.fake.binaries.discard("mdutil")
        code, out, _err = self._run()
        self.assertEqual(code, EXIT_FAIL)
        self.assertIn("FAIL mdutil:", out)
        self.assertIn("/usr/bin/mdutil", out)
        self.assertIn("not found or not executable", out)

    def test_missing_full_disk_access_fails_with_terminal_app_hint(self) -> None:
        self.fake.probe_error = PermissionError(errno.EPERM, "Operation not permitted")
        self.fake.env["TERM_PROGRAM"] = "Apple_Terminal"
        code, out, _err = self._run()
        self.assertEqual(code, EXIT_FAIL)
        self.assertIn("FAIL Full Disk Access:", out)
        self.assertIn("Terminal", out)
        self.assertIn("System Settings", out)

    def test_unknown_full_disk_access_warns_and_exits_zero(self) -> None:
        self.fake.probe_error = FileNotFoundError(errno.ENOENT, "No such file")
        code, out, _err = self._run()
        self.assertEqual(code, EXIT_OK)
        self.assertIn("WARN Full Disk Access:", out)

    def test_target_path_apfs_ready_passes(self) -> None:
        self.fake.respond_info(self.folder, mount_point="/", name="Macintosh HD")
        code, out, err = self._run("--path", str(self.folder))
        self.assertEqual(code, EXIT_OK, err)
        self.assertIn("ok target path:", out)
        self.assertIn("Macintosh HD", out)

    def test_target_path_missing_or_file_or_non_apfs_fails(self) -> None:
        missing = self.tmp / "absent"
        code, out, _err = self._run("--path", str(missing))
        self.assertEqual(code, EXIT_FAIL)
        self.assertIn("FAIL target path:", out)
        self.assertIn("does not exist", out)

        regular = self.tmp / "plain.txt"
        regular.write_bytes(b"hi")
        code2, out2, _err2 = self._run("--path", str(regular))
        self.assertEqual(code2, EXIT_FAIL)
        self.assertIn("FAIL target path:", out2)
        self.assertIn("not a folder", out2)

        self.fake.respond_info(
            self.folder, mount_point="/", filesystem="hfs", container=""
        )
        code3, out3, _err3 = self._run("--path", str(self.folder))
        self.assertEqual(code3, EXIT_FAIL)
        self.assertIn("FAIL target path:", out3)
        self.assertIn("APFS", out3)

    def test_a_folder_setup_would_refuse_is_not_called_ready(self) -> None:
        self.fake = fake_host.FakeHost(self.tmp, uid=self.fake.getuid() + 1)
        self.fake.respond_info(self.folder, mount_point="/")
        code, out, _err = self._run("--path", str(self.folder))
        self.assertEqual(code, EXIT_FAIL)
        self.assertIn("FAIL target path:", out)
        self.assertIn("not owned by you", out)

    def test_target_path_lstat_permission_error_is_reported_not_missing(self) -> None:
        with mock.patch.object(
            tmb_doctor.os, "lstat", side_effect=PermissionError(13, "denied")
        ):
            code, out, _err = self._run("--path", str(self.folder))
        self.assertEqual(code, EXIT_FAIL)
        self.assertIn("FAIL target path:", out)
        self.assertIn("could not inspect", out)
        self.assertNotIn("does not exist", out)

    def test_target_path_mount_check_os_error_is_reported(self) -> None:
        with mock.patch.object(
            tmb_doctor.tmb_fstab,
            "is_mount_point",
            side_effect=PermissionError(13, "stat failed"),
        ):
            code, out, _err = self._run("--path", str(self.folder))
        self.assertEqual(code, EXIT_FAIL)
        self.assertIn("FAIL target path:", out)
        self.assertIn("could not check mount state", out)

    def test_a_folder_already_mounted_warns_and_points_to_status(self) -> None:
        self.fake.mount(self.folder)
        code, out, err = self._run("--path", str(self.folder))
        self.assertEqual(code, EXIT_OK, err)
        self.assertIn("WARN target path:", out)
        self.assertIn("--mode status", out)

    def test_a_failed_volume_read_does_not_advise_moving_the_folder(self) -> None:
        with mock.patch.object(
            tmb_doctor.tmb_macos, "volume_info", side_effect=ToolError("timed out")
        ):
            code, out, _err = self._run("--path", str(self.folder))
        self.assertEqual(code, EXIT_FAIL)
        self.assertIn("timed out", out)
        self.assertNotIn("move the folder", out)

    def test_doctor_refuses_apply(self) -> None:
        code, _out, err = self._run("--apply")
        self.assertEqual(code, EXIT_USAGE)
        self.assertIn("--apply", err)


if __name__ == "__main__":
    unittest.main()
