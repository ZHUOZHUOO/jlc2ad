"""Source part numbers, native library names and lookup helpers."""

from __future__ import annotations

import re
from collections.abc import Mapping

from .fetch import normalize_part_id
from .models import FetchedPart


def _field(part: FetchedPart | Mapping, name: str, default=None):
    if isinstance(part, Mapping):
        return part.get(name, default)
    return getattr(part, name, default)


def component_value(part: FetchedPart | Mapping) -> tuple[str, str]:
    """Return the visible Comment and the source field for its value."""
    cid = normalize_part_id(_field(part, "lcsc"))
    parameters = _field(part, "parameters", {})
    candidates = (
        ("parameters.Value", parameters.get("Value")),
        ("parameters.Manufacturer Part", parameters.get("Manufacturer Part")),
        ("parameters.name", parameters.get("name")),
        ("title", _field(part, "title")),
    )
    for source, candidate in candidates:
        if not isinstance(candidate, str):
            continue
        text = re.sub(r"[_\s-]+C[1-9][0-9]{0,11}$", "", candidate.strip(), flags=re.I)
        text = text.strip()
        if text and text.upper() != cid:
            return text, source
    raise ValueError(f"{cid}: visible component Value is missing")


def footprint_identity(part: FetchedPart | Mapping) -> dict:
    """Keep EasyEDA's package title, including suffixes and long native names."""
    cid = normalize_part_id(_field(part, "lcsc"))
    name = _field(part, "footprint_name")
    if not isinstance(name, str) or not name.strip() or name.strip().upper() == cid:
        raise ValueError(f"{cid}: EasyEDA footprint name missing")
    name = name.strip()
    # The PCB writer uses a one-byte ASCII length for native patterns.
    if (
        not name.isascii()
        or len(name) > 255
        or any(ord(c) < 32 for c in name)
        or "|" in name
    ):
        raise ValueError(
            f"{cid}: source footprint name cannot be stored losslessly by this PCB writer"
        )
    return {
        "lcsc": cid,
        "pattern": name,
        "name_source": "footprint_name",
        "source_uuid": _field(part, "footprint_uuid"),
    }


def symbol_identity(part: FetchedPart | Mapping) -> dict[str, str]:
    """Keep the manufacturer name in Altium and use the C-number as the OLE key."""
    cid = normalize_part_id(_field(part, "lcsc"))
    parameters = _field(part, "parameters", {})
    candidates = (
        ("parameters.Manufacturer Part", parameters.get("Manufacturer Part")),
        ("parameters.name", parameters.get("name")),
        ("title", _field(part, "title")),
    )
    for source, value in candidates:
        if not isinstance(value, str):
            continue
        name = value.strip()
        if (
            not name
            or name.upper() == cid
            or name.casefold() in {"none", "null", "n/a", "unknown", "~"}
        ):
            continue
        # SectionKeys allows names with slashes and names longer than 31 characters.
        if any(ord(ch) < 32 for ch in name) or "|" in name:
            raise ValueError(f"{cid}: invalid product name in {source}")
        return {
            "lcsc": cid,
            "design_item_id": name,
            "lib_reference": name,
            "storage_key": cid,
            "name_source": source,
        }
    raise ValueError(f"{cid}: product name missing")


def library_symbol(
    library, part: FetchedPart | Mapping | str, report: Mapping | None = None
):
    """Find the symbol by its MPN and storage key."""
    if isinstance(part, str):
        cid = normalize_part_id(part)
        identity = (report or {}).get("symbol_identity")
    else:
        identity = symbol_identity(part)
        cid = identity["lcsc"]
    if identity:
        matches = [
            symbol
            for symbol in library.symbols
            if symbol.original_name == identity["lib_reference"]
            and symbol.name == identity["storage_key"]
        ]
    else:
        matches = [
            symbol
            for symbol in library.symbols
            if symbol.name == cid or symbol.original_name == cid
        ]
    if len(matches) != 1:
        raise ValueError(f"{cid}: symbol identity missing or ambiguous in SchLib")
    return matches[0]


def library_footprint(
    library, part: FetchedPart | Mapping | str, report: Mapping | None = None
):
    """Find the footprint using its exact source package name."""
    if isinstance(part, str):
        cid = normalize_part_id(part)
        name = (report or {}).get("footprint_identity", {}).get("pattern", cid)
    else:
        identity = footprint_identity(part)
        cid, name = identity["lcsc"], identity["pattern"]
    matches = [footprint for footprint in library.footprints if footprint.name == name]
    if len(matches) != 1:
        raise ValueError(f"{cid}: footprint name missing or ambiguous in PcbLib")
    return matches[0]
