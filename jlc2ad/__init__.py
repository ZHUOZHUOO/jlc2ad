"""Convert LCSC components to native Altium Designer libraries."""

from .models import (
    ConvertedPart,
    FetchedModel,
    FetchedPart,
    ImportSummary,
    InspectResult,
    LibraryInventory,
    PartOutcome,
    PartPreview,
    PreviewLayer,
    PreviewModel3D,
    SearchItem,
    SearchResult,
    StyleProfile,
)

__version__ = "1.1.0"

__all__ = [
    "ConvertedPart",
    "FetchedModel",
    "FetchedPart",
    "ImportSummary",
    "InspectResult",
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
