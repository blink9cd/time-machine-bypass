"""Tests for the parsed-options record."""

import unittest
from pathlib import Path

import tmb_options
from tmb_errors import ToolError


def _options(name: "str | None") -> tmb_options.Options:
    return tmb_options.Options(
        mode="setup",
        path=Path("/fake/work"),
        quota=None,
        name=name,
        fstab=Path("/fake/fstab"),
        warn_percent=90,
        finish=False,
        apply=False,
    )


class VolumeNameTest(unittest.TestCase):
    def test_defaults_to_the_folder_name_with_the_prefix(self) -> None:
        self.assertEqual(_options(None).volume_name, "bypass-work")

    def test_an_explicit_name_wins(self) -> None:
        self.assertEqual(_options("mine").volume_name, "mine")

    def test_validate_volume_name_rejects_unsafe_names(self) -> None:
        self.assertIsNone(tmb_options.validate_volume_name("bypass-work"))
        tmb_options.require_volume_name("bypass-work")
        for bad in ("", "-nomount", "a/b", "bad\nname", "bad\x7fname"):
            with self.subTest(bad=bad):
                self.assertIsNotNone(tmb_options.validate_volume_name(bad))
                with self.assertRaises(ToolError):
                    tmb_options.require_volume_name(bad)


class ConstantsTest(unittest.TestCase):
    def test_modes_and_default_percent(self) -> None:
        self.assertEqual(
            tmb_options.MODE_NAMES,
            (
                "setup",
                "status",
                "resize",
                "teardown",
                "guard",
                "doctor",
                "cleanup-aside",
            ),
        )
        self.assertEqual(tmb_options.DEFAULT_WARN_PERCENT, 90)


if __name__ == "__main__":
    unittest.main()
