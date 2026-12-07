"""Offline tests for .LibPkg discovery, .IntLib compilation, and Altium reload."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from functools import partial
import hashlib
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import stat
import struct
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import Mock, patch
import zlib

from altium_monkey.altium_intlib import AltiumIntLib
from altium_monkey.altium_ole import AltiumOleFile, AltiumOleWriter
from altium_monkey.altium_schlib_container import SCHLIB_V5_HEADER

from jlc2ad import altium_reload, intlib as intlib_mod
from jlc2ad.altium_reload import LockingProcess, compile_and_reload_in_altium
from jlc2ad.cli import main
from jlc2ad.intlib import compile_intlib, discover_libpkg, parse_libpkg
from jlc2ad.library import import_parts
from test_fixtures import fixture_part


def _write_libpkg(
    path: Path,
    documents: list[str],
    *,
    output_path: str = "",
    encoding: str = "utf-8",
) -> Path:
    lines = [
        "[Design]",
        "Version=1.0",
        "HierarchyMode=0",
        f"OutputPath={output_path}",
        "",
    ]
    for idx, doc in enumerate(documents, start=1):
        lines.extend(
            [
                f"[Document{idx}]",
                f"DocumentPath={doc}",
                f"DocumentUniqueId=DOC{idx:05d}",
                "",
            ]
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes("\r\n".join(lines).encode(encoding))
    return path


def _parse_params_records(data: bytes) -> list[bytes]:
    pos = 0
    records = []
    while pos < len(data):
        rlen = struct.unpack_from("<I", data, pos)[0]
        pos += 4
        records.append(data[pos : pos + rlen])
        pos += rlen
    return records


def _windows_lock_error(winerror: int = 5) -> PermissionError:
    error = PermissionError(13, "The process cannot access the file")
    error.winerror = winerror
    return error


def _write_minimal_intlib(path: Path, component_count: int) -> bytes:
    """Write a minimal valid OLE .IntLib containing a zlib-compressed LibCrossRef.Txt header."""
    writer = AltiumOleWriter(clsid=b"\x00" * 16)
    writer.add_stream("Version.Txt", b"\x00\x02\x00\x00\x00")
    lcr = struct.pack("<I", component_count)
    writer.add_stream("LibCrossRef.Txt", b"\x02" + zlib.compress(lcr, 6))
    writer.write(path)
    return path.read_bytes()


class AltiumReloadTests(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.pkg = self.root / "连接器 工程.LibPkg"
        self.output = self.root / "Project Outputs for 连接器" / "连接器.IntLib"
        self.output.parent.mkdir()
        self.output.write_bytes(b"before")
        self.exe = self.root / "Altium Designer 26" / "X2.EXE"
        self.run_dirs: list[Path] = []
        self.addCleanup(self._assert_no_run_dirs)

    def _assert_no_run_dirs(self):
        for path in self.run_dirs:
            self.assertFalse(path.exists(), path)

    def _run(self, runner, **kwargs):
        def record_runner(command, work_dir):
            self.run_dirs.append(work_dir)
            runner(command, work_dir)

        return compile_and_reload_in_altium(
            self.pkg, self.output, self.exe, runner=record_runner, **kwargs,
        )

    def test_delphiscript_and_config_paths_and_changed_output(self):
        def runner(command, work_dir):
            self.assertEqual(len(command), 2)
            self.assertEqual(command[0], str(self.exe))
            self.assertTrue(command[1].startswith("-RScriptingSystem:RunScriptFile(FileName="))
            self.assertTrue(command[1].endswith("|ProcName=Jlc2AdCompileAndReload)"))
            script, = work_dir.glob("*.pas")
            pascal = script.read_text(encoding="ascii")
            config = (work_dir / "cfg.txt").read_bytes()
            self.assertTrue(config.startswith(b"\xff\xfe"))
            self.assertEqual(config[2:].decode("utf-16-le").splitlines(), [str(self.pkg), str(self.output)])
            # Verified AD26 API surface & direct focus-independent compile
            self.assertIn("TStringList.Create", pascal)
            self.assertIn("LoadFromFile", pascal)
            self.assertIn("Cfg.Count < 2", pascal)
            self.assertIn("Trim(Cfg.Strings[0])", pascal)
            self.assertIn("Trim(Cfg.Strings[1])", pascal)
            self.assertIn("Jlc2AdIsInstalledLibrary", pascal)
            self.assertIn("IntMan.InstalledLibraryCount", pascal)
            self.assertIn("IntMan.InstalledLibraryPath", pascal)
            self.assertIn("IntMan.AvailableLibraryCount", pascal)
            self.assertIn("IntMan.AvailableLibraryPath", pascal)
            self.assertIn("ERR|intman_unavailable|", pascal)
            self.assertIn("ERR|not_installed_lock|avail=", pascal)
            self.assertIn("For I := 2 To Cfg.Count - 1 Do", pascal)
            self.assertIn("DM_Projects", pascal)
            self.assertIn("DM_FocusedProject", pascal)
            self.assertIn("Free Documents", pascal)
            self.assertIn("If (OrigPath <> '') And (Not FileExists(OrigPath)) Then OrigPath := '';", pascal)
            self.assertIn("Client.CurrentView", pascal)
            self.assertIn("OwnerDocument", pascal)
            self.assertIn("DM_LogicalDocumentCount", pascal)
            self.assertIn("DM_LogicalDocuments", pascal)
            self.assertIn("Client.IsDocumentOpen", pascal)
            self.assertIn("Client.GetDocumentByPath", pascal)
            self.assertIn("Doc.Modified", pascal)
            self.assertIn("ERR|dirty_source_doc|", pascal)
            self.assertIn("Client.CloseDocument", pascal)
            self.assertIn("Client.OpenDocument", pascal)
            self.assertIn("Client.ShowDocument", pascal)
            self.assertIn("TargetPrj.DM_Compile;", pascal)
            # Must NOT use removed/unverified AD26 APIs or focus-fragile compile
            self.assertNotIn("focus_mismatch", pascal)
            self.assertNotIn("WorkspaceManager:Compile", pascal)
            self.assertNotIn("ERR|close_project", pascal)
            self.assertNotIn("OpenDocumentCount", pascal)
            self.assertNotIn("DM_IsOpen", pascal)
            self.assertNotIn("DM_DocumentModified", pascal)
            # Z1 & B1 guards must execute BEFORE WorkspaceManager:OpenObject opens LibPkg or DM_Compile runs.
            first_open_idx = pascal.index("WorkspaceManager:OpenObject")
            self.assertLess(pascal.index("ERR|not_installed_lock|avail="), first_open_idx)
            self.assertLess(pascal.index("For I := 2 To Cfg.Count - 1 Do"), first_open_idx)
            self.assertLess(pascal.index("ERR|dirty_source_doc|"), first_open_idx)
            # Post-open dirty scan still precedes CloseDocument -> DM_Compile.
            self.assertGreater(pascal.rindex("ERR|dirty_source_doc|"), first_open_idx)
            self.assertLess(pascal.rindex("ERR|dirty_source_doc|"), pascal.index("Client.CloseDocument"))
            self.assertLess(pascal.index("Client.CloseDocument"), pascal.index("TargetPrj.DM_Compile;"))
            # B2 FileExists(OrigPath) guard sits before NeedRestorePrj assignment.
            self.assertLess(
                pascal.index("If (OrigPath <> '') And (Not FileExists(OrigPath)) Then OrigPath := '';"),
                pascal.index("NeedRestorePrj :="),
            )
            self.assertRegex(pascal.casefold(), r"not wasopen")
            self.assertLess(pascal.index("WorkspaceManager:CloseObject"), pascal.rindex("WorkspaceManager:OpenObject"))
            self.assertLess(
                pascal.rindex("WorkspaceManager:OpenObject"), pascal.index("IntegratedLibrary:RefreshInstalledLibraries"),
            )
            self.assertIn("GetComponentCount", pascal)
            self.assertIn("|closed=", pascal)
            self.assertIn("|reopened=", pascal)
            self.output.write_bytes(b"compiled by Altium")
            (work_dir / "status.txt").write_bytes(b"OK|wasOpen=0|closed=1|count=1|restored=1|reopened=2\r\n")

        result = self._run(runner, expected_component_count=1)
        self.assertEqual(result.output_size_bytes, len(b"compiled by Altium"))
        self.assertEqual(result.component_count, 1)
        self.assertIs(result.was_open, False)
        self.assertIs(result.closed, True)
        self.assertIs(result.restored, True)
        self.assertEqual(result.reopened_docs, 2)

    def test_full_script_path_when_short_names_are_unavailable(self):
        temp_parent = self.root / "临时 脚本"
        temp_parent.mkdir()

        def runner(command, work_dir):
            script, = work_dir.glob("*.pas")
            self.assertEqual(work_dir.parent, temp_parent)
            self.assertIn(f"FileName={script}|", command[1])
            self.assertTrue(script.read_bytes().isascii())
            self.output.write_bytes(b"new")
            (work_dir / "status.txt").write_bytes(b"OK|wasOpen=1|count=1|restored=1\r\n")

        with (
            patch.object(altium_reload.tempfile, "tempdir", temp_parent),
            patch.object(altium_reload, "_short_path", side_effect=lambda path: path),
        ):
            self._run(runner, expected_component_count=1)

    def test_same_size_and_mtime_use_content_fingerprint(self):
        def runner(_command, work_dir):
            stat = self.output.stat()
            self.output.write_bytes(b"after!")
            os.utime(self.output, ns=(stat.st_atime_ns, stat.st_mtime_ns))
            self.assertEqual(self.output.stat().st_mtime_ns, stat.st_mtime_ns)
            self.assertEqual(self.output.stat().st_size, stat.st_size)
            (work_dir / "status.txt").write_bytes(b"OK|wasOpen=1|count=-1|restored=-1\r\n")

        self.assertEqual(self._run(runner, expected_component_count=1).output_size_bytes, 6)

    def test_unchanged_output_requires_positive_matching_component_count(self):
        for count in (2, 0, 1):
            def runner(_command, work_dir):
                (work_dir / "status.txt").write_text(f"OK|wasOpen=1|count={count}|restored=1\n", encoding="ascii")

            with self.subTest(count=count):
                if count == 2:
                    result = self._run(runner, expected_component_count=2)
                    self.assertEqual(result.component_count, 2)
                else:
                    with self.assertRaises(PermissionError):
                        self._run(runner, expected_component_count=2)

    def test_success_status_requires_existing_output(self):
        def runner(_command, work_dir):
            self.output.unlink()
            (work_dir / "status.txt").write_bytes(b"OK|wasOpen=0|count=2|restored=1\r\n")

        with self.assertRaises(PermissionError):
            self._run(runner, expected_component_count=2)

    def test_output_change_does_not_override_error_status(self):
        def runner(_command, work_dir):
            self.output.write_bytes(b"changed before refresh failed")
            (work_dir / "status.txt").write_bytes(b"ERR|refresh_libraries|Could not refresh installed libraries\r\n")

        with self.assertRaisesRegex(PermissionError, "refresh_libraries"):
            self._run(runner, expected_component_count=1)

    def test_component_count_mismatch_fails_even_when_output_changed(self):
        for reported in (12, 0):
            def runner(_command, work_dir, _rep=reported):
                _write_minimal_intlib(self.output, _rep)
                (work_dir / "status.txt").write_bytes(
                    f"OK|wasOpen=1|closed=-1|count={_rep}|restored=1|reopened=0\r\n".encode("ascii")
                )

            with self.subTest(reported=reported):
                with self.assertRaisesRegex(
                    PermissionError,
                    rf"compiled {reported} component\(s\) instead of the expected 13.*\.SchLib.*Messages panel.*close or reload",
                ):
                    self._run(runner, expected_component_count=13)

        # Ground-truth disk LibCrossRef.Txt matches expected -> succeeds even if IntMan reports 0!
        def runner_intman_zero_disk_ok(_command, work_dir):
            _write_minimal_intlib(self.output, 13)
            (work_dir / "status.txt").write_bytes(b"OK|wasOpen=1|closed=-1|count=0|restored=-1|reopened=0\r\n")

        disk_ok = self._run(runner_intman_zero_disk_ok, expected_component_count=13)
        self.assertEqual(disk_ok.component_count, 13)

        # Ground-truth disk LibCrossRef.Txt is stale -> fails even if IntMan reports -1 or expected!
        def runner_disk_stale(_command, work_dir):
            _write_minimal_intlib(self.output, 12)
            (work_dir / "status.txt").write_bytes(b"OK|wasOpen=1|closed=-1|count=-1|restored=-1|reopened=0\r\n")

        with self.assertRaisesRegex(PermissionError, r"compiled 12 component\(s\) instead of the expected 13"):
            self._run(runner_disk_stale, expected_component_count=13)

        # Empty SchLib (expected == 0) accepts 0 components cleanly (changed or up-to-date no-op).
        _write_minimal_intlib(self.output, 0)
        def runner_empty_noop(_command, work_dir):
            (work_dir / "status.txt").write_bytes(b"OK|wasOpen=1|closed=-1|count=0|restored=-1|reopened=0\r\n")

        empty_res = self._run(runner_empty_noop, expected_component_count=0)
        self.assertEqual(empty_res.component_count, 0)

        # Unknown live count (-1) with non-OLE bytes still accepts a genuinely rewritten output.
        def runner_unknown_count(_command, work_dir):
            self.output.write_bytes(b"rewritten with unknown live count")
            (work_dir / "status.txt").write_bytes(b"OK|wasOpen=0|closed=1|count=-1|restored=1|reopened=0\r\n")

        result = self._run(runner_unknown_count, expected_component_count=13)
        self.assertIsNone(result.component_count)
        self.assertEqual(result.output_size_bytes, len(b"rewritten with unknown live count"))

    def test_unchanged_output_rejects_stale_mtime_but_allows_up_to_date_noop(self):
        # Force a sub-second (NTFS-like) timestamp so exact precision applies.
        base_mtime = 1_700_000_000_123_456_000
        os.utime(self.output, ns=(base_mtime, base_mtime))
        base_mtime = self.output.stat().st_mtime_ns

        def noop_runner(_command, work_dir):
            (work_dir / "status.txt").write_bytes(b"OK|wasOpen=1|closed=-1|count=2|restored=1|reopened=0\r\n")

        # Stale unchanged output (source newer than output) must fail closed on sub-second FS.
        with self.assertRaisesRegex(PermissionError, r"older than its source files.*stale output"):
            self._run(
                noop_runner,
                expected_component_count=2,
                min_output_mtime_ns=base_mtime + 1_000_000_000,
            )

        # Coarse filesystem timestamps (whole-second multiples, e.g. FAT32/exFAT/SMB) tolerate <=2s skew.
        coarse_mtime = 1_700_000_000_000_000_000
        os.utime(self.output, ns=(coarse_mtime, coarse_mtime))
        coarse_ok = self._run(
            noop_runner,
            expected_component_count=2,
            min_output_mtime_ns=coarse_mtime + 2_000_000_000,
        )
        self.assertEqual(coarse_ok.component_count, 2)
        with self.assertRaisesRegex(PermissionError, r"older than its source files.*stale output"):
            self._run(
                noop_runner,
                expected_component_count=2,
                min_output_mtime_ns=coarse_mtime + 3_000_000_000,
            )
        os.utime(self.output, ns=(base_mtime, base_mtime))

        # Up-to-date locked no-op (output >= source mtime) passes cleanly.
        for min_mtime in (base_mtime, base_mtime - 1_000_000_000):
            with self.subTest(min_mtime=min_mtime):
                result = self._run(
                    noop_runner,
                    expected_component_count=2,
                    min_output_mtime_ns=min_mtime,
                )
                self.assertEqual(result.component_count, 2)

        # If Altium actually rewrote the target, stale pre-compile mtime does not block success.
        def rewrite_runner(_command, work_dir):
            self.output.write_bytes(b"freshly compiled bytes")
            (work_dir / "status.txt").write_bytes(b"OK|wasOpen=0|closed=1|count=2|restored=1|reopened=0\r\n")

        rewritten = self._run(
            rewrite_runner,
            expected_component_count=2,
            min_output_mtime_ns=base_mtime + 1_000_000_000,
        )
        self.assertEqual(rewritten.output_size_bytes, len(b"freshly compiled bytes"))

    def test_temp_dir_cleanup_retries_and_never_masks_result_or_timeout(self):
        real_rmtree = shutil.rmtree
        existing_attempts = 0

        def flaky_rmtree(path, *args, **kwargs):
            nonlocal existing_attempts
            if Path(path).exists():
                existing_attempts += 1
                if existing_attempts < 3:
                    raise _windows_lock_error(32)
            return real_rmtree(path, *args, **kwargs)

        def ok_runner(_command, work_dir):
            self.output.write_bytes(b"reloaded despite transient lock")
            (work_dir / "status.txt").write_bytes(b"OK|wasOpen=0|count=1|restored=1\r\n")

        with (
            patch.object(altium_reload.shutil, "rmtree", side_effect=flaky_rmtree),
            patch.object(altium_reload.time, "sleep"),
        ):
            result = self._run(ok_runner, expected_component_count=1)
        self.assertEqual(result.component_count, 1)
        self.assertEqual(existing_attempts, 3)
        self.assertFalse(self.run_dirs[-1].exists())

        # Persistent WinError 32 during cleanup (real open file handle on Windows) must never
        # mask a completed reload or a TimeoutError.
        locked_dirs: list[Path] = []
        open_handles = []

        def hold_lock(work_dir: Path) -> None:
            locked_dirs.append(work_dir)
            open_handles.append((work_dir / "reload.pas").open("rb"))

        try:
            with patch.object(altium_reload.time, "sleep"):
                ok_result = compile_and_reload_in_altium(
                    self.pkg,
                    self.output,
                    self.exe,
                    expected_component_count=1,
                    runner=lambda cmd, work_dir: (hold_lock(work_dir), ok_runner(cmd, work_dir)),
                )
                self.assertEqual(ok_result.component_count, 1)

                with self.assertRaises(TimeoutError):
                    compile_and_reload_in_altium(
                        self.pkg,
                        self.output,
                        self.exe,
                        expected_component_count=1,
                        timeout_seconds=0.02,
                        runner=lambda _cmd, work_dir: hold_lock(work_dir),
                    )
                if os.name == "nt":
                    self.assertTrue(all(d.exists() for d in locked_dirs))
        finally:
            for handle in open_handles:
                handle.close()
            for directory in locked_dirs:
                real_rmtree(directory, ignore_errors=True)

    def test_routed_script_path_fallback_and_fail_fast(self):
        paren_temp = self.root / "Temp (1)"
        paren_temp.mkdir()
        safe_fallback = self.root / "safe_fallback_tmp"

        # 1) When default TEMP contains ')', automatically falls back to a safe writable dir and cleans both.
        used_dirs: list[Path] = []

        def ok_runner(command, work_dir):
            used_dirs.append(work_dir)
            self.assertEqual(work_dir.parent, safe_fallback)
            self.assertNotIn(")", command[1].split("FileName=", 1)[1].split("|", 1)[0])
            self.output.write_bytes(b"fallback compiled")
            (work_dir / "status.txt").write_bytes(b"OK|wasOpen=0|closed=1|count=1|restored=-1|reopened=0\r\n")

        with (
            patch.object(altium_reload.tempfile, "tempdir", paren_temp),
            patch.object(altium_reload, "_short_path", side_effect=lambda path: path),
            patch.object(altium_reload, "_fallback_temp_roots", return_value=[(safe_fallback, True)]),
        ):
            res = compile_and_reload_in_altium(
                self.pkg, self.output, self.exe, expected_component_count=1, runner=ok_runner,
            )
        self.assertEqual(res.component_count, 1)
        self.assertEqual(list(paren_temp.iterdir()), [])
        self.assertFalse(used_dirs[0].exists())
        self.assertFalse(safe_fallback.exists())

        # 2) When EVERY candidate path still contains ')' or '|', fails fast without invoking runner.
        runner = Mock()
        also_paren = self.root / "Other (2)"
        also_paren.mkdir()
        with (
            patch.object(altium_reload.tempfile, "tempdir", paren_temp),
            patch.object(altium_reload, "_short_path", side_effect=lambda path: path),
            patch.object(altium_reload, "_fallback_temp_roots", return_value=[(also_paren, False)]),
        ):
            with self.assertRaisesRegex(PermissionError, r"'\)' or '\|'"):
                compile_and_reload_in_altium(
                    self.pkg, self.output, self.exe, expected_component_count=1, runner=runner,
                )
        runner.assert_not_called()
        self.assertEqual(list(paren_temp.iterdir()), [])
        self.assertEqual(list(also_paren.iterdir()), [])

        with patch.object(altium_reload, "_short_path", side_effect=lambda path: Path(f"{path}|bad")):
            with self.assertRaisesRegex(PermissionError, r"'\)' or '\|'"):
                compile_and_reload_in_altium(
                    self.pkg, self.output, self.exe, expected_component_count=1, runner=runner,
                )
        runner.assert_not_called()

    def test_wait_for_status_grace_window_on_nonzero_launcher_exit(self):
        status_path = self.root / "grace_status.txt"
        fake_proc = Mock()
        fake_proc.poll.return_value = 1

        # Status becomes readable on the 3rd attempt within the 0.5s grace window -> succeeds.
        calls = 0

        def delayed_read(_path):
            nonlocal calls
            calls += 1
            if calls >= 3:
                return "OK|wasOpen=1|closed=-1|count=1|restored=-1|reopened=0"
            return None

        with patch.object(altium_reload, "_read_complete_status", side_effect=delayed_read):
            got = altium_reload._wait_for_status(
                status_path, time.monotonic() + 2.0, fake_proc, exit_grace_seconds=0.5,
            )
        self.assertTrue(got.startswith("OK|"))
        self.assertEqual(calls, 3)

        # If status never appears during grace window -> raises PermissionError with exit code.
        with self.assertRaisesRegex(PermissionError, r"exited with code 1"):
            altium_reload._wait_for_status(
                status_path, time.monotonic() + 2.0, fake_proc, exit_grace_seconds=0.05,
            )

    def test_elevation_mismatch_helper_detects_access_denied_and_token_diff(self):
        with patch.object(altium_reload, "_get_token_elevation", return_value=(None, 5)):
            self.assertTrue(altium_reload._check_elevation_mismatch(123, False))
            self.assertFalse(altium_reload._check_elevation_mismatch(123, True))
            # B6: unknown self_elevated (None) must NOT report a false-positive mismatch.
            self.assertFalse(altium_reload._check_elevation_mismatch(123, None))
        with patch.object(altium_reload, "_get_token_elevation", return_value=(True, 0)):
            self.assertTrue(altium_reload._check_elevation_mismatch(123, False))
            self.assertFalse(altium_reload._check_elevation_mismatch(123, True))
            self.assertFalse(altium_reload._check_elevation_mismatch(123, None))
        with patch.object(altium_reload, "_get_token_elevation", return_value=(False, 0)):
            self.assertFalse(altium_reload._check_elevation_mismatch(123, False))
            self.assertTrue(altium_reload._check_elevation_mismatch(123, True))
            self.assertFalse(altium_reload._check_elevation_mismatch(123, None))

    def test_source_paths_written_to_cfg_and_not_installed_lock_error_propagates(self):
        sch = self.root / "源库.SchLib"
        pcb = self.root / "源库.PcbLib"

        def runner(_command, work_dir):
            config = (work_dir / "cfg.txt").read_bytes()
            self.assertTrue(config.startswith(b"\xff\xfe"))
            self.assertEqual(
                config[2:].decode("utf-16-le").splitlines(),
                [str(self.pkg), str(self.output), str(sch), str(pcb)],
            )
            self.output.write_bytes(b"ok with sources")
            (work_dir / "status.txt").write_bytes(b"OK|wasOpen=0|closed=1|count=1|restored=-1|reopened=0\r\n")

        # Duplicate & blank source entries are deduplicated while preserving order and logical paths.
        res = self._run(runner, source_paths=[sch, "", pcb, str(sch)], expected_component_count=1)
        self.assertEqual(res.component_count, 1)

        # Z1: ERR|not_installed_lock (avail=1 and avail=0) and ERR|intman_unavailable fail cleanly.
        for status_line, pattern in (
            (f"ERR|not_installed_lock|avail=1|{self.output}\r\n", r"not_installed_lock\|avail=1"),
            (f"ERR|not_installed_lock|avail=0|{self.output}\r\n", r"not_installed_lock\|avail=0"),
            ("ERR|intman_unavailable|Altium integrated library manager unavailable\r\n", r"intman_unavailable"),
        ):
            with self.subTest(status_line=status_line):
                def err_runner(_command, work_dir, _line=status_line):
                    (work_dir / "status.txt").write_bytes(_line.encode("utf-8"))

                with self.assertRaisesRegex(PermissionError, pattern):
                    self._run(err_runner, source_paths=[sch, pcb], expected_component_count=1)

    def test_read_disk_intlib_component_count_hardening_and_retry(self):
        def write_raw_lcr(name: str, payload: bytes) -> Path:
            target = self.root / name
            writer = AltiumOleWriter(clsid=b"\x00" * 16)
            writer.add_stream("Version.Txt", b"\x00\x02\x00\x00\x00")
            writer.add_stream("LibCrossRef.Txt", payload)
            writer.write(target)
            return target

        # 1) Valid 0x02 + RFC 1950 zlib with standard 32K window (0x78) and smaller 4K window (0x48).
        std_path = write_raw_lcr("std_zlib.IntLib", b"\x02" + zlib.compress(struct.pack("<I", 42), 6))
        self.assertEqual(altium_reload._read_disk_intlib_component_count(std_path), 42)

        comp = zlib.compressobj(level=6, method=zlib.DEFLATED, wbits=12)
        small_win = comp.compress(struct.pack("<I", 19)) + comp.flush()
        self.assertEqual(small_win[0], 0x48)
        small_win_path = write_raw_lcr("small_win_zlib.IntLib", b"\x02" + small_win)
        self.assertEqual(altium_reload._read_disk_intlib_component_count(small_win_path), 19)

        # 2) Corrupt/invalid 0x02 payloads MUST return None (never unpack header bytes as a bogus u32!).
        for label, bad_payload in (
            ("short_0x02", b"\x02\x78"),
            ("non_deflate_cmf", b"\x02\x99\x00\x00\x00\x00"),
            ("bad_fcheck", b"\x02\x78\x00\x00\x00\x00"),
            ("corrupt_deflate_body", b"\x02\x78\x9c\xff\xff\xff\xff"),
            ("too_short_decompressed", b"\x02" + zlib.compress(b"\x01\x02", 6)),
        ):
            with self.subTest(label=label):
                bad_path = write_raw_lcr(f"{label}.IntLib", bad_payload)
                self.assertIsNone(altium_reload._read_disk_intlib_component_count(bad_path))

        # 3) Uncompressed fallback validates structure: accepts valid empty/populated tables, rejects garbage.
        empty_raw = write_raw_lcr("raw_empty.IntLib", struct.pack("<I", 0))
        self.assertEqual(altium_reload._read_disk_intlib_component_count(empty_raw), 0)

        def short_str(s: str) -> bytes:
            b = s.encode("ascii")
            return struct.pack("<IB", len(b) + 1, len(b)) + b

        valid_raw_body = (
            struct.pack("<I", 1)
            + short_str("R1")
            + short_str(":\\SchLib\\0.schlib")
            + struct.pack("<I", 1)
            + short_str("Desc")
            + short_str("C:\\Lib.SchLib")
            + struct.pack("<I", 0)
        )
        valid_raw = write_raw_lcr("raw_valid.IntLib", valid_raw_body)
        self.assertEqual(altium_reload._read_disk_intlib_component_count(valid_raw), 1)

        for label, garbage in (
            ("truncated_count_only", struct.pack("<I", 5)),
            ("trailing_after_zero", struct.pack("<I", 0) + b"extra"),
            ("truncated_record", struct.pack("<I", 1) + b"\x10\x00\x00\x00abc"),
            ("short_3_bytes", b"\x01\x02\x03"),
        ):
            with self.subTest(label=label):
                bad_raw = write_raw_lcr(f"raw_{label}.IntLib", garbage)
                self.assertIsNone(altium_reload._read_disk_intlib_component_count(bad_raw))

        # 4) Transient PermissionError retries up to 3 attempts (100ms sleep) and succeeds when lock clears.
        import altium_monkey.altium_ole as ole_mod

        real_ole = ole_mod.AltiumOleFile
        attempts = 0

        def flaky_ole(path_str):
            nonlocal attempts
            attempts += 1
            if attempts < 3:
                raise _windows_lock_error(32)
            return real_ole(path_str)

        with (
            patch.object(ole_mod, "AltiumOleFile", side_effect=flaky_ole),
            patch.object(altium_reload.time, "sleep") as sleeper,
        ):
            self.assertEqual(altium_reload._read_disk_intlib_component_count(std_path), 42)
        self.assertEqual(attempts, 3)
        self.assertEqual(sleeper.call_count, 2)
        sleeper.assert_called_with(0.1)

        # Persistent PermissionError exhausts all 3 attempts and returns None cleanly.
        with (
            patch.object(ole_mod, "AltiumOleFile", side_effect=_windows_lock_error(32)) as fail_ole,
            patch.object(altium_reload.time, "sleep") as sleeper,
        ):
            self.assertIsNone(altium_reload._read_disk_intlib_component_count(std_path))
        self.assertEqual(fail_ole.call_count, 3)
        self.assertEqual(sleeper.call_count, 2)


class LibPkgParsingAndDiscovery(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)

    def test_parse_libpkg_relative_reversed_order_and_custom_output_path(self):
        pkg_dir = self.root / "MyPkg"
        pkg_dir.mkdir()
        sch = pkg_dir / "MyPkg.SchLib"
        pcb = pkg_dir / "MyPkg.PcbLib"
        sim = pkg_dir / "Models.Mdl"
        sch.write_bytes(b"sch")
        pcb.write_bytes(b"pcb")
        sim.write_bytes(b"sim")

        pkg = _write_libpkg(
            pkg_dir / "MyPkg.LibPkg",
            ["MyPkg.PcbLib", "MyPkg.SchLib", "Models.Mdl", "Missing.PcbLib"],
            output_path="",
        )
        info = parse_libpkg(pkg)
        self.assertEqual(info.name, "MyPkg")
        self.assertEqual(
            Path(info.output_intlib_path),
            (pkg_dir / "Project Outputs for MyPkg" / "MyPkg.IntLib").resolve(),
        )
        self.assertFalse(info.output_exists)
        self.assertTrue(info.is_stale)
        self.assertEqual([Path(p) for p in info.schlib_paths], [sch.resolve()])
        self.assertEqual([Path(p) for p in info.pcblib_paths], [pcb.resolve()])
        self.assertEqual([d.kind for d in info.other_documents], ["other"])
        self.assertEqual([Path(d.resolved_path).name for d in info.missing_documents], ["Missing.PcbLib"])

        # Custom relative OutputPath and freshness check
        pkg2 = _write_libpkg(
            pkg_dir / "CustomOut.LibPkg",
            ["MyPkg.SchLib", "MyPkg.PcbLib"],
            output_path=r"Build\Out",
        )
        info2 = parse_libpkg(pkg2)
        expected_out = (pkg_dir / "Build" / "Out" / "CustomOut.IntLib").resolve()
        self.assertEqual(Path(info2.output_intlib_path), expected_out)
        expected_out.parent.mkdir(parents=True, exist_ok=True)
        expected_out.write_bytes(b"fake")
        # Force output mtime newer than all sources
        future_ns = max(p.stat().st_mtime_ns for p in (pkg2, sch, pcb)) + 2_000_000_000
        os.utime(expected_out, ns=(future_ns, future_ns))
        fresh = parse_libpkg(pkg2)
        self.assertTrue(fresh.output_exists)
        self.assertFalse(fresh.is_stale)

        # Touch source SchLib newer than output -> becomes stale
        newer_ns = future_ns + 2_000_000_000
        os.utime(sch, ns=(newer_ns, newer_ns))
        stale = parse_libpkg(pkg2)
        self.assertTrue(stale.output_exists)
        self.assertTrue(stale.is_stale)

    def test_parse_libpkg_relocated_absolute_paths_and_gbk_encoding(self):
        pkg_dir = self.root / "中文库目录"
        sub_dir = pkg_dir / "Sch"
        sub_dir.mkdir(parents=True)
        sch = sub_dir / "被动器件.SchLib"
        pcb = pkg_dir / "被动器件.PcbLib"
        sch.write_bytes(b"sch")
        pcb.write_bytes(b"pcb")

        pkg = _write_libpkg(
            pkg_dir / "被动器件.LibPkg",
            [
                r"Z:\NonExistentOldMachine\AltiumLibs\中文库目录\Sch\被动器件.SchLib",
                r"Z:\NonExistentOldMachine\AltiumLibs\中文库目录\被动器件.PcbLib",
            ],
            encoding="gb18030",
        )
        info = parse_libpkg(pkg)
        self.assertEqual([Path(p) for p in info.schlib_paths], [sch.resolve()])
        self.assertEqual([Path(p) for p in info.pcblib_paths], [pcb.resolve()])
        self.assertEqual(len(info.relocated_documents), 2)
        self.assertTrue(all(doc.relocated and doc.exists for doc in info.relocated_documents))
        self.assertEqual(info.missing_documents, [])

    def test_discover_libpkg_ancestors_strict_membership_and_ranking(self):
        # Tree:
        # root/
        #   Top.LibPkg (depth 3 from leaf, references leaf/Lib.SchLib only)
        #   a/b/c/
        #     Lib.SchLib, Lib.PcbLib
        #     Unrelated.LibPkg (references Other.SchLib -> MUST NOT match!)
        #     Broken.LibPkg (corrupted INI -> gracefully ignored)
        #     Pair.LibPkg (depth 0, references BOTH Lib.SchLib and Lib.PcbLib)
        #   a/b/
        #     ParentOnly.LibPkg (depth 1, references c\Lib.SchLib)
        #   a/b/c/d/DeepTooFar/ -> verify max_up=3 boundary
        leaf = self.root / "a" / "b" / "c"
        leaf.mkdir(parents=True)
        sch = leaf / "Lib.SchLib"
        pcb = leaf / "Lib.PcbLib"
        other = leaf / "Other.SchLib"
        for p in (sch, pcb, other):
            p.write_bytes(b"x")

        pair_pkg = _write_libpkg(leaf / "Pair.LibPkg", ["Lib.SchLib", "Lib.PcbLib"])
        _write_libpkg(leaf / "Unrelated.LibPkg", ["Other.SchLib"])
        (leaf / "Broken.LibPkg").write_text("not-an-ini-header\nkey=val\n", encoding="utf-8")
        parent_pkg = _write_libpkg(self.root / "a" / "b" / "ParentOnly.LibPkg", [r"c\Lib.SchLib"])
        top_pkg = _write_libpkg(self.root / "Top.LibPkg", [r"a\b\c\Lib.SchLib"])

        # Both targets: Pair.LibPkg (2 matches, depth 0) > ParentOnly (1 match, depth 1) > Top (1 match, depth 3)
        found = discover_libpkg([sch, pcb], max_up=3)
        self.assertEqual(
            [Path(item.libpkg_path) for item in found],
            [pair_pkg.resolve(), parent_pkg.resolve(), top_pkg.resolve()],
        )
        self.assertEqual(len(found[0].matched_targets), 2)
        self.assertEqual(len(found[1].matched_targets), 1)

        # With max_up=2, depth-3 Top.LibPkg is excluded
        found_shallow = discover_libpkg([sch, pcb], max_up=2)
        self.assertEqual(
            [Path(item.libpkg_path) for item in found_shallow],
            [pair_pkg.resolve(), parent_pkg.resolve()],
        )

        # Separate packages for SchLib vs PcbLib both returned
        split_dir = self.root / "split"
        split_dir.mkdir()
        s1 = split_dir / "A.SchLib"
        p1 = split_dir / "B.PcbLib"
        s1.write_bytes(b"s")
        p1.write_bytes(b"p")
        pkg_a = _write_libpkg(split_dir / "PkgA.LibPkg", ["A.SchLib"])
        pkg_b = _write_libpkg(split_dir / "PkgB.LibPkg", ["B.PcbLib"])
        split_found = discover_libpkg([s1, p1])
        self.assertEqual(
            {Path(item.libpkg_path) for item in split_found},
            {pkg_a.resolve(), pkg_b.resolve()},
        )

    def test_canonical_path_collapses_parent_segments_for_nonexistent_dirs(self):
        sub_dir = self.root / "nested" / "pkg_dir"
        sub_dir.mkdir(parents=True)

        direct = intlib_mod._canonical_path(sub_dir / ".." / "NonExistentOut" / "Demo.IntLib")
        self.assertNotIn("..", direct.parts)
        self.assertEqual(direct, (self.root / "nested" / "NonExistentOut" / "Demo.IntLib").resolve())

        pkg = _write_libpkg(
            sub_dir / "RelPkg.LibPkg",
            [r"..\NotCreatedYet\Lib.SchLib"],
            output_path=r"..\NonExistentOut",
        )
        info = parse_libpkg(pkg)
        out_path = Path(info.output_intlib_path)
        self.assertNotIn("..", out_path.parts)
        self.assertEqual(out_path, (self.root / "nested" / "NonExistentOut" / "RelPkg.IntLib").resolve())
        self.assertEqual(len(info.missing_documents), 1)
        missing_path = Path(info.missing_documents[0].resolved_path)
        self.assertNotIn("..", missing_path.parts)
        self.assertEqual(missing_path, (self.root / "nested" / "NotCreatedYet" / "Lib.SchLib").resolve())

        # discover_libpkg matches normalized paths even when the sibling directory does not exist yet.
        # Put the LibPkg at the shared parent so walking upward from the nonexistent sibling finds it.
        shared_pkg = _write_libpkg(
            self.root / "nested" / "Shared.LibPkg",
            [r"pkg_dir\..\NotCreatedYet\Lib.SchLib"],
        )
        found = discover_libpkg([self.root / "nested" / "NotCreatedYet" / "Lib.SchLib"], max_up=2)
        self.assertEqual([Path(item.libpkg_path) for item in found], [shared_pkg.resolve()])

    def test_parse_libpkg_utf16_bom_valueless_lines_and_plugin_colons(self):
        pkg_dir = self.root / "Utf16Pkg"
        pkg_dir.mkdir()
        sch = pkg_dir / "器件.SchLib"
        pcb = pkg_dir / "器件.PcbLib"
        sch.write_bytes(b"sch")
        pcb.write_bytes(b"pcb")

        ini_text = (
            "[Design]\r\n"
            "Version=1.0\r\n"
            "; standard INI comment\r\n"
            "#PluginFlagWithoutValue\r\n"
            "CustomPlugin:DataWithoutEquals\r\n"
            "OutputPath=\r\n\r\n"
            "[Document1]\r\n"
            "DocumentPath=器件.SchLib\r\n"
            "FlagOnlyOption\r\n\r\n"
            "[Document2]\r\n"
            "DocumentPath=器件.PcbLib\r\n"
        )
        pkg = pkg_dir / "Utf16Pkg.LibPkg"
        pkg.write_bytes(b"\xff\xfe" + ini_text.encode("utf-16-le"))

        info = parse_libpkg(pkg)
        self.assertEqual(info.name, "Utf16Pkg")
        self.assertEqual([Path(p) for p in info.schlib_paths], [sch])
        self.assertEqual([Path(p) for p in info.pcblib_paths], [pcb])

    def test_parse_libpkg_preserves_logical_path_without_resolving_subst_or_symlink(self):
        pkg_dir = self.root / "PhysicalDir"
        pkg_dir.mkdir()
        sch = pkg_dir / "Demo.SchLib"
        sch.write_bytes(b"sch")
        pkg = _write_libpkg(pkg_dir / "Demo.LibPkg", ["Demo.SchLib"])

        # Simulate a subst/junction where Path.resolve() maps to a different physical root.
        physical_root = self.root / "ResolvedPhysicalRoot"
        with patch.object(Path, "resolve", return_value=physical_root):
            info = parse_libpkg(pkg)
        self.assertEqual(Path(info.libpkg_path), pkg)
        self.assertEqual(
            Path(info.output_intlib_path),
            pkg_dir / "Project Outputs for Demo" / "Demo.IntLib",
        )
        self.assertEqual([Path(p) for p in info.schlib_paths], [sch])


class NativeIntLibCompilation(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)

    def _fetch(self, cid, *, include_3d):
        return fixture_part(cid, include_3d=include_3d)

    def _build_fixture_pair(self, folder: Path, stem: str, part_ids: list[str], *, embed_3d: bool = False):
        folder.mkdir(parents=True, exist_ok=True)
        sch = folder / f"{stem}.SchLib"
        pcb = folder / f"{stem}.PcbLib"
        summary = import_parts(
            part_ids,
            schlib_path=sch,
            pcblib_path=pcb,
            embed_3d=embed_3d,
            fetcher=self._fetch,
        )
        self.assertEqual(summary.failed_count, 0, summary)
        return sch, pcb

    def test_compile_intlib_full_ole_format_readback_and_backup(self):
        pkg_dir = self.root / "DemoLib"
        sch, pcb = self._build_fixture_pair(pkg_dir, "DemoLib", ["C14663", "C6186"], embed_3d=False)
        pkg = _write_libpkg(pkg_dir / "DemoLib.LibPkg", ["DemoLib.SchLib", "DemoLib.PcbLib"])

        result = compile_intlib(pkg)
        out_path = Path(result.intlib_path)
        self.assertTrue(out_path.is_file())
        self.assertEqual(out_path, (pkg_dir / "Project Outputs for DemoLib" / "DemoLib.IntLib").resolve())
        self.assertEqual(result.schlib_count, 1)
        self.assertEqual(result.pcblib_count, 1)
        self.assertEqual(result.component_count, 2)
        self.assertEqual(result.linked_footprint_count, 2)
        self.assertEqual(result.unique_footprint_count, 2)
        self.assertEqual(result.missing_footprints, [])
        self.assertIsNone(result.backup_path)
        self.assertEqual(result.output_size_bytes, out_path.stat().st_size)
        self.assertEqual(result.compile_backend, "native")
        self.assertFalse(result.reloaded_in_altium)

        # Verify raw OLE structure, zero CLSID, exact compressed streams, and Parameters   .bin
        with AltiumOleFile(str(out_path)) as ole:
            self.assertEqual(ole.root.clsid, b"\x00" * 16)
            self.assertEqual(ole.openstream("Version.Txt"), b"\x00\x02\x00\x00\x00")
            sch_dec = zlib.decompress(ole.openstream("SchLib/0.schlib")[1:])
            pcb_dec = zlib.decompress(ole.openstream("PCBLib/0.pcblib")[1:])
            self.assertEqual(hashlib.sha256(sch_dec).digest(), hashlib.sha256(sch.read_bytes()).digest())
            self.assertEqual(hashlib.sha256(pcb_dec).digest(), hashlib.sha256(pcb.read_bytes()).digest())

            prm_dec = zlib.decompress(ole.openstream("Parameters   .bin")[1:])
            recs = _parse_params_records(prm_dec)
            # 2 components + 2 attached models + 2 unique linked footprints = 6 records
            self.assertEqual(len(recs), 6)
            comp0_txt = recs[0].rstrip(b"\x00").decode("utf-8", errors="replace")
            self.assertIn("Component Kind=Standard", comp0_txt)
            self.assertIn("Footprint=", comp0_txt)
            self.assertIn("Pin Count=", comp0_txt)
            model0_txt = recs[1].rstrip(b"\x00").decode("utf-8", errors="replace")
            self.assertIn("Height=", model0_txt)
            self.assertIn("Pad Count=", model0_txt)

        # Verify readback via altium_monkey.AltiumIntLib
        with AltiumIntLib(out_path) as parsed:
            self.assertIsNone(parsed.component_parse_error)
            self.assertEqual(len(parsed.components), 2)
            for comp in parsed.components:
                self.assertEqual(comp.virtual_path, r":\SchLib\0.schlib")
                self.assertEqual(len(comp.models), 1)
                self.assertEqual(comp.models[0].virtual_path, r":\PCBLib\0.pcblib")

        # LibPkg is no longer stale after compile
        refreshed = parse_libpkg(pkg)
        self.assertTrue(refreshed.output_exists)
        self.assertFalse(refreshed.is_stale)

        # Recompile with backup=True creates .bak preserving previous bytes
        first_bytes = out_path.read_bytes()
        result2 = compile_intlib(pkg, backup=True)
        self.assertIsNotNone(result2.backup_path)
        bak_path = Path(result2.backup_path)
        self.assertTrue(bak_path.is_file())
        self.assertEqual(bak_path.read_bytes(), first_bytes)

    def test_compile_intlib_multiple_libraries_and_missing_footprint_warning(self):
        pkg_dir = self.root / "MultiLib"
        sch1, pcb1 = self._build_fixture_pair(pkg_dir, "PartA", ["C14663"], embed_3d=False)
        sch2, _pcb2 = self._build_fixture_pair(pkg_dir, "PartB", ["C6186"], embed_3d=False)

        # Include both SchLibs but omit PartB.PcbLib -> PartB's footprint is missing
        pkg = _write_libpkg(pkg_dir / "MultiLib.LibPkg", ["PartA.SchLib", "PartB.SchLib", "PartA.PcbLib"])
        result = compile_intlib(pkg)
        self.assertEqual(result.schlib_count, 2)
        self.assertEqual(result.pcblib_count, 1)
        self.assertEqual(result.component_count, 2)
        self.assertEqual(result.linked_footprint_count, 1)
        self.assertEqual(result.unique_footprint_count, 1)
        self.assertEqual(len(result.missing_footprints), 1)
        self.assertTrue(any("not found in package .PcbLib" in w for w in result.warnings))

        with AltiumIntLib(result.intlib_path) as parsed:
            self.assertIsNone(parsed.component_parse_error)
            vpaths = {c.virtual_path for c in parsed.components}
            self.assertEqual(vpaths, {r":\SchLib\0.schlib", r":\SchLib\1.schlib"})
            # Missing PCBLIB footprint is omitted from LibCrossRef models (matching native Altium)
            model_counts = sorted(len(c.models) for c in parsed.components)
            self.assertEqual(model_counts, [0, 1])

        with AltiumOleFile(result.intlib_path) as ole:
            prm_dec = zlib.decompress(ole.openstream("Parameters   .bin")[1:])
            # 2 components + 1 linked model + 1 unique trailing footprint = 4 records
            self.assertEqual(len(_parse_params_records(prm_dec)), 4)

    def test_utf8_implementation_model_name_overrides_mojibake_ansi(self):
        class _FakeImpl:
            model_name = "GH1.25 4P Á¢Ìù"
            datafile_entity = "GH1.25 4P Á¢Ìù"
            model_datafiles = [("", "GH1.25 4P Á¢Ìù", "PCBLib")]
            _raw_record = {
                "RECORD": "45",
                "%UTF8%ModelName": "GH1.25 4P 立贴",
                "ModelName": "GH1.25 4P Á¢Ìù",
                "%UTF8%ModelDatafileEntity0": "GH1.25 4P 立贴",
                "ModelDatafileEntity0": "GH1.25 4P Á¢Ìù",
            }

        self.assertEqual(intlib_mod._impl_model_name(_FakeImpl()), "GH1.25 4P 立贴")
        self.assertEqual(intlib_mod._impl_preferred_entities(_FakeImpl())[0], "GH1.25 4P 立贴")

    def test_compile_intlib_uncapped_fat_chain_reader_path(self):
        pkg_dir = self.root / "UncappedCheck"
        self._build_fixture_pair(pkg_dir, "Uncapped", ["C14663"], embed_3d=False)
        pkg = _write_libpkg(pkg_dir / "Uncapped.LibPkg", ["Uncapped.SchLib", "Uncapped.PcbLib"])

        # Force _read_ole_stream_uncapped onto the manual FAT-chain branch even for small test streams
        with patch.object(intlib_mod, "_ALTIUM_OLE_SAFE_STREAM_LIMIT", 128):
            result = compile_intlib(pkg)
        self.assertEqual(result.component_count, 1)
        self.assertTrue(Path(result.intlib_path).is_file())

    def test_extract_pcblib_metadata_multi_chunk_and_empty_toc(self):
        pkg_dir = self.root / "TocFormats"
        _sch, pcb = self._build_fixture_pair(pkg_dir, "TocFormats", ["C14663", "C6186"], embed_3d=False)

        with AltiumOleFile(str(pcb)) as orig:
            orig_streams = {"/".join(p): orig.openstream(p) for p in orig.listdir(streams=True, storages=False)}
            orig_storages = ["/".join(p) for p in orig.listdir(streams=False, storages=True)]
            clsid = orig.root.clsid

        # Build a multi-chunk TOC (AltiumPcbLib.save style: one <u32 len> chunk per footprint)
        fp_names = [name for _, name in intlib_mod._parse_library_data(orig_streams["Library/Data"]).entries]
        self.assertEqual(len(fp_names), 2)
        chunk0 = f"Name={fp_names[0]}|Pad Count=2|Height=12.5|Description=FirstChunk\x00".encode("ascii")
        chunk1 = f"Name={fp_names[1]}|Pad Count=4|Height=33.0|Description=SecondChunk\x00".encode("ascii")
        multi_toc = (
            struct.pack("<I", len(chunk0)) + chunk0 + struct.pack("<I", len(chunk1)) + chunk1
        )

        def _rewrite_with_toc(toc_bytes: bytes) -> bytes:
            out = self.root / "toc_test.PcbLib"
            writer = AltiumOleWriter(clsid=clsid)
            for st in orig_storages:
                writer.addEntry(st, storage=True)
            for k, v in orig_streams.items():
                if k.casefold() != "library/componentparamstoc/data":
                    writer.add_stream(k, v)
            writer.add_stream("Library/ComponentParamsTOC/Data", toc_bytes)
            writer.write(out)
            return out.read_bytes()

        multi_meta = intlib_mod._extract_pcblib_metadata(_rewrite_with_toc(multi_toc))
        self.assertEqual(multi_meta[fp_names[0].casefold()].height, "12.5")
        self.assertEqual(multi_meta[fp_names[0].casefold()].description, "FirstChunk")
        self.assertEqual(multi_meta[fp_names[1].casefold()].height, "33.0")
        self.assertEqual(multi_meta[fp_names[1].casefold()].pad_count, "4")
        self.assertEqual(multi_meta[fp_names[1].casefold()].description, "SecondChunk")

        # Empty b"" TOC must NOT raise ValueError and must cleanly fall back to footprint streams
        empty_meta = intlib_mod._extract_pcblib_metadata(_rewrite_with_toc(b""))
        self.assertEqual(set(empty_meta.keys()), {n.casefold() for n in fp_names})
        self.assertTrue(all(int(m.pad_count) > 0 for m in empty_meta.values()))

    def test_compile_intlib_duplicate_fields_and_missing_schlib_errors(self):
        pkg_dir = self.root / "DupPkg"
        pkg_dir.mkdir()
        sch = pkg_dir / "Legacy.SchLib"
        payload = f"|HEADER={SCHLIB_V5_HEADER}|CompCount=0|MinorVersion=1|minorversion=2\0".encode("ascii")
        writer = AltiumOleWriter()
        writer.add_stream("FileHeader", len(payload).to_bytes(4, "little") + payload)
        writer.write(sch)

        pkg = _write_libpkg(pkg_dir / "DupPkg.LibPkg", ["Legacy.SchLib"])
        with self.assertRaisesRegex(Exception, "FileHeader"):
            compile_intlib(pkg, allow_duplicate_fields=False)

        ok_res = compile_intlib(pkg, allow_duplicate_fields=True)
        self.assertEqual(ok_res.component_count, 0)
        self.assertTrue(any("FileHeader" in w for w in ok_res.warnings))

        # LibPkg with no existing .SchLib raises ValueError
        empty_pkg = _write_libpkg(pkg_dir / "NoSch.LibPkg", ["DoesNotExist.SchLib"])
        with self.assertRaisesRegex(ValueError, r"no existing \.SchLib"):
            compile_intlib(empty_pkg)

    def test_compile_intlib_windows_lock_error_cleans_up_temp_and_backup(self):
        pkg_dir = self.root / "LockedPkg"
        self._build_fixture_pair(pkg_dir, "LockedPkg", ["C14663"], embed_3d=False)
        pkg = _write_libpkg(pkg_dir / "LockedPkg.LibPkg", ["LockedPkg.SchLib", "LockedPkg.PcbLib"])

        first = compile_intlib(pkg)
        out_path = Path(first.intlib_path)
        original_bytes = out_path.read_bytes()

        with (
            patch("jlc2ad.intlib.os.replace", side_effect=_windows_lock_error(32)),
            patch.object(altium_reload, "find_locking_processes", return_value=[]),
        ):
            with self.assertRaises(PermissionError) as ctx:
                compile_intlib(pkg, backup=True)

        self.assertIn("Altium Designer", str(ctx.exception))
        self.assertIn("WinError 32", str(ctx.exception))
        # Original file untouched; temporary file and newly created backup cleaned up
        self.assertEqual(out_path.read_bytes(), original_bytes)
        leftovers = [p.name for p in out_path.parent.iterdir()]
        self.assertEqual(leftovers, [out_path.name])

    def _prepare_for_altium_reload(self, name: str, **compile_options):
        folder = self.root / name
        self._build_fixture_pair(folder, name, ["C14663"])
        pkg = _write_libpkg(folder / f"{name}.LibPkg", [f"{name}.SchLib", f"{name}.PcbLib"])
        output = Path(compile_intlib(pkg, **compile_options).intlib_path)
        locker = LockingProcess(42, "Altium Designer", self.root / "Altium Designer" / "X2.EXE", True)
        return pkg, output, locker

    def test_compile_intlib_delegates_altium_lock_and_retains_backup(self):
        pkg, output, locker = self._prepare_for_altium_reload("HotReloadPkg")
        original = output.read_bytes()
        compiled = original + b"Altium output"
        run_dirs = []

        def runner(command, work_dir):
            run_dirs.append(work_dir)
            self.assertEqual(command[0], str(locker.exe_path))
            self.assertEqual(output.with_name(f"{output.name}.bak").read_bytes(), original)
            self.assertEqual(list(output.parent.glob("*.jlc2adtmp")), [])
            output.write_bytes(compiled)
            (work_dir / "status.txt").write_bytes(b"OK|wasOpen=0|count=1|restored=1\r\n")

        with (
            patch("jlc2ad.intlib.os.replace", side_effect=_windows_lock_error()),
            patch.object(altium_reload, "find_locking_processes", return_value=[locker]) as detect,
            patch.object(
                altium_reload, "compile_and_reload_in_altium",
                side_effect=partial(compile_and_reload_in_altium, runner=runner),
            ) as delegate,
        ):
            result = compile_intlib(pkg, backup=True)

        expected_min_mtime = max(
            p.stat().st_mtime_ns
            for p in (pkg, pkg.with_suffix(".SchLib"), pkg.with_suffix(".PcbLib"))
        )
        detect.assert_called_once_with(output)
        delegate.assert_called_once_with(
            pkg.resolve(),
            output,
            locker.exe_path,
            source_paths=[pkg.with_suffix(".SchLib").resolve(), pkg.with_suffix(".PcbLib").resolve()],
            expected_component_count=1,
            min_output_mtime_ns=expected_min_mtime,
        )
        self.assertEqual(result.compile_backend, "altium")
        self.assertTrue(result.reloaded_in_altium)
        self.assertEqual(result.component_count, 1)
        self.assertEqual(result.linked_footprint_count, 1)
        self.assertEqual(result.output_size_bytes, len(compiled))
        self.assertEqual(output.read_bytes(), compiled)
        self.assertIsNotNone(result.backup_path)
        self.assertEqual(Path(result.backup_path).read_bytes(), original)
        self.assertFalse(run_dirs[0].exists())

    def test_compile_intlib_checks_altium_reload_preconditions(self):
        for name, expected in (
            ("Disabled", r"X2\.EXE.*disabled.*--altium-reload"),
            ("OnlyNonAltium", r"Other\.exe.*non-Altium"),
            ("OnlyUnresolved", r"Unknown Locker.*non-Altium"),
            ("MultipleAltium", r"PID 42.*PID 45.*Multiple Altium Designer instances"),
            ("ElevationMismatch", r"X2\.EXE.*elevation.*UAC/UIPI"),
            ("CustomOutput", r"X2\.EXE.*default output.*custom --output"),
            ("Relocated", r"X2\.EXE.*stale relocated.*Fix the paths"),
        ):
            options = {}
            if name == "CustomOutput":
                options["output_path"] = self.root / name / "Custom Output.IntLib"
            pkg, output, locker = self._prepare_for_altium_reload(name, **options)
            lockers = [locker]
            if name == "OnlyNonAltium":
                lockers = [LockingProcess(43, "Other", self.root / "Other.exe", False)]
            elif name == "OnlyUnresolved":
                lockers = [LockingProcess(44, "Unknown Locker", None, False)]
            elif name == "MultipleAltium":
                lockers.append(LockingProcess(45, "Altium Designer", self.root / "Altium 25" / "X2.EXE", True))
            elif name == "ElevationMismatch":
                lockers = [
                    LockingProcess(42, "Altium Designer", self.root / "Altium Designer" / "X2.EXE", True, True)
                ]
            elif name == "Disabled":
                options["altium_reload"] = False
            elif name == "Relocated":
                _write_libpkg(pkg, [str(self.root / "previous" / f"{name}.SchLib"), f"{name}.PcbLib"])
                self.assertEqual(len(parse_libpkg(pkg).relocated_documents), 1)
            original = output.read_bytes()
            initial_entries = set(output.parent.iterdir())
            with (
                self.subTest(name=name),
                patch("jlc2ad.intlib.os.replace", side_effect=_windows_lock_error()),
                patch("jlc2ad.intlib.time.sleep"),
                patch.object(altium_reload, "find_locking_processes", return_value=lockers),
                patch.object(altium_reload, "compile_and_reload_in_altium") as delegate,
            ):
                with self.assertRaisesRegex(PermissionError, expected):
                    compile_intlib(pkg, backup=True, **options)
                delegate.assert_not_called()
                self.assertEqual(output.read_bytes(), original)
                self.assertEqual(set(output.parent.iterdir()), initial_entries)

    def test_compile_intlib_allows_benign_reader_relocated_other_and_transient_lock_retry(self):
        # 1) Sole AD PID alongside benign shared reader (OneDrive) + relocated non-compiled .OutJob -> delegates!
        pkg, output, locker = self._prepare_for_altium_reload("RelaxedGates")
        outjob = pkg.parent / "Outputs.OutJob"
        outjob.write_text("dummy", encoding="utf-8")
        _write_libpkg(
            pkg,
            [
                "RelaxedGates.SchLib",
                "RelaxedGates.PcbLib",
                str(self.root / "OldMachine" / "Outputs.OutJob"),
            ],
        )
        parsed_pkg = parse_libpkg(pkg)
        self.assertEqual([d.kind for d in parsed_pkg.relocated_documents], ["other"])

        onedrive = LockingProcess(99, "OneDrive", self.root / "OneDrive.exe", False)

        def ok_runner(_cmd, work_dir):
            _write_minimal_intlib(output, 1)
            (work_dir / "status.txt").write_bytes(b"OK|wasOpen=0|closed=0|count=0|restored=-1|reopened=1\r\n")

        with (
            patch("jlc2ad.intlib.os.replace", side_effect=_windows_lock_error()),
            patch.object(altium_reload, "find_locking_processes", return_value=[locker, onedrive]),
            patch.object(
                altium_reload, "compile_and_reload_in_altium",
                side_effect=partial(compile_and_reload_in_altium, runner=ok_runner),
            ),
        ):
            res = compile_intlib(pkg)
        self.assertEqual(res.compile_backend, "altium")
        self.assertTrue(res.reloaded_in_altium)
        # closed=0 is non-fatal warning; reopened=1 produces informative warning
        self.assertTrue(any("could not close" in w.casefold() for w in res.warnings), res.warnings)
        self.assertTrue(any("reopened 1 unmodified" in w.casefold() for w in res.warnings), res.warnings)

        # If AD reload fails when benign reader also held a handle, error lists all locker names.
        def fail_runner(_cmd, work_dir):
            (work_dir / "status.txt").write_bytes(b"ERR|dirty_source_doc|C:\\Demo\\Lib.SchLib\r\n")

        with (
            patch("jlc2ad.intlib.os.replace", side_effect=_windows_lock_error()),
            patch.object(altium_reload, "find_locking_processes", return_value=[locker, onedrive]),
            patch.object(
                altium_reload, "compile_and_reload_in_altium",
                side_effect=partial(compile_and_reload_in_altium, runner=fail_runner),
            ),
        ):
            with self.assertRaisesRegex(PermissionError, r"X2\.EXE.*OneDrive\.exe.*dirty_source_doc"):
                compile_intlib(pkg)

        # 2) Transient non-AD lock (e.g. AV scan) retries os.replace and succeeds natively without invoking AD.
        real_replace = os.replace
        attempts = 0

        def flaky_replace(src, dst):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise _windows_lock_error(32)
            return real_replace(src, dst)

        with (
            patch("jlc2ad.intlib.os.replace", side_effect=flaky_replace),
            patch("jlc2ad.intlib.time.sleep") as sleeper,
            patch.object(altium_reload, "find_locking_processes", return_value=[]),
            patch.object(altium_reload, "compile_and_reload_in_altium") as delegate,
        ):
            retried = compile_intlib(pkg)
        self.assertEqual(attempts, 2)
        sleeper.assert_called_once_with(0.15)
        delegate.assert_not_called()
        self.assertEqual(retried.compile_backend, "native")
        self.assertFalse(retried.reloaded_in_altium)

        # 3) B6: if initial RM probe misses (returns [] or errors) and 2x150ms retries still fail,
        # refresh find_locking_processes once before deciding on AD delegation.
        for label, first_probe in (
            ("EmptyThenAltium", []),
            ("ErrorThenAltium", OSError("transient RM error")),
        ):
            with self.subTest(label=label):
                def refresh_runner(_cmd, work_dir):
                    _write_minimal_intlib(output, 1)
                    (work_dir / "status.txt").write_bytes(b"OK|wasOpen=0|closed=1|count=1|restored=-1|reopened=0\r\n")

                with (
                    patch("jlc2ad.intlib.os.replace", side_effect=_windows_lock_error(32)),
                    patch("jlc2ad.intlib.time.sleep") as sleeper,
                    patch.object(
                        altium_reload, "find_locking_processes", side_effect=[first_probe, [locker]],
                    ) as probe,
                    patch.object(
                        altium_reload, "compile_and_reload_in_altium",
                        side_effect=partial(compile_and_reload_in_altium, runner=refresh_runner),
                    ),
                ):
                    refreshed = compile_intlib(pkg)
                self.assertEqual(probe.call_count, 2)
                self.assertEqual(sleeper.call_count, 2)
                self.assertEqual(refreshed.compile_backend, "altium")
                self.assertTrue(refreshed.reloaded_in_altium)

    def test_compile_intlib_readonly_and_directory_acl_fail_fast_without_altium(self):
        pkg, output, locker = self._prepare_for_altium_reload("ReadOnlyPkg")
        original = output.read_bytes()
        os.chmod(output, stat.S_IREAD)
        self.addCleanup(lambda: os.chmod(output, stat.S_IWRITE | stat.S_IREAD) if output.exists() else None)

        with (
            patch.object(altium_reload, "find_locking_processes", return_value=[locker]) as detect,
            patch.object(altium_reload, "compile_and_reload_in_altium") as delegate,
        ):
            with self.assertRaisesRegex(PermissionError, r"Read-Only attribute.*FILE_ATTRIBUTE_READONLY"):
                compile_intlib(pkg, backup=True)

        detect.assert_not_called()
        delegate.assert_not_called()
        self.assertEqual(output.read_bytes(), original)
        self.assertEqual([p.name for p in output.parent.iterdir()], [output.name])

        # Directory permission denied on a brand-new target (target does not exist yet).
        os.chmod(output, stat.S_IWRITE | stat.S_IREAD)
        output.unlink()
        with (
            patch("jlc2ad.intlib.os.replace", side_effect=_windows_lock_error(5)),
            patch.object(altium_reload, "find_locking_processes") as detect,
            patch.object(altium_reload, "compile_and_reload_in_altium") as delegate,
        ):
            with self.assertRaisesRegex(PermissionError, r"directory permission denied.*WinError 5"):
                compile_intlib(pkg)
        detect.assert_not_called()
        delegate.assert_not_called()

        # B3: directory ACL denial during target.parent.mkdir or staging _exclusive_copy is classified cleanly.
        with (
            patch.object(Path, "mkdir", side_effect=_windows_lock_error(5)),
            patch.object(altium_reload, "find_locking_processes") as detect,
            patch.object(altium_reload, "compile_and_reload_in_altium") as delegate,
        ):
            with self.assertRaisesRegex(PermissionError, r"Cannot write .*: directory permission denied \(WinError 5\)"):
                compile_intlib(pkg)
        detect.assert_not_called()
        delegate.assert_not_called()

        with (
            patch("jlc2ad.intlib._exclusive_copy", side_effect=_windows_lock_error(5)),
            patch.object(altium_reload, "find_locking_processes") as detect,
            patch.object(altium_reload, "compile_and_reload_in_altium") as delegate,
        ):
            with self.assertRaisesRegex(PermissionError, r"Cannot write .*: directory permission denied \(WinError 5\)"):
                compile_intlib(pkg)
        detect.assert_not_called()
        delegate.assert_not_called()
        self.assertEqual(list(output.parent.glob("*.jlc2adtmp")), [])

        # Non-lock OSError (e.g. disk full) propagates as-is rather than being misclassified as directory ACL denial.
        disk_full = OSError(28, "No space left on device")
        disk_full.winerror = 112
        with patch("jlc2ad.intlib._exclusive_copy", side_effect=disk_full):
            with self.assertRaises(OSError) as ctx:
                compile_intlib(pkg)
        self.assertNotIn("directory permission denied", str(ctx.exception))

    def test_compile_intlib_cleans_failed_reload_artifacts_and_preserves_older_backup(self):
        pkg, output, locker = self._prepare_for_altium_reload("ReloadFailure")
        old_backup = output.with_name(f"{output.name}.bak")
        old_backup.write_bytes(b"earlier successful backup")
        original = output.read_bytes()
        run_dirs = []
        for status, expected in (
            (b"ERR|focus_mismatch|Different.PrjPcb\r\n", "focus_mismatch"),
            (b"OK|wasOpen=0|count=1|restored=1", r"(?i)timed out"),
            (None, r"(?i)timed out"),
        ):
            def runner(_command, work_dir):
                run_dirs.append(work_dir)
                backups = sorted(output.parent.glob("*.bak"))
                self.assertEqual(len(backups), 2)
                self.assertEqual(next(path for path in backups if path != old_backup).read_bytes(), original)
                if status is not None:
                    (work_dir / "status.txt").write_bytes(status)

            with (
                self.subTest(status=status),
                patch("jlc2ad.intlib.os.replace", side_effect=_windows_lock_error()),
                patch.object(altium_reload, "find_locking_processes", return_value=[locker]),
                patch.object(
                    altium_reload, "compile_and_reload_in_altium",
                    side_effect=partial(compile_and_reload_in_altium, runner=runner, timeout_seconds=0.05),
                ),
            ):
                with self.assertRaisesRegex(PermissionError, expected):
                    compile_intlib(pkg, backup=True)
                self.assertEqual(set(output.parent.iterdir()), {output, old_backup})
                self.assertEqual(old_backup.read_bytes(), b"earlier successful backup")
                self.assertEqual(output.read_bytes(), original)
                self.assertFalse(run_dirs[-1].exists())

    def test_compile_intlib_preserves_backup_when_altium_overwrote_before_failure(self):
        # 1) QA-1 & post-compile refresh failure: AD already overwrote target before erroring -> keep fresh .bak.
        for label, status, expected_re in (
            ("StaleSchLibMismatch", b"OK|wasOpen=1|closed=-1|count=0|restored=1|reopened=0\r\n", r"instead of the expected 1"),
            ("RefreshFailedAfterOverwrite", b"ERR|refresh_libraries|Refresh failed\r\n", r"refresh_libraries"),
        ):
            with self.subTest(label=label):
                pkg, output, locker = self._prepare_for_altium_reload(label)
                original = output.read_bytes()

                def overwrite_runner(_command, work_dir, _label=label, _status=status):
                    if _label == "StaleSchLibMismatch":
                        _write_minimal_intlib(output, 0)
                    else:
                        output.write_bytes(b"overwritten by Altium before failure")
                    (work_dir / "status.txt").write_bytes(_status)

                with (
                    patch("jlc2ad.intlib.os.replace", side_effect=_windows_lock_error()),
                    patch.object(altium_reload, "find_locking_processes", return_value=[locker]),
                    patch.object(
                        altium_reload, "compile_and_reload_in_altium",
                        side_effect=partial(compile_and_reload_in_altium, runner=overwrite_runner),
                    ),
                ):
                    with self.assertRaisesRegex(PermissionError, expected_re):
                        compile_intlib(pkg, backup=True)

                preserved_bak = output.with_name(f"{output.name}.bak")
                self.assertTrue(preserved_bak.is_file(), "backup must be preserved after target was overwritten")
                self.assertEqual(preserved_bak.read_bytes(), original)
                self.assertNotEqual(output.read_bytes(), original)

        # 2) R1 end-to-end: stale unchanged output fails & removes redundant backup; up-to-date no-op succeeds.
        pkg, output, locker = self._prepare_for_altium_reload("StaleVsNoOp")
        original = output.read_bytes()
        sch = pkg.with_suffix(".SchLib")
        noop_runner = lambda _cmd, work_dir: (work_dir / "status.txt").write_bytes(
            b"OK|wasOpen=1|count=1|restored=1\r\n"
        )

        # Make output newer than sources -> locked no-op succeeds cleanly.
        future_ns = max(p.stat().st_mtime_ns for p in (pkg, sch, pkg.with_suffix(".PcbLib"))) + 2_000_000_000
        os.utime(output, ns=(future_ns, future_ns))
        with (
            patch("jlc2ad.intlib.os.replace", side_effect=_windows_lock_error()),
            patch.object(altium_reload, "find_locking_processes", return_value=[locker]),
            patch.object(
                altium_reload, "compile_and_reload_in_altium",
                side_effect=partial(compile_and_reload_in_altium, runner=noop_runner),
            ),
        ):
            ok_noop = compile_intlib(pkg, backup=False)
        self.assertEqual(ok_noop.compile_backend, "altium")
        self.assertTrue(ok_noop.reloaded_in_altium)

        # Touch source newer than output -> unchanged target must fail closed and delete redundant .bak.
        newer_ns = future_ns + 2_000_000_000
        os.utime(sch, ns=(newer_ns, newer_ns))
        with (
            patch("jlc2ad.intlib.os.replace", side_effect=_windows_lock_error()),
            patch.object(altium_reload, "find_locking_processes", return_value=[locker]),
            patch.object(
                altium_reload, "compile_and_reload_in_altium",
                side_effect=partial(compile_and_reload_in_altium, runner=noop_runner),
            ),
        ):
            with self.assertRaisesRegex(PermissionError, r"older than its source files"):
                compile_intlib(pkg, backup=True)
        self.assertEqual(output.read_bytes(), original)
        self.assertEqual([p.name for p in output.parent.iterdir()], [output.name])


class IntLibCliIntegration(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)

    def _fetch(self, cid, *, include_3d):
        return fixture_part(cid, include_3d=include_3d)

    def _run(self, *args):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err), patch("jlc2ad.fetch.fetch_part", self._fetch):
            try:
                status = main(list(map(str, args)))
            except SystemExit as exc:
                status = exc.code
        return status, out.getvalue(), err.getvalue()

    def test_cli_compile_command_direct_discovered_and_errors(self):
        pkg_dir = self.root / "CliPkg"
        pkg_dir.mkdir()
        sch = pkg_dir / "CliPkg.SchLib"
        pcb = pkg_dir / "CliPkg.PcbLib"
        status, out, err = self._run("import", "C14663", "--schlib", sch, "--pcblib", pcb, "--no-3d")
        self.assertEqual((status, err), (0, ""), out)

        pkg = _write_libpkg(pkg_dir / "CliPkg.LibPkg", ["CliPkg.SchLib", "CliPkg.PcbLib"])

        # Compile via explicit --libpkg with --json
        status, out, err = self._run("compile", "--libpkg", pkg, "--json")
        self.assertEqual((status, err), (0, ""), out)
        payload = json.loads(out)
        self.assertEqual(payload["component_count"], 1)
        self.assertEqual(payload["linked_footprint_count"], 1)
        self.assertTrue(Path(payload["intlib_path"]).is_file())

        # Compile via --schlib / --pcblib auto-discovery + custom --output + --backup
        custom_out = self.root / "Custom" / "Out.IntLib"
        status, out, err = self._run(
            "compile", "--schlib", sch, "--pcblib", pcb, "--output", custom_out, "--backup"
        )
        self.assertEqual((status, err), (0, ""), out)
        self.assertIn("Compiled CliPkg.LibPkg", out)
        self.assertTrue(custom_out.is_file())

        # Error: no arguments
        status, out, err = self._run("compile")
        self.assertEqual(status, 2)
        self.assertIn("--libpkg", err)

        # Error: no parent .LibPkg found
        orphan = self.root / "Orphan.SchLib"
        orphan.write_bytes(sch.read_bytes())
        status, out, err = self._run("compile", "--schlib", orphan)
        self.assertEqual(status, 2)
        self.assertIn("No parent .LibPkg", err)

        # Error: ambiguous multiple .LibPkg files
        _write_libpkg(pkg_dir / "CliPkg2.LibPkg", ["CliPkg.SchLib", "CliPkg.PcbLib"])
        status, out, err = self._run("compile", "--schlib", sch, "--pcblib", pcb)
        self.assertEqual(status, 2)
        self.assertIn("Multiple parent .LibPkg", err)

    def test_cli_import_with_compile_intlib_flag(self):
        pkg_dir = self.root / "AutoCompilePkg"
        pkg_dir.mkdir()
        sch = pkg_dir / "AutoCompilePkg.SchLib"
        pcb = pkg_dir / "AutoCompilePkg.PcbLib"
        pkg = _write_libpkg(pkg_dir / "AutoCompilePkg.LibPkg", ["AutoCompilePkg.SchLib", "AutoCompilePkg.PcbLib"])

        # Import new part with --compile-intlib --json -> compiles automatically
        status, out, err = self._run(
            "import", "C14663", "--schlib", sch, "--pcblib", pcb, "--no-3d", "--compile-intlib", "--json"
        )
        self.assertEqual((status, err), (0, ""), out)
        data = json.loads(out)
        self.assertEqual(data["succeeded_count"], 1)
        self.assertEqual(len(data["intlib_results"]), 1)
        compiled = data["intlib_results"][0]
        self.assertEqual(Path(compiled["libpkg_path"]), pkg.resolve())
        self.assertEqual(compiled["component_count"], 1)
        self.assertTrue(Path(compiled["intlib_path"]).is_file())

        # Import without parent .LibPkg + --compile-intlib -> succeeds gracefully
        no_pkg_dir = self.root / "NoPkg"
        status, out, err = self._run(
            "import", "C6186", "--out-dir", no_pkg_dir, "--no-3d", "--compile-intlib"
        )
        self.assertEqual((status, err), (0, ""), out)
        self.assertIn("No parent .LibPkg detected", out)

        # Import succeeds, but IntLib compile fails (e.g. locked by Altium) -> exit 1 & reports both
        lock_exc = PermissionError("Cannot replace locked IntLib")
        with patch("jlc2ad.intlib.compile_intlib", side_effect=lock_exc):
            status, out, err = self._run(
                "import", "C6186", "--schlib", sch, "--pcblib", pcb, "--no-3d", "--compile-intlib", "--json"
            )
        self.assertEqual(status, 1)
        err_payload = json.loads(out)
        self.assertEqual(err_payload["succeeded_count"], 1)
        self.assertEqual(len(err_payload["intlib_errors"]), 1)
        self.assertIn("locked", err_payload["intlib_errors"][0]["error"])


if __name__ == "__main__":
    unittest.main()
