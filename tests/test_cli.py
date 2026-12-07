"""CLI integration and input/fetch validation without network access."""

from contextlib import redirect_stderr, redirect_stdout
import ctypes
from io import BytesIO, StringIO
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from altium_monkey.altium_ole import AltiumOleWriter
from altium_monkey.altium_schlib_container import SCHLIB_V5_HEADER

from jlc2ad import cli
from jlc2ad.cli import main
from jlc2ad.fetch import fetch_part, normalize_part_id, parse_part_list
from jlc2ad.models import ImportSummary, IntLibCompileResult
from jlc2ad.style import DEFAULT_STYLE_PROFILE, load_style_profile
from test_fixtures import fixture_data, fixture_part


class InputsAndFetch(unittest.TestCase):
    def test_part_number_boundaries_and_ascii(self):
        self.assertEqual(normalize_part_id("  c25804\t"), "C25804")
        self.assertEqual(normalize_part_id("c123456789012"), "C123456789012")
        for value in ("0", "C0", "C01", "C1234567890123", "C١", "Ｃ25804", "C1 C2", None, 25804):
            with self.subTest(value=value), self.assertRaises(ValueError):
                normalize_part_id(value)

    def test_both_part_list_formats_comments_and_bom(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            txt, js = root / "items.TXT", root / "items.json"
            txt.write_text("c14663, C6186；C194919，C3001962 # C99999\n# comment\nC527477\tC54110342\n",
                           encoding="utf-8-sig")
            self.assertEqual(
                parse_part_list(txt),
                ["C14663", "C6186", "C194919", "C3001962", "C527477", "C54110342"],
            )
            for value in (["c14663", "C6186"], {"parts": ["c14663", "C6186"]}):
                js.write_text(json.dumps(value), encoding="utf-8")
                self.assertEqual(parse_part_list(js), ["C14663", "C6186"])
            for value in ({}, {"parts": "C14663"}, ["C14663", 6186], ["C0"]):
                js.write_text(json.dumps(value), encoding="utf-8")
                with self.assertRaises(ValueError):
                    parse_part_list(js)
            with self.assertRaisesRegex(ValueError, "must be"):
                parse_part_list(root / "items.csv")

    def test_style_defaults_and_validation(self):
        self.assertEqual(load_style_profile(), DEFAULT_STYLE_PROFILE)
        with TemporaryDirectory() as directory:
            path = Path(directory) / "style.json"
            path.write_text('{"font_family":"Arial","pin_font_size_pt":9,"blue_text_colors":["#123456"]}',
                            encoding="utf-8")
            style = load_style_profile(path)
            self.assertEqual((style.font_family, style.pin_font_size_pt, style.blue_text_colors),
                             ("Arial", 9, ("#123456",)))
            for invalid in ([], {"font_family": " "}, {"pin_font_size_pt": True},
                            {"pin_font_size_pt": 0}, {"blue_text_replacement": "red"},
                            {"blue_text_colors": "#123456"}, {"schema": 2},
                            {"annotation_font_sizes": "replace"}):
                path.write_text(json.dumps(invalid), encoding="utf-8")
                with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                    load_style_profile(path)

    def test_fetch_validates_component_identity_and_falls_back_for_models(self):
        fixture = fixture_data("C14663")
        component = fixture["component"]
        other = fixture_data("C6186")["component"]
        urls = []
        # The HTTP layer validates the STEP envelope. OCP validity is tested separately.
        step = b"ISO-10303-21;\nDATA;\nENDSEC;\nEND-ISO-10303-21;\n"

        def open_mock(request, *, timeout):
            url = request.full_url
            urls.append(url)
            self.assertEqual(timeout, 20)
            if "api/products" in url:
                payload = component if "easyeda.com" in url else other
                return BytesIO(json.dumps({"success": True, "result": payload}).encode())
            return BytesIO(step if "modules.easyeda.com" in url else b"<html>invalid</html>")

        with patch("jlc2ad.fetch.urlopen", side_effect=open_mock):
            part = fetch_part("c14663", retries=0)
        self.assertEqual(part.lcsc, "C14663")
        self.assertEqual(part.symbol_data, fixture["symbol"])
        self.assertEqual(part.footprint_data, fixture["footprint"])
        self.assertEqual(part.parameters, fixture["manifest"]["parameters"])
        self.assertEqual(part.source_url, "https://easyeda.com/api/products/C14663/components?version=6.4.19.5")
        self.assertEqual(len(part.models), 1)
        self.assertEqual((part.models[0].status, part.models[0].step_bytes), ("downloaded", step))
        self.assertIn(len(urls), (3, 4))
        self.assertIn("modules.easyeda.com", part.models[0].source_url)
        urls.clear()
        with patch("jlc2ad.fetch.urlopen", side_effect=open_mock):
            part = fetch_part("C14663", include_3d=False, retries=0)
        self.assertFalse(part.models)
        self.assertTrue(all("api/products" in url for url in urls))

    def test_fetch_missing_step_keeps_part_and_error_details(self):
        component = fixture_data("C14663")["component"]

        def open_mock(request, **_):
            url = request.full_url
            if "api/products" in url:
                return BytesIO(json.dumps({"result": component}).encode())
            raise HTTPError(url, 404, "missing", None, None)

        with patch("jlc2ad.fetch.urlopen", side_effect=open_mock) as opener:
            part = fetch_part("C14663", retries=2)
        self.assertEqual(opener.call_count, 3)
        self.assertEqual(part.models[0].status, "missing")
        self.assertIsNone(part.models[0].step_bytes)
        self.assertIn("404", part.models[0].error)
        self.assertIn("unavailable", part.warnings[0])

    def test_retry_on_transient_http_failure(self):
        component = fixture_data("C14663")["component"]
        failure = OSError("transient connection drop")
        response = BytesIO(json.dumps({"result": component}).encode())
        with patch("jlc2ad.fetch.urlopen", side_effect=(failure, response)) as opener:
            with patch("jlc2ad.fetch.time.sleep") as sleeper:
                part = fetch_part("C14663", include_3d=False, retries=2)
        self.assertEqual(opener.call_count, 2)
        sleeper.assert_called_once_with(0.5)
        self.assertIn("lceda.cn", part.source_url)


class CommandLine(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)

    def _fetch(self, cid, *, include_3d):
        if cid == "C13":
            raise RuntimeError("simulated network failure")
        if cid == "C14":
            part = fixture_part("C14663", include_3d=include_3d)
            part.lcsc = cid
            part.footprint_data["shape"].append("UNSUPPORTED_TEST~0")
            return part
        return fixture_part(cid, include_3d=include_3d)

    def _run(self, *args):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err), patch("jlc2ad.fetch.fetch_part", self._fetch):
            try:
                status = main(list(map(str, args)))
            except SystemExit as exc:
                status = exc.code
        return status, out.getvalue(), err.getvalue()

    @staticmethod
    def _write_duplicate_header_library(path):
        payload = f"|HEADER={SCHLIB_V5_HEADER}|CompCount=0|MinorVersion=1|minorversion=2\0".encode("ascii")
        writer = AltiumOleWriter()
        writer.add_stream("FileHeader", len(payload).to_bytes(4, "little") + payload)
        writer.write(path)

    def _await_gui_job(self, bridge, started):
        self.assertTrue(started["ok"], started)
        job_id = started["data"]["job_id"]
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            snap = bridge.get_job_status(job_id, 0)
            self.assertTrue(snap["ok"], snap)
            if snap["data"]["status"] != "running":
                return snap["data"]
            time.sleep(0.02)
        self.fail("GUI import did not finish within 10 seconds")

    def test_compile_altium_reload_options_and_reporting(self):
        pkg = self.root / "Parts.LibPkg"
        target = self.root / "Parts.IntLib"
        for flags, enabled, json_output in (
            ((), True, False),
            (("--altium-reload",), True, True),
            (("--no-altium-reload",), False, True),
        ):
            with self.subTest(flags=flags):
                backend = "altium" if enabled else "native"
                result = IntLibCompileResult(
                    str(pkg), str(target), compile_backend=backend, reloaded_in_altium=enabled,
                )
                args = ("--json",) if json_output else ()
                with patch("jlc2ad.intlib.compile_intlib", return_value=result) as compile_mock:
                    status, out, err = self._run("compile", "--libpkg", pkg, *flags, *args)
                self.assertEqual((status, err), (0, ""), out)
                compile_mock.assert_called_once_with(
                    pkg, output_path=None, backup=False, allow_duplicate_fields=True, altium_reload=enabled,
                )
                if json_output:
                    payload = json.loads(out)
                    self.assertEqual(payload["compile_backend"], backend)
                    self.assertIs(payload["reloaded_in_altium"], enabled)
                else:
                    self.assertIn("[Altium live reload]", out)

    def test_import_altium_reload_options_only_apply_when_compiling(self):
        pkg = str(self.root / "Parts.LibPkg")
        target = str(self.root / "Parts.IntLib")
        sch = str(self.root / "Parts.SchLib")
        command = ("import", "C14663", "--schlib", sch, "--no-3d")
        with (
            patch("jlc2ad.library.import_parts", return_value=ImportSummary(schlib_path=sch)),
            patch("jlc2ad.intlib.discover_libpkg", return_value=[SimpleNamespace(libpkg_path=pkg)]) as discover,
            patch("jlc2ad.intlib.compile_intlib") as compile_mock,
        ):
            status, out, err = self._run(*command, "--altium-reload")
            self.assertEqual((status, err), (0, ""), out)
            discover.assert_not_called()
            compile_mock.assert_not_called()
            for flags, enabled, json_output in (
                ((), True, False),
                (("--altium-reload",), True, True),
                (("--no-altium-reload",), False, True),
            ):
                with self.subTest(flags=flags):
                    backend = "altium" if enabled else "native"
                    compile_mock.reset_mock()
                    compile_mock.return_value = IntLibCompileResult(
                        pkg, target, compile_backend=backend, reloaded_in_altium=enabled,
                    )
                    args = ("--json",) if json_output else ()
                    status, out, err = self._run(*command, "--compile-intlib", *flags, *args)
                    self.assertEqual((status, err), (0, ""), out)
                    compile_mock.assert_called_once_with(
                        pkg, backup=False, allow_duplicate_fields=True, altium_reload=enabled,
                    )
                    if json_output:
                        payload, = json.loads(out)["intlib_results"]
                        self.assertEqual(payload["compile_backend"], backend)
                        self.assertIs(payload["reloaded_in_altium"], enabled)
                    else:
                        self.assertIn("[Altium live reload]", out)

    def test_json_import_inspect_list_and_human_outputs(self):
        file = self.root / "parts.json"
        file.write_text('{"parts":["c14663"]}', encoding="utf-8")
        folder = self.root / "输出"
        sch, pcb = folder / "jlc2ad.SchLib", folder / "jlc2ad.PcbLib"
        options = ("--schlib", sch, "--pcblib", pcb)
        status, out, err = self._run("import", "--list", file, "--out-dir", folder, "--no-3d", "--json")
        self.assertEqual((status, err), (0, ""), out)
        self.assertEqual(json.loads(out)["outcomes"][0]["symbol_action"], "added")
        style_file = self.root / "style.json"
        style_file.write_text('{"font_family":"Arial","pin_font_size_pt":9}', encoding="utf-8")
        status, out, err = self._run("inspect", "--parts-file", file, "--style-config", style_file, "--no-3d", "--json")
        self.assertEqual((status, err), (0, ""), out)
        self.assertTrue(json.loads(out)[0]["convertible"])
        status, out, err = self._run("import", "C14663", *options, "--no-3d")
        self.assertEqual((status, err), (0, ""))
        self.assertIn("1 skipped", out)
        status, out, err = self._run("inspect", "C14663", "--json", "--no-3d")
        self.assertEqual((status, err), (0, ""))
        self.assertEqual(json.loads(out)[0]["comment"], "100nF")
        status, out, err = self._run("inspect", "C14663", "--no-3d")
        self.assertEqual((status, err), (0, ""))
        self.assertIn("2 pins, 2 pads", out)
        status, out, err = self._run("list", *options, "--json")
        self.assertEqual((status, err), (0, ""))
        self.assertEqual(json.loads(out)["symbol_count"], 1)
        self.assertEqual(json.loads(out)["warnings"], [])
        status, out, err = self._run("list", *options)
        self.assertEqual((status, err), (0, ""))
        self.assertIn("CC0603KRX7R9BB104", out)

    def test_import_and_list_duplicate_field_flags(self):
        sch = self.root / "Legacy.SchLib"
        self._write_duplicate_header_library(sch)
        original = sch.read_bytes()
        for command in (("import", "C14663", "--no-3d"), ("list",)):
            with self.subTest(command=command):
                status, out, err = self._run(*command, "--schlib", sch, "--no-allow-dup-fields")
                self.assertEqual((status, out), (2, ""), err)
                for detail in (sch.name, "FileHeader", "--no-allow-dup-fields"):
                    self.assertIn(detail, err)
                self.assertEqual(sch.read_bytes(), original)

        for flag in ((), ("--allow-dup-fields",)):
            with self.subTest(flag=flag):
                sch.write_bytes(original)
                status, out, err = self._run("list", "--schlib", sch, *flag)
                self.assertEqual((status, err), (0, ""), out)
                self.assertIn("Warning", out)
                self.assertIn("FileHeader", out)
                self.assertIn("minorversion", out.casefold())
                self.assertEqual(sch.read_bytes(), original)
                status, out, err = self._run("list", "--schlib", sch, "--json", *flag)
                self.assertEqual((status, err), (0, ""), out)
                self.assertTrue(any("FileHeader" in warning for warning in json.loads(out)["warnings"]))

                status, out, err = self._run("import", "C14663", "--schlib", sch, "--no-3d", "--json", *flag)
                self.assertEqual((status, err), (0, ""), out)
                outcome = json.loads(out)["outcomes"][0]
                self.assertEqual(outcome["symbol_action"], "added")
                self.assertTrue(any("FileHeader" in warning for warning in outcome["warnings"]))
                status, out, err = self._run("list", "--schlib", sch, "--no-allow-dup-fields", "--json")
                self.assertEqual((status, err), (0, ""), out)
                self.assertEqual(json.loads(out)["warnings"], [])

    def test_partial_failures_preserve_good_parts_and_set_status_one(self):
        status, out, err = self._run("import", "C13", "C14", "C14663", "--out-dir", self.root, "--json", "--no-3d")
        self.assertEqual((status, err), (1, ""))
        results = json.loads(out)
        self.assertEqual(results["failed_count"], 2)
        self.assertEqual(results["succeeded_count"], 1)
        self.assertIn("simulated network failure", results["outcomes"][0]["error"])
        self.assertTrue(results["outcomes"][1]["blockers"])
        self.assertEqual({file.name for file in self.root.iterdir()}, {"jlc2ad.SchLib", "jlc2ad.PcbLib"})
        self.assertEqual(self._run("inspect", "C13", "--json")[0], 1)
        self.assertEqual(self._run("import", "C30170178", "--out-dir", self.root, "--require-3d")[0], 1)

    def test_invalid_arguments_and_fatal_errors_exit_two(self):
        sch = self.root / "does-not-exist.SchLib"
        invalid = (
            ("import", "C0", "--out-dir", self.root),
            ("import", "C14663"),
            ("import", "C14663", "--out-dir", self.root, "--schlib", sch),
            ("import", "C14663", "--schlib", sch, "--per-part"),
            ("import", "C14663", "--schlib", sch, "--on-conflict", "unknown"),
            ("inspect",),
            ("list",),
            ("list", "--schlib", sch),
        )
        for args in invalid:
            with self.subTest(args=args):
                status, out, err = self._run(*args)
                self.assertEqual(status, 2)
                self.assertEqual(out, "")
                self.assertTrue(err)

    def test_root_help_and_version(self):
        status, out, err = self._run("--help")
        self.assertEqual((status, err), (0, ""))
        for command in ("search", "import", "inspect", "list"):
            self.assertIn(command, out)
        self.assertEqual(self._run("--version"), (0, "jlc2ad 1.3.2\n", ""))

    def test_search_command_human_json_and_errors(self):
        from jlc2ad.models import SearchItem, SearchResult

        fake = SearchResult(
            query="BMI088",
            page=1,
            page_size=20,
            total_count=1,
            source_host="pro.lceda.cn",
            items=[
                SearchItem(
                    lcsc="C194919",
                    manufacturer_part="BMI088",
                    title="BMI088",
                    manufacturer="Bosch",
                    footprint="LGA-16(3x4.5)",
                    part_class="Extended Part",
                    has_3d=True,
                )
            ],
        )
        with patch("jlc2ad.search.search_parts", return_value=fake) as mocked:
            status, out, err = self._run("search", "BMI088", "--limit", "5", "--json")
            self.assertEqual((status, err), (0, ""))
            payload = json.loads(out)
            self.assertEqual(payload["items"][0]["lcsc"], "C194919")
            mocked.assert_called_once_with("BMI088", page=1, page_size=5)

            status, out, err = self._run("search", "0603", "100nF")
            self.assertEqual((status, err), (0, ""))
            self.assertIn("C194919", out)
            self.assertIn("BMI088", out)

        status, out, err = self._run("search")
        self.assertEqual(status, 2)
        self.assertEqual(out, "")
        self.assertTrue(err)

    def test_explicit_empty_args_print_help_without_launching_gui(self):
        out, err = StringIO(), StringIO()
        with (
            redirect_stdout(out),
            redirect_stderr(err),
            patch.object(sys, "argv", ["jlc2ad.exe"]),
            patch.object(cli, "_is_standalone_windows_console", return_value=True) as standalone,
            patch.object(cli, "_launch_gui") as launch_gui,
        ):
            self.assertEqual(main([]), 2)
        self.assertEqual(out.getvalue(), "")
        self.assertIn("usage: jlc2ad", err.getvalue())
        self.assertEqual(
            err.getvalue().splitlines()[-1],
            "Tip: run jlc2ad-gui.exe for desktop UI, or pass search / import / inspect / list.",
        )
        standalone.assert_not_called()
        launch_gui.assert_not_called()

    def test_no_process_args_in_standalone_console_launch_gui(self):
        with (
            patch.object(sys, "argv", ["jlc2ad.exe"]),
            patch.object(cli, "_is_standalone_windows_console", return_value=True) as standalone,
            patch.object(cli, "_launch_gui", return_value=0) as launch_gui,
        ):
            self.assertEqual(main(), 0)
        standalone.assert_called_once_with()
        launch_gui.assert_called_once_with()

    def test_frozen_gui_launcher_starts_detached_sibling(self):
        cli_exe = self.root / "jlc2ad.exe"
        gui_exe = cli_exe.with_name("jlc2ad-gui.exe")
        gui_exe.touch()
        with (
            patch.object(sys, "frozen", True, create=True),
            patch.object(sys, "executable", str(cli_exe)),
            patch.object(subprocess, "DETACHED_PROCESS", 0x00000008, create=True),
            patch.object(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200, create=True),
            patch.object(subprocess, "Popen") as popen,
        ):
            self.assertEqual(cli._launch_gui(), 0)
            popen.assert_called_once_with(
                [str(gui_exe)],
                creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP,
                close_fds=True,
            )

    def test_standalone_windows_console_requires_ttys_and_one_process(self):
        for stdin_tty, stdout_tty, count, expected in (
            (False, True, 1, False),
            (True, False, 1, False),
            (True, True, 2, False),
            (True, True, 1, True),
        ):
            with self.subTest(stdin_tty=stdin_tty, stdout_tty=stdout_tty, count=count):
                get_processes = Mock(return_value=count)
                windll = SimpleNamespace(kernel32=SimpleNamespace(GetConsoleProcessList=get_processes))
                with (
                    patch.object(cli, "os", SimpleNamespace(name="nt")),
                    patch.object(sys, "stdin", SimpleNamespace(isatty=lambda: stdin_tty)),
                    patch.object(sys, "stdout", SimpleNamespace(isatty=lambda: stdout_tty)),
                    patch.object(ctypes, "windll", windll, create=True),
                ):
                    standalone = cli._is_standalone_windows_console()
                self.assertIs(standalone, expected)
                if stdin_tty and stdout_tty:
                    get_processes.assert_called_once()
                    buffer, size = get_processes.call_args.args
                    self.assertIsInstance(buffer, ctypes.c_uint32 * 4)
                    self.assertEqual(size, 4)
                else:
                    get_processes.assert_not_called()

    def test_gui_self_test(self):
        process = subprocess.run([sys.executable, "-m", "jlc2ad.gui", "--self-test"],
                                 cwd=Path(__file__).resolve().parents[1], capture_output=True,
                                 text=True, encoding="utf-8", errors="replace", timeout=30)
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)

    def test_gui_bridge_import_and_list_invoke_library_api(self):
        from jlc2ad.gui import WorkbenchApi

        bridge = WorkbenchApi()
        parsed = bridge.parse_parts("C14663，C6186 # 批量")
        self.assertTrue(parsed["ok"])
        self.assertEqual(parsed["data"], ["C14663", "C6186"])

        sch = self.root / "GuiTarget.SchLib"
        pcb = self.root / "GuiTarget.PcbLib"
        with patch("jlc2ad.fetch.fetch_part", self._fetch):
            started = bridge.start_import({
                "part_ids": parsed["data"],
                "mode": "library",
                "schlib_path": str(sch),
                "pcblib_path": str(pcb),
                "embed_3d": False,
            })
            final = self._await_gui_job(bridge, started)
            self.assertEqual(final["status"], "done", final)
            self.assertEqual(final["result"]["succeeded_count"], 2)
            self.assertTrue(sch.is_file() and pcb.is_file())

            listed = bridge.list_targets({
                "mode": "library",
                "schlib_path": str(sch),
                "pcblib_path": str(pcb),
            })
            self.assertTrue(listed["ok"], listed)
            self.assertEqual(listed["data"][0]["symbol_count"], 2)
            self.assertEqual(listed["data"][0]["footprint_count"], 2)

    def test_gui_bridge_forwards_duplicate_field_option_and_warnings(self):
        from jlc2ad.gui import WorkbenchApi

        bridge = WorkbenchApi()
        direct = self.root / "Legacy.SchLib"
        for path in (direct, self.root / "jlc2ad.SchLib", self.root / "C14663.SchLib"):
            self._write_duplicate_header_library(path)

        for options in ({"schlib_path": str(direct)}, {"mode": "directory", "out_dir": str(self.root)},
                        {"mode": "directory", "out_dir": str(self.root), "per_part": True}):
            with self.subTest(options=options):
                strict = bridge.list_targets({**options, "allow_duplicate_fields": False})
                self.assertFalse(strict["ok"], strict)
                self.assertIn("FileHeader", strict["error"])
                listed = bridge.list_targets(options)
                self.assertTrue(listed["ok"], listed)
                self.assertTrue(any("FileHeader" in warning for warning in listed["data"][0]["warnings"]))

        options = {"part_ids": ["C14663"], "schlib_path": str(direct), "embed_3d": False}
        with patch("jlc2ad.fetch.fetch_part", self._fetch):
            strict = self._await_gui_job(bridge, bridge.start_import({**options, "allow_duplicate_fields": False}))
            self.assertEqual(strict["status"], "error", strict)
            self.assertIn("FileHeader", strict["error"])
            final = self._await_gui_job(bridge, bridge.start_import(options))
        self.assertEqual(final["status"], "done", final)
        self.assertEqual(final["result"]["succeeded_count"], 1)
        self.assertTrue(any("FileHeader" in warning for warning in final["events"][0]["warnings"]))

    def test_gui_bridge_pick_file_validates_filters_and_all_kinds(self):
        import webview
        from webview.util import parse_file_type

        from jlc2ad.gui import WorkbenchApi

        calls = []
        next_result = [None]
        next_error = [None]

        class ValidatingFakeWindow:
            def create_file_dialog(
                self,
                dialog_type=webview.FileDialog.OPEN,
                directory="",
                allow_multiple=False,
                save_filename="",
                file_types=(),
            ):
                # Enforce the exact pywebview filter parser used by Window.create_file_dialog.
                for item in file_types:
                    parse_file_type(item)
                calls.append({
                    "dialog_type": dialog_type,
                    "directory": directory,
                    "allow_multiple": allow_multiple,
                    "save_filename": save_filename,
                    "file_types": tuple(file_types),
                })
                if next_error[0] is not None:
                    err = next_error[0]
                    next_error[0] = None
                    raise err
                return next_result[0]

        bridge = WorkbenchApi()
        unready = bridge.pick_file("schlib", "", False)
        self.assertFalse(unready["ok"])
        self.assertIn("窗口未就绪", unready["error"])

        bridge.attach_window(ValidatingFakeWindow())

        # 1) schlib / pcblib: OPEN and SAVE with filter validation, default filename, suffix completion & cancel.
        for kind, ext, type_name in (
            ("schlib", ".SchLib", "SchLib"),
            ("pcblib", ".PcbLib", "PcbLib"),
        ):
            with self.subTest(kind=kind):
                existing = self.root / f"Existing{ext}"
                existing.write_bytes(b"")

                # Open existing library
                next_result[0] = (str(existing),)
                opened = bridge.pick_file(kind, str(existing), False)
                self.assertEqual(opened, {"ok": True, "data": str(existing)})
                self.assertEqual(calls[-1]["dialog_type"], webview.FileDialog.OPEN)
                self.assertEqual(calls[-1]["directory"], str(self.root))
                self.assertEqual(calls[-1]["save_filename"], "")
                self.assertEqual(
                    calls[-1]["file_types"],
                    (f"Altium {type_name} (*{ext})", "所有文件 (*.*)"),
                )

                # Save new library (empty current -> default Library.<ext>, missing suffix gets appended)
                raw_target = str(self.root / "CreatedLib")
                next_result[0] = (raw_target,)
                created = bridge.pick_file(kind, "", True)
                self.assertEqual(created, {"ok": True, "data": raw_target + ext})
                self.assertEqual(calls[-1]["dialog_type"], webview.FileDialog.SAVE)
                self.assertEqual(calls[-1]["directory"], "")
                self.assertEqual(calls[-1]["save_filename"], f"Library{ext}")

                # Save with existing filename preserves name and avoids double suffix (case-insensitive)
                lower_target = str(self.root / f"Custom{ext.lower()}")
                next_result[0] = (lower_target,)
                created_existing = bridge.pick_file(kind, f'"{existing}"', True)
                self.assertEqual(created_existing, {"ok": True, "data": lower_target})
                self.assertEqual(calls[-1]["directory"], str(self.root))
                self.assertEqual(calls[-1]["save_filename"], existing.name)

                # Cancel returns ok=True, data=None
                next_result[0] = None
                cancelled = bridge.pick_file(kind, "", False)
                self.assertEqual(cancelled, {"ok": True, "data": None})

        # 2) directory: FOLDER dialog
        sub_dir = self.root / "out_folder"
        sub_dir.mkdir()
        next_result[0] = (str(sub_dir),)
        picked_dir = bridge.pick_file("directory", str(sub_dir), False)
        self.assertEqual(picked_dir, {"ok": True, "data": str(sub_dir)})
        self.assertEqual(calls[-1]["dialog_type"], webview.FileDialog.FOLDER)
        self.assertEqual(calls[-1]["directory"], str(sub_dir))

        next_result[0] = None
        self.assertEqual(bridge.pick_file("directory", "", False), {"ok": True, "data": None})

        # 3) parts_file: OPEN dialog + deduplicated part parsing
        parts_txt = self.root / "bom.txt"
        parts_txt.write_text("c14663, C6186, C14663\n", encoding="utf-8")
        next_result[0] = (str(parts_txt),)
        picked_parts = bridge.pick_file("parts_file", str(self.root), False)
        self.assertEqual(
            picked_parts,
            {"ok": True, "data": {"path": str(parts_txt), "parts": ["C14663", "C6186"]}},
        )
        self.assertEqual(calls[-1]["dialog_type"], webview.FileDialog.OPEN)
        self.assertEqual(calls[-1]["file_types"], ("器件清单 (*.txt;*.json)", "所有文件 (*.*)"))

        next_result[0] = None
        self.assertEqual(bridge.pick_file("parts_file", "", False), {"ok": True, "data": None})

        # 4) Invalid path syntax in current falls back cleanly instead of breaking dialog invocation
        next_result[0] = (str(self.root / "Recovered.SchLib"),)
        recovered = bridge.pick_file("schlib", "C:\\bad*dir\\file.SchLib", False)
        self.assertEqual(recovered, {"ok": True, "data": str(self.root / "Recovered.SchLib")})
        self.assertEqual(calls[-1]["directory"], "")

        next_result[0] = (str(self.root / "SafeNew.SchLib"),)
        safe_new = bridge.pick_file("schlib", str(self.root / "bad*name?.SchLib"), True)
        self.assertEqual(safe_new, {"ok": True, "data": str(self.root / "SafeNew.SchLib")})
        self.assertEqual(calls[-1]["directory"], str(self.root))
        self.assertEqual(calls[-1]["save_filename"], "Library.SchLib")

        # 5) Unsupported kind and underlying dialog error surface ok=False with error text
        bad_kind = bridge.pick_file("unknown_kind", "", False)
        self.assertFalse(bad_kind["ok"])
        self.assertIn("unknown_kind", bad_kind["error"])

        next_error[0] = RuntimeError("dialog boom")
        failed = bridge.pick_file("schlib", "", False)
        self.assertEqual(failed, {"ok": False, "error": "dialog boom"})

    def test_gui_webview_picker_surfaces_errors_and_applies_selection(self):
        script = r"""
import sys, time
import webview
from jlc2ad.gui import WorkbenchApi, _web_dir

api = WorkbenchApi()
result = {"ok": False, "error": None}

def inspect_ui(window):
    try:
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            if window.evaluate_js("Boolean(window.__jlc2adReady)"):
                break
            time.sleep(0.05)
        else:
            raise RuntimeError("UI did not become ready")

        window.evaluate_js(r'''
            (() => {
              window.__pickCalls = [];
              window.__changeEvents = 0;
              document.getElementById("path-schlib").addEventListener("change", () => {
                window.__changeEvents += 1;
              });
              window.pywebview.api.pick_file = async (kind, current, createNew) => {
                window.__pickCalls.push({ kind, current, createNew });
                if (kind === "schlib" && !createNew) {
                  return { ok: true, data: "C:\\demo\\Picked.SchLib" };
                }
                if (kind === "pcblib" && createNew) {
                  return { ok: false, error: "模拟选择器错误" };
                }
                throw new Error("模拟桥接异常");
              };
            })();
        ''')

        # 1) Successful pick populates input, emits change, keeps drawer collapsed.
        window.evaluate_js('''document.querySelector('button[data-pick="schlib"][data-new="false"]').click()''')
        time.sleep(0.15)
        sch_val = window.evaluate_js('document.getElementById("path-schlib").value')
        chg_cnt = window.evaluate_js('window.__changeEvents')
        collapsed_after_ok = window.evaluate_js('document.getElementById("bottom-drawer").classList.contains("collapsed")')
        assert sch_val == "C:\\demo\\Picked.SchLib", repr(sch_val)
        assert chg_cnt == 1, chg_cnt
        assert collapsed_after_ok is True, collapsed_after_ok

        # 2) ok=False response surfaces in logs, status line, and expands bottom drawer.
        window.evaluate_js('''document.querySelector('button[data-pick="pcblib"][data-new="true"]').click()''')
        time.sleep(0.15)
        collapsed_after_err = window.evaluate_js('document.getElementById("bottom-drawer").classList.contains("collapsed")')
        status_err = window.evaluate_js('document.getElementById("status-line").textContent')
        logs_err = window.evaluate_js('document.getElementById("log-output").textContent')
        assert collapsed_after_err is False, collapsed_after_err
        assert "模拟选择器错误" in status_err, repr(status_err)
        assert "模拟选择器错误" in logs_err, repr(logs_err)

        # 3) Rejected promise also surfaces cleanly instead of failing silently.
        window.evaluate_js('''document.querySelector('button[data-pick="schlib"][data-new="true"]').click()''')
        time.sleep(0.15)
        status_rej = window.evaluate_js('document.getElementById("status-line").textContent')
        logs_rej = window.evaluate_js('document.getElementById("log-output").textContent')
        assert "模拟桥接异常" in status_rej, repr(status_rej)
        assert "模拟桥接异常" in logs_rej, repr(logs_rej)

        result["ok"] = True
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        window.destroy()

window = webview.create_window(
    "jlc2ad-picker-ui-test",
    url=str(_web_dir() / "index.html"),
    js_api=api,
    width=1280,
    height=800,
    hidden=True,
    background_color="#0f1117",
)
api.attach_window(window)
try:
    webview.start(inspect_ui, window, gui="edgechromium")
finally:
    api.close()
if not result["ok"]:
    print(result["error"], file=sys.stderr)
    raise SystemExit(1)
"""
        process = subprocess.run(
            [sys.executable, "-c", script],
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)

    def test_gui_bridge_refresh_reuses_3d_preload_and_close_shuts_down_pools(self):
        from concurrent.futures import Future
        from jlc2ad import gui
        from jlc2ad.gui import WorkbenchApi
        from jlc2ad.models import FetchedModel, PartPreview, PreviewModel3D

        api = WorkbenchApi()
        part = fixture_part("C14663", include_3d=False)
        fake_preview = PartPreview(
            lcsc="C14663",
            design_item_id="CC0603KRX7R9BB104",
            title="100nF",
            footprint_name="C0603",
            has_3d_model=True,
            schematic_svg="<svg viewBox='0 0 10 10'></svg>",
            footprint_svg="<svg viewBox='0 0 10 10'></svg>",
        )
        fake_mesh = PreviewModel3D(
            bounds_mm=[0.0, 0.0, 0.0, 1.0, 1.0, 1.0],
            vertices=[0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 0.0],
            triangles=[0, 1, 2],
            triangle_count=1,
        )
        fake_model = FetchedModel(uuid="u1", source_transform={}, status="downloaded", obj_bytes=b"v 0 0 0\n")

        try:
            with (
                patch("jlc2ad.fetch.fetch_part", return_value=part),
                patch("jlc2ad.fetch.extract_model_refs", return_value=[("u1", {})]),
                patch("jlc2ad.fetch.fetch_preview_models", return_value=([fake_model], [])) as fetch_3d,
                patch("jlc2ad.gui.render_part_preview_2d_with_overlay", return_value=(fake_preview, [], [])),
                patch("jlc2ad.gui.render_part_preview_3d", return_value=(fake_mesh, 1, [])) as render_3d,
            ):
                resp_2d = api.preview_part_2d("C14663", restyle=True, preload_3d=True, force_refresh=True)
                self.assertTrue(resp_2d["ok"], resp_2d)
                resp_3d = api.preview_part_3d("C14663", force_refresh=False)
                self.assertTrue(resp_3d["ok"], resp_3d)
                # Refreshing 2D already triggered a fresh 3D preload; stage 2 reuses it without a 2nd download.
                self.assertEqual(fetch_3d.call_count, 1)
                self.assertIsNotNone(render_3d.call_args.kwargs["models"])
                self.assertNotIn("C14663", api._inflight_3d)

                # Direct force_refresh=True pops any stale inflight 3D future instead of leaking it.
                stale_future = Future()
                api._inflight_3d["C14663"] = stale_future
                resp_3d_forced = api.preview_part_3d("C14663", force_refresh=True)
                self.assertTrue(resp_3d_forced["ok"], resp_3d_forced)
                self.assertNotIn("C14663", api._inflight_3d)
                self.assertIsNone(render_3d.call_args.kwargs["models"])
        finally:
            api.close()

        # L6: close() shuts down both pools and is idempotent; main() always calls close() on exit.
        self.assertTrue(api._preview_pool._shutdown)
        self.assertTrue(api._step_prefetch_pool._shutdown)
        api.close()

        closed = []

        class FakeApi(WorkbenchApi):
            def close(self):
                closed.append(True)
                super().close()

        fake_webview = SimpleNamespace(
            create_window=Mock(return_value=object()),
            start=Mock(side_effect=RuntimeError("boom")),
        )
        with (
            patch.dict(sys.modules, {"webview": fake_webview}),
            patch.object(gui, "WorkbenchApi", FakeApi),
        ):
            with self.assertRaisesRegex(RuntimeError, "boom"):
                gui.main([])
        self.assertEqual(closed, [True])

    def test_gui_webview_regressions_busy_search_tabs_badge_and_styles(self):
        script = r"""
import sys, time
import webview
from jlc2ad.gui import WorkbenchApi, _web_dir

api = WorkbenchApi()
result = {"ok": False, "error": None}

def inspect_ui(window):
    try:
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            if window.evaluate_js("Boolean(window.__jlc2adReady)"):
                break
            time.sleep(0.05)
        else:
            raise RuntimeError("UI did not become ready")

        # 1) M6: color-scheme and fixed-stage placeholder contrast across dark/light themes.
        dark_scheme = window.evaluate_js('getComputedStyle(document.documentElement).colorScheme')
        assert "dark" in dark_scheme, repr(dark_scheme)
        window.evaluate_js('document.getElementById("viewport-stage").classList.add("mode-schematic")')
        sch_title_dark = window.evaluate_js('getComputedStyle(document.querySelector(".placeholder-title")).color')
        assert sch_title_dark == "rgb(15, 23, 42)", repr(sch_title_dark)

        window.evaluate_js('document.getElementById("theme-toggle").click()')
        light_scheme = window.evaluate_js('getComputedStyle(document.documentElement).colorScheme')
        assert "light" in light_scheme, repr(light_scheme)
        window.evaluate_js('''
            const st = document.getElementById("viewport-stage");
            st.classList.remove("mode-schematic");
            st.classList.add("mode-model3d");
        ''')
        m3d_title_light = window.evaluate_js('getComputedStyle(document.querySelector(".placeholder-title")).color')
        assert m3d_title_light == "rgb(230, 235, 245)", repr(m3d_title_light)
        window.evaluate_js('document.getElementById("theme-toggle").click()')

        # 2) H3: rejected start_import / start_inspect promises reset busy state cleanly.
        window.evaluate_js(r'''
            (() => {
              window.pywebview.api.parse_parts = async () => ({ ok: true, data: ["C14663"] });
              window.pywebview.api.start_import = async () => { throw new Error("导入桥接异常"); };
              window.pywebview.api.start_inspect = async () => { throw new Error("预检桥接异常"); };
              window.pywebview.api.preview_part_2d = async (cid, restyle, include3d, forceRefresh) => {
                window.__pv2dCalls = (window.__pv2dCalls || []);
                window.__pv2dCalls.push({ cid, forceRefresh });
                if (window.__hold2d) {
                  return await new Promise((resolve) => { window.__release2d = resolve; });
                }
                return {
                  ok: true,
                  data: {
                    lcsc: cid,
                    design_item_id: cid,
                    title: cid,
                    convertible: true,
                    has_3d_model: true,
                    model_3d: null,
                    blockers: [],
                    warnings: [],
                    footprint_layers: [],
                    schematic_svg: '<svg viewBox="0 0 10 10"><rect width="10" height="10"/></svg>',
                    footprint_svg: '<svg viewBox="0 0 10 10"><rect width="10" height="10"/></svg>',
                  },
                };
              };
              window.pywebview.api.preview_part_3d = async (cid, forceRefresh) => {
                window.__pv3dCalls = (window.__pv3dCalls || []);
                window.__pv3dCalls.push({ cid, forceRefresh });
                return {
                  ok: true,
                  data: {
                    lcsc: cid,
                    embedded_model_count: 1,
                    warnings: [],
                    model_3d: {
                      vertices: [0,0,0, 2,0,0, 0,2,1],
                      triangles: [0,1,2],
                      bounds_mm: [0,0,0, 2,2,1],
                      triangle_count: 1,
                      pad_outlines_mm: [
                        { corners_mm: [[0,0],[1,0],[1,1],[0,1]] },
                        { corners_mm: [[2,0],[3,0],[3,1],[2,1]] },
                      ],
                      silkscreen_lines_mm: [0,0,2,0, 2,0,2,2],
                    },
                  },
                };
              };
              document.getElementById("batch-input").value = "C14663";
              document.getElementById("batch-add-btn").click();
            })();
        ''')
        time.sleep(0.2)
        window.evaluate_js('document.getElementById("run-import-btn").click()')
        time.sleep(0.15)
        assert window.evaluate_js('document.getElementById("run-import-btn").disabled') is False
        assert "导入桥接异常" in window.evaluate_js('document.getElementById("log-output").textContent')

        window.evaluate_js('document.getElementById("run-inspect-btn").click()')
        time.sleep(0.15)
        assert window.evaluate_js('document.getElementById("run-inspect-btn").disabled') is False
        assert "预检桥接异常" in window.evaluate_js('document.getElementById("log-output").textContent')
        # B5: .log-line preserves newline formatting from multi-line compile errors.
        log_ws = window.evaluate_js('getComputedStyle(document.querySelector("#log-output .log-line")).whiteSpace')
        assert log_ws == "pre-wrap", repr(log_ws)

        # 3) L1: clicking refresh sends forceRefresh=true to 2D and forceRefresh=false to 3D.
        window.evaluate_js('window.__pv2dCalls = []; window.__pv3dCalls = []; document.getElementById("pv-refresh-btn").click()')
        time.sleep(0.2)
        pv2d = window.evaluate_js('window.__pv2dCalls')
        pv3d = window.evaluate_js('window.__pv3dCalls')
        assert pv2d and pv2d[-1]["forceRefresh"] is True, pv2d
        assert pv3d and pv3d[-1]["forceRefresh"] is False, pv3d

        # 4) M7: switch to 3D tab with pads > mesh verts, verify canvas renders without WebGL error.
        window.evaluate_js('''document.querySelector('button[data-view-tab="model3d"]').click()''')
        time.sleep(0.15)
        gl_err = window.evaluate_js('''
            (() => {
              const c = document.getElementById("canvas-3d");
              const g = c.getContext("webgl");
              return g ? g.getError() : 0;
            })()
        ''')
        assert gl_err == 0, gl_err

        # 5) M8 (part 1): switching to 3D tab while a new 2D load is pending keeps spinner visible.
        window.evaluate_js('''
            window.__hold2d = true;
            document.getElementById("pv-refresh-btn").click();
        ''')
        time.sleep(0.1)
        window.evaluate_js('''document.querySelector('button[data-view-tab="model3d"]').click()''')
        time.sleep(0.05)
        loading_hidden = window.evaluate_js('document.getElementById("stage-loading").classList.contains("hidden")')
        assert loading_hidden is False, "stage-loading should stay visible during pending 2D preview"
        window.evaluate_js('''
            window.__hold2d = false;
            window.__release2d({
              ok: true,
              data: {
                lcsc: "C14663", design_item_id: "C14663", title: "C14663",
                convertible: true, has_3d_model: false, model_3d: null,
                blockers: [], warnings: [], footprint_layers: [],
                schematic_svg: '<svg viewBox="0 0 10 10"></svg>',
                footprint_svg: '<svg viewBox="0 0 10 10"></svg>',
              },
            });
        ''')
        time.sleep(0.15)
        assert window.evaluate_js('document.getElementById("stage-loading").classList.contains("hidden")') is True

        # 6) M5: stale search response must not overwrite newer search results.
        window.evaluate_js(r'''
            (() => {
              window.__slowSearchResolve = null;
              window.pywebview.api.search_parts = async (query) => {
                if (query === "SLOW_QUERY") {
                  return await new Promise((resolve) => { window.__slowSearchResolve = resolve; });
                }
                return {
                  ok: true,
                  data: {
                    total_count: 2,
                    source_host: "fast.host",
                    items: [
                      { lcsc: "C111", manufacturer_part: "FAST_A", footprint: "0603", has_3d: false },
                      { lcsc: "C222", manufacturer_part: "FAST_B", footprint: "0603", has_3d: false },
                    ],
                  },
                };
              };
              document.getElementById("search-input").value = "SLOW_QUERY";
              document.getElementById("search-form").dispatchEvent(new Event("submit", { cancelable: true }));
              document.getElementById("search-input").value = "FAST_QUERY";
              document.getElementById("search-form").dispatchEvent(new Event("submit", { cancelable: true }));
            })();
        ''')
        time.sleep(0.15)
        window.evaluate_js('''
            window.__slowSearchResolve({
              ok: true,
              data: {
                total_count: 1,
                source_host: "slow.host",
                items: [{ lcsc: "C999", manufacturer_part: "STALE_PART", footprint: "0805", has_3d: false }],
              },
            });
        ''')
        time.sleep(0.15)
        search_text = window.evaluate_js('document.getElementById("search-results").textContent')
        assert "FAST_A" in search_text and "STALE_PART" not in search_text, repr(search_text)
        assert window.evaluate_js('document.getElementById("search-submit").disabled') is False

        # 7) L7: PcbLib-only target inventory shows footprint count in inv-badge instead of 0.
        window.evaluate_js('''
            window.pywebview.api.list_targets = async () => ({
              ok: true,
              data: [{
                schlib_path: null,
                pcblib_path: "C:\\\\demo\\\\Only.PcbLib",
                symbol_count: 0,
                footprint_count: 3,
                embedded_model_count: 2,
                symbols: [],
                footprints: [
                  { name: "FP1", pad_count: 2, body_count: 1 },
                  { name: "FP2", pad_count: 4, body_count: 1 },
                  { name: "FP3", pad_count: 8, body_count: 0 },
                ],
                warnings: [],
              }],
            });
            document.getElementById("run-list-btn").click();
        ''')
        time.sleep(0.15)
        assert window.evaluate_js('document.getElementById("inv-badge").textContent') == "3"

        # 8) M8 (part 2): starting a second job within 900ms cancels the first job's progress hide timer.
        window.evaluate_js('''
            (() => {
              let nextJob = 0;
              window.__job2Running = true;
              window.__progressRestart = { secondPolls: 0, visibleAfterDeadline: null };
              window.pywebview.api.start_inspect = async () => {
                nextJob += 1;
                return { ok: true, data: { job_id: "job-" + nextJob, total: 1 } };
              };
              window.pywebview.api.get_job_status = async (jobId) => {
                if (jobId === "job-1") {
                  return {
                    ok: true,
                    data: {
                      id: jobId, kind: "inspect", status: "done",
                      total: 1, completed: 1, cursor: 0, events: [], result: [], error: null,
                    },
                  };
                }
                window.__progressRestart.secondPolls += 1;
                return {
                  ok: true,
                  data: {
                    id: jobId, kind: "inspect", status: window.__job2Running ? "running" : "done",
                    total: 1, completed: 0, cursor: 0, events: [], result: [], error: null,
                  },
                };
              };
              const inspect = document.getElementById("run-inspect-btn");
              const progress = document.getElementById("job-progress-wrap");
              const firstFinished = new MutationObserver(() => {
                if (inspect.disabled || !document.getElementById("status-line").textContent.startsWith("预检完成")) {
                  return;
                }
                firstFinished.disconnect();
                inspect.click();
                // Observe progress after job 1's hide timer would have fired.
                setTimeout(() => {
                  window.__progressRestart.visibleAfterDeadline = !progress.classList.contains("hidden");
                }, 1000);
              });
              firstFinished.observe(inspect, { attributes: true, attributeFilter: ["disabled"] });
              inspect.click();
            })();
        ''')
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            restart = window.evaluate_js('window.__progressRestart')
            if restart["secondPolls"] > 0 and restart["visibleAfterDeadline"] is not None:
                break
            time.sleep(0.05)
        else:
            raise AssertionError(f"Second inspect job did not start or the progress check did not run: {restart}")
        assert window.evaluate_js('document.getElementById("run-inspect-btn").disabled') is True
        assert restart["visibleAfterDeadline"] is True, "stale progress hide timer hid active job progress bar"
        window.evaluate_js('window.__job2Running = false')

        result["ok"] = True
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        window.destroy()

window = webview.create_window(
    "jlc2ad-ui-regressions-test",
    url=str(_web_dir() / "index.html"),
    js_api=api,
    width=1280,
    height=800,
    hidden=True,
    background_color="#0f1117",
)
api.attach_window(window)
try:
    webview.start(inspect_ui, window, gui="edgechromium")
finally:
    api.close()
if not result["ok"]:
    print(result["error"], file=sys.stderr)
    raise SystemExit(1)
"""
        process = subprocess.run(
            [sys.executable, "-c", script],
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)

    @staticmethod
    def _write_libpkg(path: Path, documents: list[str], *, output_path: str = "") -> Path:
        lines = [
            "[Design]",
            "Version=1.0",
            "HierarchyMode=0",
            f"OutputPath={output_path}",
            "",
        ]
        for idx, doc in enumerate(documents, start=1):
            lines.extend([f"[Document{idx}]", f"DocumentPath={doc}", ""])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\r\n".join(lines), encoding="utf-8")
        return path

    def test_gui_bridge_detect_and_compile_intlib(self):
        import os
        from jlc2ad.gui import WorkbenchApi

        bridge = WorkbenchApi()
        self.addCleanup(bridge.close)

        # 1) Empty / non-library modes / orphan library return empty packages cleanly.
        self.assertEqual(bridge.detect_libpkg({}), {"ok": True, "packages": []})
        self.assertEqual(
            bridge.detect_libpkg({"mode": "export", "schlib": "a.SchLib"}),
            {"ok": True, "packages": []},
        )
        self.assertEqual(
            bridge.detect_libpkg({"mode": "directory", "schlib": "a.SchLib"}),
            {"ok": True, "packages": []},
        )

        pkg_dir = self.root / "BridgePkg"
        pkg_dir.mkdir()
        sch = pkg_dir / "BridgePkg.SchLib"
        pcb = pkg_dir / "BridgePkg.PcbLib"
        with patch("jlc2ad.fetch.fetch_part", self._fetch):
            imp = self._await_gui_job(
                bridge,
                bridge.start_import({
                    "part_ids": ["C14663"],
                    "mode": "library",
                    "schlib_path": str(sch),
                    "pcblib_path": str(pcb),
                    "embed_3d": False,
                }),
            )
        self.assertEqual(imp["status"], "done", imp)

        # Before creating .LibPkg -> empty
        self.assertEqual(
            bridge.detect_libpkg({"schlib": str(sch), "pcblib": str(pcb)}),
            {"ok": True, "packages": []},
        )

        # Create .LibPkg -> detected as unbuilt/stale
        pkg = self._write_libpkg(pkg_dir / "BridgePkg.LibPkg", ["BridgePkg.SchLib", "BridgePkg.PcbLib"])
        detected = bridge.detect_libpkg({"schlib": str(sch), "pcblib": str(pcb)})
        self.assertTrue(detected["ok"], detected)
        self.assertEqual(len(detected["packages"]), 1)
        pkg_info = detected["packages"][0]
        self.assertEqual(Path(pkg_info["libpkg_path"]), pkg.resolve())
        self.assertFalse(pkg_info["output_exists"])
        self.assertTrue(pkg_info["is_stale"])

        # Compile via bridge job -> done, result attached, events logged
        started = bridge.start_compile_intlib({
            "libpkg_path": str(pkg),
            "backup": False,
            "allow_duplicate_fields": True,
        })
        compiled = self._await_gui_job(bridge, started)
        self.assertEqual(compiled["kind"], "compile_intlib")
        self.assertEqual(compiled["status"], "done", compiled)
        self.assertEqual(compiled["completed"], 1)
        res = compiled["result"]
        self.assertEqual(res["component_count"], 1)
        self.assertEqual(res["linked_footprint_count"], 1)
        self.assertEqual(res["unique_footprint_count"], 1)
        self.assertIsNone(res["backup_path"])
        self.assertEqual(res["compile_backend"], "native")
        self.assertFalse(res["reloaded_in_altium"])
        intlib_file = Path(res["intlib_path"])
        self.assertTrue(intlib_file.is_file())
        event_text = "\n".join(ev["message"] for ev in compiled["events"])
        self.assertIn("开始编译集成库", event_text)
        self.assertIn("编译完成", event_text)

        # Re-detect -> output_exists=True and is_stale=False
        fresh = bridge.detect_libpkg({"target_paths": [str(sch)]})
        self.assertTrue(fresh["ok"], fresh)
        self.assertTrue(fresh["packages"][0]["output_exists"])
        self.assertFalse(fresh["packages"][0]["is_stale"])

        # Make existing .IntLib older than source -> becomes stale, then recompile with backup=True
        past_ns = min(p.stat().st_mtime_ns for p in (pkg, sch, pcb)) - 2_000_000_000
        os.utime(intlib_file, ns=(past_ns, past_ns))
        stale = bridge.detect_libpkg({"schlib_path": str(sch), "pcblib_path": str(pcb)})
        self.assertTrue(stale["packages"][0]["output_exists"])
        self.assertTrue(stale["packages"][0]["is_stale"])

        recompiled = self._await_gui_job(
            bridge,
            bridge.start_compile_intlib({"libpkg_path": str(pkg), "backup": True}),
        )
        self.assertEqual(recompiled["status"], "done", recompiled)
        bak_path = recompiled["result"]["backup_path"]
        self.assertIsNotNone(bak_path)
        self.assertTrue(Path(bak_path).is_file())
        self.assertIn("已备份", "\n".join(ev["message"] for ev in recompiled["events"]))

        after_backup = bridge.detect_libpkg({"schlib": str(sch)})
        self.assertFalse(after_backup["packages"][0]["is_stale"])

        # Validation errors for missing/nonexistent libpkg_path
        missing_arg = bridge.start_compile_intlib({})
        self.assertFalse(missing_arg["ok"])
        missing_file = bridge.start_compile_intlib({"libpkg_path": str(pkg_dir / "NoSuch.LibPkg")})
        self.assertFalse(missing_file["ok"])

        # The bridge defaults to live reload and exposes an Altium result as a log event.
        altium_result = IntLibCompileResult(**{**res, "compile_backend": "altium", "reloaded_in_altium": True})
        with patch("jlc2ad.gui.compile_intlib", return_value=altium_result) as compile_mock:
            reloaded = self._await_gui_job(bridge, bridge.start_compile_intlib({"libpkg_path": str(pkg)}))
        self.assertTrue(compile_mock.call_args.kwargs["altium_reload"])
        self.assertEqual(reloaded["result"]["compile_backend"], "altium")
        self.assertTrue(reloaded["result"]["reloaded_in_altium"])
        self.assertIn("在线刷新已安装库", "\n".join(ev["message"] for ev in reloaded["events"]))

        # If unchecked, the bridge forwards the opt-out and explains how to retry an AD lock.
        lock_exc = PermissionError("Cannot replace: file is locked by another process (X2.EXE, WinError 32)")
        with patch("jlc2ad.gui.compile_intlib", side_effect=lock_exc) as compile_mock:
            locked_job = self._await_gui_job(
                bridge,
                bridge.start_compile_intlib({"libpkg_path": str(pkg), "altium_reload": False}),
            )
        self.assertFalse(compile_mock.call_args.kwargs["altium_reload"])
        self.assertEqual(locked_job["status"], "error", locked_job)
        self.assertIn("勾选「被 AD 占用时自动委托 AD25/26 热重编并刷新」", locked_job["error"])
        self.assertIn("X2.EXE", locked_job["error"])
        self.assertIn("WinError 32", locked_job["error"])

        # Component-count mismatch / stale open .SchLib surfaces explicit Chinese reload hint.
        stale_exc = PermissionError(
            "Cannot replace: access was denied (WinError 5). Altium live reload failed: "
            "Altium compiled 12 component(s) instead of the expected 13 "
            "(an edited .SchLib may be open with stale in-memory contents in Altium — "
            "close or reload the .SchLib in Altium and retry)."
        )
        with patch("jlc2ad.gui.compile_intlib", side_effect=stale_exc):
            stale_job = self._await_gui_job(
                bridge,
                bridge.start_compile_intlib({"libpkg_path": str(pkg), "altium_reload": True}),
            )
        self.assertEqual(stale_job["status"], "error", stale_job)
        self.assertIn("关闭或重新加载", stale_job["error"])
        self.assertIn(".SchLib", stale_job["error"])
        self.assertIn("Messages", stale_job["error"])
        self.assertIn(".LibPkg", stale_job["error"])
        self.assertIn("instead of the expected 13", stale_job["error"])
        self.assertIn("关闭或重新加载", "\n".join(ev["message"] for ev in stale_job["events"]))

        # allow_duplicate_fields=False is respected
        dup_dir = self.root / "DupBridgePkg"
        dup_dir.mkdir()
        dup_sch = dup_dir / "Legacy.SchLib"
        self._write_duplicate_header_library(dup_sch)
        dup_pkg = self._write_libpkg(dup_dir / "DupBridgePkg.LibPkg", ["Legacy.SchLib"])
        strict_job = self._await_gui_job(
            bridge,
            bridge.start_compile_intlib({"libpkg_path": str(dup_pkg), "allow_duplicate_fields": False}),
        )
        self.assertEqual(strict_job["status"], "error", strict_job)
        self.assertIn("FileHeader", strict_job["error"])

        # discover_libpkg exception returns ok=False, packages=[] cleanly
        with patch("jlc2ad.gui.discover_libpkg", side_effect=RuntimeError("scan failed")):
            failed_detect = bridge.detect_libpkg({"schlib": str(sch)})
        self.assertEqual(failed_detect, {"ok": False, "error": "scan failed", "packages": []})

    def test_gui_bridge_cleans_quoted_paths_skips_incomplete_unc_and_classifies_compile_errors(self):
        from jlc2ad.gui import WorkbenchApi

        bridge = WorkbenchApi()
        self.addCleanup(bridge.close)

        # 1) Quoted paths (e.g. Windows "Copy as path") work seamlessly across import, list, and detect_libpkg.
        quoted_dir = self.root / "Quoted Lib Dir"
        quoted_dir.mkdir()
        sch = quoted_dir / "Quoted.SchLib"
        pcb = quoted_dir / "Quoted.PcbLib"
        pkg = self._write_libpkg(quoted_dir / "Quoted.LibPkg", ["Quoted.SchLib", "Quoted.PcbLib"])

        with patch("jlc2ad.fetch.fetch_part", self._fetch):
            imp = self._await_gui_job(
                bridge,
                bridge.start_import({
                    "part_ids": ["C14663"],
                    "mode": "library",
                    "schlib_path": f'  "{sch}"  ',
                    "pcblib_path": f" '{pcb}' ",
                    "embed_3d": False,
                }),
            )
        self.assertEqual(imp["status"], "done", imp)
        self.assertTrue(sch.is_file() and pcb.is_file())

        listed = bridge.list_targets({
            "mode": "library",
            "schlib_path": f'"{sch}"',
            "pcblib_path": f"'{pcb}'",
        })
        self.assertTrue(listed["ok"], listed)
        self.assertEqual(listed["data"][0]["symbol_count"], 1)
        self.assertEqual(listed["data"][0]["footprint_count"], 1)

        dir_listed = bridge.list_targets({
            "mode": "directory",
            "out_dir": f'"{quoted_dir}"',
            "per_part": False,
        })
        self.assertFalse(dir_listed["ok"])
        self.assertIn("未找到 jlc2ad.SchLib", dir_listed["error"])

        detected = bridge.detect_libpkg({"schlib": f'"{sch}"', "pcblib": f"'{pcb}'"})
        self.assertTrue(detected["ok"], detected)
        self.assertEqual(len(detected["packages"]), 1)

        # 2) Incomplete UNC prefixes skip discover_libpkg to avoid SMB stalls while typing.
        with patch("jlc2ad.gui.discover_libpkg", return_value=[]) as discover_mock:
            for unc in (r"\\", r"\\fileserver", r"\\fileserver\\", "//nas", '"\\\\fileserver"'):
                with self.subTest(unc=unc):
                    resp = bridge.detect_libpkg({"schlib": unc})
                    self.assertEqual(resp, {"ok": True, "packages": []})
            discover_mock.assert_not_called()

            # Complete UNC path (server + share) is still forwarded normally.
            full_unc = r"\\fileserver\share\Lib.SchLib"
            resp_full = bridge.detect_libpkg({"schlib": full_unc})
            self.assertEqual(resp_full, {"ok": True, "packages": []})
            discover_mock.assert_called_once_with([full_unc])

        # 3) Specific Chinese compile error classifications with newline separation.
        cases = (
            (
                PermissionError("Cannot replace: Altium live reload failed: Altium script reported ERR|not_installed_lock|avail=1|C:\\Proj\\Demo.IntLib"),
                "Installed Libraries",
                "ERR|not_installed_lock|avail=1",
            ),
            (
                PermissionError("Cannot replace: Altium live reload failed: Altium script reported ERR|not_installed_lock|avail=0|C:\\Proj\\Demo.IntLib"),
                "残留句柄",
                "ERR|not_installed_lock|avail=0",
            ),
            (
                PermissionError("Cannot replace: Altium live reload failed: Altium script reported ERR|dirty_source_doc|C:\\Lib.SchLib"),
                "未保存修改",
                "ERR|dirty_source_doc",
            ),
            (
                PermissionError("Cannot replace Demo.IntLib: target .IntLib has the Read-Only attribute (FILE_ATTRIBUTE_READONLY)"),
                "只读（Read-Only）",
                "FILE_ATTRIBUTE_READONLY",
            ),
            (
                PermissionError("Cannot replace Demo.IntLib: Altium Designer is running with a different elevation level (UAC/UIPI blocks script IPC)"),
                "运行权限不一致",
                "UAC/UIPI",
            ),
            (
                PermissionError("Cannot replace Demo.IntLib: Altium Designer is running with a different elevation level"),
                "运行权限不一致",
                "different elevation level",
            ),
            (
                PermissionError("Cannot replace Demo.IntLib: Altium live reload failed: Timed out waiting for Altium"),
                "热重编与刷新超时",
                "Timed out",
            ),
            (
                PermissionError("Cannot replace Demo.IntLib: Multiple Altium Designer instances are locking the .IntLib."),
                "多个 Altium Designer 实例",
                "Multiple Altium Designer instances",
            ),
            (
                PermissionError("Cannot replace Demo.IntLib: The .LibPkg has stale relocated document paths."),
                "重定位源库路径",
                "stale relocated",
            ),
            (
                PermissionError("Cannot write Demo.IntLib: directory permission denied (WinError 5)."),
                "目录写入权限不足",
                "directory permission denied",
            ),
        )
        for exc, expected_zh, expected_detail in cases:
            with self.subTest(expected_zh=expected_zh):
                with patch("jlc2ad.gui.compile_intlib", side_effect=exc):
                    job = self._await_gui_job(
                        bridge,
                        bridge.start_compile_intlib({"libpkg_path": f'"{pkg}"', "altium_reload": True}),
                    )
                self.assertEqual(job["status"], "error", job)
                self.assertIn(expected_zh, job["error"])
                self.assertIn(expected_detail, job["error"])
                self.assertIn("\n", job["error"])

        # B5: a file path containing "Elevation_Sensor" must NOT be misclassified as UAC/UIPI mismatch.
        elevation_path_exc = PermissionError(
            r"Cannot replace C:\Projects\Elevation_Sensor\Elevation_Sensor.IntLib: "
            "access was denied (file may be locked by another process) (WinError 32)."
        )
        with patch("jlc2ad.gui.compile_intlib", side_effect=elevation_path_exc):
            elev_job = self._await_gui_job(
                bridge,
                bridge.start_compile_intlib({"libpkg_path": f'"{pkg}"', "altium_reload": True}),
            )
        self.assertEqual(elev_job["status"], "error", elev_job)
        self.assertNotIn("运行权限不一致", elev_job["error"])
        self.assertNotIn("UAC/UIPI", elev_job["error"])
        self.assertIn("目标 .IntLib 文件无法覆盖", elev_job["error"])
        self.assertIn("Elevation_Sensor", elev_job["error"])

        # B5: verify styles.css declares white-space: pre-wrap for .log-line.
        from jlc2ad.gui import _web_dir

        css_text = (_web_dir() / "styles.css").read_text(encoding="utf-8")
        self.assertRegex(css_text, r"\.log-line\s*\{[^}]*white-space:\s*pre-wrap;")

    def test_gui_webview_libpkg_detect_and_compile_flow(self):
        from jlc2ad.library import import_parts

        pkg_dir = self.root / "UiPkg"
        pkg_dir.mkdir()
        sch = pkg_dir / "UiPkg.SchLib"
        pcb = pkg_dir / "UiPkg.PcbLib"
        orphan_sch = self.root / "Orphan.SchLib"

        summary = import_parts(
            ["C14663"],
            schlib_path=sch,
            pcblib_path=pcb,
            embed_3d=False,
            fetcher=self._fetch,
        )
        self.assertEqual(summary.failed_count, 0, summary)
        orphan_sch.write_bytes(sch.read_bytes())
        self._write_libpkg(pkg_dir / "UiPkg.LibPkg", ["UiPkg.SchLib", "UiPkg.PcbLib"])
        expected_intlib = pkg_dir / "Project Outputs for UiPkg" / "UiPkg.IntLib"

        script = r"""
import json, os, sys, time
from pathlib import Path
from unittest.mock import patch
import webview
from jlc2ad.gui import WorkbenchApi, _web_dir
from jlc2ad.models import IntLibCompileResult

SCH_PATH, PCB_PATH, ORPHAN_PATH, EXPECTED_INTLIB_STR = sys.argv[1:5]
EXPECTED_INTLIB = Path(EXPECTED_INTLIB_STR)

api = WorkbenchApi()
result = {"ok": False, "error": None}

def wait_for(window, expr, timeout=6.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        val = window.evaluate_js(expr)
        if val:
            return val
        time.sleep(0.05)
    raise AssertionError(f"Condition timed out: {expr}")

def inspect_ui(window):
    try:
        wait_for(window, "Boolean(window.__jlc2adReady)", 8.0)

        # 1) Card is hidden initially and stays hidden for orphan library with no .LibPkg.
        assert window.evaluate_js('document.getElementById("libpkg-card").classList.contains("hidden")') is True
        window.evaluate_js(f'''
            (() => {{
              const inp = document.getElementById("path-schlib");
              inp.value = {json.dumps(ORPHAN_PATH)};
              inp.dispatchEvent(new Event("change", {{ bubbles: true }}));
            }})();
        ''')
        time.sleep(0.2)
        assert window.evaluate_js('document.getElementById("libpkg-card").classList.contains("hidden")') is True

        # 2) Setting SchLib/PcbLib under a .LibPkg auto-reveals card in unbuilt/stale state.
        window.evaluate_js(f'''
            (() => {{
              document.getElementById("path-schlib").value = {json.dumps(SCH_PATH)};
              const pcb = document.getElementById("path-pcblib");
              pcb.value = {json.dumps(PCB_PATH)};
              pcb.dispatchEvent(new Event("change", {{ bubbles: true }}));
            }})();
        ''')
        wait_for(window, '!document.getElementById("libpkg-card").classList.contains("hidden")')
        assert window.evaluate_js('document.getElementById("libpkg-name").textContent') == "UiPkg.LibPkg"
        assert window.evaluate_js('document.getElementById("libpkg-status-badge").textContent') == "未编译"
        assert window.evaluate_js('document.getElementById("run-compile-intlib-btn").textContent.trim()') == "编译集成库 (.IntLib)"
        assert window.evaluate_js('document.getElementById("run-compile-intlib-btn").classList.contains("is-stale")') is True

        # 3) Switching away from library mode hides card; switching back re-detects and shows it.
        window.evaluate_js('''document.querySelector('button[data-target-mode="directory"]').click()''')
        time.sleep(0.1)
        assert window.evaluate_js('document.getElementById("libpkg-card").classList.contains("hidden")') is True
        window.evaluate_js('''document.querySelector('button[data-target-mode="library"]').click()''')
        wait_for(window, '!document.getElementById("libpkg-card").classList.contains("hidden")')

        # 4) Click compile button -> runs job end-to-end, opens drawer, updates badge to 已是最新.
        window.evaluate_js('document.getElementById("run-compile-intlib-btn").click()')
        wait_for(window, 'document.getElementById("libpkg-status-badge").textContent === "已是最新"', 8.0)
        assert EXPECTED_INTLIB.is_file(), f"Missing compiled IntLib: {EXPECTED_INTLIB}"
        assert window.evaluate_js('document.getElementById("bottom-drawer").classList.contains("collapsed")') is False
        assert window.evaluate_js('document.getElementById("run-compile-intlib-btn").disabled') is False
        assert window.evaluate_js('document.getElementById("run-compile-intlib-btn").textContent.trim()') == "重新编译集成库 (.IntLib)"
        assert window.evaluate_js('document.getElementById("run-compile-intlib-btn").classList.contains("is-stale")') is False
        logs = window.evaluate_js('document.getElementById("log-output").textContent')
        assert "编译完成" in logs and "UiPkg.IntLib" in logs, repr(logs)

        # 5) Touching source .SchLib and firing debounced input transitions badge to 需重新编译.
        future_ns = EXPECTED_INTLIB.stat().st_mtime_ns + 2_000_000_000
        os.utime(SCH_PATH, ns=(future_ns, future_ns))
        window.evaluate_js('''
            document.getElementById("path-schlib").dispatchEvent(new Event("input", { bubbles: true }));
        ''')
        wait_for(window, 'document.getElementById("libpkg-status-badge").textContent === "需重新编译"', 5.0)
        assert window.evaluate_js('document.getElementById("run-compile-intlib-btn").classList.contains("is-stale")') is True

        # 6) Run both checkbox states through the real JS/Python bridge with a fake compiler.
        altium_result = IntLibCompileResult(
            libpkg_path=str(Path(SCH_PATH).with_suffix(".LibPkg")),
            intlib_path=str(EXPECTED_INTLIB),
            component_count=1,
            linked_footprint_count=1,
            output_size_bytes=EXPECTED_INTLIB.stat().st_size,
            compile_backend="altium",
            reloaded_in_altium=True,
        )
        assert window.evaluate_js('Boolean(document.querySelector("#libpkg-card #opt-altium-reload:checked"))')
        with patch("jlc2ad.gui.compile_intlib", return_value=altium_result) as compile_mock:
            window.evaluate_js('document.getElementById("run-compile-intlib-btn").click()')
            wait_for(window, 'document.getElementById("status-line").textContent.includes("AD 热重编并刷新完成")')
        assert compile_mock.call_args.kwargs["altium_reload"] is True
        assert "在线刷新已安装库" in window.evaluate_js('document.getElementById("log-output").textContent')

        lock_error = PermissionError("Cannot replace: locked by another process (X2.EXE). " + "锁定路径和进程详情" * 100)
        with patch("jlc2ad.gui.compile_intlib", side_effect=lock_error) as compile_mock:
            window.evaluate_js('document.getElementById("opt-altium-reload").click()')
            window.evaluate_js('document.getElementById("run-compile-intlib-btn").click()')
            wait_for(window, 'document.getElementById("status-line").textContent.includes("请勾选")')
        assert compile_mock.call_args.kwargs["altium_reload"] is False
        assert "X2.EXE" in window.evaluate_js('document.getElementById("log-output").textContent')

        # Long errors must truncate the status while keeping both tabs and action labels on one line.
        window.evaluate_js('document.getElementById("inv-badge").classList.remove("hidden")')
        for collapsed in (False, True):
            if collapsed:
                window.evaluate_js('document.getElementById("drawer-toggle-btn").click()')
            layout = window.evaluate_js('''
                (() => {
                    const header = document.querySelector(".drawer-header");
                    const headerRect = header.getBoundingClientRect();
                    const status = document.getElementById("status-line");
                    const buttons = [...header.querySelectorAll("button")];
                    return {
                        collapsed: header.closest(".drawer").classList.contains("collapsed"),
                        truncated: status.textContent.length >= 300 && status.clientWidth > 0 &&
                            status.scrollWidth > status.clientWidth && getComputedStyle(status).textOverflow === "ellipsis",
                        buttons: buttons.map((button) => {
                            const rect = button.getBoundingClientRect();
                            return {
                                label: button.textContent.trim(),
                                singleLine: getComputedStyle(button).whiteSpace === "nowrap" &&
                                    rect.height > 0 && rect.height <= 32 && button.scrollWidth <= button.clientWidth,
                                visible: rect.left >= headerRect.left && rect.right <= headerRect.right,
                            };
                        }),
                    };
                })();
            ''')
            assert layout["collapsed"] is collapsed and layout["truncated"], layout
            assert len(layout["buttons"]) == 4 and all(
                button["singleLine"] and button["visible"] for button in layout["buttons"]
            ), layout

        # 7) Race guard on detect_libpkg, multi-package select, hints, and non-wedging compile rejection.
        window.evaluate_js(r'''
            (() => {
              window.__slowDetectResolve = null;
              window.pywebview.api.detect_libpkg = async (opts) => {
                if (opts.schlib === "SLOW_PATH") {
                  return await new Promise((resolve) => { window.__slowDetectResolve = resolve; });
                }
                return {
                  ok: true,
                  packages: [
                    {
                      libpkg_path: "C:\\demo\\PkgOne.LibPkg",
                      name: "PkgOne",
                      output_intlib_path: "C:\\demo\\Out\\PkgOne.IntLib",
                      output_exists: true,
                      is_stale: true,
                      missing_documents: [{ raw_path: "Missing.PcbLib", resolved_path: "C:\\demo\\Missing.PcbLib", kind: "pcblib", exists: false, relocated: false }],
                      relocated_documents: [],
                    },
                    {
                      libpkg_path: "C:\\demo\\PkgTwo.LibPkg",
                      name: "PkgTwo",
                      output_intlib_path: "C:\\demo\\Out\\PkgTwo.IntLib",
                      output_exists: true,
                      is_stale: false,
                      missing_documents: [],
                      relocated_documents: [],
                    },
                  ],
                };
              };
              window.pywebview.api.start_compile_intlib = async () => {
                throw new Error("模拟编译桥接异常");
              };
              const inp = document.getElementById("path-schlib");
              inp.value = "SLOW_PATH";
              inp.dispatchEvent(new Event("change", { bubbles: true }));
              inp.value = "FAST_PATH";
              inp.dispatchEvent(new Event("change", { bubbles: true }));
            })();
        ''')
        wait_for(window, '!document.getElementById("libpkg-select").classList.contains("hidden")')
        window.evaluate_js(r'''
            window.__slowDetectResolve({
              ok: true,
              packages: [{
                libpkg_path: "C:\\stale\\Stale.LibPkg",
                name: "Stale",
                output_intlib_path: "C:\\stale\\Stale.IntLib",
                output_exists: false,
                is_stale: true,
                missing_documents: [],
                relocated_documents: [],
              }],
            });
        ''')
        time.sleep(0.15)
        assert window.evaluate_js('document.getElementById("libpkg-select").value') == "C:\\demo\\PkgOne.LibPkg"
        assert "缺失 1 个引用文档" in window.evaluate_js('document.getElementById("libpkg-hint").textContent')

        # Switching select updates badge cleanly
        window.evaluate_js(r'''
            (() => {
              const sel = document.getElementById("libpkg-select");
              sel.value = "C:\\demo\\PkgTwo.LibPkg";
              sel.dispatchEvent(new Event("change", { bubbles: true }));
            })();
        ''')
        assert window.evaluate_js('document.getElementById("libpkg-status-badge").textContent') == "已是最新"

        # Rejected compile promise resets busy state cleanly
        window.evaluate_js('document.getElementById("run-compile-intlib-btn").click()')
        time.sleep(0.15)
        assert window.evaluate_js('document.getElementById("run-compile-intlib-btn").disabled') is False
        assert window.evaluate_js('document.getElementById("run-import-btn").disabled') is False
        assert "模拟编译桥接异常" in window.evaluate_js('document.getElementById("log-output").textContent')

        result["ok"] = True
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        window.destroy()

window = webview.create_window(
    "jlc2ad-libpkg-ui-test",
    url=str(_web_dir() / "index.html"),
    js_api=api,
    width=1280,
    height=800,
    hidden=True,
    background_color="#0f1117",
)
api.attach_window(window)
try:
    webview.start(inspect_ui, window, gui="edgechromium")
finally:
    api.close()
if not result["ok"]:
    print(result["error"], file=sys.stderr)
    raise SystemExit(1)
"""
        process = subprocess.run(
            [sys.executable, "-c", script, str(sch), str(pcb), str(orphan_sch), str(expected_intlib)],
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)

    def test_gui_webview_init_app_guard_prevents_double_binding(self):
        script = r"""
import sys, time
import webview
from jlc2ad.gui import WorkbenchApi, _web_dir

api = WorkbenchApi()
result = {"ok": False, "error": None}
app_js_source = (_web_dir() / "app.js").read_text(encoding="utf-8")

def inspect_ui(window):
    try:
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            if window.evaluate_js("Boolean(window.__jlc2adReady)"):
                break
            time.sleep(0.05)
        else:
            raise RuntimeError("UI did not become ready")

        assert window.evaluate_js("Boolean(window.__jlc2adInitStarted)") is True

        # Install mock API handlers onto window.pywebview.api (without replacing window.pywebview itself).
        window.evaluate_js(r'''
            (() => {
              window.__compileCalls = 0;
              window.pywebview.api.get_app_info = async () => ({ ok: true, data: { name: "jlc2ad", version: "1.3.2" } });
              window.pywebview.api.detect_libpkg = async () => ({
                ok: true,
                packages: [{
                  libpkg_path: "C:\\demo\\Demo.LibPkg",
                  name: "Demo",
                  output_intlib_path: "C:\\demo\\Out\\Demo.IntLib",
                  output_exists: false,
                  is_stale: true,
                  missing_documents: [],
                  relocated_documents: [],
                }],
              });
              window.pywebview.api.start_compile_intlib = async () => {
                window.__compileCalls += 1;
                return { ok: false, error: "stop" };
              };
            })();
        ''')

        # Path 1: simulate late pywebviewready after initApp() already ran (DOMContentLoaded fallback + late event).
        window.evaluate_js('window.__savedApi = window.pywebview.api; window.pywebview.api = null;')
        window.evaluate_js(app_js_source)
        window.evaluate_js(
            'window.pywebview.api = window.__savedApi;'
            'window.dispatchEvent(new Event("pywebviewready"));'
            'window.dispatchEvent(new Event("pywebviewready"));'
        )
        # Path 2: simulate direct second initApp() invocation when pywebview.api is already present.
        window.evaluate_js(app_js_source)
        time.sleep(0.15)

        ready_logs = window.evaluate_js(
            'Array.from(document.querySelectorAll("#log-output .log-line"))'
            '.filter((el) => el.textContent.includes("工作台已就绪")).length'
        )
        assert ready_logs == 1, f"Expected 1 ready log line, got {ready_logs!r}"

        # Theme toggle and drawer toggle must each fire once (double-binding would toggle twice and cancel out).
        before_theme = window.evaluate_js('document.documentElement.dataset.theme || "dark"')
        window.evaluate_js('document.getElementById("theme-toggle").click()')
        after_theme = window.evaluate_js('document.documentElement.dataset.theme || "dark"')
        assert after_theme != before_theme, (before_theme, after_theme)

        before_collapsed = window.evaluate_js('document.getElementById("bottom-drawer").classList.contains("collapsed")')
        window.evaluate_js('document.getElementById("drawer-toggle-btn").click()')
        after_collapsed = window.evaluate_js('document.getElementById("bottom-drawer").classList.contains("collapsed")')
        assert after_collapsed != before_collapsed, (before_collapsed, after_collapsed)

        # Trigger libpkg detection + compile click -> start_compile_intlib must fire exactly once.
        window.evaluate_js('''
            (() => {
              const inp = document.getElementById("path-schlib");
              inp.value = "C:\\\\demo\\\\Demo.SchLib";
              inp.dispatchEvent(new Event("change", { bubbles: true }));
            })();
        ''')
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if window.evaluate_js('!document.getElementById("libpkg-card").classList.contains("hidden")'):
                break
            time.sleep(0.05)
        else:
            raise AssertionError("LibPkg card did not become visible")

        window.evaluate_js('document.getElementById("run-compile-intlib-btn").click()')
        time.sleep(0.15)
        compile_calls = window.evaluate_js('window.__compileCalls')
        assert compile_calls == 1, f"Expected 1 compile call, got {compile_calls!r}"

        result["ok"] = True
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        window.destroy()

window = webview.create_window(
    "jlc2ad-init-guard-test",
    url=str(_web_dir() / "index.html"),
    js_api=api,
    width=1280,
    height=800,
    hidden=True,
    background_color="#0f1117",
)
api.attach_window(window)
try:
    webview.start(inspect_ui, window, gui="edgechromium")
finally:
    api.close()
if not result["ok"]:
    print(result["error"], file=sys.stderr)
    raise SystemExit(1)
"""
        process = subprocess.run(
            [sys.executable, "-c", script],
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
