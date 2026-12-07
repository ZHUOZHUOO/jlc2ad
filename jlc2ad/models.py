"""Data exchanged between download, conversion, and library operations."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from altium_monkey import AltiumPcbLib, AltiumSchLib


@dataclass(frozen=True)
class StyleProfile:
    font_family: str = "Times New Roman"
    pin_font_size_pt: int = 10
    blue_text_colors: tuple[str, ...] = ("#0000FF", "#000080")
    blue_text_replacement: str = "#880000"


@dataclass
class FetchedModel:
    uuid: str
    source_transform: dict[str, Any]
    status: Literal["downloaded", "missing"] = "missing"
    step_bytes: bytes | None = None
    obj_bytes: bytes | None = None
    filename: str = ""
    source_url: str = ""
    error: str | None = None


@dataclass
class FetchedPart:
    lcsc: str
    title: str
    description: str
    source_url: str
    symbol_uuid: str
    footprint_uuid: str
    footprint_name: str
    parameters: dict[str, Any]
    symbol_data: dict[str, Any]
    footprint_data: dict[str, Any]
    models: list[FetchedModel] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    subparts: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class ConvertedPart:
    lcsc: str
    schlib: AltiumSchLib
    pcblib: AltiumPcbLib
    symbol_name: str
    footprint_name: str
    design_item_id: str
    comment: str
    pin_count: int
    pad_count: int
    embedded_model_count: int = 0
    blockers: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


@dataclass
class PartOutcome:
    lcsc: str
    status: Literal["succeeded", "failed", "skipped"] = "succeeded"
    symbol_action: str | None = None
    footprint_action: str | None = None
    step_action: str | None = None
    paths: list[str] = field(default_factory=list)
    error: str | None = None
    blockers: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


@dataclass
class ImportSummary:
    outcomes: list[PartOutcome] = field(default_factory=list)
    schlib_path: str | None = None
    pcblib_path: str | None = None
    step_dir: str | None = None
    out_dir: str | None = None

    @property
    def succeeded_count(self) -> int:
        return sum(item.status == "succeeded" for item in self.outcomes)

    @property
    def failed_count(self) -> int:
        return sum(item.status == "failed" for item in self.outcomes)

    @property
    def skipped_count(self) -> int:
        return sum(item.status == "skipped" for item in self.outcomes)


@dataclass
class InspectResult:
    lcsc: str
    design_item_id: str = ""
    comment: str = ""
    footprint_name: str = ""
    pin_count: int = 0
    pad_count: int = 0
    available_model_count: int = 0
    embedded_model_count: int = 0
    convertible: bool = False
    blockers: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    error: str | None = None


@dataclass
class LibraryInventory:
    schlib_path: str | None = None
    pcblib_path: str | None = None
    symbols: list[dict[str, Any]] = field(default_factory=list)
    footprints: list[dict[str, Any]] = field(default_factory=list)
    embedded_model_count: int = 0
    symbol_count: int = 0
    footprint_count: int = 0
    warnings: list[str] = field(default_factory=list)


@dataclass
class SearchItem:
    lcsc: str
    manufacturer_part: str = ""
    title: str = ""
    manufacturer: str = ""
    footprint: str = ""
    description: str = ""
    category: str = ""
    part_class: str = ""
    has_3d: bool = False
    model_uuid: str = ""
    model_title: str = ""
    datasheet_url: str = ""
    image_url: str = ""


@dataclass
class SearchResult:
    query: str
    page: int = 1
    page_size: int = 20
    total_count: int = 0
    items: list[SearchItem] = field(default_factory=list)
    source_host: str = ""


@dataclass
class PreviewLayer:
    id: str
    name: str
    display_name: str
    role: str
    color: str
    primitive_count: int = 0


@dataclass
class PreviewModel3D:
    bounds_mm: list[float]
    vertices: list[float]
    triangles: list[int]
    pad_outlines_mm: list[dict[str, Any]] = field(default_factory=list)
    silkscreen_lines_mm: list[float] = field(default_factory=list)
    model_count: int = 0
    triangle_count: int = 0
    decimated: bool = False
    materials: list[list[float]] = field(default_factory=list)
    triangle_materials: list[int] = field(default_factory=list)
    source_format: str = "step"


@dataclass
class PartPreview:
    lcsc: str
    design_item_id: str = ""
    comment: str = ""
    footprint_name: str = ""
    title: str = ""
    description: str = ""
    manufacturer: str = ""
    datasheet_url: str = ""
    pin_count: int = 0
    pad_count: int = 0
    available_model_count: int = 0
    embedded_model_count: int = 0
    has_3d_model: bool = False
    convertible: bool = False
    blockers: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    error: str | None = None
    schematic_svg: str | None = None
    part_count: int = 1
    schematic_part_svgs: list[str] = field(default_factory=list)
    footprint_svg: str | None = None
    footprint_layers: list[PreviewLayer] = field(default_factory=list)
    model_3d: PreviewModel3D | None = None


@dataclass
class LibPkgDocument:
    raw_path: str
    resolved_path: str
    kind: Literal["schlib", "pcblib", "other"]
    exists: bool = False
    relocated: bool = False


@dataclass
class LibPkgInfo:
    libpkg_path: str
    name: str
    output_intlib_path: str
    output_exists: bool = False
    is_stale: bool = False
    schlib_paths: list[str] = field(default_factory=list)
    pcblib_paths: list[str] = field(default_factory=list)
    other_documents: list[LibPkgDocument] = field(default_factory=list)
    missing_documents: list[LibPkgDocument] = field(default_factory=list)
    relocated_documents: list[LibPkgDocument] = field(default_factory=list)
    matched_targets: list[str] = field(default_factory=list)


@dataclass
class IntLibCompileResult:
    libpkg_path: str
    intlib_path: str
    schlib_count: int = 0
    pcblib_count: int = 0
    component_count: int = 0
    linked_footprint_count: int = 0
    unique_footprint_count: int = 0
    missing_footprints: list[str] = field(default_factory=list)
    output_size_bytes: int = 0
    backup_path: str | None = None
    elapsed_seconds: float = 0.0
    warnings: list[str] = field(default_factory=list)
    compile_backend: str = "native"
    reloaded_in_altium: bool = False
