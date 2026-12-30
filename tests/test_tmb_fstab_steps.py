"""Tests for the shared fstab rewrite step in ``tmb_fstab_steps``."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import tmb_fstab
import tmb_fstab_steps
from tests import fake_host
from tmb_errors import ToolError
from tmb_host import Host
from tmb_plan import ConfirmFailed


class FstabStepTest(unittest.TestCase):
    """Behavior of ``fstab_step``, especially post-rewrite confirmation failures."""

    def setUp(self) -> None:
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.tmp = Path(os.path.realpath(holder.name))
        self.fstab = self.tmp / "fstab"
        self.fstab.write_bytes(b"old\n")
        self.fake = fake_host.FakeHost(self.tmp)
        self.fake.emulate_file_commands()

    def test_succeeds_when_readback_matches(self) -> None:
        step = tmb_fstab_steps.fstab_step(
            self.fake,
            self.fstab,
            "update line",
            lambda text: text + "new\n",
            lambda text: "new\n" in text,
        )
        step.action()
        self.assertEqual(self.fstab.read_text(encoding="utf-8"), "old\nnew\n")
        self.assertIn(" && ", step.shown())
        self.assertNotIn("; ", step.shown())

    def test_raises_confirm_failed_when_readback_does_not_take(self) -> None:
        step = tmb_fstab_steps.fstab_step(
            self.fake,
            self.fstab,
            "update line",
            lambda text: text + "new\n",
            lambda _text: False,
        )
        with self.assertRaises(ConfirmFailed) as caught:
            step.action()
        self.assertIn("does not show the change", str(caught.exception))

    def test_post_rewrite_read_fstab_error_becomes_confirm_failed(self) -> None:
        real_read = tmb_fstab.read_fstab
        calls = 0

        def fail_on_second_read(host: Host, path: Path) -> str:
            nonlocal calls
            calls += 1
            if calls == 1:
                return real_read(host, path)
            raise ToolError("fstab unreadable after rewrite")

        step = tmb_fstab_steps.fstab_step(
            self.fake,
            self.fstab,
            "update line",
            lambda text: text + "new\n",
            lambda text: "new\n" in text,
        )
        patch = mock.patch.object(
            tmb_fstab_steps, "read_fstab", side_effect=fail_on_second_read
        )
        with patch, self.assertRaises(ConfirmFailed) as caught:
            step.action()
        self.assertIn("fstab unreadable after rewrite", str(caught.exception))

    def test_display_escapes_terminal_and_bidi_characters_in_prose(self) -> None:
        tainted_fstab = Path("/etc/fstab\x1b[31m\u202e")
        step = tmb_fstab_steps.fstab_step(
            self.fake,
            tainted_fstab,
            "update \x1b[32mline\u202e",
            lambda text: text,
            lambda _text: True,
        )
        shown = step.shown()
        prose, _commands = shown.split(": ", 1)
        self.assertNotIn("\x1b", prose)
        self.assertNotIn("\u202e", prose)
        self.assertIn("\\x1b[31m", prose)
        self.assertIn("\\x1b[32m", prose)
        self.assertIn("\\u202e", prose)


if __name__ == "__main__":  # pragma: no cover - direct run of this suite
    unittest.main()
