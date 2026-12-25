"""Core class-level affected-test selection engine for Xcode and SwiftPM."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import json
from pathlib import Path
import posixpath
import re
import subprocess
from typing import Iterable

from .cache import FactsCache
from .config import SelectorConfig
from .errors import LocalizationTableUnreadable, SelectorError
from .git_tree import Tree, cat_blob_bytes, cat_blobs, is_ignored_path, resolve_commit, run_git, split_z
from .package_manifest import PackageTarget, parse_local_package_paths, parse_package
from .project_model import PLUTIL_TIMEOUT_SECONDS, ProjectModel
from .swift_lexer import extract_facts, is_comment_only_change

SCHEMA_VERSION = 1
MAX_INHERITANCE_DEPTH = 32
MAX_LOCAL_PACKAGES = 256
MAX_COMPILE_ERROR_FILES = 200
MAX_SCANNED_LOG_FILES = 16

LOCALIZATION_TABLE_SUFFIXES = (".strings", ".stringsdict")
WHOLE_TABLE_LITERAL = ".lproj"
UNKNOWN_UI_REACH = "a changed path's reach is unknown"
XCTEST_BASE = "XCTestCase"

UNMAPPED_SUFFIXES = {
    ".pbxproj": "Xcode project file",
    ".xcconfig": "build settings",
    ".xcscheme": "scheme",
    ".xctestplan": "test plan",
    ".entitlements": "entitlements",
}
UNMAPPED_NAMES = {
    "Info.plist": "target Info.plist",
    "Package.resolved": "resolved package versions",
}

LETTER = re.compile(r"[A-Za-z]")
COMPILE_ERROR = re.compile(r"(/[^\s:'\"]+\.swift):\d+:\d+: error:")
RAW_LOG_PATH = re.compile(r"(/[^\s'\"]+\.raw\.log)")


def parse_localization_table(data: bytes | None) -> dict[str, str]:
    """Key -> canonical JSON value; an absent or blank table has no keys."""
    if data is None or not data.strip():
        return {}
    try:
        result = subprocess.run(
            ["plutil", "-convert", "json", "-o", "-", "-"],
            input=data,
            capture_output=True,
            timeout=PLUTIL_TIMEOUT_SECONDS,
            check=False,
        )
    except FileNotFoundError as error:
        raise LocalizationTableUnreadable("plutil not found") from error
    if result.returncode != 0:
        detail = (
            result.stderr.decode("utf-8", errors="replace").strip().splitlines()[0]
            if result.stderr.strip()
            else f"plutil exit {result.returncode}"
        )
        raise LocalizationTableUnreadable(detail)
    table = json.loads(result.stdout)
    if not isinstance(table, dict):
        raise LocalizationTableUnreadable("top level is not a dictionary")
    return {key: json.dumps(value, sort_keys=True) for key, value in table.items()}


def is_localization_table(path: str) -> bool:
    return path.endswith(LOCALIZATION_TABLE_SUFFIXES)


def table_stem(path: str) -> str:
    return posixpath.splitext(posixpath.basename(path))[0]


def literal_matches(literal: str, path: str) -> bool:
    return path == literal or path.endswith("/" + literal) or path.startswith(literal + "/")


def _normalize_project_path(raw: str) -> str:
    cleaned = posixpath.normpath(raw.strip())
    if cleaned.endswith(".xcodeproj"):
        return posixpath.join(cleaned, "project.pbxproj")
    return cleaned


def _discover_project_path(tree: Tree, config: SelectorConfig) -> str | None:
    if config.project is not None:
        return _normalize_project_path(config.project)
    candidates = tree.pbxproj_paths
    if not candidates:
        return None
    top_level = [path for path in candidates if path.count("/") == 1]
    pool = top_level if top_level else candidates
    if len(pool) == 1:
        return pool[0]
    listed = ", ".join(pool)
    raise SelectorError(f"multiple Xcode projects found ({listed}); specify --project or config 'project'")


@dataclass
class TestFile:
    path: str
    classes: list[str]
    passes_on: list[str]


@dataclass
class TestGraph:
    """One reach domain's test files: gated unit/SwiftPM tests, or UI tests."""

    files: dict[str, TestFile] = field(default_factory=dict)
    mentions: dict[str, set[str]] = field(default_factory=dict)
    literals: list[tuple[str, str]] = field(default_factory=list)
    class_files: dict[str, set[str]] = field(default_factory=dict)


class Index:
    """Repository-wide lexical index of production files, test graphs, and Xcode/SwiftPM targets."""

    def __init__(
        self,
        root: Path,
        revision: str | None = None,
        bases: Iterable[str] = (),
        config: SelectorConfig | None = None,
        use_cache: bool = True,
        load_facts: bool = True,
    ):
        self.root = root
        self.config = config or SelectorConfig()
        self.bases = [resolve_commit(root, base, "--base") for base in bases]
        self.base_blobs: dict[str, dict[str, str]] = {}
        self.tree = Tree(root, revision)

        manifest_text = self.tree.read_file(self.config.package_manifest)
        self.has_root_package = manifest_text is not None
        self.package: list[PackageTarget] = parse_package(manifest_text) if manifest_text is not None else []

        self.project_path = _discover_project_path(self.tree, self.config)
        self.project: ProjectModel | None = None
        if self.project_path is not None:
            project_text = self.tree.read_file(self.project_path)
            if project_text is None:
                raise SelectorError(f"{self.project_path} is missing; target membership is unknown")
            xcodeproj_dir = posixpath.dirname(posixpath.dirname(self.project_path))
            self.project = ProjectModel.parse(
                project_text,
                project_label=self.project_path,
                source_root="" if xcodeproj_dir in ("", ".") else xcodeproj_dir,
            )
        elif not self.has_root_package:
            raise SelectorError(
                "no .xcodeproj/project.pbxproj or Package.swift found; target membership is unknown"
            )

        initial_local_roots: set[str] = set()
        if self.project:
            initial_local_roots.update(self.project.local_packages)
        if manifest_text is not None:
            initial_local_roots.update(parse_local_package_paths(manifest_text, ""))
        manifest_basename = posixpath.basename(self.config.package_manifest)
        for path in self.tree.swift:
            if (
                path.startswith("Packages/")
                and posixpath.basename(path) == manifest_basename
                and not path.startswith(self.config.non_target_roots)
                and not is_ignored_path(path)
            ):
                initial_local_roots.add(posixpath.dirname(path))

        self.local_package_manifests: set[str] = set()
        self.local_packages: list[PackageTarget] = []
        visited_roots: set[str] = set()
        queue: deque[str] = deque(sorted(initial_local_roots))
        while queue and len(visited_roots) < MAX_LOCAL_PACKAGES:
            package_root = queue.popleft()
            if package_root in visited_roots or package_root in ("", "."):
                continue
            visited_roots.add(package_root)
            manifest_path = posixpath.join(package_root, manifest_basename)
            local_manifest = self.tree.read_file(manifest_path)
            if local_manifest is None:
                continue
            self.local_package_manifests.add(manifest_path)
            self.local_packages.extend(parse_package(local_manifest, package_root))
            for child_root in parse_local_package_paths(local_manifest, package_root):
                if child_root not in visited_roots:
                    queue.append(child_root)

        if self.config.cache_dir:
            raw_cache = Path(self.config.cache_dir).expanduser()
            cache_dir: Path | None = raw_cache if raw_cache.is_absolute() else (root / raw_cache)
        else:
            cache_dir = None
        self.cache = FactsCache(
            root=root,
            cache_dir=cache_dir,
            enabled=use_cache and load_facts,
            max_entries=self.config.max_cache_entries,
        )
        if not load_facts:
            self.facts: dict[str, dict] = {}
            self.production: set[str] = set()
            self.production_declared: set[str] = set()
            self.ui_files: set[str] = set()
            self.xctest_class_names: set[str] = set()
            self.swift_testing_suite_names: set[str] = set()
            self.has_test_subclasses: set[str] = set()
            self.gated = TestGraph()
            self.ui = TestGraph()
            self.literal_files: dict[str, set[str]] = {}
            self.all_ui_literal_files: dict[str, set[str]] = {}
            self.ui_literal_files: dict[str, set[str]] = {}
            self.distinctive_ui_literals: set[str] = set()
            return

        items = [(path, blob, self.is_test_file(path)) for path, blob in sorted(self.tree.swift.items())]
        self.facts = self.cache.facts_for(self.tree, items)
        self.cache.save()

        self.production = {path for path in self.tree.swift if self.is_production(path)}
        self.production_declared = {name for path in self.production for name in self.facts[path]["n"]}
        self.ui_files = {path for path in self.tree.swift if self.is_ui_test(path)}
        test_paths = [path for path in sorted(self.tree.swift) if self.is_gated_test(path)]

        supers: dict[str, set[str]] = {}
        swift_testing_suites: set[str] = set()
        for path in sorted(set(test_paths) | self.ui_files):
            for name, parents in self.facts[path]["c"]:
                supers.setdefault(name, set()).update(parents)
            swift_testing_suites.update(self.facts[path].get("u", ()))
        self.xctest_class_names = {name for name in supers if self._reaches_xctest(name, supers)}
        self.swift_testing_suite_names = swift_testing_suites
        self.has_test_subclasses = {
            parent
            for child, parents in supers.items()
            if child in self.xctest_class_names
            for parent in parents
            if parent in self.xctest_class_names
        }

        self.gated = self._build_test_graph(test_paths)
        self.ui = self._build_test_graph(sorted(self.ui_files))

        self.literal_files: dict[str, set[str]] = {}
        for path in sorted(self.production | set(self.gated.files)):
            for literal in self.facts[path]["s"]:
                self.literal_files.setdefault(literal, set()).add(path)

        self.all_ui_literal_files: dict[str, set[str]] = {}
        self.ui_literal_files: dict[str, set[str]] = {}
        for path in sorted(self.ui_files):
            for literal in self.facts[path]["s"]:
                self.all_ui_literal_files.setdefault(literal, set()).add(path)
                if len(literal) >= self.config.min_ui_literal_chars and LETTER.search(literal):
                    self.ui_literal_files.setdefault(literal, set()).add(path)

        self.distinctive_ui_literals = {
            literal
            for literal, paths in self.ui_literal_files.items()
            if len(paths) <= self.config.max_ui_literal_ui_files
            and sum(1 for path in self.literal_files.get(literal, ()) if path in self.production)
            <= self.config.max_ui_literal_production_files
        }

    def unit_test_targets(self, path: str) -> set[str]:
        return self.project.unit_test_targets(path) if self.project else set()

    def ui_test_targets(self, path: str) -> set[str]:
        return self.project.ui_test_targets(path) if self.project else set()

    def package_test_targets_for(self, path: str) -> list[PackageTarget]:
        return [
            target
            for target in (*self.package, *self.local_packages)
            if target.is_test and target.contains(path)
        ]

    def is_ui_test(self, path: str) -> bool:
        return bool(self.ui_test_targets(path))

    def is_gated_test(self, path: str) -> bool:
        return bool(self.unit_test_targets(path)) or bool(self.package_test_targets_for(path))

    def is_test_file(self, path: str) -> bool:
        return self.is_gated_test(path) or self.is_ui_test(path)

    def is_production(self, path: str) -> bool:
        if path == self.config.package_manifest or path in self.local_package_manifests:
            return False
        if self.project and self.project.product_targets(path):
            return True
        if any(target.is_production and target.contains(path) for target in self.package):
            return True
        return any(target.is_production and target.contains(path) for target in self.local_packages)

    def bundled_targets_for(self, path: str) -> set[str]:
        if self.project:
            return self.project.bundling_targets(path)
        return {
            target.name
            for target in (*self.package, *self.local_packages)
            if target.contains(path)
        }

    def all_unit_bundles(self) -> list[str]:
        return self.project.all_unit_test_targets() if self.project else []

    def all_ui_bundles(self) -> list[str]:
        return self.project.all_ui_test_targets() if self.project else []

    def all_root_spm_test_targets(self) -> list[str]:
        return sorted(target.name for target in self.package if target.is_test)

    def all_local_spm_test_targets(self) -> dict[str, list[str]]:
        grouped: dict[str, set[str]] = {}
        for target in self.local_packages:
            if target.is_test and target.package_root:
                grouped.setdefault(target.package_root, set()).add(target.name)
        return {pkg_root: sorted(names) for pkg_root, names in sorted(grouped.items())}

    def bundle_platform_set(self, bundle: str) -> frozenset[str]:
        if bundle.startswith("package:"):
            return frozenset({"spm"})
        if self.project:
            return self.project.target_platforms.get(bundle, frozenset({"unknown"}))
        return frozenset({"unknown"})

    def bundle_platform_label(self, bundle: str) -> str:
        return ",".join(sorted(self.bundle_platform_set(bundle)))

    def _build_test_graph(self, paths: list[str]) -> TestGraph:
        graph = TestGraph()
        for path in paths:
            graph.files[path] = self.describe_test_file(path, self.facts[path])
            for token in self.facts[path]["t"]:
                graph.mentions.setdefault(token, set()).add(path)
            graph.literals.extend((literal, path) for literal in self.facts[path]["l"])
            for name in graph.files[path].classes:
                graph.class_files.setdefault(name, set()).add(path)
        return graph

    def ui_readers(self, literals: Iterable[str], distinctive_only: bool) -> set[str]:
        if distinctive_only:
            return {
                path
                for literal in literals
                if literal in self.distinctive_ui_literals
                for path in self.ui_literal_files[literal]
            }
        return {
            path
            for literal in literals
            if literal in self.all_ui_literal_files
            for path in self.all_ui_literal_files[literal]
        }

    def blobs_at(self, base: str) -> dict[str, str]:
        if base not in self.base_blobs:
            blobs: dict[str, str] = {}
            for entry in split_z(run_git(self.root, "ls-tree", "-r", "-z", base)):
                meta, path = entry.split("\t", 1)
                kind, blob = meta.split()[1:3]
                if kind == "blob":
                    blobs[path] = blob
            self.base_blobs[base] = blobs
        return self.base_blobs[base]

    def comment_only_paths(self, paths: list[str]) -> set[str]:
        candidates = [path for path in paths if path in self.tree.swift] if self.bases else []
        new = self.tree.read_blobs([(path, self.tree.swift[path]) for path in candidates])
        result = set(candidates)
        for base in self.bases:
            blobs = self.blobs_at(base)
            present = sorted(path for path in result if path in blobs)
            old = dict(zip(present, cat_blobs(self.root, [blobs[path] for path in present])))
            result = {path for path in present if is_comment_only_change(old[path], new[path])}
        return result

    def changed_localization_keys(self, path: str) -> dict[str, set[str]]:
        current = parse_localization_table(self.tree.read_bytes(path))
        changed: dict[str, set[str]] = {}
        for base in self.bases:
            blob = self.blobs_at(base).get(path)
            previous = parse_localization_table(cat_blob_bytes(self.root, [blob])[0] if blob else None)
            for key in previous.keys() | current.keys():
                if previous.get(key) != current.get(key):
                    values = (json.loads(side[key]) for side in (previous, current) if key in side)
                    changed.setdefault(key, set()).update(value for value in values if isinstance(value, str))
        return changed

    def base_facts(self, paths: list[str]) -> list[tuple[str, dict]]:
        found: list[tuple[str, dict]] = []
        for base in self.bases:
            blobs = self.blobs_at(base)
            present = [path for path in paths if path in blobs]
            for path, text in zip(present, cat_blobs(self.root, [blobs[path] for path in present])):
                found.append((path, extract_facts(text, self.is_test_file(path))))
        return found

    def table_readers(self, path: str, graph: TestGraph) -> set[str]:
        stem = table_stem(path)
        return {
            test_path
            for test_path in graph.files
            if any(stem in literal or WHOLE_TABLE_LITERAL in literal for literal in self.facts[test_path]["s"])
        }

    def _reaches_xctest(self, name: str, supers: dict[str, set[str]]) -> bool:
        frontier, seen = {name}, set()
        for _ in range(MAX_INHERITANCE_DEPTH):
            if XCTEST_BASE in frontier:
                return True
            seen |= frontier
            frontier = {parent for item in frontier for parent in supers.get(item, ())} - seen
            if not frontier:
                return False
        raise SelectorError(f"inheritance of {name} exceeds MAX_INHERITANCE_DEPTH={MAX_INHERITANCE_DEPTH}")

    def describe_test_file(self, path: str, facts: dict) -> TestFile:
        xctest_classes = {name for name, _ in facts["c"] if name in self.xctest_class_names}
        swift_testing = set(facts.get("u", ()))
        extended_tests = {
            base
            for base, _ in facts["x"]
            if base in self.xctest_class_names or base in self.swift_testing_suite_names
        }
        classes = sorted(xctest_classes | swift_testing | extended_tests)
        passes_on = set(facts["n"])
        for _, members in facts["x"]:
            passes_on.update(members)
        return TestFile(path, classes, sorted(passes_on))

    def seeds_of_production(self, facts: dict) -> set[str]:
        seeds = set(facts["n"])
        for base, members in facts["x"]:
            if base in self.production_declared:
                seeds.add(base)
            else:
                seeds.update(members)
        return seeds

    def selectors_for(self, path: str, class_name: str) -> list[tuple[str, str, str, str]]:
        """Return list of `(domain, bundle_key, selector, package_root)` for a test file + class/suite name.

        `domain` is one of `"unit"`, `"ui"`, `"spm"`, or `"local-spm"`.
        """
        found: list[tuple[str, str, str, str]] = []
        for bundle in sorted(self.unit_test_targets(path)):
            found.append(("unit", bundle, f"{bundle}/{class_name}", ""))
        for bundle in sorted(self.ui_test_targets(path)):
            found.append(("ui", bundle, f"{bundle}/{class_name}", ""))
        for pkg_target in self.package_test_targets_for(path):
            if not pkg_target.package_root:
                found.append(("spm", f"package:{pkg_target.name}", f"{pkg_target.name}.{class_name}", ""))
            else:
                found.append(
                    (
                        "local-spm",
                        f"package:{pkg_target.package_root}:{pkg_target.name}",
                        f"{pkg_target.name}.{class_name}",
                        pkg_target.package_root,
                    )
                )
        return found


def unmapped_reason(path: str, index: Index) -> str | None:
    name = posixpath.basename(path)
    if path.startswith(index.config.non_target_roots):
        return None
    if path == index.config.package_manifest:
        return "root package manifest"
    if path in index.local_package_manifests:
        return "local package manifest"
    if name in UNMAPPED_NAMES:
        return UNMAPPED_NAMES[name]
    for suffix, reason in UNMAPPED_SUFFIXES.items():
        if name.endswith(suffix):
            return reason
    if not path.endswith(".swift") and not index.is_ui_test(path):
        bundling = index.bundled_targets_for(path)
        if bundling:
            return "resource bundled by " + ", ".join(sorted(bundling))
    return None


@dataclass
class Selection:
    decision: str = "none"
    unmapped: list[dict] = field(default_factory=list)
    unreached: list[dict] = field(default_factory=list)
    unit_selectors: set[str] = field(default_factory=set)
    ui_selectors: set[str] = field(default_factory=set)
    spm_selectors: set[str] = field(default_factory=set)
    local_spm_selectors: dict[str, set[str]] = field(default_factory=dict)
    bundles: dict[str, set[str]] = field(default_factory=dict)
    reached_files: dict[str, str] = field(default_factory=dict)
    reached_file_bundles: dict[str, set[str]] = field(default_factory=dict)
    retired_classes: set[str] = field(default_factory=set)
    whole_ui_bundle: str | None = None
    exceeded_class_ceiling: bool = False


@dataclass
class _Reach:
    seeds: dict[str, set[str]] = field(default_factory=dict)
    direct_files: dict[str, set[str]] = field(default_factory=dict)
    wanted_classes: dict[str, set[str]] = field(default_factory=dict)

    def add_file(self, test_path: str, origin: str) -> None:
        self.direct_files.setdefault(test_path, set()).add(origin)


def select(index: Index, changed: list[str]) -> Selection:
    selection = Selection()
    gated_reach = _Reach()
    ui_reach = _Reach()
    candidates: dict[str, str] = {}

    comment_only = index.comment_only_paths([path for path in changed if path.endswith(".swift")])
    gated_swift = [
        path
        for path in changed
        if path.endswith(".swift") and (index.is_production(path) or index.is_gated_test(path))
    ]
    former_swift: list[tuple[str, dict]] | None = None
    former_literals: dict[str, set[str]] = {}
    for path, facts in index.base_facts(
        [
            path
            for path in changed
            if path.endswith(".swift") and path not in comment_only and index.is_production(path)
        ]
    ):
        former_literals.setdefault(path, set()).update(facts["s"])

    def seed_test_domain(path: str, facts: dict, origin: str, reach: _Reach) -> None:
        for name, parents in facts["c"]:
            if name in index.xctest_class_names or XCTEST_BASE in parents:
                reach.wanted_classes.setdefault(name, set()).add(origin)
        for suite_name in facts.get("u", ()):
            reach.wanted_classes.setdefault(suite_name, set()).add(origin)
        for base, _ in facts["x"]:
            if base in index.xctest_class_names or base in index.swift_testing_suite_names:
                reach.wanted_classes.setdefault(base, set()).add(origin)
        for name in index.describe_test_file(path, facts).passes_on:
            reach.seeds.setdefault(name, set()).add(origin)

    def seed_swift(path: str, facts: dict, origin: str) -> None:
        if index.is_gated_test(path):
            seed_test_domain(path, facts, origin, gated_reach)
        if index.is_ui_test(path):
            seed_test_domain(path, facts, origin, ui_reach)
        if index.is_production(path):
            for name in index.seeds_of_production(facts):
                gated_reach.seeds.setdefault(name, set()).add(origin)

    for path in changed:
        keyed_table = (
            bool(index.bases)
            and is_localization_table(path)
            and not index.is_ui_test(path)
            and bool(index.bundled_targets_for(path))
        )
        reason = None if keyed_table else unmapped_reason(path, index)
        if reason is not None:
            selection.unmapped.append({"path": path, "reason": reason})
            continue

        for graph, reach in ((index.gated, gated_reach), (index.ui, ui_reach)):
            for literal, test_path in graph.literals:
                if test_path != path and literal_matches(literal, path):
                    reach.add_file(test_path, path)

        candidates[path] = "no test target compiles, bundles or names it"

        if index.is_ui_test(path) and not path.endswith(".swift"):
            name = posixpath.basename(path)
            readers = index.ui_readers({name, name.split(".", 1)[0]}, distinctive_only=False)
            if not readers:
                ui_targets = index.ui_test_targets(path)
                readers = {
                    test_path
                    for test_path in index.ui.files
                    if index.ui_test_targets(test_path) & ui_targets
                }
            for reader in readers:
                ui_reach.add_file(reader, path)
            continue

        if keyed_table:
            candidates[path] = "no gated test reads the table or holds a changed key"
            try:
                keys = index.changed_localization_keys(path)
            except LocalizationTableUnreadable as error:
                selection.unmapped.append({"path": path, "reason": f"localization table does not parse: {error}"})
                continue
            if keys:
                for graph, reach in ((index.gated, gated_reach), (index.ui, ui_reach)):
                    for reader in index.table_readers(path, graph):
                        reach.add_file(reader, path)
            for key in sorted(keys):
                for reader in index.ui_readers({key, *keys[key]}, distinctive_only=False):
                    ui_reach.add_file(reader, path)
                holders = [(holder, index.facts[holder]) for holder in sorted(index.literal_files.get(key, ()))]
                if not holders:
                    if former_swift is None:
                        former_swift = index.base_facts(gated_swift)
                    holders = [(holder, facts) for holder, facts in former_swift if key in facts["s"]]
                if not holders:
                    selection.unmapped.append(
                        {
                            "path": path,
                            "key": key,
                            "reason": "changed localization key no gated Swift string literal equals",
                        }
                    )
                    continue
                for holder, facts in holders:
                    seed_swift(holder, facts, path)
            continue

        if not path.endswith(".swift"):
            continue

        is_test = index.is_test_file(path)
        is_prod = index.is_production(path)
        if path in index.facts:
            facts = index.facts[path]
        else:
            content = index.tree.deleted_content(path)
            if content is None:
                del candidates[path]
                if is_test or is_prod:
                    selection.unmapped.append(
                        {"path": path, "reason": "deleted Swift file whose content git cannot recover"}
                    )
                else:
                    selection.unreached.append({"path": path, "reason": "Swift outside every target"})
                continue
            facts = extract_facts(content, is_test)

        if not (is_test or is_prod):
            del candidates[path]
            selection.unreached.append({"path": path, "reason": "Swift outside every target"})
            continue

        if path in comment_only:
            candidates[path] = "comment-only edit and no test names its path"
            continue

        seed_swift(path, facts, path)
        if is_prod:
            for reader in index.ui_readers(
                set(facts["s"]) | former_literals.get(path, set()),
                distinctive_only=True,
            ):
                ui_reach.add_file(reader, path)
        candidates[path] = "no test file mentions a name it declares and no UI test holds one of its literals"

    if selection.unmapped:
        selection.decision = "full"
        if index.all_ui_bundles():
            selection.whole_ui_bundle = UNKNOWN_UI_REACH
        return selection

    credited: set[str] = set()
    reached_by: dict[str, set[str]] = {}

    def select_class(test_path: str, name: str, origins: set[str]) -> None:
        credited.update(origins)
        reached_by.setdefault(test_path, set()).update(origins)
        for domain, bundle_key, selector, package_root in index.selectors_for(test_path, name):
            selection.bundles.setdefault(bundle_key, set()).add(name)
            selection.reached_file_bundles.setdefault(test_path, set()).add(bundle_key)
            if domain == "unit":
                selection.unit_selectors.add(selector)
            elif domain == "ui":
                selection.ui_selectors.add(selector)
            elif domain == "spm":
                selection.spm_selectors.add(selector)
            elif domain == "local-spm":
                selection.local_spm_selectors.setdefault(package_root, set()).add(selector)

    max_helper_depth = index.config.max_helper_depth
    for graph, reach in ((index.gated, gated_reach), (index.ui, ui_reach)):
        for name, origins in reach.wanted_classes.items():
            files = graph.class_files.get(name)
            if not files:
                selection.retired_classes.add(name)
                continue
            for test_path in files:
                select_class(test_path, name, origins)
        visited: set[str] = set()
        spent_names: set[str] = set()
        frontier = reach.seeds
        pending_files = reach.direct_files
        for depth in range(max_helper_depth + 1):
            reached: dict[str, set[str]] = {path: set(origins) for path, origins in pending_files.items()}
            pending_files = {}
            for name, origins in frontier.items():
                spent_names.add(name)
                for test_path in graph.mentions.get(name, ()):
                    reached.setdefault(test_path, set()).update(origins)
            next_frontier: dict[str, set[str]] = {}
            for test_path, origins in sorted(reached.items()):
                described = graph.files.get(test_path)
                if described is None:
                    continue
                if described.classes:
                    for name in described.classes:
                        select_class(test_path, name, origins)
                    if test_path not in visited and depth < max_helper_depth:
                        for name in described.classes:
                            if name in index.has_test_subclasses and name not in spent_names:
                                next_frontier.setdefault(name, set()).update(origins)
                elif test_path not in visited and depth < max_helper_depth:
                    for name in described.passes_on:
                        if name not in spent_names:
                            next_frontier.setdefault(name, set()).update(origins)
                visited.add(test_path)
            frontier = next_frontier
            if not frontier:
                break

    selection.reached_files = {path: sorted(origins)[0] for path, origins in reached_by.items()}
    selection.unreached.extend(
        {"path": path, "reason": reason}
        for path, reason in candidates.items()
        if path not in credited
    )
    position = {path: order for order, path in enumerate(changed)}
    selection.unreached.sort(key=lambda item: position[item["path"]])

    local_spm_count = sum(len(sels) for sels in selection.local_spm_selectors.values())
    gated_count = len(selection.unit_selectors) + len(selection.spm_selectors) + local_spm_count
    ui_count = len(selection.ui_selectors)

    if ui_count > index.config.max_selected_ui_classes and index.all_ui_bundles():
        selection.whole_ui_bundle = (
            f"{ui_count} selected UI classes exceed "
            f"max_selected_ui_classes={index.config.max_selected_ui_classes}"
        )
    if gated_count > index.config.max_selected_classes:
        selection.unmapped.append(
            {
                "path": "*",
                "reason": (
                    f"{gated_count} selected classes exceed "
                    f"max_selected_classes={index.config.max_selected_classes}"
                ),
            }
        )
        selection.decision = "full"
        selection.exceeded_class_ceiling = True
    elif gated_count or ui_count:
        selection.decision = "selected"
    return selection


def report(
    index: Index,
    selection: Selection,
    changed: list[str],
    platforms: Iterable[str] | None = None,
) -> dict:
    platform_filter = {p.lower() for p in platforms} if platforms else None

    def platform_allowed(bundle: str) -> bool:
        if platform_filter is None:
            return True
        return bool(index.bundle_platform_set(bundle) & platform_filter)

    spm_allowed = platform_filter is None or "spm" in platform_filter
    allowed_unit_bundles = [bundle for bundle in index.all_unit_bundles() if platform_allowed(bundle)]
    allowed_ui_bundles = [bundle for bundle in index.all_ui_bundles() if platform_allowed(bundle)]
    allowed_root_spm = index.all_root_spm_test_targets() if spm_allowed else []
    allowed_local_spm_all = index.all_local_spm_test_targets() if spm_allowed else {}

    filtered_unit_selectors = [
        sel for sel in sorted(selection.unit_selectors) if platform_allowed(sel.split("/", 1)[0])
    ]
    filtered_ui_selectors = [
        sel for sel in sorted(selection.ui_selectors) if platform_allowed(sel.split("/", 1)[0])
    ]
    filtered_spm_selectors = sorted(selection.spm_selectors) if spm_allowed else []
    filtered_local_spm = (
        {pkg: sorted(sels) for pkg, sels in sorted(selection.local_spm_selectors.items())}
        if spm_allowed
        else {}
    )

    filtered_gated_count = (
        len(filtered_unit_selectors)
        + len(filtered_spm_selectors)
        + sum(len(sels) for sels in filtered_local_spm.values())
    )
    filtered_ui_count = len(filtered_ui_selectors)

    unmapped_out = list(selection.unmapped)
    whole_ui_out = selection.whole_ui_bundle
    if not allowed_ui_bundles:
        whole_ui_out = None
    elif (
        platform_filter is not None
        and whole_ui_out is not None
        and whole_ui_out != UNKNOWN_UI_REACH
    ):
        if filtered_ui_count > index.config.max_selected_ui_classes:
            whole_ui_out = (
                f"{filtered_ui_count} selected UI classes exceed "
                f"max_selected_ui_classes={index.config.max_selected_ui_classes}"
            )
        else:
            whole_ui_out = None

    if platform_filter is None:
        decision = selection.decision
    elif selection.decision == "full":
        if selection.exceeded_class_ceiling:
            if filtered_gated_count > index.config.max_selected_classes:
                decision = "full"
                unmapped_out = [
                    {
                        "path": "*",
                        "reason": (
                            f"{filtered_gated_count} selected classes exceed "
                            f"max_selected_classes={index.config.max_selected_classes}"
                        ),
                    }
                ]
            elif filtered_gated_count > 0 or filtered_ui_count > 0:
                decision = "selected"
                unmapped_out = []
            else:
                decision = "none"
                unmapped_out = []
        else:
            has_any_target = bool(
                allowed_unit_bundles or allowed_ui_bundles or allowed_root_spm or allowed_local_spm_all
            )
            decision = "full" if has_any_target else "none"
    elif selection.decision == "selected":
        decision = "selected" if (filtered_gated_count > 0 or filtered_ui_count > 0) else "none"
    else:
        decision = "none"

    if decision == "full":
        unit_xcode = allowed_unit_bundles
        spm_filters = allowed_root_spm
        local_spm_filters = allowed_local_spm_all
    elif decision == "selected":
        unit_xcode = filtered_unit_selectors
        spm_filters = filtered_spm_selectors
        local_spm_filters = filtered_local_spm
    else:
        unit_xcode = []
        spm_filters = []
        local_spm_filters = {}

    if decision == "none":
        ui_xcode = []
        whole_ui_out = None
    elif whole_ui_out:
        ui_xcode = allowed_ui_bundles
    else:
        ui_xcode = filtered_ui_selectors

    xcodebuild_selectors = [*unit_xcode, *ui_xcode]

    bundles_out = {
        bundle: sorted(classes)
        for bundle, classes in sorted(selection.bundles.items())
        if platform_allowed(bundle)
    }
    all_named_bundles = set(bundles_out)
    if decision == "full":
        all_named_bundles.update(allowed_unit_bundles)
        all_named_bundles.update(f"package:{name}" for name in allowed_root_spm)
        for pkg_root, target_names in allowed_local_spm_all.items():
            for name in target_names:
                all_named_bundles.add(f"package:{pkg_root}:{name}")
    if whole_ui_out:
        all_named_bundles.update(allowed_ui_bundles)
    bundle_platforms = {
        bundle: index.bundle_platform_label(bundle) for bundle in sorted(all_named_bundles)
    }

    if platform_filter is None:
        reached_files_out = dict(sorted(selection.reached_files.items()))
    else:
        reached_files_out = {
            path: origin
            for path, origin in sorted(selection.reached_files.items())
            if any(platform_allowed(bundle) for bundle in selection.reached_file_bundles.get(path, ()))
        }

    return {
        "schema": SCHEMA_VERSION,
        "decision": decision,
        "changed_paths": len(changed),
        "selected_class_count": filtered_gated_count,
        "max_selected_classes": index.config.max_selected_classes,
        "selected_ui_class_count": filtered_ui_count,
        "max_selected_ui_classes": index.config.max_selected_ui_classes,
        "whole_ui_bundle": whole_ui_out,
        "bundles": bundles_out,
        "bundle_platforms": bundle_platforms,
        "xcodebuild_selectors": xcodebuild_selectors,
        "spm_filters": spm_filters,
        "local_spm_filters": local_spm_filters,
        "unmapped": unmapped_out,
        "unreached": selection.unreached,
        "retired_classes": sorted(selection.retired_classes),
        "reached_files": reached_files_out,
    }


def compile_error_files(log: Path, root: Path, changed: set[str]) -> list[tuple[str, bool]]:
    try:
        primary_text = log.read_text(encoding="utf-8", errors="replace")
    except OSError as error:
        raise SelectorError(f"cannot read --compile-errors log {log}: {error}") from error
    texts = [primary_text]
    for raw in list(dict.fromkeys(RAW_LOG_PATH.findall(primary_text)))[:MAX_SCANNED_LOG_FILES]:
        candidate = Path(raw)
        if candidate.is_file():
            try:
                texts.append(candidate.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                continue
    resolved_root = root.resolve()
    files: list[str] = []
    for text in texts:
        for match in COMPILE_ERROR.finditer(text):
            absolute = Path(match.group(1))
            try:
                relative = absolute.resolve().relative_to(resolved_root).as_posix()
            except ValueError:
                relative = absolute.as_posix()
            if relative not in files:
                files.append(relative)
    return [(path, path in changed) for path in files[:MAX_COMPILE_ERROR_FILES]]
