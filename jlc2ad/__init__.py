"""Convert LCSC components to native Altium Designer libraries."""

from .models import (
    ConvertedPart,
    FetchedModel,
    FetchedPart,
    ImportSummary,
    InspectResult,
    IntLibCompileResult,
    LibPkgDocument,
    LibPkgInfo,
    LibraryInventory,
    PartOutcome,
    PartPreview,
    PreviewLayer,
    PreviewModel3D,
    SearchItem,
    SearchResult,
    StyleProfile,
)

__version__ = "1.3.0"

__all__ = [
    "ConvertedPart",
    "FetchedModel",
    "FetchedPart",
    "ImportSummary",
    "InspectResult",
    "IntLibCompileResult",
    "LibPkgDocument",
    "LibPkgInfo",
    "LibraryInventory",
    "PartOutcome",
    "PartPreview",
    "PreviewLayer",
    "PreviewModel3D",
    "SearchItem",
    "SearchResult",
    "StyleProfile",
    "__version__",
]
