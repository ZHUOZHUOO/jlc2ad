"""Discover parent Altium .LibPkg packages and compile native .IntLib libraries."""

from __future__ import annotations

import configparser
import ctypes
from dataclasses import dataclass
from datetime import datetime
from functools import cmp_to_key
import hashlib
import os
from pathlib import Path, PureWindowsPath
import re
import stat
import struct
import tempfile
import time
from typing import Iterable
import uuid
import zlib

from altium_monkey.altium_intlib import AltiumIntLib
from altium_monkey.altium_ole import (
    ENDOFCHAIN,
    MAXREGSECT,
    AltiumOleFile,
    AltiumOleWriter,
)
from altium_monkey.altium_pcblib import _sanitize_ole_name

from . import altium_reload as altium_reload_api
from .library import _exclusive_copy, _publish_locks
from .models import IntLibCompileResult, LibPkgDocument, LibPkgInfo
from .pcblib_merge import (
    _decode_legacy_text,
    _find_stream_key,
    _parse_library_data,
    _parse_section_keys,
    _top_level_footprint_storages,
)
from .schlib_compat import load_schlib

_INTLIB_VERSION_STREAM = b"\x00\x02\x00\x00\x00"
_COMPRESSED_PREFIX = b"\x02"
_ZERO_CLSID = b"\x00" * 16
_PARAMETERS_STREAM_NAME = "Parameters   .bin"
_LIBCROSSREF_STREAM_NAME = "LibCrossRef.Txt"
_VERSION_STREAM_NAME = "Version.Txt"
_ALTIUM_OLE_SAFE_STREAM_LIMIT = 48_000_000  # altium_ole.py caps chains at 100k * 512 B (~51.2 MB)
_DOCUMENT_SECTION_RE = re.compile(r"^Document(\d+)$", re.IGNORECASE)
_WIN_ABS_RE = re.compile(r"^[A-Za-z]:[\\/]")
_COMPONENT_TYPE_MAP = {
    None: "Standard",
    "": "Standard",
    "0": "Standard",
    "1": "Mechanical",
    "2": "Graphical",
    "3": "Net Tie (In BOM)",
    "4": "Net Tie",
    "5": "Standard (No BOM)",
    "6": "Jumper",
}
_WINDOWS_LOCK_ERRORS = frozenset({5, 32, 33})

if os.name == "nt":
    _KERNEL32 = ctypes.windll.kernel32
    _LOCALE_USER_DEFAULT = 0x0400
    _NORM_IGNORECASE = 0x00000001
else:
    _KERNEL32 = None


def _compare_altium_ci(a: str, b: str) -> int:
    """Case-insensitive comparison matching Windows/Altium CompareStringW word sort."""
    if _KERNEL32 is not None:
        res = _KERNEL32.CompareStringW(_LOCALE_USER_DEFAULT, _NORM_IGNORECASE, a, len(a), b, len(b))
        if res:
            return int(res) - 2
    af, bf = a.casefold(), b.casefold()
    return (af > bf) - (af < bf)


_ALTIUM_SORT_KEY = cmp_to_key(_compare_altium_ci)


def _encode_altium_ansi(text: str) -> bytes:
    """Encode metadata strings using active Windows ACP (matching Altium AnsiString)."""
    encoding = "mbcs" if os.name == "nt" else "gb18030"
    return text.encode(encoding, errors="replace")


def _truncate_short_string(text: str, *, max_bytes: int = 255) -> tuple[bytes, bool]:
    encoded = _encode_altium_ansi(text)
    if len(encoded) <= max_bytes:
        return encoded, False
    # Binary-search character cutoff so multibyte sequences are never split mid-character.
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if len(_encode_altium_ansi(text[:mid])) <= max_bytes:
            lo = mid
        else:
            hi = mid - 1
    return _encode_altium_ansi(text[:lo]), True


def _pack_short_string(text: str, warnings: list[str], *, context: str) -> bytes:
    raw, truncated = _truncate_short_string(text)
    if truncated:
        warnings.append(f"IntLib metadata string truncated to 255 bytes ({context})")
    return struct.pack("<IB", len(raw) + 1, len(raw)) + raw


def _logical_path(path: Path | str) -> Path:
    """Return an absolute normalized path without resolving subst/junction/symlink targets."""
    raw = str(path).strip().strip('"').strip("'")
    candidate = Path(raw).expanduser()
    return Path(os.path.abspath(candidate))


def _canonical_path(path: Path | str) -> Path:
    raw = str(path).strip().strip('"').strip("'")
    candidate = Path(raw).expanduser()
    try:
        parent = candidate.parent
        if parent.exists():
            return parent.resolve() / candidate.name
    except OSError:
        pass
    return Path(os.path.abspath(candidate))


def _norm_path_key(path: Path | str) -> str:
    return os.path.normcase(str(_canonical_path(path)))


def _is_absolute_doc_path(raw: str) -> bool:
    return bool(_WIN_ABS_RE.match(raw)) or raw.startswith("\\\\") or os.path.isabs(raw)


def _decode_ini_text(raw: bytes) -> str:
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return raw.decode("utf-16")
        except UnicodeDecodeError:
            pass
    for encoding in ("utf-8-sig", "gb18030", "cp1252"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("latin-1", errors="replace")


def _get_section_ci(cfg: configparser.ConfigParser, name: str) -> str | None:
    target = name.casefold()
    for section in cfg.sections():
        if section.casefold() == target:
            return section
    return None


def _get_option_ci(cfg: configparser.ConfigParser, section: str, option: str) -> str | None:
    target = option.casefold()
    for key, value in cfg.items(section):
        if key.casefold() == target:
            return value
    return None


def _resolve_document_path(libpkg_dir: Path, raw_path: str) -> tuple[Path, bool, bool]:
    """Resolve a DocumentPath entry -> (resolved_path, exists, relocated)."""
    cleaned = raw_path.strip().strip('"').strip("'")
    if not _is_absolute_doc_path(cleaned):
        rel_parts = [part for part in cleaned.replace("\\", "/").split("/") if part]
        candidate = (libpkg_dir.joinpath(*rel_parts) if rel_parts else libpkg_dir)
        resolved = _logical_path(candidate)
        return resolved, resolved.is_file(), False

    # Absolute path: accept directly when it exists on this machine.
    direct = Path(cleaned)
    try:
        if direct.is_file():
            return _logical_path(direct), True, False
    except OSError:
        pass

    # Relocated absolute path fallback (e.g. project folder moved from another PC).
    win_path = PureWindowsPath(cleaned)
    parts = list(win_path.parts)
    if win_path.anchor and parts:
        parts = parts[1:]
    if not parts:
        return direct, False, False

    max_suffix = min(len(parts), 4)
    for depth in range(max_suffix, 0, -1):
        suffix = parts[-depth:]
        candidate = libpkg_dir.joinpath(*suffix)
        try:
            if candidate.is_file():
                return _logical_path(candidate), True, True
        except OSError:
            continue

    return direct, False, False


def _resolve_output_intlib_path(libpkg_path: Path, raw_output_path: str) -> Path:
    stem = libpkg_path.stem
    libpkg_dir = libpkg_path.parent
    cleaned = raw_output_path.strip().strip('"').strip("'")
    if not cleaned:
        output_dir = libpkg_dir / f"Project Outputs for {stem}"
    elif _is_absolute_doc_path(cleaned):
        output_dir = Path(cleaned)
    else:
        rel_parts = [part for part in cleaned.replace("\\", "/").split("/") if part]
        output_dir = libpkg_dir.joinpath(*rel_parts) if rel_parts else libpkg_dir
    return _logical_path(output_dir / f"{stem}.IntLib")


def _classify_doc_kind(path: Path) -> str:
    suffix = path.suffix.casefold()
    if suffix == ".schlib":
        return "schlib"
    if suffix == ".pcblib":
        return "pcblib"
    return "other"


def parse_libpkg(libpkg_path: Path | str) -> LibPkgInfo:
    """Parse an Altium .LibPkg INI file and inspect its source/output status."""
    pkg = _logical_path(libpkg_path)
    if not pkg.is_file():
        raise FileNotFoundError(f"LibPkg not found: {pkg}")

    text = _decode_ini_text(pkg.read_bytes())
    cfg = configparser.ConfigParser(
        interpolation=None,
        strict=False,
        delimiters=("=",),
        comment_prefixes=(";",),
        allow_no_value=True,
    )
    cfg.optionxform = str  # preserve original casing
    cfg.read_string(text)

    design_sec = _get_section_ci(cfg, "Design")
    raw_output_path = _get_option_ci(cfg, design_sec, "OutputPath") if design_sec else ""
    output_intlib = _resolve_output_intlib_path(pkg, raw_output_path or "")

    doc_sections: list[tuple[int, str]] = []
    for section in cfg.sections():
        match = _DOCUMENT_SECTION_RE.match(section)
        if match:
            doc_sections.append((int(match.group(1)), section))
    doc_sections.sort(key=lambda item: item[0])

    schlib_paths: list[str] = []
    pcblib_paths: list[str] = []
    other_documents: list[LibPkgDocument] = []
    missing_documents: list[LibPkgDocument] = []
    relocated_documents: list[LibPkgDocument] = []
    seen_keys: set[str] = set()

    for _, section in doc_sections:
        raw_doc = _get_option_ci(cfg, section, "DocumentPath")
        if not raw_doc or not raw_doc.strip():
            continue
        resolved, exists, relocated = _resolve_document_path(pkg.parent, raw_doc)
        dedupe_key = _norm_path_key(resolved) if exists else os.path.normcase(str(resolved))
        if dedupe_key in seen_keys:
            continue
        seen_keys.add(dedupe_key)

        kind = _classify_doc_kind(resolved)
        doc = LibPkgDocument(
            raw_path=raw_doc.strip(),
            resolved_path=str(resolved),
            kind=kind,  # type: ignore[arg-type]
            exists=exists,
            relocated=relocated,
        )
        if relocated:
            relocated_documents.append(doc)
        if not exists:
            missing_documents.append(doc)
            continue
        if kind == "schlib":
            schlib_paths.append(str(resolved))
        elif kind == "pcblib":
            pcblib_paths.append(str(resolved))
        else:
            other_documents.append(doc)

    output_exists = output_intlib.is_file()
    if not output_exists:
        is_stale = True
    else:
        out_mtime_ns = output_intlib.stat().st_mtime_ns
        source_paths = [pkg, *(Path(p) for p in schlib_paths), *(Path(p) for p in pcblib_paths)]
        is_stale = any(src.stat().st_mtime_ns > out_mtime_ns for src in source_paths if src.is_file())

    return LibPkgInfo(
        libpkg_path=str(pkg),
        name=pkg.stem,
        output_intlib_path=str(output_intlib),
        output_exists=output_exists,
        is_stale=is_stale,
        schlib_paths=schlib_paths,
        pcblib_paths=pcblib_paths,
        other_documents=other_documents,
        missing_documents=missing_documents,
        relocated_documents=relocated_documents,
        matched_targets=[],
    )


def discover_libpkg(
    target_paths: Iterable[Path | str | None],
    *,
    max_up: int = 3,
) -> list[LibPkgInfo]:
    """Discover parent .LibPkg files referencing any of the given library target paths.

    Walks upward from each target's directory up to ``max_up`` ancestor levels
    (depth 0..max_up) without recursively scanning subdirectories, and applies a
    strict membership gate requiring the .LibPkg to explicitly reference at least
    one target path.
    """
    if max_up < 0:
        raise ValueError("max_up must be non-negative")

    normalized_targets: dict[str, Path] = {}
    search_roots: list[Path] = []
    for raw in target_paths:
        if raw is None or not str(raw).strip():
            continue
        candidate = _logical_path(raw)
        if candidate.is_dir():
            search_roots.append(candidate)
            for default_name in ("jlc2ad.SchLib", "jlc2ad.PcbLib"):
                sub = candidate / default_name
                if sub.is_file():
                    normalized_targets[_norm_path_key(sub)] = sub
        else:
            normalized_targets[_norm_path_key(candidate)] = candidate
            search_roots.append(candidate.parent)

    if not normalized_targets:
        return []

    # Collect unique candidate .LibPkg files with their shallowest ancestor distance.
    candidate_depth: dict[str, tuple[int, Path]] = {}
    for start_dir in search_roots:
        current = start_dir
        for depth in range(max_up + 1):
            if current.is_dir():
                try:
                    with os.scandir(current) as entries:
                        for entry in entries:
                            if entry.is_file() and entry.name.casefold().endswith(".libpkg"):
                                pkg_path = _logical_path(entry.path)
                                pkg_key = _norm_path_key(pkg_path)
                                prev = candidate_depth.get(pkg_key)
                                if prev is None or depth < prev[0]:
                                    candidate_depth[pkg_key] = (depth, pkg_path)
                except OSError:
                    pass
            parent = current.parent
            if parent == current:
                break
            current = parent

    ranked: list[tuple[tuple[int, int, int, str], LibPkgInfo]] = []
    for depth, pkg_path in candidate_depth.values():
        try:
            info = parse_libpkg(pkg_path)
        except (OSError, ValueError, configparser.Error):
            continue

        # Map every referenced SchLib/PcbLib document key -> (resolved_path_str, relocated)
        member_map: dict[str, tuple[str, bool]] = {}
        relocated_keys = {_norm_path_key(doc.resolved_path) for doc in info.relocated_documents}
        for path_str in (*info.schlib_paths, *info.pcblib_paths):
            key = _norm_path_key(path_str)
            member_map[key] = (path_str, key in relocated_keys)
        for doc in info.missing_documents:
            if doc.kind in ("schlib", "pcblib"):
                key = _norm_path_key(doc.resolved_path)
                member_map.setdefault(key, (doc.resolved_path, doc.relocated))

        matched: list[str] = []
        any_relocated_match = False
        for target_key in normalized_targets:
            hit = member_map.get(target_key)
            if hit is not None:
                matched.append(hit[0])
                any_relocated_match = any_relocated_match or hit[1]

        if not matched:
            continue

        info.matched_targets = matched
        rank_key = (
            -len(matched),
            depth,
            1 if any_relocated_match else 0,
            info.libpkg_path.casefold(),
        )
        ranked.append((rank_key, info))

    ranked.sort(key=lambda item: item[0])
    return [info for _, info in ranked]


@dataclass(frozen=True)
class _FootprintMeta:
    name: str
    description: str
    height: str
    pad_count: str


def _parse_pcblib_params_stream(raw: bytes) -> tuple[str, str]:
    """Return (description, height_without_mil) from a footprint's Parameters stream."""
    if len(raw) < 4:
        return "", "0"
    plen = struct.unpack_from("<I", raw, 0)[0]
    body = raw[4 : 4 + plen].rstrip(b"\x00")
    txt = _decode_legacy_text(body)
    kv: dict[str, str] = {}
    for token in txt.split("|"):
        if "=" in token:
            k, v = token.split("=", 1)
            kv[k.upper()] = v
    unicode_desc = kv.get("UNICODE__DESCRIPTION", "")
    if unicode_desc:
        try:
            description = "".join(chr(int(cp)) for cp in unicode_desc.split(",") if cp.strip())
        except ValueError:
            description = kv.get("DESCRIPTION", "")
    else:
        description = kv.get("DESCRIPTION", "")
    raw_height = kv.get("HEIGHT", "0mil")
    height = raw_height[:-3] if raw_height.lower().endswith("mil") else raw_height
    return description, height or "0"


def _count_pcblib_pads_raw(raw: bytes) -> int:
    """Count all PAD (object type 2) records in a footprint's Data stream."""
    if len(raw) < 4:
        return 0
    pattern_len = struct.unpack_from("<I", raw, 0)[0]
    pos = 4 + pattern_len
    pad_count = 0
    while pos < len(raw):
        obj_type = raw[pos]
        pos += 1
        if obj_type == 2:  # PAD: 6 length-prefixed subrecords
            pad_count += 1
            for _ in range(6):
                if pos + 4 > len(raw):
                    return pad_count
                slen = struct.unpack_from("<I", raw, pos)[0]
                pos += 4 + slen
        elif obj_type in (1, 3, 4, 5, 6, 10, 11, 12):
            sub_count = 2 if obj_type == 5 else 1  # TEXT has 2 subrecords; others have 1
            for _ in range(sub_count):
                if pos + 4 > len(raw):
                    return pad_count
                slen = struct.unpack_from("<I", raw, pos)[0]
                pos += 4 + slen
        else:
            break
    return pad_count


def _parse_all_toc_lines(toc_data: bytes) -> list[bytes]:
    """Parse all <u32 len> chunks from Library/ComponentParamsTOC/Data.

    Supports Altium Designer's single-chunk CRLF table, AltiumPcbLib.save()'s
    multi-chunk (one chunk per footprint) layout, and empty b"" TOC streams.
    """
    if not toc_data:
        return []
    lines: list[bytes] = []
    pos = 0
    total = len(toc_data)
    while pos + 4 <= total:
        chunk_len = struct.unpack_from("<I", toc_data, pos)[0]
        end = pos + 4 + chunk_len
        if end > total:
            break
        body = toc_data[pos + 4 : end].rstrip(b"\x00")
        for line in body.splitlines():
            if line:
                lines.append(line)
        pos = end
    return lines


def _extract_pcblib_metadata(raw_bytes: bytes) -> dict[str, _FootprintMeta]:
    """Extract footprint metadata (Description, Height, Pad Count) from raw PcbLib bytes."""
    with AltiumOleFile(raw_bytes) as ole:
        storages = tuple("/".join(p) for p in ole.listdir(streams=False, storages=True))
        streams = {"/".join(p): ole.openstream(p) for p in ole.listdir(streams=True, storages=False)}

    class _Snap:
        def __init__(self) -> None:
            self.storages = storages
            self.streams = streams

    snap = _Snap()
    lib_key = _find_stream_key(streams, "Library/Data")
    lib_entries = _parse_library_data(streams[lib_key]).entries if lib_key else []
    declared_by_fold = {name.casefold(): name for _, name in lib_entries}

    # 1. Fast path: Library/ComponentParamsTOC/Data (authoritative Altium metadata table)
    meta: dict[str, _FootprintMeta] = {}
    toc_key = _find_stream_key(streams, "Library/ComponentParamsTOC/Data")
    if toc_key:
        for line in _parse_all_toc_lines(streams[toc_key]):
            txt = _decode_legacy_text(line)
            kv: dict[str, str] = {}
            for token in txt.split("|"):
                if "=" in token:
                    k, v = token.split("=", 1)
                    kv[k] = v
            fp_name = kv.get("Name")
            if not fp_name:
                continue
            folded = fp_name.casefold()
            if declared_by_fold and folded not in declared_by_fold:
                continue
            raw_height = kv.get("Height", "0") or "0"
            height = raw_height[:-3] if raw_height.lower().endswith("mil") else raw_height
            meta[folded] = _FootprintMeta(
                name=declared_by_fold.get(folded, fp_name),
                description=kv.get("Description", ""),
                height=height or "0",
                pad_count=kv.get("Pad Count", "0") or "0",
            )

    # 2. Fallback for footprints missing from TOC (e.g. freshly created PcbLibs)
    missing_names = [name for folded, name in declared_by_fold.items() if folded not in meta]
    if missing_names:
        sk_key = _find_stream_key(streams, "SectionKeys")
        section_keys = _parse_section_keys(streams[sk_key] if sk_key else None)
        sk_by_full = {entry.full_name.casefold(): entry.ole_key for entry in section_keys}
        claimed_ole_keys = {entry.ole_key.casefold(): entry.full_name.casefold() for entry in section_keys}
        roots = _top_level_footprint_storages(snap)  # type: ignore[arg-type]

        for fp_name in missing_names:
            folded = fp_name.casefold()
            storage: str | None = None
            mapped = sk_by_full.get(folded)
            if mapped is not None:
                storage = roots.get(mapped.casefold())
            if storage is None:
                sanitized = _sanitize_ole_name(fp_name)
                for cand in (fp_name, sanitized, _sanitize_ole_name(fp_name[:31])):
                    cand_fold = cand.casefold()
                    owner = claimed_ole_keys.get(cand_fold)
                    if owner is not None and owner != folded:
                        continue
                    hit = roots.get(cand_fold)
                    if hit is not None:
                        storage = hit
                        break

            desc, height, pad_count = "", "0", 0
            if storage is not None:
                pkey = _find_stream_key(streams, f"{storage}/Parameters")
                if pkey is not None:
                    desc, height = _parse_pcblib_params_stream(streams[pkey])
                dkey = _find_stream_key(streams, f"{storage}/Data")
                if dkey is not None:
                    pad_count = _count_pcblib_pads_raw(streams[dkey])
            meta[folded] = _FootprintMeta(
                name=fp_name,
                description=desc,
                height=height,
                pad_count=str(pad_count),
            )

    return meta


@dataclass
class _PcbSource:
    index: int
    path: Path
    virtual_path: str
    raw_bytes: bytes
    sha256: bytes
    footprints: dict[str, _FootprintMeta]


@dataclass
class _SchSource:
    index: int
    path: Path
    virtual_path: str
    raw_bytes: bytes
    sha256: bytes


@dataclass
class _ModelEntry:
    model_name: str
    model_type: str
    has_source_stream: bool
    virtual_path: str | None
    source_path: str | None
    param_record: bytes
    footprint_meta: _FootprintMeta | None = None


@dataclass
class _ComponentEntry:
    name: str
    virtual_path: str
    part_count: int
    description: str
    source_path: str
    models: list[_ModelEntry]
    param_record: bytes


def _record_fields_ci(record: dict) -> dict[str, str]:
    return {str(k).casefold(): str(v) for k, v in record.items()}


def _extract_implementation_children_params(symbol) -> dict[int, dict[str, str]]:
    """Map RECORD=45 raw_record index -> child RECORD=41 params under its RECORD=48 list."""
    raw_records = getattr(symbol, "raw_records", None) or []
    r48_by_r45: dict[int, list[int]] = {}
    r41_by_owner: dict[int, list[dict]] = {}

    for idx, rec in enumerate(raw_records):
        if not isinstance(rec, dict):
            continue
        fields = _record_fields_ci(rec)
        rec_type = fields.get("record")
        owner_raw = fields.get("ownerindex")
        if owner_raw is None:
            continue
        try:
            owner_idx = int(owner_raw)
        except ValueError:
            continue
        if rec_type == "48":
            r48_by_r45.setdefault(owner_idx, []).append(idx)
        elif rec_type == "41":
            r41_by_owner.setdefault(owner_idx, []).append(rec)

    result: dict[int, dict[str, str]] = {}
    for r45_idx, r48_indices in r48_by_r45.items():
        params: dict[str, str] = {}
        for r48_idx in r48_indices:
            for r41 in r41_by_owner.get(r48_idx, ()):
                fields = _record_fields_ci(r41)
                pname = fields.get("%utf8%name", fields.get("name", "")).strip()
                # Prefer raw ASCII Text for Netlist pipe preservation when UTF-8 uses broken bar '¦'
                pval = fields.get("text", fields.get("%utf8%text", ""))
                if not pval and "%utf8%text" in fields:
                    pval = fields["%utf8%text"]
                if pname and pval:
                    params[pname] = pval
        result[r45_idx] = params
    return result


def _format_param_record(params: dict[str, str]) -> bytes:
    if not params:
        return b"\x00"
    ordered = sorted(params.items(), key=lambda kv: _ALTIUM_SORT_KEY(kv[0]))
    joined = "|".join(f"{k}={v}" for k, v in ordered)
    return _encode_altium_ansi(joined) + b"\x00"


def _impl_model_name(impl) -> str:
    raw = getattr(impl, "_raw_record", None)
    if isinstance(raw, dict):
        fields = _record_fields_ci(raw)
        utf8_name = fields.get("%utf8%modelname")
        if utf8_name is not None:
            return utf8_name
    return str(getattr(impl, "model_name", "") or "")


def _impl_preferred_entities(impl) -> list[str]:
    preferred: list[str] = []
    raw = getattr(impl, "_raw_record", None)
    if isinstance(raw, dict):
        fields = _record_fields_ci(raw)
        for key, val in fields.items():
            if key.startswith("%utf8%modeldatafileentity") and val.strip():
                preferred.append(val.strip())
    entity = str(getattr(impl, "datafile_entity", "") or "").strip()
    if entity:
        preferred.append(entity)
    for location, ent, _kind in getattr(impl, "model_datafiles", ()) or ():
        for candidate in (ent, location):
            text = str(candidate or "").strip()
            if text:
                preferred.append(text)
    return preferred


def _resolve_footprint_in_package(
    model_name: str,
    impl,
    pcb_sources: list[_PcbSource],
) -> tuple[_PcbSource, _FootprintMeta] | None:
    if not model_name or not pcb_sources:
        return None
    target_fold = model_name.casefold()

    # Prefer a specific .PcbLib when datafile_entity/location explicitly names one.
    preferred_names = _impl_preferred_entities(impl)

    ordered_sources: list[_PcbSource] = []
    seen_ids: set[int] = set()
    for hint in preferred_names:
        hint_base = PureWindowsPath(hint).name.casefold()
        hint_stem = PureWindowsPath(hint).stem.casefold()
        for src in pcb_sources:
            if src.index in seen_ids:
                continue
            if src.path.name.casefold() == hint_base or src.path.stem.casefold() == hint_stem:
                ordered_sources.append(src)
                seen_ids.add(src.index)
    for src in pcb_sources:
        if src.index not in seen_ids:
            ordered_sources.append(src)

    for src in ordered_sources:
        fp_meta = src.footprints.get(target_fold)
        if fp_meta is not None:
            return src, fp_meta
    return None


def _build_component_entry(
    symbol,
    sch_source: _SchSource,
    pcb_sources: list[_PcbSource],
    missing_footprints: list[str],
) -> _ComponentEntry:
    r0 = _record_fields_ci(symbol.raw_records[0]) if symbol.raw_records else {}
    comp_name = r0.get("%utf8%libreference") or str(symbol.original_name or symbol.name)
    description = r0.get("%utf8%componentdescription") or str(symbol.description or "")
    part_count = max(1, int(getattr(symbol, "part_count", 1) or 1))

    # Build component-level Parameters   .bin dictionary
    comp_params: dict[str, str] = {}
    comment_value = ""
    for param in symbol.parameters:
        raw_p = getattr(param, "_raw_record", None)
        pfields = _record_fields_ci(raw_p) if isinstance(raw_p, dict) else {}
        pname = (pfields.get("%utf8%name") or str(param.name or "")).strip()
        pval = pfields.get("%utf8%text") if "%utf8%text" in pfields else str(param.text or "")
        folded = pname.casefold()
        if folded == "comment":
            comment_value = pval
            continue
        if not pname or not pval or folded in {"name", "designator"}:
            continue
        comp_params[pname] = pval

    comp_type = _COMPONENT_TYPE_MAP.get(r0.get("componenttype"), "Standard")
    comp_params["Comment"] = comment_value
    comp_params["Component Kind"] = comp_type
    comp_params["Component Type"] = comp_type
    if description:
        comp_params["Description"] = description
    comp_params["Designator"] = comp_name
    comp_params["Library Reference"] = comp_name

    pcb_impls = [im for im in symbol.implementations if str(im.model_type or "").upper() == "PCBLIB"]
    current_pcb = next((im for im in pcb_impls if im.is_current and _impl_model_name(im)), None)
    if current_pcb is None:
        current_pcb = next((im for im in pcb_impls if _impl_model_name(im)), None)
    if current_pcb is not None:
        cur_pcb_name = _impl_model_name(current_pcb)
        if cur_pcb_name:
            comp_params["Footprint"] = cur_pcb_name

    pcb3d_impls = [im for im in symbol.implementations if str(im.model_type or "").upper() == "PCB3DLIB"]
    current_3d = next((im for im in pcb3d_impls if im.is_current and _impl_model_name(im)), None)
    if current_3d is None:
        current_3d = next((im for im in pcb3d_impls if _impl_model_name(im)), None)
    if current_3d is not None:
        cur_3d_name = _impl_model_name(current_3d)
        if cur_3d_name:
            comp_params["PCB3D"] = cur_3d_name

    pin_count = sum(1 for pin in symbol.pins if getattr(pin, "owner_part_display_mode", 0) == 0)
    comp_params["Pin Count"] = str(pin_count)

    # Align raw RECORD=45 indices with symbol.implementations for child SIM parameters
    impl_child_params = _extract_implementation_children_params(symbol)
    raw_r45_indices = [
        idx
        for idx, rec in enumerate(symbol.raw_records or ())
        if isinstance(rec, dict) and _record_fields_ci(rec).get("record") == "45"
    ]
    r45_idx_by_obj_id: dict[int, int] = {}
    for idx in raw_r45_indices:
        r45_idx_by_obj_id[id(symbol.raw_records[idx])] = idx

    models: list[_ModelEntry] = []
    for impl_pos, impl in enumerate(symbol.implementations):
        mtype_raw = str(impl.model_type or "")
        mtype_upper = mtype_raw.upper()
        if mtype_upper == "SI":
            # Altium omits unlinked SI models from LibCrossRef.Txt.
            continue
        mname = _impl_model_name(impl)
        raw_impl = getattr(impl, "_raw_record", None)
        raw_fields = _record_fields_ci(raw_impl) if isinstance(raw_impl, dict) else {}
        impl_desc = raw_fields.get("%utf8%description", raw_fields.get("description", ""))

        if mtype_upper == "PCBLIB":
            resolved = _resolve_footprint_in_package(mname, impl, pcb_sources)
            if resolved is not None:
                pcb_src, fp_meta = resolved
                mparams: dict[str, str] = {}
                if impl_desc:
                    mparams["Description"] = impl_desc
                mparams["Height"] = fp_meta.height
                mparams["Pad Count"] = fp_meta.pad_count
                models.append(
                    _ModelEntry(
                        model_name=mname,
                        model_type=mtype_raw,
                        has_source_stream=True,
                        virtual_path=pcb_src.virtual_path,
                        source_path=str(pcb_src.path),
                        param_record=_format_param_record(mparams),
                        footprint_meta=fp_meta,
                    )
                )
            else:
                # Native Altium omits unresolved PCBLIB entries from LibCrossRef.Txt
                # and emits a compile warning instead.
                if mname:
                    missing_footprints.append(f"{comp_name} -> {mname}")
        elif mtype_upper == "SIM":
            r45_idx = r45_idx_by_obj_id.get(id(raw_impl))
            if r45_idx is None and impl_pos < len(raw_r45_indices):
                r45_idx = raw_r45_indices[impl_pos]
            sim_params = dict(impl_child_params.get(r45_idx, {})) if r45_idx is not None else {}
            if impl_desc and "Description" not in sim_params:
                sim_params["Description"] = impl_desc
            models.append(
                _ModelEntry(
                    model_name=mname,
                    model_type=mtype_raw,
                    has_source_stream=False,
                    virtual_path=None,
                    source_path=None,
                    param_record=_format_param_record(sim_params),
                )
            )
        else:
            models.append(
                _ModelEntry(
                    model_name=mname,
                    model_type=mtype_raw,
                    has_source_stream=False,
                    virtual_path=None,
                    source_path=None,
                    param_record=b"\x00",
                )
            )

    # Stable sort models by model_name matching Altium CompareStringW ordering
    models.sort(key=lambda item: _ALTIUM_SORT_KEY(item.model_name))

    return _ComponentEntry(
        name=comp_name,
        virtual_path=sch_source.virtual_path,
        part_count=part_count,
        description=description,
        source_path=str(sch_source.path),
        models=models,
        param_record=_format_param_record(comp_params),
    )


def _serialize_libcrossref(components: list[_ComponentEntry], warnings: list[str]) -> bytes:
    buf = bytearray()
    buf.extend(struct.pack("<I", len(components)))
    for comp in components:
        buf.extend(_pack_short_string(comp.name, warnings, context=f"component {comp.name}"))
        buf.extend(_pack_short_string(comp.virtual_path, warnings, context="virtual_path"))
        buf.extend(struct.pack("<I", comp.part_count))
        buf.extend(_pack_short_string(comp.description, warnings, context=f"description of {comp.name}"))
        buf.extend(_pack_short_string(comp.source_path, warnings, context="source_path"))
        buf.extend(struct.pack("<I", len(comp.models)))
        for model in comp.models:
            buf.extend(_pack_short_string(model.model_name, warnings, context=f"model {model.model_name}"))
            buf.extend(_pack_short_string(model.model_type, warnings, context="model_type"))
            buf.extend(struct.pack("<I", 1 if model.has_source_stream else 0))
            if model.has_source_stream:
                buf.extend(_pack_short_string(model.virtual_path or "", warnings, context="model_vpath"))
                buf.extend(_pack_short_string(model.source_path or "", warnings, context="model_src"))
    return bytes(buf)


def _serialize_parameters_bin(
    components: list[_ComponentEntry],
    unique_linked_footprints: list[tuple[str, _FootprintMeta]],
) -> tuple[bytes, int]:
    buf = bytearray()
    record_count = 0

    def _append_record(payload: bytes) -> None:
        nonlocal record_count
        buf.extend(struct.pack("<I", len(payload)))
        buf.extend(payload)
        record_count += 1

    for comp in components:
        _append_record(comp.param_record)
        for model in comp.models:
            _append_record(model.param_record)

    for _model_name, fp_meta in unique_linked_footprints:
        tparams: dict[str, str] = {}
        if fp_meta.description:
            tparams["Description"] = fp_meta.description
        tparams["Height"] = fp_meta.height
        tparams["Pad Count"] = fp_meta.pad_count
        _append_record(_format_param_record(tparams))

    return bytes(buf), record_count


def _read_ole_stream_uncapped(ole: AltiumOleFile, path: str) -> bytes:
    """Read an OLE stream without hitting altium_ole.py's 100k-sector (51.2 MB) read loop cap."""
    sid = ole._path_index.get(path)
    if sid is None:
        raise ValueError(f"IntLib readback missing stream: {path}")
    entry = ole._directory[sid]
    if entry.size == 0:
        return b""
    if entry.is_mini or entry.size < _ALTIUM_OLE_SAFE_STREAM_LIMIT:
        return ole.openstream(path)

    # Uncapped FAT-chain walk with cycle guard for >48 MB streams.
    chunks: list[bytes] = []
    sector = entry.start_sector
    fat = ole._fat
    max_sectors = len(fat) + 1
    visited: set[int] = set()
    while sector != ENDOFCHAIN and sector < MAXREGSECT:
        if sector in visited or len(visited) >= max_sectors:
            raise ValueError(f"Corrupt FAT chain detected while reading {path}")
        visited.add(sector)
        chunks.append(ole._read_sector(sector))
        if sector < len(fat):
            sector = fat[sector]
        else:
            break
    data = b"".join(chunks)[: entry.size]
    if len(data) != entry.size:
        raise ValueError(f"Truncated stream readback for {path}: got {len(data)}, expected {entry.size}")
    return data


def _decompress_checked(raw: bytes, stream_path: str) -> bytes:
    if len(raw) < 3 or raw[0] != 0x02 or raw[1:2] != b"\x78":
        raise ValueError(f"IntLib stream missing zlib wrapper: {stream_path}")
    return zlib.decompress(raw[1:])


def _verify_libcrossref_bytes(data: bytes, expected_components: int, expected_models: int) -> None:
    pos = 0
    total = len(data)

    def u32() -> int:
        nonlocal pos
        if pos + 4 > total:
            raise ValueError("Truncated LibCrossRef.Txt stream during readback")
        val = struct.unpack_from("<I", data, pos)[0]
        pos += 4
        return val

    def skip_str() -> None:
        nonlocal pos
        blen = u32()
        if pos + blen > total:
            raise ValueError("Truncated string in LibCrossRef.Txt during readback")
        if blen > 0 and data[pos] + 1 > blen:
            raise ValueError("Invalid short string length in LibCrossRef.Txt during readback")
        pos += blen

    count = u32()
    if count != expected_components:
        raise ValueError(f"LibCrossRef.Txt component count mismatch: {count} != {expected_components}")
    model_total = 0
    for _ in range(count):
        skip_str()
        skip_str()
        u32()
        skip_str()
        skip_str()
        mc = u32()
        model_total += mc
        for _ in range(mc):
            skip_str()
            skip_str()
            has_src = u32()
            if has_src:
                skip_str()
                skip_str()
    if model_total != expected_models:
        raise ValueError(f"LibCrossRef.Txt model count mismatch: {model_total} != {expected_models}")
    if pos != total:
        raise ValueError(f"LibCrossRef.Txt has {total - pos} trailing bytes after readback")


def _verify_parameters_bin_bytes(data: bytes, expected_records: int) -> None:
    pos = 0
    total = len(data)
    count = 0
    while pos < total:
        if pos + 4 > total:
            raise ValueError("Truncated record header in Parameters   .bin during readback")
        rlen = struct.unpack_from("<I", data, pos)[0]
        pos += 4
        if pos + rlen > total:
            raise ValueError("Truncated record body in Parameters   .bin during readback")
        pos += rlen
        count += 1
    if count != expected_records:
        raise ValueError(f"Parameters   .bin record count mismatch: {count} != {expected_records}")


def _verify_staged_intlib(
    staged_path: Path,
    sch_sources: list[_SchSource],
    pcb_sources: list[_PcbSource],
    *,
    expected_components: int,
    expected_models: int,
    expected_param_records: int,
) -> None:
    all_under_safe_limit = True
    with AltiumOleFile(str(staged_path)) as ole:
        if ole.root is None or ole.root.clsid != _ZERO_CLSID:
            raise ValueError("Compiled IntLib OLE root CLSID must be all zeros")

        ver = _read_ole_stream_uncapped(ole, _VERSION_STREAM_NAME)
        if ver != _INTLIB_VERSION_STREAM:
            raise ValueError(f"Compiled IntLib Version.Txt mismatch: {ver!r}")

        lcr_raw = _read_ole_stream_uncapped(ole, _LIBCROSSREF_STREAM_NAME)
        lcr_bytes = _decompress_checked(lcr_raw, _LIBCROSSREF_STREAM_NAME)
        _verify_libcrossref_bytes(lcr_bytes, expected_components, expected_models)

        prm_raw = _read_ole_stream_uncapped(ole, _PARAMETERS_STREAM_NAME)
        prm_bytes = _decompress_checked(prm_raw, _PARAMETERS_STREAM_NAME)
        _verify_parameters_bin_bytes(prm_bytes, expected_param_records)

        for src in sch_sources:
            stream_path = f"SchLib/{src.index}.schlib"
            raw = _read_ole_stream_uncapped(ole, stream_path)
            if len(raw) >= _ALTIUM_OLE_SAFE_STREAM_LIMIT:
                all_under_safe_limit = False
            decompressed = _decompress_checked(raw, stream_path)
            if hashlib.sha256(decompressed).digest() != src.sha256:
                raise ValueError(f"Embedded {stream_path} failed SHA-256 readback verification")

        for src in pcb_sources:
            stream_path = f"PCBLib/{src.index}.pcblib"
            raw = _read_ole_stream_uncapped(ole, stream_path)
            if len(raw) >= _ALTIUM_OLE_SAFE_STREAM_LIMIT:
                all_under_safe_limit = False
            decompressed = _decompress_checked(raw, stream_path)
            if hashlib.sha256(decompressed).digest() != src.sha256:
                raise ValueError(f"Embedded {stream_path} failed SHA-256 readback verification")

    if all_under_safe_limit:
        with AltiumIntLib(staged_path) as parsed:
            if parsed.component_parse_error is not None:
                raise ValueError(f"AltiumIntLib smoke check failed: {parsed.component_parse_error}")
            if len(parsed.components) != expected_components:
                raise ValueError(
                    f"AltiumIntLib component count mismatch: {len(parsed.components)} != {expected_components}"
                )


def _create_backup(source: Path) -> Path:
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    index = 0
    while True:
        if index == 0:
            suffix = ".bak"
        elif index == 1:
            suffix = f".{timestamp}.bak"
        else:
            suffix = f".{timestamp}_{index}.bak"
        destination = source.with_name(source.name + suffix)
        try:
            _exclusive_copy(source, destination)
            return destination
        except FileExistsError:
            index += 1


def _is_windows_lock_error(exc: OSError) -> bool:
    if isinstance(exc, PermissionError):
        return True
    return getattr(exc, "winerror", None) in _WINDOWS_LOCK_ERRORS


def _is_file_readonly(path: Path) -> bool:
    try:
        st = path.stat()
    except OSError:
        return False
    if not stat.S_ISREG(st.st_mode):
        return False
    attrs = getattr(st, "st_file_attributes", 0)
    if attrs and (attrs & getattr(stat, "FILE_ATTRIBUTE_READONLY", 0x1)):
        return True
    return not bool(st.st_mode & stat.S_IWRITE)


def _readonly_error(target: Path) -> PermissionError:
    return PermissionError(
        f"Cannot replace {target}: target .IntLib has the Read-Only attribute "
        "(FILE_ATTRIBUTE_READONLY, e.g. from SVN/Git/Perforce checkout or folder settings). "
        "Clear the Read-Only attribute (e.g. 'attrib -R') and retry compilation."
    )


def _directory_permission_error(target: Path, exc: OSError) -> PermissionError:
    winerr = getattr(exc, "winerror", None)
    code = f" (WinError {winerr})" if winerr is not None else ""
    return PermissionError(
        f"Cannot write {target}: directory permission denied{code}. "
        f"Check write permissions on {target.parent} and retry."
    )


def _files_identical(path_a: Path, path_b: Path) -> bool:
    try:
        stat_a = path_a.stat()
        stat_b = path_b.stat()
    except OSError:
        return False
    if stat_a.st_size != stat_b.st_size:
        return False
    try:
        with path_a.open("rb") as fa, path_b.open("rb") as fb:
            return hashlib.file_digest(fa, "sha256").digest() == hashlib.file_digest(fb, "sha256").digest()
    except OSError:
        return False


def _reload_locked_intlib(
    target: Path,
    info: LibPkgInfo,
    lock_error: OSError,
    *,
    enabled: bool,
    expected_components: int,
    min_output_mtime_ns: int | None = None,
    lockers: list[altium_reload_api.LockingProcess] | None = None,
    inspect_error: OSError | None = None,
) -> altium_reload_api.AltiumReloadResult:
    winerr = getattr(lock_error, "winerror", None)
    code = f" (WinError {winerr})" if winerr is not None else ""
    if lockers is None and inspect_error is None:
        try:
            lockers = altium_reload_api.find_locking_processes(target)
        except OSError as exc:
            lockers = []
            inspect_error = exc
    if inspect_error is not None:
        lockers = []
        locker_names = f"inspection failed: {inspect_error}"
    else:
        assert lockers is not None
        locker_names = ", ".join(
            f"{process.exe_path.name if process.exe_path else process.app_name or 'unknown process'} "
            f"(PID {process.pid})" for process in lockers
        ) or "none identified"

    context = (
        f"Cannot replace {target}: access was denied (file may be locked by another process){code}. "
        f"Locking processes: {locker_names}."
    )
    relocated_sources = [doc for doc in info.relocated_documents if doc.kind in ("schlib", "pcblib")]
    altium_lockers = [process for process in lockers if process.is_altium]
    unique_altium_pids = {process.pid for process in altium_lockers}

    if not enabled:
        reason = "Altium Designer live reload is disabled. Enable --altium-reload or the workbench option."
    elif _norm_path_key(target) != _norm_path_key(info.output_intlib_path):
        reason = (
            f"Altium live reload requires the .LibPkg default output ({info.output_intlib_path}). "
            "Remove the custom --output."
        )
    elif relocated_sources:
        reason = "The .LibPkg has stale relocated document paths. Fix the paths in Altium Designer."
    elif not altium_lockers:
        if lockers:
            reason = (
                "Altium live reload requires an identified Altium Designer instance; "
                "the file is locked by non-Altium process(es)."
            )
        else:
            reason = "Could not resolve a running Altium Designer executable (X2.exe or DXP.exe)."
    elif len(unique_altium_pids) > 1:
        reason = (
            "Multiple Altium Designer instances are locking the .IntLib. "
            "Close extra Altium Designer instances so only one locks the library and retry."
        )
    elif any(process.elevation_mismatch for process in altium_lockers):
        reason = (
            "Altium Designer is running with a different elevation level (Administrator vs standard user; "
            "UAC/UIPI blocks script IPC). Run jlc2ad with the same privilege level as Altium Designer and retry."
        )
    elif any(process.exe_path is None for process in altium_lockers):
        reason = "Could not resolve a running Altium Designer executable (X2.exe or DXP.exe)."
    else:
        exe_path = altium_lockers[0].exe_path
        assert exe_path is not None
        try:
            return altium_reload_api.compile_and_reload_in_altium(
                _logical_path(info.libpkg_path),
                target,
                exe_path,
                source_paths=[_logical_path(p) for p in (*info.schlib_paths, *info.pcblib_paths)],
                expected_component_count=expected_components,
                min_output_mtime_ns=min_output_mtime_ns,
            )
        except OSError as exc:
            raise PermissionError(
                f"{context} Altium live reload failed: {exc}. Check the project in Altium Designer."
            ) from exc

    raise PermissionError(
        f"{context} {reason} Close or unload the .IntLib in the locking application and retry native compilation."
    ) from lock_error


def _publish_intlib(
    staged_path: Path,
    target: Path,
    *,
    backup: bool,
    info: LibPkgInfo,
    altium_reload: bool,
    expected_components: int,
    min_output_mtime_ns: int | None = None,
) -> tuple[str | None, altium_reload_api.AltiumReloadResult | None]:
    backup_path: Path | None = None
    reload_result = None

    with _publish_locks([target]):
        if target.exists() and _is_file_readonly(target):
            raise _readonly_error(target)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            if _is_windows_lock_error(exc):
                raise _directory_permission_error(target, exc) from exc
            raise
        pending = target.with_name(f"{target.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.jlc2adtmp")
        try:
            try:
                _exclusive_copy(staged_path, pending)
            except OSError as exc:
                if _is_windows_lock_error(exc):
                    raise _directory_permission_error(target, exc) from exc
                raise
            if backup and target.is_file():
                backup_path = _create_backup(target)
            try:
                os.replace(pending, target)
            except OSError as exc:
                if not _is_windows_lock_error(exc):
                    raise
                if not target.exists():
                    raise _directory_permission_error(target, exc) from exc
                if _is_file_readonly(target):
                    raise _readonly_error(target) from exc

                try:
                    lockers: list[altium_reload_api.LockingProcess] | None = (
                        altium_reload_api.find_locking_processes(target)
                    )
                    inspect_error: OSError | None = None
                except OSError as inspect_exc:
                    lockers = []
                    inspect_error = inspect_exc

                last_exc = exc
                replaced = False
                if not any(process.is_altium for process in lockers):
                    for _ in range(2):
                        time.sleep(0.15)
                        try:
                            os.replace(pending, target)
                            replaced = True
                            break
                        except OSError as retry_exc:
                            if not _is_windows_lock_error(retry_exc):
                                raise
                            last_exc = retry_exc
                    if not replaced and (not lockers or inspect_error is not None):
                        try:
                            lockers = altium_reload_api.find_locking_processes(target)
                            inspect_error = None
                        except OSError as refresh_exc:
                            lockers = []
                            inspect_error = refresh_exc

                if not replaced:
                    pending.unlink(missing_ok=True)
                    reload_result = _reload_locked_intlib(
                        target,
                        info,
                        last_exc,
                        enabled=altium_reload,
                        expected_components=expected_components,
                        min_output_mtime_ns=min_output_mtime_ns,
                        lockers=lockers,
                        inspect_error=inspect_error,
                    )
        except BaseException:
            if backup_path is not None and _files_identical(target, backup_path):
                backup_path.unlink(missing_ok=True)
            raise
        finally:
            pending.unlink(missing_ok=True)

    return (str(backup_path) if backup_path is not None else None), reload_result


def compile_intlib(
    libpkg_path: Path | str,
    *,
    output_path: Path | str | None = None,
    backup: bool = False,
    allow_duplicate_fields: bool = True,
    altium_reload: bool = True,
) -> IntLibCompileResult:
    """Compile a native .IntLib, delegating an Altium-held output lock when enabled."""
    started = time.perf_counter()
    info = parse_libpkg(libpkg_path)
    target_path = _logical_path(output_path) if output_path is not None else Path(info.output_intlib_path)

    warnings: list[str] = []
    for doc in info.relocated_documents:
        warnings.append(
            f"Relocated document path resolved locally: {doc.raw_path} -> {doc.resolved_path}"
        )
    for doc in info.missing_documents:
        warnings.append(f"Missing document referenced by {Path(info.libpkg_path).name}: {doc.raw_path}")
    for doc in info.other_documents:
        warnings.append(
            f"Non-SchLib/PcbLib document not embedded by native compiler: {Path(doc.resolved_path).name}"
        )

    if not info.schlib_paths:
        raise ValueError(f"LibPkg contains no existing .SchLib documents to compile: {info.libpkg_path}")

    with tempfile.TemporaryDirectory(prefix="jlc2ad_intlib_") as tmp_name:
        tmp_dir = Path(tmp_name)

        # 1. Read & index PcbLib sources (each read from disk exactly once).
        pcb_sources: list[_PcbSource] = []
        for idx, pcb_str in enumerate(info.pcblib_paths):
            pcb_file = Path(pcb_str)
            raw_bytes = pcb_file.read_bytes()
            footprints = _extract_pcblib_metadata(raw_bytes)
            pcb_sources.append(
                _PcbSource(
                    index=idx,
                    path=pcb_file,
                    virtual_path=f":\\PCBLib\\{idx}.pcblib",
                    raw_bytes=raw_bytes,
                    sha256=hashlib.sha256(raw_bytes).digest(),
                    footprints=footprints,
                )
            )

        # 2. Load SchLib sources & build component cross-references.
        sch_sources: list[_SchSource] = []
        components: list[_ComponentEntry] = []
        missing_footprints: list[str] = []

        for idx, sch_str in enumerate(info.schlib_paths):
            sch_file = Path(sch_str)
            raw_bytes = sch_file.read_bytes()
            sch_source = _SchSource(
                index=idx,
                path=sch_file,
                virtual_path=f":\\SchLib\\{idx}.schlib",
                raw_bytes=raw_bytes,
                sha256=hashlib.sha256(raw_bytes).digest(),
            )
            sch_sources.append(sch_source)
            sch_lib, sch_warnings = load_schlib(
                sch_file,
                allow_duplicate_fields=allow_duplicate_fields,
                work_dir=tmp_dir,
                source_path=sch_file,
            )
            warnings.extend(sch_warnings)
            for symbol in sch_lib.symbols:
                components.append(
                    _build_component_entry(symbol, sch_source, pcb_sources, missing_footprints)
                )

        # Sort components with Windows/Altium case-insensitive collation.
        components.sort(key=lambda item: _ALTIUM_SORT_KEY(item.name))

        # Deduplicate linked PCBLIB models for the trailing Parameters   .bin table.
        linked_footprint_count = 0
        unique_linked_map: dict[tuple[str, str], tuple[str, _FootprintMeta]] = {}
        for comp in components:
            for model in comp.models:
                if model.has_source_stream and model.footprint_meta is not None:
                    linked_footprint_count += 1
                    key = (model.model_type.upper(), model.model_name.casefold())
                    unique_linked_map.setdefault(key, (model.model_name, model.footprint_meta))

        unique_linked_sorted = sorted(
            unique_linked_map.values(),
            key=lambda item: _ALTIUM_SORT_KEY(item[0]),
        )

        # 3. Serialize metadata streams & build staged OLE v3 IntLib (zero root CLSID).
        lcr_bytes = _serialize_libcrossref(components, warnings)
        prm_bytes, expected_param_records = _serialize_parameters_bin(components, unique_linked_sorted)

        writer = AltiumOleWriter(clsid=_ZERO_CLSID)
        writer.add_stream(_VERSION_STREAM_NAME, _INTLIB_VERSION_STREAM)
        writer.add_stream(_LIBCROSSREF_STREAM_NAME, _COMPRESSED_PREFIX + zlib.compress(lcr_bytes, 6))
        writer.add_stream(_PARAMETERS_STREAM_NAME, _COMPRESSED_PREFIX + zlib.compress(prm_bytes, 6))
        for src in sch_sources:
            writer.add_stream(f"SchLib/{src.index}.schlib", _COMPRESSED_PREFIX + zlib.compress(src.raw_bytes, 6))
        for src in pcb_sources:
            writer.add_stream(f"PCBLib/{src.index}.pcblib", _COMPRESSED_PREFIX + zlib.compress(src.raw_bytes, 6))

        staged_path = tmp_dir / f"{info.name}.IntLib"
        writer.write(staged_path)

        # 4. Strict readback verification before publishing.
        total_models = sum(len(comp.models) for comp in components)
        _verify_staged_intlib(
            staged_path,
            sch_sources,
            pcb_sources,
            expected_components=len(components),
            expected_models=total_models,
            expected_param_records=expected_param_records,
        )

        # 5. Atomically publish, or let the running Altium replace its locked output.
        source_paths = [
            Path(info.libpkg_path),
            *(Path(p) for p in info.schlib_paths),
            *(Path(p) for p in info.pcblib_paths),
        ]
        source_mtimes = [src.stat().st_mtime_ns for src in source_paths if src.is_file()]
        min_output_mtime_ns = max(source_mtimes) if source_mtimes else None

        backup_path, reload_result = _publish_intlib(
            staged_path,
            target_path,
            backup=backup,
            info=info,
            altium_reload=altium_reload,
            expected_components=len(components),
            min_output_mtime_ns=min_output_mtime_ns,
        )
        output_size = reload_result.output_size_bytes if reload_result else target_path.stat().st_size
        if reload_result and reload_result.closed is False:
            warnings.append(
                "Altium compiled and refreshed the library, but could not close the temporarily opened .LibPkg."
            )
        if reload_result and reload_result.restored is False:
            warnings.append(
                "Altium compiled and refreshed the library, but could not restore the previously focused project."
            )
        if reload_result and reload_result.reopened_docs > 0:
            warnings.append(
                f"Altium temporarily closed and reopened {reload_result.reopened_docs} unmodified open source "
                "library document(s) so the updated disk files were compiled."
            )

    if missing_footprints:
        preview = ", ".join(missing_footprints[:5])
        suffix = f" (+{len(missing_footprints) - 5} more)" if len(missing_footprints) > 5 else ""
        warnings.append(
            f"{len(missing_footprints)} footprint link(s) not found in package .PcbLib: {preview}{suffix}"
        )

    elapsed = round(time.perf_counter() - started, 3)
    return IntLibCompileResult(
        libpkg_path=info.libpkg_path,
        intlib_path=str(target_path),
        schlib_count=len(sch_sources),
        pcblib_count=len(pcb_sources),
        component_count=len(components),
        linked_footprint_count=linked_footprint_count,
        unique_footprint_count=len(unique_linked_sorted),
        missing_footprints=missing_footprints,
        output_size_bytes=output_size,
        backup_path=backup_path,
        elapsed_seconds=elapsed,
        warnings=list(dict.fromkeys(warnings)),
        compile_backend="altium" if reload_result else "native",
        reloaded_in_altium=reload_result is not None,
    )


__all__ = [
    "compile_intlib",
    "discover_libpkg",
    "parse_libpkg",
]
