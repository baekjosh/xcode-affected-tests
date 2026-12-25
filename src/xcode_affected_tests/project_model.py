"""Xcode .pbxproj parser supporting Xcode 16 synchronized groups, explicit phases, and platform detection."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import posixpath
import re
import subprocess
from typing import Any

from .errors import SelectorError

UNIT_PRODUCT_TYPE = "com.apple.product-type.bundle.unit-test"
UI_PRODUCT_TYPE = "com.apple.product-type.bundle.ui-testing"
TEST_PRODUCT_TYPES = frozenset({UNIT_PRODUCT_TYPE, UI_PRODUCT_TYPE})
MAX_PATH_DEPTH = 32
PLUTIL_TIMEOUT_SECONDS = 60

_BUILD_SETTING_VAR = re.compile(r"^\$[\(\{][^)\}]*[\)\}]$")


def _collect_build_setting(
    config_list_id: str | None,
    objects: dict[str, Any],
    key: str,
) -> list[str]:
    if not config_list_id:
        return []
    config_list = objects.get(config_list_id)
    if not isinstance(config_list, dict):
        return []
    config_ids = config_list.get("buildConfigurations", [])
    default_name = config_list.get("defaultConfigurationName")
    configs = [objects[cid] for cid in config_ids if isinstance(objects.get(cid), dict)]
    if default_name:
        preferred = [cfg for cfg in configs if cfg.get("name") == default_name]
        if preferred:
            configs = preferred + [cfg for cfg in configs if cfg not in preferred]
    for cfg in configs:
        settings = cfg.get("buildSettings", {})
        if not isinstance(settings, dict):
            continue
        raw = settings.get(key)
        tokens: list[str] = []
        if isinstance(raw, str):
            tokens.extend(raw.split())
        elif isinstance(raw, list):
            for item in raw:
                if isinstance(item, str):
                    tokens.extend(item.split())
        cleaned = [token for token in tokens if token and not _BUILD_SETTING_VAR.match(token)]
        if cleaned:
            return cleaned
    return []


def _platform_from_sdk(sdk: str) -> str | None:
    lower = sdk.lower()
    if lower.startswith("macosx"):
        return "macos"
    if lower.startswith(("iphoneos", "iphonesimulator")):
        return "ios"
    if lower.startswith(("appletvos", "appletvsimulator")):
        return "tvos"
    if lower.startswith(("watchos", "watchsimulator")):
        return "watchos"
    if lower.startswith(("xros", "xrsimulator")):
        return "visionos"
    return None


def _platforms_from_tokens(tokens: list[str]) -> frozenset[str]:
    detected: set[str] = set()
    for token in tokens:
        mapped = _platform_from_sdk(token)
        if mapped:
            detected.add(mapped)
    return frozenset(detected)


def _detect_platforms(
    target_item: dict[str, Any],
    project_item: dict[str, Any] | None,
    objects: dict[str, Any],
) -> frozenset[str]:
    """Detect target platform set using strict Xcode build-setting precedence:
    target.SUPPORTED_PLATFORMS -> target.SDKROOT -> project.SUPPORTED_PLATFORMS -> project.SDKROOT."""
    target_cfg = target_item.get("buildConfigurationList")
    project_cfg = project_item.get("buildConfigurationList") if project_item else None

    for cfg_list, key in (
        (target_cfg, "SUPPORTED_PLATFORMS"),
        (target_cfg, "SDKROOT"),
        (project_cfg, "SUPPORTED_PLATFORMS"),
        (project_cfg, "SDKROOT"),
    ):
        found = _platforms_from_tokens(_collect_build_setting(cfg_list, objects, key))
        if found:
            return found

    return frozenset({"unknown"})


def _load_pbxproj_json(text: str, project_label: str) -> dict[str, Any]:
    try:
        result = subprocess.run(
            ["plutil", "-convert", "json", "-o", "-", "-"],
            input=text.encode("utf-8"),
            capture_output=True,
            timeout=PLUTIL_TIMEOUT_SECONDS,
            check=False,
        )
    except FileNotFoundError as error:
        if text.lstrip().startswith("{"):
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError:
                pass
            else:
                if isinstance(parsed, dict) and isinstance(parsed.get("objects"), dict):
                    return parsed
        raise SelectorError(
            f"plutil is required to parse {project_label} (macOS tool not found)"
        ) from error

    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise SelectorError(f"{project_label} is not a readable property list: {detail}")
    try:
        parsed = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise SelectorError(f"{project_label} converted to invalid JSON: {error}") from error
    if not isinstance(parsed, dict) or not isinstance(parsed.get("objects"), dict):
        raise SelectorError(f"{project_label} is missing an 'objects' dictionary")
    return parsed


@dataclass
class ProjectModel:
    """Target membership and metadata from an Xcode project.pbxproj file."""

    roots: list[tuple[str, set[str], dict[str, list[str]]]] = field(default_factory=list)
    explicit_sources: dict[str, set[str]] = field(default_factory=dict)
    explicit_resources: dict[str, set[str]] = field(default_factory=dict)
    target_types: dict[str, str] = field(default_factory=dict)
    target_platforms: dict[str, frozenset[str]] = field(default_factory=dict)
    local_packages: list[str] = field(default_factory=list)
    _roots_by_path: dict[str, list[tuple[set[str], dict[str, frozenset[str]]]]] = field(
        default_factory=dict, repr=False
    )
    _explicit_all: dict[str, set[str]] = field(default_factory=dict, repr=False)
    _targets_cache: dict[str, frozenset[str]] = field(default_factory=dict, repr=False)

    @classmethod
    def parse(
        cls,
        text: str,
        project_label: str = "project.pbxproj",
        source_root: str = "",
    ) -> "ProjectModel":
        plist = _load_pbxproj_json(text, project_label)
        objects: dict[str, Any] = plist["objects"]
        root_object_id = plist.get("rootObject")
        project_item = objects.get(root_object_id) if isinstance(root_object_id, str) else None
        if not isinstance(project_item, dict):
            project_item = next(
                (item for item in objects.values() if isinstance(item, dict) and item.get("isa") == "PBXProject"),
                None,
            )

        parents: dict[str, str] = {}
        for identifier, item in objects.items():
            if not isinstance(item, dict):
                continue
            for child in item.get("children", []):
                if isinstance(child, str):
                    parents[child] = identifier

        def with_source_root(rel_path: str) -> str:
            if not source_root:
                return posixpath.normpath(rel_path) if rel_path else ""
            joined = posixpath.join(source_root, rel_path) if rel_path else source_root
            return posixpath.normpath(joined)

        def path_of(identifier: str, depth: int = 0) -> str | None:
            if depth > MAX_PATH_DEPTH:
                return None
            item = objects.get(identifier)
            if not isinstance(item, dict):
                return None
            tree = item.get("sourceTree", "<group>")
            own = item.get("path", "")
            if tree == "SOURCE_ROOT":
                return with_source_root(own) if own else source_root
            if tree != "<group>":
                return None
            parent = parents.get(identifier)
            base = path_of(parent, depth + 1) if parent else source_root
            if base is None:
                return None
            joined = posixpath.join(base, own) if own else base
            return posixpath.normpath(joined) if joined else ""

        model = cls()
        target_roots: dict[str, set[str]] = {}
        phase_to_target: dict[str, str] = {}

        for identifier, item in objects.items():
            if not isinstance(item, dict) or item.get("isa") != "PBXNativeTarget":
                continue
            name = item.get("name")
            if not isinstance(name, str) or not name:
                continue
            model.target_types[name] = str(item.get("productType", ""))
            model.target_platforms[name] = _detect_platforms(item, project_item, objects)
            target_roots[identifier] = set(item.get("fileSystemSynchronizedGroups", []))
            for phase_id in item.get("buildPhases", []):
                phase = objects.get(phase_id)
                if not isinstance(phase, dict):
                    continue
                bucket = {
                    "PBXSourcesBuildPhase": model.explicit_sources,
                    "PBXResourcesBuildPhase": model.explicit_resources,
                }.get(phase.get("isa"))
                if bucket is None:
                    continue
                phase_to_target[phase_id] = name
                for build_file in phase.get("files", []):
                    build_obj = objects.get(build_file)
                    if not isinstance(build_obj, dict):
                        continue
                    reference = build_obj.get("fileRef")
                    if not isinstance(reference, str) or reference not in objects:
                        continue
                    referenced = objects[reference]
                    if not isinstance(referenced, dict):
                        continue
                    if referenced.get("isa") == "PBXVariantGroup":
                        paths = [path_of(child) for child in referenced.get("children", [])]
                    else:
                        paths = [path_of(reference)]
                    for path in paths:
                        if path:
                            bucket.setdefault(path, set()).add(name)

        for identifier, item in objects.items():
            if not isinstance(item, dict) or item.get("isa") != "PBXFileSystemSynchronizedRootGroup":
                continue
            root_path = path_of(identifier)
            if not root_path:
                continue
            members = {
                objects[target]["name"]
                for target, roots in target_roots.items()
                if identifier in roots and isinstance(objects.get(target), dict)
            }
            exceptions: dict[str, list[str]] = {}
            for exception_id in item.get("exceptions", []):
                exception = objects.get(exception_id)
                if not isinstance(exception, dict):
                    continue
                target_id = exception.get("target")
                target_name: str | None = None
                if isinstance(target_id, str) and isinstance(objects.get(target_id), dict):
                    target_name = objects[target_id].get("name")
                elif isinstance(exception.get("buildPhase"), str):
                    target_name = phase_to_target.get(exception["buildPhase"])
                if not target_name:
                    continue
                entries = [
                    entry.rstrip("/")
                    for entry in exception.get("membershipExceptions", [])
                    if isinstance(entry, str) and entry.rstrip("/")
                ]
                exceptions.setdefault(target_name, []).extend(entries)
            model.roots.append((root_path, members, exceptions))

        local_packages: set[str] = set()
        for item in objects.values():
            if not isinstance(item, dict) or item.get("isa") != "XCLocalSwiftPackageReference":
                continue
            raw_path = item.get("relativePath")
            if not isinstance(raw_path, str) or not raw_path or raw_path.startswith("/") or "\\" in raw_path:
                continue
            joined = posixpath.join(source_root, raw_path) if source_root else raw_path
            normalized = posixpath.normpath(joined)
            if normalized in ("", ".", "..") or normalized.startswith("../"):
                continue
            local_packages.add(normalized)
        model.local_packages = sorted(local_packages)
        model._build_lookup_tables()
        return model

    def _build_lookup_tables(self) -> None:
        self._roots_by_path.clear()
        self._explicit_all.clear()
        self._targets_cache.clear()
        for root_path, members, exceptions in self.roots:
            exc_sets = {
                target: frozenset(cleaned for entry in entries if (cleaned := entry.rstrip("/")))
                for target, entries in exceptions.items()
            }
            self._roots_by_path.setdefault(root_path, []).append((members, exc_sets))
        for table in (self.explicit_sources, self.explicit_resources):
            for listed, names in table.items():
                self._explicit_all.setdefault(listed, set()).update(names)

    def targets_of(self, path: str) -> set[str]:
        cached = self._targets_cache.get(path)
        if cached is not None:
            return set(cached)
        if not self._roots_by_path and not self._explicit_all and (self.roots or self.explicit_sources or self.explicit_resources):
            self._build_lookup_tables()

        targets: set[str] = set()
        parts = path.split("/")

        def check_root(root_key: str, relative: str) -> None:
            root_entries = self._roots_by_path.get(root_key)
            if not root_entries:
                return
            rel_parts = relative.split("/")
            rel_prefixes = {relative}
            if len(rel_parts) > 1:
                acc = rel_parts[0]
                rel_prefixes.add(acc)
                for part in rel_parts[1:-1]:
                    acc = f"{acc}/{part}"
                    rel_prefixes.add(acc)
            for members, exc_sets in root_entries:
                for target in members | set(exc_sets):
                    exc = exc_sets.get(target)
                    listed = bool(exc and not exc.isdisjoint(rel_prefixes))
                    if (target in members) != listed:
                        targets.add(target)

        if "." in self._roots_by_path:
            check_root(".", path)

        if len(parts) > 1:
            prefix = parts[0]
            check_root(prefix, path[len(prefix) + 1:])
            explicit = self._explicit_all.get(prefix)
            if explicit:
                targets |= explicit
            for idx in range(1, len(parts) - 1):
                prefix = f"{prefix}/{parts[idx]}"
                check_root(prefix, path[len(prefix) + 1:])
                explicit = self._explicit_all.get(prefix)
                if explicit:
                    targets |= explicit

        exact_explicit = self._explicit_all.get(path)
        if exact_explicit:
            targets |= exact_explicit

        frozen = frozenset(targets)
        self._targets_cache[path] = frozen
        return set(frozen)

    def product_targets(self, path: str) -> set[str]:
        return {
            target
            for target in self.targets_of(path)
            if self.target_types.get(target) not in TEST_PRODUCT_TYPES
        }

    def bundling_targets(self, path: str) -> set[str]:
        return {
            target
            for target in self.targets_of(path)
            if self.target_types.get(target) != UI_PRODUCT_TYPE
        }

    def unit_test_targets(self, path: str) -> set[str]:
        return {
            target
            for target in self.targets_of(path)
            if self.target_types.get(target) == UNIT_PRODUCT_TYPE
        }

    def ui_test_targets(self, path: str) -> set[str]:
        return {
            target
            for target in self.targets_of(path)
            if self.target_types.get(target) == UI_PRODUCT_TYPE
        }

    def all_unit_test_targets(self) -> list[str]:
        return sorted(
            name for name, product_type in self.target_types.items() if product_type == UNIT_PRODUCT_TYPE
        )

    def all_ui_test_targets(self) -> list[str]:
        return sorted(
            name for name, product_type in self.target_types.items() if product_type == UI_PRODUCT_TYPE
        )
