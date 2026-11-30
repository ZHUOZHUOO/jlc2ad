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
    return [min(point[k] for point in points) for k in range(3)] + [
        max(point[k] for point in points) for k in range(3)
    ]


def step_geometry(
    path: Path,
    *,
    deflection: float = 0.05,
    angle_rad: float = 0.35,
    fast_preview: bool = False,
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

    solids: list[list[float]] = []
    if not fast_preview:
        explorer = TopExp_Explorer(shape, TopAbs_SOLID)
        while explorer.More():
            solids.append(box(explorer.Current()))
            explorer.Next()

    BRepMesh_IncrementalMesh(shape, deflection, False, angle_rad, fast_preview).Perform()
    points, triangles = [], []
    explorer = TopExp_Explorer(shape, TopAbs_FACE)
    while explorer.More():
        face = TopoDS.Face_s(explorer.Current())
        location = TopLoc_Location()
        mesh = BRep_Tool.Triangulation_s(face, location)
        if mesh is not None:
            base_index = len(points)
            for index in range(1, mesh.NbNodes() + 1):
                point = mesh.Node(index).Transformed(location.Transformation())
                points.append(
                    [round(value, 5) for value in (point.X(), point.Y(), point.Z())]
                )
            for index in range(1, mesh.NbTriangles() + 1):
                first, second, third = mesh.Triangle(index).Get()
                if face.Orientation() == TopAbs_REVERSED:
                    second, third = third, second
                triangles.append(
                    [base_index + vertex - 1 for vertex in (first, second, third)]
                )
        explorer.Next()

    if not triangles:
        raise ValueError(f"STEP has no faces: {path}")
    return {
        "bounds": bounds(points) if fast_preview else box(shape),
        "solids": solids,
        "valid": True if fast_preview else BRepCheck_Analyzer(shape).IsValid(),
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
        )


def obj_geometry_from_bytes(obj_bytes: bytes) -> dict:
    """Parse lightweight EasyEDA OBJ mesh (in mm) with optional Kd material colors."""
    vertices: list[list[float]] = []
    triangles: list[list[int]] = []
    materials: list[list[float]] = []
    material_index: dict[str, int] = {}
    triangle_materials: list[int] = []

    current_mtl_def: str | None = None
    active_mat_idx = -1

    text = obj_bytes.decode("utf-8", errors="replace")
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("v "):
            parts = line.split()
            if len(parts) < 4:
                continue
            coords = [float(parts[1]), float(parts[2]), float(parts[3])]
            if not all(math.isfinite(v) for v in coords):
                raise ValueError("OBJ contains non-finite vertex coordinates")
            vertices.append(coords)
        elif line.startswith("newmtl "):
            current_mtl_def = line.split(None, 1)[1].strip()
        elif line.startswith("Kd ") and current_mtl_def is not None:
            parts = line.split()
            if len(parts) >= 4:
                rgb = [
                    max(0.0, min(1.0, float(parts[1]))),
                    max(0.0, min(1.0, float(parts[2]))),
                    max(0.0, min(1.0, float(parts[3]))),
                ]
                if all(math.isfinite(c) for c in rgb):
                    if current_mtl_def in material_index:
                        materials[material_index[current_mtl_def]] = [round(c, 4) for c in rgb]
                    else:
                        material_index[current_mtl_def] = len(materials)
                        materials.append([round(c, 4) for c in rgb])
        elif line.startswith("usemtl "):
            name = line.split(None, 1)[1].strip()
            active_mat_idx = material_index.get(name, -1)
        elif line.startswith("f "):
            tokens = line.split()[1:]
            if len(tokens) < 3:
                continue
            n_verts = len(vertices)
            indices: list[int] = []
            for tok in tokens:
                raw_idx = int(tok.split("/", 1)[0])
                idx = raw_idx - 1 if raw_idx > 0 else n_verts + raw_idx
                if not 0 <= idx < n_verts:
                    raise ValueError(f"OBJ face vertex index out of range: {raw_idx}")
                indices.append(idx)
            v0 = indices[0]
            for k in range(1, len(indices) - 1):
                triangles.append([v0, indices[k], indices[k + 1]])
                triangle_materials.append(active_mat_idx)

    if not vertices or not triangles:
        raise ValueError("OBJ contains no renderable triangles")

    return {
        "bounds": bounds(vertices),
        "vertices": vertices,
        "triangles": triangles,
        "materials": materials,
        "triangle_materials": triangle_materials if materials else [],
    }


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
    rotation = matrix(placement["rotation"])
    translation = placement["translation"]
    return [
        [
            sum(row[index] * point[index] for index in range(3)) + offset
            for row, offset in zip(rotation, translation)
        ]
        for point in mesh["vertices"]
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
