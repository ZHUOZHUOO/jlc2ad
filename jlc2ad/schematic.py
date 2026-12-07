"""Exact EasyEDA symbol geometry and native Altium primitives."""

from __future__ import annotations

import math
import re

import altium_monkey as a
from PIL import ImageColor


def numbers(value):
    return [
        float(v)
        for v in re.findall(r"[-+]?(?:\d*\.\d+|\d+\.?)(?:[eE][-+]?\d+)?", value)
    ]


def pairs(value):
    nums = numbers(value)
    if len(nums) % 2:
        raise ValueError("Odd coordinate count")
    return list(zip(nums[::2], nums[1::2]))


def linear_path(value):
    """Parse linear SVG paths only; reject curves instead of flattening copper."""
    tokens = re.findall(r"[a-zA-Z]|[-+]?(?:\d*\.\d+|\d+\.?)(?:[eE][-+]?\d+)?", value)
    pos, out, cmd, i = (0.0, 0.0), [], None, 0
    while i < len(tokens):
        if tokens[i].isalpha():
            cmd = tokens[i]
            i += 1
        if cmd is None or cmd.upper() not in ("M", "L", "H", "V", "Z"):
            raise ValueError("Curve or unsupported SVG path command")
        if cmd.upper() == "Z":
            if out and pos != out[0]:
                out.append(out[0])
            cmd = None
            continue
        count = 1 if cmd.upper() in ("H", "V") else 2
        vals = [float(v) for v in tokens[i : i + count]]
        if len(vals) != count:
            raise ValueError("Truncated SVG path")
        i += count
        if cmd.upper() == "H":
            pos = (vals[0] + (pos[0] if cmd.islower() else 0), pos[1])
        elif cmd.upper() == "V":
            pos = (pos[0], vals[0] + (pos[1] if cmd.islower() else 0))
        else:
            if cmd.upper() == "M" and out:
                raise ValueError("Multiple SVG subpaths require manual conversion")
            pos = (
                vals[0] + (pos[0] if cmd.islower() else 0),
                vals[1] + (pos[1] if cmd.islower() else 0),
            )
        out.append(pos)
        if cmd == "M":
            cmd = "L"
        if cmd == "m":
            cmd = "l"
    return out


def xy(point, origin):
    # Both EasyEDA standard symbol and PCB coordinates use 10 mil/unit, y down.
    result = ((float(point[0]) - origin[0]) * 10, (origin[1] - float(point[1])) * 10)
    if not all(math.isfinite(value) for value in result):
        raise ValueError("Nonfinite coordinate")
    return result


def source_color(value, default="#000000"):
    """Convert source CSS colors to AD's BGR value without swapping red/blue."""
    value = str(value or default).strip()
    if value.lower() in ("none", "transparent"):
        return None
    rgb = ImageColor.getrgb(value)
    if len(rgb) != 3:
        raise ValueError("Alpha colors require explicit conversion")
    return a.ColorValue.from_rgb(*rgb)


def parse_pin(shape, origin):
    sections = shape.split("^^")
    fields = sections[0].split("~")
    name, number = sections[3].split("~"), sections[4].split("~")
    path = linear_path(sections[2].split("~")[0])
    if len(path) != 2:
        raise ValueError("Pin path must have one line segment")
    # The SVG line may run either direction. The explicit pin-dot is authoritative.
    hot_source = tuple(float(v) for v in sections[1].split("~")[:2])
    if math.dist(hot_source, path[0]) < 1e-4:
        body_source = path[1]
    elif math.dist(hot_source, path[1]) < 1e-4:
        body_source = path[0]
    else:
        raise ValueError("Pin dot is not a line endpoint")
    hot, body = xy(hot_source, origin), xy(body_source, origin)
    dx, dy = hot[0] - body[0], hot[1] - body[1]
    angle = round(math.degrees(math.atan2(dy, dx))) % 360
    if (
        angle not in (0, 90, 180, 270)
        or min(abs(dx), abs(dy)) > 1e-7
        or math.hypot(dx, dy) == 0
    ):
        raise ValueError("Non-orthogonal or zero-length pin")
    return dict(
        number=number[4] or fields[3],
        name=name[4],
        body=body,
        hot=hot,
        angle=angle,
        length=math.hypot(dx, dy),
        electrical=int(fields[2] or 0),
        name_visible=name[0] == "1",
        number_visible=number[0] == "1",
        hidden=fields[1] != "show",
        line_color=sections[2].split("~")[1] or "#000000",
        name_color=name[8] if len(name) > 8 and name[8] else sections[2].split("~")[1],
        number_color=number[8]
        if len(number) > 8 and number[8]
        else sections[2].split("~")[1],
        inversion=len(sections) > 5 and sections[5].split("~")[0] == "1",
        clock=len(sections) > 6 and sections[6].split("~")[0] == "1",
    )


def svg_segments(path):
    """Parse SVG paths into exact line, cubic and endpoint-arc segments."""
    token = re.compile(r"[A-Za-z]|[-+]?(?:\d*\.\d+|\d+\.?)(?:[eE][-+]?\d+)?")
    if token.sub("", path).strip(" ,\t\n\r"):
        raise ValueError("Invalid SVG path text")
    tokens = token.findall(path)
    i = 0
    cmd = None
    pos = (0.0, 0.0)
    start = None
    prev = None
    control = None
    out = []
    counts = {"M": 2, "L": 2, "H": 1, "V": 1, "C": 6, "S": 4, "Q": 4, "T": 2, "A": 7}
    while i < len(tokens):
        if tokens[i].isalpha():
            cmd = tokens[i]
            i += 1
        if cmd is None:
            raise ValueError("Path command required")
        k = cmd.upper()
        relative = cmd.islower()
        if k == "Z":
            if start is None:
                raise ValueError("Close without a subpath")
            if pos != start:
                out.append(("L", pos, start))
            out.append(("Z",))
            pos = start
            cmd = None
            prev = k
            control = None
            continue
        if k not in counts:
            raise ValueError("Unsupported SVG command " + k)
        n = counts[k]
        if i + n > len(tokens) or any(t.isalpha() for t in tokens[i : i + n]):
            raise ValueError("Truncated SVG " + k)
        v = list(map(float, tokens[i : i + n]))
        i += n

        def pt(x, y):
            return (x + pos[0], y + pos[1]) if relative else (x, y)

        if k == "M":
            pos = pt(*v)
            start = pos
            out.append(("M", pos))
            cmd = "l" if relative else "L"
        elif k in ("L", "H", "V"):
            end = (
                pt(*v)
                if k == "L"
                else (v[0] + (pos[0] if relative else 0), pos[1])
                if k == "H"
                else (pos[0], v[0] + (pos[1] if relative else 0))
            )
            out.append(("L", pos, end))
            pos = end
        elif k in ("C", "S"):
            if k == "C":
                c1, c2, end = pt(*v[:2]), pt(*v[2:4]), pt(*v[4:])
            else:
                c1 = (
                    tuple(2 * pos[j] - control[j] for j in range(2))
                    if prev in ("C", "S")
                    else pos
                )
                c2, end = pt(*v[:2]), pt(*v[2:])
            out.append(("C", pos, c1, c2, end))
            pos = end
            control = c2
        elif k in ("Q", "T"):
            q, end = (
                (pt(*v[:2]), pt(*v[2:]))
                if k == "Q"
                else (
                    tuple(2 * pos[j] - control[j] for j in range(2))
                    if prev in ("Q", "T")
                    else pos,
                    pt(*v),
                )
            )
            c1 = tuple(pos[j] + 2 * (q[j] - pos[j]) / 3 for j in range(2))
            c2 = tuple(end[j] + 2 * (q[j] - end[j]) / 3 for j in range(2))
            out.append(("C", pos, c1, c2, end))
            pos = end
            control = q
        elif k == "A":
            end = pt(*v[5:])
            out.append(("A", pos, *v[:5], end))
            pos = end
        if k not in ("C", "S", "Q", "T"):
            control = None
        prev = k
    return out


def ellipse_arc(segment, origin):
    """SVG endpoint arc to native axis-aligned ellipse centre and CCW angles."""
    _, p, rx, ry, tilt, large, sweep, q = segment
    if large not in (0, 1) or sweep not in (0, 1):
        raise ValueError("Invalid SVG arc flags")
    if rx <= 0 or ry <= 0:
        raise ValueError("Degenerate arc radii")
    if math.isclose(rx, ry):
        tilt = 0
    if not math.isclose(tilt % 90, 0, abs_tol=1e-8):
        raise ValueError(
            "Rotated non-circular ellipse requires exact custom conversion"
        )
    if round(tilt / 90) % 2:
        rx, ry = ry, rx
    dx, dy = (p[0] - q[0]) / 2, (p[1] - q[1]) / 2
    if dx == dy == 0:
        raise ValueError("Zero-chord arc")
    scale = math.sqrt(max(1, dx * dx / (rx * rx) + dy * dy / (ry * ry)))
    rx *= scale
    ry *= scale
    num = max(0, rx * rx * ry * ry - rx * rx * dy * dy - ry * ry * dx * dx)
    den = rx * rx * dy * dy + ry * ry * dx * dx
    factor = (-1 if large == sweep else 1) * math.sqrt(num / den)
    cx = (p[0] + q[0]) / 2 + factor * rx * dy / ry
    cy = (p[1] + q[1]) / 2 - factor * ry * dx / rx

    def angle(point):
        return (
            math.degrees(math.atan2((cy - point[1]) / ry, (point[0] - cx) / rx)) % 360
        )

    start, end = angle(p), angle(q)
    if sweep:
        start, end = end, start
    return xy((cx, cy), origin), rx * 10, ry * 10, start, end


class SymbolImporter:
    def __init__(self, symbol, origin, *, owner_part_id: int = 1):
        self.symbol, self.origin = symbol, origin
        self.owner_part_id = owner_part_id
        self.pins = []
        self.coverage = []
        self.blockers = []
        self.warnings = []

    def _warn_once(self, message: str) -> None:
        if message not in self.warnings:
            self.warnings.append(message)

    def point(self, p):
        return a.SchPointMils.from_mils(*xy(p, self.origin))

    def add(self, obj):
        # Factory objects are detached sheet objects (OwnerPartId=-1). A library
        # graphic must explicitly belong to its unit; otherwise AD can hide it.
        obj.owner_part_id = self.owner_part_id
        obj.owner_part_display_mode = 0
        self.symbol.add_object(obj)
        return obj

    def width(self, value):
        raw = float(1 if value in (None, "") else value)
        if not math.isfinite(raw) or raw < 0:
            raise ValueError(f"Stroke width {value!r} must be a nonnegative finite number")
        choices = {
            0: a.LineWidth.SMALLEST,
            1: a.LineWidth.SMALL,
            3: a.LineWidth.MEDIUM,
            5: a.LineWidth.LARGE,
        }
        if raw in choices:
            return choices[raw]
        if raw <= 0.5:
            mapped = a.LineWidth.SMALLEST
        elif raw <= 2.0:
            mapped = a.LineWidth.SMALL
        elif raw <= 4.0:
            mapped = a.LineWidth.MEDIUM
        else:
            mapped = a.LineWidth.LARGE
        self._warn_once(
            f"Schematic stroke width {raw:g} mapped to nearest Altium width ({mapped.name})"
        )
        return mapped

    def style(self, value):
        v = int(value or 0)
        if v not in (0, 1, 2, 3):
            raise ValueError(f"Unsupported stroke style {v}")
        return a.LineStyle(v)

    def font(self, family, size, bold=False, italic=False, underline=False):
        value = str(size or "7pt").strip()
        match = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?|\.[0-9]+)(pt|px)?", value)
        if not match:
            raise ValueError("Unsupported font size " + value)
        n = float(match[1]) * (0.75 if match[2] == "px" else 1.0)
        if not math.isfinite(n) or n <= 0:
            raise ValueError("Unsupported font size " + value)
        points = max(1, round(n))
        if not math.isclose(n, points, rel_tol=0, abs_tol=1e-9):
            self._warn_once(
                f"Fractional source font size {value} rounded to {points}pt for Altium font table"
            )
        return a.SchFontSpec(
            name=family or "Verdana",
            size=points,
            bold=bold,
            italic=italic,
            underline=underline,
        )

    def text(self, location, text, color, angle=0, anchor="start", font=None):
        angle = (-float(angle or 0)) % 360
        if angle not in (0, 90, 180, 270):
            raise ValueError("Non-orthogonal text cannot be silently rotated")
        just = {
            "start": a.TextJustification.BOTTOM_LEFT,
            "middle": a.TextJustification.BOTTOM_CENTER,
            "end": a.TextJustification.BOTTOM_RIGHT,
        }
        if anchor not in just:
            raise ValueError("Unsupported text anchor " + anchor)
        return self.add(
            a.make_sch_text_string(
                location_mils=self.point(location),
                text=text,
                color=source_color(color),
                orientation=a.TextOrientation(int(angle) // 90),
                justification=just[anchor],
                font=font or self.font("", ""),
            )
        )

    def path(self, text, stroke, width, style, fill=None):
        segments = svg_segments(text)
        if fill is not None:
            if any(s[0] in ("A", "C") for s in segments):
                raise ValueError(
                    "Filled curved path has no exact native filled-path primitive"
                )
            if sum(s[0] == "M" for s in segments) != 1:
                raise ValueError(
                    "Compound filled paths require explicit winding-rule conversion"
                )
            points = [s[1] for s in segments if s[0] == "M"] + [
                s[2] for s in segments if s[0] == "L"
            ]
            if points[0] == points[-1]:
                points.pop()
            if len(points) < 3:
                raise ValueError("Filled path has fewer than 3 vertices")
            if style != a.LineStyle.SOLID:
                raise ValueError(
                    "Native filled polygon cannot preserve dashed boundary"
                )
            self.add(
                a.make_sch_polygon(
                    points_mils=[self.point(p) for p in points],
                    color=stroke,
                    fill_color=fill,
                    line_width=width,
                )
            )
            return
        lines = []

        def flush():
            if len(lines) > 1:
                self.add(
                    a.make_sch_polyline(
                        points_mils=[self.point(p) for p in lines],
                        color=stroke,
                        line_width=width,
                        line_style=style,
                    )
                )
            lines.clear()

        for s in segments:
            if s[0] in ("M", "Z"):
                flush()
            elif s[0] == "L":
                if not lines:
                    lines.append(s[1])
                lines.append(s[2])
            else:
                flush()
                if style != a.LineStyle.SOLID:
                    raise ValueError(
                        "Native curved primitives do not preserve dashed strokes"
                    )
                if s[0] == "C":
                    self.add(
                        a.make_sch_bezier(
                            points_mils=[self.point(p) for p in s[1:]],
                            color=stroke,
                            line_width=width,
                        )
                    )
                else:
                    center, rx, ry, start, end = ellipse_arc(s, self.origin)
                    kwargs = dict(
                        center_mils=a.SchPointMils.from_mils(*center),
                        radius_mils=rx,
                        start_angle_degrees=start,
                        end_angle_degrees=end,
                        color=stroke,
                        line_width=width,
                    )
                    self.add(
                        a.make_sch_arc(**kwargs)
                        if math.isclose(rx, ry)
                        else a.make_sch_elliptical_arc(
                            secondary_radius_mils=ry, **kwargs
                        )
                    )
        flush()

    def convert(self, shape):
        f = shape.split("~")
        kind = f[0]
        if kind == "P":
            p = parse_pin(shape, self.origin)
            sections = shape.split("^^")
            etypes = {
                0: a.PinElectrical.PASSIVE,
                1: a.PinElectrical.INPUT,
                2: a.PinElectrical.OUTPUT,
                3: a.PinElectrical.IO,
                4: a.PinElectrical.POWER,
            }
            # Native pin labels stay linked to their electrical pins. Altium
            # controls the text baseline while keeping any explicit font spec.
            fonts = []
            for section in sections[3:5]:
                text = section.split("~")
                fonts.append(
                    self.font(text[6], text[7])
                    if text[0] == "1" and (text[6] or text[7])
                    else None
                )
            pin = a.make_sch_pin(
                designator=p["number"],
                name=p["name"],
                location_mils=a.SchPointMils.from_mils(*p["body"]),
                orientation=a.Rotation90(p["angle"] // 90),
                length_mils=p["length"],
                electrical_type=etypes[p["electrical"]],
                hidden=p["hidden"],
                name_visible=p["name_visible"],
                designator_visible=p["number_visible"],
                pin_color=source_color(p["line_color"]),
                name_color=source_color(p["name_color"]),
                designator_color=source_color(p["number_color"]),
                owner_part_id=self.owner_part_id,
                name_font=fonts[0],
                designator_font=fonts[1],
            )
            self.symbol.add_pin(pin)
            self.pins.append(p)
            if p["hidden"]:
                # Detached markers lack a native hidden flag.
                return "converted"
            if p["inversion"]:
                d = sections[5].split("~")
                self.add(
                    a.make_sch_ellipse(
                        center_mils=self.point((d[1], d[2])),
                        radius_mils=30,
                        secondary_radius_mils=30,
                        color=source_color(p["line_color"]),
                        fill_color=source_color("#FFFFFF"),
                        line_width=a.LineWidth.SMALL,
                        fill_background=True,
                    )
                )
            if p["clock"]:
                self.path(
                    sections[6].split("~")[1],
                    source_color(p["line_color"]),
                    a.LineWidth.SMALL,
                    a.LineStyle.SOLID,
                )
        elif kind == "R":
            x, y, w, h = map(float, (f[1], f[2], f[5], f[6]))
            rx = float(f[3] or 0)
            ry = float(f[4] or 0)
            if w <= 0 or h <= 0 or rx < 0 or ry < 0:
                raise ValueError("Invalid rectangle dimensions")
            if f[3] and not f[4]:
                ry = rx
            if f[4] and not f[3]:
                rx = ry
            rx = min(rx, w / 2)
            ry = min(ry, h / 2)
            fill = source_color(f[10], default="none")
            style = self.style(f[9])
            kwargs = dict(
                bounds_mils=a.SchRectMils(
                    *xy((x, y + h), self.origin), *xy((x + w, y), self.origin)
                ),
                color=source_color(f[7]),
                fill_color=fill,
                line_width=self.width(f[8]),
                fill_background=fill is not None,
            )
            if rx and ry:
                if style != a.LineStyle.SOLID:
                    raise ValueError(
                        "Native rounded rectangle cannot preserve dashed boundary"
                    )
                self.add(
                    a.make_sch_rounded_rectangle(
                        corner_x_radius_mils=rx * 10,
                        corner_y_radius_mils=ry * 10,
                        **kwargs,
                    )
                )
            else:
                self.add(
                    a.make_sch_rectangle(
                        line_style=style, transparent_fill=False, **kwargs
                    )
                )
        elif kind in ("C", "E"):
            off = 1 if kind == "E" else 0
            if self.style(f[6 + off]) != a.LineStyle.SOLID:
                raise ValueError("Native ellipse cannot preserve dashed boundary")
            fill = source_color(f[7 + off], default="none")
            self.add(
                a.make_sch_ellipse(
                    center_mils=self.point((f[1], f[2])),
                    radius_mils=float(f[3]) * 10,
                    secondary_radius_mils=float(f[4] if off else f[3]) * 10,
                    color=source_color(f[4 + off]),
                    fill_color=fill,
                    line_width=self.width(f[5 + off]),
                    fill_background=fill is not None,
                )
            )
        elif kind in ("PL", "PG", "L"):
            pts = (
                pairs(f[1])
                if kind != "L"
                else [(float(f[1]), float(f[2])), (float(f[3]), float(f[4]))]
            )
            off = 3 if kind == "L" else 0
            path = (
                "M "
                + " L ".join(f"{x} {y}" for x, y in pts)
                + (" Z" if kind == "PG" else "")
            )
            self.path(
                path,
                source_color(f[2 + off]),
                self.width(f[3 + off]),
                self.style(f[4 + off]),
                source_color(f[5 + off], default="none") if kind != "L" else None,
            )
        elif kind in ("PT", "A", "PI"):
            off = 1 if kind in ("A", "PI") else 0
            self.path(
                f[1],
                source_color(f[2 + off]),
                self.width(f[3 + off]),
                self.style(f[4 + off]),
                source_color(f[5 + off], default="none"),
            )
        elif kind == "T":
            if len(f) <= 13:
                raise ValueError("Truncated text record")
            if f[13] == "0":
                return "source_hidden"
            self.text(
                (f[2], f[3]),
                f[12],
                f[5],
                f[4],
                (f[14] if len(f) > 14 else "") or "start",
                self.font(f[6], f[7], f[8] == "bold", f[9] == "italic"),
            )
        else:
            raise ValueError("No lossless mapping for source primitive " + kind)
        return "converted"

    def run(self, shapes):
        for index, shape in enumerate(shapes):
            if not isinstance(shape, str):
                reason = "Expected a primitive string"
                self.blockers.append(f"Symbol element {index}: {reason}")
                self.coverage.append(
                    {
                        "index": index,
                        "source": shape,
                        "status": "blocked",
                        "reason": reason,
                    }
                )
                continue
            before = len(self.symbol.objects)
            row = {"index": index, "kind": shape.split("~")[0], "source": shape}
            try:
                row["status"] = self.convert(shape)
                objects = self.symbol.objects[before:]
                row["native_types"] = [type(o).__name__ for o in objects]
                row["native_ids"] = [o.unique_id for o in objects]
                if not objects and row["status"] != "source_hidden":
                    raise ValueError("Source element produced no native object")
            except (ValueError, IndexError, KeyError, TypeError) as exc:
                row["status"] = "blocked"
                row["reason"] = str(exc)
                self.blockers.append(f"Symbol element {index} ({row['kind']}): {exc}")
            self.coverage.append(row)
        return self
