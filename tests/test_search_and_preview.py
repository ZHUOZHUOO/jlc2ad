"""Offline tests for online component search, SVG/3D preview, and WebView bridge."""

import gzip
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from jlc2ad.geometry import obj_geometry_from_bytes, step_geometry_from_bytes
from jlc2ad.gui import WorkbenchApi
from jlc2ad.models import FetchedModel
from jlc2ad.preview import preview_part
from jlc2ad.search import search_parts
from test_fixtures import fixture_part, make_step_box


class SearchChecks(unittest.TestCase):
    def test_search_parses_lcsc_filters_invalid_dedupes_and_falls_back(self):
        payload = {
            "success": True,
            "code": 0,
            "result": {
                "facets": {"lcsc": 42},
                "lists": {
                    "lcsc": [
                        {
                            "title": "bmi088",
                            "description": "IMU sensor",
                            "images": ["//img.example.com/bmi088.jpg"],
                            "tags": {
                                "parent_tag": {"name_cn": "传感器"},
                                "child_tag": {"name_cn": "陀螺仪"},
                            },
                            "attributes": {
                                "Supplier Part": "c194919",
                                "Manufacturer Part": "BMI088",
                                "LCSC Part Name": "BMI088 IMU",
                                "Manufacturer": "Bosch",
                                "Supplier Footprint": "LGA-16(3x4.5)",
                                "JLCPCB Part Class": "Extended Part",
                                "3D Model": "38fab8ffe55042b183c7adadb7b89e97",
                                "3D Model Title": "LGA-16",
                                "Datasheet": "https://item.szlcsc.com/datasheet/BMI088/239391.html",
                            },
                        },
                        # Duplicate C-number should be deduplicated
                        {"attributes": {"Supplier Part": "C194919", "Manufacturer Part": "BMI088-DUP"}},
                        # Empty or invalid Supplier Part should be skipped
                        {"attributes": {"Supplier Part": "", "Manufacturer Part": "NO-ID"}},
                        {"attributes": {"Supplier Part": "INVALID", "Manufacturer Part": "BAD-ID"}},
                        # Valid second item without 3D
                        {
                            "title": "XT30",
                            "attributes": {
                                "Supplier Part": "C30170178",
                                "Manufacturer Part": "XT30PW-M36.G.B",
                                "Supplier Footprint": "CONN-TH_XT30",
                                "Datasheet": "javascript:alert(1)",
                            },
                        },
                    ]
                },
            },
        }
        calls = []

        def fake_urlopen(req, *, timeout):
            calls.append(req.full_url)
            if "pro.lceda.cn" in req.full_url:
                raise OSError("primary host unreachable")
            return BytesIO(json.dumps(payload).encode("utf-8"))

        with patch("jlc2ad.search.urlopen", side_effect=fake_urlopen):
            res = search_parts("BMI088", page=1, page_size=10, retries=0)

        self.assertEqual(res.source_host, "pro.easyeda.com")
        self.assertEqual(res.total_count, 42)
        self.assertEqual(len(calls), 2)
        self.assertEqual([item.lcsc for item in res.items], ["C194919", "C30170178"])
        first, second = res.items
        self.assertEqual(first.category, "传感器 / 陀螺仪")
        self.assertEqual(first.image_url, "https://img.example.com/bmi088.jpg")
        self.assertTrue(first.has_3d)
        self.assertEqual(first.model_uuid, "38fab8ffe55042b183c7adadb7b89e97")
        self.assertEqual(second.datasheet_url, "")
        self.assertFalse(second.has_3d)
        self.assertEqual(second.model_uuid, "")

    def test_search_validates_arguments(self):
        for kwargs in (
            {"query": "   "},
            {"query": "R", "page": 0},
            {"query": "R", "page_size": 0},
            {"query": "R", "page_size": 51},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                search_parts(**kwargs)

    def test_search_cleans_literal_null_footprint_and_3d_model(self):
        from jlc2ad.search import _parse_item

        null_item = _parse_item(
            {
                "title": "TEST-PART",
                "attributes": {
                    "Supplier Part": "C14663",
                    "Manufacturer Part": "TEST-PART",
                    "Supplier Footprint": "null",
                    "3D Model": "null",
                },
            }
        )
        self.assertIsNotNone(null_item)
        self.assertEqual(null_item.footprint, "")
        self.assertEqual(null_item.model_uuid, "")
        self.assertFalse(null_item.has_3d)

        invalid_uid_item = _parse_item(
            {
                "title": "TEST-PART-2",
                "attributes": {
                    "Supplier Part": "C6186",
                    "Manufacturer Part": "TEST-PART-2",
                    "Supplier Footprint": "undefined",
                    "3D Model": "not-a-32-char-uuid",
                },
            }
        )
        self.assertIsNotNone(invalid_uid_item)
        self.assertEqual(invalid_uid_item.footprint, "")
        self.assertEqual(invalid_uid_item.model_uuid, "")
        self.assertFalse(invalid_uid_item.has_3d)

    def test_truncated_gzip_is_retried_and_falls_back_in_fetch_and_search(self):
        from jlc2ad.fetch import _download

        payload = {
            "success": True,
            "result": {
                "facets": {"lcsc": 1},
                "lists": {
                    "lcsc": [
                        {
                            "title": "R0603",
                            "attributes": {
                                "Supplier Part": "C25804",
                                "Manufacturer Part": "0603WAF1002T5E",
                            },
                        }
                    ]
                },
            },
        }
        valid_gz = gzip.compress(json.dumps(payload).encode("utf-8"))
        truncated_gz = valid_gz[:-8]

        class GzipResponse(BytesIO):
            headers = {"Content-Encoding": "gzip"}

            def __enter__(self):
                return self

            def __exit__(self, *args):
                self.close()

        # 1) search_parts catches EOFError on truncated gzip and falls back to pro.easyeda.com
        def fake_search_open(req, *, timeout):
            if "pro.lceda.cn" in req.full_url:
                return GzipResponse(truncated_gz)
            return GzipResponse(valid_gz)

        with patch("jlc2ad.search.urlopen", side_effect=fake_search_open):
            res = search_parts("C25804", retries=0)
        self.assertEqual(res.source_host, "pro.easyeda.com")
        self.assertEqual([i.lcsc for i in res.items], ["C25804"])

        # 2) fetch._download retries on truncated gzip EOFError and succeeds on next attempt
        attempts = []

        def fake_fetch_open(req, *, timeout):
            attempts.append(req.full_url)
            if len(attempts) == 1:
                return GzipResponse(truncated_gz)
            return GzipResponse(valid_gz)

        with (
            patch("jlc2ad.fetch.urlopen", side_effect=fake_fetch_open),
            patch("jlc2ad.fetch.time.sleep"),
        ):
            decoded = _download("https://lceda.cn/test", timeout=5, retries=1, decode=json.loads)
        self.assertEqual(len(attempts), 2)
        self.assertTrue(decoded["success"])

        with patch("jlc2ad.fetch.urlopen", side_effect=lambda req, *, timeout: GzipResponse(truncated_gz)):
            with self.assertRaises(RuntimeError):
                _download("https://lceda.cn/test", timeout=5, retries=0, decode=json.loads)


class PreviewChecks(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)

    def test_preview_generates_svgs_layers_and_3d_mesh_without_leftovers(self):
        step = make_step_box(self.root, size=(1.6, 0.8, 0.8))

        def fetcher(cid, *, include_3d):
            return fixture_part(cid, include_3d=include_3d, step_bytes=step if include_3d else None)

        pv = preview_part("C55223571", include_3d=True, fetcher=fetcher)
        self.assertTrue(pv.convertible)
        self.assertEqual(pv.blockers, [])
        self.assertEqual(pv.lcsc, "C55223571")
        self.assertEqual(pv.pin_count, 24)
        self.assertEqual(pv.pad_count, 26)  # 24 electrical pads + 2 NPTH locating holes
        self.assertIsNotNone(pv.schematic_svg)
        self.assertIn("<svg", pv.schematic_svg)
        self.assertIsNotNone(pv.footprint_svg)
        self.assertIn("<svg", pv.footprint_svg)
        layer_names = {layer.name for layer in pv.footprint_layers}
        self.assertIn("TOP", layer_names)
        self.assertIn("DRILLS", layer_names)
        self.assertIsNotNone(pv.model_3d)
        self.assertEqual(pv.model_3d.model_count, 1)
        self.assertGreater(pv.model_3d.triangle_count, 0)
        self.assertEqual(len(pv.model_3d.pad_outlines_mm), 26)
        self.assertTrue(pv.datasheet_url.startswith("https://"))

    def test_preview_with_blockers_still_renders_svg_for_diagnosis(self):
        def fetcher(cid, *, include_3d):
            part = fixture_part("C14663", include_3d=False)
            part.footprint_data["shape"].append("UNSUPPORTED_PRIMITIVE~1~2")
            return part

        pv = preview_part("C14663", include_3d=False, fetcher=fetcher)
        self.assertFalse(pv.convertible)
        self.assertTrue(pv.blockers)
        self.assertIsNotNone(pv.schematic_svg)
        self.assertIsNotNone(pv.footprint_svg)

    def test_preview_renders_individual_unit_svgs_for_multipart_symbols(self):
        def fetcher(cid, *, include_3d):
            part = fixture_part("C14663", include_3d=False)
            pins = [s for s in part.symbol_data["shape"] if s.startswith("P~")]
            part.subparts = [
                {"head": dict(part.symbol_data["head"]), "shape": [pins[0]]},
                {"head": dict(part.symbol_data["head"]), "shape": [pins[1]]},
            ]
            part.symbol_data = {"head": dict(part.symbol_data["head"]), "shape": []}
            return part

        pv = preview_part("C14663", include_3d=False, fetcher=fetcher)
        self.assertTrue(pv.convertible)
        self.assertEqual(pv.part_count, 2)
        self.assertEqual(len(pv.schematic_part_svgs), 2)
        self.assertTrue(all("<svg" in svg for svg in pv.schematic_part_svgs))

    def test_workbench_api_caches_preview_in_memory_and_validates_urls(self):
        bridge = WorkbenchApi()
        calls = []

        def fake_fetch(cid, *, include_3d):
            calls.append((cid, include_3d))
            return fixture_part(cid, include_3d=False)

        with patch("jlc2ad.fetch.fetch_part", side_effect=fake_fetch):
            first = bridge.preview_part("C14663", include_3d=False, restyle=True)
            second = bridge.preview_part("C14663", include_3d=False, restyle=True)
            third = bridge.preview_part("C14663", include_3d=False, restyle=True, force_refresh=True)

        self.assertTrue(first["ok"] and second["ok"] and third["ok"])
        self.assertEqual(len(calls), 2)
        self.assertFalse(bridge.open_external_url("javascript:alert(1)")["ok"])
        self.assertFalse(bridge.open_external_url("file:///C:/Windows/win.ini")["ok"])

    def test_obj_geometry_parses_materials_quads_and_negative_indices(self):
        obj_text = (
            "v 0 0 0\n"
            "v 2 0 0\n"
            "v 2 1 0\n"
            "v 0 1 0\n"
            "v 0 0 3\n"
            "newmtl gold\n"
            "Kd 0.9 0.75 0.2\n"
            "usemtl gold\n"
            "f 1/1/1 2/2/1 3/3/1 4/4/1\n"
            "f -5 -4 -1\n"
        ).encode("utf-8")
        mesh = obj_geometry_from_bytes(obj_text)
        self.assertEqual(mesh["bounds"], [0.0, 0.0, 0.0, 2.0, 1.0, 3.0])
        self.assertEqual(len(mesh["triangles"]), 3)  # quad -> 2 tris + 1 tri
        self.assertEqual(mesh["materials"], [[0.9, 0.75, 0.2]])
        self.assertEqual(mesh["triangle_materials"], [0, 0, 0])

        with self.assertRaises(ValueError):
            obj_geometry_from_bytes(b"v 0 0 0\nf 1 2 99\n")

    def test_step_fast_preview_matches_exact_bounds(self):
        step = make_step_box(self.root, size=(3.2, 1.6, 1.2))
        exact = step_geometry_from_bytes(step, self.root, fast_preview=False)
        fast = step_geometry_from_bytes(
            step, self.root, deflection=0.15, angle_rad=0.5, fast_preview=True
        )
        self.assertTrue(fast["triangles"])
        for a_val, b_val in zip(exact["bounds"], fast["bounds"]):
            self.assertAlmostEqual(a_val, b_val, places=3)

    def test_search_handles_gzip_compressed_response(self):
        payload = {
            "success": True,
            "result": {
                "facets": {"lcsc": 1},
                "lists": {
                    "lcsc": [
                        {
                            "title": "R0603",
                            "attributes": {
                                "Supplier Part": "C25804",
                                "Manufacturer Part": "0603WAF1002T5E",
                            },
                        }
                    ]
                },
            },
        }
        compressed = gzip.compress(json.dumps(payload).encode("utf-8"))

        class GzipResponse(BytesIO):
            headers = {"Content-Encoding": "gzip"}

            def __enter__(self):
                return self

            def __exit__(self, *args):
                self.close()

        with patch("jlc2ad.search.urlopen", return_value=GzipResponse(compressed)):
            res = search_parts("C25804", retries=0)
        self.assertEqual(len(res.items), 1)
        self.assertEqual(res.items[0].lcsc, "C25804")

    def test_workbench_progressive_2d_then_3d_preview_and_import_cache_reuse(self):
        bridge = WorkbenchApi()
        step = make_step_box(self.root, size=(1.6, 0.8, 0.8))
        obj_bytes = (
            "v -0.8 -0.4 0\nv 0.8 -0.4 0\nv 0.8 0.4 0\nv -0.8 0.4 0\n"
            "v -0.8 -0.4 0.8\nv 0.8 -0.4 0.8\nv 0.8 0.4 0.8\nv -0.8 0.4 0.8\n"
            "newmtl body\nKd 0.25 0.25 0.28\nusemtl body\n"
            "f 1 2 3 4\nf 5 6 7 8\nf 1 2 6 5\n"
        ).encode("utf-8")

        fetch_calls = []
        obj_calls = []
        step_calls = []

        def fake_fetch_part(cid, *, include_3d=True):
            fetch_calls.append((cid, include_3d))
            return fixture_part(cid, include_3d=False)

        def fake_fetch_preview_models(part):
            obj_calls.append(part.lcsc)
            refs = [
                (
                    "924855fbee124373aca2847225ada6c2",
                    {"c_rotation": "0,0,0", "c_origin": "3863.4015,2967.5", "z": "0"},
                )
            ]
            uid, attrs = refs[0]
            return (
                [FetchedModel(uuid=uid, source_transform=attrs, status="downloaded", obj_bytes=obj_bytes)],
                [],
            )

        def fake_fetch_part_models(part):
            step_calls.append(part.lcsc)
            return (
                [
                    FetchedModel(
                        uuid="924855fbee124373aca2847225ada6c2",
                        source_transform={"c_rotation": "0,0,0", "c_origin": "3863.4015,2967.5", "z": "0"},
                        status="downloaded",
                        step_bytes=step,
                    )
                ],
                [],
            )

        with (
            patch("jlc2ad.fetch.fetch_part", side_effect=fake_fetch_part),
            patch("jlc2ad.fetch.fetch_preview_models", side_effect=fake_fetch_preview_models),
            patch("jlc2ad.fetch.fetch_part_models", side_effect=fake_fetch_part_models),
        ):
            r2d = bridge.preview_part_2d("C55223571", restyle=True, preload_3d=True)
            self.assertTrue(r2d["ok"])
            self.assertTrue(r2d["data"]["has_3d_model"])
            self.assertIsNotNone(r2d["data"]["schematic_svg"])
            self.assertIsNotNone(r2d["data"]["footprint_svg"])

            r3d = bridge.preview_part_3d("C55223571")
            self.assertTrue(r3d["ok"])
            m3d = r3d["data"]["model_3d"]
            self.assertIsNotNone(m3d)
            self.assertEqual(m3d["source_format"], "obj")
            self.assertEqual(m3d["materials"], [[0.25, 0.25, 0.28]])
            self.assertEqual(len(m3d["pad_outlines_mm"]), 26)

            # Second 2D call hits cache AND already includes cached 3D mesh (zero extra fetches)
            r2d_cached = bridge.preview_part_2d("C55223571", restyle=True, preload_3d=True)
            self.assertTrue(r2d_cached["ok"])
            self.assertIsNotNone(r2d_cached["data"]["model_3d"])

            # Import reuses cached JSON and only fetches STEP models once
            imported_part = bridge._get_or_fetch_part("C55223571", include_3d=True)
            imported_part_2 = bridge._get_or_fetch_part("C55223571", include_3d=True)
            self.assertTrue(imported_part.models and imported_part.models[0].step_bytes == step)
            self.assertTrue(imported_part_2.models and imported_part_2.models[0].step_bytes == step)

        self.assertEqual(fetch_calls, [("C55223571", False)])
        self.assertEqual(obj_calls, ["C55223571"])
        self.assertEqual(step_calls, ["C55223571"])

    def test_workbench_speculative_obj_prefetch_from_search_uuid(self):
        bridge = WorkbenchApi()
        uid = "924855fbee124373aca2847225ada6c2"
        bridge._known_model_uuids["C55223571"] = uid
        obj_bytes = (
            "v -1 -1 0\nv 1 -1 0\nv 1 1 0\nv -1 1 0\n"
            "v -1 -1 1\nv 1 -1 1\nv 1 1 1\nv -1 1 1\n"
            "f 1 2 3 4\nf 5 6 7 8\n"
        ).encode("utf-8")
        spec_calls = []

        def fake_download_obj(target_uid):
            spec_calls.append(target_uid)
            return obj_bytes, f"https://modules.lceda.cn/3dmodel/{target_uid}"

        with (
            patch("jlc2ad.fetch.fetch_part", side_effect=lambda cid, *, include_3d=False: fixture_part(cid, include_3d=False)),
            patch("jlc2ad.fetch.download_preview_obj", side_effect=fake_download_obj),
            patch("jlc2ad.fetch.fetch_preview_models") as fallback_mock,
        ):
            r2d = bridge.preview_part_2d("C55223571", restyle=True, preload_3d=True)
            r3d = bridge.preview_part_3d("C55223571")

        self.assertTrue(r2d["ok"] and r3d["ok"])
        self.assertEqual(spec_calls, [uid])
        fallback_mock.assert_not_called()
        self.assertEqual(r3d["data"]["model_3d"]["source_format"], "obj")

    def test_literal_null_manufacturer_is_sanitized_in_search_preview_and_symbol(self):
        from jlc2ad.convert import convert_part
        from jlc2ad.preview import render_part_preview_2d
        from jlc2ad.search import _parse_item

        item = _parse_item(
            {
                "title": "XT30PW-M36",
                "description": "null",
                "attributes": {
                    "Supplier Part": "C9900222726",
                    "Manufacturer Part": "XT30PW-M36",
                    "Manufacturer": "null",
                    "Supplier Footprint": "CONN-TH_2P",
                },
            }
        )
        self.assertIsNotNone(item)
        self.assertEqual(item.manufacturer, "")
        self.assertEqual(item.description, "")

        part = fixture_part("C14663", include_3d=False)
        part.parameters["Manufacturer"] = "null"
        part.description = "Null"
        pv, _ = render_part_preview_2d(part)
        self.assertEqual(pv.manufacturer, "")
        self.assertEqual(pv.description, "")

        conv = convert_part(part, embed_3d=False)
        mfg_param = next(
            p for p in conv.schlib.symbols[0].parameters if getattr(p, "name", None) == "Manufacturer"
        )
        self.assertEqual(mfg_param.text, "")

    def test_dual_host_racing_returns_fast_host_immediately(self):
        import time
        from jlc2ad.fetch import _download_fastest

        step = b"ISO-10303-21;\nDATA;\nENDSEC;\nEND-ISO-10303-21;\n"

        def fake_open(req, *, timeout):
            if "modules.lceda.cn" in req.full_url:
                time.sleep(1.2)
                return BytesIO(step)
            return BytesIO(step)

        t0 = time.perf_counter()
        with patch("jlc2ad.fetch.urlopen", side_effect=fake_open):
            payload, winner = _download_fastest(
                [
                    "https://modules.lceda.cn/qAxj6KHrDKw4blvCG8QJPs7Y/11111111111111111111111111111111",
                    "https://modules.easyeda.com/qAxj6KHrDKw4blvCG8QJPs7Y/11111111111111111111111111111111",
                ],
                timeout=5,
                retries=0,
                decode=lambda d: d,
            )
        elapsed = time.perf_counter() - t0
        self.assertEqual(payload, step)
        self.assertIn("modules.easyeda.com", winner)
        self.assertLess(elapsed, 0.6)

    def test_step_placement_only_matches_full_placement_and_silkscreen_overlay_present(self):
        from jlc2ad.geometry import (
            bounds,
            placed_mesh,
            placement_from_display_anchor,
            step_geometry_from_bytes,
        )

        with TemporaryDirectory() as tmp:
            step = make_step_box(Path(tmp), origin=(1.5, -2.5, -1.0))
            full = step_geometry_from_bytes(step, Path(tmp))
            fast = step_geometry_from_bytes(step, Path(tmp), placement_only=True)
            p_full = placement_from_display_anchor(full, [0, 0, 90], [3.0, -4.0], -0.5)
            p_fast = placement_from_display_anchor(fast, [0, 0, 90], [3.0, -4.0], -0.5)
            for got, want in zip(
                bounds(placed_mesh(fast, p_fast)),
                bounds(placed_mesh(full, p_full)),
            ):
                self.assertAlmostEqual(got, want, places=5)

            part = fixture_part("C79313", step_bytes=step)
            pv = preview_part("C79313", include_3d=True, fetcher=lambda cid, *, include_3d=True: part)
            self.assertIsNotNone(pv.model_3d)
            self.assertTrue(pv.model_3d.pad_outlines_mm)
            self.assertTrue(pv.model_3d.silkscreen_lines_mm)
            self.assertEqual(len(pv.model_3d.silkscreen_lines_mm) % 4, 0)

            # Verify off-center silkscreen arcs use arc.center_x/center_y rather than (0, 0)
            import altium_monkey as a
            from jlc2ad.geometry import silkscreen_segments_mm

            lib = a.AltiumPcbLib()
            fp = lib.add_footprint("arc_center_check")
            fp.add_arc(
                center_mils=(-100.0, -120.0),
                radius_mils=10.0,
                start_angle_degrees=0.0,
                end_angle_degrees=360.0,
                width_mils=5.0,
                layer=a.PcbLayer.TOP_OVERLAY,
            )
            p_path = Path(tmp) / "arc_center.PcbLib"
            lib.save(p_path)
            reloaded_fp = a.AltiumPcbLib.from_file(p_path).footprints[0]
            segs = silkscreen_segments_mm(reloaded_fp)
            self.assertTrue(segs)
            xs = segs[0::2]
            ys = segs[1::2]
            self.assertAlmostEqual((min(xs) + max(xs)) / 2.0, -2.54, places=3)
            self.assertAlmostEqual((min(ys) + max(ys)) / 2.0, -3.048, places=3)

        html = (Path(__file__).resolve().parent.parent / "jlc2ad" / "web" / "index.html").read_text("utf-8")
        self.assertIn("封装叠加", html)
        self.assertNotIn("焊盘叠加", html)

    def test_queue_step_prefetch_deduplicates_with_import_fetch(self):
        import time

        bridge = WorkbenchApi()
        step_calls = []
        with TemporaryDirectory() as tmp:
            step = make_step_box(Path(tmp))
            part_2d = fixture_part("C55223571", include_3d=False)

            def fake_fetch_part(cid, *, include_3d=False):
                if include_3d:
                    step_calls.append(("full", cid))
                    time.sleep(0.05)
                    return fixture_part(cid, step_bytes=step)
                return part_2d

            def fake_fetch_step(part):
                step_calls.append(("step", part.lcsc))
                time.sleep(0.05)
                return fixture_part(part.lcsc, step_bytes=step).models, []

            with (
                patch("jlc2ad.fetch.fetch_part", side_effect=fake_fetch_part),
                patch("jlc2ad.fetch.fetch_part_models", side_effect=fake_fetch_step),
            ):
                res = bridge.preload_queue_parts(["C55223571"], embed_3d=True)
                self.assertTrue(res["ok"])
                self.assertEqual(res["data"], 1)
                fetched = bridge._get_or_fetch_part("C55223571", include_3d=True)
                self.assertTrue(fetched.models and fetched.models[0].step_bytes == step)
        self.assertEqual(len(step_calls), 1)

    def test_preview_3d_handles_empty_and_invalid_transform_fields(self):
        from jlc2ad.preview import _build_preview_3d

        obj_bytes = (
            "v -1 -1 0\nv 1 -1 0\nv 1 1 0\nv -1 1 0\n"
            "v -1 -1 1\nv 1 -1 1\nv 1 1 1\nv -1 1 1\n"
            "f 1 2 3 4\nf 5 6 7 8\n"
        ).encode("utf-8")
        part = fixture_part("C14663", include_3d=False)

        # Empty-string or None transform attributes should fall back to defaults cleanly
        for transform in (
            {"c_rotation": "", "c_origin": "", "z": ""},
            {"c_rotation": None, "c_origin": None, "z": None},
        ):
            with self.subTest(transform=transform):
                warnings: list[str] = []
                model = FetchedModel(
                    uuid="924855fbee124373aca2847225ada6c2",
                    source_transform=transform,
                    status="downloaded",
                    obj_bytes=obj_bytes,
                )
                model_3d, ok_count = _build_preview_3d(part, [], self.root, warnings, models=[model])
                self.assertEqual(ok_count, 1)
                self.assertIsNotNone(model_3d)
                self.assertEqual(warnings, [])

        # Non-convertible type in z must be caught as TypeError -> warning instead of crash
        warnings = []
        bad_model = FetchedModel(
            uuid="924855fbee124373aca2847225ada6c2",
            source_transform={"c_rotation": "0,0,0", "c_origin": "0,0", "z": {"bad": 1}},
            status="downloaded",
            obj_bytes=obj_bytes,
        )
        model_3d, ok_count = _build_preview_3d(part, [], self.root, warnings, models=[bad_model])
        self.assertIsNone(model_3d)
        self.assertEqual(ok_count, 0)
        self.assertEqual(len(warnings), 1)
        self.assertIn("preview failed", warnings[0])


if __name__ == "__main__":
    unittest.main()
