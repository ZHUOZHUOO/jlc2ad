"""Import, verify, and inspect native Altium libraries."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, fields
from datetime import datetime
import hashlib
import os
from pathlib import Path
import shutil
import tempfile
from threading import Lock
import uuid

from altium_monkey import AltiumPcbLib, AltiumSchImplementation, AltiumSchLib
from altium_monkey.altium_pcb_embedded_model_compose import resolve_footprint_body_model_entries
from altium_monkey.altium_sch_component_insert_helpers import merge_schlib_fonts, remap_font_ids
from altium_monkey.altium_schlib import AltiumSymbol
from altium_monkey.altium_schlib_merger import _copy_symbol

from . import fetch
from .convert import convert_part
from .models import (
    ConvertedPart,
    FetchedModel,
    FetchedPart,
    ImportSummary,
    InspectResult,
    LibraryInventory,
    PartOutcome,
    StyleProfile,
)
from .pcblib_merge import merge_pcblib_raw, read_pcblib_footprint_names
from .schlib_compat import dedupe_schlib_for_save, load_schlib, save_schlib


def _part_ids(values: Iterable[str] | str) -> list[str]:
    ids = [fetch.normalize_part_id(value) for value in ([values] if isinstance(values, str) else values)]
    if not ids:
        raise ValueError("At least one LCSC part ID is required")
    return ids


def _fetch_part(fetcher: Callable[..., FetchedPart], cid: str, include_3d: bool) -> FetchedPart:
    part = fetcher(cid, include_3d=include_3d)
    if fetch.normalize_part_id(part.lcsc) != cid:
        raise ValueError(f"Requested {cid}, received {part.lcsc}")
    return part


def _downloaded(part: FetchedPart) -> list[FetchedModel]:
    return [model for model in part.models if model.status == "downloaded" and model.step_bytes]


def _parameter(symbol: AltiumSymbol, name: str) -> str:
    return next(
        (str(parameter.text) for parameter in symbol.parameters if parameter.name.casefold() == name),
        "",
    )


def _symbol_conflicts(
    library: AltiumSchLib | None, incoming: AltiumSymbol, cid: str
) -> list[AltiumSymbol]:
    if library is None:
        return []
    return [
        symbol
        for symbol in library.symbols
        if symbol.name.casefold() == incoming.name.casefold()
        or str(symbol.original_name or symbol.name).casefold() == incoming.original_name.casefold()
        or _parameter(symbol, "lcsc").strip().casefold() == cid.casefold()
    ]


def _footprint_links(symbol: AltiumSymbol) -> list[AltiumSchImplementation]:
    return [impl for impl in symbol.implementations if impl.model_type.upper() == "PCBLIB"]


def _record_fields(record) -> dict:
    return {key.casefold(): value for key, value in record.items()}


def _rewrite_footprint_links(symbol: AltiumSymbol, pcb_name: str, footprint_name: str) -> None:
    for implementation in _footprint_links(symbol):
        implementation.model_name = footprint_name
        implementation.datafile_entity = pcb_name
        implementation.model_datafiles = [
            (location, pcb_name, kind) for location, _, kind in implementation.model_datafiles
        ]
        if not implementation.model_datafiles:
            implementation.model_datafiles = [("", pcb_name, "PCBLib")]
            implementation.datafile_kind = "PCBLib"
        implementation.datafile_count = len(implementation.model_datafiles)

    records = [*symbol.raw_records, *(impl._raw_record for impl in _footprint_links(symbol))]
    for raw in records:
        if not raw:
            continue
        record = _record_fields(raw)
        if str(record.get("record")) != "45" or str(record.get("modeltype", "")).upper() != "PCBLIB":
            continue
        for key in raw:
            field = key.casefold().removeprefix("%utf8%")
            if field.startswith("modeldatafileentity") and field.removeprefix("modeldatafileentity").isdigit():
                raw[key] = pcb_name
            elif field == "modelname":
                raw[key] = footprint_name


def _signature_record(obj) -> dict:
    return {
        key: value for key, value in obj.serialize_to_record().items()
        if key.casefold() not in {"ownerindex", "indexinsheet", "__original_index__"}
    }


def _symbol_signature(symbol: AltiumSymbol) -> tuple:
    pin_text = tuple(
        tuple(
            tuple(getattr(settings, field.name) for field in fields(settings))
            for settings in (pin.name_settings, pin.designator_settings)
        )
        for pin in symbol.pins
    )
    objects = tuple((type(obj), _signature_record(obj)) for obj in symbol.objects)
    links = tuple(
        (impl.model_name, impl.model_type, impl.datafile_entity, tuple(impl.model_datafiles))
        for impl in symbol.implementations
    )
    return (
        symbol.original_name, symbol.description, symbol.part_count, objects, pin_text, links,
        dict(symbol._original_streams),
    )


def _verify_schlib(
    candidate: AltiumSchLib,
    expected: dict[str, tuple],
    expected_fonts: dict,
    footprint_link: tuple[str, str, str] | None,
) -> None:
    header = _record_fields(candidate.file_header)
    refs = [
        str(header.get(f"%utf8%libref{index}", header.get(f"libref{index}", "")))
        for index in range(len(expected))
    ]
    streams = {path.casefold() for path in candidate._source_streams}
    actual = {symbol.name: symbol for symbol in candidate.symbols}
    if (
        int(header.get("compcount", -1)) != len(expected)
        or not candidate._header_table_coherent
        or len({ref.casefold() for ref in refs}) != len(expected)
        or set(refs) != {symbol.original_name for symbol in candidate.symbols}
        or actual.keys() != expected.keys()
        or any(f"{storage}/Data".casefold() not in streams for storage in actual)
    ):
        raise ValueError("SchLib FileHeader, symbol table, or Data streams failed readback")
    if candidate.font_manager.fonts != expected_fonts:
        raise ValueError("SchLib font table changed during save")
    for name, symbol in actual.items():
        if _symbol_signature(symbol) != expected[name]:
            raise ValueError(f"SchLib symbol changed during save: {name}")
    if footprint_link is None:
        return
    name, pcb_name, footprint_name = footprint_link
    symbol = actual[name]
    links = _footprint_links(symbol)
    raw = [
        record
        for fields_ in symbol.raw_records
        if str((record := _record_fields(fields_)).get("record")) == "45"
        and str(record.get("modeltype", "")).upper() == "PCBLIB"
    ]
    if (
        not links
        or len(raw) != len(links)
        or any(
            impl.model_name != footprint_name
            or impl.datafile_entity != pcb_name
            or not impl.model_datafiles
            or any(entity != pcb_name for _, entity, _ in impl.model_datafiles)
            for impl in links
        )
        or any(
            record.get("%utf8%modeldatafileentity0", record.get("modeldatafileentity0")) != pcb_name
            for record in raw
        )
    ):
        raise ValueError(f"SchLib footprint link failed readback: {name} -> {pcb_name}/{footprint_name}")


def _write_sch_candidate(
    source: AltiumSchLib,
    existing: AltiumSchLib | None,
    removed: list[AltiumSymbol],
    work: Path,
    pcb_name: str | None,
    footprint_name: str,
    *,
    target_path: Path,
    allow_duplicate_fields: bool,
    schlib_warnings: list[str],
) -> Path:
    incoming = source.symbols[0]
    link = None
    if pcb_name is not None:
        _rewrite_footprint_links(incoming, pcb_name, footprint_name)
        link = (incoming.name, pcb_name, footprint_name)

    expected = {}
    if existing is not None:
        for symbol in removed:
            existing.remove_symbol(symbol)
        # Snapshot the retained symbols after correcting serializer field aliases.
        schlib_warnings.extend(dedupe_schlib_for_save(
            existing, allow_duplicate_fields=allow_duplicate_fields, source_path=target_path,
        ))
        expected = {symbol.name: _symbol_signature(symbol) for symbol in existing.symbols}
        if removed:
            # Save the subset before reusing a removed storage key so an
            # overwritten symbol cannot inherit that storage's side streams.
            pruned = work / "retained.SchLib"
            save_schlib(existing, pruned, allow_duplicate_fields=allow_duplicate_fields, source_path=target_path)
            existing = AltiumSchLib(pruned)

        # AltiumSchLib.merge takes the first font table without remapping later
        # inputs. Give the new symbol destination IDs before its PinTextData is
        # generated, then use the library's per-symbol merger on the loaded base.
        font_map = merge_schlib_fonts(existing.font_manager, source)
        for obj in incoming.objects:
            remap_font_ids(obj, font_map)
        source.font_manager = existing.font_manager
        source._bind_all_symbols_to_context()

    imported_path = work / "imported.SchLib"
    source.save(imported_path, sync_pin_text_data=True)
    imported = AltiumSchLib(imported_path)
    incoming = imported.symbols[0]
    expected[incoming.name] = _symbol_signature(incoming)
    expected_fonts = imported.font_manager.fonts
    candidate = imported_path
    if existing is not None:
        existing.font_manager = imported.font_manager
        _copy_symbol(existing, imported, incoming, incoming.name, incoming.original_name)
        existing._sync_file_header_font_table()
        candidate = work / "candidate.SchLib"
        # Only the imported symbol needed synchronization. Keep the retained
        # symbols' PinTextData and PinVerticalMarginData streams byte-for-byte.
        save_schlib(existing, candidate, allow_duplicate_fields=allow_duplicate_fields, source_path=target_path)

    _verify_schlib(AltiumSchLib(candidate), expected, expected_fonts, link)
    return candidate


def _pcb_signatures(
    library: AltiumPcbLib,
    excluded: str | None = None,
    *,
    only_names: set[str] | None = None,
) -> dict:
    model_entries = library.get_embedded_model_entries()
    result = {}
    for footprint in library.footprints:
        if footprint.name == excluded:
            continue
        if only_names is not None and footprint.name not in only_names:
            continue
        primitives = tuple(
            (type(primitive), hashlib.sha256(primitive.serialize_to_binary()).digest())
            for primitive in footprint.primitives
        )
        bodies = tuple(hashlib.sha256(body.serialize_to_binary()).digest() for body in footprint.component_bodies)
        models = tuple(
            (model.id, hashlib.sha256(model.embedded_data).digest(), hashlib.sha256(payload).digest())
            for _, model, payload in resolve_footprint_body_model_entries(deepcopy(footprint), model_entries)
        )
        result[footprint.name] = (primitives, bodies, models)
    return result


def _write_pcb_candidate(
    source: AltiumPcbLib,
    existing: AltiumPcbLib | None,
    removed_name: str | None,
    work: Path,
) -> Path:
    imported_path = work / "imported.PcbLib"
    source.save(imported_path)
    imported = AltiumPcbLib(imported_path)
    expected_incoming = _pcb_signatures(imported)
    if existing is None:
        return imported_path

    candidate = work / "candidate.PcbLib"
    merge_pcblib_raw(
        Path(existing.filepath),
        imported_path,
        candidate,
        removed_name=removed_name,
    )
    reloaded = AltiumPcbLib(candidate)
    removed_folded = removed_name.casefold() if removed_name is not None else None
    expected_parsed_names = {
        fp.name
        for fp in existing.footprints
        if removed_folded is None or fp.name.casefold() != removed_folded
    } | set(expected_incoming.keys())
    actual_parsed_names = {fp.name for fp in reloaded.footprints}
    if actual_parsed_names != expected_parsed_names:
        raise ValueError("PcbLib footprint table failed readback")

    actual_incoming = _pcb_signatures(reloaded, only_names=set(expected_incoming.keys()))
    for name, signature in expected_incoming.items():
        if actual_incoming.get(name) != signature:
            raise ValueError(f"PcbLib incoming footprint failed readback: {name}")
    return candidate


def _file_digest(path: Path) -> bytes | None:
    try:
        with path.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").digest()
    except FileNotFoundError:
        return None


@dataclass
class _Output:
    path: Path
    kind: str
    original: Path | None
    original_digest: bytes | None
    current: Path | None


def _output(outputs: dict[Path, _Output], tmp: Path, path: Path, kind: str) -> _Output:
    path = path.parent.resolve() / path.name
    cached = outputs.get(path)
    if cached is not None:
        if cached.kind != kind:
            raise ValueError(f"Output paths overlap at {path}")
        return cached
    digest = _file_digest(path)
    original = None
    if digest is not None:
        folder = tmp / f"baseline_{len(outputs)}"
        folder.mkdir()
        original = folder / path.name
        shutil.copyfile(path, original)
        if _file_digest(original) != digest:
            raise ValueError(f"Target changed while reading {path}")
    item = _Output(path, kind, original, digest, original)
    outputs[path] = item
    return item


def _exclusive_copy(source: Path, destination: Path) -> None:
    with source.open("rb") as reader:
        writer = destination.open("xb")
        try:
            with writer:
                shutil.copyfileobj(reader, writer)
                writer.flush()
                os.fsync(writer.fileno())
        except BaseException:
            destination.unlink(missing_ok=True)
            raise


def _backup(output: _Output) -> Path:
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    index = 0
    while True:
        if index == 0:
            suffix = ".bak"
        elif index == 1:
            suffix = f".{timestamp}.bak"
        else:
            suffix = f".{timestamp}_{index}.bak"
        destination = output.path.with_name(output.path.name + suffix)
        try:
            _exclusive_copy(output.original, destination)
            return destination
        except FileExistsError:
            index += 1


def _check_baseline(output: _Output) -> None:
    if _file_digest(output.path) != output.original_digest:
        raise RuntimeError(f"Target changed during import: {output.path}")


_PUBLISH_LOCK = Lock()


@contextmanager
def _publish_locks(paths: Iterable[Path]):
    if os.name != "nt":
        with _PUBLISH_LOCK:
            yield
        return

    # A named mutex coordinates separate Windows processes without writing a
    # lock file. Sort names so batches with overlapping targets cannot deadlock.
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateMutexW
    create.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    create.restype = wintypes.HANDLE
    wait = kernel.WaitForSingleObject
    wait.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    wait.restype = wintypes.DWORD
    release = kernel.ReleaseMutex
    release.argtypes = [wintypes.HANDLE]
    close = kernel.CloseHandle
    close.argtypes = [wintypes.HANDLE]

    handles = []
    try:
        for path in sorted(paths, key=lambda p: os.path.normcase(str(p))):
            identity = hashlib.sha256(os.path.normcase(str(path)).encode("utf-8", "surrogatepass"))
            handle = create(None, False, f"Local\\jlc2ad_{identity.hexdigest()}")
            if not handle:
                raise ctypes.WinError(ctypes.get_last_error())
            result = wait(handle, 30_000)
            if result not in (0, 0x80):  # WAIT_OBJECT_0 or WAIT_ABANDONED
                error = ctypes.get_last_error()
                close(handle)
                if result == 0x102:  # WAIT_TIMEOUT
                    raise TimeoutError(f"Timed out waiting to publish {path}")
                raise ctypes.WinError(error)
            handles.append(handle)
        yield
    finally:
        for handle in reversed(handles):
            release(handle)
            close(handle)


def _publish(outputs: Iterable[_Output], backup: bool) -> None:
    outputs = list(outputs)
    if not any(output.current != output.original for output in outputs):
        return
    with _publish_locks(output.path for output in outputs):
        for output in outputs:
            _check_baseline(output)
        _publish_prepared(outputs, backup)


def _publish_prepared(outputs: list[_Output], backup: bool) -> None:
    priority = {"pcblib": 0, "schlib": 1, "step": 2}
    stages = []
    installed = []
    backups = []
    pending_paths = set()
    try:
        for output in sorted(outputs, key=lambda item: priority[item.kind]):
            if output.current == output.original:
                continue
            _check_baseline(output)
            output.path.parent.mkdir(parents=True, exist_ok=True)
            pending = output.path.with_name(
                f"{output.path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.jlc2adtmp"
            )
            _exclusive_copy(output.current, pending)
            pending_paths.add(pending)
            stages.append((output, pending))

        for output, pending in stages:
            digest = _file_digest(pending)
            _check_baseline(output)
            if backup and output.original is not None and output.kind != "step":
                backups.append(_backup(output))
                _check_baseline(output)
            os.replace(pending, output.path)
            pending_paths.discard(pending)
            installed.append((output, pending, digest))
    except BaseException as error:
        rollback_errors = []
        for output, pending, digest in reversed(installed):
            try:
                if _file_digest(output.path) != digest:
                    raise RuntimeError("target changed after installation")
                if output.original is None:
                    output.path.unlink()
                else:
                    _exclusive_copy(output.original, pending)
                    pending_paths.add(pending)
                    os.replace(pending, output.path)
                    pending_paths.discard(pending)
            except Exception as rollback_error:
                rollback_errors.append(f"{output.path}: {rollback_error}")
        if rollback_errors:
            raise RuntimeError(f"{error}. Rollback failed for {'; '.join(rollback_errors)}") from error
        for path in backups:
            path.unlink(missing_ok=True)
        raise
    finally:
        for pending in pending_paths:
            pending.unlink(missing_ok=True)


def _output_path(value) -> Path | None:
    if value is None:
        return None
    path = Path(value).absolute()
    return path.parent.resolve() / path.name


def _prepare_library_changes(
    converted: ConvertedPart,
    sch: _Output | None,
    pcb: _Output | None,
    on_conflict: str,
    batch_footprints: dict[tuple[Path, str], str],
    work: Path,
    outcome: PartOutcome,
    *,
    allow_duplicate_fields: bool,
    schlib_warnings: list[str],
) -> tuple[list[tuple[_Output, Path]], tuple[Path, str] | None]:
    changes = []
    old_sch = None
    if sch is not None and sch.current is not None:
        old_sch, warnings = load_schlib(
            sch.current, allow_duplicate_fields=allow_duplicate_fields,
            work_dir=work, source_path=sch.path,
        )
        schlib_warnings.extend(warnings)
    old_pcb = AltiumPcbLib(pcb.current) if pcb is not None and pcb.current is not None else None
    collisions = _symbol_conflicts(old_sch, converted.schlib.symbols[0], converted.lcsc) if sch is not None else []
    footprint_name = converted.footprint_name
    existing_fp_name = None
    if pcb is not None and pcb.current is not None:
        existing_fp_name = next(
            (
                name
                for name in read_pcblib_footprint_names(pcb.current)
                if name.casefold() == footprint_name.casefold()
            ),
            None,
        )
        if existing_fp_name is None and old_pcb is not None:
            existing_fp_name = next(
                (fp.name for fp in old_pcb.footprints if fp.name.casefold() == footprint_name.casefold()),
                None,
            )
    footprint_key = (pcb.path, footprint_name.casefold()) if pcb is not None else None
    first = batch_footprints.get(footprint_key) if footprint_key is not None else None
    batch_reuse = existing_fp_name is not None and first is not None and first != converted.lcsc

    if on_conflict == "error":
        if collisions:
            names = ", ".join(symbol.original_name for symbol in collisions)
            raise ValueError(f"conflict: symbol {names} already exists in {sch.path.name}")
        if existing_fp_name is not None and not batch_reuse:
            raise ValueError(f"conflict: footprint {existing_fp_name} already exists in {pcb.path.name}")

    if pcb is not None:
        if existing_fp_name is not None and (batch_reuse or on_conflict == "skip"):
            outcome.footprint_action = "reused"
            footprint_name = existing_fp_name
        else:
            removed = existing_fp_name
            candidate = _write_pcb_candidate(converted.pcblib, old_pcb, removed, work)
            changes.append((pcb, candidate))
            outcome.footprint_action = "overwritten" if removed is not None else "added"
    if sch is not None:
        if collisions and on_conflict == "skip":
            outcome.symbol_action = "skipped"
        else:
            candidate = _write_sch_candidate(
                converted.schlib, old_sch, collisions, work,
                pcb.path.name if pcb is not None else None, footprint_name,
                target_path=sch.path, allow_duplicate_fields=allow_duplicate_fields,
                schlib_warnings=schlib_warnings,
            )
            changes.append((sch, candidate))
            outcome.symbol_action = "overwritten" if collisions else "added"
    return changes, footprint_key


def _prepare_step_changes(
    downloaded: list[FetchedModel],
    step_dir: Path,
    outputs: dict[Path, _Output],
    tmp: Path,
    work: Path,
    on_conflict: str,
    outcome: PartOutcome,
) -> list[tuple[_Output, Path]]:
    if not downloaded:
        outcome.step_action = "unavailable"
        return []
    changes = []
    step_action = "skipped"
    for index, model in enumerate(downloaded, start=1):
        suffix = f"_{index}" if len(downloaded) > 1 else ""
        name = f"{outcome.lcsc}{suffix}.step"
        item = _output(outputs, tmp, step_dir / name, "step")
        exists = item.current is not None
        if exists and on_conflict == "error":
            raise ValueError(f"conflict: STEP file {name} already exists")
        if exists and on_conflict == "skip":
            continue
        candidate = work / name
        candidate.write_bytes(model.step_bytes)
        changes.append((item, candidate))
        if exists:
            step_action = "overwritten"
        elif step_action == "skipped":
            step_action = "added"
    outcome.step_action = step_action
    return changes


def import_parts(
    part_ids: Iterable[str] | str,
    *,
    schlib_path: Path | str | None = None,
    pcblib_path: Path | str | None = None,
    step_dir: Path | str | None = None,
    out_dir: Path | str | None = None,
    per_part: bool = False,
    on_conflict: str = "skip",
    embed_3d: bool = True,
    require_3d: bool = False,
    backup: bool = False,
    restyle: bool = True,
    style_profile: StyleProfile | dict | None = None,
    fetcher: Callable[..., FetchedPart] | None = None,
    progress_callback: Callable[[PartOutcome], None] | None = None,
    parallel_fetch: bool | None = None,
    allow_duplicate_fields: bool = True,
) -> ImportSummary:
    """Generate and verify all candidates before replacing any output files.

    The optional progress callback reports each part after preparation. The
    returned summary confirms publication of those prepared outputs.
    """
    ids = _part_ids(part_ids)
    if not any(value is not None for value in (schlib_path, pcblib_path, step_dir, out_dir)):
        raise ValueError("At least one output target is required")
    if out_dir is not None and (schlib_path is not None or pcblib_path is not None):
        raise ValueError("--out-dir cannot be combined with --schlib or --pcblib")
    if per_part and out_dir is None:
        raise ValueError("--per-part requires --out-dir")
    if on_conflict not in {"skip", "overwrite", "error"}:
        raise ValueError("on_conflict must be skip, overwrite, or error")

    sch_path, pcb_path, steps, folder = map(_output_path, (schlib_path, pcblib_path, step_dir, out_dir))
    if folder is not None and not per_part:
        sch_path, pcb_path = folder / "jlc2ad.SchLib", folder / "jlc2ad.PcbLib"
    if sch_path is not None and sch_path == pcb_path:
        raise ValueError("SchLib and PcbLib targets must be separate files")
    export_libraries = sch_path is not None or pcb_path is not None or per_part
    get_part = fetcher or fetch.fetch_part
    summary = ImportSummary(
        schlib_path=str(sch_path) if sch_path is not None else None,
        pcblib_path=str(pcb_path) if pcb_path is not None else None,
        step_dir=str(steps) if steps is not None else None,
        out_dir=str(folder) if folder is not None else None,
    )

    with tempfile.TemporaryDirectory(prefix="jlc2ad_") as name:
        tmp = Path(name)
        outputs: dict[Path, _Output] = {}
        batch_footprints: dict[tuple[Path, str], str] = {}
        preflight_warnings: list[str] = []
        reported_schlib_warnings: set[str] = set()
        if sch_path is not None:
            state = _output(outputs, tmp, sch_path, "schlib")
            if state.current is not None:
                _, preflight_warnings = load_schlib(
                    state.current, allow_duplicate_fields=allow_duplicate_fields,
                    work_dir=tmp, source_path=state.path,
                )
        if pcb_path is not None:
            state = _output(outputs, tmp, pcb_path, "pcblib")
            if state.current is not None:
                AltiumPcbLib(state.current)

        need_3d = (export_libraries and embed_3d) or steps is not None
        use_parallel = (fetcher is None if parallel_fetch is None else bool(parallel_fetch)) and len(ids) > 1
        prefetch_pool = (
            ThreadPoolExecutor(max_workers=min(4, len(ids)), thread_name_prefix="jlc2ad-impfetch")
            if use_parallel
            else None
        )
        prefetch_futures = (
            [prefetch_pool.submit(_fetch_part, get_part, cid, need_3d) for cid in ids]
            if prefetch_pool is not None
            else None
        )
        try:
            for index, cid in enumerate(ids):
                work = tmp / str(index)
                work.mkdir()
                outcome = PartOutcome(lcsc=cid)
                schlib_warnings = preflight_warnings if index == 0 else []
                try:
                    part = (
                        prefetch_futures[index].result()
                        if prefetch_futures is not None
                        else _fetch_part(get_part, cid, need_3d)
                    )
                    downloaded = _downloaded(part)
                    outcome.warnings.extend(part.warnings)
                    sch = folder / f"{cid}.SchLib" if per_part else sch_path
                    pcb = folder / f"{cid}.PcbLib" if per_part else pcb_path
                    converted = convert_part(
                        part, embed_3d=export_libraries and embed_3d, restyle=restyle,
                        style_profile=style_profile, target_pcblib_name=pcb.name if pcb is not None else None,
                        temp_dir=work,
                    )
                    outcome.warnings = list(dict.fromkeys([*outcome.warnings, *converted.warnings]))
                    outcome.blockers = list(converted.blockers)
                    if converted.blockers:
                        raise ValueError("Conversion blocked: " + "; ".join(converted.blockers))

                    changes = []
                    footprint_key = None
                    if export_libraries:
                        if require_3d and converted.embedded_model_count == 0:
                            raise ValueError(f"{cid} has no usable embedded 3D STEP model")
                        changes, footprint_key = _prepare_library_changes(
                            converted,
                            _output(outputs, tmp, sch, "schlib") if sch is not None else None,
                            _output(outputs, tmp, pcb, "pcblib") if pcb is not None else None,
                            on_conflict, batch_footprints, work, outcome,
                            allow_duplicate_fields=allow_duplicate_fields, schlib_warnings=schlib_warnings,
                        )
                    elif require_3d and not downloaded:
                        raise ValueError(f"{cid} has no downloaded 3D STEP model")

                    if steps is not None:
                        if not downloaded:
                            outcome.warnings.append(f"{cid} has no downloaded STEP model to export")
                        changes.extend(_prepare_step_changes(downloaded, steps, outputs, tmp, work, on_conflict, outcome))

                    for output, candidate in changes:
                        output.current = candidate
                        outcome.paths.append(str(output.path))
                    if footprint_key is not None:
                        batch_footprints.setdefault(footprint_key, cid)
                    if not changes:
                        outcome.status = "skipped"
                except Exception as error:
                    outcome.status = "failed"
                    outcome.error = str(error) or type(error).__name__
                    outcome.symbol_action = None
                    outcome.footprint_action = None
                    outcome.step_action = None
                new_warnings = [
                    warning for warning in schlib_warnings if warning not in reported_schlib_warnings
                ]
                reported_schlib_warnings.update(new_warnings)
                outcome.warnings = list(dict.fromkeys([*outcome.warnings, *new_warnings]))
                summary.outcomes.append(outcome)
                if progress_callback is not None:
                    progress_callback(outcome)
        finally:
            if prefetch_pool is not None:
                prefetch_pool.shutdown(wait=False, cancel_futures=True)

        _publish(outputs.values(), backup)
    return summary


def inspect_parts(
    part_ids: Iterable[str] | str,
    *,
    include_3d: bool = True,
    restyle: bool = True,
    style_profile: StyleProfile | dict | None = None,
    fetcher: Callable[..., FetchedPart] | None = None,
) -> list[InspectResult]:
    """Fetch and convert each part for inspection, with no output files."""
    get_part = fetcher or fetch.fetch_part
    results = []
    with tempfile.TemporaryDirectory(prefix="jlc2ad_") as name:
        tmp = Path(name)
        for cid in _part_ids(part_ids):
            result = InspectResult(lcsc=cid)
            try:
                part = _fetch_part(get_part, cid, include_3d)
                result.available_model_count = len(_downloaded(part))
                result.warnings.extend(part.warnings)
                converted = convert_part(
                    part, embed_3d=include_3d, restyle=restyle, style_profile=style_profile, temp_dir=tmp,
                )
                result.design_item_id = converted.design_item_id
                result.comment = converted.comment
                result.footprint_name = converted.footprint_name
                result.pin_count = converted.pin_count
                result.pad_count = converted.pad_count
                result.embedded_model_count = converted.embedded_model_count
                result.blockers = list(converted.blockers)
                result.warnings = list(dict.fromkeys([*result.warnings, *converted.warnings]))
                result.convertible = not converted.blockers
            except Exception as error:
                result.error = str(error) or type(error).__name__
                result.blockers.append(result.error)
            results.append(result)
    return results


def list_library(
    *,
    schlib_path: Path | str | None = None,
    pcblib_path: Path | str | None = None,
    allow_duplicate_fields: bool = True,
) -> LibraryInventory:
    """Read native inventory metadata without changing either library."""
    if schlib_path is None and pcblib_path is None:
        raise ValueError("At least one library is required")
    inventory = LibraryInventory(
        schlib_path=str(schlib_path) if schlib_path is not None else None,
        pcblib_path=str(pcblib_path) if pcblib_path is not None else None,
    )
    if schlib_path is not None:
        library, inventory.warnings = load_schlib(Path(schlib_path), allow_duplicate_fields=allow_duplicate_fields)
        inventory.symbols = [
            {
                "storage_key": symbol.name,
                "name": symbol.original_name,
                "lcsc": _parameter(symbol, "lcsc"),
                "comment": _parameter(symbol, "comment"),
                "footprints": [impl.model_name for impl in _footprint_links(symbol)],
                "pin_count": len(symbol.pins),
            }
            for symbol in library.symbols
        ]
        inventory.symbol_count = len(inventory.symbols)
    if pcblib_path is not None:
        library = AltiumPcbLib.from_file(Path(pcblib_path))
        inventory.footprints = [
            {"name": footprint.name, "pad_count": len(footprint.pads), "body_count": len(footprint.component_bodies)}
            for footprint in library.footprints
        ]
        inventory.footprint_count = len(inventory.footprints)
        inventory.embedded_model_count = len(library.embedded_model_summaries())
    return inventory
