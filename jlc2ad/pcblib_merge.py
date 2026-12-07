"""Lossless raw-OLE-stream merge for existing Altium .PcbLib libraries.

Appends or replaces a single newly-authored footprint inside an existing .PcbLib
without deserializing or re-serializing untouched historical footprints, native
library-level streams, or legacy (e.g. GBK / UNICODE=EXISTS) 3D model records.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
from pathlib import Path
import re
import struct

from altium_monkey.altium_ole import AltiumOleFile, AltiumOleWriter
from altium_monkey.altium_pcblib import (
    PcbLibSectionKeys,
    _sanitize_ole_name,
)

_RESERVED_ROOT_STORAGES = {"library", "fileversioninfo"}
_MODEL_ID_RE = re.compile(rb"(?:^|\|)ID=(\{[^|\x00]+\})", re.IGNORECASE)
_TOC_NAME_RE = re.compile(rb"^Name=([^|\r\n]*)", re.IGNORECASE)


@dataclass(frozen=True)
class _OleSnapshot:
    clsid: bytes
    storages: tuple[str, ...]
    streams: dict[str, bytes]


@dataclass(frozen=True)
class _LibraryDataParts:
    header_block: bytes
    entries: list[tuple[bytes, str]]  # (raw_subrecord, decoded_name)
    trailing: bytes


@dataclass(frozen=True)
class _SectionKeyEntryRaw:
    raw_pair: bytes
    full_name: str
    ole_key: str


@dataclass(frozen=True)
class _ModelRecordRaw:
    raw_record: bytes
    model_id_upper: str | None
    payload: bytes | None


def _decode_legacy_text(raw: bytes) -> str:
    for encoding in ("utf-8", "gb18030", "cp1252"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("latin1", errors="replace")


def _snapshot_ole(path: Path) -> _OleSnapshot:
    with AltiumOleFile(str(path)) as ole:
        clsid = bytes(ole.root.clsid)
        storages: list[str] = []
        streams: dict[str, bytes] = {}
        for entry in ole.listdir(streams=False, storages=True):
            storages.append("/".join(entry))
        for entry in ole.listdir(streams=True, storages=False):
            key = "/".join(entry)
            streams[key] = ole.openstream(entry)
    return _OleSnapshot(clsid=clsid, storages=tuple(storages), streams=streams)


def _find_stream_key(streams: dict[str, bytes], target: str) -> str | None:
    if target in streams:
        return target
    folded = target.casefold()
    for key in streams:
        if key.casefold() == folded:
            return key
    return None


def _parse_library_data(data: bytes) -> _LibraryDataParts:
    if len(data) < 4:
        raise ValueError("Invalid PcbLib Library/Data stream: truncated header length")
    header_len = struct.unpack("<I", data[0:4])[0]
    offset = 4 + header_len
    if offset > len(data):
        raise ValueError("Invalid PcbLib Library/Data stream: truncated header")
    header_block = data[0:offset]
    if offset == len(data):
        return _LibraryDataParts(header_block=header_block, entries=[], trailing=b"")
    if offset + 4 > len(data):
        raise ValueError("Invalid PcbLib Library/Data stream: truncated footprint count")
    count = struct.unpack("<I", data[offset : offset + 4])[0]
    offset += 4
    entries: list[tuple[bytes, str]] = []
    for _ in range(count):
        if offset + 4 > len(data):
            raise ValueError("Invalid PcbLib Library/Data stream: truncated name length")
        subrecord_len = struct.unpack("<I", data[offset : offset + 4])[0]
        end = offset + 4 + subrecord_len
        if subrecord_len < 1 or end > len(data):
            raise ValueError("Invalid PcbLib Library/Data stream: truncated name subrecord")
        raw_subrecord = data[offset:end]
        str_len = data[offset + 4]
        if 1 + str_len > subrecord_len:
            raise ValueError("Invalid PcbLib Library/Data stream: invalid Pascal string length")
        name_bytes = data[offset + 5 : offset + 5 + str_len]
        entries.append((raw_subrecord, _decode_legacy_text(name_bytes)))
        offset = end
    return _LibraryDataParts(
        header_block=header_block,
        entries=entries,
        trailing=data[offset:],
    )


def _serialize_library_data(parts: _LibraryDataParts) -> bytes:
    buf = bytearray(parts.header_block)
    buf.extend(struct.pack("<I", len(parts.entries)))
    for raw_subrecord, _ in parts.entries:
        buf.extend(raw_subrecord)
    buf.extend(parts.trailing)
    return bytes(buf)


def _read_pascal_raw(data: bytes, offset: int) -> tuple[bytes, str, int]:
    if offset + 4 > len(data):
        raise ValueError("Invalid PcbLib SectionKeys stream: truncated subrecord length")
    sr_len = struct.unpack("<I", data[offset : offset + 4])[0]
    end = offset + 4 + sr_len
    if sr_len < 1 or end > len(data):
        raise ValueError("Invalid PcbLib SectionKeys stream: truncated subrecord")
    pascal_len = data[offset + 4]
    if 1 + pascal_len > sr_len:
        raise ValueError("Invalid PcbLib SectionKeys stream: invalid Pascal string length")
    raw_bytes = data[offset + 5 : offset + 5 + pascal_len]
    return data[offset:end], _decode_legacy_text(raw_bytes), end


def _parse_section_keys(data: bytes | None) -> list[_SectionKeyEntryRaw]:
    if not data or len(data) < 4:
        return []
    count = struct.unpack("<I", data[0:4])[0]
    offset = 4
    entries: list[_SectionKeyEntryRaw] = []
    for _ in range(count):
        raw_full, full_name, offset = _read_pascal_raw(data, offset)
        raw_key, ole_key, offset = _read_pascal_raw(data, offset)
        entries.append(
            _SectionKeyEntryRaw(
                raw_pair=raw_full + raw_key,
                full_name=full_name,
                ole_key=ole_key,
            )
        )
    return entries


def _serialize_section_keys(entries: list[_SectionKeyEntryRaw]) -> bytes:
    buf = bytearray(struct.pack("<I", len(entries)))
    for entry in entries:
        buf.extend(entry.raw_pair)
    return bytes(buf)


def _build_section_key_entry(full_name: str, ole_key: str) -> _SectionKeyEntryRaw:
    raw_pair = (
        PcbLibSectionKeys._build_pascal_subrecord(full_name)
        + PcbLibSectionKeys._build_pascal_subrecord(ole_key)
    )
    return _SectionKeyEntryRaw(raw_pair=raw_pair, full_name=full_name, ole_key=ole_key)


def _parse_models_data(
    models_data: bytes | None, streams: dict[str, bytes]
) -> tuple[list[_ModelRecordRaw], bytes]:
    if not models_data:
        return [], b""
    records: list[_ModelRecordRaw] = []
    offset = 0
    index = 0
    while offset + 4 <= len(models_data):
        rec_len = struct.unpack("<I", models_data[offset : offset + 4])[0]
        end = offset + 4 + rec_len
        if end > len(models_data):
            raise ValueError("Invalid PcbLib Library/Models/Data stream: truncated model record")
        raw_rec = models_data[offset:end]
        body = models_data[offset + 4 : end]
        match = _MODEL_ID_RE.search(body)
        model_id = match.group(1).decode("ascii").upper() if match else None
        payload_key = _find_stream_key(streams, f"Library/Models/{index}")
        payload = streams[payload_key] if payload_key is not None else None
        records.append(_ModelRecordRaw(raw_record=raw_rec, model_id_upper=model_id, payload=payload))
        offset = end
        index += 1
    return records, models_data[offset:]


def _parse_toc_lines(toc_data: bytes) -> tuple[list[bytes], bool, bool, bool, bytes]:
    """Return (raw_lines, ended_with_crlf, ended_with_nul, multi_chunk, trailing_bytes)."""
    if not toc_data:
        return [], True, True, False, b""
    if len(toc_data) < 4:
        if all(byte == 0 for byte in toc_data):
            return [], True, True, False, b""
        raise ValueError("Invalid PcbLib ComponentParamsTOC/Data stream")
    offset = 0
    lines: list[bytes] = []
    chunk_count = 0
    ended_crlf = False
    had_nul = False
    while offset + 4 <= len(toc_data):
        chunk_len = struct.unpack("<I", toc_data[offset : offset + 4])[0]
        end = offset + 4 + chunk_len
        if end > len(toc_data):
            raise ValueError("Invalid PcbLib ComponentParamsTOC/Data stream: truncated body")
        body = toc_data[offset + 4 : end]
        chunk_had_nul = body.endswith(b"\x00")
        if chunk_had_nul:
            body = body[:-1]
        chunk_ended_crlf = body.endswith((b"\r\n", b"\n"))
        if chunk_count == 0:
            ended_crlf = chunk_ended_crlf
            had_nul = chunk_had_nul
        else:
            ended_crlf = ended_crlf or chunk_ended_crlf
            had_nul = had_nul or chunk_had_nul
        lines.extend(line for line in body.splitlines() if line)
        chunk_count += 1
        offset = end
    return lines, ended_crlf, had_nul, chunk_count > 1, toc_data[offset:]


def _serialize_toc_lines(
    lines: list[bytes],
    ended_crlf: bool,
    had_nul: bool,
    multi_chunk: bool,
    trailing: bytes,
) -> bytes:
    if multi_chunk:
        buf = bytearray()
        for line in lines:
            body = line
            if ended_crlf:
                body += b"\r\n"
            if had_nul:
                body += b"\x00"
            buf.extend(struct.pack("<I", len(body)))
            buf.extend(body)
        buf.extend(trailing)
        return bytes(buf)
    if not lines and not trailing:
        return b""
    body = b"\r\n".join(lines)
    if lines and ended_crlf:
        body += b"\r\n"
    if had_nul:
        body += b"\x00"
    return struct.pack("<I", len(body)) + body + trailing


def _toc_line_name(line: bytes) -> str | None:
    match = _TOC_NAME_RE.match(line)
    if not match:
        return None
    return _decode_legacy_text(match.group(1))


def _top_level_footprint_storages(snapshot: _OleSnapshot) -> dict[str, str]:
    """Return mapping of folded_root_name -> exact_root_name for all footprint storages."""
    roots: dict[str, str] = {}
    for path in (*snapshot.storages, *snapshot.streams.keys()):
        root = path.split("/", 1)[0]
        if "/" not in path and path in snapshot.streams:
            continue
        folded = root.casefold()
        if folded in _RESERVED_ROOT_STORAGES:
            continue
        roots.setdefault(folded, root)
    return roots


def _resolve_existing_storage(
    footprint_name: str,
    section_keys: list[_SectionKeyEntryRaw],
    footprint_roots: dict[str, str],
) -> str | None:
    target = footprint_name.casefold()
    for entry in section_keys:
        if entry.full_name.casefold() == target:
            exact = footprint_roots.get(entry.ole_key.casefold())
            if exact is not None:
                return exact
    claimed_ole_keys = {entry.ole_key.casefold(): entry.full_name.casefold() for entry in section_keys}
    sanitized = _sanitize_ole_name(footprint_name)
    for candidate in (footprint_name, sanitized, _sanitize_ole_name(footprint_name[:31])):
        cand_fold = candidate.casefold()
        owner = claimed_ole_keys.get(cand_fold)
        if owner is not None and owner != target:
            continue
        exact = footprint_roots.get(cand_fold)
        if exact is not None:
            return exact
    return None


def _allocate_ole_storage_name(full_name: str, used_folded: set[str]) -> str:
    """Allocate a <=31-char OLE storage name not colliding case-insensitively with existing entries."""
    sanitized = _sanitize_ole_name(full_name)
    if len(sanitized) <= 31 and sanitized.casefold() not in used_folded:
        return sanitized
    base = sanitized[:31]
    if base.casefold() not in used_folded:
        return base
    counter = 1
    while True:
        suffix = f"_{counter}"
        candidate = f"{sanitized[: 31 - len(suffix)]}{suffix}"
        if candidate.casefold() not in used_folded:
            return candidate
        counter += 1


def _storage_guid_blob(snapshot: _OleSnapshot, storage_root: str) -> bytes:
    prefix = storage_root.casefold() + "/"
    chunks = [
        payload
        for path, payload in snapshot.streams.items()
        if path.casefold().startswith(prefix)
    ]
    return b"".join(chunks).upper()


def read_pcblib_footprint_names(path: Path) -> list[str]:
    """Read all declared footprint names from Library/Data using UTF-8/GBK-safe decoding."""
    snapshot = _snapshot_ole(path)
    key = _find_stream_key(snapshot.streams, "Library/Data")
    if key is None:
        return []
    return [name for _, name in _parse_library_data(snapshot.streams[key]).entries]


def _stream_digests(snapshot: _OleSnapshot) -> dict[str, bytes]:
    return {
        path: hashlib.sha256(payload).digest()
        for path, payload in snapshot.streams.items()
    }


def merge_pcblib_raw(
    existing_path: Path,
    imported_path: Path,
    output_path: Path,
    *,
    removed_name: str | None = None,
) -> dict[str, object]:
    """Merge single-footprint imported_path into existing_path preserving untouched OLE streams.

    Returns a verification summary dict with retained stream counts and assigned storage name.
    """
    existing = _snapshot_ole(existing_path)
    incoming = _snapshot_ole(imported_path)

    # 1. Parse Library/Data from both containers
    ex_lib_key = _find_stream_key(existing.streams, "Library/Data")
    in_lib_key = _find_stream_key(incoming.streams, "Library/Data")
    if ex_lib_key is None or in_lib_key is None:
        raise ValueError("PcbLib missing required Library/Data stream")
    ex_lib_data = _parse_library_data(existing.streams[ex_lib_key])
    in_lib_data = _parse_library_data(incoming.streams[in_lib_key])
    if len(in_lib_data.entries) != 1:
        raise ValueError(f"Expected 1 incoming footprint in {imported_path}, found {len(in_lib_data.entries)}")
    in_raw_subrecord, in_name = in_lib_data.entries[0]

    # 2. Parse SectionKeys and identify storage roots
    ex_sk_key = _find_stream_key(existing.streams, "SectionKeys")
    in_sk_key = _find_stream_key(incoming.streams, "SectionKeys")
    ex_section_keys = _parse_section_keys(existing.streams[ex_sk_key] if ex_sk_key else None)
    in_section_keys = _parse_section_keys(incoming.streams[in_sk_key] if in_sk_key else None)

    ex_roots = _top_level_footprint_storages(existing)
    in_roots = _top_level_footprint_storages(incoming)
    in_src_storage = _resolve_existing_storage(in_name, in_section_keys, in_roots)
    if in_src_storage is None:
        raise ValueError(f"Cannot locate incoming footprint storage for {in_name!r}")

    removed_storage: str | None = None
    removed_folded = removed_name.casefold() if removed_name is not None else None
    if removed_name is not None:
        removed_storage = _resolve_existing_storage(removed_name, ex_section_keys, ex_roots)

    # 3. Update Library/Data entries (verbatim raw bytes for all retained footprints)
    retained_lib_entries = [
        (raw_sr, name)
        for raw_sr, name in ex_lib_data.entries
        if removed_folded is None or name.casefold() != removed_folded
    ]
    new_lib_data = _serialize_library_data(
        _LibraryDataParts(
            header_block=ex_lib_data.header_block,
            entries=[*retained_lib_entries, (in_raw_subrecord, in_name)],
            trailing=ex_lib_data.trailing,
        )
    )

    # 4. Allocate destination OLE storage name for incoming footprint (case-insensitive safe)
    used_folded = {
        folded
        for folded in ex_roots
        if removed_storage is None or folded != removed_storage.casefold()
    } | _RESERVED_ROOT_STORAGES
    dest_storage = _allocate_ole_storage_name(in_name, used_folded)

    # 5. Update SectionKeys (verbatim raw byte pairs for retained mappings)
    retained_sk = [
        entry
        for entry in ex_section_keys
        if removed_folded is None or entry.full_name.casefold() != removed_folded
    ]
    if dest_storage != in_name:
        if in_section_keys and in_section_keys[0].ole_key == dest_storage:
            retained_sk.append(in_section_keys[0])
        else:
            retained_sk.append(_build_section_key_entry(in_name, dest_storage))

    # 6. Update Library/Models (verbatim raw records + payloads for all retained models)
    ex_mdata_key = _find_stream_key(existing.streams, "Library/Models/Data")
    in_mdata_key = _find_stream_key(incoming.streams, "Library/Models/Data")
    ex_models, ex_models_trailing = _parse_models_data(
        existing.streams[ex_mdata_key] if ex_mdata_key else None, existing.streams
    )
    in_models, _ = _parse_models_data(
        incoming.streams[in_mdata_key] if in_mdata_key else None, incoming.streams
    )

    # On overwrite, only garbage-collect models referenced exclusively by the removed footprint
    retained_models: list[_ModelRecordRaw] = list(ex_models)
    if removed_storage is not None and ex_models:
        removed_blob = _storage_guid_blob(existing, removed_storage)
        retained_blobs = b"".join(
            _storage_guid_blob(existing, root)
            for folded, root in ex_roots.items()
            if folded != removed_storage.casefold()
        )
        filtered: list[_ModelRecordRaw] = []
        for model in ex_models:
            if model.model_id_upper is None:
                filtered.append(model)
                continue
            guid_bytes = model.model_id_upper.encode("ascii")
            used_by_removed = guid_bytes in removed_blob
            used_by_others = guid_bytes in retained_blobs
            if used_by_removed and not used_by_others:
                continue
            filtered.append(model)
        retained_models = filtered

    seen_model_keys = {
        (m.model_id_upper, hashlib.sha256(m.payload).digest() if m.payload is not None else None)
        for m in retained_models
        if m.model_id_upper is not None
    }
    final_models = list(retained_models)
    for model in in_models:
        key = (
            model.model_id_upper,
            hashlib.sha256(model.payload).digest() if model.payload is not None else None,
        )
        if model.model_id_upper is not None and key in seen_model_keys:
            continue
        if model.model_id_upper is not None:
            seen_model_keys.add(key)
        final_models.append(model)

    # 7. Update Library/ComponentParamsTOC/Data if present in existing library
    ex_toc_key = _find_stream_key(existing.streams, "Library/ComponentParamsTOC/Data")
    in_toc_key = _find_stream_key(incoming.streams, "Library/ComponentParamsTOC/Data")
    new_toc_data: bytes | None = None
    if ex_toc_key is not None:
        lines, ended_crlf, had_nul, multi_chunk, toc_trailing = _parse_toc_lines(
            existing.streams[ex_toc_key]
        )
        kept_lines = [
            line
            for line in lines
            if removed_folded is None
            or (_toc_line_name(line) or "").casefold() != removed_folded
        ]
        if in_toc_key is not None:
            in_lines, _, _, _, _ = _parse_toc_lines(incoming.streams[in_toc_key])
            kept_lines.extend(in_lines)
        new_toc_data = _serialize_toc_lines(
            kept_lines, ended_crlf, had_nul, multi_chunk, toc_trailing
        )

    # 8. Assemble new OLE container preserving every untouched storage & stream verbatim
    writer = AltiumOleWriter(clsid=existing.clsid)
    removed_prefix = (removed_storage.casefold() + "/") if removed_storage is not None else None
    models_prefix = "library/models/"

    def _is_replaced_existing_path(path: str) -> bool:
        folded = path.casefold()
        if folded in {
            "library/data",
            "sectionkeys",
            "library/models/header",
            "library/models/data",
            "library/componentparamstoc/data",
        }:
            return True
        if folded.startswith(models_prefix) and folded[len(models_prefix) :].isdigit():
            return True
        if removed_storage is not None and (
            folded == removed_storage.casefold() or folded.startswith(removed_prefix)
        ):
            return True
        return False

    # Preserve storages (including any empty native Altium storages)
    for storage in existing.storages:
        folded = storage.casefold()
        if removed_storage is not None and (
            folded == removed_storage.casefold() or folded.startswith(removed_prefix)
        ):
            continue
        writer.addEntry(storage, storage=True)

    # Copy all untouched existing streams byte-for-byte
    retained_raw_expectations: dict[str, bytes] = {}
    for path, payload in existing.streams.items():
        if _is_replaced_existing_path(path):
            continue
        writer.add_stream(path, payload)
        retained_raw_expectations[path] = hashlib.sha256(payload).digest()

    # Write updated Library/Data
    writer.add_stream(ex_lib_key, new_lib_data)

    # Write updated SectionKeys (only when non-empty)
    if retained_sk:
        writer.add_stream(ex_sk_key or "SectionKeys", _serialize_section_keys(retained_sk))

    # Write updated ComponentParamsTOC/Data (if existing had one)
    if ex_toc_key is not None and new_toc_data is not None:
        writer.add_stream(ex_toc_key, new_toc_data)

    # Write Library/Models streams if any models exist (or existing had a Models section)
    has_models_section = ex_mdata_key is not None or bool(final_models)
    if has_models_section:
        ex_mheader_key = _find_stream_key(existing.streams, "Library/Models/Header") or "Library/Models/Header"
        target_mdata_key = ex_mdata_key or "Library/Models/Data"
        writer.add_stream(ex_mheader_key, struct.pack("<I", len(final_models)))
        writer.add_stream(
            target_mdata_key,
            b"".join(m.raw_record for m in final_models) + ex_models_trailing,
        )
        for idx, model in enumerate(final_models):
            if model.payload is not None:
                writer.add_stream(f"Library/Models/{idx}", model.payload)

    # Copy incoming footprint's entire OLE subtree verbatim under dest_storage
    src_prefix = in_src_storage + "/"
    src_prefix_folded = src_prefix.casefold()
    in_storage_expectations: dict[str, bytes] = {}
    for storage in incoming.storages:
        folded = storage.casefold()
        if folded == in_src_storage.casefold():
            writer.addEntry(dest_storage, storage=True)
        elif folded.startswith(src_prefix_folded):
            rel = storage[len(src_prefix) :]
            writer.addEntry(f"{dest_storage}/{rel}", storage=True)
    for path, payload in incoming.streams.items():
        if path.casefold().startswith(src_prefix_folded):
            rel = path[len(src_prefix) :]
            dest_path = f"{dest_storage}/{rel}"
            writer.add_stream(dest_path, payload)
            in_storage_expectations[dest_path] = hashlib.sha256(payload).digest()

    writer.write(output_path)

    # 9. Strict byte-for-byte OLE readback verification on all retained & incoming streams
    actual = _snapshot_ole(output_path)
    actual_digests = _stream_digests(actual)

    for path, expected_digest in retained_raw_expectations.items():
        if actual_digests.get(path) != expected_digest:
            raise ValueError(f"PcbLib retained OLE stream changed during merge: {path}")

    for path, expected_digest in in_storage_expectations.items():
        if actual_digests.get(path) != expected_digest:
            raise ValueError(f"PcbLib incoming OLE stream failed readback: {path}")

    # Verify retained Library/Data header block and retained raw footprint names
    actual_lib_key = _find_stream_key(actual.streams, "Library/Data")
    if actual_lib_key is None:
        raise ValueError("Merged PcbLib missing Library/Data stream")
    actual_lib_parts = _parse_library_data(actual.streams[actual_lib_key])
    if actual_lib_parts.header_block != ex_lib_data.header_block:
        raise ValueError("Merged PcbLib Library/Data header changed")
    if [sr for sr, _ in actual_lib_parts.entries] != [
        *(sr for sr, _ in retained_lib_entries),
        in_raw_subrecord,
    ]:
        raise ValueError("Merged PcbLib Library/Data footprint list failed readback")

    # Verify all retained & incoming Library/Models payloads and raw records
    if has_models_section:
        actual_mdata_key = _find_stream_key(actual.streams, "Library/Models/Data")
        actual_models, actual_m_trailing = _parse_models_data(
            actual.streams[actual_mdata_key] if actual_mdata_key else None, actual.streams
        )
        if actual_m_trailing != ex_models_trailing or len(actual_models) != len(final_models):
            raise ValueError("Merged PcbLib Library/Models/Data record count failed readback")
        for idx, (got, want) in enumerate(zip(actual_models, final_models)):
            if got.raw_record != want.raw_record or got.payload != want.payload:
                raise ValueError(f"Merged PcbLib Library/Models entry {idx} failed byte readback")

    return {
        "incoming_name": in_name,
        "dest_storage": dest_storage,
        "retained_footprint_count": len(retained_lib_entries),
        "total_footprint_count": len(actual_lib_parts.entries),
        "total_model_count": len(final_models),
    }
