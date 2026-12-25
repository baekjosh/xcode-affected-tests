"""Zero-dependency, zero-build class-level selective test runner for Xcode and SwiftPM."""
from __future__ import annotations

from .config import SelectorConfig, load_config
from .errors import CommentSpanMismatch, LocalizationTableUnreadable, SelectorError
from .selector import Index, Selection, report, select

__version__ = "0.1.0"

__all__ = [
    "CommentSpanMismatch",
    "Index",
    "LocalizationTableUnreadable",
    "Selection",
    "SelectorConfig",
    "SelectorError",
    "__version__",
    "load_config",
    "report",
    "select",
]
