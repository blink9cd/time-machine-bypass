# Changelog

Notable changes to this project, newest first.

## 0.3.3 - 2026-12-29

### Fixed

- Preserved raw line endings in `RealHost.read_text` and `FakeHost.read_text`, aligned fstab
  field and marker parsing with BSD `fstab(5)` ASCII delimiters, guarded `same_path` against
  relative paths, and refused pre-existing symlinks at the target fstab path in `replace_fstab`.
- Routed all human-facing stdout writes through `stdio_utf8.print_escaped` and escaped unsafe
  terminal control sequences and bidi overrides in diagnostics, status checks, and recovery
  comments via `stdio_utf8.spell_unsafe`.
- Handled `ProcessLookupError` in `tmb_host._stop`, checked pinned canonical paths in
  `--mode doctor`, guarded `lstat` and `is_mount_point` errors in `doctor --path`, rejected
  empty `--path`, and aligned `PROG` with `argv[0]`.
- Checked for mount points before walking in `cleanup-aside` and re-verified file contents
  before `rmtree`; added `VOLUME_PRIVATE` and pre-rename `aside` existence checks in `setup`;
  checked `is_mount_point` after mount and padded `chmod` mode to four octal digits in `resize`;
  checked `hidden` path availability in `teardown.validate`; joined `fstab_step` dry-run
  commands with `&&`; removed contradictory/duplicate busy-unmount hints; fixed singular/plural
  step and entry counts; and removed unused entries from `MACOS_SYSTEM_TOOLS`.
- Rewrote `stdio_utf8/tests/test_escaping.py` to stay compatible with Python 3.9 syntax.

### Documentation

- Updated `docs/time-machine-bypass.webp` to show `python3` and all nine `status` checks.
- Fixed inaccuracies and typos in `README.md`, `stdio_utf8/stdio_utf8.md`, and `tmb_macos.py`,
  and added `pyproject.toml`, `CHANGELOG.md`, `LICENSE`, and `NOTICE` to the layout table.

## 0.3.2 - 2026-12-26

### Fixed

- `tmb_fstab_steps.fstab_step` now wraps its post-rewrite `read_fstab` and verification check
  in `confirmed(...)`, so a read-back failure raises `ConfirmFailed` and prints the fstab
  restore command, matching `tmb_setup` and `tmb_teardown`.

### Documentation

- Updated `samples/README.md` to explain canonical absolute path pinning in `RealHost.run`
  and point to `FakeHost` unit verification instead of a `PATH` shim snippet.
- Clarified the `0.3.1` changelog entry and `tmb_setup.validate` docstring.

## 0.3.1 - 2026-12-26

### Fixed

- Hardened cleanup-aside handling, `/etc/fstab` reads, `mkdir` recovery, and pinned system
  tool resolution, with `MACOS_SYSTEM_TOOLS` exposed as an immutable `MappingProxyType`.
- Improved test-suite Windows portability.

## 0.3.0 - 2026-12-23

### Added

- `--mode doctor`, a read-only check that this Mac is ready: macOS, Python 3.9 or later, a
  user other than root, the main system tools it runs, Full Disk Access, and, with `--path`,
  a folder of yours on an APFS volume.
- `--mode cleanup-aside`, which removes the original folder that `setup` set aside, but only
  after comparing it with the mounted volume and finding every entry there, byte for byte.
  A dry run without `--apply`.

### Changed

- The project is now **Time Machine Bypass**; it was `apfs-tm-snapfree`. The command is
  `time_machine_bypass.py`, the modules in `src/` start with `tmb_`, and GitHub forwards the
  repository's old address.
- New runs write the new name: a volume made without `--name` is `bypass-` and the folder's
  name, folders set aside are `<name>.bypass-aside-<stamp>`, and the fstab backup is
  `/etc/fstab.time_machine_bypass.bak`.
- Nothing set up before the rename needs changing. Its volume and fstab line work as they
  are, `--mode cleanup-aside` also removes a `<name>.snapfree-aside-<stamp>` folder, and
  `--mode resize --finish` also reads the marker an earlier release wrote. An fstab backup
  with the former name stays where it is.
- `setup` refuses to start while a folder an earlier setup set aside is still beside the
  one it was given, since that may be the only copy of the data.

## 0.2.1 - 2026-12-17

### Documentation

- Added a screenshot (in `docs/`) and a quick-start section to `README.md`.

## 0.2.0 - 2026-12-06

### Added

- `setup` now makes the empty folder the volume mounts over immutable
  (`sudo chflags -h uchg`) before the volume first mounts over it, so a write while the
  volume is not mounted fails loudly instead of landing on the parent volume and inside
  its snapshots. `--no-guard` leaves this step out. `teardown` clears the guard before
  removing or moving the uncovered folder, and `status` gains a ninth check
  (`mount point guard`) that reads the flag whenever nothing is mounted at the folder.
- `--mode guard` gives a volume set up without the guard (before this release, or with
  `--no-guard`) the same immutable mount point. A mounted volume is unmounted, guarded
  if empty, and mounted again `nobrowse`; an unmounted folder is guarded where it is.
  Any folder holding entries written while unmounted is refused so the next mount never
  hides them.

### Fixed

- Hardened fstab handling and privileged commands: `replace_fstab` refuses pre-existing
  symlinks at its backup or staging paths and backs up through `sudo install` with `--`;
  `sudo mv`, `sudo cp`, and `sudo rm` pass `--` before paths; relative `--fstab`
  arguments are resolved to absolute paths; fstab line splitting and field escaping
  handle carriage returns, control characters, non-ASCII whitespace, and `\000` safely;
  `chflags` passes `-h` so it never follows symlinks; `--mode guard` refuses symlinks
  and re-checks emptiness before remounting; empty volume names or names starting with
  `-` or containing `/` or control characters are refused; and `lsof +D` hints
  shell-quote paths.
- Made the test suites pass on Linux and Windows as well as macOS, using POSIX-style
  paths in fstab lines and markers and platform-scoped coverage pragmas on POSIX-only
  UID and GID reads.

### Documentation

- Documented the mount-point guard, `--no-guard`, and `--mode guard` in `README.md`, and
  added guard checks and a `--mode guard` dry-run sample to `samples/README.md`.

## 0.1.4 - 2026-11-17

### Changed

- The bundled `stdio_utf8` tests write the invisible format-control characters they
  check as escapes, so no test file holds a character a reader cannot see. Comments and
  docstrings gain serial commas. No tool behavior changed.

## 0.1.3 - 2026-11-11

### Fixed

- When a teardown fails at any of its steps 2 to 6, the recovery it prints no longer
  offers `sudo tmutil addexclusion -v <folder>` as that step's undo. The command did
  nothing: until the folder's fstab line is removed, diskutil mounts the volume
  `nobrowse` even when asked for no options, and the command adds nothing there. A
  comment now explains that the step needs no undo, because Time Machine skips a
  `nobrowse` volume either way. The README no longer suggests a manual remount, which did
  not work for the same reason.
- A folder whose name holds unusual characters can no longer turn part of a printed
  recovery block into a command. A newline in the name could break a recovery comment
  into a second line, which pasting the block into a shell would have run. Control
  characters in those lines now print escaped, as `\x0a` for a newline, and the two
  recovery lines that are notes rather than commands (one when a recovery cannot be
  worked out, and `resize --finish`'s hand-edit line) are now `#` comments too.

## 0.1.2 - 2026-11-10

### Changed

- The license is now two files. `LICENSE` holds the GNU AGPL v3 text exactly as the Free
  Software Foundation publishes it, so GitHub and other tools recognize it. `NOTICE` holds
  the copyright line and the "or any later version" grant. The terms are unchanged:
  AGPL-3.0-or-later.

## 0.1.1 - 2026-11-02

### Fixed

- `--help` no longer prints `(default: False)` after `--finish` and `--apply`. Both are off
  unless given, and `--help` now shows them as it shows the other options with no default.

### Changed

- The bundled `stdio_utf8` library gains `spell_unsafe`, which prints each character a
  terminal would act on (control characters, direction marks) as a visible escape, with
  its own suite. The tool itself does not call it.

### Documentation

- The README no longer calls teardown's `removeexclusion -v` on a `nobrowse` mount unproven.
  A live run on macOS 27 showed it removing the volume from Time Machine's list of excluded
  volumes.
- The trial on a throwaway folder now also runs a resize (its dry run first) and `--finish`,
  with what `status` reports between them and a check that the data came across before the
  old volume is deleted.
- *Recovery is printed, never run* now says that teardown's printed
  `sudo tmutil addexclusion -v P` adds nothing while the volume is mounted `nobrowse`, and
  gives the commands that remount it visible first.
- *Running the tests* gives the library's suite its own command,
  `python3 stdio_utf8/test_stdio_utf8.py`. `python3 -m unittest discover` never ran it,
  because `stdio_utf8/` is not a Python package.
- Comments, docstrings, and the library's guide are reworded throughout for a reader new to
  the project. Dashes used as punctuation and all-caps emphasis are gone, and the code
  comments state the reason for a new volume's visible first mount rather than citing a
  decision recorded elsewhere.
- `pyproject.toml` keeps only the tables that `pip`, ruff, mypy, and coverage.py read.

## 0.1.0 - 2026-10-21

- Initial release.
