"""Schematic text styling with a built-in profile."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import asdict, replace
from pathlib import Path

import altium_monkey as a
from altium_monkey.altium_font_manager import FontIDManager

from .models import StyleProfile

DEFAULT_STYLE_PROFILE = StyleProfile()
_COLOR = re.compile(r"#[0-9a-fA-F]{6}")
_PRESERVE = ("other_text_colors", "graphics_and_pin_line_colors", "annotation_font_sizes")


def _profile(value: StyleProfile | Mapping | None) -> StyleProfile:
    if value is None:
        return DEFAULT_STYLE_PROFILE
    if isinstance(value, StyleProfile):
        value = asdict(value)
    if not isinstance(value, Mapping):
        raise ValueError("Style profile must be an object.")
    fields = asdict(DEFAULT_STYLE_PROFILE)
    unknown = set(value) - set(fields) - set(_PRESERVE) - {"schema"}
    if unknown:
        raise ValueError(f"Unknown style profile fields: {', '.join(sorted(map(str, unknown)))}")
    if type(value.get("schema", 1)) is not int or value.get("schema", 1) != 1:
        raise ValueError("Unsupported style profile schema.")
    if any(value.get(key, "preserve") != "preserve" for key in _PRESERVE):
        raise ValueError("Graphic colors, other text colors, and annotation sizes must be preserved.")
    fields.update({key: value[key] for key in fields if key in value})
    family, size = fields["font_family"], fields["pin_font_size_pt"]
    if not isinstance(family, str) or not family.strip():
        raise ValueError("font_family must be a nonempty string.")
    # Altium stores the size in a signed 16-bit font-table field.
    if type(size) is not int or not 1 <= size <= 32767:
        raise ValueError("pin_font_size_pt must be an integer between 1 and 32767.")
    colors, replacement = fields["blue_text_colors"], fields["blue_text_replacement"]
    if not isinstance(colors, (list, tuple)):
        raise ValueError("blue_text_colors must be a list of #RRGGBB colors.")
    for color in (*colors, replacement):
        if not isinstance(color, str) or not _COLOR.fullmatch(color):
            raise ValueError(f"Style colors must use #RRGGBB: {color!r}")
    return StyleProfile(family.strip(), size, tuple(colors), replacement)


def load_style_profile(path: str | Path | None = None) -> StyleProfile:
    if path is None:
        return DEFAULT_STYLE_PROFILE
    value = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    if not isinstance(value, dict):
        raise ValueError("Style profile must be a JSON object.")
    return _profile(value)


def ad_color(css: str) -> int:
    """Translate CSS RGB to the byte order used in Altium records."""
    if not _COLOR.fullmatch(css):
        raise ValueError(f"Expected #RRGGBB, got {css!r}")
    return int.from_bytes(bytes.fromhex(css[1:]), "little")


def apply_symbol_style(
    library: a.AltiumSchLib, profile: StyleProfile | Mapping | None = None
) -> None:
    """Apply text styles. Save the resulting library with sync_pin_text_data=True."""
    profile = _profile(profile)
    if library.font_manager is None:
        library.font_manager = FontIDManager.from_font_dict({})
    manager = library.font_manager
    family, size = profile.font_family, profile.pin_font_size_pt
    pin_font_id = manager.get_or_create_font(font_name=family, font_size=size)
    blue = {ad_color(color) for color in profile.blue_text_colors}
    replacement = ad_color(profile.blue_text_replacement)
    for symbol in library.symbols:
        for obj in symbol.objects:
            if isinstance(obj, a.AltiumSchPin):
                for settings in (obj.name_settings, obj.designator_settings):
                    # Default pin text inherits the pin line color.
                    color = settings.color
                    if settings.font_mode != a.PinItemMode.CUSTOM or color is None:
                        color = obj.color
                    settings.font_mode = a.PinItemMode.CUSTOM
                    settings.font_id = pin_font_id
                    settings.font_name = family
                    settings.font_size = size
                    settings.font_bold = False
                    settings.font_italic = False
                    settings.color = replacement if color in blue else color
            elif hasattr(obj, "font_id") and hasattr(obj, "text") and hasattr(obj, "color"):
                font = getattr(obj, "font", None)
                if font is not None:
                    # Fresh annotations may still hold a font specification instead of a table ID.
                    obj.font = replace(font, name=family)
                else:
                    old = manager.get_font_info(obj.font_id) or manager.get_font_info(1)
                    obj.font_id = manager.get_or_create_font(
                        font_name=family,
                        font_size=old["size"],
                        bold=old["bold"],
                        italic=old["italic"],
                        underline=old["underline"],
                        strikeout=old["strikeout"],
                        rotation=old["rotation"],
                    )
                if obj.color in blue:
                    obj.color = replacement
