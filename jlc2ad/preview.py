"""High-fidelity in-memory / temporary-dir preview generation (SVG + 3D mesh)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import math
import xml.etree.ElementTree as ET
from collections.abc import Callable, Mapping
from pathlib import Path
from tempfile import TemporaryDirectory

import altium_monkey as a

from . import fetch
from .convert import convert_part
from .geometry import (
    MILS_MM,
    bounds,
    obj_geometry_from_bytes,
    pad_outline_mm,
    placed_mesh,
    placement_from_display_anchor,
    silkscreen_segments_mm,
    step_geometry_from_bytes,
)
from .models import FetchedPart, PartPreview, PreviewLayer, PreviewModel3D, StyleProfile
from .schematic import numbers, xy

_PREVIEW_MAX_TRIANGLES = 45_000


def _clean_url(value: object) -> str:
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if text.startswith("//"):
        text = "https:" + text
    return text if text.startswith(("https://", "http://")) else ""


def _extract_datasheet(part: FetchedPart) -> str:
    for container in (
        part.parameters,
        part.footprint_data.get("head", {}).get("c_para", {}),
        part.symbol_data.get("head", {}).get("c_para", {}),
    ):
        if isinstance(container, Mapping):
            for key in ("Datasheet", "link", "datasheet"):
                url = _clean_url(container.get(key))
                if url:
                    return url
    return ""


def _parse_footprint_layers(svg_text: str) -> list[PreviewLayer]:
    layers: list[PreviewLayer] = []
    if not svg_text:
        return layers
    try:
        root = ET.fromstring(svg_text)
    except ET.ParseError:
        return layers
    for elem in root.iter():
        tag = elem.tag.rsplit("}", 1)[-1]
        if tag != "g":
            continue
        gid = elem.attrib.get("id", "")
        if not gid.startswith("layer-"):
            continue
        name = elem.attrib.get("data-layer-name") or gid.removeprefix("layer-")
        display = elem.attrib.get("data-layer-display-name") or name
        role = elem.attrib.get("data-layer-role") or "other"
        color = elem.attrib.get("data-color") or "#94a3b8"
        raw_count = elem.attrib.get("data-primitive-count", "0")
        try:
            primitive_count = int(raw_count)
        except ValueError:
            primitive_count = 0
        layers.append(
            PreviewLayer(
                id=gid,
                name=name,
                display_name=display,
                role=role,
                color=color,
                primitive_count=primitive_count,
            )
        )
    return layers


def _build_preview_3d(
    part: FetchedPart,
    pads_or_outlines: list,
    temp_dir: Path,
    warnings: list[str],
    *,
    models: list | None = None,
    silkscreen_lines_mm: list[float] | None = None,
) -> tuple[PreviewModel3D | None, int]:
    head = part.footprint_data.get("head", {})
    origin = (float(head["x"]), float(head["y"]))
    source_models = part.models if models is None else models
    downloaded = [
        m
        for m in source_models
        if m.status == "downloaded" and (m.obj_bytes or m.step_bytes)
    ]
    if not downloaded:
        return None, 0

    all_vertices: list[float] = []
    all_triangles: list[int] = []
    all_points: list[list[float]] = []
    all_materials: list[list[float]] = []
    all_tri_materials: list[int] = []
    used_obj = False
    used_step = False
    model_count = 0
    decimated = False

    for model in downloaded:
        try:
            attrs = model.source_transform or {}
            rotation = numbers(str(attrs.get("c_rotation") or "0,0,0"))
            location = numbers(str(attrs.get("c_origin") or f"{origin[0]},{origin[1]}"))
            lowest_z_mm = float(attrs.get("z") or 0) * 0.254
            if (
                len(rotation) != 3
                or len(location) != 2
                or not all(math.isfinite(v) for v in (*rotation, *location, lowest_z_mm))
            ):
                raise ValueError("Invalid 3D model transform")

            mesh = None
            model_mats: list[list[float]] = []
            model_tri_mats: list[int] = []
            if model.obj_bytes:
                try:
                    mesh = obj_geometry_from_bytes(model.obj_bytes)
                    model_mats = mesh.get("materials") or []
                    model_tri_mats = mesh.get("triangle_materials") or []
                    used_obj = True
                except (ValueError, UnicodeError) as obj_exc:
                    if not model.step_bytes:
                        raise obj_exc

            if mesh is None and model.step_bytes:
                mesh = step_geometry_from_bytes(
                    model.step_bytes,
                    temp_dir,
                    deflection=0.15,
                    angle_rad=0.5,
                    fast_preview=True,
                )
                if len(mesh["triangles"]) > _PREVIEW_MAX_TRIANGLES:
                    coarse = step_geometry_from_bytes(
                        model.step_bytes,
                        temp_dir,
                        deflection=0.30,
                        angle_rad=0.65,
                        fast_preview=True,
                    )
                    if len(coarse["triangles"]) < len(mesh["triangles"]):
                        mesh = coarse
                        decimated = True
                used_step = True

            if mesh is None:
                continue

            anchor = [v * MILS_MM for v in xy(location, origin)]
            placement = placement_from_display_anchor(mesh, rotation, anchor, lowest_z_mm)
            placed = placed_mesh(mesh, placement)
            base = len(all_points)
            mat_offset = len(all_materials)
            if model_mats:
                all_materials.extend(model_mats)

            all_points.extend(placed)
            for pt in placed:
                all_vertices.extend((round(pt[0], 4), round(pt[1], 4), round(pt[2], 4)))
            tris = mesh["triangles"]
            for tri in tris:
                all_triangles.extend((base + tri[0], base + tri[1], base + tri[2]))
            if model_tri_mats and len(model_tri_mats) == len(tris):
                all_tri_materials.extend(
                    (mat_offset + m_idx) if m_idx >= 0 else -1 for m_idx in model_tri_mats
                )
            else:
                all_tri_materials.extend([-1] * len(tris))
            model_count += 1
        except (ValueError, RuntimeError, OverflowError, OSError, TypeError) as exc:
            warnings.append(f"3D model {model.uuid} preview failed: {exc}")

    if not all_points or not all_triangles:
        return None, model_count

    pad_outlines = [
        item if isinstance(item, dict) else pad_outline_mm(item)
        for item in pads_or_outlines
    ]
    source_format = "obj" if used_obj and not used_step else "step"
    return (
        PreviewModel3D(
            bounds_mm=[round(v, 4) for v in bounds(all_points)],
            vertices=all_vertices,
            triangles=all_triangles,
            pad_outlines_mm=pad_outlines,
            silkscreen_lines_mm=list(silkscreen_lines_mm or []),
            model_count=model_count,
            triangle_count=len(all_triangles) // 3,
            decimated=decimated,
            materials=all_materials,
            triangle_materials=all_tri_materials if all_materials else [],
            source_format=source_format,
        ),
        model_count,
    )


def _clean_meta_text(value: object) -> str:
    text = str(value or "").strip()
    return "" if text.lower() in ("null", "none", "undefined") else text


def render_part_preview_2d_with_overlay(
    part: FetchedPart,
    *,
    restyle: bool = True,
    style_profile: StyleProfile | Mapping | None = None,
) -> tuple[PartPreview, list[dict], list[float]]:
    """Render native Altium Schematic & Footprint SVGs plus 3D overlay pad/silkscreen geometry."""
    normalized = fetch.normalize_part_id(part.lcsc)
    result = PartPreview(lcsc=normalized)
    pad_outlines: list[dict] = []
    silkscreen_lines: list[float] = []

    with TemporaryDirectory(prefix="jlc2ad_preview2d_") as name:
        tmp = Path(name)
        try:
            result.title = part.title
            result.description = _clean_meta_text(part.description)
            result.manufacturer = _clean_meta_text(part.parameters.get("Manufacturer"))
            result.datasheet_url = _extract_datasheet(part)

            ref_warnings: list[str] = []
            refs = fetch.extract_model_refs(part.footprint_data, ref_warnings)
            downloaded = [
                m for m in part.models if m.status == "downloaded" and (m.obj_bytes or m.step_bytes)
            ]
            result.available_model_count = max(len(refs), len(downloaded))
            result.has_3d_model = result.available_model_count > 0

            converted = convert_part(
                part,
                embed_3d=False,
                restyle=restyle,
                style_profile=style_profile,
                temp_dir=tmp,
            )
            result.design_item_id = converted.design_item_id
            result.comment = converted.comment
            result.footprint_name = converted.footprint_name
            result.pin_count = converted.pin_count
            result.pad_count = converted.pad_count
            result.blockers = list(converted.blockers)
            result.convertible = not converted.blockers
            warnings = list(dict.fromkeys([*part.warnings, *ref_warnings, *converted.warnings]))

            sch_path = tmp / "preview.SchLib"
            pcb_path = tmp / "preview.PcbLib"
            try:
                converted.schlib.save(sch_path, sync_pin_text_data=True)
                reloaded_sch = a.AltiumSchLib(sch_path)
                if reloaded_sch.symbols:
                    sym = reloaded_sch.symbols[0]
                    part_count = max(1, int(getattr(sym, "part_count", 1) or 1))
                    result.part_count = part_count
                    if part_count > 1:
                        part_svgs = [
                            reloaded_sch.symbol_to_svg(sym.name, part_id=unit)
                            for unit in range(1, part_count + 1)
                        ]
                        result.schematic_part_svgs = part_svgs
                        result.schematic_svg = part_svgs[0]
                    else:
                        svg_text = reloaded_sch.symbol_to_svg(sym.name)
                        result.schematic_svg = svg_text
                        result.schematic_part_svgs = [svg_text]
            except Exception as exc:
                warnings.append(f"Schematic SVG preview unavailable: {exc}")

            try:
                converted.pcblib.save(pcb_path)
                reloaded_pcb = a.AltiumPcbLib.from_file(pcb_path)
                if reloaded_pcb.footprints:
                    fp = reloaded_pcb.footprints[0]
                    pad_outlines = [pad_outline_mm(pad) for pad in fp.pads]
                    silkscreen_lines = silkscreen_segments_mm(fp)
                    svg_text = fp.to_svg()
                    result.footprint_svg = svg_text
                    result.footprint_layers = _parse_footprint_layers(svg_text)
            except Exception as exc:
                warnings.append(f"Footprint SVG preview unavailable: {exc}")

            result.warnings = list(dict.fromkeys(warnings))
        except Exception as exc:
            result.error = str(exc) or type(exc).__name__
            if result.error not in result.blockers:
                result.blockers.append(result.error)
            result.convertible = False

    return result, pad_outlines, silkscreen_lines


def render_part_preview_2d(
    part: FetchedPart,
    *,
    restyle: bool = True,
    style_profile: StyleProfile | Mapping | None = None,
) -> tuple[PartPreview, list[dict]]:
    """Render native Altium Schematic & Footprint SVGs from an in-memory FetchedPart."""
    result, pad_outlines, _ = render_part_preview_2d_with_overlay(
        part, restyle=restyle, style_profile=style_profile
    )
    return result, pad_outlines


def render_part_preview_3d(
    part: FetchedPart,
    pad_outlines_mm: list[dict],
    *,
    models: list | None = None,
    silkscreen_lines_mm: list[float] | None = None,
) -> tuple[PreviewModel3D | None, int, list[str]]:
    """Build interactive 3D preview mesh (OBJ fast path with parallel STEP fallback)."""
    warnings: list[str] = []
    source_models = part.models if models is None else models
    has_payload = any(
        m.status == "downloaded" and (m.obj_bytes or m.step_bytes) for m in source_models
    )
    if not has_payload:
        fetched_models, fetch_warnings = fetch.fetch_preview_models(part)
        warnings.extend(fetch_warnings)
        source_models = fetched_models

    with TemporaryDirectory(prefix="jlc2ad_preview3d_") as name:
        model_3d, ok_count = _build_preview_3d(
            part,
            pad_outlines_mm,
            Path(name),
            warnings,
            models=source_models,
            silkscreen_lines_mm=silkscreen_lines_mm,
        )

    if ok_count and model_3d is not None:
        if model_3d.source_format == "obj":
            warnings.append(
                "3D 预览使用立创轻量网格加速显示，正式入库时将嵌入原始高精度 STEP 模型"
            )
        else:
            warnings.append(
                "STEP placement computed with OpenCASCADE; verify pin-1 alignment and height in Altium"
            )
    elif not any("unavailable" in w for w in warnings):
        warnings.append("No usable 3D model available for preview")

    return model_3d, ok_count, list(dict.fromkeys(warnings))


def preview_part(
    cid: str,
    *,
    include_3d: bool = True,
    restyle: bool = True,
    style_profile: StyleProfile | Mapping | None = None,
    fetcher: Callable[..., FetchedPart] | None = None,
) -> PartPreview:
    """Fetch and render native Altium SVGs and optional 3D mesh without leaving files."""
    normalized = fetch.normalize_part_id(cid)
    result = PartPreview(lcsc=normalized)

    try:
        if fetcher is not None:
            part = fetcher(normalized, include_3d=include_3d)
            if fetch.normalize_part_id(part.lcsc) != normalized:
                raise ValueError(f"Requested {normalized}, received {part.lcsc}")
            result, pad_outlines, silkscreen_lines = render_part_preview_2d_with_overlay(
                part, restyle=restyle, style_profile=style_profile
            )
            if include_3d:
                has_payload = any(
                    m.status == "downloaded" and (m.obj_bytes or m.step_bytes)
                    for m in part.models
                )
                if has_payload:
                    model_3d, ok_count, extra_warnings = render_part_preview_3d(
                        part,
                        pad_outlines,
                        models=part.models,
                        silkscreen_lines_mm=silkscreen_lines,
                    )
                    result.model_3d = model_3d
                    result.embedded_model_count = ok_count
                    result.warnings = list(dict.fromkeys([*result.warnings, *extra_warnings]))
                else:
                    result.warnings = list(
                        dict.fromkeys([*result.warnings, "No usable STEP model available for 3D preview"])
                    )
            return result

        # Live fast path: fetch JSON once, then overlap 3D preview fetch with 2D SVG rendering.
        part = fetch.fetch_part(normalized, include_3d=False)
        if fetch.normalize_part_id(part.lcsc) != normalized:
            raise ValueError(f"Requested {normalized}, received {part.lcsc}")

        has_refs = bool(fetch.extract_model_refs(part.footprint_data))
        if include_3d and has_refs:
            with ThreadPoolExecutor(max_workers=1) as pool:
                future_3d = pool.submit(fetch.fetch_preview_models, part)
                result, pad_outlines, silkscreen_lines = render_part_preview_2d_with_overlay(
                    part, restyle=restyle, style_profile=style_profile
                )
                fetched_models, fetch_warnings = future_3d.result()
            model_3d, ok_count, extra_warnings = render_part_preview_3d(
                part,
                pad_outlines,
                models=fetched_models,
                silkscreen_lines_mm=silkscreen_lines,
            )
            result.model_3d = model_3d
            result.embedded_model_count = ok_count
            result.warnings = list(
                dict.fromkeys([*result.warnings, *fetch_warnings, *extra_warnings])
            )
        else:
            result, _, _ = render_part_preview_2d_with_overlay(
                part, restyle=restyle, style_profile=style_profile
            )
            if include_3d and not has_refs:
                result.warnings = list(
                    dict.fromkeys([*result.warnings, "No usable STEP model available for 3D preview"])
                )
    except Exception as exc:
        result.error = str(exc) or type(exc).__name__
        if result.error not in result.blockers:
            result.blockers.append(result.error)
        result.convertible = False

    return result
