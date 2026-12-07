"""Compatibility layer for duplicate fields in existing SchLib records."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
import struct
from tempfile import TemporaryDirectory

from altium_monkey import AltiumSchLib
from altium_monkey.altium_ole import AltiumOleFile, AltiumOleWriter
from altium_monkey.altium_serializer import _parse_ascii_integer
from altium_monkey.altium_schlib_container import (
    SchLibContainerError,
    _SchLibBudget,
    _SchLibReadLimits,
    _count_field_pairs,
    _decode_field_pair,
    _read_record_frame,
    _snapshot_container,
    _text_record_body,
    parse_byte_record,
)


_LIMITS = _SchLibReadLimits()
_ROOT_TEXT_STREAMS = {"fileheader", "sectionkeys", "libadditional"}
_COMPONENT_FIELD_SPELLINGS = {
    "uniqueid": "UniqueID",
    "partcount": "PartCount",
    "displaymode": "DisplayMode",
    "displaymodecount": "DisplayModeCount",
}


def _duplicate_field(error: Exception) -> bool:
    return (
        isinstance(error, SchLibContainerError)
        and error.kind == "duplicate"
        and str(error).startswith("duplicate field ")
    )


def _text_stream(stream: str | None) -> bool:
    if stream is None:
        return False
    parts = stream.casefold().split("/")
    return (len(parts) == 1 and parts[0] in _ROOT_TEXT_STREAMS) or (
        len(parts) == 2 and parts[1] in {"data", "additional"}
    )


def _location(path: Path, stream: str | None, record_index: int | None) -> str:
    return (
        f"SchLib {path}, stream {stream or '<container>'}, "
        f"record {record_index if record_index is not None else 'unavailable'}"
    )


def _frames(data: bytes, stream: str) -> Iterator[tuple[int, int, int, int, bytes]]:
    offset = 0
    index = 0
    while offset < len(data):
        try:
            mode, payload, _, end, _ = _read_record_frame(data, offset, stream, _LIMITS)
        except SchLibContainerError as error:
            error.record_index = index
            raise
        yield index, offset, end, mode, payload
        offset = end
        index += 1


def _error_record_index(path: Path, error: SchLibContainerError) -> int | None:
    if error.record_index is not None:
        return error.record_index
    if _text_stream(error.stream) and error.byte_offset is not None:
        try:
            with AltiumOleFile(str(path)) as ole:
                data = ole.openstream(error.stream.split("/"))
            for index, start, end, _, _ in _frames(data, error.stream):
                if start <= error.byte_offset < end:
                    return index
        except SchLibContainerError as frame_error:
            if frame_error.byte_offset == error.byte_offset:
                return frame_error.record_index
        except (OSError, ValueError, struct.error):
            pass
    if (error.stream or "").casefold() in _ROOT_TEXT_STREAMS and error.kind != "missing":
        return 0  # Each of these streams contains one text record.
    return None


def _with_context(
    path: Path, source_path: Path, error: Exception, *, allow_duplicate_fields: bool
) -> Exception:
    if not isinstance(error, SchLibContainerError):
        message = f"{_location(source_path, None, None)}: {error}"
        if isinstance(error, OSError):
            return type(error)(error.errno, message, str(source_path))
        return ValueError(message)
    index = _error_record_index(path, error)
    message = f"{_location(source_path, error.stream, index)}: {error}"
    if not allow_duplicate_fields and _duplicate_field(error) and _text_stream(error.stream):
        message += ". Enable the SchLib duplicate-field checkbox in the GUI or remove --no-allow-dup-fields."
    return SchLibContainerError(
        error.kind, message, stream=error.stream, record_index=index, byte_offset=error.byte_offset
    )


def _frame_with_pairs(body: bytes, pairs: list[bytes]) -> bytes:
    # The parser treats leading/trailing pipes as delimiters, separate from empty pairs.
    leading = b"|" if body.startswith(b"|") or (pairs and not pairs[0]) else b""
    trailing = b"|" if body.endswith(b"|") else b""
    payload = leading + b"|".join(pairs) + trailing + b"\0"
    return struct.pack("<I", len(payload)) + payload


def _data_field_spelling(stream: str, index: int, key: str, pair: bytes) -> bytes:
    if not stream.casefold().endswith("/data"):
        return pair
    folded = key.casefold()
    # Upstream validates RECORD case-insensitively, but requires the uppercase
    # form when constructing typed objects. The component root also looks up
    # a few fields by exact spelling. Keep the final value bytes in either case.
    if folded == "record":
        spelling = "RECORD"
    elif index == 0 and key != key.upper():
        spelling = _COMPONENT_FIELD_SPELLINGS.get(folded, key)
    else:
        return pair
    return pair if key == spelling else spelling.encode("ascii") + b"=" + pair.partition(b"=")[2]


def _scan_text_stream(
    data: bytes,
    stream: str,
    source: Path,
    budget: _SchLibBudget,
    *,
    allow_duplicate_fields: bool,
) -> tuple[bytes, list[str]]:
    warnings = []
    output = bytearray()
    unchanged_start = 0
    field_total = 0
    for index, start, end, mode, payload in _frames(data, stream):
        try:
            budget.consume_record(stream, index + 1)
            if mode == 1:
                continue
            pair_count = _count_field_pairs(payload, stream, start)
            field_total += pair_count
            budget.consume_field_pairs(stream, field_total, pair_count)
            body = _text_record_body(payload, stream, start, allow_terminal_nul_padding=False)
            pairs = parse_byte_record(body)
        except SchLibContainerError as error:
            error.stream = stream
            error.record_index = index
            raise

        seen: dict[str, tuple[int, str, str]] = {}
        discarded = []
        for pair_index, pair in enumerate(pairs):
            if not pair:
                continue
            key, value = _decode_field_pair(pair, stream, index, pair_index, _LIMITS)
            folded = key.casefold()
            if folded in seen:
                if not allow_duplicate_fields:
                    raise SchLibContainerError(
                        "duplicate", f"duplicate field {key}", stream=stream, record_index=index
                    )
                old_index, _, old_value = seen[folded]
                discarded.append((old_index, folded, old_value))
            seen[folded] = pair_index, key, value
        if not discarded:
            continue

        dropped_indices = {pair_index for pair_index, _, _ in discarded}
        for _, folded, old_value in discarded:
            last_index, key, new_value = seen[folded]
            pairs[last_index] = _data_field_spelling(stream, index, key, pairs[last_index])
            details = (
                "with the same value was deduplicated" if old_value == new_value
                else f"kept its last value: {old_value} -> {new_value}"
            )
            warnings.append(f"{_location(source, stream, index)}: duplicate field {key} {details}")
        retained = [pair for pair_index, pair in enumerate(pairs) if pair_index not in dropped_indices]
        output.extend(data[unchanged_start:start])
        output.extend(_frame_with_pairs(body, retained))
        unchanged_start = end

    if not output:
        return data, []
    output.extend(data[unchanged_start:])
    return bytes(output), list(dict.fromkeys(warnings))


def _scan_streams(
    streams: dict[str, bytes],
    stream_names: Iterator[str],
    source: Path,
    *,
    allow_duplicate_fields: bool,
) -> tuple[dict[str, bytes], list[str]]:
    changes = {}
    warnings = []
    budget = _SchLibBudget(_LIMITS)
    for stream in stream_names:
        payload, stream_warnings = _scan_text_stream(
            streams[stream], stream, source, budget, allow_duplicate_fields=allow_duplicate_fields
        )
        if stream_warnings:
            changes[stream] = payload
            warnings.extend(stream_warnings)
    return changes, warnings


def _read_repaired(
    path: Path,
    work_dir: Path | None,
    changes: dict[str, bytes],
    streams: dict[str, bytes],
    storages: tuple[str, ...],
    clsid: bytes,
) -> AltiumSchLib:
    with TemporaryDirectory(prefix="schlib_compat_", dir=work_dir) as temporary:
        repaired = Path(temporary) / path.name
        writer = AltiumOleWriter(clsid=clsid)
        for storage in storages:
            writer.addEntry(storage, storage=True)
        for name, payload in streams.items():
            writer.add_stream(name, changes.get(name, payload))
        writer.write(repaired)
        library = AltiumSchLib(repaired)
    library.filepath = path
    return library


def _load_schlib(
    path: Path, source: Path, work_dir: Path | None, allow_duplicate_fields: bool
) -> tuple[AltiumSchLib, list[str]]:
    try:
        library = AltiumSchLib(path)
    except SchLibContainerError as error:
        if not allow_duplicate_fields or not _duplicate_field(error) or not _text_stream(error.stream):
            raise
        with AltiumOleFile(str(path)) as ole:
            streams, storages = _snapshot_container(ole, path.stat().st_size, _LIMITS)
            clsid = ole.root.clsid
        symbol_storages = {
            name.rsplit("/", 1)[0].casefold()
            for name in streams
            if name.count("/") == 1 and name.casefold().endswith("/data")
        }
        targets = (
            stream for stream in streams
            if _text_stream(stream)
            and ("/" not in stream or stream.rsplit("/", 1)[0].casefold() in symbol_storages)
        )
        changes, warnings = _scan_streams(streams, targets, source, allow_duplicate_fields=True)
        if not changes:
            raise
        return _read_repaired(path, work_dir, changes, streams, storages, clsid), warnings

    # The native reader validates the managed text streams in the common case.
    # It preserves symbol Additional streams without parsing if there is no LibAdditional.
    if library._lib_additional_header is None:
        additional_paths = (f"{symbol.name}/additional".casefold() for symbol in library.symbols)
        targets = (
            library._source_stream_paths_by_fold[name]
            for name in additional_paths
            if name in library._source_stream_paths_by_fold
        )
        original_streams = library._source_streams
        changes, warnings = _scan_streams(
            original_streams, targets, source, allow_duplicate_fields=allow_duplicate_fields
        )
        if changes:
            with AltiumOleFile(str(path)) as ole:
                streams, storages = _snapshot_container(ole, path.stat().st_size, _LIMITS)
                clsid = ole.root.clsid
            if any(streams.get(name) != original_streams[name] for name in changes):
                raise ValueError("source stream changed while repairing the existing SchLib")
            library = _read_repaired(path, work_dir, changes, streams, storages, clsid)
            return library, warnings
    return library, []


def load_schlib(
    path: Path,
    *,
    allow_duplicate_fields: bool = True,
    work_dir: Path | None = None,
    source_path: Path | None = None,
) -> tuple[AltiumSchLib, list[str]]:
    """Load an existing library, copying it only when text records need repair."""
    try:
        return _load_schlib(path, source_path or path, work_dir, allow_duplicate_fields)
    except (OSError, ValueError, struct.error) as error:
        raise _with_context(
            path, source_path or path, error, allow_duplicate_fields=allow_duplicate_fields
        ) from error


def _same_save_value(key: str, original: object, serialized: object) -> bool:
    if original == serialized:
        return True
    if not key.casefold().endswith("_frac"):
        return False
    # Fraction fields are signed 32-bit integer wire values. Allow equivalent
    # decimal spellings without converting through a floating-point coordinate.
    try:
        limits = (-(1 << 31), (1 << 31) - 1)
        return _parse_ascii_integer(original, *limits) == _parse_ascii_integer(serialized, *limits)
    except (TypeError, ValueError):
        return False


def _save_casing_changes(obj: object) -> dict[str, tuple[str, object]]:
    raw_record = getattr(obj, "_raw_record", None)
    if not raw_record or raw_record.get("__BINARY_RECORD__"):
        return {}
    serialized = obj.serialize_to_record()
    spellings = {}
    collisions: dict[str, list[str]] = {}
    for key in serialized:
        folded = key.casefold()
        first = spellings.setdefault(folded, key)
        if first != key:
            collisions.setdefault(folded, [first]).append(key)
    if not collisions:
        return {}
    raw = dict(raw_record)
    changes = {}
    for variants in collisions.values():
        if len(variants) != 2:
            continue
        key, other = variants
        if key not in raw:
            key, other = other, key
        if key not in raw or other in raw or not other.isascii():
            continue
        if serialized[key] == raw[key] and _same_save_value(key, raw[key], serialized[other]):
            changes[key] = other, serialized[other]
    if not changes:
        return {}

    # Keep the position in the original record. Recheck that this rename
    # changes only the duplicate key and leaves the full record signature intact.
    obj._raw_record = type(raw_record)(_renamed_record(raw, changes))
    accepted = False
    try:
        accepted = obj.serialize_to_record() == {
            key: value for key, value in serialized.items() if key not in changes
        }
    finally:
        if not accepted:
            obj._raw_record = raw_record
    return changes if accepted else {}


def _renamed_record(
    raw: dict[str, object], changes: dict[str, tuple[str, object]]
) -> dict[str, object]:
    return dict(changes.get(key, (key, value)) for key, value in raw.items())


def _normalize_additional(
    data: bytes, stream: str, changes: dict[int, dict[str, tuple[str, object]]]
) -> bytes:
    output = bytearray()
    for index, start, end, mode, payload in _frames(data, stream):
        case_changes = changes.get(index)
        if not case_changes or mode == 1:
            output.extend(data[start:end])
            continue
        body = _text_record_body(payload, stream, start, allow_terminal_nul_padding=False)
        pairs = parse_byte_record(body)
        for pair_index, pair in enumerate(pairs):
            if not pair:
                continue
            key, value = _decode_field_pair(pair, stream, index, pair_index, _LIMITS)
            if key not in case_changes:
                continue
            other, normalized_value = case_changes[key]
            wire_value = pair.partition(b"=")[2]
            if value != normalized_value:
                wire_value = str(normalized_value).encode("ascii")
            replacement = other.encode("ascii") + b"=" + wire_value
            if _decode_field_pair(replacement, stream, index, pair_index, _LIMITS)[1] != normalized_value:
                raise SchLibContainerError(
                    "malformed", f"cannot preserve field value when normalizing {key}",
                    stream=stream, record_index=index,
                )
            pairs[pair_index] = replacement
        output.extend(_frame_with_pairs(body, pairs))
    return bytes(output)


def dedupe_schlib_for_save(
    library: AltiumSchLib,
    *,
    allow_duplicate_fields: bool = True,
    source_path: Path | None = None,
) -> list[str]:
    """Normalize old spellings that create equivalent duplicates during save.

    Call before taking the retained symbol signatures. The native writer and
    the final readback both remain strict.
    """
    if not allow_duplicate_fields:
        return []
    source = source_path or library.filepath or Path("<existing library>")
    warnings = []
    for symbol in library.symbols:
        additional = next((name for name in symbol._original_streams if name.casefold() == "additional"), None)
        # Match the native writer's Data synchronization set. The remaining
        # typed objects keep their original raw records during a retained save.
        data_members = {
            id(obj) for obj in (
                *symbol.graphic_primitives, *symbol.images, *symbol.labels,
                *symbol.designators, *symbol.parameters,
            )
        }
        additional_changes = {}
        for obj in symbol.objects:
            is_additional = getattr(obj, "_source_stream", "Data") == "Additional"
            if is_additional and not symbol._is_additional_save_member(obj):
                continue
            if not is_additional and id(obj) not in data_members:
                continue
            index_attr = "_additional_stream_record_index" if is_additional else "_record_index"
            index = getattr(obj, index_attr, None)
            if not isinstance(index, int):
                continue
            changes = _save_casing_changes(obj)
            if not changes:
                continue
            stream = f"{symbol.name}/{additional if is_additional else 'Data'}"
            if is_additional:
                additional_changes[index] = changes
                row = symbol._additional_raw_records[index]
                symbol._additional_raw_records[index] = _renamed_record(row, changes)
            for old_key, (new_key, _) in changes.items():
                warnings.append(
                    f"{_location(source, stream, index)}: normalized field casing "
                    f"{old_key} -> {new_key} to prevent a duplicate on save"
                )
        if additional_changes:
            stream = f"{symbol.name}/{additional}"
            try:
                symbol._original_streams[additional] = _normalize_additional(
                    symbol._original_streams[additional], stream, additional_changes
                )
            except SchLibContainerError as error:
                raise _with_context(source, source, error, allow_duplicate_fields=True) from error
    return warnings


def save_schlib(
    library: AltiumSchLib,
    path: Path,
    *,
    allow_duplicate_fields: bool = True,
    source_path: Path | None = None,
) -> None:
    """Run the native strict save and report failures against the existing library."""
    try:
        library.save(path, sync_pin_text_data=False)
    except (OSError, ValueError, struct.error) as error:
        raise _with_context(
            path, source_path or library.filepath or path, error,
            allow_duplicate_fields=allow_duplicate_fields,
        ) from error
