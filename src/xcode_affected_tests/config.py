"""Configuration model and loader for xcode-affected-tests."""
from __future__ import annotations

from dataclasses import dataclass, fields
import json
from pathlib import Path
import sys
from typing import Any

from .errors import SelectorError

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover - Python 3.10 fallback
    tomllib = None  # type: ignore[assignment]

DEFAULT_PACKAGE_MANIFEST = "Package.swift"
DEFAULT_NON_TARGET_ROOTS = ("Scripts/", "Tools/")
DEFAULT_MAX_SELECTED_CLASSES = 400
DEFAULT_MAX_SELECTED_UI_CLASSES = 12
DEFAULT_MAX_HELPER_DEPTH = 2
DEFAULT_MIN_UI_LITERAL_CHARS = 4
DEFAULT_MAX_UI_LITERAL_PRODUCTION_FILES = 2
DEFAULT_MAX_UI_LITERAL_UI_FILES = 2
DEFAULT_MAX_CACHE_ENTRIES = 16000


@dataclass(frozen=True)
class SelectorConfig:
    project: str | None = None
    package_manifest: str = DEFAULT_PACKAGE_MANIFEST
    non_target_roots: tuple[str, ...] = DEFAULT_NON_TARGET_ROOTS
    max_selected_classes: int = DEFAULT_MAX_SELECTED_CLASSES
    max_selected_ui_classes: int = DEFAULT_MAX_SELECTED_UI_CLASSES
    max_helper_depth: int = DEFAULT_MAX_HELPER_DEPTH
    min_ui_literal_chars: int = DEFAULT_MIN_UI_LITERAL_CHARS
    max_ui_literal_production_files: int = DEFAULT_MAX_UI_LITERAL_PRODUCTION_FILES
    max_ui_literal_ui_files: int = DEFAULT_MAX_UI_LITERAL_UI_FILES
    max_cache_entries: int = DEFAULT_MAX_CACHE_ENTRIES
    cache_dir: str | None = None


_VALID_KEYS = frozenset(field.name for field in fields(SelectorConfig))
_MIN_INT_BOUNDS = {
    "max_selected_classes": 1,
    "max_selected_ui_classes": 1,
    "max_helper_depth": 0,
    "min_ui_literal_chars": 1,
    "max_ui_literal_production_files": 1,
    "max_ui_literal_ui_files": 1,
    "max_cache_entries": 1,
}


def _unwrap_section(raw: dict[str, Any]) -> dict[str, Any]:
    tool = raw.get("tool")
    if isinstance(tool, dict) and isinstance(tool.get("xcode-affected-tests"), dict):
        return tool["xcode-affected-tests"]
    section = raw.get("xcode-affected-tests")
    if isinstance(section, dict):
        return section
    return raw


def _normalize_roots(value: Any) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)) or not all(isinstance(item, str) for item in value):
        raise SelectorError("config 'non_target_roots' must be a list of strings")
    roots: list[str] = []
    for item in value:
        cleaned = item.strip().lstrip("./")
        if not cleaned:
            raise SelectorError("config 'non_target_roots' entries must be non-empty")
        roots.append(cleaned if cleaned.endswith("/") else cleaned + "/")
    return tuple(roots)


def _validate_int(key: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise SelectorError(f"config '{key}' must be an integer")
    minimum = _MIN_INT_BOUNDS[key]
    if value < minimum:
        raise SelectorError(f"config '{key}' must be >= {minimum}")
    return value


def _validate_optional_str(key: str, value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise SelectorError(f"config '{key}' must be a non-empty string or null")
    return value.strip()


def load_config(path: Path) -> SelectorConfig:
    """Load SelectorConfig from a TOML (Python 3.11+) or JSON file."""
    try:
        raw_bytes = path.read_bytes()
    except OSError as error:
        raise SelectorError(f"cannot read config {path}: {error}") from error

    suffix = path.suffix.lower()
    if suffix == ".json":
        try:
            parsed = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise SelectorError(f"invalid JSON config {path}: {error}") from error
    elif suffix == ".toml":
        if tomllib is None:
            raise SelectorError("TOML config requires Python 3.11+ (use JSON on Python 3.10)")
        try:
            parsed = tomllib.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
            raise SelectorError(f"invalid TOML config {path}: {error}") from error
    else:
        raise SelectorError(f"unsupported config extension '{suffix}' (expected .toml or .json)")

    if not isinstance(parsed, dict):
        raise SelectorError(f"config {path} must define a table or JSON object")

    section = _unwrap_section(parsed)
    unknown = sorted(set(section) - _VALID_KEYS)
    if unknown:
        raise SelectorError(f"unknown config key(s) in {path}: {', '.join(unknown)}")

    kwargs: dict[str, Any] = {}
    for key, value in section.items():
        if key in ("project", "cache_dir"):
            kwargs[key] = _validate_optional_str(key, value)
        elif key == "package_manifest":
            validated = _validate_optional_str(key, value)
            if validated is None:
                raise SelectorError("config 'package_manifest' cannot be null")
            kwargs[key] = validated
        elif key == "non_target_roots":
            kwargs[key] = _normalize_roots(value)
        elif key in _MIN_INT_BOUNDS:
            kwargs[key] = _validate_int(key, value)

    return SelectorConfig(**kwargs)
