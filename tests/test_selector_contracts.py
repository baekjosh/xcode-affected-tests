"""Core fixture contracts for xcode-affected-tests.

Every case builds an isolated temporary git repository with a JSON-form Xcode project,
a root Package.swift, and Swift source/test fixtures, then exercises the real CLI.
"""
from __future__ import annotations

import atexit
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
COMMAND_TIMEOUT_SECONDS = 120

if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from xcode_affected_tests import cli as cli_module  # noqa: E402
from xcode_affected_tests.config import (  # noqa: E402
    DEFAULT_MAX_CACHE_ENTRIES,
    DEFAULT_MAX_SELECTED_CLASSES,
    DEFAULT_MAX_SELECTED_UI_CLASSES,
    DEFAULT_MAX_UI_LITERAL_PRODUCTION_FILES,
    DEFAULT_MAX_UI_LITERAL_UI_FILES,
)

APP = "com.apple.product-type.application"
UNIT = "com.apple.product-type.bundle.unit-test"
UI = "com.apple.product-type.bundle.ui-testing"
EXTENSION = "com.apple.product-type.app-extension"


def synchronized(path: str, exceptions: tuple[str, ...] = ()) -> dict:
    return {
        "isa": "PBXFileSystemSynchronizedRootGroup",
        "path": path,
        "sourceTree": "<group>",
        "exceptions": list(exceptions),
    }


def target(
    name: str,
    product: str,
    groups: tuple[str, ...] = (),
    phases: tuple[str, ...] = (),
    config_list: str | None = None,
) -> dict:
    obj: dict = {
        "isa": "PBXNativeTarget",
        "name": name,
        "productType": product,
        "fileSystemSynchronizedGroups": list(groups),
        "buildPhases": list(phases),
    }
    if config_list is not None:
        obj["buildConfigurationList"] = config_list
    return obj


PROJECT = {
    "archiveVersion": "1",
    "objectVersion": "77",
    "rootObject": "PROJECT",
    "objects": {
        "PROJECT": {
            "isa": "PBXProject",
            "mainGroup": "MAIN",
            "buildConfigurationList": "PROJ_CFGLIST",
            "targets": ["APP", "TESTS", "UITESTS", "MAC", "MACTESTS", "WIDGET"],
        },
        "PROJ_CFGLIST": {
            "isa": "XCConfigurationList",
            "buildConfigurations": ["PROJ_DEBUG"],
            "defaultConfigurationName": "Debug",
        },
        "PROJ_DEBUG": {
            "isa": "XCBuildConfiguration",
            "name": "Debug",
            "buildSettings": {"SUPPORTED_PLATFORMS": "iphoneos iphonesimulator"},
        },
        "MAC_CFGLIST": {
            "isa": "XCConfigurationList",
            "buildConfigurations": ["MAC_DEBUG"],
            "defaultConfigurationName": "Debug",
        },
        "MAC_DEBUG": {
            "isa": "XCBuildConfiguration",
            "name": "Debug",
            "buildSettings": {"SUPPORTED_PLATFORMS": "macosx", "SDKROOT": "macosx"},
        },
        "MAIN": {
            "isa": "PBXGroup",
            "sourceTree": "<group>",
            "children": [
                "ROOT_APP",
                "ROOT_TESTS",
                "ROOT_UI",
                "ROOT_MAC",
                "ROOT_MACTESTS",
                "WIDGET_GROUP",
            ],
        },
        "ROOT_APP": synchronized("DemoApp", ("APP_EXCEPTIONS",)),
        "APP_EXCEPTIONS": {
            "isa": "PBXFileSystemSynchronizedBuildFileExceptionSet",
            "membershipExceptions": ["Docs/Notes.md"],
            "target": "APP",
        },
        "ROOT_TESTS": synchronized("DemoAppTests"),
        "ROOT_UI": synchronized("DemoAppUITests"),
        "ROOT_MAC": synchronized("DemoMac"),
        "ROOT_MACTESTS": synchronized("DemoMacTests"),
        "WIDGET_GROUP": {
            "isa": "PBXGroup",
            "path": "DemoWidget",
            "sourceTree": "<group>",
            "children": ["WIDGET_SWIFT", "WIDGET_STRINGS_VARIANT"],
        },
        "WIDGET_SWIFT": {
            "isa": "PBXFileReference",
            "path": "WidgetThing.swift",
            "sourceTree": "<group>",
        },
        "WIDGET_STRINGS_EN": {
            "isa": "PBXFileReference",
            "path": "Widget.strings",
            "sourceTree": "<group>",
        },
        "WIDGET_STRINGS_VARIANT": {
            "isa": "PBXVariantGroup",
            "name": "Widget.strings",
            "sourceTree": "<group>",
            "children": ["WIDGET_STRINGS_EN"],
        },
        "WIDGET_SWIFT_BUILD": {"isa": "PBXBuildFile", "fileRef": "WIDGET_SWIFT"},
        "WIDGET_STRINGS_BUILD": {"isa": "PBXBuildFile", "fileRef": "WIDGET_STRINGS_VARIANT"},
        "WIDGET_SOURCES": {"isa": "PBXSourcesBuildPhase", "files": ["WIDGET_SWIFT_BUILD"]},
        "WIDGET_RESOURCES": {"isa": "PBXResourcesBuildPhase", "files": ["WIDGET_STRINGS_BUILD"]},
        "APP": target("DemoApp", APP, ("ROOT_APP",)),
        "TESTS": target("DemoAppTests", UNIT, ("ROOT_TESTS",)),
        "UITESTS": target("DemoAppUITests", UI, ("ROOT_UI",)),
        "MAC": target("DemoMac", APP, ("ROOT_MAC",), config_list="MAC_CFGLIST"),
        "MACTESTS": target("DemoMacTests", UNIT, ("ROOT_MACTESTS",), config_list="MAC_CFGLIST"),
        "WIDGET": target("DemoWidgetExtension", EXTENSION, (), ("WIDGET_SOURCES", "WIDGET_RESOURCES")),
    },
}

PACKAGE = """import PackageDescription
let package = Package(name: "Fixture", targets: [
    .target(name: "CoreLib", path: "DemoApp/Kernel", sources: ["Clock.swift"]),
    .testTarget(name: "CoreLibTests", dependencies: ["CoreLib"], path: "DemoAppTests/Kernel"),
])
"""


def xctest(name: str, body: str, base: str = "XCTestCase") -> str:
    return f"import XCTest\n\nfinal class {name}: {base} {{\n    func testIt() {{\n        {body}\n    }}\n}}\n"


FILES = {
    "DemoApp.xcodeproj/project.pbxproj": json.dumps(PROJECT, indent=1),
    "Package.swift": PACKAGE,
    "DemoApp/Models/Thing.swift": "struct Thing {}\nprivate struct HiddenThing {}\n",
    "DemoApp/Models/ThingExtension.swift": "extension Thing {\n    var size: Int { 1 }\n}\n",
    ".gitignore": ".cache/\n.changed\n",
    "DemoApp/Models/DateExtension.swift": (
        "import Foundation\n\nextension Date {\n    func demoDay() -> Int { 0 }\n}\n"
    ),
    "DemoApp/Models/ChainRoot.swift": "struct ChainRoot {}\n",
    "DemoApp/Models/Lonely.swift": "struct LonelyType {}\n",
    "DemoApp/Models/Quoted.swift": (
        'let quotedBrace = "{ \\(1)"\nlet rawBrace = #"{ \\#("x")"#\nstruct QuotedAfterBrace {}\n'
    ),
    "DemoApp/Resources/Copy.json": "{}\n",
    "DemoApp/Docs/Notes.md": "notes\n",
    "DemoApp/Kernel/Clock.swift": "public struct KernelClock {}\n",
    "DemoWidget/WidgetThing.swift": "struct WidgetThing {}\n",
    "DemoWidget/Widget.strings": '"a" = "b";\n',
    "DemoMac/MacThing.swift": "struct MacThing {}\n",
    "DemoMac/MacWindow.swift": 'struct MacWindow {\n    let identifier = "mac_flow_window"\n}\n',
    "DemoApp/Views/FlowView.swift": 'struct FlowView {\n    let startIdentifier = "flow_start_button"\n}\n',
    "DemoApp/Launch/LaunchArguments.swift": (
        'enum LaunchArguments {\n    static let flow = "--flow-fixture"\n}\n'
    ),
    "Scripts/tool.swift": "struct ScriptTool {}\n",
    "Tools/Models/spec/Routine.spec": "module Routine {}\n",
    "Tools/Other/Package.swift": "import PackageDescription\n",
    "DemoAppTests/ThingTests.swift": xctest("ThingTests", "_ = Thing()"),
    "DemoAppTests/ThingFactoryTests.swift": xctest(
        "ThingFactoryTests", "_ = ThingFactory.self\n        /* LonelyType */"
    ),
    "DemoAppTests/QuotedTests.swift": xctest("QuotedTests", "_ = QuotedAfterBrace()"),
    "DemoAppTests/Support/BaseCase.swift": "import XCTest\n\nclass DemoBaseCase: XCTestCase {}\n",
    "DemoAppTests/DerivedTests.swift": xctest("DerivedTests", "_ = DerivedSubject()", base="DemoBaseCase"),
    "DemoAppTests/Support/ChainHelperOne.swift": "enum ChainHelperOne { static let root = ChainRoot() }\n",
    "DemoAppTests/Support/ChainHelperTwo.swift": "enum ChainHelperTwo { static let one = ChainHelperOne.root }\n",
    "DemoAppTests/Support/ChainHelperThree.swift": (
        "enum ChainHelperThree { static let two = ChainHelperTwo.one }\n"
    ),
    "DemoAppTests/ChainTests.swift": xctest("ChainTests", "_ = ChainHelperTwo.one"),
    "DemoAppTests/DeepChainTests.swift": xctest("DeepChainTests", "_ = ChainHelperThree.two"),
    "DemoAppTests/DateTests.swift": xctest("DateTests", "_ = Date().demoDay()"),
    "DemoAppTests/PlainDateTests.swift": xctest("PlainDateTests", "_ = Date()"),
    "DemoAppTests/SourceReadTests.swift": xctest("SourceReadTests", '_ = "spec/Routine.spec"'),
    "DemoAppTests/Kernel/ClockTests.swift": xctest("ClockTests", "_ = KernelClock()"),
    "DemoAppTests/WidgetThingTests.swift": xctest("WidgetThingTests", "_ = WidgetThing()"),
    "DemoAppTests/Fixtures/data.json": "{}\n",
    "DemoAppTests/OldTests.swift": (
        "import XCTest\n\nfinal class OldTests: XCTestCase {}\n"
        "struct OldFixture {}\nfinal class MovedTests: XCTestCase {}\n"
    ),
    "DemoAppTests/OldFixtureUserTests.swift": xctest("OldFixtureUserTests", "_ = OldFixture()"),
    "DemoAppUITests/FlowUITests.swift": xctest(
        "FlowUITests", '_ = Thing()\n        _ = XCUIApplication().buttons["flow_start_button"]'
    ),
    "DemoAppUITests/LaunchUITests.swift": xctest("LaunchUITests", "_ = FlowLaunch.argument"),
    "DemoAppUITests/Support/FlowLaunch.swift": (
        'enum FlowLaunch {\n    static let argument = "--flow-fixture"\n}\n'
    ),
    "DemoAppUITests/BaselineUITests.swift": xctest("BaselineUITests", '_ = "flow-summary"'),
    "DemoAppUITests/Baselines/flow-summary.axtree.json": "{}\n",
    "DemoAppUITests/flow.json": "{}\n",
    "DemoMacTests/MacThingTests.swift": xctest("MacThingTests", "_ = MacThing()"),
}

GIT_ENVIRONMENT = {
    "GIT_AUTHOR_NAME": "fixture",
    "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
    "GIT_COMMITTER_NAME": "fixture",
    "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
}
REPOSITORY_LOCATING_VARIABLES = (
    "GIT_DIR",
    "GIT_INDEX_FILE",
    "GIT_WORK_TREE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
)


def clean_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in REPOSITORY_LOCATING_VARIABLES}
    existing_pythonpath = env.get("PYTHONPATH")
    env["PYTHONPATH"] = f"{SRC_DIR}{os.pathsep}{existing_pythonpath}" if existing_pythonpath else str(SRC_DIR)
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    return env


_TEMPLATE_DIR: Path | None = None


def _get_template_repo() -> Path:
    global _TEMPLATE_DIR
    if _TEMPLATE_DIR is None:
        base = Path(tempfile.mkdtemp(prefix="xat-fixture-template-")).resolve()
        atexit.register(shutil.rmtree, base, True)
        for relative, content in FILES.items():
            path = base / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        env = {**clean_env(), **GIT_ENVIRONMENT}
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=base, check=True, env=env, timeout=COMMAND_TIMEOUT_SECONDS)
        subprocess.run(["git", "config", "core.excludesFile", "/dev/null"], cwd=base, check=True, env=env, timeout=COMMAND_TIMEOUT_SECONDS)
        subprocess.run(["git", "add", "."], cwd=base, check=True, env=env, timeout=COMMAND_TIMEOUT_SECONDS)
        subprocess.run(["git", "commit", "-q", "--allow-empty", "-m", "base"], cwd=base, check=True, env=env, timeout=COMMAND_TIMEOUT_SECONDS)
        _TEMPLATE_DIR = base
    return _TEMPLATE_DIR


class RepoFixture:
    def __init__(self, files: dict[str, str] | None = None) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name).resolve()
        self.cache_dir = self.root / ".cache"
        if files is None:
            shutil.copytree(_get_template_repo(), self.root, dirs_exist_ok=True)
        else:
            for relative, content in files.items():
                self.write(relative, content)
            self.git("init", "-q", "-b", "main")
            self.git("config", "core.excludesFile", "/dev/null")
            self.commit("base")

    def write(self, relative: str, content: str) -> None:
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def git(self, *arguments: str) -> str:
        return subprocess.run(
            ["git", *arguments],
            cwd=self.root,
            check=True,
            capture_output=True,
            text=True,
            env={**clean_env(), **GIT_ENVIRONMENT},
            timeout=COMMAND_TIMEOUT_SECONDS,
        ).stdout.strip()

    def commit(self, message: str) -> str:
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", message)
        return self.git("rev-parse", "HEAD")

    def run_cli(
        self,
        *args: str,
        use_fixture_cache: bool = True,
    ) -> subprocess.CompletedProcess:
        cmd = [sys.executable, "-B", "-m", "xcode_affected_tests", "--root", str(self.root)]
        if use_fixture_cache and "--cache-dir" not in args and "--no-cache" not in args and "--config" not in args:
            cmd.extend(["--cache-dir", str(self.cache_dir)])
        cmd.extend(args)
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            env=clean_env(),
            timeout=COMMAND_TIMEOUT_SECONDS,
        )

    def select(
        self,
        *paths: str,
        extra: tuple[str, ...] = (),
        use_fixture_cache: bool = True,
    ) -> subprocess.CompletedProcess:
        changed = self.root / ".changed"
        changed.write_text("".join(f"{path}\n" for path in paths), encoding="utf-8")
        return self.run_cli("--changed-paths", str(changed), *extra, use_fixture_cache=use_fixture_cache)

    def report(self, *paths: str, extra: tuple[str, ...] = ()) -> dict:
        changed = self.root / ".changed"
        changed.write_text("".join(f"{path}\n" for path in paths), encoding="utf-8")
        argv = ["--root", str(self.root)]
        if "--cache-dir" not in extra and "--no-cache" not in extra and "--config" not in extra:
            argv.extend(["--cache-dir", str(self.cache_dir)])
        argv.extend(["--changed-paths", str(changed), *extra])
        stdout_buf, stderr_buf = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout_buf), contextlib.redirect_stderr(stderr_buf):
            rc = cli_module.main(argv)
        if rc != 0:
            raise AssertionError(stderr_buf.getvalue())
        return json.loads(stdout_buf.getvalue())

    def close(self) -> None:
        self.temporary.cleanup()


class SelectorFixtureCase(unittest.TestCase):
    def setUp(self) -> None:
        self.fixture = RepoFixture()
        self.addCleanup(self.fixture.close)


class SelectionRuleTests(SelectorFixtureCase):
    def test_changed_test_file_selects_its_classes_including_inherited_bases(self) -> None:
        report = self.fixture.report("DemoAppTests/DerivedTests.swift")
        self.assertEqual(report["decision"], "selected")
        self.assertEqual(report["bundles"], {"DemoAppTests": ["DerivedTests"]})
        self.assertEqual(report["xcodebuild_selectors"], ["DemoAppTests/DerivedTests"])
        self.assertEqual(report["spm_filters"], [])

    def test_production_type_reaches_only_whole_word_mentions_outside_comments(self) -> None:
        report = self.fixture.report("DemoApp/Models/Thing.swift")
        self.assertEqual(report["bundles"], {"DemoAppTests": ["ThingTests"]})
        self.assertEqual(report["reached_files"], {"DemoAppTests/ThingTests.swift": "DemoApp/Models/Thing.swift"})

    def test_comment_only_mention_reaches_nothing(self) -> None:
        report = self.fixture.report("DemoApp/Models/Lonely.swift")
        self.assertEqual(report["decision"], "none")
        self.assertEqual(
            report["unreached"],
            [
                {
                    "path": "DemoApp/Models/Lonely.swift",
                    "reason": "no test file mentions a name it declares and no UI test holds one of its literals",
                }
            ],
        )

    def test_braces_and_interpolation_inside_strings_keep_later_declarations_at_file_scope(self) -> None:
        self.assertEqual(
            self.fixture.report("DemoApp/Models/Quoted.swift")["bundles"],
            {"DemoAppTests": ["QuotedTests"]},
        )

    def test_extension_of_a_production_type_seeds_that_type(self) -> None:
        self.assertEqual(
            self.fixture.report("DemoApp/Models/ThingExtension.swift")["bundles"],
            {"DemoAppTests": ["ThingTests"]},
        )

    def test_extension_of_an_external_type_seeds_its_members_not_the_type(self) -> None:
        self.assertEqual(
            self.fixture.report("DemoApp/Models/DateExtension.swift")["bundles"],
            {"DemoAppTests": ["DateTests"]},
        )

    def test_helpers_pass_names_on_for_two_hops_and_no_further(self) -> None:
        report = self.fixture.report("DemoApp/Models/ChainRoot.swift")
        self.assertEqual(report["bundles"], {"DemoAppTests": ["ChainTests"]})
        self.assertNotIn("DemoAppTests/DeepChainTests.swift", report["reached_files"])

    def test_changed_helper_seeds_its_names(self) -> None:
        self.assertEqual(
            self.fixture.report("DemoAppTests/Support/ChainHelperThree.swift")["bundles"],
            {"DemoAppTests": ["DeepChainTests"]},
        )

    def test_string_literal_naming_a_path_reaches_its_test(self) -> None:
        self.assertEqual(
            self.fixture.report("Tools/Models/spec/Routine.spec")["bundles"],
            {"DemoAppTests": ["SourceReadTests"]},
        )

    def test_package_test_target_sources_run_hosted_and_through_spm(self) -> None:
        report = self.fixture.report("DemoApp/Kernel/Clock.swift")
        self.assertEqual(
            report["bundles"],
            {"DemoAppTests": ["ClockTests"], "package:CoreLibTests": ["ClockTests"]},
        )
        self.assertEqual(report["xcodebuild_selectors"], ["DemoAppTests/ClockTests"])
        self.assertEqual(report["spm_filters"], ["CoreLibTests.ClockTests"])
        self.assertEqual(report["bundle_platforms"]["package:CoreLibTests"], "spm")

    def test_mac_bundle_auto_detected_with_macos_platform(self) -> None:
        report = self.fixture.report("DemoMac/MacThing.swift")
        self.assertEqual(report["bundles"], {"DemoMacTests": ["MacThingTests"]})
        self.assertEqual(report["bundle_platforms"], {"DemoMacTests": "macos"})
        self.assertEqual(report["xcodebuild_selectors"], ["DemoMacTests/MacThingTests"])

    def test_explicit_target_sources_count_as_production(self) -> None:
        self.assertEqual(
            self.fixture.report("DemoWidget/WidgetThing.swift")["bundles"],
            {"DemoAppTests": ["WidgetThingTests"]},
        )

    def test_local_swift_package_sources_map_to_affected_tests_and_manifest_forces_full(self) -> None:
        self.fixture.write(
            "Packages/CoreKit/Package.swift",
            """// swift-tools-version: 6.0
import PackageDescription
let package = Package(name: "CoreKit", targets: [
    .target(name: "AnalyticsKit"),
    .target(name: "TimingKernel", path: "CustomSources/Timing", exclude: ["Ignored.swift"]),
])
""",
        )
        self.fixture.write(
            "Packages/CoreKit/Sources/AnalyticsKit/ArcMath.swift",
            "public struct ArcMath {}\n",
        )
        self.fixture.write(
            "Packages/CoreKit/CustomSources/Timing/TimingCore.swift",
            "public struct TimingCore {}\n",
        )
        self.fixture.write(
            "Packages/CoreKit/CustomSources/Timing/Ignored.swift",
            "public struct IgnoredTiming {}\n",
        )
        self.fixture.write("DemoAppTests/ArcMathTests.swift", xctest("ArcMathTests", "_ = ArcMath()"))
        self.fixture.write("DemoAppTests/TimingCoreTests.swift", xctest("TimingCoreTests", "_ = TimingCore()"))
        self.fixture.write(
            "DemoAppTests/IgnoredTimingTests.swift", xctest("IgnoredTimingTests", "_ = IgnoredTiming()")
        )

        arc_report = self.fixture.report("Packages/CoreKit/Sources/AnalyticsKit/ArcMath.swift")
        self.assertEqual(arc_report["decision"], "selected")
        self.assertEqual(arc_report["bundles"], {"DemoAppTests": ["ArcMathTests"]})

        timing_report = self.fixture.report("Packages/CoreKit/CustomSources/Timing/TimingCore.swift")
        self.assertEqual(timing_report["decision"], "selected")
        self.assertEqual(timing_report["bundles"], {"DemoAppTests": ["TimingCoreTests"]})

        ignored_report = self.fixture.report("Packages/CoreKit/CustomSources/Timing/Ignored.swift")
        self.assertEqual(ignored_report["decision"], "none")
        self.assertEqual(ignored_report["unreached"][0]["reason"], "Swift outside every target")

        manifest_report = self.fixture.report("Packages/CoreKit/Package.swift")
        self.assertEqual(manifest_report["decision"], "full")
        self.assertEqual(
            manifest_report["unmapped"],
            [{"path": "Packages/CoreKit/Package.swift", "reason": "local package manifest"}],
        )

    def test_xc_local_swift_package_reference_outside_packages_dir_counts_as_production(self) -> None:
        project = json.loads((self.fixture.root / "DemoApp.xcodeproj/project.pbxproj").read_text())
        project["objects"]["LOCAL_PKG_REF"] = {
            "isa": "XCLocalSwiftPackageReference",
            "relativePath": "Vendor/LocalCore",
        }
        self.fixture.write("DemoApp.xcodeproj/project.pbxproj", json.dumps(project, indent=1))
        self.fixture.write(
            "Vendor/LocalCore/Package.swift",
            """// swift-tools-version: 6.0
import PackageDescription
let package = Package(name: "LocalCore", targets: [
    .target(name: "LocalCore"),
])
""",
        )
        self.fixture.write("Vendor/LocalCore/Sources/LocalCore/LocalKernel.swift", "public struct LocalKernel {}\n")
        self.fixture.write("DemoAppTests/LocalKernelTests.swift", xctest("LocalKernelTests", "_ = LocalKernel()"))

        report = self.fixture.report("Vendor/LocalCore/Sources/LocalCore/LocalKernel.swift")
        self.assertEqual(report["decision"], "selected")
        self.assertEqual(report["bundles"], {"DemoAppTests": ["LocalKernelTests"]})

        manifest_report = self.fixture.report("Vendor/LocalCore/Package.swift")
        self.assertEqual(manifest_report["decision"], "full")
        self.assertEqual(
            manifest_report["unmapped"],
            [{"path": "Vendor/LocalCore/Package.swift", "reason": "local package manifest"}],
        )

    def test_swift_outside_every_target_and_excepted_files_reach_nothing(self) -> None:
        report = self.fixture.report("Scripts/tool.swift", "DemoApp/Docs/Notes.md", "Tools/Other/Package.swift")
        self.assertEqual(report["decision"], "none")
        self.assertEqual(report["unmapped"], [])
        self.assertEqual(
            [item["path"] for item in report["unreached"]],
            ["Scripts/tool.swift", "DemoApp/Docs/Notes.md", "Tools/Other/Package.swift"],
        )
        self.assertEqual(report["unreached"][0]["reason"], "Swift outside every target")


class UiReachTests(SelectorFixtureCase):
    def test_changed_ui_test_file_selects_its_class(self) -> None:
        report = self.fixture.report("DemoAppUITests/FlowUITests.swift")
        self.assertEqual(report["decision"], "selected")
        self.assertEqual(report["bundles"], {"DemoAppUITests": ["FlowUITests"]})
        self.assertEqual(report["xcodebuild_selectors"], ["DemoAppUITests/FlowUITests"])

    def test_changed_ui_helper_selects_the_classes_using_it(self) -> None:
        self.assertEqual(
            self.fixture.report("DemoAppUITests/Support/FlowLaunch.swift")["bundles"],
            {"DemoAppUITests": ["LaunchUITests"]},
        )

    def test_deleted_ui_test_file_retires_its_class(self) -> None:
        (self.fixture.root / "DemoAppUITests/FlowUITests.swift").unlink()
        report = self.fixture.report("DemoAppUITests/FlowUITests.swift")
        self.assertEqual(report["retired_classes"], ["FlowUITests"])
        self.assertEqual(report["xcodebuild_selectors"], [])

    def test_production_identifier_shared_with_a_ui_class_selects_it(self) -> None:
        report = self.fixture.report("DemoApp/Views/FlowView.swift")
        self.assertEqual(report["bundles"], {"DemoAppUITests": ["FlowUITests"]})
        self.assertEqual(report["xcodebuild_selectors"], ["DemoAppUITests/FlowUITests"])

    def test_production_literal_held_by_a_ui_helper_reaches_the_classes_using_it(self) -> None:
        self.assertEqual(
            self.fixture.report("DemoApp/Launch/LaunchArguments.swift")["bundles"],
            {"DemoAppUITests": ["LaunchUITests"]},
        )

    def test_unrelated_production_change_selects_no_ui_class_even_when_a_ui_test_names_its_type(self) -> None:
        report = self.fixture.report("DemoApp/Models/Thing.swift")
        self.assertEqual(report["bundles"], {"DemoAppTests": ["ThingTests"]})
        self.assertEqual(report["selected_ui_class_count"], 0)

    def test_literal_common_across_production_files_reaches_no_ui_class(self) -> None:
        for index in range(DEFAULT_MAX_UI_LITERAL_PRODUCTION_FILES):
            self.fixture.write(f"DemoApp/Views/Other{index}.swift", f'let other{index} = "flow_start_button"\n')
        self.assertEqual(self.fixture.report("DemoApp/Views/FlowView.swift")["bundles"], {})

    def test_literal_common_across_ui_files_reaches_no_ui_class(self) -> None:
        for index in range(DEFAULT_MAX_UI_LITERAL_UI_FILES):
            self.fixture.write(
                f"DemoAppUITests/Other{index}UITests.swift",
                xctest(f"Other{index}UITests", '_ = "flow_start_button"'),
            )
        self.assertEqual(self.fixture.report("DemoApp/Views/FlowView.swift")["bundles"], {})

    def test_ui_resource_reaches_the_class_naming_its_stem(self) -> None:
        self.assertEqual(
            self.fixture.report("DemoAppUITests/Baselines/flow-summary.axtree.json")["bundles"],
            {"DemoAppUITests": ["BaselineUITests"]},
        )

    def test_ui_resource_no_literal_names_reaches_every_class_in_its_bundle(self) -> None:
        self.assertEqual(
            self.fixture.report("DemoAppUITests/flow.json")["bundles"],
            {"DemoAppUITests": ["BaselineUITests", "FlowUITests", "LaunchUITests"]},
        )

    def test_selection_over_the_ui_class_bound_runs_the_whole_ui_bundle(self) -> None:
        bound = DEFAULT_MAX_SELECTED_UI_CLASSES
        self.fixture.write(
            "DemoAppUITests/ManyUITests.swift",
            "import XCTest\n\n"
            + "".join(f"final class Many{index}UITests: XCTestCase {{}}\n" for index in range(bound + 1)),
        )
        report = self.fixture.report("DemoAppUITests/ManyUITests.swift")
        self.assertEqual(report["decision"], "selected")
        self.assertEqual(
            report["whole_ui_bundle"],
            f"{bound + 1} selected UI classes exceed max_selected_ui_classes={bound}",
        )
        self.assertEqual(report["xcodebuild_selectors"], ["DemoAppUITests"])

        self.fixture.write(
            "DemoAppUITests/ManyUITests.swift",
            "import XCTest\n\n"
            + "".join(f"final class Many{index}UITests: XCTestCase {{}}\n" for index in range(bound)),
        )
        self.assertEqual(len(self.fixture.report("DemoAppUITests/ManyUITests.swift")["xcodebuild_selectors"]), bound)


class FullTriggerTests(SelectorFixtureCase):
    def test_unmappable_paths_force_full(self) -> None:
        for path in (
            "DemoApp.xcodeproj/project.pbxproj",
            "DemoApp/Configuration/App.xcconfig",
            "DemoApp/Info.plist",
            "DemoApp/DemoApp.entitlements",
            "Package.swift",
            "Package.resolved",
            "DemoApp.xcodeproj/xcshareddata/xcschemes/DemoApp.xcscheme",
            "DemoFullSuite.xctestplan",
            "DemoApp/Resources/Copy.json",
            "DemoAppTests/Fixtures/data.json",
            "DemoWidget/Widget.strings",
        ):
            with self.subTest(path=path):
                report = self.fixture.report(path, "DemoApp/Models/Thing.swift")
                self.assertEqual(report["decision"], "full")
                self.assertEqual([item["path"] for item in report["unmapped"]], [path])
                self.assertEqual(
                    report["xcodebuild_selectors"],
                    ["DemoAppTests", "DemoMacTests", "DemoAppUITests"],
                )
                self.assertEqual(report["spm_filters"], ["CoreLibTests"])

    def test_resource_reason_names_the_bundling_target(self) -> None:
        report = self.fixture.report("DemoWidget/Widget.strings")
        self.assertEqual(
            report["unmapped"],
            [{"path": "DemoWidget/Widget.strings", "reason": "resource bundled by DemoWidgetExtension"}],
        )

    def test_selection_over_the_class_bound_becomes_full(self) -> None:
        bound = DEFAULT_MAX_SELECTED_CLASSES
        many = "import XCTest\n\n" + "".join(
            f"final class Many{index}Tests: XCTestCase {{}}\n" for index in range(bound + 1)
        )
        self.fixture.write("DemoAppTests/ManyTests.swift", many)
        report = self.fixture.report("DemoAppTests/ManyTests.swift", "DemoAppUITests/FlowUITests.swift")
        self.assertEqual(report["decision"], "full")
        self.assertIsNone(report["whole_ui_bundle"])
        self.assertEqual(
            report["xcodebuild_selectors"],
            ["DemoAppTests", "DemoMacTests", "DemoAppUITests/FlowUITests"],
        )
        self.assertEqual(
            report["unmapped"],
            [{"path": "*", "reason": f"{bound + 1} selected classes exceed max_selected_classes={bound}"}],
        )

        self.fixture.write(
            "DemoAppTests/ManyTests.swift",
            "import XCTest\n\n"
            + "".join(f"final class Many{index}Tests: XCTestCase {{}}\n" for index in range(bound)),
        )
        self.assertEqual(self.fixture.report("DemoAppTests/ManyTests.swift")["decision"], "selected")

    def test_all_flag_runs_every_bundle_without_changed_paths(self) -> None:
        result = self.fixture.run_cli("--all", "no base")
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual(data["decision"], "full")
        self.assertEqual(data["unmapped"], [{"path": "*", "reason": "no base"}])
        self.assertEqual(data["xcodebuild_selectors"], ["DemoAppTests", "DemoMacTests", "DemoAppUITests"])
        self.assertEqual(data["spm_filters"], ["CoreLibTests"])


class DeletionTests(SelectorFixtureCase):
    def assert_deleted_selection(self, report: dict) -> None:
        self.assertEqual(report["retired_classes"], ["OldTests"])
        self.assertEqual(report["bundles"], {"DemoAppTests": ["MovedTests", "OldFixtureUserTests"]})

    def test_working_tree_deletion_reads_head_content(self) -> None:
        self.fixture.write("DemoAppTests/NewHome.swift", "import XCTest\n\nfinal class MovedTests: XCTestCase {}\n")
        (self.fixture.root / "DemoAppTests/OldTests.swift").unlink()
        self.assert_deleted_selection(self.fixture.report("DemoAppTests/OldTests.swift"))

    def test_committed_deletion_reads_the_deleting_commits_parent(self) -> None:
        self.fixture.write("DemoAppTests/NewHome.swift", "import XCTest\n\nfinal class MovedTests: XCTestCase {}\n")
        (self.fixture.root / "DemoAppTests/OldTests.swift").unlink()
        self.fixture.commit("delete")
        self.fixture.commit("later")
        self.assert_deleted_selection(self.fixture.report("DemoAppTests/OldTests.swift"))

    def test_deleted_production_file_seeds_its_old_names(self) -> None:
        (self.fixture.root / "DemoApp/Models/Thing.swift").unlink()
        self.assertEqual(
            self.fixture.report("DemoApp/Models/Thing.swift")["bundles"],
            {"DemoAppTests": ["ThingTests"]},
        )

    def test_revision_mode_reads_the_tree_at_that_commit(self) -> None:
        base = self.fixture.git("rev-parse", "HEAD")
        (self.fixture.root / "DemoAppTests/ThingTests.swift").unlink()
        self.fixture.commit("drop ThingTests")
        result = self.fixture.select("DemoApp/Models/Thing.swift", extra=("--rev", base))
        self.assertEqual(json.loads(result.stdout)["bundles"], {"DemoAppTests": ["ThingTests"]})
        self.assertEqual(self.fixture.report("DemoApp/Models/Thing.swift")["bundles"], {})


class BasedSelectorCase(SelectorFixtureCase):
    """Commits `base` files, then edits the working tree and selects against `--base HEAD`."""

    def based(self, base: dict[str, str], edits: dict[str, str], *paths: str) -> dict:
        for relative, content in base.items():
            self.fixture.write(relative, content)
        self.fixture.commit("base files")
        for relative, content in edits.items():
            self.fixture.write(relative, content)
        return self.fixture.report(*(paths or tuple(edits)), extra=("--base", "HEAD"))


SUBJECT = "DemoApp/Models/Subject.swift"
SUBJECT_TESTS = {"DemoAppTests/SubjectTests.swift": xctest("SubjectTests", "_ = Subject()")}


class CommentOnlyTests(BasedSelectorCase):
    def assert_comment_only(self, old: str, new: str) -> None:
        report = self.based({SUBJECT: old, **SUBJECT_TESTS}, {SUBJECT: new})
        self.assertEqual(report["decision"], "none", f"comment-only edit should seed nothing: {report['bundles']}")
        self.assertEqual(
            report["unreached"],
            [{"path": SUBJECT, "reason": "comment-only edit and no test names its path"}],
        )

    def assert_propagates(self, old: str, new: str) -> None:
        report = self.based({SUBJECT: old, **SUBJECT_TESTS}, {SUBJECT: new})
        self.assertEqual(report["bundles"], {"DemoAppTests": ["SubjectTests"]}, "a code change must still propagate")

    def test_line_comment_edit_and_the_blank_line_it_leaves_seed_nothing(self) -> None:
        self.assert_comment_only(
            "struct Subject {\n    // old note\n\n    let id = 1 // trailing\n}\n",
            "struct Subject {\n    let id = 1\n}\n",
        )

    def test_without_a_base_a_comment_edit_still_propagates(self) -> None:
        self.fixture.write(SUBJECT, "struct Subject {}\n")
        self.fixture.write("DemoAppTests/SubjectTests.swift", SUBJECT_TESTS["DemoAppTests/SubjectTests.swift"])
        self.fixture.commit("base files")
        self.fixture.write(SUBJECT, "// note\nstruct Subject {}\n")
        self.assertEqual(self.fixture.report(SUBJECT)["bundles"], {"DemoAppTests": ["SubjectTests"]})

    def test_slashes_inside_a_string_literal_are_code(self) -> None:
        self.assert_propagates(
            'struct Subject { let url = "https://a.example // one" }\n',
            'struct Subject { let url = "https://a.example // two" }\n',
        )

    def test_whitespace_inside_a_string_literal_is_code(self) -> None:
        self.assert_propagates(
            'struct Subject { let text = "a b" }\n',
            'struct Subject { let text = "a  b" }\n',
        )

    def test_blank_line_and_indentation_inside_a_multiline_string_are_code(self) -> None:
        old = 'struct Subject {\n    let text = """\n        one\n        two\n        """\n}\n'
        self.assert_propagates(old, old.replace("        one\n", "        one\n\n"))
        self.assert_propagates(old, old.replace("        two\n", "          two\n"))

    def test_comment_closing_a_multiline_string_line_is_comment_only(self) -> None:
        self.assert_comment_only(
            'struct Subject {\n    let text = """\n        one\n        """\n}\n',
            'struct Subject {\n    let text = """\n        one\n        """ // why\n}\n',
        )

    def test_nested_block_comment_is_comment_only(self) -> None:
        self.assert_comment_only(
            "struct Subject {}\n",
            "/* outer /* inner */ still\n\n   \n   comment */\nstruct Subject {}\n",
        )

    def test_multiple_inline_block_comments_on_one_line_are_comment_only(self) -> None:
        self.assert_comment_only(
            "struct Subject {\n    let /* a */ id = /* b */ 1\n}\n",
            "struct Subject {\n    let id = 1\n}\n",
        )

    def test_doc_comment_edit_is_comment_only(self) -> None:
        self.assert_comment_only(
            "/// Old summary.\nstruct Subject {}\n",
            "/// New summary.\n///\n/// - Note: more.\nstruct Subject {}\n",
        )

    def test_code_change_beside_a_comment_change_propagates(self) -> None:
        self.assert_propagates(
            "struct Subject {\n    // old\n    let id = 1\n}\n",
            "struct Subject {\n    // new\n    let id = 2\n}\n",
        )

    def test_raw_string_with_comment_markers_is_code(self) -> None:
        self.assert_propagates(
            'struct Subject { let raw = #"/* one */ // a"# }\n',
            'struct Subject { let raw = #"/* two */ // b"# }\n',
        )

    def test_comment_only_edit_keeps_its_path_literal_reach(self) -> None:
        report = self.based(
            {
                SUBJECT: "struct Subject {}\n",
                **SUBJECT_TESTS,
                "DemoAppTests/SubjectSourceTests.swift": xctest(
                    "SubjectSourceTests", '_ = "Models/Subject.swift"'
                ),
            },
            {SUBJECT: "// note\nstruct Subject {}\n"},
        )
        self.assertEqual(report["bundles"], {"DemoAppTests": ["SubjectSourceTests"]})

    def test_comment_only_test_file_selects_nothing_of_its_own(self) -> None:
        report = self.based(
            SUBJECT_TESTS,
            {"DemoAppTests/SubjectTests.swift": "// note\n" + SUBJECT_TESTS["DemoAppTests/SubjectTests.swift"]},
        )
        self.assertEqual(report["decision"], "none")

    def test_base_that_is_not_a_commit_fails_closed(self) -> None:
        result = self.fixture.select("DemoApp/Models/Thing.swift", extra=("--base", "no-such-revision"))
        self.assertEqual(result.returncode, 70)
        self.assertIn("--base no-such-revision is not a commit", result.stderr)


TABLE = "DemoApp/en.lproj/Localizable.strings"
LOCALIZED = {
    TABLE: '/* Greeting */\n"greeting.title" = "Hi";\n"banner.title" = "Sale";\n',
    "DemoApp/Models/GreetingCopy.swift": (
        "import Foundation\n\nenum GreetingCopy {\n"
        '    static let title = NSLocalizedString("greeting.title", comment: "")\n'
        '    static let farewell = String(localized: "farewell.title")\n}\n'
    ),
    "DemoApp/Models/Banner.swift": (
        'import SwiftUI\n\nstruct BannerView: View {\n    var body: some View { Text("banner.title") }\n}\n'
    ),
    "DemoApp/Models/Quote.swift": (
        'import SwiftUI\n\nstruct QuoteView: View {\n    var body: some View { Text("Say \\"hi\\"") }\n}\n'
    ),
    "DemoAppTests/QuoteViewTests.swift": xctest("QuoteViewTests", "_ = QuoteView()"),
    "DemoAppTests/GreetingCopyTests.swift": xctest("GreetingCopyTests", "_ = GreetingCopy.title"),
    "DemoAppTests/BannerViewTests.swift": xctest("BannerViewTests", "_ = BannerView()"),
    "DemoAppTests/TableReaderTests.swift": xctest(
        "TableReaderTests", '_ = Bundle.main.path(forResource: "Localizable", ofType: "strings")'
    ),
}


@unittest.skipUnless(shutil.which("plutil"), "localization table diffing requires macOS plutil")
class LocalizationKeyTests(BasedSelectorCase):
    def keyed(self, table: str) -> dict:
        return self.based(LOCALIZED, {TABLE: table})

    def test_changed_value_reaches_the_file_naming_its_key_and_table_readers(self) -> None:
        report = self.keyed(LOCALIZED[TABLE].replace('"Hi"', '"Hello"'))
        self.assertEqual(report["decision"], "selected", report["unmapped"])
        self.assertEqual(report["bundles"], {"DemoAppTests": ["GreetingCopyTests", "TableReaderTests"]})

    def test_added_key_reaches_the_file_naming_it(self) -> None:
        report = self.keyed(LOCALIZED[TABLE] + '"farewell.title" = "Bye";\n')
        self.assertEqual(report["bundles"], {"DemoAppTests": ["GreetingCopyTests", "TableReaderTests"]})

    def test_key_named_only_through_text_reaches_its_view(self) -> None:
        report = self.keyed(LOCALIZED[TABLE].replace('"Sale"', '"Sale!"'))
        self.assertEqual(report["bundles"], {"DemoAppTests": ["BannerViewTests", "TableReaderTests"]})

    def test_comment_edit_in_a_table_changes_no_key(self) -> None:
        report = self.keyed(LOCALIZED[TABLE].replace("/* Greeting */", "/* Greetings */"))
        self.assertEqual(report["decision"], "none")

    def test_unreferenced_key_forces_full_and_names_the_key(self) -> None:
        report = self.keyed(LOCALIZED[TABLE] + '"orphan.title" = "Nobody";\n')
        self.assertEqual(report["decision"], "full")
        self.assertEqual(
            report["unmapped"],
            [
                {
                    "path": TABLE,
                    "key": "orphan.title",
                    "reason": "changed localization key no gated Swift string literal equals",
                }
            ],
        )

    def test_removed_key_reaches_the_changed_file_that_held_it(self) -> None:
        report = self.based(
            LOCALIZED,
            {
                TABLE: LOCALIZED[TABLE].replace('"banner.title" = "Sale";\n', ""),
                "DemoApp/Models/Banner.swift": LOCALIZED["DemoApp/Models/Banner.swift"].replace(
                    'Text("banner.title")', 'Text(verbatim: "Sale")'
                ),
            },
        )
        self.assertEqual(report["unmapped"], [])
        self.assertEqual(report["bundles"], {"DemoAppTests": ["BannerViewTests", "TableReaderTests"]})

    def test_escaped_swift_literal_matches_its_unescaped_key(self) -> None:
        report = self.keyed(LOCALIZED[TABLE] + '"Say \\"hi\\"" = "Say hi";\n')
        self.assertEqual(
            report["bundles"],
            {"DemoAppTests": ["QuoteViewTests", "TableReaderTests"]},
            report["unmapped"],
        )

    def test_unparseable_table_forces_full(self) -> None:
        report = self.keyed(LOCALIZED[TABLE] + '"broken" = \n')
        self.assertEqual(report["decision"], "full")
        self.assertEqual([item["path"] for item in report["unmapped"]], [TABLE])
        self.assertTrue(report["unmapped"][0]["reason"].startswith("localization table does not parse"))

    def test_changed_value_a_ui_test_names_reaches_it(self) -> None:
        banner_ui = {
            "DemoAppUITests/BannerUITests.swift": xctest(
                "BannerUITests", '_ = XCUIApplication().staticTexts["Sale"]'
            )
        }
        report = self.based({**LOCALIZED, **banner_ui}, {TABLE: LOCALIZED[TABLE].replace('"Sale"', '"Sale!"')})
        self.assertEqual(
            report["bundles"],
            {
                "DemoAppTests": ["BannerViewTests", "TableReaderTests"],
                "DemoAppUITests": ["BannerUITests"],
            },
        )


class BasedUiReachTests(BasedSelectorCase):
    def test_identifier_removed_from_a_production_file_still_reaches_the_ui_class_naming_it(self) -> None:
        report = self.based({}, {"DemoApp/Views/FlowView.swift": "struct FlowView {}\n"})
        self.assertEqual(report["bundles"], {"DemoAppUITests": ["FlowUITests"]})

    def test_comment_only_production_edit_reaches_no_ui_class(self) -> None:
        flow_view = FILES["DemoApp/Views/FlowView.swift"]
        self.assertEqual(self.based({}, {"DemoApp/Views/FlowView.swift": "// note\n" + flow_view})["bundles"], {})


class CacheAndOutputTests(SelectorFixtureCase):
    def test_cache_is_keyed_by_blob_and_bounded(self) -> None:
        self.fixture.report("DemoApp/Models/Thing.swift")
        cache = self.fixture.cache_dir / "facts.json"
        stored = json.loads(cache.read_text(encoding="utf-8"))
        blob = self.fixture.git("rev-parse", "HEAD:DemoApp/Models/Thing.swift")
        self.assertEqual(stored["entries"][f"prod:{blob}"]["n"], ["Thing"])
        bound = DEFAULT_MAX_CACHE_ENTRIES
        stored["entries"].update(
            {f"prod:{index:040x}": {"n": [], "c": [], "u": [], "x": [], "s": []} for index in range(bound + 50)}
        )
        cache.write_text(json.dumps(stored), encoding="utf-8")
        self.assertEqual(
            self.fixture.report("DemoApp/Models/Thing.swift")["bundles"],
            {"DemoAppTests": ["ThingTests"]},
        )
        trimmed = json.loads(cache.read_text(encoding="utf-8"))["entries"]
        self.assertEqual(len(trimmed), bound)
        self.assertIn(f"prod:{blob}", trimmed)

    def test_stale_cached_facts_never_survive_a_content_change(self) -> None:
        self.fixture.report("DemoApp/Models/Thing.swift")
        self.fixture.write("DemoAppTests/ThingTests.swift", xctest("ThingTests", "_ = 1"))
        self.assertEqual(self.fixture.report("DemoApp/Models/Thing.swift")["bundles"], {})

    def test_no_cache_flag_does_not_create_cache_file(self) -> None:
        no_cache_dir = self.fixture.root / ".unused-cache"
        result = self.fixture.select(
            "DemoApp/Models/Thing.swift",
            extra=("--cache-dir", str(no_cache_dir), "--no-cache"),
            use_fixture_cache=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["bundles"], {"DemoAppTests": ["ThingTests"]})
        self.assertFalse((no_cache_dir / "facts.json").exists())

    def test_compile_errors_name_files_and_their_diff_membership(self) -> None:
        raw = self.fixture.root / "build.raw.log"
        raw.write_text(f"{self.fixture.root}/DemoApp/Models/Lonely.swift:1:1: error: other writer\n")
        log = self.fixture.root / "push.log"
        log.write_text(f"{self.fixture.root}/DemoApp/Models/Thing.swift:2:3: error: broken\nsee {raw}\n")
        result = self.fixture.select("DemoApp/Models/Thing.swift", extra=("--compile-errors", str(log)))
        self.assertEqual(
            result.stdout.splitlines(),
            [
                "DemoApp/Models/Thing.swift\tin-outgoing-diff",
                "DemoApp/Models/Lonely.swift\tnot-in-outgoing-diff",
            ],
        )

    def test_compile_errors_missing_log_fails_closed(self) -> None:
        result = self.fixture.select(
            "DemoApp/Models/Thing.swift",
            extra=("--compile-errors", str(self.fixture.root / "missing.log")),
        )
        self.assertEqual(result.returncode, 70)
        self.assertIn("cannot read --compile-errors log", result.stderr)

    def test_cache_skips_rewrite_when_clean_and_warns_on_unwritable_dir(self) -> None:
        self.fixture.report("DemoApp/Models/Thing.swift")
        cache = self.fixture.cache_dir / "facts.json"
        first_mtime = cache.stat().st_mtime_ns
        self.fixture.report("DemoApp/Models/Thing.swift")
        self.assertEqual(cache.stat().st_mtime_ns, first_mtime)

        blocker = self.fixture.root / "not_a_dir"
        blocker.write_text("file", encoding="utf-8")
        result = self.fixture.select(
            "DemoApp/Models/Thing.swift",
            extra=("--cache-dir", str(blocker)),
            use_fixture_cache=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["bundles"], {"DemoAppTests": ["ThingTests"]})
        self.assertIn("warning: could not write cache", result.stderr)

    def test_missing_explicit_project_fails_closed(self) -> None:
        result = self.fixture.select(
            "DemoApp/Models/Thing.swift",
            extra=("--project", "Missing.xcodeproj"),
        )
        self.assertEqual(result.returncode, 70)
        self.assertIn("target membership is unknown", result.stderr)

    def test_repo_with_no_project_and_no_package_fails_closed(self) -> None:
        (self.fixture.root / "DemoApp.xcodeproj/project.pbxproj").unlink()
        (self.fixture.root / "Package.swift").unlink()
        result = self.fixture.select("DemoApp/Models/Thing.swift")
        self.assertEqual(result.returncode, 70)
        self.assertIn("target membership is unknown", result.stderr)


if __name__ == "__main__":
    unittest.main()
