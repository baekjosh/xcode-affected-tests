"""Shared error types for xcode-affected-tests."""
from __future__ import annotations


class SelectorError(RuntimeError):
    """Fail-closed operational or configuration error."""


class CommentSpanMismatch(ValueError):
    """A lexed comment span did not match the source line."""


class LocalizationTableUnreadable(ValueError):
    """A .strings or .stringsdict localization table could not be parsed."""
