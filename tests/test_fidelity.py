"""Source-to-Altium fidelity checks over the compact, offline snapshots."""

import json
import math
from pathlib import Path
import re
import struct
from tempfile import TemporaryDirectory
import unittest

import altium_monkey as altium

from jlc2ad.convert import (
    approximate_svg_solid_regions,
    circular_arc,
    convert_part,
    document_rounded_tracks,
    filled_arc_disks,
    linear_path,
    numbers,
    source_color,
    xy,
)
from jlc2ad.geometry import (
    COORD_MM,
    body_placement,
    bounds,
    placed_mesh,
    placement_from_display_anchor,
    step_geometry,
    step_geometry_from_bytes,
    transform,
)
from jlc2ad.identity import component_value, footprint_identity, library_footprint, library_symbol, symbol_identity
from jlc2ad.schematic import SymbolImporter, ellipse_arc, svg_segments
from jlc2ad.style import DEFAULT_STYLE_PROFILE, load_style_profile
from test_fixtures import PART_IDS, fixture_data, fixture_part, make_step_box


def footprint_origin(part):
    return tuple(float(part.footprint_data["head"][axis]) for axis in ("x", "y"))


def source_boundary(path, origin):
    """Sample the original SVG arcs independently of the stroke recognizer."""
    result = []
    point = None
    for command, arguments in re.findall(r"([MLAZ])([^MLAZ]*)", path):
        values = numbers(arguments)
        if command in ("M", "L"):
            point = values
            result.append(xy(point, origin))
        elif command == "A":
            arc_path = "M " + " ".join(map(str, point)) + " A " + arguments
            center, radius, start, end = circular_arc(arc_path, origin)
            delta = (end - start) % 360
            angles = [math.radians(start + delta * i / 64) for i in range(65)]
            arc = [(center[0] + radius * math.cos(a), center[1] + radius * math.sin(a)) for a in angles]
            if values[4]:
                arc.reverse()
            result.extend(arc[1:])
            point = values[5:]
        elif result[0] != result[-1]:
            result.append(result[0])
    return result


def segment_distance(point, start, end):
    vector = (end[0] - start[0], end[1] - start[1])
    projection = sum((point[k] - start[k]) * vector[k] for k in (0, 1)) / sum(v * v for v in vector)
    t = max(0, min(1, projection))
    return math.dist(point, (start[0] + t * vector[0], start[1] + t * vector[1]))


def inside_polygon(point, polygon):
    x, y = point
    inside = False
    for a, b in zip(polygon, polygon[1:]):
        if (a[1] > y) != (b[1] > y) and x < (b[0] - a[0]) * (y - a[1]) / (b[1] - a[1]) + a[0]:
            inside = not inside
    return inside


class NativeLibraryChecks(unittest.TestCase):
    def setUp(self):
        self.output = Path(self.enterContext(TemporaryDirectory()))

    def convert(self, part, **options):
        return convert_part(part, temp_dir=self.output, **options)

    def read_schlib(self, result, name="symbol"):
        path = self.output / f"{name}.SchLib"
        result.schlib.save(path, sync_pin_text_data=True)
        return altium.AltiumSchLib(path)

    def read_pcblib(self, result, name="footprint"):
        path = self.output / f"{name}.PcbLib"
        result.pcblib.save(path)
        return altium.AltiumPcbLib(path)

    def convert_symbol(self, cid, extra=(), edit=None, **options):
        part = fixture_part(cid)
        part.symbol_data["shape"].extend(extra)
        if edit is not None:
            edit(part.symbol_data)
        result = self.convert(part, **options)
        library = self.read_schlib(result, cid)
        return library.symbols[0], result, library


class IdentityChecks(NativeLibraryChecks):
    def test_supplier_suffix_is_removed_but_description_keeps_source_title(self):
        part = fixture_part("C5215922")
        self.assertEqual(component_value(part), ("THVD1426DRLR", "parameters.Manufacturer Part"))
        part.parameters["Value"] = "THVD1426DRLR_C5215922"
        self.assertEqual(component_value(part), ("THVD1426DRLR", "parameters.Value"))
        result = self.convert(part)
        self.assertFalse(result.blockers)
        symbol = self.read_schlib(result).symbols[0]
        visible = [p.text for p in symbol.parameters if p.name == "Comment" and not p.is_hidden]
        self.assertEqual(visible, ["THVD1426DRLR"])
        self.assertEqual(symbol.description, "THVD1426DRLR_C5215922")
        parameters = {p.name: p for p in symbol.parameters}
        for name in ("LCSC", "Manufacturer", "Manufacturer Part", "Supplier", "Supplier Part"):
            self.assertTrue(parameters[name].is_hidden, name)
            self.assertEqual(parameters[name].text, part.lcsc if name == "LCSC" else part.parameters[name])
        self.assertNotIn("ReviewStatus", parameters)
        footprint = self.read_pcblib(result).footprints[0]
        description = footprint.parameters["DESCRIPTION"]
        self.assertNotIn("UNREVIEWED", description)
        self.assertEqual(description, f"{part.footprint_name} ({part.lcsc})")

    def test_long_easyeda_name_survives_both_libraries_and_placement(self):
        part = fixture_part("C54905900")
        expected = "CONN-SMD_4P-P1.25_HCTL_HC-GH-4PWTKK"
        self.assertGreater(len(expected), 31)
        result = self.convert(part, target_pcblib_name=f"{part.lcsc}.PcbLib")
        self.assertFalse(result.blockers)
        self.assertEqual(result.footprint_name, expected)
        model, = self.read_schlib(result).symbols[0].implementations
        self.assertEqual(model.model_name, expected)
        self.assertEqual(model.datafile_entity, f"{part.lcsc}.PcbLib")
        library = self.read_pcblib(result)
        footprint = library_footprint(library, part)
        self.assertEqual(footprint.name, expected)
        self.assertEqual(footprint.parameters["PATTERN"], expected)
        document = altium.AltiumPcbDoc()
        document.add_component_from_pcblib(footprint, designator="J1", position_mils=[1000, 1000], source_pcblib=library)
        path = self.output / "long_name.PcbDoc"
        document.save(path)
        saved = altium.AltiumPcbDoc.from_file(path)
        self.assertEqual(saved.components[0].raw_record["PATTERN"], expected)

    def test_exact_eda_title_is_used_and_missing_name_is_not_replaced_by_code(self):
        for cid in PART_IDS:
            manifest = fixture_data(cid)["manifest"]
            with self.subTest(cid=cid):
                self.assertEqual(footprint_identity(manifest)["pattern"], manifest["footprint_name"])
                self.assertEqual(footprint_identity(fixture_part(cid))["pattern"], manifest["footprint_name"])
        with self.assertRaisesRegex(ValueError, "footprint name missing"):
            footprint_identity({"lcsc": "C194919"})

    def test_supplier_suffix_is_not_part_of_product_model(self):
        part = fixture_part("C3001962")
        self.assertEqual(part.title, "SMAJ26A_C3001962")
        self.assertEqual(symbol_identity(part)["design_item_id"], "SMAJ26A")
        with self.assertRaisesRegex(ValueError, "product name missing"):
            symbol_identity({"lcsc": part.lcsc, "title": part.lcsc})

    def test_slash_name_survives_conversion_placement_and_reload(self):
        part = fixture_part("C527477")
        name = "LM5122QMHX/NOPB"
        result = self.convert(part)
        self.assertFalse(result.blockers)
        library = self.read_schlib(result, part.lcsc)
        symbol = library_symbol(library, part)
        self.assertEqual(symbol.original_name, name)
        self.assertEqual(symbol.component_record["DesignItemId"], name)
        self.assertEqual(symbol.name, part.lcsc)
        document = altium.AltiumSchDoc()
        placed = document.add_component_from_library(self.output / f"{part.lcsc}.SchLib", symbol.name, "U1", 2000, 2000)
        placed.lib_reference = symbol.original_name
        placed.design_item_id = symbol.original_name
        path = self.output / "slash_name.SchDoc"
        document.save(path)
        actual = altium.AltiumSchDoc(path).components[0]
        self.assertEqual((actual.lib_reference, actual.design_item_id), (name, name))
        self.assertEqual(next(p.text for p in actual.parameters if getattr(p, "name", None) == "LCSC"), part.lcsc)
        self.assertEqual(len(actual.pins), result.pin_count)

    def test_legacy_library_resolves_without_name_mapping(self):
        library = altium.AltiumSchLib()
        symbol = library.add_symbol("C6186")
        self.assertIs(library_symbol(library, "C6186"), symbol)
        with self.assertRaisesRegex(ValueError, "missing or ambiguous"):
            library_symbol(library, "C194919")


class PlacementChecks(unittest.TestCase):
    def setUp(self):
        self.mesh = {"vertices": [[x, y, z] for x in (2, 6) for y in (-8, 4) for z in (-5, 3)]}

    def test_offset_origin_is_not_display_origin(self):
        placed = placement_from_display_anchor(self.mesh, [0, 0, 0], [20, 30], 0)
        self.assertEqual(bounds(placed_mesh(self.mesh, placed)), [18, 24, 0, 22, 36, 8])

    def test_through_hole_lowest_z_keeps_insertion_depth(self):
        placed = placement_from_display_anchor(self.mesh, [0, 0, 0], [0, 0], -3)
        self.assertEqual(bounds(placed_mesh(self.mesh, placed))[2], -3)
        self.assertEqual(placed["translation"][2], 2)

    def test_pin_one_rotation_uses_right_hand_rule(self):
        x, y, _ = transform([-3.2, 3.2, 0.59], [0, 0, 90])
        self.assertAlmostEqual(x, -3.2)
        self.assertAlmostEqual(y, -3.2)

    def test_rotated_box_preserves_centre_and_seating(self):
        placed = placement_from_display_anchor(self.mesh, [0, 0, 90], [20, 30], 0)
        for got, want in zip(bounds(placed_mesh(self.mesh, placed)), [14, 28, 0, 26, 32, 8]):
            self.assertAlmostEqual(got, want)


class FootprintChecks(NativeLibraryChecks):
    def test_all_eleven_snapshots_are_convertible(self):
        for cid in PART_IDS:
            with self.subTest(cid=cid):
                result = self.convert(fixture_part(cid), embed_3d=False)
                self.assertFalse(result.blockers)
                self.assertGreater(result.pin_count, 0)
                self.assertGreater(result.pad_count, 0)
        self.assertEqual(list(self.output.iterdir()), [])

    def test_real_step_geometry_and_mechanical_layer_roundtrip(self):
        payload = make_step_box(self.output, origin=(2.0, -3.0, -5.0))
        self.assertLess(len(payload), 32_000)
        self.assertEqual(list(self.output.iterdir()), [])
        geometry = step_geometry_from_bytes(payload, temp_dir=self.output)
        self.assertEqual(list(self.output.iterdir()), [])
        self.assertTrue(geometry["valid"])
        self.assertEqual(len(geometry["solids"]), 1)
        self.assertEqual(len(geometry["triangles"]), 12)
        self.assertEqual(len(geometry["vertices"]), 24)
        self.assertEqual(bounds(geometry["vertices"]), [2.0, -3.0, -5.0, 3.6, -2.2, -4.2])
        for got, want in zip(geometry["bounds"], [2.0, -3.0, -5.0, 3.6, -2.2, -4.2]):
            self.assertAlmostEqual(got, want)
        with TemporaryDirectory(dir=self.output) as directory:
            source = Path(directory) / "box.step"
            source.write_bytes(payload)
            self.assertEqual(step_geometry(source), geometry)
        part = fixture_part("C14663", step_bytes=payload)
        part.models[0].source_transform["z"] = "-2"
        result = self.convert(part)
        self.assertFalse(result.blockers)
        self.assertEqual(result.embedded_model_count, 1)
        self.assertEqual(list(self.output.iterdir()), [])
        library = self.read_pcblib(result)
        footprint = library.footprints[0]
        self.assertNotIn(altium.PcbLayer.MECHANICAL_13, {p.layer for p in footprint.primitives})
        body, = footprint.component_bodies
        self.assertEqual(body.layer, altium.PcbLayer.MECHANICAL_1)
        self.assertEqual(body.layer_ref().token, "MECHANICAL1")
        self.assertEqual(body.standoff_height, round(-0.508 / COORD_MM))
        self.assertEqual(library.embedded_model_payloads(), (payload,))
        box = bounds(placed_mesh(geometry, body_placement(body)))
        src_x, src_y = (float(v) for v in part.models[0].source_transform["c_origin"].split(","))
        origin_x, origin_y = footprint_origin(part)
        self.assertAlmostEqual((box[0] + box[3]) / 2, (src_x - origin_x) * 0.254, places=5)
        self.assertAlmostEqual((box[1] + box[4]) / 2, (origin_y - src_y) * 0.254, places=5)
        self.assertAlmostEqual(box[2], -0.508, places=5)
        self.assertAlmostEqual(box[5], 0.292, places=5)
        self.assertEqual(struct.unpack("<I", footprint.raw_header)[0], len(footprint.primitives))
        self.assertEqual(struct.unpack("<I", footprint.raw_primitive_guids_header)[0], len(footprint.primitives) + 1)
        guid_records = [struct.unpack_from("<II", footprint.raw_primitive_guids, offset)
                        for offset in range(0, len(footprint.raw_primitive_guids), 24)]
        self.assertEqual(guid_records[-1], (0x55, 0))
        self.assertEqual(guid_records[footprint.primitives.index(body)], (0x5A, footprint.primitives.index(body)))
        for pad in footprint.pads:
            index = footprint.primitives.index(pad)
            self.assertEqual(guid_records[index], (0x02, index))
            self.assertIn(f"PRIMITIVEINDEX={index}|PRIMITIVEOBJECTID=Pad".encode(), footprint.raw_uniqueid_info)
        self.assertEqual({pad.designator for pad in footprint.pads}, {"1", "2"})
        source_projection = next(s for s in part.footprint_data["shape"] if s.startswith("SOLIDREGION~99~"))
        projection_points = [xy(v, footprint_origin(part)) for v in linear_path(source_projection.split("~")[3])]
        projected = {(round(x, 4), round(y, 4)) for x, y in projection_points}
        for region in footprint.regions:
            self.assertNotEqual({(round(v.x_mils, 4), round(v.y_mils, 4)) for v in region.outline_vertices},
                                projected)

    def test_invalid_step_parsing_cleans_temporary_files(self):
        with self.assertRaisesRegex(ValueError, "STEP"):
            step_geometry_from_bytes(b"not a STEP document", temp_dir=self.output)
        self.assertEqual(list(self.output.iterdir()), [])

    def test_component_projection_is_omitted_without_deleting_real_copper(self):
        part = fixture_part("C14663")
        shapes = part.footprint_data["shape"]
        outline = next(s for s in shapes if s.startswith("SOLIDREGION~99~"))
        shapes.extend([outline.replace("~99~", "~1~", 1), outline.replace("~99~", "~12~", 1)])
        for layer in (99, 100, 101):
            shapes.append(outline.replace("~99~", f"~{layer}~", 1).replace("~solid~", "~cutout~", 1))
        result = self.convert(part)
        self.assertFalse(result.blockers)
        footprint = self.read_pcblib(result).footprints[0]
        self.assertEqual(sum(p.layer == altium.PcbLayer.TOP for p in footprint.regions), 1)
        self.assertEqual(sum(p.layer == altium.PcbLayer.MECHANICAL_1 for p in footprint.regions), 1)
        self.assertEqual(len(footprint.pads), 2)
        for layer in (99, 100, 101):
            self.assertTrue(any("cutout" in warning.lower() and str(layer) in warning for warning in result.warnings))

    def test_all_eight_thermal_vias_survive_native_binary_readback(self):
        part = fixture_part("C527477")
        result = self.convert(part, embed_3d=False)
        self.assertFalse(result.blockers)
        self.assertEqual((result.pin_count, result.pad_count), (21, 21))
        symbol = self.read_schlib(result).symbols[0]
        footprint = self.read_pcblib(result).footprints[0]
        self.assertEqual({str(p.designator) for p in symbol.pins}, {str(p.designator) for p in footprint.pads})
        self.assertIn("21", {p.designator for p in footprint.pads})
        source = [s.split("~") for s in part.footprint_data["shape"] if s.startswith("VIA~")]
        vias = [p for p in footprint.primitives if isinstance(p, altium.AltiumPcbVia)]
        self.assertEqual(len(vias), 8)
        for index, (via, record) in enumerate(zip(vias, source)):
            self.assertEqual(record[3:], ["2.4", "", "0.6", f"gge{1102 + 4 * index}", "0"])
            self.assertEqual((via.diameter_mils, via.hole_size_mils), (24.0, 12.0))
            x, y = xy(record[1:3], footprint_origin(part))
            self.assertAlmostEqual(via.x_mils, x, places=4)
            self.assertAlmostEqual(via.y_mils, y, places=4)
        self.assertNotIn(altium.PcbLayer.MECHANICAL_13, {p.layer for p in footprint.primitives})

    def test_via_rejects_nonfinite_and_impossible_drill_sizes(self):
        for diameter, radius in (("0", "0.6"), ("NaN", "0.6"), ("2.4", "Inf"),
                                 ("2.4", "-0.6"), ("2.4", "1.2"), ("2.4", "2")):
            with self.subTest(diameter=diameter, radius=radius):
                part = fixture_part("C14663")
                part.footprint_data["shape"].append(f"VIA~4000~3000~{diameter}~~{radius}~invalid~0")
                result = self.convert(part, embed_3d=False)
                self.assertTrue(any("VIA" in b for b in result.blockers))

    def test_real_rect_outline_retains_all_four_sides_as_native_tracks(self):
        part = fixture_part("C54110342")
        record, = [s for s in part.footprint_data["shape"] if s.startswith("RECT~")]
        self.assertEqual(record.split("~"), [
            "RECT", "3994.685", "2995.473", "10.63", "9.055", "3", "gge1114", "0",
            "0.598424", "none", "", "", "",
        ])
        result = self.convert(part, embed_3d=False)
        self.assertFalse(result.blockers)
        self.assertEqual((result.pin_count, result.pad_count), (4, 4))
        footprint = self.read_pcblib(result).footprints[0]
        part.footprint_data["shape"].remove(record)
        control = self.read_pcblib(self.convert(part, embed_3d=False), "without-rect").footprints[0]
        baseline = [t.serialize_to_binary() for t in control.tracks]
        tracks = [t for t in footprint.tracks if t.serialize_to_binary() not in baseline]
        self.assertEqual(len(tracks), 4)
        corners = [xy(point, footprint_origin(part)) for point in [
            (3994.685, 2995.473), (4005.315, 2995.473),
            (4005.315, 3004.528), (3994.685, 3004.528),
        ]]
        for track, start, end in zip(tracks, corners, corners[1:] + corners[:1]):
            self.assertEqual(track.layer, altium.PcbLayer.TOP_OVERLAY)
            self.assertAlmostEqual(track.width_mils, 5.98424, places=4)
            for got, want in zip((track.start_x_mils, track.start_y_mils, track.end_x_mils, track.end_y_mils),
                                 (*start, *end)):
                self.assertAlmostEqual(got, want, places=4)
        self.assertFalse(any(r.layer == altium.PcbLayer.TOP_OVERLAY for r in footprint.regions))

    def test_filled_rect_creates_copper_region_and_discards_layer_99_projection(self):
        part = fixture_part("C14663")
        shapes = part.footprint_data["shape"]
        shapes.extend([
            "RECT~4000~3000~10~5~1~solid_copper~0~0~solid~~~",
            "RECT~4000~3000~10~5~99~body_projection~0~0~#FF0000~~~",
            "RECT~4000~3000~10~5~4~filled_with_stroke~0~0.75~#FF0000~~~",
        ])
        result = self.convert(part, embed_3d=False)
        self.assertFalse(result.blockers)
        footprint = self.read_pcblib(result).footprints[0]
        region, = [r for r in footprint.regions if r.layer == altium.PcbLayer.TOP]
        self.assertEqual({(p.x_mils, p.y_mils) for p in region.outline_vertices},
                         {(0, 0), (100, 0), (100, -50), (0, -50)})
        self.assertFalse(any(r.layer == altium.PcbLayer.MECHANICAL_1 for r in footprint.regions))
        self.assertEqual(sum(r.layer == altium.PcbLayer.BOTTOM_OVERLAY for r in footprint.regions), 1)
        self.assertEqual(sum(t.layer == altium.PcbLayer.BOTTOM_OVERLAY and t.width_mils == 7.5
                             for t in footprint.tracks), 4)

    def test_bad_rect_width_height_or_corner_radius_blocks_conversion(self):
        for width, height, radius in (("0", "5", ""), ("10", "-5", ""), ("Inf", "5", ""),
                                      ("10", "5", "1")):
            with self.subTest(width=width, height=height, radius=radius):
                part = fixture_part("C14663")
                part.footprint_data["shape"].append(f"RECT~4000~3000~{width}~{height}~3~bad~0~1~none~~~~{radius}")
                self.assertTrue(any("RECT" in b for b in self.convert(part).blockers))

    def test_footprint_text_honors_visibility_and_legacy_mirror(self):
        part = fixture_part("C14663")
        part.footprint_data["shape"].extend([
            "TEXT~L~3998~3000~0.6~0~1~3~~4~MIRRORED~~~id1~0",
            "TEXT~L~3998~3001~0.6~0~1~3~~4~HIDDEN~~none~id2~0",
        ])
        result = self.convert(part)
        self.assertFalse(result.blockers)
        footprint = self.read_pcblib(result).footprints[0]
        self.assertNotIn("HIDDEN", [text.text_content for text in footprint.texts])
        mirrored = next(text for text in footprint.texts if text.text_content == "MIRRORED")
        self.assertTrue(mirrored.is_mirrored)

    def test_polygon_pad_plated_slot_and_unplated_hole_survive_roundtrip(self):
        part = fixture_part("C14663")
        source = part.footprint_data["shape"]
        source[:] = [s for s in source if not s.startswith("PAD~")]
        source.extend([
            "PAD~POLYGON~3997~3000~3~3~1~~1~0~3996 2999 3998 2999 3998 3001 3996 3001~0~custom~0~~Y~0",
            "PAD~OVAL~4003~3000~6~4~11~~2~1~~90~slot~4~4002 3000 4004 3000~Y~0",
            "HOLE~4000~3007~3~mount_hole~0",
        ])
        result = self.convert(part, embed_3d=False)
        self.assertFalse(result.blockers)
        footprint = self.read_pcblib(result).footprints[0]
        pads = {p.designator: p for p in footprint.pads}
        self.assertEqual(set(pads), {"1", "2", ""})
        polygon = pads["1"].custom_shape
        self.assertIsNotNone(polygon)
        self.assertIsNotNone(polygon.get_layer_shape(int(altium.PcbLayer.TOP)))
        slot = pads["2"]
        self.assertTrue(slot.is_plated)
        self.assertEqual((slot.hole_shape, slot.slot_size, slot.hole_size), (2, 400_000, 200_000))
        self.assertEqual(slot.rotation, -90)
        self.assertEqual((slot.rotation + slot.slot_rotation) % 180, 0)
        hole = pads[""]
        self.assertFalse(hole.is_plated)
        # EasyEDA HOLE field 3 is radius in 10-mil units -> diameter = 3 * 20 = 60 mil = 600_000 internal units.
        self.assertEqual(hole.hole_size, 600_000)
        self.assertEqual(hole.top_width, 600_000)
        self.assertEqual(hole.top_height, 600_000)
        self.assertEqual(hole.layer, altium.PcbLayer.MULTI_LAYER)

    def test_c55223571_locating_holes_preserve_full_diameter_not_radius(self):
        part = fixture_part("C55223571", include_3d=False)
        result = self.convert(part, embed_3d=False)
        self.assertEqual(result.blockers, [])
        footprint = self.read_pcblib(result).footprints[0]
        npth_holes = [pad for pad in footprint.pads if not pad.designator and not pad.is_plated]
        self.assertEqual(len(npth_holes), 2)
        for hole in npth_holes:
            diameter_mm = hole.hole_size * COORD_MM
            self.assertAlmostEqual(diameter_mm, 0.650, places=3)
            self.assertEqual(hole.top_width, hole.hole_size)
            self.assertEqual(hole.top_height, hole.hole_size)

    def test_invalid_hole_radius_blocks_conversion(self):
        for bad in ("0", "-1.2", "nan", "inf"):
            with self.subTest(radius=bad):
                part = fixture_part("C14663", include_3d=False)
                part.footprint_data["shape"].append(f"HOLE~4000~3007~{bad}~bad_hole~0")
                result = self.convert(part, embed_3d=False)
                self.assertTrue(any("Hole requires a positive finite radius" in b for b in result.blockers))


class DocumentRoundedRegionChecks(NativeLibraryChecks):
    def setUp(self):
        super().setUp()
        self.part = fixture_part("C30170178")
        self.origin = footprint_origin(self.part)
        self.curves = [s.split("~") for s in self.part.footprint_data["shape"] if s.startswith("SOLIDREGION~12~")]

    @staticmethod
    def signed_distance(point, tracks):
        return min(segment_distance(point, start, end) - width / 2 for start, end, width in tracks)

    def test_source_boundaries_and_interiors_match_exact_track_unions(self):
        self.assertEqual(len(self.curves), 3)
        for region, expected_count in zip(self.curves, (3, 1, 1)):
            tracks = document_rounded_tracks(region[3], self.origin)
            boundary = source_boundary(region[3], self.origin)
            self.assertEqual(len(tracks), expected_count)
            # Check the square inner corners of the U and both round caps.
            for point in boundary:
                self.assertAlmostEqual(self.signed_distance(point, tracks), 0, places=6)
            xmin, xmax = min(p[0] for p in boundary), max(p[0] for p in boundary)
            ymin, ymax = min(p[1] for p in boundary), max(p[1] for p in boundary)
            # Winding classification detects filled U interiors and reversed endcaps.
            for ix in range(80):
                for iy in range(80):
                    point = (xmin - 1 + (xmax - xmin + 2) * (ix + 0.31) / 80,
                             ymin - 1 + (ymax - ymin + 2) * (iy + 0.73) / 80)
                    signed = self.signed_distance(point, tracks)
                    if abs(signed) > 0.02:
                        self.assertEqual(inside_polygon(point, boundary), signed < 0)

    def test_invalid_curves_are_not_approximately_converted(self):
        u, vertical, horizontal = [fields[3] for fields in self.curves]
        cases = [
            u.replace("3035.122", "3035.222", 1),
            u.replace("0.5 0.5", "0.5 0.6", 1),
            u.replace("0 0 1", "0 1 1", 1),
            vertical.replace("0 0 1", "0 0 0"),
            horizontal.replace("A0.5,0.5", "A0.5,0.6", 1),
            horizontal.replace("Z", ""),
            horizontal + " M 0 0",
            horizontal.replace("M", "m", 1),
            horizontal.replace("L", "C", 1),
        ]
        for value in cases:
            with self.subTest(path=value), self.assertRaises(ValueError):
                document_rounded_tracks(value, self.origin)

    def test_binary_readback_preserves_pads_and_records_no_model(self):
        original = tuple(self.part.footprint_data["shape"])
        result = self.convert(self.part)
        self.assertFalse(result.blockers)
        self.assertEqual(result.embedded_model_count, 0)
        self.assertTrue(any("STEP" in warning and "no" in warning.lower() for warning in result.warnings))
        self.assertFalse(any("STEP retained" in w or "candidate placements" in w or "OpenCascade" in w
                             for w in result.warnings))
        library = self.read_pcblib(result)
        footprint = library.footprints[0]
        self.assertFalse(library.embedded_model_summaries())
        self.assertFalse(footprint.component_bodies)
        tracks = [t for t in footprint.tracks if t.layer == altium.PcbLayer.MECHANICAL_1]
        self.assertEqual(len(tracks), 5)
        expected = [t for region in self.curves for t in document_rounded_tracks(region[3], self.origin)]
        for actual, (start, end, width) in zip(tracks, expected):
            for got, want in zip((actual.start_x_mils, actual.start_y_mils,
                                  actual.end_x_mils, actual.end_y_mils, actual.width_mils),
                                 (*start, *end, width)):
                self.assertAlmostEqual(got, want, places=4)
        self.assertEqual(tuple(self.part.footprint_data["shape"]), original)

        self.part.footprint_data["shape"] = [s for s in original if not s.startswith("SOLIDREGION~12~")]
        control = self.read_pcblib(self.convert(self.part), "control").footprints[0]
        for kind in ("pads", "arcs", "regions", "fills", "texts"):
            self.assertEqual([p.serialize_to_binary() for p in getattr(footprint, kind)],
                             [p.serialize_to_binary() for p in getattr(control, kind)], kind)
        self.assertEqual([t.serialize_to_binary() for t in footprint.tracks if t not in tracks],
                         [t.serialize_to_binary() for t in control.tracks])

    def test_same_curves_on_copper_still_block(self):
        self.part.footprint_data["shape"] = [
            s.replace("SOLIDREGION~12~", "SOLIDREGION~1~", 1) for s in self.part.footprint_data["shape"]
        ]
        result = self.convert(self.part)
        self.assertEqual(sum("unsupported SVG path" in b for b in result.blockers), 3)


class FilledSilkscreenChecks(NativeLibraryChecks):
    SOURCE_PATH = ("M 3979.0547 2997.751 A 0.6969 0.6969 0 1 1 3980.4484 2997.751 "
                   "A 0.6969 0.6969 0 1 1 3979.0547 2997.751 Z")

    def test_original_arc_boundary_is_preserved_without_single_circle_rounding(self):
        disks = filled_arc_disks(self.SOURCE_PATH, (3978.2515, 2993.751))
        self.assertEqual(len(disks), 2)
        for center, radius in disks:
            for endpoint in ((8.032, -40), (21.969, -40)):
                self.assertAlmostEqual(math.dist(center, endpoint), radius, places=6)
        self.assertAlmostEqual(math.dist(disks[0][0], disks[1][0]), 0.1669580785, places=6)

    def test_elliptical_and_minor_arcs_remain_blocked(self):
        for path in (self.SOURCE_PATH.replace("0.6969 0.6969", "0.6969 0.8"),
                     self.SOURCE_PATH.replace("0 1 1", "0 0 1")):
            with self.subTest(path=path), self.assertRaises(ValueError):
                filled_arc_disks(path, (0, 0))

    def test_circular_arc_and_filled_arc_disks_accept_scientific_notation(self):
        center, radius, start, end = circular_arc("M 1e-5 0 A 1E1 1e+1 0 0 1 10 10", (0, 0))
        self.assertAlmostEqual(radius, 100.0, places=4)
        self.assertTrue(all(math.isfinite(v) for v in (*center, start, end)))

        sci_disks_explicit = (
            "M 1e-5 0 A 1e0 1E0 0 1 1 2 0 A 1e0 1e0 0 1 1 1e-5 0 Z"
        )
        sci_disks_implicit = (
            "M 1e-5 0 A 1e0 1E0 0 1 1 2 0 1e0 1e0 0 1 1 1e-5 0 z"
        )
        for path in (sci_disks_explicit, sci_disks_implicit):
            with self.subTest(path=path):
                disks = filled_arc_disks(path, (0, 0))
                self.assertEqual(len(disks), 2)
                for _, r in disks:
                    self.assertAlmostEqual(r, 10.0, places=3)

        with self.assertRaises(ValueError):
            circular_arc("M 1 2 e A 10 10 0 0 1 10 10", (0, 0))
        with self.assertRaises(ValueError):
            filled_arc_disks("M 1 2 e A 1 1 0 1 1 2 0 A 1 1 0 1 1 1 2 Z", (0, 0))

    def test_real_part_readback_and_copper_scope(self):
        part = fixture_part("C79313")
        result = self.convert(part, embed_3d=False)
        self.assertFalse(result.blockers)
        footprint = self.read_pcblib(result).footprints[0]
        disks = [arc for arc in footprint.arcs if arc.layer == altium.PcbLayer.TOP_OVERLAY]
        self.assertEqual(len(disks), 2)
        self.assertEqual({str(p.designator) for p in footprint.pads}, {"1", "2", "3", "4", "5"})
        for disk in disks:
            self.assertAlmostEqual(disk.radius_mils, 3.4845, places=4)
            self.assertAlmostEqual(disk.width_mils, 6.969, places=4)
        part.footprint_data["shape"] = [
            s.replace("SOLIDREGION~3~", "SOLIDREGION~1~", 1) if "gge216" in s else s
            for s in part.footprint_data["shape"]
        ]
        self.assertTrue(any("unsupported SVG" in b for b in self.convert(part, embed_3d=False).blockers))


class SymbolColorChecks(NativeLibraryChecks):
    def test_custom_profile_applies_font_and_text_color_through_binary_save(self):
        self.assertEqual(load_style_profile(), DEFAULT_STYLE_PROFILE)
        path = self.output / "style.json"
        path.write_text(json.dumps({
            "font_family": "Arial", "pin_font_size_pt": 12, "blue_text_replacement": "#224466",
        }), encoding="utf-8")
        symbol, result, library = self.convert_symbol("C6186", style_profile=load_style_profile(path))
        self.assertFalse(result.blockers)
        pin = next(pin for pin in symbol.pins if pin.designator == "2")
        self.assertEqual(pin.color, 136)
        self.assertEqual(pin.name_settings.color, 0x664422)
        font = library.font_manager.get_font_info(pin.name_settings.font_id)
        self.assertEqual((font["name"], font["size"]), ("Arial", 12))

    def test_invalid_style_configuration_is_rejected(self):
        path = self.output / "style.json"
        for profile in ([], {"pin_font_size_pt": -1}, {"font_family": " "}, {"blue_text_colors": ["#00F"]},
                        {"blue_text_replacement": "black"}, {"graphics_and_pin_line_colors": "replace"}):
            with self.subTest(profile=profile):
                path.write_text(json.dumps(profile), encoding="utf-8")
                with self.assertRaises(ValueError):
                    load_style_profile(path)

    def test_css_rgb_and_ad_byte_order(self):
        self.assertEqual(int(source_color("#800")), 136)
        self.assertEqual(int(source_color("#0000FF")), 16711680)
        self.assertEqual(int(source_color("rgb(0,255,0)")), 65280)
        self.assertIsNone(source_color("none"))
        with self.assertRaises(ValueError):
            source_color("invalid-color")

    def test_only_blue_text_changes_while_red_black_and_pin_lines_survive(self):
        symbol, result, library = self.convert_symbol("C6186")
        self.assertFalse(result.blockers)
        pins = {p.designator: p for p in symbol.pins}
        self.assertEqual(pins["1"].color, 0)
        self.assertEqual(pins["2"].color, 136)
        self.assertEqual(pins["1"].name_settings.color, 0)
        self.assertEqual(pins["2"].name_settings.color, 136)
        self.assertEqual(pins["2"].designator_settings.color, 136)
        rendered = library.to_svg()
        svg, = next(iter(rendered.values())).values()
        self.assertIn("#880000", svg)
        self.assertNotIn("#0000FF", svg)
        self.assertEqual([p.suffix for p in self.output.iterdir()], [".SchLib"])
        bmi, result, library = self.convert_symbol("C194919")
        self.assertFalse(result.blockers)
        bmi_pins = {p.designator: p for p in bmi.pins}
        for number, color in (("1", 136), ("3", 255), ("4", 0), ("6", 0)):
            self.assertEqual(bmi_pins[number].name_settings.color, color)
            self.assertEqual(bmi_pins[number].designator_settings.color, color)
        for pin in bmi.pins:
            for settings in (pin.name_settings, pin.designator_settings):
                font = library.font_manager.get_font_info(settings.font_id)
                self.assertEqual((font["name"], font["size"]), ("Times New Roman", 10))

    def test_shape_fill_and_annotation_size_survive_save(self):
        extra = [
            "R~50~0~~~10~10~#FF0000~1~0~#00FF00~test1~0",
            "E~70~0~3~2~#0000FF~1~0~#880000~test2~0",
            "C~90~0~3~#800~1~0~#00FF00~test3~0",
            "PG~100 0 110 0 105 10~#0000FF~1~0~#00FF00~test4~0",
            "T~L~120~0~0~#008800~~9pt~normal~normal~~comment~GREEN NOTE~1~start~test5~0",
            "T~L~130~0~0~#000080~~11pt~normal~normal~~comment~NAVY NOTE~1~start~test6~0",
            "T~L~150~0~0~#0000FF~~13pt~normal~normal~~comment~BLUE NOTE~1~start~test7~0",
        ]
        symbol, result, library = self.convert_symbol("C14663", extra)
        self.assertFalse(result.blockers)
        objects = symbol.objects
        rectangle = next(o for o in objects if type(o).__name__ == "AltiumSchRectangle")
        self.assertEqual((rectangle.color, rectangle.area_color), (255, 65280))
        ellipses = [o for o in objects if type(o).__name__ == "AltiumSchEllipse"]
        self.assertEqual([(o.color, o.area_color) for o in ellipses], [(16711680, 136), (136, 65280)])
        polygon = next(o for o in objects if type(o).__name__ == "AltiumSchPolygon")
        self.assertEqual((polygon.color, polygon.area_color), (16711680, 65280))
        labels = {o.text: o for o in objects if type(o).__name__ == "AltiumSchLabel"}
        for name, color, size in (("GREEN NOTE", 34816, 9), ("NAVY NOTE", 136, 11), ("BLUE NOTE", 136, 13)):
            label = labels[name]
            self.assertEqual(label.color, color)
            font = library.font_manager.get_font_info(label.font_id)
            self.assertEqual((font["name"], font["size"]), ("Times New Roman", size))
        unstyled, result, library = self.convert_symbol("C14663", extra, restyle=False)
        self.assertFalse(result.blockers)
        label = next(o for o in unstyled.objects if getattr(o, "text", "") == "BLUE NOTE")
        self.assertEqual(label.color, 16711680)
        self.assertEqual(library.font_manager.get_font_info(label.font_id)["size"], 13)


class SymbolFidelityChecks(NativeLibraryChecks):
    def test_native_round_corners_and_pin_one_dot_belong_to_unit(self):
        s, result, _ = self.convert_symbol("C194919")
        self.assertFalse(result.blockers)
        self.assertEqual(len(s.pins), 16)
        rectangle = next(o for o in s.objects if type(o).__name__ == "AltiumSchRoundedRectangle")
        self.assertEqual((rectangle.corner_x_radius_mils, rectangle.corner_y_radius_mils), (20, 20))
        self.assertFalse(rectangle.is_solid)
        dot = next(o for o in s.objects if type(o).__name__ == "AltiumSchEllipse")
        self.assertEqual((dot.radius_mils, dot.secondary_radius_mils), (15, 15))
        self.assertEqual((dot.location_mils.x_mils, dot.location_mils.y_mils), (-725, 725))
        self.assertTrue(dot.is_solid)
        self.assertEqual(dot.area_color, 136)
        for obj in [rectangle, dot, *s.pins]:
            self.assertEqual(obj.owner_part_id, 1)
        part = fixture_part("C194919")
        self.assertEqual(sum(row["status"] == "converted" for row in self.import_symbol(part).coverage), 18)

    @staticmethod
    def import_symbol(part):
        library = altium.AltiumSchLib()
        symbol = library.add_symbol(part.lcsc)
        origin = tuple(float(part.symbol_data["head"][axis]) for axis in ("x", "y"))
        return SymbolImporter(symbol, origin).run(part.symbol_data["shape"])

    def test_fractional_rectangles_are_not_rounded_to_integer_mils(self):
        shape = "R~50.125~.125~.625~.375~10.25~10.5~#880000~1~0~none~fractional~0"
        s, result, _ = self.convert_symbol("C14663", [shape])
        self.assertFalse(result.blockers)
        rectangle = next(o for o in s.objects if type(o).__name__ == "AltiumSchRoundedRectangle")
        self.assertEqual(rectangle.location_mils.x_mils, 501.25)
        self.assertEqual((rectangle.corner_x_radius_mils, rectangle.corner_y_radius_mils), (6.25, 3.75))

    def test_generated_labels_stay_above_source_envelope(self):
        s, result, _ = self.convert_symbol("C194919")
        self.assertFalse(result.blockers)
        data = fixture_part("C194919").symbol_data
        top = (data["head"]["y"] - data["BBox"]["y"]) * 10
        designator, = s.designators
        comment = next(p for p in s.parameters if p.name == "Comment")
        self.assertGreater(comment.location_mils.y_mils, top)
        self.assertGreater(designator.location_mils.y_mils, comment.location_mils.y_mils + 150)

    def test_inductor_keeps_all_four_native_arcs(self):
        s, result, _ = self.convert_symbol("C3911470")
        self.assertFalse(result.blockers)
        arcs = [o for o in s.objects if type(o).__name__ == "AltiumSchArc"]
        self.assertEqual(len(arcs), 4)
        self.assertTrue(all(o.owner_part_id == 1 for o in arcs))
        self.assertEqual(sum(row["status"] == "converted" for row in self.import_symbol(fixture_part("C3911470")).coverage), 6)

    def test_beziers_and_quadratics_are_native_curves(self):
        shape = "PT~M 50 0 C 55 5 60 -5 65 0 Q 70 10 75 0~#008800~1~0~none~curve~0"
        s, result, _ = self.convert_symbol("C14663", [shape])
        self.assertFalse(result.blockers)
        self.assertEqual(sum(type(o).__name__ == "AltiumSchBezier" for o in s.objects), 2)
        segments = svg_segments("M 0 0 q 3 6 6 0 t 6 0")
        self.assertEqual(segments[1], ("C", (0.0, 0.0), (2.0, 4.0), (4.0, 4.0), (6.0, 0.0)))
        self.assertEqual(segments[2][-1], (12.0, 0.0))

    def test_arc_endpoint_conversion_both_sweeps(self):
        for sweep in (0, 1):
            with self.subTest(sweep=sweep):
                segment = svg_segments(f"M 4 0 A 4 2 0 0 {sweep} 0 2")[-1]
                center, rx, ry, start, end = ellipse_arc(segment, (0, 0))
                endpoints = [(center[0] + rx * math.cos(math.radians(a)),
                              center[1] + ry * math.sin(math.radians(a))) for a in (start, end)]
                expected = [(40, 0), (0, -20)] if sweep == 0 else [(0, -20), (40, 0)]
                for actual, target in zip(endpoints, expected):
                    self.assertLess(math.dist(actual, target), 1e-8)

    def test_elliptical_arc_is_a_native_primitive_with_exact_stroke_width(self):
        shape = "PT~M 54 0 A 4 2 0 0 0 50 2~#008800~3~0~none~ellipse_arc~0"
        symbol, result, _ = self.convert_symbol("C14663", [shape])
        self.assertFalse(result.blockers)
        arc, = [obj for obj in symbol.objects if type(obj).__name__ == "AltiumSchEllipticalArc"]
        self.assertEqual((arc.radius_mils, arc.secondary_radius_mils), (40, 20))
        self.assertEqual(arc.line_width, altium.LineWidth.MEDIUM)
        self.assertEqual(arc.color, 34816)
        self.assertEqual(arc.owner_part_id, 1)

    def test_pin_inversion_and_clock_graphics_are_retained(self):
        part = fixture_part("C14663")
        data = part.symbol_data
        index = next(i for i, x in enumerate(data["shape"]) if x.startswith("P~"))
        sections = data["shape"][index].split("^^")
        sections[5] = "1~-7~0"
        sections[6] = "1~M -10 -3 L -7 0 L -10 3"
        data["shape"][index] = "^^".join(sections)
        result = self.convert(part)
        self.assertFalse(result.blockers)
        s = self.read_schlib(result).symbols[0]
        inversion, = [o for o in s.objects if type(o).__name__ == "AltiumSchEllipse"]
        self.assertEqual((inversion.radius_mils, inversion.secondary_radius_mils), (30, 30))
        row = self.import_symbol(part).coverage[index]
        self.assertIn("AltiumSchEllipse", row["native_types"])
        self.assertIn("AltiumSchPolyline", row["native_types"])

    def test_hidden_pin_preserves_electrical_pin_and_hides_detached_graphics(self):
        part = fixture_part("C14663")
        data = part.symbol_data
        index = next(i for i, shape in enumerate(data["shape"]) if shape.startswith("P~"))
        sections = data["shape"][index].split("^^")
        fields = sections[0].split("~")
        fields[1] = ""
        sections[0] = "~".join(fields)
        sections[5] = "1~-7~0"
        sections[6] = "1~M -10 -3 L -7 0 L -10 3"
        data["shape"][index] = "^^".join(sections)
        result = self.convert(part)
        self.assertFalse(result.blockers)
        symbol = self.read_schlib(result).symbols[0]
        self.assertEqual(len(symbol.pins), 2)
        self.assertEqual(sum(pin.is_hidden for pin in symbol.pins), 1)
        self.assertEqual(self.import_symbol(part).coverage[index]["native_types"], ["AltiumSchPin"])

    def test_unrepresentable_element_is_blocked_with_source_index(self):
        part = fixture_part("C14663")
        shape = "PT~M 50 0 Q 60 10 70 0 Z~#880000~1~0~#880000~filled_curve~0"
        index = len(part.symbol_data["shape"])
        part.symbol_data["shape"].append(shape)
        result = self.convert(part)
        blocker, = result.blockers
        self.assertIn(f"Symbol element {index}", blocker)
        self.assertIn("Filled curved path", blocker)
        rows = self.import_symbol(part).coverage
        self.assertEqual(sum(row["status"] == "blocked" for row in rows), 1)
        self.assertEqual(rows[-1]["status"], "blocked")

    def test_non_enum_stroke_width_maps_with_warning_and_negative_blocks(self):
        part = fixture_part("C14663")
        part.symbol_data["shape"].append("PL~50 0 60 0~#880000~2~0~none~width~0")
        result = self.convert(part)
        self.assertEqual(result.blockers, [])
        self.assertTrue(any("stroke width 2" in w.lower() for w in result.warnings))

        bad = fixture_part("C14663")
        bad.symbol_data["shape"].append("PL~50 0 60 0~#880000~-1~0~none~bad_width~0")
        bad_result = self.convert(bad)
        self.assertTrue(any("Stroke width" in b for b in bad_result.blockers))

    def test_fractional_font_size_rounds_with_warning_instead_of_blocking(self):
        part = fixture_part("C14663")
        part.symbol_data["shape"].append(
            "T~L~50~0~0~#880000~~5.5pt~normal~normal~~comment~SMALL~1~start~frac~0"
        )
        result = self.convert(part)
        self.assertEqual(result.blockers, [])
        self.assertTrue(any("5.5pt" in w and "6pt" in w for w in result.warnings))

    def test_malaz_capsule_on_paste_layer_converts_exact_track_while_copper_blocks(self):
        capsule = (
            "SOLIDREGION~5~~M 4023.4055 2994.9296 A 2.9528 2.9528 0 0 1 4029.311 2994.9296 "
            "L 4029.311 3002.0157 A 2.9528 2.9528 0 0 1 4023.4055 3002.0157 Z ~solid~hdmi_paste~~~~0"
        )
        part = fixture_part("C14663", include_3d=False)
        part.footprint_data["shape"].append(capsule)
        result = self.convert(part, embed_3d=False)
        self.assertEqual(result.blockers, [])
        fp = self.read_pcblib(result).footprints[0]
        paste_tracks = [t for t in fp.tracks if int(t.layer) == int(altium.PcbLayer.TOP_PASTE)]
        self.assertEqual(len(paste_tracks), 1)
        self.assertAlmostEqual(paste_tracks[0].width_mils, 59.056, places=2)

        copper_part = fixture_part("C14663", include_3d=False)
        copper_part.footprint_data["shape"].append(capsule.replace("SOLIDREGION~5~", "SOLIDREGION~1~", 1))
        copper_res = self.convert(copper_part, embed_3d=False)
        self.assertTrue(copper_res.blockers)

    def test_multi_unit_subparts_create_native_multipart_symbol(self):
        base = fixture_part("C14663", include_3d=False)
        pins = [s for s in base.symbol_data["shape"] if s.startswith("P~")]
        self.assertEqual(len(pins), 2)
        base.subparts = [
            {"head": dict(base.symbol_data["head"]), "shape": [pins[0]]},
            {"head": dict(base.symbol_data["head"]), "shape": [pins[1]]},
        ]
        base.symbol_data = {"head": dict(base.symbol_data["head"]), "shape": []}
        result = self.convert(base, embed_3d=False)
        self.assertEqual(result.blockers, [])
        sym = self.read_schlib(result).symbols[0]
        self.assertEqual(sym.part_count, 2)
        self.assertEqual(sorted(p.owner_part_id for p in sym.pins), [1, 2])

    def test_oblique_rect_pad_self_verifies_rotation_against_source_corners(self):
        part = fixture_part("C14663", include_3d=False)
        origin = footprint_origin(part)
        # Construct an oblique 45-degree pad with exact ground-truth corners matching +45 in AD (Y-up)
        cx, cy = origin[0], origin[1]
        w, h = 4.0, 2.0  # EasyEDA 10-mil units
        # In EasyEDA Y-down, corners rotated +45 in AD Y-up correspond to -45 in Y-down
        rad = math.radians(-45)
        ca, sa = math.cos(rad), math.sin(rad)
        pts = [
            f"{cx + ca * lx - sa * ly:.4f} {cy + sa * lx + ca * ly:.4f}"
            for lx, ly in ((-w / 2, -h / 2), (w / 2, -h / 2), (w / 2, h / 2), (-w / 2, h / 2))
        ]
        part.footprint_data["shape"] = [
            s for s in part.footprint_data["shape"] if not s.startswith("PAD~")
        ] + [
            f"PAD~RECT~{cx}~{cy}~{w}~{h}~1~~1~0~{' '.join(pts)}~45~rot1~0~~Y~0",
            f"PAD~RECT~{cx + 10}~{cy}~{w}~{h}~1~~2~0~~0~rot2~0~~Y~0",
        ]
        result = self.convert(part, embed_3d=False)
        self.assertEqual(result.blockers, [])
        fp = self.read_pcblib(result).footprints[0]
        pad1 = next(p for p in fp.pads if p.designator == "1")
        self.assertAlmostEqual(pad1.rotation % 180, 45.0, places=3)

    def test_c9900222726_implicit_commands_u_stroke_converts_as_exact_tracks_no_approx(self):
        # Exact SOLIDREGION~12~ path from LCSC C9900222726 (XT30PW-M36) with omitted repeated A and L
        path = (
            "M 3983.2364 2981.635 A 0.5 0.5 0 0 1 3982.7364 2982.135 "
            "L 3941.7916 2982.135 A 0.5 0.5 0 0 1 3941.2916 2981.635 "
            "L 3941.2916 2944.2335 A 0.5 0.5 0 0 1 3941.7916 2943.7335 0.5 0.5 0 0 1 3942.2916 2944.2335 "
            "L 3942.2916 2981.135 3982.2364 2981.135 3982.2364 2944.2335 "
            "A 0.5 0.5 0 0 1 3982.7364 2943.7335 0.5 0.5 0 0 1 3983.2364 2944.2335 "
            "L 3983.2364 2981.635 Z"
        )
        part = fixture_part("C14663", include_3d=False)
        part.footprint_data["shape"].append(f"SOLIDREGION~12~~{path}~solid~xt30_implicit~~~~0")
        result = self.convert(part, embed_3d=False)
        self.assertEqual(result.blockers, [])
        self.assertFalse(any("approximated" in w.lower() for w in result.warnings))
        fp = self.read_pcblib(result).footprints[0]
        m1_tracks = [t for t in fp.tracks if t.layer == altium.PcbLayer.MECHANICAL_1]
        m1_regions = [r for r in fp.regions if r.layer == altium.PcbLayer.MECHANICAL_1]
        self.assertEqual(len(m1_tracks), 3)
        self.assertEqual(len(m1_regions), 0)
        for trk in m1_tracks:
            self.assertAlmostEqual(trk.width_mils, 10.0, places=4)

    def test_c9900178769_merged_180_cap_u_stroke_converts_as_exact_tracks_no_approx(self):
        # Exact SOLIDREGION~12~ path from LCSC C9900178769 (XT30(2+2)) with inner start & 180-deg end-caps
        path = (
            "M 3987.4215 2996.3585 L 3987.4215 3045.3585 L 4047.4215 3045.3585 "
            "L 4047.4215 2996.3585 A0.5,0.5 0 0 1 4048.4215 2996.3585 "
            "L 4048.4215 3045.8585 A0.5,0.5 0 0 1 4047.9215 3046.3585 "
            "L 3986.9215 3046.3585 A0.5,0.5 0 0 1 3986.4215 3045.8585 "
            "L 3986.4215 2996.3585 A0.5,0.5 0 0 1 3987.4215 2996.3585 Z"
        )
        part = fixture_part("C14663", include_3d=False)
        part.footprint_data["shape"].append(f"SOLIDREGION~12~~{path}~solid~xt30_180~~~~0")
        result = self.convert(part, embed_3d=False)
        self.assertEqual(result.blockers, [])
        self.assertFalse(any("approximated" in w.lower() for w in result.warnings))
        fp = self.read_pcblib(result).footprints[0]
        m1_tracks = [t for t in fp.tracks if t.layer == altium.PcbLayer.MECHANICAL_1]
        m1_regions = [r for r in fp.regions if r.layer == altium.PcbLayer.MECHANICAL_1]
        self.assertEqual(len(m1_tracks), 3)
        self.assertEqual(len(m1_regions), 0)

    def test_all_four_u_orientations_and_l_stroke_convert_as_exact_tracks(self):
        # Construct canonical U-stroke (r=0.5, centerline (0,0)-(0,10)-(20,10)-(20,0)) and rotate 0/90/180/270 deg
        r = 0.5
        def build_u(rot_deg: int) -> str:
            rad = math.radians(rot_deg)
            ca, sa = round(math.cos(rad)), round(math.sin(rad))
            def rot(x, y):
                return (ca * x - sa * y, sa * x + ca * y)
            pts = [
                ("M", rot(0.5, 0.0)),
                ("L", rot(0.5, 9.5)),
                ("L", rot(19.5, 9.5)),
                ("L", rot(19.5, 0.0)),
                ("A", rot(20.5, 0.0)),
                ("L", rot(20.5, 10.0)),
                ("A", rot(20.0, 10.5)),
                ("L", rot(0.0, 10.5)),
                ("A", rot(-0.5, 10.0)),
                ("L", rot(-0.5, 0.0)),
                ("A", rot(0.5, 0.0)),
            ]
            chunks = []
            for cmd, (px, py) in pts:
                if cmd == "A":
                    chunks.append(f"A {r} {r} 0 0 1 {px} {py}")
                else:
                    chunks.append(f"{cmd} {px} {py}")
            chunks.append("Z")
            return " ".join(chunks)

        for deg in (0, 90, 180, 270):
            with self.subTest(rotation=deg):
                tracks = document_rounded_tracks(build_u(deg), (0.0, 0.0))
                self.assertEqual(len(tracks), 3)
                for _, _, width in tracks:
                    self.assertAlmostEqual(width, 10.0, places=5)

        # Exact L-stroke: centerline (0,0)->(0,10)->(10,10), r=0.5
        l_path = (
            "M 0.5 0 L 0.5 9.5 L 10 9.5 "
            "A 0.5 0.5 0 0 1 10 10.5 "
            "L 0 10.5 A 0.5 0.5 0 0 1 -0.5 10 "
            "L -0.5 0 A 0.5 0.5 0 0 1 0.5 0 Z"
        )
        l_tracks = document_rounded_tracks(l_path, (0.0, 0.0))
        self.assertEqual(len(l_tracks), 2)
        self.assertEqual(l_tracks[0][0], (0.0, 0.0))
        self.assertEqual(l_tracks[0][1], (0.0, -100.0))
        self.assertEqual(l_tracks[1][1], (100.0, -100.0))

    def test_non_copper_arbitrary_curved_regions_fallback_with_chord_accuracy_and_warning(self):
        # Circle R=20 EasyEDA units (5.08 mm) via 2 arcs + cubic Bezier lobe (cannot match exact tracks/disks)
        curved_shape = (
            "M 4020 3000 A 20 20 0 0 1 4000 3020 "
            "C 3990 3020 3980 3010 3980 3000 "
            "L 3980 2990 L 4020 2990 Z"
        )
        for src_layer, expected_layer in (
            (3, altium.PcbLayer.TOP_OVERLAY),
            (5, altium.PcbLayer.TOP_PASTE),
            (7, altium.PcbLayer.TOP_SOLDER),
            (10, altium.PcbLayer.KEEPOUT),
            (12, altium.PcbLayer.MECHANICAL_1),
            (13, altium.PcbLayer.MECHANICAL_15),
        ):
            with self.subTest(src_layer=src_layer):
                part = fixture_part("C14663", include_3d=False)
                part.footprint_data["shape"].append(
                    f"SOLIDREGION~{src_layer}~~{curved_shape}~solid~curved_non_copper~~~~0"
                )
                result = self.convert(part, embed_3d=False)
                self.assertEqual(result.blockers, [])
                self.assertTrue(
                    any("approximated" in w.lower() and "0.01 mm" in w for w in result.warnings),
                    result.warnings,
                )
                fp = self.read_pcblib(result).footprints[0]
                regions = [r for r in fp.regions if int(r.layer) == int(expected_layer)]
                self.assertGreaterEqual(len(regions), 1)

        # Verify mathematical chord error <= 0.01 mm on a pure R=20 (5.08 mm) circle
        circle_path = "M 20 0 A 20 20 0 1 0 -20 0 A 20 20 0 1 0 20 0 Z"
        regs, approx = approximate_svg_solid_regions(circle_path, (0.0, 0.0), max_chord_error_mm=0.01)
        self.assertTrue(approx)
        outer = regs[0][0]
        radius_mm = 20 * 0.254
        for p1, p2 in zip(outer, outer[1:] + outer[:1]):
            mid_r_mm = math.hypot((p1[0] + p2[0]) / 2.0, (p1[1] + p2[1]) / 2.0) * 0.0254
            self.assertLessEqual(abs(radius_mm - mid_r_mm), 0.01 + 1e-6)

    def test_non_copper_multi_subpath_hollow_and_disjoint_regions_preserve_holes(self):
        # 1) Curved hollow ring on silkscreen -> single region with 1 hole + approx warning
        ring_path = (
            "M 4010 3000 A 10 10 0 1 0 3990 3000 A 10 10 0 1 0 4010 3000 Z "
            "M 4005 3000 A 5 5 0 1 1 3995 3000 A 5 5 0 1 1 4005 3000 Z"
        )
        part = fixture_part("C14663", include_3d=False)
        part.footprint_data["shape"].append(f"SOLIDREGION~3~~{ring_path}~solid~ring~~~~0")
        result = self.convert(part, embed_3d=False)
        self.assertEqual(result.blockers, [])
        self.assertTrue(any("1 hole(s)" in w and "approximated" in w.lower() for w in result.warnings))
        fp = self.read_pcblib(result).footprints[0]
        silk_regions = [r for r in fp.regions if r.layer == altium.PcbLayer.TOP_OVERLAY]
        self.assertEqual(len(silk_regions), 1)
        self.assertEqual(silk_regions[0].hole_count, 1)

        # 2) Pure linear hollow frame + disjoint square -> exact (no approximation warning)
        linear_multi = (
            "M 4000 3000 L 4010 3000 L 4010 3010 L 4000 3010 Z "
            "M 4002 3002 L 4008 3002 L 4008 3008 L 4002 3008 Z "
            "M 4020 3000 L 4025 3000 L 4025 3005 L 4020 3005 Z"
        )
        part2 = fixture_part("C14663", include_3d=False)
        part2.footprint_data["shape"].append(f"SOLIDREGION~12~~{linear_multi}~solid~frame~~~~0")
        res2 = self.convert(part2, embed_3d=False)
        self.assertEqual(res2.blockers, [])
        self.assertFalse(any("approximated" in w.lower() for w in res2.warnings))
        fp2 = self.read_pcblib(res2).footprints[0]
        m1_regions = [r for r in fp2.regions if r.layer == altium.PcbLayer.MECHANICAL_1]
        self.assertEqual(len(m1_regions), 2)
        self.assertEqual(sorted(r.hole_count for r in m1_regions), [0, 1])

    def test_copper_curves_npth_cutout_and_unclosed_regions_remain_strictly_blocked(self):
        curved = "M 4000 3000 A 5 5 0 0 1 4010 3000 L 4010 3010 L 4000 3010 Z"
        # Copper layers (Top=1, Bottom=2, Multi=11) must strictly block curves
        for copper_layer in (1, 2, 11):
            with self.subTest(copper_layer=copper_layer):
                part = fixture_part("C14663", include_3d=False)
                part.footprint_data["shape"].append(
                    f"SOLIDREGION~{copper_layer}~~{curved}~solid~bad_copper~~~~0"
                )
                self.assertTrue(self.convert(part, embed_3d=False).blockers)

        # npth board cutout and non-auxiliary cutout must remain strictly blocked
        for layer, kind in ((10, "npth"), (1, "cutout"), (12, "cutout")):
            with self.subTest(layer=layer, kind=kind):
                part = fixture_part("C14663", include_3d=False)
                part.footprint_data["shape"].append(
                    f"SOLIDREGION~{layer}~~M 4000 3000 L 4010 3000 L 4010 3010 L 4000 3010 Z~{kind}~slot~~~~0"
                )
                self.assertTrue(self.convert(part, embed_3d=False).blockers)

        # Unclosed curved non-copper path must block
        open_curve = "M 4000 3000 A 5 5 0 0 1 4010 3000 L 4010 3010"
        part = fixture_part("C14663", include_3d=False)
        part.footprint_data["shape"].append(f"SOLIDREGION~3~~{open_curve}~solid~open~~~~0")
        self.assertTrue(self.convert(part, embed_3d=False).blockers)

    def test_symbol_text_handles_empty_angle_and_14_field_record(self):
        extra = [
            "T~L~50~0~~#880000~~9pt~normal~normal~~comment~EMPTY_ANGLE~1~start~t1~0",
            "T~L~60~0~90~#880000~~9pt~normal~normal~~comment~SHORT14~1",
        ]
        symbol, result, _ = self.convert_symbol("C14663", extra)
        self.assertEqual(result.blockers, [])
        labels = {o.text: o for o in symbol.objects if type(o).__name__ == "AltiumSchLabel"}
        self.assertIn("EMPTY_ANGLE", labels)
        self.assertIn("SHORT14", labels)
        self.assertEqual(labels["EMPTY_ANGLE"].orientation, altium.TextOrientation.DEGREES_0)
        self.assertEqual(labels["SHORT14"].orientation, altium.TextOrientation.DEGREES_270)
        self.assertEqual(labels["SHORT14"].justification, altium.TextJustification.BOTTOM_LEFT)
