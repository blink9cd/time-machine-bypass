"""Tests for the parsed-options record."""

import unittest
from pathlib import Path

import sf_options
from sf_errors import ToolError


def _options(name: "str | None") -> sf_options.Options:
    return sf_options.Options(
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
        self.assertEqual(_options(None).volume_name, "snapfree-work")

    def test_an_explicit_name_wins(self) -> None:
        self.assertEqual(_options("mine").volume_name, "mine")

    def test_validate_volume_name_rejects_unsafe_names(self) -> None:
        self.assertIsNone(sf_options.validate_volume_name("snapfree-work"))
        sf_options.require_volume_name("snapfree-work")
        for bad in ("", "-nomount", "a/b", "bad\nname", "bad\x7fname"):
            with self.subTest(bad=bad):
                self.assertIsNotNone(sf_options.validate_volume_name(bad))
                with self.assertRaises(ToolError):
                    sf_options.require_volume_name(bad)


class ConstantsTest(unittest.TestCase):
    def test_modes_and_default_percent(self) -> None:
        self.assertEqual(
            sf_options.MODE_NAMES, ("setup", "status", "resize", "teardown", "guard")
        )
        self.assertEqual(sf_options.DEFAULT_WARN_PERCENT, 90)


if __name__ == "__main__":
    unittest.main()
