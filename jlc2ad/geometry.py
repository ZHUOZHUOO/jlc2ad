"""STEP geometry and Altium body placement in millimetres."""

from __future__ import annotations

import math
from collections.abc import Sequence
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from typing import TypedDict


COORD_MM = 0.00000254
MILS_MM = 0.0254
_STEP_READER_LOCK = Lock()


class StepGeometry(TypedDict):
    bounds: list[float]
    solids: list[list[float]]
    valid: bool
    vertices: list[list[float]]
    triangles: list[list[int]]


class ModelPlacement(TypedDict):
    rotation: list[float]
    translation: list[float]


def matrix(angles: Sequence[float]) -> tuple[tuple[float, ...], ...]:
    """Build the right-handed rotation matrix for successive X, Y, Z rotations."""
    x, y, z = map(math.radians, angles)
    cx, sx = math.cos(x), math.sin(x)
    cy, sy = math.cos(y), math.sin(y)
    cz, sz = math.cos(z), math.sin(z)
    return (
        (cz * cy, cz * sy * sx - sz * cx, cz * sy * cx + sz * sx),
        (sz * cy, sz * sy * sx + cz * cx, sz * sy * cx - cz * sx),
        (-sy, cy * sx, cy * cx),
    )


def transform(
    point: Sequence[float],
    rotation: Sequence[float] = (0, 0, 0),
    translation: Sequence[float] = (0, 0, 0),
) -> list[float]:
    return [
        sum(coefficient * coordinate for coefficient, coordinate in zip(row, point))
        + offset
        for row, offset in zip(matrix(rotation), translation)
    ]


def bounds(points: Sequence[Sequence[float]]) -> list[float]:
    it = iter(points)
    first = next(it)
    xmin = xmax = first[0]
    ymin = ymax = first[1]
    zmin = zmax = first[2]
    for point in it:
        px, py, pz = point[0], point[1], point[2]
        if px < xmin:
            xmin = px
        elif px > xmax:
            xmax = px
        if py < ymin:
            ymin = py
        elif py > ymax:
            ymax = py
        if pz < zmin:
            zmin = pz
        elif pz > zmax:
            zmax = pz
    return [xmin, ymin, zmin, xmax, ymax, zmax]


def step_geometry(
    path: Path,
    *,
    deflection: float = 0.05,
    angle_rad: float = 0.35,
    fast_preview: bool = False,
    placement_only: bool = False,
) -> StepGeometry:
    """Read the STEP BRep and triangulate its faces with OpenCASCADE."""
    from OCP.Bnd import Bnd_Box
    from OCP.BRep import BRep_Tool
    from OCP.BRepBndLib import BRepBndLib
    from OCP.BRepCheck import BRepCheck_Analyzer
    from OCP.BRepMesh import BRepMesh_IncrementalMesh
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.Message import Message
    from OCP.STEPControl import STEPControl_Reader
    from OCP.TopAbs import TopAbs_FACE, TopAbs_REVERSED, TopAbs_SOLID
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopLoc import TopLoc_Location
    from OCP.TopoDS import TopoDS

    # STEP read errors ordinarily go to the process's stdout through OCCT's
    # default messenger. Report them as Python errors and restore the printers.
    with _STEP_READER_LOCK:
        printers = Message.DefaultMessenger_s().ChangePrinters()
        original = list(printers)
        printers.Clear()
        try:
            reader = STEPControl_Reader()
            if reader.ReadFile(str(Path(path).resolve())) != IFSelect_RetDone:
                raise ValueError(f"Cannot parse STEP: {path}")
            reader.TransferRoots()
        finally:
            printers.Clear()
            for printer in original:
                printers.Append(printer)
    shape = reader.OneShape()
    if shape.IsNull():
        raise ValueError(f"Empty STEP: {path}")

    def box(source) -> list[float]:
        bbox = Bnd_Box()
        BRepBndLib.AddOptimal_s(source, bbox, False, False)
        return list(bbox.Get())

    skip_heavy = fast_preview or placement_only
    solids: list[list[float]] = []
    if not skip_heavy:
        explorer = TopExp_Explorer(shape, TopAbs_SOLID)
        while explorer.More():
            solids.append(box(explorer.Current()))
            explorer.Next()

    BRepMesh_IncrementalMesh(shape, deflection, False, angle_rad, True).Perform()
    points: list[list[float]] = []
    triangles: list[list[int]] = []
    has_faces = False
    explorer = TopExp_Explorer(shape, TopAbs_FACE)
    while explorer.More():
        face = TopoDS.Face_s(explorer.Current())
        location = TopLoc_Location()
        mesh = BRep_Tool.Triangulation_s(face, location)
        if mesh is not None:
            nb_nodes = mesh.NbNodes()
            nb_tris = mesh.NbTriangles()
            if nb_tris > 0:
                has_faces = True
            trsf = location.Transformation()
            base_index = len(points)
            for index in range(1, nb_nodes + 1):
                point = mesh.Node(index).Transformed(trsf)
                points.append(
                    [round(point.X(), 5), round(point.Y(), 5), round(point.Z(), 5)]
                )
            if not placement_only:
                is_reversed = face.Orientation() == TopAbs_REVERSED
                for index in range(1, nb_tris + 1):
                    first, second, third = mesh.Triangle(index).Get()
                    if is_reversed:
                        second, third = third, second
                    triangles.append(
                        [base_index + first - 1, base_index + second - 1, base_index + third - 1]
                    )
        explorer.Next()

    if not has_faces or not points:
        raise ValueError(f"STEP has no faces: {path}")
    return {
        "bounds": bounds(points) if skip_heavy else box(shape),
        "solids": solids,
        "valid": True if skip_heavy else BRepCheck_Analyzer(shape).IsValid(),
        "vertices": points,
        "triangles": triangles,
    }


def step_geometry_from_bytes(
    step_bytes: bytes,
    temp_dir: Path | None = None,
    *,
    deflection: float = 0.05,
    angle_rad: float = 0.35,
    fast_preview: bool = False,
    placement_only: bool = False,
) -> StepGeometry:
    """Parse bytes through a temporary STEP file and remove it on every exit."""
    with TemporaryDirectory(prefix="jlc2ad_step_", dir=temp_dir) as folder:
        path = Path(folder) / "model.step"
        path.write_bytes(step_bytes)
        return step_geometry(
            path,
            deflection=deflection,
            angle_rad=angle_rad,
            fast_preview=fast_preview,
            placement_only=placement_only,
        )


def obj_geometry_from_bytes(obj_bytes: bytes) -> dict:
    """Parse lightweight EasyEDA OBJ mesh (in mm) with optional Kd material colors."""
    vertices: list[list[float]] = []
    triangles: list[list[int]] = []
    materials: list[list[float]] = []
    material_index: dict[str, int] = {}
    triangle_materials: list[int] = []

    verts_append = vertices.append
    tris_append = triangles.append
    tri_mats_append = triangle_materials.append
    isfinite = math.isfinite

    current_mtl_def: str | None = None
    active_mat_idx = -1

    text = obj_bytes.decode("utf-8", errors="replace")
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line[0] == "#":
            continue
        if line.startswith("v "):
            parts = line.split()
            if len(parts) < 4:
                continue
            vx, vy, vz = float(parts[1]), float(parts[2]), float(parts[3])
            if not (isfinite(vx) and isfinite(vy) and isfinite(vz)):
                raise ValueError("OBJ contains non-finite vertex coordinates")
            verts_append([vx, vy, vz])
        elif line.startswith("f "):
            tokens = line.split()[1:]
            n_tok = len(tokens)
            if n_tok < 3:
                continue
            n_verts = len(vertices)
            if n_tok == 3:
                t0, t1, t2 = tokens
                i0 = int(t0.partition("/")[0])
                i1 = int(t1.partition("/")[0])
                i2 = int(t2.partition("/")[0])
                i0 = i0 - 1 if i0 > 0 else n_verts + i0
                i1 = i1 - 1 if i1 > 0 else n_verts + i1
                i2 = i2 - 1 if i2 > 0 else n_verts + i2
                if not (0 <= i0 < n_verts and 0 <= i1 < n_verts and 0 <= i2 < n_verts):
                    raise ValueError(f"OBJ face vertex index out of range: {tokens}")
                tris_append([i0, i1, i2])
                tri_mats_append(active_mat_idx)
            else:
                indices: list[int] = []
                for tok in tokens:
                    raw_idx = int(tok.partition("/")[0])
                    idx = raw_idx - 1 if raw_idx > 0 else n_verts + raw_idx
                    if not 0 <= idx < n_verts:
                        raise ValueError(f"OBJ face vertex index out of range: {raw_idx}")
                    indices.append(idx)
                v0 = indices[0]
                for k in range(1, n_tok - 1):
                    tris_append([v0, indices[k], indices[k + 1]])
                    tri_mats_append(active_mat_idx)
        elif line.startswith("usemtl "):
            name = line.split(None, 1)[1].strip()
            active_mat_idx = material_index.get(name, -1)
        elif line.startswith("newmtl "):
            current_mtl_def = line.split(None, 1)[1].strip()
        elif line.startswith("Kd ") and current_mtl_def is not None:
            parts = line.split()
            if len(parts) >= 4:
                r_c = max(0.0, min(1.0, float(parts[1])))
                g_c = max(0.0, min(1.0, float(parts[2])))
                b_c = max(0.0, min(1.0, float(parts[3])))
                if isfinite(r_c) and isfinite(g_c) and isfinite(b_c):
                    rgb = [round(r_c, 4), round(g_c, 4), round(b_c, 4)]
                    if current_mtl_def in material_index:
                        materials[material_index[current_mtl_def]] = rgb
                    else:
                        material_index[current_mtl_def] = len(materials)
                        materials.append(rgb)

    if not vertices or not triangles:
        raise ValueError("OBJ contains no renderable triangles")

    return {
        "bounds": bounds(vertices),
        "vertices": vertices,
        "triangles": triangles,
        "materials": materials,
        "triangle_materials": triangle_materials if materials else [],
    }


def silkscreen_segments_mm(footprint) -> list[float]:
    """Extract Top/Bottom Overlay silkscreen line segments in mm [x1, y1, x2, y2, ...] for 3D overlay."""
    import altium_monkey as a

    silk_layers = {int(a.PcbLayer.TOP_OVERLAY), int(a.PcbLayer.BOTTOM_OVERLAY)}
    lines: list[float] = []
    extend = lines.extend

    def emit_seg(x1: float, y1: float, x2: float, y2: float) -> None:
        if math.hypot(x2 - x1, y2 - y1) > 1e-5:
            extend((round(x1, 4), round(y1, 4), round(x2, 4), round(y2, 4)))

    for track in getattr(footprint, "tracks", ()) or ():
        if int(track.layer) not in silk_layers:
            continue
        emit_seg(
            float(track.start_x) * COORD_MM,
            float(track.start_y) * COORD_MM,
            float(track.end_x) * COORD_MM,
            float(track.end_y) * COORD_MM,
        )

    for arc in getattr(footprint, "arcs", ()) or ():
        if int(arc.layer) not in silk_layers:
            continue
        cx = float(getattr(arc, "center_x", getattr(arc, "x", 0.0))) * COORD_MM
        cy = float(getattr(arc, "center_y", getattr(arc, "y", 0.0))) * COORD_MM
        radius = float(arc.radius) * COORD_MM
        width = float(getattr(arc, "width", 0.0)) * COORD_MM
        if radius <= 0 and width <= 0:
            continue
        start_deg = float(arc.start_angle)
        end_deg = float(arc.end_angle)
        span = end_deg - start_deg
        if abs(span) >= 360.0 - 1e-6 or math.isclose(start_deg % 360.0, end_deg % 360.0, abs_tol=1e-6):
            span = 360.0
        elif span <= 0:
            span += 360.0
        draw_r = radius if radius > 1e-5 else width / 2.0
        if draw_r <= 1e-5:
            continue
        steps = max(4, min(48, math.ceil(abs(span) / 15.0)))
        prev_x = cx + draw_r * math.cos(math.radians(start_deg))
        prev_y = cy + draw_r * math.sin(math.radians(start_deg))
        for k in range(1, steps + 1):
            ang = math.radians(start_deg + span * (k / steps))
            nx = cx + draw_r * math.cos(ang)
            ny = cy + draw_r * math.sin(ang)
            emit_seg(prev_x, prev_y, nx, ny)
            prev_x, prev_y = nx, ny

    for region in getattr(footprint, "regions", ()) or ():
        if int(region.layer) not in silk_layers:
            continue
        rings = [getattr(region, "outline_vertices", ()) or ()]
        rings.extend(getattr(region, "hole_vertices", ()) or ())
        for ring in rings:
            pts = [(float(v.x_raw) * COORD_MM, float(v.y_raw) * COORD_MM) for v in ring]
            if len(pts) < 2:
                continue
            for (x1, y1), (x2, y2) in zip(pts, pts[1:] + pts[:1]):
                emit_seg(x1, y1, x2, y2)

    for fill in getattr(footprint, "fills", ()) or ():
        if int(fill.layer) not in silk_layers:
            continue
        x1 = float(getattr(fill, "pos1_x_mils", 0.0)) * MILS_MM
        y1 = float(getattr(fill, "pos1_y_mils", 0.0)) * MILS_MM
        x2 = float(getattr(fill, "pos2_x_mils", 0.0)) * MILS_MM
        y2 = float(getattr(fill, "pos2_y_mils", 0.0)) * MILS_MM
        rot = math.radians(float(getattr(fill, "rotation", 0.0)))
        cx, cy = (x1 + x2) / 2.0, (y1 + y2) / 2.0
        hw, hh = abs(x2 - x1) / 2.0, abs(y2 - y1) / 2.0
        ca, sa = math.cos(rot), math.sin(rot)
        corners = [
            (cx + ca * lx - sa * ly, cy + sa * lx + ca * ly)
            for lx, ly in ((-hw, -hh), (hw, -hh), (hw, hh), (-hw, hh))
        ]
        for (ax, ay), (bx, by) in zip(corners, corners[1:] + corners[:1]):
            emit_seg(ax, ay, bx, by)

    return lines


def pad_outline_mm(pad) -> dict:
    """Return a Z=0 pad outline in millimetres for 3D overlay previews."""
    cx = float(pad.x) * COORD_MM
    cy = float(pad.y) * COORD_MM
    width = float(pad.top_width) * COORD_MM
    height = float(pad.top_height) * COORD_MM
    hole = float(pad.hole_size) * COORD_MM
    angle = math.radians(float(pad.rotation))
    cos_a, sin_a = math.cos(angle), math.sin(angle)
    is_circle = int(getattr(pad, "top_shape", 0)) == 1 and math.isclose(width, height, rel_tol=1e-3, abs_tol=1e-4)
    if is_circle and width > 0:
        radius = width / 2
        local = [
            (radius * math.cos(2 * math.pi * i / 16), radius * math.sin(2 * math.pi * i / 16))
            for i in range(16)
        ]
    else:
        hw, hh = width / 2, height / 2
        local = [(-hw, -hh), (hw, -hh), (hw, hh), (-hw, hh)]
    corners = [
        [round(cx + cos_a * lx - sin_a * ly, 4), round(cy + sin_a * lx + cos_a * ly, 4)]
        for lx, ly in local
    ]
    return {
        "number": str(getattr(pad, "designator", "") or ""),
        "center_mm": [round(cx, 4), round(cy, 4)],
        "corners_mm": corners,
        "hole_mm": round(hole, 4),
        "plated": bool(getattr(pad, "is_plated", True)),
    }


def body_placement(body) -> ModelPlacement:
    return {
        "rotation": [body.model_3d_rotx, body.model_3d_roty, body.model_3d_rotz],
        "translation": [
            body.model_2d_x * COORD_MM,
            body.model_2d_y * COORD_MM,
            body.model_3d_dz * COORD_MM,
        ],
    }


def placed_mesh(mesh, placement: ModelPlacement) -> list[list[float]]:
    (r00, r01, r02), (r10, r11, r12), (r20, r21, r22) = matrix(placement["rotation"])
    tx, ty, tz = placement["translation"]
    return [
        [
            r00 * p[0] + r01 * p[1] + r02 * p[2] + tx,
            r10 * p[0] + r11 * p[1] + r12 * p[2] + ty,
            r20 * p[0] + r21 * p[1] + r22 * p[2] + tz,
        ]
        for p in mesh["vertices"]
    ]


def placement_from_display_anchor(
    mesh, rotation: Sequence[float], xy_mm: Sequence[float], lowest_z_mm: float
) -> ModelPlacement:
    """Match the rotated STEP bounding-box centre and lowest surface to EasyEDA."""
    placement: ModelPlacement = {"rotation": list(rotation), "translation": [0, 0, 0]}
    xmin, ymin, zmin, xmax, ymax, _ = bounds(placed_mesh(mesh, placement))
    placement["translation"] = [
        xy_mm[0] - (xmin + xmax) / 2,
        xy_mm[1] - (ymin + ymax) / 2,
        lowest_z_mm - zmin,
    ]
    return placement
