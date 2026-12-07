"""Command-line entry point for jlc2ad."""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path

from . import __version__
from .fetch import normalize_part_id, parse_part_list


def _is_standalone_windows_console() -> bool:
    if os.name != "nt":
        return False
    try:
        if not (getattr(sys.stdin, "isatty", lambda: False)()
                and getattr(sys.stdout, "isatty", lambda: False)()):
            return False
        process_ids = (ctypes.c_uint32 * 4)()
        count = ctypes.windll.kernel32.GetConsoleProcessList(process_ids, len(process_ids))
        return count == 1
    except (OSError, AttributeError):
        return False


def _launch_gui() -> int:
    if getattr(sys, "frozen", False):
        gui_exe = Path(sys.executable).with_name("jlc2ad-gui.exe")
        if gui_exe.exists():
            subprocess.Popen(
                [str(gui_exe)],
                creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP,
                close_fds=True,
            )
            return 0

    from .gui import main as gui_main

    return gui_main([])


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="jlc2ad", description="Convert LCSC parts to Altium libraries and export STEP models."
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)
    importer = commands.add_parser("import", help="Merge parts into libraries or export to a directory")
    inspector = commands.add_parser("inspect", help="Preview conversion results without writing files")
    inventory = commands.add_parser("list", help="Read the contents of existing Altium libraries")
    compiler = commands.add_parser("compile", help="Compile an Altium .LibPkg into a native .IntLib")
    searcher = commands.add_parser("search", help="Search LCSC components online")
    searcher.add_argument("query", nargs="+", metavar="KEYWORD", help="Part number, C-number, package, or keywords")
    searcher.add_argument("--page", type=int, default=1, help="Result page number (default: 1)")
    searcher.add_argument("--limit", type=int, default=20, help="Results per page, 1-50 (default: 20)")
    for command in (importer, inspector):
        command.add_argument("part_ids", nargs="*", metavar="C-NUMBER")
        command.add_argument("--list", "--parts-file", dest="parts_file", type=Path, action="append", default=[],
                             help="Read additional C-numbers from a UTF-8 .txt or .json file")
        command.add_argument("--no-3d", action="store_true",
                             help="Disable library embedding (inspect also skips STEP downloads)")
        command.add_argument("--no-restyle", action="store_true", help="Keep source schematic text styles")
        command.add_argument("--style-config", "--style-profile", dest="style_profile", type=Path,
                             help="Load a custom JSON text style")
    for command in (importer, inventory, compiler):
        command.add_argument("--schlib", type=Path, help="Altium schematic library")
        command.add_argument("--pcblib", type=Path, help="Altium PCB library")
        command.add_argument("--allow-dup-fields", action=argparse.BooleanOptionalAction, default=True,
                             help="Allow duplicate fields in existing SchLib records (default: enabled)")
    compiler.add_argument("--libpkg", type=Path, help="Altium integrated library package (.LibPkg)")
    compiler.add_argument("--output", type=Path, help="Override output .IntLib file path")
    compiler.add_argument("--backup", action="store_true", help="Back up existing .IntLib before replacing it")
    importer.add_argument("--step-dir", type=Path, help="Export standalone STEP files")
    importer.add_argument("--out-dir", type=Path, help="Export a SchLib/PcbLib pair to this directory")
    importer.add_argument("--per-part", action="store_true", help="Create one library pair per part")
    importer.add_argument("--on-conflict", default="skip", choices=("skip", "overwrite", "error"),
                          help="Handle existing entries (default: skip symbols and reuse footprints)")
    importer.add_argument("--require-3d", action="store_true", help="Fail any part without the requested 3D output")
    importer.add_argument("--backup", action="store_true", help="Back up existing libraries before replacing them")
    importer.add_argument("--compile-intlib", action="store_true",
                          help="Recompile parent .LibPkg into .IntLib after importing")
    for command in (compiler, importer):
        command.add_argument("--altium-reload", action=argparse.BooleanOptionalAction, default=True,
                             help="Let running Altium Designer 25/26 rebuild a locked default .IntLib"
                                  " and refresh installed libraries (default: enabled)")
    for command in (importer, inspector, inventory, searcher, compiler):
        command.add_argument("--json", action="store_true", help="Print structured JSON")
    return parser


def _part_ids(args):
    parts = [normalize_part_id(value) for value in args.part_ids]
    for path in args.parts_file:
        parts.extend(parse_part_list(path))
    if not parts:
        raise ValueError("Provide at least one C-number or a nonempty --list file.")
    return parts


def _import_description(outcome):
    labels = [f"{kind} {action}" for kind, action in (
        ("symbol", outcome.symbol_action),
        ("footprint", outcome.footprint_action),
        ("STEP", outcome.step_action),
    ) if action]
    if outcome.error:
        labels.append(outcome.error)
    details = f" ({', '.join(labels)})" if labels else ""
    return f"{outcome.lcsc}  {outcome.status}{details}"


def _print_details(blockers, warnings):
    for blocker in blockers:
        print(f"  Blocker  {blocker}")
    for warning in warnings:
        print(f"  Warning  {warning}")


def _format_size(num_bytes: int) -> str:
    if num_bytes >= 1024 * 1024:
        return f"{num_bytes / (1024 * 1024):.2f} MB"
    if num_bytes >= 1024:
        return f"{num_bytes / 1024:.1f} KB"
    return f"{num_bytes} B"


def _print_compile_result(result) -> None:
    backend = " [Altium live reload]" if result.compile_backend == "altium" else ""
    print(f"Compiled {Path(result.libpkg_path).name} -> {result.intlib_path}{backend}")
    print(
        f"  {result.component_count} components, {result.linked_footprint_count} linked footprints"
        f" ({result.unique_footprint_count} unique), {_format_size(result.output_size_bytes)}"
        f" ({result.elapsed_seconds:.2f}s)"
    )
    if result.backup_path:
        print(f"  Backup   {result.backup_path}")
    _print_details([], result.warnings)


def _run_compile(args):
    from .intlib import compile_intlib, discover_libpkg

    if args.libpkg is not None:
        libpkg = args.libpkg
    else:
        targets = [p for p in (args.schlib, args.pcblib) if p is not None]
        if not targets:
            raise ValueError("Provide --libpkg or at least one of --schlib / --pcblib.")
        discovered = discover_libpkg(targets)
        if not discovered:
            raise ValueError("No parent .LibPkg found referencing the specified library path(s).")
        if len(discovered) > 1:
            names = ", ".join(pkg.libpkg_path for pkg in discovered)
            raise ValueError(f"Multiple parent .LibPkg files found ({names}); specify one with --libpkg.")
        libpkg = discovered[0].libpkg_path

    result = compile_intlib(
        libpkg,
        output_path=args.output,
        backup=args.backup,
        allow_duplicate_fields=args.allow_dup_fields,
        altium_reload=args.altium_reload,
    )
    if args.json:
        print(json.dumps(asdict(result), ensure_ascii=False, indent=2))
    else:
        _print_compile_result(result)
    return 0


def _run_import(args, parts, profile):
    from .library import import_parts

    summary = import_parts(
        parts, schlib_path=args.schlib, pcblib_path=args.pcblib, step_dir=args.step_dir,
        out_dir=args.out_dir, per_part=args.per_part, on_conflict=args.on_conflict,
        embed_3d=not args.no_3d, require_3d=args.require_3d, backup=args.backup,
        restyle=not args.no_restyle, style_profile=profile, allow_duplicate_fields=args.allow_dup_fields,
    )

    intlib_results = []
    intlib_errors = []
    compile_skipped_reason = None
    if args.compile_intlib:
        from .intlib import compile_intlib, discover_libpkg

        targets = [p for p in (summary.schlib_path, summary.pcblib_path) if p]
        if not targets:
            targets = list(
                dict.fromkeys(
                    path
                    for outcome in summary.outcomes
                    for path in outcome.paths
                    if Path(path).suffix.casefold() in {".schlib", ".pcblib"}
                )
            )
        if not targets:
            compile_skipped_reason = "No library target available for .LibPkg discovery."
        elif summary.succeeded_count == 0 and summary.failed_count > 0:
            compile_skipped_reason = "Skipped IntLib compilation because no parts were imported."
        else:
            discovered = discover_libpkg(targets)
            if not discovered:
                compile_skipped_reason = "No parent .LibPkg detected; skipped IntLib compilation."
            for pkg in discovered:
                try:
                    intlib_results.append(
                        compile_intlib(
                            pkg.libpkg_path,
                            backup=args.backup,
                            allow_duplicate_fields=args.allow_dup_fields,
                            altium_reload=args.altium_reload,
                        )
                    )
                except Exception as exc:
                    intlib_errors.append({"libpkg_path": pkg.libpkg_path, "error": str(exc)})

    if args.json:
        result = asdict(summary)
        result.update(succeeded_count=summary.succeeded_count, failed_count=summary.failed_count,
                      skipped_count=summary.skipped_count)
        if args.compile_intlib:
            result["intlib_results"] = [asdict(item) for item in intlib_results]
            if intlib_errors:
                result["intlib_errors"] = intlib_errors
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        for outcome in summary.outcomes:
            print(_import_description(outcome))
            _print_details(outcome.blockers, outcome.warnings)
        print(f"{summary.succeeded_count} succeeded, {summary.skipped_count} skipped, {summary.failed_count} failed")
        if args.compile_intlib:
            for compiled in intlib_results:
                _print_compile_result(compiled)
            for item in intlib_errors:
                print(f"IntLib compile failed ({Path(item['libpkg_path']).name}): {item['error']}", file=sys.stderr)
            if not intlib_results and not intlib_errors and compile_skipped_reason:
                print(compile_skipped_reason)
    return int(summary.failed_count > 0 or bool(intlib_errors))


def _run_inspect(args, parts, profile):
    from .library import inspect_parts

    results = inspect_parts(parts, include_3d=not args.no_3d, restyle=not args.no_restyle,
                            style_profile=profile)
    if args.json:
        print(json.dumps([asdict(result) for result in results], ensure_ascii=False, indent=2))
    else:
        for result in results:
            if result.convertible:
                print(f"{result.lcsc}  {result.design_item_id}  {result.comment}  {result.footprint_name}"
                      f"  ({result.pin_count} pins, {result.pad_count} pads,"
                      f" {result.embedded_model_count}/{result.available_model_count} 3D models embedded)")
            else:
                print(f"{result.lcsc}  {result.error or 'Conversion blocked'}")
            _print_details(result.blockers, result.warnings)
    return int(any(not result.convertible for result in results))


def _run_list(args):
    from .library import list_library

    inventory = list_library(schlib_path=args.schlib, pcblib_path=args.pcblib,
                             allow_duplicate_fields=args.allow_dup_fields)
    if args.json:
        print(json.dumps(asdict(inventory), ensure_ascii=False, indent=2))
    else:
        print(f"{inventory.symbol_count} symbols, {inventory.footprint_count} footprints,"
              f" {inventory.embedded_model_count} embedded 3D models")
        for symbol in inventory.symbols:
            print(f"  Symbol     {symbol['name']}  ({symbol['storage_key']}, {symbol['pin_count']} pins)")
        for footprint in inventory.footprints:
            print(f"  Footprint  {footprint['name']}  ({footprint['pad_count']} pads,"
                  f" {footprint['body_count']} bodies)")
        _print_details([], inventory.warnings)
    return 0


def _run_search(args):
    from .search import search_parts

    query = " ".join(args.query).strip()
    result = search_parts(query, page=args.page, page_size=args.limit)
    if args.json:
        print(json.dumps(asdict(result), ensure_ascii=False, indent=2))
    else:
        print(f"Found {result.total_count} LCSC parts (page {result.page}, showing {len(result.items)}) via {result.source_host}")
        for item in result.items:
            tag_3d = "3D" if item.has_3d else "--"
            cls = item.part_class or "-"
            mfg = item.manufacturer or "-"
            print(f"  {item.lcsc:<12}  {item.manufacturer_part:<28}  {item.footprint:<22}  {tag_3d}  {cls:<14}  {mfg}")
    return 0


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    if argv is None:
        if len(sys.argv) <= 1 and _is_standalone_windows_console():
            return _launch_gui()
        argv = sys.argv[1:]

    parser = _parser()
    if not argv:
        parser.print_help(sys.stderr)
        print("Tip: run jlc2ad-gui.exe for desktop UI, or pass search / import / inspect / list.", file=sys.stderr)
        return 2

    args = parser.parse_args(argv)
    try:
        if args.command == "list":
            return _run_list(args)
        if args.command == "compile":
            return _run_compile(args)
        if args.command == "search":
            return _run_search(args)
        parts = _part_ids(args)
        profile = None
        if args.style_profile:
            from .style import load_style_profile

            profile = load_style_profile(args.style_profile)
        if args.command == "inspect":
            return _run_inspect(args, parts, profile)
        return _run_import(args, parts, profile)
    except Exception as exc:
        print(f"jlc2ad: {exc}", file=sys.stderr)
        return 2
