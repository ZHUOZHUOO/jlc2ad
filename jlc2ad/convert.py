"""Convert source symbols, footprints and STEP bodies to in-memory Altium libraries."""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Mapping
from pathlib import Path

import altium_monkey as a

from .geometry import (
    COORD_MM,
    MILS_MM,
    bounds,
    placed_mesh,
    placement_from_display_anchor,
    step_geometry_from_bytes,
)
from .identity import component_value, footprint_identity, symbol_identity
from .models import ConvertedPart, FetchedModel, FetchedPart, StyleProfile
from .schematic import SymbolImporter, linear_path, numbers, pairs, source_color, svg_segments, xy
from .style import apply_symbol_style


_SVG_TOKEN_RE = re.compile(r"[A-Za-z]|[-+]?(?:\d*\.\d+|\d+\.?)(?:[eE][-+]?\d+)?")


def circular_arc(path, origin):
    """SVG endpoint arc -> native counterclockwise circle arc, no tessellation."""
    if _SVG_TOKEN_RE.sub("", path).strip(" ,\t\n\r"):
        raise ValueError("Only single absolute circular SVG arcs are supported")
    tokens = _SVG_TOKEN_RE.findall(path)
    cmds = [token for token in tokens if token.isalpha()]
    if (
        cmds != ["M", "A"]
        or tokens[0] != "M"
        or tokens[-1].isalpha()
        or tokens.index("A") <= 1
    ):
        raise ValueError("Only single absolute circular SVG arcs are supported")
    n = [float(token) for token in tokens if not token.isalpha()]
    if len(n) != 9 or tokens.index("A") != 3:
        raise ValueError("Malformed SVG arc")
    x1, y1, rx, ry, tilt, large, sweep, x2, y2 = n
    if abs(rx - ry) > 1e-4 or rx <= 0 or large not in (0, 1) or sweep not in (0, 1):
        raise ValueError("Elliptical/invalid arc requires manual conversion")
    dx, dy = (x1 - x2) / 2, (y1 - y2) / 2
    d2 = dx * dx + dy * dy
    if d2 == 0:
        raise ValueError("Zero-chord arc")
    radius = max(rx, math.sqrt(d2))
    k = math.sqrt(max(0, (radius * radius - d2) / d2)) * (-1 if large == sweep else 1)
    cx, cy = (x1 + x2) / 2 + k * dy, (y1 + y2) / 2 - k * dx
    center = xy((cx, cy), origin)
    start = math.degrees(math.atan2(cy - y1, x1 - cx)) % 360
    end = math.degrees(math.atan2(cy - y2, x2 - cx)) % 360
    if sweep:
        start, end = end, start
    return center, radius * 10, start, end


def filled_arc_disks(path, origin):
    """Exactly preserve the union enclosed by two matching major circle arcs."""
    if _SVG_TOKEN_RE.sub("", path).strip(" ,\t\n\r"):
        raise ValueError("Unsupported curved solid; expected a closed two-arc marker")
    tokens = _SVG_TOKEN_RE.findall(path)
    cmds = [token for token in tokens if token.isalpha()]
    cmd_indices = [idx for idx, token in enumerate(tokens) if token.isalpha()]
    if (
        cmds not in (["M", "A", "Z"], ["M", "A", "z"], ["M", "A", "A", "Z"], ["M", "A", "A", "z"])
        or cmd_indices[0] != 0
        or cmd_indices[-1] != len(tokens) - 1
        or any(b - a <= 1 for a, b in zip(cmd_indices, cmd_indices[1:]))
    ):
        raise ValueError("Unsupported curved solid; expected a closed two-arc marker")
    n = [float(token) for token in tokens if not token.isalpha()]
    if len(n) != 16 or cmd_indices[1] != 3 or (len(cmd_indices) == 4 and cmd_indices[2] != 11):
        raise ValueError("Malformed two-arc marker")
    start, first, second = n[:2], n[2:9], n[9:16]
    if (
        first[0] <= 0
        or first[:3] != second[:3]
        or first[0] != first[1]
        or first[2] != 0
        or first[3] != 1
        or second[3] != 1
        or first[4] not in (0, 1)
        or first[4] != second[4]
        or second[5:] != start
        or first[5:] == start
    ):
        raise ValueError("Curved solid is not a matching pair of major circular arcs")
    disks = []
    for point, arc in ((start, first), (first[5:], second)):
        segment = "M " + " ".join(map(str, point)) + " A " + " ".join(map(str, arc))
        center, radius, begin, end = circular_arc(segment, origin)
        if (end - begin) % 360 < 180 - 1e-8:
            raise ValueError("Minor arcs cannot be represented as a union of disks")
        disks.append((center, radius))
    return disks


def _svg_arc_center_parameterization(
    p0: tuple[float, float],
    p1: tuple[float, float],
    rx: float,
    ry: float,
    tilt_deg: float,
    large: float,
    sweep: float,
) -> tuple[float, float, float, float, float, float, float]:
    """W3C SVG F.6.5/F.6.6 endpoint-to-center arc parameterization (y-down coords).

    Returns (cx, cy, rx, ry, phi_rad, theta1_rad, dtheta_rad).
    """
    if large not in (0, 1) or sweep not in (0, 1):
        raise ValueError("Invalid SVG arc flags")
    if not all(
        math.isfinite(v) for v in (*p0, *p1, rx, ry, tilt_deg, large, sweep)
    ) or rx <= 0 or ry <= 0:
        raise ValueError("Invalid SVG arc radii or coordinates")
    phi = math.radians(tilt_deg)
    cos_p, sin_p = math.cos(phi), math.sin(phi)
    dx2, dy2 = (p0[0] - p1[0]) / 2.0, (p0[1] - p1[1]) / 2.0
    x1p = cos_p * dx2 + sin_p * dy2
    y1p = -sin_p * dx2 + cos_p * dy2

    lam = (x1p * x1p) / (rx * rx) + (y1p * y1p) / (ry * ry)
    if lam > 1.0:
        scale = math.sqrt(lam)
        rx *= scale
        ry *= scale

    rx2, ry2 = rx * rx, ry * ry
    x1p2, y1p2 = x1p * x1p, y1p * y1p
    den = rx2 * y1p2 + ry2 * x1p2
    num = max(0.0, rx2 * ry2 - den)
    coef = math.sqrt(num / den) if den > 0 else 0.0
    if large == sweep:
        coef = -coef
    cxp = coef * (rx * y1p / ry)
    cyp = coef * (-ry * x1p / rx)

    cx = cos_p * cxp - sin_p * cyp + (p0[0] + p1[0]) / 2.0
    cy = sin_p * cxp + cos_p * cyp + (p0[1] + p1[1]) / 2.0

    ux1, uy1 = (x1p - cxp) / rx, (y1p - cyp) / ry
    ux2, uy2 = (-x1p - cxp) / rx, (-y1p - cyp) / ry
    theta1 = math.atan2(uy1, ux1)
    dtheta = math.atan2(ux1 * uy2 - uy1 * ux2, ux1 * ux2 + uy1 * uy2)
    if sweep == 0 and dtheta > 0:
        dtheta -= 2.0 * math.pi
    elif sweep == 1 and dtheta < 0:
        dtheta += 2.0 * math.pi
    return cx, cy, rx, ry, phi, theta1, dtheta


def document_rounded_tracks(path, origin):
    """Recognize exact axis-aligned capsules, L-strokes, and U-strokes.

    A native PCB track is a rectangle plus its circular end caps. Overlapping
    tracks at 90-degree joints produce square inner corners and quarter-circle
    outer corners. Supports W3C SVG implicit repeated commands (e.g. consecutive
    A or L tuples without repeating the letter), arbitrary start vertices,
    all 4 cardinal orientations, and 180-degree end-caps split as two 90-degree
    arcs or written as a single 180-degree arc.

    Every source segment/arc is mathematically verified; this is not SVG curve
    flattening. Unsupported paths (including concave arcs and elliptical caps)
    raise ValueError.
    """
    number = r"[-+]?(?:\d*\.\d+|\d+\.?)(?:[eE][-+]?\d+)?"
    token_pattern = r"[MLAZ]|" + number
    if re.sub(token_pattern, "", path).strip(" \t\r\n,"):
        raise ValueError(
            "Document curved solid requires explicit absolute M/L/A/Z commands"
        )
    tokens = re.findall(token_pattern, path)
    counts = {"M": 2, "L": 2, "A": 7, "Z": 0}
    segments: list[tuple[str, tuple[float, ...]]] = []
    active_cmd: str | None = None
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok in counts:
            cmd = tok
            i += 1
        elif active_cmd in ("L", "A"):
            cmd = active_cmd
        else:
            raise ValueError("Document curved solid requires explicit commands")
        count = counts[cmd]
        if cmd == "Z":
            segments.append(("Z", ()))
            active_cmd = None
            continue
        if i + count > len(tokens) or any(t in counts for t in tokens[i : i + count]):
            raise ValueError("Truncated/malformed Document curved solid")
        try:
            values = tuple(float(v) for v in tokens[i : i + count])
        except ValueError as exc:
            raise ValueError("Malformed Document curved solid") from exc
        if not all(math.isfinite(v) for v in values):
            raise ValueError("Truncated/nonfinite Document curved solid")
        segments.append((cmd, values))
        i += count
        active_cmd = "L" if cmd == "M" else cmd

    if (
        len(segments) < 3
        or segments[0][0] != "M"
        or segments[-1][0] != "Z"
        or any(cmd in ("M", "Z") for cmd, _ in segments[1:-1])
    ):
        raise ValueError(
            "Document curved solid must be a single closed M...Z subpath"
        )

    # EasyEDA serializes SVG path coordinates rounded to 4 decimal places
    # (0.0001 EasyEDA units = 0.001 mil = 25.4 nm). Allow 5e-4 (~0.13 um)
    # on geometric endpoint/radius comparisons while keeping arc flags exact.
    coord_tol = 5e-4

    def close_pt(p, q, tol=coord_tol):
        return abs(p[0] - q[0]) <= tol and abs(p[1] - q[1]) <= tol

    def track(start, end, radius):
        return (xy(start, origin), xy(end, origin), radius * 20)

    start = segments[0][1]
    pos = start
    raw_edges: list[dict] = []
    common_radius: float | None = None
    for cmd, values in segments[1:-1]:
        if cmd == "L":
            nxt = values
            if not close_pt(pos, nxt):
                raw_edges.append({"kind": "L", "p0": pos, "p1": nxt})
            pos = nxt
        elif cmd == "A":
            rx, ry, tilt, large, sweep, ex, ey = values
            nxt = (ex, ey)
            if (
                rx <= 0
                or ry <= 0
                or abs(rx - ry) > coord_tol
                or tilt != 0
                or large != 0
                or sweep not in (0, 1)
                or close_pt(pos, nxt)
            ):
                raise ValueError("Unsupported arc in Document curved solid")
            if common_radius is None:
                common_radius = rx
            elif abs(rx - common_radius) > coord_tol or abs(ry - common_radius) > coord_tol:
                raise ValueError("Document curved solid requires a constant arc radius")
            cx, cy, _, _, _, _, dtheta = _svg_arc_center_parameterization(
                pos, nxt, common_radius, common_radius, 0.0, 0, int(sweep)
            )
            raw_edges.append(
                {
                    "kind": "A",
                    "p0": pos,
                    "p1": nxt,
                    "r": common_radius,
                    "center": (cx, cy),
                    "sweep": int(sweep),
                    "span_deg": abs(math.degrees(dtheta)),
                    "merged": False,
                }
            )
            pos = nxt
    if not close_pt(pos, start):
        raw_edges.append({"kind": "L", "p0": pos, "p1": start})

    if common_radius is None or len(raw_edges) < 4:
        raise ValueError("Unsupported curved Document solid")

    # Merge consecutive collinear line segments and consecutive tangent circular arcs
    # (including wrap-around from the last edge into the first edge).
    def can_merge(prev: dict, cur: dict) -> dict | None:
        if prev["kind"] == "A" and cur["kind"] == "A":
            if (
                prev["sweep"] == cur["sweep"]
                and close_pt(prev["center"], cur["center"], coord_tol * 2)
                and prev["span_deg"] + cur["span_deg"] <= 180.5
            ):
                return {
                    "kind": "A",
                    "p0": prev["p0"],
                    "p1": cur["p1"],
                    "r": prev["r"],
                    "center": (
                        (prev["center"][0] + cur["center"][0]) / 2.0,
                        (prev["center"][1] + cur["center"][1]) / 2.0,
                    ),
                    "sweep": prev["sweep"],
                    "span_deg": prev["span_deg"] + cur["span_deg"],
                    "merged": True,
                }
        elif prev["kind"] == "L" and cur["kind"] == "L":
            dx1, dy1 = prev["p1"][0] - prev["p0"][0], prev["p1"][1] - prev["p0"][1]
            dx2, dy2 = cur["p1"][0] - cur["p0"][0], cur["p1"][1] - cur["p0"][1]
            l1, l2 = math.hypot(dx1, dy1), math.hypot(dx2, dy2)
            if l1 > 0 and l2 > 0:
                dot = (dx1 * dx2 + dy1 * dy2) / (l1 * l2)
                cross = abs(dx1 * dy2 - dy1 * dx2) / (l1 * l2)
                if dot > 0.999999 and cross < 1e-4:
                    return {"kind": "L", "p0": prev["p0"], "p1": cur["p1"]}
        return None

    edges: list[dict] = []
    for edge in raw_edges:
        if edges:
            merged = can_merge(edges[-1], edge)
            if merged is not None:
                edges[-1] = merged
                continue
        edges.append(edge)
    while len(edges) > 1:
        merged = can_merge(edges[-1], edges[0])
        if merged is None:
            break
        edges[0] = merged
        edges.pop()

    r = common_radius

    def axis_unit(dx: float, dy: float) -> tuple[float, float]:
        if math.hypot(dx, dy) <= coord_tol:
            raise ValueError("Degenerate segment in Document curved solid")
        if abs(dx) <= coord_tol:
            return (0.0, 1.0 if dy > 0 else -1.0)
        if abs(dy) <= coord_tol:
            return (1.0 if dx > 0 else -1.0, 0.0)
        raise ValueError("Document curved solid must be axis-aligned")

    def add_v(p, u, scale=1.0):
        return (p[0] + u[0] * scale, p[1] + u[1] * scale)

    def exp_l(p0, p1):
        return {"kind": "L", "p0": p0, "p1": p1}

    def exp_a(p0, p1, center, span_deg, sweep):
        return {
            "kind": "A",
            "p0": p0,
            "p1": p1,
            "center": center,
            "span_deg": span_deg,
            "sweep": sweep,
        }

    def verify_edges(actual: list[dict], expected: list[dict], err_msg: str) -> None:
        if len(actual) != len(expected):
            raise ValueError(err_msg)
        for act, exp in zip(actual, expected):
            if act["kind"] != exp["kind"]:
                raise ValueError(err_msg)
            if not close_pt(act["p0"], exp["p0"]) or not close_pt(act["p1"], exp["p1"]):
                raise ValueError(err_msg)
            if exp["kind"] == "A":
                if act["sweep"] != exp["sweep"]:
                    raise ValueError(err_msg)
                if exp["span_deg"] == 180.0 and not act.get("merged"):
                    # Near 180 deg, SVG endpoint-to-center math has a sqrt(2*r*eps)
                    # center sensitivity to 4-decimal rounding. Since p0, p1, r,
                    # large=0 and sweep are already verified, check midpoint & span.
                    mid = (
                        (act["p0"][0] + act["p1"][0]) / 2.0,
                        (act["p0"][1] + act["p1"][1]) / 2.0,
                    )
                    if not close_pt(mid, exp["center"], coord_tol * 2) or act["span_deg"] < 170.0:
                        raise ValueError(err_msg)
                elif (
                    not close_pt(act["center"], exp["center"], coord_tol * 3)
                    or abs(act["span_deg"] - exp["span_deg"]) > 1.5
                ):
                    raise ValueError(err_msg)

    def rotate_cycle(items: list[dict], shift: int) -> list[dict]:
        return items[shift:] + items[:shift]

    kinds = [e["kind"] for e in edges]

    # 1) Axis-aligned round-ended capsule: 4 edges [L, A180, L, A180]
    if len(edges) == 4:
        shift = next((idx for idx, k in enumerate(kinds) if k == "L"), None)
        if shift is None:
            raise ValueError("Document solid is not an exact round-ended capsule")
        cyc = rotate_cycle(edges, shift)
        if [e["kind"] for e in cyc] != ["L", "A", "L", "A"]:
            raise ValueError("Document solid is not an exact round-ended capsule")
        a_pt, b_pt = cyc[0]["p0"], cyc[0]["p1"]
        c_pt, d_pt = cyc[1]["p1"], cyc[2]["p1"]
        u_side = axis_unit(b_pt[0] - a_pt[0], b_pt[1] - a_pt[1])
        u_cap = axis_unit(c_pt[0] - b_pt[0], c_pt[1] - b_pt[1])
        if u_side[0] * u_cap[0] + u_side[1] * u_cap[1] != 0:
            raise ValueError("Document solid is not an exact round-ended capsule")
        p0 = ((a_pt[0] + d_pt[0]) / 2.0, (a_pt[1] + d_pt[1]) / 2.0)
        p1 = ((b_pt[0] + c_pt[0]) / 2.0, (b_pt[1] + c_pt[1]) / 2.0)
        if math.dist(p0, p1) <= coord_tol:
            raise ValueError("Document solid is not an exact round-ended capsule")
        exp_sweep = 1 if (-u_cap[0] * u_side[1] + u_cap[1] * u_side[0]) > 0 else 0
        expected = [
            exp_l(add_v(p0, u_cap, -r), add_v(p1, u_cap, -r)),
            exp_a(add_v(p1, u_cap, -r), add_v(p1, u_cap, r), p1, 180.0, exp_sweep),
            exp_l(add_v(p1, u_cap, r), add_v(p0, u_cap, r)),
            exp_a(add_v(p0, u_cap, r), add_v(p0, u_cap, -r), p0, 180.0, exp_sweep),
        ]
        verify_edges(cyc, expected, "Document solid is not an exact round-ended capsule")
        return [track(p0, p1, r)]

    # 2) Axis-aligned constant-width rounded L-stroke: 7 edges [L, L, A180, L, A90, L, A180]
    if len(edges) == 7:
        n = len(edges)
        shift = next(
            (idx for idx in range(n) if kinds[idx] == "L" and kinds[(idx + 1) % n] == "L"),
            None,
        )
        if shift is None:
            raise ValueError(
                "Document solid is not an exact constant-width rounded L stroke"
            )
        cyc = rotate_cycle(edges, shift)
        if [e["kind"] for e in cyc] != ["L", "L", "A", "L", "A", "L", "A"]:
            raise ValueError(
                "Document solid is not an exact constant-width rounded L stroke"
            )
        c1 = cyc[0]["p1"]
        u_leg1 = axis_unit(cyc[0]["p0"][0] - c1[0], cyc[0]["p0"][1] - c1[1])
        u_leg2 = axis_unit(cyc[1]["p1"][0] - c1[0], cyc[1]["p1"][1] - c1[1])
        if u_leg1[0] * u_leg2[0] + u_leg1[1] * u_leg2[1] != 0:
            raise ValueError(
                "Document solid is not an exact constant-width rounded L stroke"
            )
        p1 = add_v(add_v(c1, u_leg1, -r), u_leg2, -r)
        p0 = add_v(cyc[0]["p0"], u_leg2, -r)
        p2 = add_v(cyc[1]["p1"], u_leg1, -r)
        leg1_len = (p0[0] - p1[0]) * u_leg1[0] + (p0[1] - p1[1]) * u_leg1[1]
        leg2_len = (p2[0] - p1[0]) * u_leg2[0] + (p2[1] - p1[1]) * u_leg2[1]
        if leg1_len <= r + coord_tol or leg2_len <= r + coord_tol:
            raise ValueError(
                "Document solid is not an exact constant-width rounded L stroke"
            )
        exp_sweep = 1 if (u_leg1[0] * u_leg2[1] - u_leg1[1] * u_leg2[0]) > 0 else 0
        expected = [
            exp_l(add_v(p0, u_leg2, r), c1),
            exp_l(c1, add_v(p2, u_leg1, r)),
            exp_a(add_v(p2, u_leg1, r), add_v(p2, u_leg1, -r), p2, 180.0, exp_sweep),
            exp_l(add_v(p2, u_leg1, -r), add_v(p1, u_leg1, -r)),
            exp_a(add_v(p1, u_leg1, -r), add_v(p1, u_leg2, -r), p1, 90.0, exp_sweep),
            exp_l(add_v(p1, u_leg2, -r), add_v(p0, u_leg2, -r)),
            exp_a(add_v(p0, u_leg2, -r), add_v(p0, u_leg2, r), p0, 180.0, exp_sweep),
        ]
        verify_edges(
            cyc,
            expected,
            "Document solid is not an exact constant-width rounded L stroke",
        )
        return [track(p0, p1, r), track(p1, p2, r)]

    # 3) Axis-aligned constant-width rounded U-stroke: 10 edges [L, L, L, A180, L, A90, L, A90, L, A180]
    if len(edges) == 10:
        n = len(edges)
        shift = next(
            (
                idx
                for idx in range(n)
                if kinds[idx] == "L"
                and kinds[(idx + 1) % n] == "L"
                and kinds[(idx + 2) % n] == "L"
            ),
            None,
        )
        if shift is None:
            raise ValueError(
                "Document solid is not an exact constant-width rounded U stroke"
            )
        cyc = rotate_cycle(edges, shift)
        if [e["kind"] for e in cyc] != ["L", "L", "L", "A", "L", "A", "L", "A", "L", "A"]:
            raise ValueError(
                "Document solid is not an exact constant-width rounded U stroke"
            )
        c1, c2 = cyc[0]["p1"], cyc[1]["p1"]
        u_base = axis_unit(c2[0] - c1[0], c2[1] - c1[1])
        u_leg = axis_unit(cyc[0]["p0"][0] - c1[0], cyc[0]["p0"][1] - c1[1])
        if u_base[0] * u_leg[0] + u_base[1] * u_leg[1] != 0:
            raise ValueError(
                "Document solid is not an exact constant-width rounded U stroke"
            )
        p1 = add_v(add_v(c1, u_base, -r), u_leg, -r)
        p2 = add_v(add_v(c2, u_base, r), u_leg, -r)
        p0 = add_v(cyc[0]["p0"], u_base, -r)
        p3 = add_v(cyc[2]["p1"], u_base, r)
        base_len = (p2[0] - p1[0]) * u_base[0] + (p2[1] - p1[1]) * u_base[1]
        leg1_len = (p0[0] - p1[0]) * u_leg[0] + (p0[1] - p1[1]) * u_leg[1]
        leg2_len = (p3[0] - p2[0]) * u_leg[0] + (p3[1] - p2[1]) * u_leg[1]
        if (
            base_len <= 2 * r + coord_tol
            or leg1_len <= r + coord_tol
            or leg2_len <= r + coord_tol
        ):
            raise ValueError(
                "Document solid is not an exact constant-width rounded U stroke"
            )
        exp_sweep = 1 if (-u_base[0] * u_leg[1] + u_base[1] * u_leg[0]) > 0 else 0
        expected = [
            exp_l(add_v(p0, u_base, r), c1),
            exp_l(c1, c2),
            exp_l(c2, add_v(p3, u_base, -r)),
            exp_a(add_v(p3, u_base, -r), add_v(p3, u_base, r), p3, 180.0, exp_sweep),
            exp_l(add_v(p3, u_base, r), add_v(p2, u_base, r)),
            exp_a(add_v(p2, u_base, r), add_v(p2, u_leg, -r), p2, 90.0, exp_sweep),
            exp_l(add_v(p2, u_leg, -r), add_v(p1, u_leg, -r)),
            exp_a(add_v(p1, u_leg, -r), add_v(p1, u_base, -r), p1, 90.0, exp_sweep),
            exp_l(add_v(p1, u_base, -r), add_v(p0, u_base, -r)),
            exp_a(add_v(p0, u_base, -r), add_v(p0, u_base, r), p0, 180.0, exp_sweep),
        ]
        verify_edges(
            cyc,
            expected,
            "Document solid is not an exact constant-width rounded U stroke",
        )
        return [track(p0, p1, r), track(p1, p2, r), track(p2, p3, r)]

    raise ValueError(
        "Unsupported curved Document solid; only exact capsules/L/U strokes are supported"
    )


def _sample_cubic_bezier(
    p0: tuple[float, float],
    c1: tuple[float, float],
    c2: tuple[float, float],
    p3: tuple[float, float],
    eps_src: float,
    out: list[tuple[float, float]],
    depth: int = 0,
) -> None:
    """Recursively flatten a cubic Bezier within guaranteed chord error <= eps_src."""
    # Exact upper bound: max_{t in [0,1]} |B(t) - L(t)| <= 0.75 * max(d1, d2)
    l1x = (2.0 * p0[0] + p3[0]) / 3.0
    l1y = (2.0 * p0[1] + p3[1]) / 3.0
    l2x = (p0[0] + 2.0 * p3[0]) / 3.0
    l2y = (p0[1] + 2.0 * p3[1]) / 3.0
    d1 = math.hypot(c1[0] - l1x, c1[1] - l1y)
    d2 = math.hypot(c2[0] - l2x, c2[1] - l2y)
    if depth >= 12 or 0.75 * max(d1, d2) <= eps_src:
        out.append(p3)
        return
    m01 = ((p0[0] + c1[0]) / 2.0, (p0[1] + c1[1]) / 2.0)
    m12 = ((c1[0] + c2[0]) / 2.0, (c1[1] + c2[1]) / 2.0)
    m23 = ((c2[0] + p3[0]) / 2.0, (c2[1] + p3[1]) / 2.0)
    m012 = ((m01[0] + m12[0]) / 2.0, (m01[1] + m12[1]) / 2.0)
    m123 = ((m12[0] + m23[0]) / 2.0, (m12[1] + m23[1]) / 2.0)
    mid = ((m012[0] + m123[0]) / 2.0, (m012[1] + m123[1]) / 2.0)
    _sample_cubic_bezier(p0, m01, m012, mid, eps_src, out, depth + 1)
    _sample_cubic_bezier(mid, m123, m23, p3, eps_src, out, depth + 1)


def _sample_svg_arc(
    p0: tuple[float, float],
    rx: float,
    ry: float,
    tilt_deg: float,
    large: float,
    sweep: float,
    p1: tuple[float, float],
    eps_src: float,
    out: list[tuple[float, float]],
) -> bool:
    """Sample an SVG elliptical arc within guaranteed chord error <= eps_src."""
    if large not in (0, 1) or sweep not in (0, 1):
        raise ValueError("Invalid SVG arc flags")
    if rx < 0 or ry < 0 or not all(math.isfinite(v) for v in (*p0, *p1, rx, ry, tilt_deg)):
        raise ValueError("Invalid SVG arc parameters")
    if math.hypot(p1[0] - p0[0], p1[1] - p0[1]) <= 1e-9:
        return False
    if rx == 0 or ry == 0:
        out.append(p1)
        return False
    cx, cy, rx_s, ry_s, phi, theta1, dtheta = _svg_arc_center_parameterization(
        p0, p1, rx, ry, tilt_deg, large, sweep
    )
    major = max(rx_s, ry_s)
    if major > 0 and eps_src < 2.0 * major:
        sagitta_step = 2.0 * math.acos(max(-1.0, 1.0 - eps_src / major))
    else:
        sagitta_step = math.pi
    max_step = min(sagitta_step, math.radians(22.5))
    steps = max(2, min(1024, math.ceil(abs(dtheta) / max(max_step, 1e-6))))
    cos_p, sin_p = math.cos(phi), math.sin(phi)
    for k in range(1, steps):
        theta = theta1 + dtheta * (k / steps)
        ex = rx_s * math.cos(theta)
        ey = ry_s * math.sin(theta)
        out.append((cos_p * ex - sin_p * ey + cx, sin_p * ex + cos_p * ey + cy))
    out.append(p1)
    return True


def _polygon_area(ring: list[tuple[float, float]]) -> float:
    area = 0.0
    for (x1, y1), (x2, y2) in zip(ring, ring[1:] + ring[:1]):
        area += x1 * y2 - x2 * y1
    return area * 0.5


def _point_in_ring(point: tuple[float, float], ring: list[tuple[float, float]]) -> bool:
    px, py = point
    inside = False
    for (x1, y1), (x2, y2) in zip(ring, ring[1:] + ring[:1]):
        if (y1 > py) != (y2 > py):
            x_hit = x1 + (py - y1) * (x2 - x1) / (y2 - y1)
            if px < x_hit:
                inside = not inside
    return inside


def _point_on_ring_boundary(
    point: tuple[float, float], ring: list[tuple[float, float]], tol: float = 1e-4
) -> bool:
    px, py = point
    for (x1, y1), (x2, y2) in zip(ring, ring[1:] + ring[:1]):
        dx, dy = x2 - x1, y2 - y1
        seg2 = dx * dx + dy * dy
        if seg2 == 0:
            if math.hypot(px - x1, py - y1) <= tol:
                return True
            continue
        t = max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / seg2))
        if math.hypot(px - (x1 + t * dx), py - (y1 + t * dy)) <= tol:
            return True
    return False


def _ring_inside_ring(
    inner: list[tuple[float, float]], outer: list[tuple[float, float]]
) -> bool:
    for (x1, y1), (x2, y2) in zip(inner, inner[1:] + inner[:1]):
        mid = ((x1 + x2) / 2.0, (y1 + y2) / 2.0)
        if not _point_on_ring_boundary(mid, outer):
            return _point_in_ring(mid, outer)
    for pt in inner:
        if not _point_on_ring_boundary(pt, outer):
            return _point_in_ring(pt, outer)
    return False


def approximate_svg_solid_regions(
    path: str,
    origin: tuple[float, float],
    *,
    max_chord_error_mm: float = 0.01,
) -> tuple[list[tuple[list[tuple[float, float]], list[list[tuple[float, float]]]]], bool]:
    """Flatten a closed (possibly multi-subpath/curved) non-copper SVG solid region.

    Returns (regions, approximated) where each region is (outer_mils, holes_mils),
    and `approximated` is True iff at least one curve segment was tessellated.
    """
    if max_chord_error_mm <= 0 or not math.isfinite(max_chord_error_mm):
        raise ValueError("max_chord_error_mm must be positive and finite")
    # 1 EasyEDA unit = 10 mil = 0.254 mm
    eps_src = max_chord_error_mm / 0.254
    segments = svg_segments(path)
    if not segments:
        raise ValueError("Empty SVG solid region path")

    raw_subpaths: list[list[tuple[float, float]]] = []
    current: list[tuple[float, float]] | None = None
    closed = True
    approximated = False

    for seg in segments:
        kind = seg[0]
        if kind == "M":
            if current is not None:
                if not closed:
                    if math.hypot(current[-1][0] - current[0][0], current[-1][1] - current[0][1]) > 1e-4:
                        raise ValueError("Unclosed SVG solid region subpath")
                raw_subpaths.append(current)
            current = [seg[1]]
            closed = False
        elif kind == "L":
            if current is None:
                raise ValueError("SVG segment before M")
            current.append(seg[2])
        elif kind == "C":
            if current is None:
                raise ValueError("SVG curve before M")
            _, p0, c1, c2, p3 = seg
            _sample_cubic_bezier(p0, c1, c2, p3, eps_src, current)
            approximated = True
        elif kind == "A":
            if current is None:
                raise ValueError("SVG arc before M")
            _, p0, rx, ry, tilt, large, sweep, p1 = seg
            if _sample_svg_arc(p0, rx, ry, tilt, large, sweep, p1, eps_src, current):
                approximated = True
        elif kind == "Z":
            if current is None:
                raise ValueError("Close without subpath")
            closed = True
            raw_subpaths.append(current)
            current = None
        else:
            raise ValueError(f"Unsupported SVG segment kind {kind}")

    if current is not None:
        if not closed and math.hypot(current[-1][0] - current[0][0], current[-1][1] - current[0][1]) > 1e-4:
            raise ValueError("Unclosed SVG solid region subpath")
        raw_subpaths.append(current)

    rings: list[tuple[list[tuple[float, float]], float]] = []
    for sub in raw_subpaths:
        pts_mils: list[tuple[float, float]] = []
        for pt in sub:
            m = xy(pt, origin)
            if not pts_mils or math.hypot(m[0] - pts_mils[-1][0], m[1] - pts_mils[-1][1]) > 1e-4:
                pts_mils.append(m)
        if len(pts_mils) > 1 and math.hypot(pts_mils[0][0] - pts_mils[-1][0], pts_mils[0][1] - pts_mils[-1][1]) <= 1e-4:
            pts_mils.pop()
        if len(pts_mils) < 3:
            continue
        area = abs(_polygon_area(pts_mils))
        if area < 1e-6:
            continue
        rings.append((pts_mils, area))

    if not rings:
        raise ValueError("Degenerate SVG solid region")
    if len(rings) == 1:
        return [(rings[0][0], [])], approximated

    # Nest multiple subpaths via even-odd containment (larger area can contain smaller).
    order = sorted(range(len(rings)), key=lambda idx: rings[idx][1], reverse=True)
    ordered = [rings[idx][0] for idx in order]
    parents: list[int | None] = [None] * len(ordered)
    depths: list[int] = [0] * len(ordered)

    for i in range(len(ordered)):
        containers = [j for j in range(i) if _ring_inside_ring(ordered[i], ordered[j])]
        depths[i] = len(containers)
        if containers:
            # Ordered descending by area, so the last container is the smallest enclosing ring.
            parents[i] = containers[-1]

    outer_holes: dict[int, list[list[tuple[float, float]]]] = {}
    for i in range(len(ordered)):
        if depths[i] % 2 == 0:
            outer_holes[i] = []
    for i in range(len(ordered)):
        if depths[i] % 2 == 1:
            parent = parents[i]
            if parent is not None and parent in outer_holes:
                outer_holes[parent].append(ordered[i])
            else:
                outer_holes[i] = []

    result = [(ordered[idx], holes) for idx, holes in outer_holes.items()]
    return result, approximated


_LAYERS = {
    1: a.PcbLayer.TOP,
    2: a.PcbLayer.BOTTOM,
    3: a.PcbLayer.TOP_OVERLAY,
    4: a.PcbLayer.BOTTOM_OVERLAY,
    5: a.PcbLayer.TOP_PASTE,
    6: a.PcbLayer.BOTTOM_PASTE,
    7: a.PcbLayer.TOP_SOLDER,
    8: a.PcbLayer.BOTTOM_SOLDER,
    10: a.PcbLayer.KEEPOUT,
    11: a.PcbLayer.MULTI_LAYER,
    12: a.PcbLayer.MECHANICAL_1,
    13: a.PcbLayer.MECHANICAL_15,
    99: a.PcbLayer.MECHANICAL_1,
    100: a.PcbLayer.MECHANICAL_14,
    101: a.PcbLayer.MECHANICAL_15,
}

# All non-copper mapped layers (silkscreen, paste, solder, keepout, document/mechanical).
# Copper layers (1=TOP, 2=BOTTOM, 11=MULTI_LAYER) stay strictly exact-linear only.
_NON_COPPER_REGION_LAYERS = frozenset({3, 4, 5, 6, 7, 8, 10, 12, 13, 100, 101})

_PAD_SHAPES = {
    "RECT": a.PadShape.RECTANGLE,
    "ELLIPSE": a.PadShape.CIRCLE,
    "OVAL": a.PadShape.ROUNDED_RECTANGLE,
}


def _mapped_layer(source_layer: str) -> a.PcbLayer:
    try:
        layer = _LAYERS[int(source_layer)]
    except KeyError:
        raise ValueError(f"Unsupported PCB layer {source_layer}") from None
    if layer == a.PcbLayer.MECHANICAL_13:
        raise ValueError("Mechanical 13 is disabled for generated footprints")
    return layer


def _origin(data: Mapping) -> tuple[float, float]:
    head = data["head"]
    return float(head["x"]), float(head["y"])


class _FootprintImporter:
    def __init__(
        self, footprint: a.AltiumPcbFootprint, origin: tuple[float, float]
    ) -> None:
        self.footprint = footprint
        self.origin = origin
        self.pad_numbers: list[str] = []
        self.warnings: list[str] = []
        self.blockers: list[str] = []

    def _pad(self, fields: list[str]) -> None:
        shape = fields[1]
        position = xy((fields[2], fields[3]), self.origin)
        width, height = float(fields[4]) * 10, float(fields[5]) * 10
        hole = float(fields[9] or 0) * 20
        rotation = -float(fields[11] or 0)
        if shape == "RECT" and rotation % 90 != 0 and fields[10].strip():
            # Self-verify oblique pad angle against EasyEDA's precomputed 4 corners.
            try:
                gt_corners = [xy(pt, self.origin) for pt in pairs(fields[10])]
                if len(gt_corners) == 4:
                    def _corner_err(angle_deg: float) -> float:
                        rad = math.radians(angle_deg)
                        ca, sa = math.cos(rad), math.sin(rad)
                        calc = [
                            (position[0] + ca * lx - sa * ly, position[1] + sa * lx + ca * ly)
                            for lx, ly in (
                                (-width / 2, -height / 2),
                                (width / 2, -height / 2),
                                (width / 2, height / 2),
                                (-width / 2, height / 2),
                            )
                        ]
                        return max(min(math.dist(g, c) for c in calc) for g in gt_corners)

                    if _corner_err(-rotation) + 1e-3 < _corner_err(rotation):
                        rotation = -rotation
            except ValueError:
                pass
        layer = _mapped_layer(fields[6])
        number = fields[8]
        if shape == "POLYGON":
            if hole:
                raise ValueError("Custom pad with drill requires manual conversion")
            self.footprint.add_custom_pad(
                designator=number,
                position_mils=position,
                outline_points_mils=[
                    xy(point, self.origin) for point in pairs(fields[10])
                ],
                outline_points_are_local=False,
                layer=layer,
            )
        else:
            if shape not in _PAD_SHAPES:
                raise ValueError(f"Unsupported pad shape {shape}")
            options = {
                "paste_mask_expansion_mode": "rule",
                "solder_mask_expansion_mode": "rule",
            }
            if shape == "OVAL":
                options["corner_radius_percent"] = 100
            if len(fields) > 13 and float(fields[13] or 0) > 0:
                if hole <= 0:
                    raise ValueError("Slot length without a drill diameter")
                slot_points = pairs(fields[14]) if len(fields) > 14 else []
                if len(slot_points) != 2:
                    raise ValueError("Slot requires two explicit hole-axis points")
                start, end = [xy(point, self.origin) for point in slot_points]
                slot_angle = math.degrees(
                    math.atan2(end[1] - start[1], end[0] - start[0])
                )
                # EasyEDA hole-axis points are absolute. Altium's angle is relative to the pad.
                options.update(
                    hole_shape="slot",
                    slot_length_mils=float(fields[13]) * 10,
                    slot_rotation_degrees=(slot_angle - rotation) % 180,
                )
            if any(fields[17:]):
                self.warnings.append(
                    f"Pad {number}: extended source fields present; solder/paste expansions use Altium rules"
                )
            self.footprint.add_pad(
                designator=number,
                position_mils=position,
                width_mils=width,
                height_mils=height,
                layer=layer,
                shape=_PAD_SHAPES[shape],
                rotation_degrees=rotation,
                hole_size_mils=hole,
                plated=(len(fields) <= 15 or fields[15] != "N"),
                **options,
            )
        self.pad_numbers.append(number)

    def _via(self, fields: list[str]) -> None:
        diameter = float(fields[3]) * 10
        hole = float(fields[5]) * 20
        if not (
            math.isfinite(diameter) and math.isfinite(hole) and 0 < hole < diameter
        ):
            raise ValueError(
                "Via requires a positive finite hole diameter smaller than its outer diameter"
            )
        self.footprint.add_via(
            position_mils=xy((fields[1], fields[2]), self.origin),
            diameter_mils=diameter,
            hole_size_mils=hole,
        )

    def _rectangle(self, fields: list[str]) -> None:
        x, y, width, height = map(float, fields[1:5])
        stroke = float(fields[8] or 0) * 10
        if (
            not all(math.isfinite(value) for value in (x, y, width, height, stroke))
            or width <= 0
            or height <= 0
            or stroke < 0
        ):
            raise ValueError(
                "Rectangle requires positive finite dimensions and a nonnegative finite stroke"
            )

        # The standard PCB fields after fill are transform, net and c_etype.
        # Any later non-zero corner geometry needs an explicit native mapping.
        if any(value.strip() and float(value) != 0 for value in fields[13:]):
            raise ValueError("Rounded PCB rectangles require explicit conversion")
        transform = fields[10].strip().lower() if len(fields) > 10 else ""
        if transform not in ("", "none", "0"):
            raise ValueError("Transformed PCB rectangles require explicit conversion")

        fill = fields[9].strip().lower()
        filled = fill not in ("", "none")
        if filled and int(fields[5]) == 99:
            return
        layer = _mapped_layer(fields[5])
        corners = [
            xy(point, self.origin)
            for point in (
                (x, y),
                (x + width, y),
                (x + width, y + height),
                (x, y + height),
            )
        ]
        if filled:
            self.footprint.add_region(outline_points_mils=corners, layer=layer)
        if not filled or stroke:
            for start, end in zip(corners, corners[1:] + corners[:1]):
                self.footprint.add_track(start, end, width_mils=stroke, layer=layer)

    def _region(self, fields: list[str]) -> None:
        layer, path, kind = int(fields[1]), fields[3], fields[4]
        if layer == 99 and kind == "solid":
            # ComponentShapeLayer is a flat model projection, separate from the STEP body.
            return
        if kind == "cutout" and layer in (99, 100, 101):
            self.warnings.append(
                f"EasyEDA auxiliary mechanical cutout on layer {layer} omitted"
            )
            return
        if kind != "solid":
            raise ValueError(f"Region type {kind} requires manual conversion")

        native_layer = _mapped_layer(fields[1])
        has_curve = bool(re.search(r"[AaCcSsQqTt]", path))
        if layer in _NON_COPPER_REGION_LAYERS:
            if has_curve:
                # 1) Exact lossless native primitives FIRST (zero approximation).
                if layer in (3, 4):
                    try:
                        disks = filled_arc_disks(path, self.origin)
                    except ValueError:
                        disks = None
                    if disks is not None:
                        for center, radius in disks:
                            # A full arc with width=R and radius=R/2 is a filled disk of radius R.
                            self.footprint.add_arc(
                                center_mils=center,
                                radius_mils=radius / 2,
                                start_angle_degrees=0,
                                end_angle_degrees=360,
                                width_mils=radius,
                                layer=native_layer,
                            )
                        self.warnings.append(
                            "Two-arc filled silkscreen marker preserved as native filled disks"
                        )
                        return

                try:
                    tracks = document_rounded_tracks(path, self.origin)
                except ValueError:
                    tracks = None
                if tracks is not None:
                    for start, end, width in tracks:
                        self.footprint.add_track(
                            start, end, width_mils=width, layer=native_layer
                        )
                    return

                # 2) Non-copper fallback ONLY when exact native conversion is impossible.
                regions, approximated = approximate_svg_solid_regions(
                    path, self.origin, max_chord_error_mm=0.01
                )
                for outer, holes in regions:
                    self.footprint.add_region(
                        outline_points_mils=outer,
                        hole_points_mils=holes or None,
                        layer=native_layer,
                    )
                if approximated:
                    total_vertices = sum(
                        len(outer) + sum(len(hole) for hole in holes)
                        for outer, holes in regions
                    )
                    total_holes = sum(len(holes) for _, holes in regions)
                    hole_note = f", {total_holes} hole(s)" if total_holes else ""
                    self.warnings.append(
                        f"Curved solid region on {native_layer.name} approximated as "
                        f"{len(regions)} polygon(s) ({total_vertices} vertices{hole_note}, "
                        f"chord error <= 0.01 mm)"
                    )
                return

            # Linear non-copper solid region: support single and multi-subpath (e.g. hollow frames).
            try:
                points = [xy(point, self.origin) for point in linear_path(path)]
            except ValueError as exc:
                if "Multiple SVG subpaths" not in str(exc):
                    raise
                regions, _ = approximate_svg_solid_regions(
                    path, self.origin, max_chord_error_mm=0.01
                )
                for outer, holes in regions:
                    self.footprint.add_region(
                        outline_points_mils=outer,
                        hole_points_mils=holes or None,
                        layer=native_layer,
                    )
                return
            if points and points[0] == points[-1]:
                points.pop()
            self.footprint.add_region(outline_points_mils=points, layer=native_layer)
        else:
            # Copper layers (1=TOP, 2=BOTTOM, 11=MULTI_LAYER): strictly exact linear only.
            points = [xy(point, self.origin) for point in linear_path(path)]
            if points and points[0] == points[-1]:
                points.pop()
            self.footprint.add_region(outline_points_mils=points, layer=native_layer)

    def _convert(self, fields: list[str]) -> None:
        kind = fields[0]
        if kind == "PAD":
            self._pad(fields)
        elif kind == "VIA":
            self._via(fields)
        elif kind == "RECT":
            self._rectangle(fields)
        elif kind == "TRACK":
            points = [xy(point, self.origin) for point in pairs(fields[4])]
            for start, end in zip(points, points[1:]):
                self.footprint.add_track(
                    start,
                    end,
                    width_mils=float(fields[1]) * 10,
                    layer=_mapped_layer(fields[2]),
                )
        elif kind == "CIRCLE":
            self.footprint.add_arc(
                center_mils=xy((fields[1], fields[2]), self.origin),
                radius_mils=float(fields[3]) * 10,
                start_angle_degrees=0,
                end_angle_degrees=360,
                width_mils=float(fields[4]) * 10,
                layer=_mapped_layer(fields[5]),
            )
        elif kind == "ARC":
            center, radius, start, end = circular_arc(fields[4], self.origin)
            self.footprint.add_arc(
                center_mils=center,
                radius_mils=radius,
                start_angle_degrees=start,
                end_angle_degrees=end,
                width_mils=float(fields[1]) * 10,
                layer=_mapped_layer(fields[2]),
            )
        elif kind == "SOLIDREGION":
            self._region(fields)
        elif kind == "HOLE":
            radius = float(fields[3])
            diameter = radius * 20
            if not (math.isfinite(diameter) and diameter > 0):
                raise ValueError("Hole requires a positive finite radius")
            self.footprint.add_pad(
                designator="",
                position_mils=xy((fields[1], fields[2]), self.origin),
                width_mils=diameter,
                height_mils=diameter,
                hole_size_mils=diameter,
                plated=False,
                layer=a.PcbLayer.MULTI_LAYER,
                shape=a.PadShape.CIRCLE,
            )
        elif kind == "TEXT":
            if len(fields) > 12 and fields[12].strip().lower() == "none":
                return
            # Native stroke text uses Altium's glyphs. The legacy mirror flag
            # only applies when EasyEDA did not supply a rendered text path.
            has_path = len(fields) > 11 and bool(fields[11].strip())
            self.footprint.add_text(
                text=fields[10],
                position_mils=xy((fields[2], fields[3]), self.origin),
                height_mils=float(fields[9]) * 10,
                stroke_width_mils=float(fields[4]) * 10,
                rotation_degrees=-float(fields[5] or 0),
                is_mirrored=not has_path and fields[6].strip().lower() in ("1", "true"),
                layer=_mapped_layer(fields[7]),
            )
        elif kind != "SVGNODE":  # STEP and placement are handled separately.
            raise ValueError(f"Unsupported footprint primitive: {kind}")

    def run(self, shapes: list[str]) -> None:
        for index, shape in enumerate(shapes):
            if not isinstance(shape, str):
                self.blockers.append(
                    f"Footprint element {index}: expected a primitive string"
                )
                continue
            fields = shape.split("~")
            try:
                self._convert(fields)
            except (ValueError, IndexError, KeyError, TypeError, OverflowError) as exc:
                self.blockers.append(f"Footprint element {index} ({fields[0]}): {exc}")


def _add_symbol_metadata(
    symbol,
    part: FetchedPart,
    cid: str,
    value: str,
    mpn: str,
    origin,
    source_symbol_data: Mapping | None = None,
) -> None:
    parameters = part.parameters
    sym_data = source_symbol_data if source_symbol_data is not None else part.symbol_data
    bbox = sym_data.get("BBox")
    if bbox:
        label_x, top = xy((bbox["x"], bbox["y"]), origin)
    else:
        symbol_bounds = symbol.get_bounds()
        label_x, top = (
            (symbol_bounds[0] * 10, symbol_bounds[3] * 10) if symbol_bounds else (0, 0)
        )
    # Generated annotations belong above the source graphics.
    label_x, top = math.floor(label_x), math.ceil(top)
    symbol.add_designator(
        str(parameters.get("pre") or "U?"),
        label_x,
        top + 300,
        color=int(source_color("#000080")),
        owner_part_id=1,
    )
    symbol.add_parameter("Comment", value, x=label_x, y=top + 100, owner_part_id=1)
    for name, default in (
        ("LCSC", cid),
        ("Manufacturer", ""),
        ("Manufacturer Part", mpn),
        ("Supplier", "LCSC"),
        ("Supplier Part", cid),
    ):
        raw_val = cid if name == "LCSC" else str(parameters.get(name) or default)
        if name == "Manufacturer" and raw_val.strip().lower() in ("null", "none", "undefined"):
            raw_val = ""
        symbol.add_parameter(name, raw_val, is_hidden=True)


def _add_step_body(
    pcblib: a.AltiumPcbLib,
    footprint: a.AltiumPcbFootprint,
    model: FetchedModel,
    origin: tuple[float, float],
    temp_dir: Path | None,
) -> str | None:
    if not model.step_bytes:
        raise ValueError("STEP payload missing")
    attributes = model.source_transform
    try:
        rotation = tuple(
            map(float, str(attributes.get("c_rotation") or "0,0,0").split(","))
        )
        location = tuple(
            map(
                float,
                str(attributes.get("c_origin") or f"{origin[0]},{origin[1]}").split(
                    ","
                ),
            )
        )
        lowest_z_mm = float(attributes.get("z") or 0) * 0.254
        if (
            len(rotation) != 3
            or len(location) != 2
            or not all(
                math.isfinite(value) for value in (*rotation, *location, lowest_z_mm)
            )
        ):
            raise ValueError("Invalid STEP transform")
        mesh = step_geometry_from_bytes(model.step_bytes, temp_dir, placement_only=True)
        anchor = [value * MILS_MM for value in xy(location, origin)]
        placement = placement_from_display_anchor(mesh, rotation, anchor, lowest_z_mm)
        bbox = bounds(placed_mesh(mesh, placement))
        if not all(math.isfinite(coordinate) for coordinate in bbox):
            raise ValueError("Nonfinite STEP bounds")
    except (ValueError, RuntimeError, OverflowError, OSError, TypeError) as exc:
        return f"STEP model {model.uuid} could not be embedded: {exc}"

    # Build the geometry before appending a payload to the native library.
    tx, ty, tz = placement["translation"]
    embedded = pcblib.add_embedded_model(
        name=model.filename or f"{model.uuid}.step", model_data=model.step_bytes
    )
    body = footprint.add_embedded_3d_model(
        embedded,
        layer=a.PcbLayer.MECHANICAL_1,
        bounds_mils=[bbox[index] / MILS_MM for index in (0, 1, 3, 4)],
        overall_height_mils=bbox[5] / MILS_MM,
        location_mils=(tx / MILS_MM, ty / MILS_MM),
        rotation_x_degrees=rotation[0],
        rotation_y_degrees=rotation[1],
        rotation_z_degrees=rotation[2],
        standoff_height_mils=tz / MILS_MM,
    )
    # The model offset locates the STEP origin. The displayed standoff is its lowest surface.
    body.standoff_height = round(bbox[2] / COORD_MM)
    return None


def _guard_mechanical_layers(footprint: a.AltiumPcbFootprint) -> int:
    count = 0
    for primitive in (*footprint.primitives, *footprint.component_bodies):
        layer_ref = getattr(primitive, "layer_ref", None)
        if int(primitive.layer) == int(a.PcbLayer.MECHANICAL_13) or (
            layer_ref is not None and layer_ref().token == "MECHANICAL13"
        ):
            primitive.layer = a.PcbLayer.MECHANICAL_1
            if hasattr(primitive, "v7_layer"):
                primitive.v7_layer = "MECHANICAL1"
            if hasattr(primitive, "v7_layer_id"):
                primitive.v7_layer_id = 0
            count += 1
    return count


def convert_part(
    part: FetchedPart,
    *,
    embed_3d: bool = True,
    restyle: bool = True,
    style_profile: StyleProfile | Mapping | None = None,
    target_pcblib_name: str | None = None,
    temp_dir: Path | None = None,
) -> ConvertedPart:
    """Convert a fetched part in memory. Save the SchLib with sync_pin_text_data=True."""
    identity = symbol_identity(part)
    cid = identity["storage_key"]
    mpn = identity["lib_reference"]
    package_name = footprint_identity(part)["pattern"]
    value, _ = component_value(part)
    warnings, blockers = list(part.warnings), []

    schlib = a.AltiumSchLib(show_comments_designators=True)
    symbol = schlib.add_symbol(
        cid, description=part.description or part.title, original_name=mpn
    )
    main_shapes = part.symbol_data.get("shape", [])
    main_has_pins = any(isinstance(s, str) and s.startswith("P~") for s in main_shapes)
    use_subparts = not main_has_pins and bool(part.subparts)
    if use_subparts:
        symbol.set_part_count(len(part.subparts))
    # The header writer reads the description from the component record even
    # when all child records will be generated from the authored objects.
    symbol.component_record = symbol.synthesize_raw_records()[0]

    all_symbol_pins: list[dict] = []
    if use_subparts:
        first_origin = _origin(part.subparts[0])
        for unit_idx, subpart in enumerate(part.subparts, start=1):
            sub_origin = _origin(subpart)
            imported_unit = SymbolImporter(
                symbol, sub_origin, owner_part_id=unit_idx
            ).run(subpart.get("shape", []))
            all_symbol_pins.extend(imported_unit.pins)
            warnings.extend(imported_unit.warnings)
            blockers.extend(imported_unit.blockers)
        _add_symbol_metadata(
            symbol, part, cid, value, mpn, first_origin, source_symbol_data=part.subparts[0]
        )
    else:
        origin = _origin(part.symbol_data)
        source_symbol = SymbolImporter(symbol, origin).run(main_shapes)
        all_symbol_pins.extend(source_symbol.pins)
        warnings.extend(source_symbol.warnings)
        blockers.extend(source_symbol.blockers)
        _add_symbol_metadata(symbol, part, cid, value, mpn, origin)
    if not all_symbol_pins:
        blockers.append("No symbol pins")
    symbol.add_footprint(
        package_name, library_name=target_pcblib_name or f"{cid}.PcbLib"
    )

    pcblib = a.AltiumPcbLib()
    footprint = pcblib.add_footprint(
        package_name, description=f"{package_name} ({cid})"
    )
    pcb_origin = _origin(part.footprint_data)
    source_footprint = _FootprintImporter(footprint, pcb_origin)
    source_footprint.run(part.footprint_data.get("shape", []))
    warnings.extend(source_footprint.warnings)
    blockers.extend(source_footprint.blockers)

    pin_numbers = Counter(pin["number"] for pin in all_symbol_pins)
    pinset, padset = set(pin_numbers), set(filter(None, source_footprint.pad_numbers))
    if pinset != padset:
        blockers.append(
            f"Pin/pad mismatch: pins-only={sorted(pinset - padset)}, "
            f"pads-only={sorted(padset - pinset)}"
        )
    if any(count > 1 for count in pin_numbers.values()):
        blockers.append("Duplicate symbol pin numbers require manual review")
    if not padset:
        blockers.append("No electrical pads")

    embedded_model_count = 0
    if embed_3d and not blockers:
        for model in part.models:
            if model.status == "downloaded" and model.step_bytes:
                warning = _add_step_body(pcblib, footprint, model, pcb_origin, temp_dir)
                if warning is None:
                    embedded_model_count += 1
                else:
                    warnings.append(warning)
        if embedded_model_count:
            warnings.append(
                "STEP placement computed with OpenCASCADE; verify pin-1 alignment and height in Altium"
            )
        else:
            warnings.append("No usable STEP model available for embedding")

    remapped = _guard_mechanical_layers(footprint)
    if remapped:
        warnings.append(
            f"Remapped {remapped} generated Mechanical 13 item(s) to Mechanical 1"
        )
    if restyle:
        apply_symbol_style(schlib, style_profile)
    return ConvertedPart(
        lcsc=cid,
        schlib=schlib,
        pcblib=pcblib,
        symbol_name=mpn,
        footprint_name=package_name,
        design_item_id=mpn,
        comment=value,
        pin_count=len(symbol.pins),
        pad_count=len(footprint.pads),
        embedded_model_count=embedded_model_count,
        blockers=blockers,
        warnings=warnings,
    )
