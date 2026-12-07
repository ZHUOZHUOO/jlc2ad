"""Offline library transactions with independent native binary readback."""

from dataclasses import replace
from hashlib import sha256
import os
from pathlib import Path
import struct
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import altium_monkey as altium
from altium_monkey.altium_ole import AltiumOleFile, AltiumOleWriter
from altium_monkey.altium_pcblib_sections import PcbLibComponentParamsToc
from altium_monkey.altium_sch_auxiliary_codec import encode_auxiliary_stream

from jlc2ad.library import import_parts, inspect_parts, list_library
from jlc2ad.models import StyleProfile
from jlc2ad.pcblib_merge import (
    _SectionKeyEntryRaw,
    _parse_toc_lines,
    _resolve_existing_storage,
    merge_pcblib_raw,
    read_pcblib_footprint_names,
)
from jlc2ad.schlib_compat import load_schlib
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


def _schlib_streams(path):
    with AltiumOleFile(path) as ole:
        return {"/".join(stream): ole.openstream(stream) for stream in ole.listdir()}


def _schlib_frames(stream):
    offset = 0
    while offset < len(stream):
        frame_end = offset + 4 + int.from_bytes(stream[offset:offset + 3], "little")
        yield stream[offset:frame_end]
        offset = frame_end


def _text_frame(payload):
    return len(payload).to_bytes(4, "little") + payload


def _libadditional_frame(file_header, record_count):
    header_field = file_header[4:].split(b"|", 2)[1]
    return _text_frame(b"|RECORD=0|" + header_field + f"|Weight={record_count}".encode("ascii") + b"\x00")


def _replace_schlib_streams(path, updates):
    writer = AltiumOleWriter()
    with AltiumOleFile(path) as ole:
        writer.fromOleFile(ole)
    for stream, payload in updates.items():
        writer.editEntry(stream, data=payload)
    writer.write(path)


def _with_comment_fields(data, *fields, omit_whole_y=False):
    frames = list(_schlib_frames(data))
    index = next(
        i for i, frame in enumerate(frames)
        if frame[3] == 0 and frame[4:].startswith(b"|RECORD=41|")
        and b"|Name=Comment|" in frame
    )
    payload = frames[index][4:-1]
    if omit_whole_y:
        payload = b"|".join(pair for pair in payload.split(b"|") if not pair.startswith(b"Location.Y="))
    payload += b"|" + b"|".join(fields) + b"\x00"
    frames[index] = _text_frame(payload)
    return b"".join(frames), index


def _append_comment_fields(path, *fields, omit_whole_y=False):
    """Build a legacy fixture independently of the project's SchLib reader."""
    stream = "C14663/Data"
    data, index = _with_comment_fields(_schlib_streams(path)[stream], *fields, omit_whole_y=omit_whole_y)
    _replace_schlib_streams(path, {stream: data})
    return index


def _comment_fraction(symbol):
    return next(parameter.location.y_frac for parameter in symbol.parameters if parameter.name == "Comment")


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

    def _seed_schlib(self, ids="C14663", **kwargs):
        self._ok(import_parts(ids, schlib_path=self.sch, fetcher=self._fetch, embed_3d=False, **kwargs),
                 1 if isinstance(ids, str) else len(ids))

    def _assert_schlib_diagnostic(self, message, stream, index):
        self.assertIn(self.sch.name, message)
        self.assertIn(stream, message)
        self.assertRegex(message, rf"record\s+{index}\b")

    def test_equal_duplicate_fields_are_reported_once_and_retained_pins_are_lossless(self):
        self._seed_schlib()
        previous = altium.AltiumSchLib(self.sch)
        previous_streams = _schlib_streams(self.sch)
        old_symbol = previous.symbols[0]
        stream = "C14663/Data"
        binary_pins = [frame for frame in _schlib_frames(previous_streams[stream]) if frame[3] == 1]
        self.assertEqual(len(binary_pins), len(old_symbol.pins))
        self.assertTrue(binary_pins)
        index = _append_comment_fields(self.sch, b"LOCATION.Y_FRAC=50000", b"LOCATION.Y_FRAC=50000")
        original = self._snapshots()

        with self.assertRaisesRegex(ValueError, "(?i)duplicate field") as failed:
            import_parts("C6186", schlib_path=self.sch, fetcher=self._fetch, embed_3d=False,
                         allow_duplicate_fields=False)
        self._assert_schlib_diagnostic(str(failed.exception), stream, index)
        self.assertIn("--no-allow-dup-fields", str(failed.exception))
        self.assertEqual(self._snapshots(), original)

        progress = []
        summary = import_parts(["C14663", "C6186"], schlib_path=self.sch, fetcher=self._fetch,
                               embed_3d=False, backup=True, progress_callback=progress.append)
        self._ok(summary)
        self.assertEqual(summary.skipped_count, 1)
        for outcomes in (summary.outcomes, progress):
            warnings = [warning for outcome in outcomes for warning in outcome.warnings
                        if "LOCATION.Y_FRAC" in warning.upper()]
            self.assertEqual(len(warnings), 1, warnings)
            self._assert_schlib_diagnostic(warnings[0], stream, index)
            self.assertIn("same value", warnings[0])

        reloaded = altium.AltiumSchLib(self.sch)
        retained = next(symbol for symbol in reloaded.symbols if symbol.name == "C14663")
        self.assertEqual(_comment_fraction(retained), 50000)
        self.assertEqual(retained.original_name, old_symbol.original_name)
        self.assertEqual(_links(retained), _links(old_symbol))
        self.assertEqual(_pin_styles(reloaded, retained), _pin_styles(previous, old_symbol))
        self.assertEqual(reloaded.font_manager.fonts, previous.font_manager.fonts)
        actual_streams = _schlib_streams(self.sch)
        self.assertEqual([frame for frame in _schlib_frames(actual_streams[stream]) if frame[3] == 1], binary_pins)
        self.assertEqual(actual_streams["C14663/PinTextData"], previous_streams["C14663/PinTextData"])
        self.assertEqual(self.sch.with_suffix(".SchLib.bak").read_bytes(), original[Path(self.sch.name)])
        self.assertEqual(list_library(schlib_path=self.sch, allow_duplicate_fields=False).warnings, [])
        self.assertEqual(set(self._snapshots()), {Path(self.sch.name), Path(f"{self.sch.name}.bak")})

    def test_unequal_duplicate_fields_keep_the_last_fraction(self):
        self._seed_schlib()
        index = _append_comment_fields(self.sch, b"LOCATION.Y_FRAC=10000", b"LOCATION.Y_FRAC=50000")
        before = self._snapshots()

        inventory = list_library(schlib_path=self.sch, allow_duplicate_fields=True)
        self.assertEqual(inventory.symbol_count, 1)
        self.assertEqual(len(inventory.warnings), 1)
        warning = inventory.warnings[0]
        self._assert_schlib_diagnostic(warning, "C14663/Data", index)
        self.assertIn("10000 -> 50000", warning)
        with self.assertRaisesRegex(ValueError, "(?i)duplicate field") as failed:
            list_library(schlib_path=self.sch, allow_duplicate_fields=False)
        self._assert_schlib_diagnostic(str(failed.exception), "C14663/Data", index)
        self.assertEqual(self._snapshots(), before)

        summary = import_parts("C6186", schlib_path=self.sch, fetcher=self._fetch, embed_3d=False,
                               allow_duplicate_fields=True)
        self._ok(summary)
        self.assertIn(warning, summary.outcomes[0].warnings)
        library = altium.AltiumSchLib(self.sch)
        self.assertEqual([symbol.name for symbol in library.symbols], ["C14663", "C6186"])
        self.assertEqual(_comment_fraction(library.symbols[0]), 50000)

    def test_unusual_coordinate_casing_round_trips_in_merge_and_overwrite(self):
        for policy, ids in (("skip", "C14663"), ("overwrite", ["C14663", "C6186"])):
            with self.subTest(policy=policy):
                self.sch = self.root / f"{policy}.SchLib"
                self._seed_schlib(ids)
                index = _append_comment_fields(self.sch, b"location.y_frac=50000", omit_whole_y=True)
                original = self._snapshots()

                unmodified = altium.AltiumSchLib(self.sch)
                self.assertEqual(_comment_fraction(unmodified.symbols[0]), 50000)
                options = dict(schlib_path=self.sch, fetcher=self._fetch, embed_3d=False, on_conflict=policy)
                with patch("altium_monkey.altium_schlib.log.error"):
                    with self.assertRaisesRegex(ValueError, "(?i)duplicate field location.y_frac"):
                        unmodified.save(self.root / "native.SchLib", sync_pin_text_data=False)
                    strict = import_parts("C6186", **options, allow_duplicate_fields=False)
                self.assertEqual(strict.failed_count, 1)
                self._assert_schlib_diagnostic(strict.outcomes[0].error, "C14663/Data", index)
                self.assertIn("--no-allow-dup-fields", strict.outcomes[0].error)
                self.assertEqual(self._snapshots(), original)

                compatible = import_parts("C6186", **options)
                self._ok(compatible)
                warnings = [warning for warning in compatible.outcomes[0].warnings
                            if "location.y_frac" in warning.casefold()]
                self.assertEqual(len(warnings), 1, warnings)
                self._assert_schlib_diagnostic(warnings[0], "C14663/Data", index)
                result = altium.AltiumSchLib(self.sch)
                self.assertEqual([symbol.name for symbol in result.symbols], ["C14663", "C6186"])
                self.assertEqual(_comment_fraction(result.symbols[0]), 50000)

    def test_additional_fraction_casing_is_repaired_without_precision_loss_during_save(self):
        self._seed_schlib()
        old = _schlib_streams(self.sch)
        name = "C14663/Additional"
        parameter = (
            b"|RECORD=41|IndexInSheet=-1|OwnerPartId=1|Color=136|FontID=1|Text=compat"
            b"|Name=Probe|UniqueID=TIOMUSTF|location.y_frac=-00050001\x00"
        )
        terminal = _text_frame(b"|RECORD=0\x00")
        _replace_schlib_streams(self.sch, {
            "LibAdditional": _libadditional_frame(old["FileHeader"], 1),
            name: _text_frame(parameter) + terminal,
        })
        before = self._snapshots()
        options = dict(schlib_path=self.sch, fetcher=self._fetch, embed_3d=False)
        with patch("altium_monkey.altium_schlib.log.error"):
            strict = import_parts("C6186", **options, allow_duplicate_fields=False)
        self.assertEqual(strict.failed_count, 1)
        self._assert_schlib_diagnostic(strict.outcomes[0].error, name, 0)
        self.assertEqual(self._snapshots(), before)

        summary = import_parts("C6186", **options)
        self._ok(summary)
        warning = next(warning for warning in summary.outcomes[0].warnings if "location.y_frac" in warning)
        self._assert_schlib_diagnostic(warning, name, 0)
        retained = altium.AltiumSchLib(self.sch).symbols[0]
        probe = next(obj for obj in retained.objects if getattr(obj, "name", None) == "Probe")
        self.assertEqual((probe.location.y, probe.location.y_frac), (0, -50001))
        expected = _text_frame(parameter.replace(b"location.y_frac=-00050001", b"Location.Y_Frac=-50001"))
        self.assertEqual(_schlib_streams(self.sch)[name], expected + terminal)

    def test_read_repair_preserves_unrelated_streams_and_raw_pairs(self):
        self._seed_schlib()
        old = _schlib_streams(self.sch)
        stream = "C14663/Data"
        pairs = (b"", b"%UTF8%Probe=\xc2\xb1", b"Probe=\xb1", b"", b"location.y_frac=50000", b"")
        expected_data, _ = _with_comment_fields(old[stream], *pairs)
        dirty_data, index = _with_comment_fields(old[stream], b"LOCATION.Y_FRAC=10000", *pairs)
        header = old["FileHeader"][4:]
        extra = b"|RECORD=0||Marker=50000|\x00"
        margin_text = "|PINNAMEVERTICALMARGIN=12345".encode("utf-16-le")
        margin_payload = len(margin_text).to_bytes(4, "little") + margin_text
        updates = {
            stream: dirty_data,
            "FileHeader": _text_frame(header.replace(b"|Weight=", b"|weight=0|Weight=", 1)),
            "SectionKeys": _text_frame(old["SectionKeys"][4:].replace(b"|KeyCount=", b"|keycount=0|KeyCount=", 1)),
            "LibAdditional": _libadditional_frame(old["FileHeader"], 0),
            "C14663/Additional": _text_frame(extra.replace(b"|Marker=", b"|marker=10000|Marker=", 1)),
            "C14663/PinVerticalMarginData": encode_auxiliary_stream("PinVerticalMarginData", [("0", margin_payload)]),
            "Storage": _text_frame(b"|HEADER=Icon storage|Weight=0\x00"),
            "C14663/OpaqueBytes": b"\x80|MARKER=10000|MARKER=50000\x00\xff",
        }
        _replace_schlib_streams(self.sch, updates)
        before = self.sch.read_bytes()

        library, warnings = load_schlib(self.sch, work_dir=self.root)
        self.assertEqual(len(warnings), 4, warnings)
        for name, record_index in ((stream, index), ("FileHeader", 0), ("SectionKeys", 0), ("C14663/Additional", 0)):
            diagnostic = next(warning for warning in warnings if f"{name}," in warning)
            self._assert_schlib_diagnostic(diagnostic, name, record_index)
        expected = {**old, **updates, stream: expected_data, "FileHeader": old["FileHeader"],
                    "SectionKeys": old["SectionKeys"], "C14663/Additional": _text_frame(extra)}
        self.assertEqual(library._source_streams, expected)
        self.assertEqual(_comment_fraction(library.symbols[0]), 50000)
        self.assertEqual(self._snapshots(), {Path(self.sch.name): before})

    def test_nonduplicate_malformed_fields_keep_the_native_error(self):
        self._seed_schlib()
        index = _append_comment_fields(self.sch, b"BrokenField")
        before = self._snapshots()
        for allow_duplicate_fields in (True, False):
            with self.subTest(allow_duplicate_fields=allow_duplicate_fields):
                with self.assertRaisesRegex(ValueError, "invalid field pair") as failed:
                    list_library(schlib_path=self.sch, allow_duplicate_fields=allow_duplicate_fields)
                self._assert_schlib_diagnostic(str(failed.exception), "C14663/Data", index)
                self.assertNotIn("--no-allow-dup-fields", str(failed.exception))
        self.assertEqual(self._snapshots(), before)

    def test_per_part_checks_target_duplicate_fields_without_rewriting_a_skipped_file(self):
        self.sch = self.root / "C14663.SchLib"
        self._ok(import_parts("C14663", out_dir=self.root, per_part=True, fetcher=self._fetch, embed_3d=False))
        index = _append_comment_fields(self.sch, b"LOCATION.Y_FRAC=50000", b"location.y_frac=50000")
        original = self._snapshots()
        options = dict(out_dir=self.root, per_part=True, fetcher=self._fetch, embed_3d=False)
        compatible = import_parts("C14663", **options)
        self._ok(compatible, 0)
        self.assertEqual(compatible.skipped_count, 1)
        warnings = [warning for warning in compatible.outcomes[0].warnings if "location.y_frac" in warning.casefold()]
        self.assertEqual(len(warnings), 1, warnings)
        self._assert_schlib_diagnostic(warnings[0], "C14663/Data", index)
        strict = import_parts("C14663", **options, allow_duplicate_fields=False)
        self.assertEqual(strict.failed_count, 1)
        self._assert_schlib_diagnostic(strict.outcomes[0].error, "C14663/Data", index)
        self.assertEqual(self._snapshots(), original)

    def test_clean_schlib_load_and_skip_leave_source_and_warnings_unchanged(self):
        self._seed_schlib()
        before = self._snapshots()
        library, warnings = load_schlib(self.sch, work_dir=self.root)
        self.assertEqual(Path(library.filepath), self.sch)
        self.assertEqual(warnings, [])
        self.assertEqual(list_library(schlib_path=self.sch).warnings, [])

        def fetch_without_extended_pad_fields(cid, *, include_3d):
            part = self._fetch(cid, include_3d=include_3d)
            part.footprint_data["shape"] = [
                "~".join(line.split("~")[:17]) if line.startswith("PAD~") else line
                for line in part.footprint_data["shape"]
            ]
            return part

        options = dict(schlib_path=self.sch, fetcher=fetch_without_extended_pad_fields, embed_3d=False)
        compatible = import_parts("C14663", **options)
        strict = import_parts("C14663", **options, allow_duplicate_fields=False)
        self.assertEqual(compatible, strict)
        self.assertEqual(compatible.skipped_count, 1)
        self.assertEqual(compatible.outcomes[0].warnings, [])
        self.assertEqual(self._snapshots(), before)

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

    def test_pcblib_merge_preserves_unicode_exists_models_gbk_names_and_extra_streams(self):
        step1 = make_step_box(self.root, size=(1.6, 0.8, 0.8))
        step2 = make_step_box(self.root, size=(3.0, 2.0, 1.2))
        self._ok(
            self._import(
                "C14663",
                fetcher=lambda cid, *, include_3d: fixture_part(cid, include_3d=include_3d, step_bytes=step1),
                require_3d=True,
            )
        )

        # Mutate the existing PcbLib into a realistic legacy Altium library containing:
        # 1) Altium's "|UNICODE=EXISTSEMBED=TRUE|..." Chinese 3D model record (GBK bytes)
        # 2) A GBK-encoded Chinese footprint name in Library/Data + UTF-16 OLE storage
        # 3) Native Altium extra streams (EmbeddedFonts, PadViaLibrary, Textures, FileVersionInfo)
        with AltiumOleFile(str(self.pcb)) as ole:
            clsid = bytes(ole.root.clsid)
            streams = {"/".join(e): ole.openstream(e) for e in ole.listdir(streams=True, storages=False)}

        # Inject |UNICODE=EXISTS prefix + GBK model name into Library/Models/Data
        orig_mdata = streams["Library/Models/Data"]
        rec_len = struct.unpack("<I", orig_mdata[:4])[0]
        rec_body = orig_mdata[4 : 4 + rec_len]
        assert rec_body.startswith(b"EMBED=TRUE|")
        gbk_suffix = b"|NAME=2.54-1_4p\xc4\xb8.step|UNICODE__NAME=50,46,53,52,27597\x00"
        mutated_body = b"|UNICODE=EXISTS" + rec_body.split(b"|NAME=", 1)[0] + gbk_suffix
        unicode_model_record = struct.pack("<I", len(mutated_body)) + mutated_body
        streams["Library/Models/Data"] = unicode_model_record

        # Inject a GBK Chinese-named footprint into Library/Data + OLE storage
        gbk_fp_name = "GH1.25 4P 立贴"
        gbk_raw = gbk_fp_name.encode("gbk")
        gbk_subrecord = struct.pack("<I", 1 + len(gbk_raw)) + bytes([len(gbk_raw)]) + gbk_raw
        ld = streams["Library/Data"]
        hlen = struct.unpack("<I", ld[:4])[0]
        cnt_off = 4 + hlen
        old_cnt = struct.unpack("<I", ld[cnt_off : cnt_off + 4])[0]
        streams["Library/Data"] = (
            ld[:cnt_off] + struct.pack("<I", old_cnt + 1) + ld[cnt_off + 4 :] + gbk_subrecord
        )
        gbk_header_bytes = struct.pack("<I", 0)
        gbk_data_bytes = b"\x04\x00\x00\x00\x03raw"
        streams[f"{gbk_fp_name}/Header"] = gbk_header_bytes
        streams[f"{gbk_fp_name}/Data"] = gbk_data_bytes

        # Inject native Altium library-level auxiliary streams
        extra_streams = {
            "Library/EmbeddedFonts": b"\x01\x00\x00\x00FONT-RAW-PAYLOAD",
            "Library/PadViaLibrary/Header": b"\x01\x00\x00\x00",
            "Library/PadViaLibrary/Data": b"PADVIA-RAW-DATA",
            "Library/Textures/Header": b"\x00\x00\x00\x00",
            "Library/Textures/Data": b"TEXTURE-RAW",
            "FileVersionInfo/Header": b"\x01\x00\x00\x00",
            "FileVersionInfo/Data": b"VER-INFO-RAW",
        }
        streams.update(extra_streams)

        writer = AltiumOleWriter(clsid=clsid)
        for path, data in streams.items():
            writer.add_stream(path, data)
        writer.write(self.pcb)

        orig_c0603_streams = {k: v for k, v in streams.items() if k.startswith("C0603/")}
        orig_model0_bytes = streams["Library/Models/0"]

        # Append a new part with 3D model into the legacy PcbLib
        self._ok(
            self._import(
                "C6186",
                fetcher=lambda cid, *, include_3d: fixture_part(cid, include_3d=include_3d, step_bytes=step2),
                require_3d=True,
            )
        )

        # Verify byte-for-byte preservation of every legacy stream, model, GBK footprint, and auxiliary stream
        with AltiumOleFile(str(self.pcb)) as ole:
            merged_streams = {"/".join(e): ole.openstream(e) for e in ole.listdir(streams=True, storages=False)}

        for k, v in orig_c0603_streams.items():
            self.assertEqual(merged_streams[k], v, f"Retained footprint stream changed: {k}")
        self.assertEqual(merged_streams["Library/Models/0"], orig_model0_bytes)
        self.assertTrue(merged_streams["Library/Models/Data"].startswith(unicode_model_record))
        self.assertEqual(merged_streams[f"{gbk_fp_name}/Header"], gbk_header_bytes)
        self.assertEqual(merged_streams[f"{gbk_fp_name}/Data"], gbk_data_bytes)
        for k, v in extra_streams.items():
            self.assertEqual(merged_streams[k], v, f"Extra stream lost or altered: {k}")

        declared = read_pcblib_footprint_names(self.pcb)
        self.assertEqual(declared[:2], ["C0603", gbk_fp_name])
        self.assertEqual(len(declared), 3)

        # Verify subsequent conflict checks against the mutated legacy library still work cleanly
        existing_conflict = self._import("C14664", fetcher=self._share_cap_footprint, on_conflict="error", embed_3d=False)
        self.assertEqual(existing_conflict.failed_count, 1)
        self.assertIn("conflict", existing_conflict.outcomes[0].error)

        # Verify full AltiumPcbLib readback still loads the newly added C6186 cleanly with its STEP
        reloaded = altium.AltiumPcbLib(self.pcb)
        self.assertEqual(len(_payloads(reloaded)), 2)

    def test_pcblib_merge_handles_long_name_section_keys_and_storage_collision(self):
        prefix = "CONN-SMD_32P-P0.50_LONGPREFIX_"  # 30 chars
        name_a = prefix + "ALPHA_VARIANT"
        name_b = prefix + "BETA_VARIANT"

        def get(cid, *, include_3d):
            part = fixture_part("C14663" if cid == "C14663" else "C6186", include_3d=False)
            part.lcsc = cid
            part.footprint_name = name_a if cid == "C14663" else name_b
            return part

        self._ok(self._import("C14663", fetcher=get, embed_3d=False))
        self._ok(self._import("C6186", fetcher=get, embed_3d=False))

        reloaded = altium.AltiumPcbLib(self.pcb)
        self.assertEqual([fp.name for fp in reloaded.footprints], [name_a, name_b])
        self.assertEqual(read_pcblib_footprint_names(self.pcb), [name_a, name_b])

    def test_pcblib_overwrite_preserves_shared_model_and_cleans_orphan_model(self):
        step_shared = make_step_box(self.root, size=(1.6, 0.8, 0.8))
        step_new = make_step_box(self.root, size=(2.2, 1.1, 0.9))

        self._ok(
            self._import(
                ["C14663", "C6186"],
                fetcher=lambda cid, *, include_3d: fixture_part(cid, include_3d=include_3d, step_bytes=step_shared),
                require_3d=True,
            ),
            2,
        )
        # Share C14663's model GUID inside C6186's Data stream too so overwriting C14663
        # must preserve the shared model while dropping any non-shared model.
        pcb_before = altium.AltiumPcbLib(self.pcb)
        fp_c14 = pcb_before.footprints[0]
        fp_c61 = pcb_before.footprints[1]
        shared_guid = fp_c14.component_bodies[0].model_id.encode("ascii")
        with AltiumOleFile(str(self.pcb)) as ole:
            clsid = bytes(ole.root.clsid)
            streams = {"/".join(e): ole.openstream(e) for e in ole.listdir(streams=True, storages=False)}
        fp2_data_key = next(k for k in streams if k.startswith(f"{fp_c61.name[:31]}") and k.endswith("/Data"))
        streams[fp2_data_key] = streams[fp2_data_key] + b"|" + shared_guid
        writer = AltiumOleWriter(clsid=clsid)
        for path, data in streams.items():
            writer.add_stream(path, data)
        writer.write(self.pcb)

        self._ok(
            self._import(
                "C14663",
                fetcher=lambda cid, *, include_3d: fixture_part(cid, include_3d=include_3d, step_bytes=step_new),
                on_conflict="overwrite",
                require_3d=True,
            )
        )
        # Shared model must be kept (2 retained + 1 newly added = 3 total models)
        with AltiumOleFile(str(self.pcb)) as ole:
            mcount = struct.unpack("<I", ole.openstream(["Library", "Models", "Header"])[:4])[0]
        self.assertEqual(mcount, 3)

    def test_merge_with_restyle_false_syncs_new_fonts_into_existing_schlib(self):
        self._seed_schlib("C14663", restyle=True)
        before_sch = altium.AltiumSchLib(self.sch)
        old_pins = _pin_styles(before_sch, before_sch.symbols[0])

        summary = import_parts(
            "C6186",
            schlib_path=self.sch,
            fetcher=self._fetch,
            embed_3d=False,
            restyle=False,
        )
        self._ok(summary)
        reloaded = altium.AltiumSchLib(self.sch)
        self.assertEqual([s.name for s in reloaded.symbols], ["C14663", "C6186"])
        self.assertEqual(_pin_styles(reloaded, reloaded.symbols[0]), old_pins)
        self.assertTrue(reloaded._header_table_coherent)
        self.assertGreaterEqual(len(reloaded.font_manager.fonts), len(before_sch.font_manager.fonts))

    def test_pcblib_merge_handles_multichunk_singlechunk_and_empty_toc_without_duplicates(self):
        # 1) Multi-chunk per-footprint TOC produced by AltiumPcbLib.save()
        base_multi = self.root / "multi.PcbLib"
        lib = altium.AltiumPcbLib()
        lib.add_footprint("FP1")
        lib.add_footprint("FP2")
        lib.save(base_multi)

        incoming_fp2 = self.root / "in_fp2.PcbLib"
        in_lib = altium.AltiumPcbLib()
        fp2_new = in_lib.add_footprint("FP2")
        fp2_new.description = "updated-fp2"
        in_lib.save(incoming_fp2)

        merged_multi = self.root / "merged_multi.PcbLib"
        merge_pcblib_raw(base_multi, incoming_fp2, merged_multi, removed_name="FP2")
        with AltiumOleFile(str(merged_multi)) as ole:
            toc_raw = ole.openstream(["Library", "ComponentParamsTOC", "Data"])
        parsed_toc = PcbLibComponentParamsToc.from_bytes(toc_raw)
        self.assertEqual([entry.name for entry in parsed_toc.entries], ["FP1", "FP2"])
        lines, _, _, multi_chunk, trailing = _parse_toc_lines(toc_raw)
        self.assertTrue(multi_chunk)
        self.assertEqual(trailing, b"")
        self.assertEqual(len(lines), 2)

        # 2) Altium native single-chunk \r\n TOC stream
        base_single = self.root / "single.PcbLib"
        with AltiumOleFile(str(base_multi)) as ole:
            clsid = bytes(ole.root.clsid)
            streams = {"/".join(e): ole.openstream(e) for e in ole.listdir(streams=True, storages=False)}
        single_body = (
            b"Name=FP1|Pad Count=0|Height=0|Description=orig1\r\n"
            b"Name=FP2|Pad Count=0|Height=0|Description=orig2\r\n\x00"
        )
        streams["Library/ComponentParamsTOC/Data"] = struct.pack("<I", len(single_body)) + single_body
        writer = AltiumOleWriter(clsid=clsid)
        for path, payload in streams.items():
            writer.add_stream(path, payload)
        writer.write(base_single)

        merged_single = self.root / "merged_single.PcbLib"
        merge_pcblib_raw(base_single, incoming_fp2, merged_single, removed_name="FP2")
        with AltiumOleFile(str(merged_single)) as ole:
            single_toc_raw = ole.openstream(["Library", "ComponentParamsTOC", "Data"])
        lines, ended_crlf, had_nul, multi_chunk, trailing = _parse_toc_lines(single_toc_raw)
        self.assertFalse(multi_chunk)
        self.assertTrue(ended_crlf)
        self.assertTrue(had_nul)
        self.assertEqual(trailing, b"")
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[0].startswith(b"Name=FP1|"))
        self.assertTrue(lines[1].startswith(b"Name=FP2|"))

        # 3) Empty b"" TOC stream must not raise ValueError
        base_empty_toc = self.root / "empty_toc.PcbLib"
        streams["Library/ComponentParamsTOC/Data"] = b""
        writer = AltiumOleWriter(clsid=clsid)
        for path, payload in streams.items():
            writer.add_stream(path, payload)
        writer.write(base_empty_toc)

        incoming_fp3 = self.root / "in_fp3.PcbLib"
        in_lib3 = altium.AltiumPcbLib()
        in_lib3.add_footprint("FP3")
        in_lib3.save(incoming_fp3)

        merged_empty = self.root / "merged_empty.PcbLib"
        merge_pcblib_raw(base_empty_toc, incoming_fp3, merged_empty)
        with AltiumOleFile(str(merged_empty)) as ole:
            empty_merged_toc = ole.openstream(["Library", "ComponentParamsTOC", "Data"])
        lines, _, _, _, trailing = _parse_toc_lines(empty_merged_toc)
        self.assertEqual(trailing, b"")
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith(b"Name=FP3|"))

    def test_libadditional_duplicate_field_is_repaired_and_reports_cli_hint_when_strict(self):
        self._seed_schlib()
        old = _schlib_streams(self.sch)
        dirty_libadd = _libadditional_frame(old["FileHeader"], 0).replace(
            b"|Weight=0", b"|weight=0|Weight=0", 1
        )
        # Recompute frame length prefix after replacing bytes
        dirty_payload = dirty_libadd[4:]
        _replace_schlib_streams(self.sch, {"LibAdditional": _text_frame(dirty_payload)})
        before = self._snapshots()

        with self.assertRaisesRegex(ValueError, "(?i)duplicate field") as failed:
            load_schlib(self.sch, allow_duplicate_fields=False, work_dir=self.root)
        self._assert_schlib_diagnostic(str(failed.exception), "LibAdditional", 0)
        self.assertIn("--no-allow-dup-fields", str(failed.exception))
        self.assertEqual(self._snapshots(), before)

        repaired, warnings = load_schlib(self.sch, allow_duplicate_fields=True, work_dir=self.root)
        self.assertEqual(len(warnings), 1, warnings)
        self._assert_schlib_diagnostic(warnings[0], "LibAdditional", 0)
        self.assertEqual([s.name for s in repaired.symbols], ["C14663"])

        summary = import_parts("C6186", schlib_path=self.sch, fetcher=self._fetch, embed_3d=False)
        self._ok(summary)
        self.assertEqual(list_library(schlib_path=self.sch, allow_duplicate_fields=False).warnings, [])

    def test_publish_succeeds_even_when_stale_pid_tmp_file_exists(self):
        stale = self.sch.with_name(f"{self.sch.name}.{os.getpid()}.jlc2adtmp")
        stale.write_bytes(b"leftover")
        summary = import_parts("C14663", schlib_path=self.sch, fetcher=self._fetch, embed_3d=False)
        self._ok(summary)
        self.assertTrue(self.sch.exists())
        self.assertEqual(stale.read_bytes(), b"leftover")

    def test_pcblib_merge_handles_lf_only_toc_nul_placeholder_and_claimed_ole_keys(self):
        # 1) LF-only TOC stream parses all footprint entries cleanly.
        lf_body = (
            b"Name=FP1|Pad Count=2|Height=0|Description=one\n"
            b"Name=FP2|Pad Count=4|Height=0|Description=two\n\x00"
        )
        lf_toc = struct.pack("<I", len(lf_body)) + lf_body
        lines, ended_crlf, had_nul, multi_chunk, trailing = _parse_toc_lines(lf_toc)
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[0].startswith(b"Name=FP1|"))
        self.assertTrue(lines[1].startswith(b"Name=FP2|"))
        self.assertTrue(ended_crlf)
        self.assertTrue(had_nul)
        self.assertFalse(multi_chunk)
        self.assertEqual(trailing, b"")

        # 2) NUL-only <4B placeholder TOC streams are treated as empty; non-NUL <4B still fails.
        for nul_payload in (b"\x00", b"\x00\x00", b"\x00\x00\x00"):
            with self.subTest(nul_payload=nul_payload):
                self.assertEqual(_parse_toc_lines(nul_payload), ([], True, True, False, b""))
        with self.assertRaises(ValueError):
            _parse_toc_lines(b"ab")

        # 3) _resolve_existing_storage never resolves a 31-char truncated storage claimed by another footprint.
        prefix31 = "CONN-SMD_32P-P0.50_LONGPREFIX_X"  # 31 chars
        claimed_a = prefix31 + "_ALPHA"
        other_b = prefix31 + "_BETA"
        section_keys = [_SectionKeyEntryRaw(raw_pair=b"", full_name=claimed_a, ole_key=prefix31)]
        roots = {prefix31.casefold(): prefix31}
        self.assertEqual(_resolve_existing_storage(claimed_a, section_keys, roots), prefix31)
        self.assertIsNone(_resolve_existing_storage(other_b, section_keys, roots))
