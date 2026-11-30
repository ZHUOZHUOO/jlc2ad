"""Offline source snapshots and a small, reproducible STEP model for tests."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from jlc2ad.models import FetchedModel, FetchedPart

FIXTURE_DIR = Path(__file__).with_name("fixtures")
PART_IDS = (
    "C14663", "C6186", "C194919", "C3001962", "C5215922", "C54905900",
    "C527477", "C54110342", "C3911470", "C79313", "C30170178", "C55223571",
)


def fixture_data(cid: str) -> dict:
    return json.loads((FIXTURE_DIR / f"{cid}.json").read_text(encoding="utf-8"))


def fixture_part(
    cid: str, *, include_3d: bool = True, step_bytes: bytes | None = None
) -> FetchedPart:
    data = fixture_data(cid)
    manifest = data["manifest"]
    models = []
    if include_3d:
        for record in manifest["models"]:
            if record.get("source_kind") == "user_requested_local_derivative":
                continue
            models.append(FetchedModel(
                uuid=record["uuid"],
                source_transform=record["source_transform"],
                status="downloaded" if step_bytes is not None else "missing",
                step_bytes=step_bytes,
                filename=Path(record["path"]).name if record.get("path") else f"{cid}.step",
                source_url=record.get("source_url", ""),
                error=None if step_bytes is not None else "Fixture contains no STEP payload",
            ))
    return FetchedPart(
        lcsc=cid,
        title=manifest["title"],
        description=manifest["description"],
        source_url=manifest["source_url"],
        symbol_uuid=manifest["symbol_uuid"],
        footprint_uuid=manifest["footprint_uuid"],
        footprint_name=manifest["footprint_name"],
        parameters=manifest["parameters"],
        symbol_data=data["symbol"],
        footprint_data=data["footprint"],
        models=models,
        warnings=list(manifest["warnings"]),
    )


def make_step_box(
    temp_dir: Path,
    *,
    origin: tuple[float, float, float] = (0.0, 0.0, 0.0),
    size: tuple[float, float, float] = (1.6, 0.8, 0.8),
) -> bytes:
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.Message import Message
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer

    shape = BRepPrimAPI_MakeBox(gp_Pnt(*origin), *size).Shape()
    writer = STEPControl_Writer()
    printers = Message.DefaultMessenger_s().ChangePrinters()
    original = list(printers)
    printers.Clear()
    try:
        if writer.Transfer(shape, STEPControl_AsIs) != IFSelect_RetDone:
            raise AssertionError("OpenCASCADE could not transfer the test box")
        with TemporaryDirectory(dir=temp_dir) as scratch:
            path = Path(scratch) / "box.step"
            if writer.Write(str(path)) != IFSelect_RetDone:
                raise AssertionError("OpenCASCADE could not write the test box")
            return path.read_bytes()
    finally:
        for printer in original:
            printers.Append(printer)


class FixtureChecks(unittest.TestCase):
    def test_all_source_snapshots_can_construct_parts_without_legacy_libraries(self):
        self.assertEqual({p.stem for p in FIXTURE_DIR.glob("*.json")}, set(PART_IDS))
        for cid in PART_IDS:
            with self.subTest(cid=cid):
                data = fixture_data(cid)
                part = fixture_part(cid)
                self.assertEqual(data["manifest"]["lcsc"], part.lcsc)
                self.assertTrue(data["component"])
                self.assertEqual(part.symbol_data, data["symbol"])
                self.assertEqual(part.footprint_data, data["footprint"])
                self.assertTrue(all(model.status == "missing" for model in part.models))
                self.assertFalse(fixture_part(cid, include_3d=False).models)
        self.assertFalse(fixture_part("C30170178", step_bytes=b"generated").models)
        self.assertEqual({p.suffix for p in FIXTURE_DIR.iterdir()}, {".json"})
