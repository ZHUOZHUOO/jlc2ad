"""Offline library transactions with independent native binary readback."""

from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import altium_monkey as altium

from jlc2ad.library import import_parts, inspect_parts, list_library
from jlc2ad.models import StyleProfile
from test_fixtures import fixture_part, make_step_box


def _pin_styles(library, symbol):
    def native_style(item):
        font = library.font_manager.get_font_info(item.font_id) or {}
        return item.color, font.get("name"), font.get("size"), font.get("bold"), font.get("italic")

    return [
        (pin.name, pin.designator, pin.color, [native_style(pin.name_settings), native_style(pin.designator_settings)])
        for pin in symbol.pins
    ]


def _footprint_hashes(footprint):
    return (
        [sha256(p.serialize_to_binary()).hexdigest() for p in footprint.primitives],
        [sha256(b.serialize_to_binary()).hexdigest() for b in footprint.component_bodies],
    )


def _payloads(library):
    return {
        m.id: sha256(library.get_embedded_model_payload(m.index)).hexdigest()
        for m in library.embedded_model_summaries()
    }


def _links(symbol):
    return [(x.model_name, x.datafile_entity, list(x.model_datafiles)) for x in symbol.implementations]


class LibraryTransactions(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.sch = self.root / "Board.SchLib"
        self.pcb = self.root / "封装.PcbLib"

    def _fetch(self, cid, *, include_3d):
        return fixture_part(cid, include_3d=include_3d)

    def _import(self, ids, **kwargs):
        return import_parts(ids, schlib_path=self.sch, pcblib_path=self.pcb,
                            **{"fetcher": self._fetch, **kwargs})

    def _ok(self, summary, expected=1):
        self.assertEqual(summary.succeeded_count, expected, summary.outcomes)
        self.assertEqual(summary.failed_count, 0, summary.outcomes)

    def _assert_link(self, symbol, name, filename):
        links = _links(symbol)
        self.assertEqual(len(links), 1)
        self.assertEqual(links[0][:2], (name, filename))
        self.assertEqual([record[1] for record in links[0][2]], [filename])
        raw = [record for record in symbol.raw_records if str(record.get("RECORD")) == "45"]
        self.assertEqual(len(raw), 1)
        entity = {key.casefold(): value for key, value in raw[0].items()}
        self.assertEqual(entity.get("%utf8%modeldatafileentity0", entity.get("modeldatafileentity0")), filename)

    def _snapshots(self):
        return {p.relative_to(self.root): p.read_bytes() for p in self.root.rglob("*") if p.is_file()}

    def test_new_library_and_merge_preserve_pin_fonts_links_and_embedded_payload(self):
        step = make_step_box(self.root, origin=(0, 0, 0.5))

        def get(cid, *, include_3d):
            part = fixture_part(cid, include_3d=include_3d, step_bytes=step)
            for model in part.models:
                model.source_transform["z"] = "2"
            return part

        old_profile = StyleProfile("Arial", 9, ("#000000",), "#215499")
        self._ok(import_parts(["C14663"], schlib_path=self.sch, fetcher=get, style_profile=old_profile))
        self._ok(import_parts(["C14663"], pcblib_path=self.pcb, fetcher=get, require_3d=True))
        old_sch = altium.AltiumSchLib(self.sch)
        old_pcb = altium.AltiumPcbLib(self.pcb)
        old = old_sch.symbols[0]
        old_pins, old_links = _pin_styles(old_sch, old), _links(old)
        self.assertNotEqual(old_links[0][1], self.pcb.name)
        self.assertTrue(all(settings[1] == "Arial" and settings[2] == 9
                            for _, _, _, items in old_pins for settings in items))

        step_dir = self.root / "models"
        self._ok(self._import(["C6186"], fetcher=get, require_3d=True, step_dir=step_dir))
        self.assertEqual((step_dir / "C6186.step").read_bytes(), step)
        sch = altium.AltiumSchLib(self.sch)
        pcb = altium.AltiumPcbLib(self.pcb)
        cap, regulator = sch.symbols
        self.assertEqual(_pin_styles(sch, cap), old_pins)
        self.assertEqual(_links(cap), old_links)
        self.assertEqual(cap.original_name, old.original_name)
        self.assertEqual([(p.name, p.text, p.is_hidden) for p in cap.parameters],
                         [(p.name, p.text, p.is_hidden) for p in old.parameters])
        self._assert_link(regulator, pcb.footprints[1].name, self.pcb.name)
        self.assertTrue(all(settings[1:3] == ("Times New Roman", 10)
                            for _, _, _, items in _pin_styles(sch, regulator) for settings in items))
        self.assertEqual(int(sch.file_header["CompCount"]), 2)
        self.assertTrue(sch._header_table_coherent)
        self.assertEqual(_footprint_hashes(old_pcb.footprints[0]), _footprint_hashes(pcb.footprints[0]))
        for model, digest in _payloads(old_pcb).items():
            self.assertEqual(_payloads(pcb)[model], digest)
        self.assertEqual(len(_payloads(pcb)), 2)
        cap_body = pcb.footprints[0].component_bodies[0]
        self.assertEqual(cap_body.standoff_height, 200000)
        inventory = list_library(schlib_path=self.sch, pcblib_path=self.pcb)
        self.assertEqual((inventory.symbol_count, inventory.footprint_count, inventory.embedded_model_count), (2, 2, 2))
        self.assertEqual(inventory.symbols[0]["comment"], "100nF")
        self.assertEqual(inventory.symbols[0]["footprints"], ["C0603"])
        self.assertEqual(set(self._snapshots()), {Path("Board.SchLib"), Path("封装.PcbLib"), Path("models/C6186.step")})

    def _share_cap_footprint(self, cid, *, include_3d):
        part = self._fetch("C14663", include_3d=include_3d)
        if cid != part.lcsc:
            part.lcsc = cid
            part.parameters.update({"Manufacturer Part": "CAP-ALTERNATE", "Supplier Part": cid, "Value": "220nF"})
            part.footprint_name = "c0603"
        return part

    def test_existing_symbol_skip_and_new_symbol_smart_footprint_reuse(self):
        self._ok(self._import(["C14663"], embed_3d=False))
        pcb_bytes = self.pcb.read_bytes()
        summary = self._import(["C14663", "C14664"], fetcher=self._share_cap_footprint, embed_3d=False)
        self._ok(summary)
        self.assertEqual(summary.skipped_count, 1)
        self.assertEqual(
            [(i.symbol_action, i.footprint_action) for i in summary.outcomes],
            [("skipped", "reused"), ("added", "reused")],
        )
        self.assertEqual(self.pcb.read_bytes(), pcb_bytes)
        first, second = altium.AltiumSchLib(self.sch).symbols
        self._assert_link(first, "C0603", self.pcb.name)
        self._assert_link(second, "C0603", self.pcb.name)

    def test_same_batch_footprint_deduplication_applies_even_in_error_mode(self):
        summary = self._import(["C14663", "C14664"], fetcher=self._share_cap_footprint,
                               embed_3d=False, on_conflict="error")
        self._ok(summary, 2)
        self.assertEqual([i.footprint_action for i in summary.outcomes], ["added", "reused"])
        self.assertEqual(len(altium.AltiumPcbLib(self.pcb).footprints), 1)
        for symbol in altium.AltiumSchLib(self.sch).symbols:
            self._assert_link(symbol, "C0603", self.pcb.name)

    def test_overwrite_preserves_other_symbols_footprints_and_models(self):
        old_step = make_step_box(self.root)
        new_step = make_step_box(self.root, size=(1.54, 0.77, 0.9))

        def original(cid, *, include_3d):
            return fixture_part(cid, include_3d=include_3d, step_bytes=old_step)

        def updated(cid, *, include_3d):
            part = fixture_part(cid, include_3d=include_3d, step_bytes=new_step)
            part.parameters["Value"] = "150nF"
            return part

        self._ok(self._import(["C14663", "C6186"], fetcher=original, require_3d=True), 2)
        before = self._snapshots()
        pcb = altium.AltiumPcbLib(self.pcb)
        prev_payloads = _payloads(pcb)
        other_footprint = pcb.footprints[1]
        prev_footprint_hashes = _footprint_hashes(other_footprint)
        previous_sch = altium.AltiumSchLib(self.sch)
        kept_symbol = previous_sch.symbols[1]
        summary = self._import(["C14663"], fetcher=updated, require_3d=True,
                               on_conflict="overwrite", backup=True)
        self._ok(summary)
        self.assertEqual((summary.outcomes[0].symbol_action, summary.outcomes[0].footprint_action),
                         ("overwritten", "overwritten"))
        self.assertEqual(self.sch.with_suffix(".SchLib.bak").read_bytes(), before[self.sch.relative_to(self.root)])
        self.assertEqual(self.pcb.with_suffix(".PcbLib.bak").read_bytes(), before[self.pcb.relative_to(self.root)])
        sch = altium.AltiumSchLib(self.sch)
        pcb = altium.AltiumPcbLib(self.pcb)
        kept = next(s for s in sch.symbols if s.name == "C6186")
        self.assertEqual(_pin_styles(sch, kept), _pin_styles(previous_sch, kept_symbol))
        self.assertEqual(_links(kept), _links(kept_symbol))
        self.assertEqual(_footprint_hashes(next(fp for fp in pcb.footprints if fp.name == other_footprint.name)),
                         prev_footprint_hashes)
        actual_payloads = _payloads(pcb)
        self.assertEqual(len(actual_payloads), 2)
        self.assertEqual(sum(prev_payloads.get(key) == digest for key, digest in actual_payloads.items()), 1)
        self.assertEqual({s["lcsc"]: s["comment"] for s in list_library(schlib_path=self.sch).symbols}["C14663"], "150nF")
        self._ok(self._import(["C14663"], fetcher=updated, on_conflict="overwrite", backup=True))
        self.assertEqual(len(list(self.root.glob("Board.SchLib.*.bak"))), 1)
        self.assertEqual(len(list(self.root.glob("封装.PcbLib.*.bak"))), 1)

    def test_conflict_error_is_per_part_and_leaves_existing_files_identical(self):
        self._ok(self._import(["C14663"], embed_3d=False))
        original = self._snapshots()
        for cid, options in (("C14663", {}), ("C14664", {"fetcher": self._share_cap_footprint})):
            summary = self._import([cid], embed_3d=False, on_conflict="error", backup=True, **options)
            self.assertEqual(summary.failed_count, 1)
            self.assertIn("conflict", summary.outcomes[0].error)
            self.assertEqual(self._snapshots(), original)
        summary = self._import(["C14663", "C6186"], embed_3d=False, on_conflict="error")
        self.assertEqual([item.status for item in summary.outcomes], ["failed", "succeeded"])
        self.assertEqual(len(altium.AltiumSchLib(self.sch).symbols), 2)

    def test_same_batch_symbol_reference_conflict_obeys_selected_policy(self):
        def get(cid, *, include_3d):
            part = self._share_cap_footprint(cid, include_3d=include_3d)
            part.parameters["Manufacturer Part"] = "SAME-MPN"
            return part

        for policy, expected in (("skip", "skipped"), ("error", "failed"), ("overwrite", "succeeded")):
            folder = self.root / policy
            with self.subTest(policy=policy):
                summary = import_parts(["C14663", "C14664"], out_dir=folder, on_conflict=policy,
                                       embed_3d=False, fetcher=get)
                self.assertEqual([i.status for i in summary.outcomes], ["succeeded", expected])
                symbols = altium.AltiumSchLib(folder / "jlc2ad.SchLib").symbols
                self.assertEqual([s.name for s in symbols], ["C14664" if policy == "overwrite" else "C14663"])
                self.assertEqual(len(altium.AltiumPcbLib(folder / "jlc2ad.PcbLib").footprints), 1)

    def test_existing_lcsc_parameter_detects_an_aliased_symbol(self):
        self._ok(import_parts("C6186", schlib_path=self.sch, fetcher=self._fetch, embed_3d=False))
        library = altium.AltiumSchLib(self.sch)
        alias = library.symbols[0]
        next(p for p in alias.parameters if p.name == "LCSC").text = "c14663"
        library.save(self.sch)
        before = self.sch.read_bytes()
        summary = import_parts("C14663", schlib_path=self.sch, fetcher=self._fetch, embed_3d=False)
        self.assertEqual(summary.skipped_count, 1)
        self.assertEqual(summary.outcomes[0].symbol_action, "skipped")
        self.assertEqual(self.sch.read_bytes(), before)

    def test_schlib_only_pcblib_only_combined_and_per_part(self):
        self._ok(import_parts("C14663", schlib_path=self.sch, fetcher=self._fetch, embed_3d=False))
        self.assertEqual(set(self._snapshots()), {self.sch.relative_to(self.root)})
        self._ok(import_parts("C14663", pcblib_path=self.pcb, fetcher=self._fetch, embed_3d=False))
        for per_part in (False, True):
            folder = self.root / ("per-part" if per_part else "combined")
            self._ok(import_parts(["C14663", "C6186"], out_dir=folder, per_part=per_part,
                                  fetcher=self._fetch, embed_3d=False), 2)
            self.assertEqual(len(list(folder.iterdir())), 4 if per_part else 2)
            sch_name = "C14663" if per_part else "jlc2ad"
            symbol = altium.AltiumSchLib(folder / f"{sch_name}.SchLib").symbols[0]
            self._assert_link(symbol, "C0603", f"{sch_name}.PcbLib")
            duplicate = import_parts("C14663", out_dir=folder, per_part=per_part, fetcher=self._fetch, embed_3d=False)
            self.assertEqual(duplicate.skipped_count, 1)

    def test_step_only_multiple_names_and_conflicts(self):
        step = make_step_box(self.root)

        def get(cid, *, include_3d):
            part = fixture_part(cid, include_3d=include_3d, step_bytes=step)
            if part.models:
                part.models.append(replace(part.models[0], uuid="1" * 32))
            return part

        options = dict(step_dir=self.root, embed_3d=False, require_3d=True, fetcher=get)
        summary = import_parts(["C14663", "C30170178"], **options)
        self.assertEqual([o.status for o in summary.outcomes], ["succeeded", "failed"])
        self.assertIn("no downloaded", summary.outcomes[1].error)
        original = self._snapshots()
        self.assertEqual(original, {Path("C14663_1.step"): step, Path("C14663_2.step"): step})
        self.assertEqual(import_parts("C14663", **options).skipped_count, 1)
        self.assertEqual(import_parts("C14663", **options, on_conflict="error").failed_count, 1)
        self.assertEqual(self._snapshots(), original)
        self._ok(import_parts("C14663", **options, on_conflict="overwrite"))

    def test_no_3d_required_3d_and_optional_export(self):
        seen = []
        step = make_step_box(self.root)

        def get(cid, *, include_3d):
            seen.append(include_3d)
            return fixture_part(cid, include_3d=include_3d, step_bytes=step)

        failed = self._import("C30170178", fetcher=get, require_3d=True)
        self.assertIn("no usable embedded", failed.outcomes[0].error)
        self.assertEqual(self._snapshots(), {})
        self._ok(self._import("C30170178", fetcher=get, embed_3d=False))
        self._ok(self._import("C14663", fetcher=get, embed_3d=False, step_dir=self.root / "step"))
        self.assertEqual(seen, [True, False, True])
        self.assertEqual(list_library(pcblib_path=self.pcb).embedded_model_count, 0)
        self.assertEqual((self.root / "step" / "C14663.step").read_bytes(), step)

    def test_step_only_export_reports_conversion_blockers(self):
        step = make_step_box(self.root)

        def get(cid, *, include_3d):
            part = fixture_part(cid, include_3d=include_3d, step_bytes=step)
            if cid == "C14663":
                part.footprint_data["shape"].append("UNSUPPORTED_TEST~0")
            return part

        summary = import_parts(["C14663", "C6186"], step_dir=self.root, require_3d=True, fetcher=get)
        self.assertEqual([item.status for item in summary.outcomes], ["failed", "succeeded"])
        self.assertTrue(summary.outcomes[0].blockers)
        self.assertEqual(self._snapshots(), {Path("C6186.step"): step})

    def test_failed_step_conflict_does_not_publish_candidate_libraries(self):
        step = make_step_box(self.root)
        path = self.root / "C14663.step"
        path.write_bytes(b"existing")
        result = self._import("C14663", on_conflict="error", step_dir=self.root, fetcher=lambda cid, **kw:
                              fixture_part(cid, step_bytes=step, **kw))
        self.assertEqual(result.failed_count, 1)
        self.assertEqual(self._snapshots(), {path.relative_to(self.root): b"existing"})

    def test_publish_error_rolls_back_previous_target_and_cleans_staging(self):
        self._ok(self._import("C14663", embed_3d=False))
        before = self._snapshots()
        from os import replace as atomic_replace

        def fail_second(source, destination):
            if destination == self.sch:
                raise PermissionError("simulated locked target")
            return atomic_replace(source, destination)

        with patch("jlc2ad.library.os.replace", side_effect=fail_second):
            with self.assertRaisesRegex(PermissionError, "simulated locked target"):
                self._import("C6186", embed_3d=False, backup=True)
        self.assertEqual(self._snapshots(), before)

    def test_inspect_reads_real_shapes_without_writing(self):
        results = inspect_parts(["C527477", "C54110342"], include_3d=False, fetcher=self._fetch)
        self.assertTrue(all(r.convertible for r in results))
        self.assertEqual([(r.pin_count, r.pad_count) for r in results], [(21, 21), (4, 4)])
        self.assertEqual(self._snapshots(), {})
