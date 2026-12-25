"""Tests for generalized features and audit regressions: auto-discovery, multiplatform,
monorepo subdirs, pure/local SwiftPM, Swift Testing, shared files, --git-diff, formats, and config."""
from __future__ import annotations

import json
import sys
import unittest

from tests.test_selector_contracts import (
    APP,
    PROJECT,
    UI,
    UNIT,
    RepoFixture,
    SelectorFixtureCase,
    synchronized,
    target,
    xctest,
)
from xcode_affected_tests.package_manifest import parse_local_package_paths, parse_package
from xcode_affected_tests.project_model import ProjectModel
from xcode_affected_tests.swift_lexer import extract_facts, is_comment_only_change, swift_unescape


class AutoDiscoveryAndPlatformTests(SelectorFixtureCase):
    def test_multiple_xcodeproj_files_fail_closed_until_project_flag_given(self) -> None:
        self.fixture.write("SecondApp.xcodeproj/project.pbxproj", json.dumps(PROJECT, indent=1))
        failed = self.fixture.select("DemoApp/Models/Thing.swift")
        self.assertEqual(failed.returncode, 70)
        self.assertIn("multiple Xcode projects found", failed.stderr)

        selected = self.fixture.report(
            "DemoApp/Models/Thing.swift",
            extra=("--project", "DemoApp.xcodeproj"),
        )
        self.assertEqual(selected["bundles"], {"DemoAppTests": ["ThingTests"]})

    def test_ignored_dir_names_at_any_segment_are_skipped_during_xcodeproj_discovery(self) -> None:
        self.fixture.write("Vendor/Pods/ThirdParty.xcodeproj/project.pbxproj", json.dumps(PROJECT, indent=1))
        self.fixture.write("Sub/.build/Generated.xcodeproj/project.pbxproj", json.dumps(PROJECT, indent=1))
        report = self.fixture.report("DemoApp/Models/Thing.swift")
        self.assertEqual(report["bundles"], {"DemoAppTests": ["ThingTests"]})

    def test_nested_xcodeproj_auto_discovered_with_relative_source_root(self) -> None:
        nested_project = {
            "archiveVersion": "1",
            "objectVersion": "77",
            "rootObject": "PROJ",
            "objects": {
                "PROJ": {"isa": "PBXProject", "mainGroup": "MAIN", "targets": ["APP", "TESTS"]},
                "MAIN": {"isa": "PBXGroup", "sourceTree": "<group>", "children": ["R_APP", "R_TESTS"]},
                "R_APP": synchronized("AppSrc"),
                "R_TESTS": synchronized("AppTests"),
                "APP": target("NestedApp", APP, ("R_APP",)),
                "TESTS": target("NestedAppTests", UNIT, ("R_TESTS",)),
            },
        }
        nested = RepoFixture(
            {
                ".gitignore": ".cache/\n.changed\n",
                "Apps/Nested.xcodeproj/project.pbxproj": json.dumps(nested_project, indent=1),
                "Apps/AppSrc/Engine.swift": "struct Engine {}\n",
                "Apps/AppTests/EngineTests.swift": xctest("EngineTests", "_ = Engine()"),
            }
        )
        self.addCleanup(nested.close)
        report = nested.report("Apps/AppSrc/Engine.swift")
        self.assertEqual(report["decision"], "selected")
        self.assertEqual(report["bundles"], {"NestedAppTests": ["EngineTests"]})

    def test_xcodebuild_and_spm_output_formats_and_platform_filtering(self) -> None:
        all_xcode = self.fixture.select(
            "DemoApp/Kernel/Clock.swift",
            "DemoMac/MacThing.swift",
            "DemoApp/Views/FlowView.swift",
            extra=("--format", "xcodebuild"),
        )
        self.assertEqual(all_xcode.returncode, 0, all_xcode.stderr)
        self.assertEqual(
            all_xcode.stdout.splitlines(),
            [
                "-only-testing:DemoAppTests/ClockTests",
                "-only-testing:DemoMacTests/MacThingTests",
                "-only-testing:DemoAppUITests/FlowUITests",
            ],
        )
        self.assertIn("decision=selected classes=3 ui-classes=1 xcodebuild=3 spm=1", all_xcode.stderr)

        ios_only = self.fixture.select(
            "DemoApp/Kernel/Clock.swift",
            "DemoMac/MacThing.swift",
            "DemoApp/Views/FlowView.swift",
            extra=("--format", "xcodebuild", "--platform", "ios"),
        )
        self.assertEqual(ios_only.returncode, 0, ios_only.stderr)
        self.assertEqual(
            ios_only.stdout.splitlines(),
            [
                "-only-testing:DemoAppTests/ClockTests",
                "-only-testing:DemoAppUITests/FlowUITests",
            ],
        )

        mac_only = self.fixture.select(
            "DemoApp/Kernel/Clock.swift",
            "DemoMac/MacThing.swift",
            extra=("--format", "xcodebuild", "--platform", "macos"),
        )
        self.assertEqual(mac_only.returncode, 0, mac_only.stderr)
        self.assertEqual(mac_only.stdout.splitlines(), ["-only-testing:DemoMacTests/MacThingTests"])

        spm_out = self.fixture.select(
            "DemoApp/Kernel/Clock.swift",
            extra=("--format", "spm"),
        )
        self.assertEqual(spm_out.returncode, 0, spm_out.stderr)
        self.assertEqual(spm_out.stdout.splitlines(), ["--filter=CoreLibTests.ClockTests"])

        none_out = self.fixture.select("DemoApp/Docs/Notes.md", extra=("--format", "xcodebuild"))
        self.assertEqual(none_out.returncode, 0, none_out.stderr)
        self.assertEqual(none_out.stdout, "")

    def test_platform_filter_recomputes_decision_bundles_and_counts_consistently(self) -> None:
        # macOS-only edit queried with --platform ios must return decision="none"
        ios_on_mac_edit = self.fixture.report("DemoMac/MacThing.swift", extra=("--platform", "ios"))
        self.assertEqual(ios_on_mac_edit["decision"], "none")
        self.assertEqual(ios_on_mac_edit["bundles"], {})
        self.assertEqual(ios_on_mac_edit["xcodebuild_selectors"], [])
        self.assertEqual(ios_on_mac_edit["selected_class_count"], 0)
        self.assertEqual(ios_on_mac_edit["reached_files"], {})

        # Unmapped full trigger on a platform with zero targets returns decision="none"
        watchos_on_full = self.fixture.report("DemoApp/Resources/Copy.json", extra=("--platform", "watchos"))
        self.assertEqual(watchos_on_full["decision"], "none")
        self.assertEqual(watchos_on_full["xcodebuild_selectors"], [])
        self.assertIsNone(watchos_on_full["whole_ui_bundle"])

        # Fan-out ceiling hit in iOS bundle does not trigger macOS full run
        many = "import XCTest\n\n" + "".join(
            f"final class Big{i}Tests: XCTestCase {{}}\n" for i in range(405)
        )
        self.fixture.write("DemoAppTests/BigTests.swift", many)
        mac_on_ios_fanout = self.fixture.report("DemoAppTests/BigTests.swift", extra=("--platform", "macos"))
        self.assertEqual(mac_on_ios_fanout["decision"], "none")
        self.assertEqual(mac_on_ios_fanout["unmapped"], [])
        self.assertEqual(mac_on_ios_fanout["xcodebuild_selectors"], [])

    def test_multiplatform_sdkroot_auto_inherited_stripping_and_precedence(self) -> None:
        proj = json.loads(json.dumps(PROJECT))
        objs = proj["objects"]
        # Target with SDKROOT=macosx and SUPPORTED_PLATFORMS=$(inherited): target SDKROOT must beat project SUPPORTED_PLATFORMS!
        objs["MAC_DEBUG"]["buildSettings"] = {
            "SUPPORTED_PLATFORMS": "$(inherited)",
            "SDKROOT": "macosx",
        }
        # Multiplatform target with SDKROOT=auto + SUPPORTED_PLATFORMS spanning ios and macos
        objs["MULTI_CFGLIST"] = {
            "isa": "XCConfigurationList",
            "buildConfigurations": ["MULTI_DEBUG"],
            "defaultConfigurationName": "Debug",
        }
        objs["MULTI_DEBUG"] = {
            "isa": "XCBuildConfiguration",
            "name": "Debug",
            "buildSettings": {
                "SDKROOT": "auto",
                "SUPPORTED_PLATFORMS": "$(inherited) iphoneos iphonesimulator macosx",
            },
        }
        objs["ROOT_MULTI"] = synchronized("MultiTests")
        objs["MAIN"]["children"].append("ROOT_MULTI")
        objs["MULTI_TESTS"] = target("SharedMultiTests", UNIT, ("ROOT_MULTI",), config_list="MULTI_CFGLIST")
        objs["PROJECT"]["targets"].append("MULTI_TESTS")

        self.fixture.write("DemoApp.xcodeproj/project.pbxproj", json.dumps(proj, indent=1))
        self.fixture.write("MultiTests/SharedThingTests.swift", xctest("SharedThingTests", "_ = Thing()"))

        mac_check = self.fixture.report("DemoMac/MacThing.swift")
        self.assertEqual(mac_check["bundle_platforms"]["DemoMacTests"], "macos")

        ios_multi = self.fixture.report("DemoApp/Models/Thing.swift", extra=("--platform", "ios"))
        self.assertEqual(ios_multi["decision"], "selected")
        self.assertEqual(
            ios_multi["bundles"],
            {"DemoAppTests": ["ThingTests"], "SharedMultiTests": ["SharedThingTests"]},
        )
        self.assertEqual(ios_multi["bundle_platforms"]["SharedMultiTests"], "ios,macos")

        mac_multi = self.fixture.report("DemoApp/Models/Thing.swift", extra=("--platform", "macos"))
        self.assertEqual(mac_multi["decision"], "selected")
        self.assertEqual(mac_multi["bundles"], {"SharedMultiTests": ["SharedThingTests"]})
        self.assertEqual(mac_multi["xcodebuild_selectors"], ["SharedMultiTests/SharedThingTests"])

    def test_project_model_edge_cases_copy_files_trailing_slash_and_dot_root(self) -> None:
        pbx = {
            "archiveVersion": "1",
            "objectVersion": "77",
            "rootObject": "PROJ",
            "objects": {
                "PROJ": {"isa": "PBXProject", "mainGroup": "MAIN", "targets": ["APP"]},
                "MAIN": {"isa": "PBXGroup", "sourceTree": "<group>", "children": ["ROOT_DOT"]},
                "ROOT_DOT": synchronized(".", ("EXC_DIR", "EXC_COPY")),
                "EXC_DIR": {
                    "isa": "PBXFileSystemSynchronizedBuildFileExceptionSet",
                    "membershipExceptions": ["Docs/"],
                    "target": "APP",
                },
                "EXC_COPY": {
                    "isa": "PBXFileSystemSynchronizedGroupBuildPhaseMembershipExceptionSet",
                    "membershipExceptions": ["App/KeepMe.swift"],
                    "buildPhase": "COPY_PHASE",
                },
                "COPY_PHASE": {"isa": "PBXCopyFilesBuildPhase", "files": []},
                "APP": target("DotApp", APP, ("ROOT_DOT",), ("COPY_PHASE",)),
            },
        }
        model = ProjectModel.parse(json.dumps(pbx))
        self.assertEqual(model.targets_of("App/KeepMe.swift"), {"DotApp"})
        self.assertEqual(model.targets_of("Docs/Guide.md"), set())


class MonorepoSubdirTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fixture = RepoFixture(
            {
                ".gitignore": "ios/.cache/\nios/.changed\n",
                "backend/server.py": "print('ok')\n",
                "ios/MonoApp.xcodeproj/project.pbxproj": json.dumps(
                    {
                        "archiveVersion": "1",
                        "objectVersion": "77",
                        "rootObject": "PROJ",
                        "objects": {
                            "PROJ": {
                                "isa": "PBXProject",
                                "mainGroup": "MAIN",
                                "targets": ["APP", "TESTS"],
                            },
                            "MAIN": {
                                "isa": "PBXGroup",
                                "sourceTree": "<group>",
                                "children": ["R_APP", "R_TESTS"],
                            },
                            "R_APP": synchronized("App"),
                            "R_TESTS": synchronized("AppTests"),
                            "APP": target("MonoApp", APP, ("R_APP",)),
                            "TESTS": target("MonoAppTests", UNIT, ("R_TESTS",)),
                        },
                    },
                    indent=1,
                ),
                "ios/App/Engine.swift": "struct Engine {}\n",
                "ios/AppTests/EngineTests.swift": xctest("EngineTests", "_ = Engine()"),
                "ios/AppTests/OldMonoTests.swift": xctest("OldMonoTests", "_ = 1"),
            }
        )
        self.addCleanup(self.fixture.close)
        self.ios_root = self.fixture.root / "ios"

    def run_ios_cli(self, *args: str) -> dict:
        result = self.fixture.run_cli(
            "--root",
            str(self.ios_root),
            "--cache-dir",
            str(self.ios_root / ".cache"),
            *args,
            use_fixture_cache=False,
        )
        if result.returncode != 0:
            raise AssertionError(result.stderr)
        return json.loads(result.stdout)

    def test_monorepo_subdir_supports_working_tree_git_diff_base_deletions_and_rev(self) -> None:
        # Modify working-tree Swift file + unrelated backend file + untracked test file
        self.fixture.write("backend/server.py", "print('changed')\n")
        self.fixture.write("ios/App/Engine.swift", "struct Engine { let speed = 2 }\n")
        self.fixture.write("ios/AppTests/NewMonoTests.swift", xctest("NewMonoTests", "_ = 2"))

        diff_report = self.run_ios_cli("--git-diff", "HEAD")
        self.assertEqual(diff_report["decision"], "selected")
        self.assertEqual(diff_report["bundles"], {"MonoAppTests": ["EngineTests", "NewMonoTests"]})

        # Comment-only edit elided under --git-diff HEAD inside subdir
        self.fixture.commit("update engine")
        self.fixture.write("ios/App/Engine.swift", "// note\nstruct Engine { let speed = 2 }\n")
        comment_report = self.run_ios_cli("--git-diff", "HEAD")
        self.assertEqual(comment_report["decision"], "none")

        # Working-tree deletion recovery in monorepo subdir
        self.fixture.write("ios/App/Engine.swift", "struct Engine { let speed = 2 }\n")
        (self.ios_root / "AppTests/OldMonoTests.swift").unlink()
        wt_del = self.run_ios_cli("--git-diff", "HEAD")
        self.assertEqual(wt_del["retired_classes"], ["OldMonoTests"])

        # Committed deletion + --rev in monorepo subdir
        before_del = self.fixture.git("rev-parse", "HEAD")
        self.fixture.commit("delete old mono test")
        changed_file = self.ios_root / ".changed"
        changed_file.write_text("AppTests/OldMonoTests.swift\n", encoding="utf-8")
        committed_del = self.run_ios_cli("--changed-paths", str(changed_file))
        self.assertEqual(committed_del["retired_classes"], ["OldMonoTests"])

        rev_report = self.run_ios_cli("--changed-paths", str(changed_file), "--rev", before_del)
        self.assertEqual(rev_report["bundles"], {"MonoAppTests": ["OldMonoTests"]})


class PureAndLocalSwiftPMTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fixture = RepoFixture(
            {
                ".gitignore": ".cache/\n.changed\n",
                "README.md": "# PureKit\n",
                "Package.swift": """// swift-tools-version: 6.0
import PackageDescription

let package = Package(
    name: "PureKit",
    dependencies: [
        .package(path: "Modules/LocalKit"),
    ],
    targets: [
        // .target(name: "CommentedOut"),
        .target(
            dependencies: [
                .product(name: "ExternalDep", package: "external-dep"),
                .target(name: "SubHelper"),
            ],
            name: "PureCore"
        ),
        .target(name: "SubHelper", exclude: ["Excluded.swift"]),
        .executableTarget(name: "PureCLI", dependencies: ["PureCore"]),
        .testTarget(name: "PureCoreTests", dependencies: ["PureCore"]),
        .testTarget(name: "PureCLITests", dependencies: ["PureCLI"]),
    ]
)
""",
                "Sources/PureCore/Calculator.swift": "public struct Calculator { public init() {} }\n",
                "Sources/PureCore/Resources/config.json": "{}\n",
                "Sources/SubHelper/Helper.swift": "public struct SubHelperType {}\n",
                "Sources/SubHelper/Excluded.swift": "public struct ExcludedSubType {}\n",
                "Sources/PureCLI/Runner.swift": "struct CLIRunner {}\n",
                "Tests/PureCoreTests/CalculatorTests.swift": (
                    "import Testing\n\n@Suite struct CalculatorTests {\n"
                    "    @Test func creates() { _ = Calculator(); _ = SubHelperType(); _ = ExcludedSubType() }\n}\n"
                ),
                "Tests/PureCLITests/RunnerTests.swift": xctest("RunnerTests", "_ = CLIRunner()"),
                "Modules/LocalKit/Package.swift": """// swift-tools-version: 6.0
import PackageDescription

let package = Package(
    name: "LocalKit",
    dependencies: [
        .package(path: "../DeepCore"),
    ],
    targets: [
        .target(name: "LocalKit"),
        .testTarget(name: "LocalKitTests", dependencies: ["LocalKit"]),
    ]
)
""",
                "Modules/LocalKit/Sources/LocalKit/LocalEngine.swift": "public struct LocalEngine {}\n",
                "Modules/LocalKit/Tests/LocalKitTests/LocalEngineTests.swift": xctest(
                    "LocalEngineTests", "_ = LocalEngine(); _ = DeepAtom()"
                ),
                "Modules/DeepCore/Package.swift": """// swift-tools-version: 6.0
import PackageDescription

let package = Package(
    name: "DeepCore",
    targets: [
        .target(name: "DeepCore"),
    ]
)
""",
                "Modules/DeepCore/Sources/DeepCore/DeepAtom.swift": "public struct DeepAtom {}\n",
            }
        )
        self.addCleanup(self.fixture.close)

    def test_pure_spm_repo_selects_without_xcodeproj(self) -> None:
        report = self.fixture.report("Sources/PureCore/Calculator.swift")
        self.assertEqual(report["decision"], "selected")
        self.assertEqual(report["bundles"], {"package:PureCoreTests": ["CalculatorTests"]})
        self.assertEqual(report["spm_filters"], ["PureCoreTests.CalculatorTests"])
        self.assertEqual(report["local_spm_filters"], {})
        self.assertEqual(report["xcodebuild_selectors"], [])
        self.assertIsNone(report["whole_ui_bundle"])

        spm_cli = self.fixture.select("Sources/PureCore/Calculator.swift", extra=("--format", "spm"))
        self.assertEqual(spm_cli.returncode, 0, spm_cli.stderr)
        self.assertEqual(spm_cli.stdout.splitlines(), ["--filter=PureCoreTests.CalculatorTests"])

    def test_nested_target_dependency_does_not_negate_exclude(self) -> None:
        excluded = self.fixture.report("Sources/SubHelper/Excluded.swift")
        self.assertEqual(excluded["decision"], "none")
        self.assertEqual(excluded["unreached"][0]["reason"], "Swift outside every target")

        included = self.fixture.report("Sources/SubHelper/Helper.swift")
        self.assertEqual(included["spm_filters"], ["PureCoreTests.CalculatorTests"])

    def test_recursive_local_packages_and_local_spm_test_target_filters(self) -> None:
        # Local package production change selects local testTarget in local_spm_filters
        local_report = self.fixture.report("Modules/LocalKit/Sources/LocalKit/LocalEngine.swift")
        self.assertEqual(local_report["decision"], "selected")
        self.assertEqual(local_report["local_spm_filters"], {"Modules/LocalKit": ["LocalKitTests.LocalEngineTests"]})
        self.assertEqual(
            local_report["bundles"],
            {"package:Modules/LocalKit:LocalKitTests": ["LocalEngineTests"]},
        )

        # --format spm --package-path emits --filter=... for that local package
        local_cli = self.fixture.select(
            "Modules/LocalKit/Sources/LocalKit/LocalEngine.swift",
            extra=("--format", "spm", "--package-path", "Modules/LocalKit"),
        )
        self.assertEqual(local_cli.returncode, 0, local_cli.stderr)
        self.assertEqual(local_cli.stdout.splitlines(), ["--filter=LocalKitTests.LocalEngineTests"])
        self.assertIn("local-spm=1", local_cli.stderr)

        # Transitive local package Modules/DeepCore discovered via Modules/LocalKit/Package.swift!
        deep_report = self.fixture.report("Modules/DeepCore/Sources/DeepCore/DeepAtom.swift")
        self.assertEqual(deep_report["decision"], "selected")
        self.assertEqual(deep_report["local_spm_filters"], {"Modules/LocalKit": ["LocalKitTests.LocalEngineTests"]})

        # Full decision populates both spm_filters and local_spm_filters
        full_report = self.fixture.report("Package.swift")
        self.assertEqual(full_report["decision"], "full")
        self.assertEqual(full_report["spm_filters"], ["PureCLITests", "PureCoreTests"])
        self.assertEqual(full_report["local_spm_filters"], {"Modules/LocalKit": ["LocalKitTests"]})

    def test_executable_target_is_production(self) -> None:
        report = self.fixture.report("Sources/PureCLI/Runner.swift")
        self.assertEqual(report["decision"], "selected")
        self.assertEqual(report["spm_filters"], ["PureCLITests.RunnerTests"])

    def test_non_target_doc_reaches_nothing_and_non_swift_resource_forces_full(self) -> None:
        readme = self.fixture.report("README.md")
        self.assertEqual(readme["decision"], "none")
        self.assertEqual(readme["spm_filters"], [])

        resource = self.fixture.report("Sources/PureCore/Resources/config.json")
        self.assertEqual(resource["decision"], "full")
        self.assertEqual(
            resource["unmapped"],
            [{"path": "Sources/PureCore/Resources/config.json", "reason": "resource bundled by PureCore"}],
        )

    def test_package_parser_ignores_comments_nested_targets_and_extracts_local_packages(self) -> None:
        manifest = (self.fixture.root / "Package.swift").read_text(encoding="utf-8")
        targets = parse_package(manifest)
        self.assertEqual(
            [t.name for t in targets],
            ["PureCore", "SubHelper", "PureCLI", "PureCoreTests", "PureCLITests"],
        )
        self.assertEqual(parse_local_package_paths(manifest), ["Modules/LocalKit"])


class SharedFilesExtensionsAndBasePropagationTests(SelectorFixtureCase):
    def test_file_shared_by_app_and_ui_tests_seeds_both_domains(self) -> None:
        proj = json.loads((self.fixture.root / "DemoApp.xcodeproj/project.pbxproj").read_text())
        proj["objects"]["ROOT_APP"]["exceptions"].append("UI_SHARED_EXC")
        proj["objects"]["UI_SHARED_EXC"] = {
            "isa": "PBXFileSystemSynchronizedBuildFileExceptionSet",
            "membershipExceptions": ["Shared/SharedIDs.swift"],
            "target": "UITESTS",
        }
        self.fixture.write("DemoApp.xcodeproj/project.pbxproj", json.dumps(proj, indent=1))
        self.fixture.write(
            "DemoApp/Shared/SharedIDs.swift",
            'enum SharedIDs {\n    static let submit = "submit_btn"\n}\n',
        )
        self.fixture.write(
            "DemoAppTests/SharedIDsTests.swift",
            xctest("SharedIDsTests", "_ = SharedIDs.submit"),
        )
        self.fixture.write(
            "DemoAppUITests/SharedIDsUITests.swift",
            xctest("SharedIDsUITests", "_ = SharedIDs.submit"),
        )
        report = self.fixture.report("DemoApp/Shared/SharedIDs.swift")
        self.assertEqual(
            report["bundles"],
            {"DemoAppTests": ["SharedIDsTests"], "DemoAppUITests": ["SharedIDsUITests"]},
        )

    def test_xctest_extension_file_selects_extended_test_class(self) -> None:
        self.fixture.write("DemoApp/Models/ExtraSubject.swift", "struct ExtraSubject {}\n")
        self.fixture.write(
            "DemoAppTests/ThingTests+Extra.swift",
            "extension ThingTests {\n    func testExtra() { _ = ExtraSubject() }\n}\n",
        )
        from_prod = self.fixture.report("DemoApp/Models/ExtraSubject.swift")
        self.assertEqual(from_prod["bundles"], {"DemoAppTests": ["ThingTests"]})

        from_ext = self.fixture.report("DemoAppTests/ThingTests+Extra.swift")
        self.assertEqual(from_ext["bundles"], {"DemoAppTests": ["ThingTests"]})

    def test_base_test_case_propagates_to_subclasses_when_reached_from_production(self) -> None:
        self.fixture.write("DemoApp/Models/BaseModel.swift", "struct BaseModel {}\n")
        self.fixture.write(
            "DemoAppTests/Support/BaseCase.swift",
            "import XCTest\n\nclass DemoBaseCase: XCTestCase {\n    let model = BaseModel()\n}\n",
        )
        report = self.fixture.report("DemoApp/Models/BaseModel.swift")
        self.assertEqual(report["bundles"], {"DemoAppTests": ["DemoBaseCase", "DerivedTests"]})


class SwiftTestingSelectionTests(SelectorFixtureCase):
    def setUp(self) -> None:
        super().setUp()
        self.fixture.write(
            "DemoApp/Models/SwiftTestingModels.swift",
            """
struct AlphaModel {}
struct BetaModel {}
actor GammaService {}
enum DeltaState {}
struct FreeFuncModel {}
struct ExtendedSuiteModel {}
struct RawIdModel {}
""",
        )
        self.fixture.write(
            "DemoAppTests/SwiftTestingSuites.swift",
            """import Testing

struct NonTestHelper {
    let tag = "helper"
}

@Suite("Alpha")
struct AlphaSuiteTests {
    @Test func checksAlpha() { _ = AlphaModel() }
}

@Testing.Suite(.enabled(if: { true }()))
actor GammaActorTests {
    @Test func checksGamma() { _ = GammaService() }
}
""",
        )
        self.fixture.write(
            "DemoAppTests/ImplicitStructTests.swift",
            """import Testing

struct PlainHelperStruct {
    let value = BetaModel()
}

struct ImplicitBetaTests {
    @Test("verifies beta")
    func checksBeta() {
        _ = PlainHelperStruct()
    }
}
""",
        )
        self.fixture.write(
            "DemoAppTests/EnumSuiteTests.swift",
            """import Testing

@Suite
enum DeltaEnumTests {
    @Test static func checksDelta() { _ = DeltaState() }
}
""",
        )
        self.fixture.write(
            "DemoAppTests/FreeFunctionTests.swift",
            """import Testing

@Test("free test")
@MainActor
func checksFreeModel() async throws {
    _ = FreeFuncModel()
}

@Test
func `returns 42 on raw id`() {
    _ = RawIdModel()
}
""",
        )
        self.fixture.write(
            "DemoAppTests/AlphaSuiteExtraTests.swift",
            """import Testing

extension AlphaSuiteTests {
    @Test func checksExtended() {
        _ = ExtendedSuiteModel()
    }
}
""",
        )
        self.fixture.commit("add swift testing suites")

    def test_explicit_suite_struct_actor_enum_free_and_raw_identifier_selected(self) -> None:
        report = self.fixture.report("DemoApp/Models/SwiftTestingModels.swift")
        self.assertEqual(report["decision"], "selected")
        selected = report["bundles"]["DemoAppTests"]
        self.assertIn("AlphaSuiteTests", selected)
        self.assertIn("GammaActorTests", selected)
        self.assertIn("ImplicitBetaTests", selected)
        self.assertIn("DeltaEnumTests", selected)
        self.assertIn("checksFreeModel", selected)
        self.assertIn("returns 42 on raw id", selected)
        self.assertNotIn("NonTestHelper", selected)
        self.assertNotIn("PlainHelperStruct", selected)

    def test_changed_swift_testing_file_selects_only_suites(self) -> None:
        report = self.fixture.report("DemoAppTests/ImplicitStructTests.swift")
        self.assertEqual(report["bundles"], {"DemoAppTests": ["ImplicitBetaTests"]})

    def test_changed_free_test_file_selects_functions(self) -> None:
        report = self.fixture.report("DemoAppTests/FreeFunctionTests.swift")
        self.assertEqual(report["bundles"], {"DemoAppTests": ["checksFreeModel", "returns 42 on raw id"]})

    def test_deleted_swift_testing_suite_is_retired_or_followed_on_move(self) -> None:
        (self.fixture.root / "DemoAppTests/EnumSuiteTests.swift").unlink()
        retired = self.fixture.report("DemoAppTests/EnumSuiteTests.swift")
        self.assertEqual(retired["retired_classes"], ["DeltaEnumTests"])

        self.fixture.write(
            "DemoAppTests/MovedDeltaTests.swift",
            "import Testing\n@Suite enum DeltaEnumTests { @Test static func moved() {} }\n",
        )
        moved = self.fixture.report("DemoAppTests/EnumSuiteTests.swift")
        self.assertEqual(moved["retired_classes"], [])
        self.assertEqual(moved["bundles"], {"DemoAppTests": ["DeltaEnumTests"]})

    def test_comment_only_edit_on_swift_testing_file_selects_nothing(self) -> None:
        original = (self.fixture.root / "DemoAppTests/EnumSuiteTests.swift").read_text(encoding="utf-8")
        self.fixture.write("DemoAppTests/EnumSuiteTests.swift", "// doc note\n" + original)
        report = self.fixture.report("DemoAppTests/EnumSuiteTests.swift", extra=("--base", "HEAD"))
        self.assertEqual(report["decision"], "none")


class GitDiffCliTests(SelectorFixtureCase):
    def test_git_diff_discovers_modified_untracked_and_enables_base_automatically(self) -> None:
        original = (self.fixture.root / "DemoApp/Models/Thing.swift").read_text(encoding="utf-8")
        self.fixture.write("DemoApp/Models/Thing.swift", "// comment only\n" + original)
        elided = self.fixture.run_cli("--git-diff", "HEAD")
        self.assertEqual(elided.returncode, 0, elided.stderr)
        self.assertEqual(json.loads(elided.stdout)["decision"], "none")

        no_base = self.fixture.run_cli("--git-diff", "HEAD", "--no-base")
        self.assertEqual(no_base.returncode, 0, no_base.stderr)
        self.assertEqual(json.loads(no_base.stdout)["bundles"], {"DemoAppTests": ["ThingTests"]})

        self.fixture.write("DemoAppTests/BrandNewTests.swift", xctest("BrandNewTests", "_ = 1"))
        with_new = self.fixture.run_cli("--git-diff", "HEAD")
        self.assertEqual(with_new.returncode, 0, with_new.stderr)
        self.assertEqual(json.loads(with_new.stdout)["bundles"], {"DemoAppTests": ["BrandNewTests"]})

    def test_git_diff_range_binds_revision_to_target_and_rejects_conflicting_rev(self) -> None:
        base = self.fixture.git("rev-parse", "HEAD")
        self.fixture.git("checkout", "-q", "-b", "feature")
        self.fixture.write("DemoApp/Models/Thing.swift", "struct Thing { let value = 2 }\n")
        head = self.fixture.commit("update Thing")

        # Advance main on an unrelated file
        self.fixture.git("checkout", "-q", "main")
        self.fixture.write("DemoMac/MacThing.swift", "struct MacThing { let value = 9 }\n")
        self.fixture.commit("advance main")

        # Return to feature and dirty the working tree by deleting ThingTests.swift:
        # --git-diff BASE..HEAD must inspect tree AT HEAD (so ThingTests is still selected!)
        self.fixture.git("checkout", "-q", "feature")
        (self.fixture.root / "DemoAppTests/ThingTests.swift").unlink()

        double_dot = self.fixture.run_cli("--git-diff", f"{base}..{head}")
        self.assertEqual(double_dot.returncode, 0, double_dot.stderr)
        self.assertEqual(json.loads(double_dot.stdout)["bundles"], {"DemoAppTests": ["ThingTests"]})

        triple_dot = self.fixture.run_cli("--git-diff", "main...HEAD")
        self.assertEqual(triple_dot.returncode, 0, triple_dot.stderr)
        self.assertEqual(json.loads(triple_dot.stdout)["bundles"], {"DemoAppTests": ["ThingTests"]})

        conflict = self.fixture.run_cli("--git-diff", f"{base}..{head}", "--rev", base)
        self.assertEqual(conflict.returncode, 70)
        self.assertIn("conflicting --rev", conflict.stderr)

    def test_git_diff_tracks_renames_and_changed_paths_normalizes_dot_slash(self) -> None:
        self.fixture.git("mv", "DemoAppTests/OldTests.swift", "DemoAppTests/RenamedOldTests.swift")
        result = self.fixture.run_cli("--git-diff", "HEAD")
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual(data["bundles"], {"DemoAppTests": ["MovedTests", "OldFixtureUserTests", "OldTests"]})

        normalized = self.fixture.report("./DemoApp//Models/Thing.swift")
        self.assertEqual(normalized["bundles"], {"DemoAppTests": ["ThingTests"]})


class ConfigFileTests(SelectorFixtureCase):
    def test_json_config_overrides_limits_and_non_target_roots(self) -> None:
        cfg = self.fixture.root / "selector.json"
        cfg.write_text(
            json.dumps(
                {
                    "max_selected_classes": 1,
                    "max_helper_depth": 3,
                    "non_target_roots": ["Scripts", "Tools", "IgnoredDocs"],
                    "cache_dir": ".custom-cache",
                }
            ),
            encoding="utf-8",
        )
        report = self.fixture.report(
            "DemoApp/Models/ChainRoot.swift",
            extra=("--config", str(cfg)),
        )
        self.assertEqual(report["decision"], "full")
        self.assertIn("2 selected classes exceed max_selected_classes=1", report["unmapped"][0]["reason"])
        self.assertTrue((self.fixture.root / ".custom-cache/facts.json").exists())

        self.fixture.write("IgnoredDocs/Info.plist", "<plist/>")
        ignored = self.fixture.report("IgnoredDocs/Info.plist", extra=("--config", str(cfg)))
        self.assertEqual(ignored["decision"], "none")

    @unittest.skipIf(sys.version_info < (3, 11), "tomllib requires Python 3.11+")
    def test_toml_config_supports_tool_table_and_flat_format(self) -> None:
        cfg = self.fixture.root / "pyproject.toml"
        cfg.write_text(
            """[tool.xcode-affected-tests]
project = "DemoApp.xcodeproj"
max_selected_ui_classes = 1
min_ui_literal_chars = 6
cache_dir = ".toml-cache"
""",
            encoding="utf-8",
        )
        report = self.fixture.report(
            "DemoAppUITests/FlowUITests.swift",
            "DemoAppUITests/LaunchUITests.swift",
            extra=("--config", str(cfg)),
        )
        self.assertEqual(report["decision"], "selected")
        self.assertEqual(report["xcodebuild_selectors"], ["DemoAppUITests"])
        self.assertTrue((self.fixture.root / ".toml-cache/facts.json").exists())

    def test_invalid_config_fails_closed(self) -> None:
        bad = self.fixture.root / "bad.json"
        bad.write_text(json.dumps({"unknown_key": 123}), encoding="utf-8")
        result = self.fixture.select("DemoApp/Models/Thing.swift", extra=("--config", str(bad)))
        self.assertEqual(result.returncode, 70)
        self.assertIn("unknown config key", result.stderr)


class SwiftLexerUnitTests(unittest.TestCase):
    def test_unescape_handles_unicode_scalars_and_raw_strings(self) -> None:
        self.assertEqual(swift_unescape(r'hello\n\"world\"\u{21}'), 'hello\n"world"!')
        self.assertEqual(swift_unescape(r"C:\new\path", hashes=1), r"C:\new\path")
        self.assertEqual(swift_unescape(r"a\#nb\#u{21}", hashes=1), "a\nb!")

    def test_extract_facts_handles_nested_suite_and_raw_interpolation(self) -> None:
        source = '''
enum OuterNamespace {
    @Suite
    struct InnerTests {
        @Test func runs() {
            let s = #"raw \\#(OuterNamespace.self) // not comment"#
            _ = s
        }
    }
}
'''
        facts = extract_facts(source, test_role=True)
        self.assertEqual(facts["u"], ["OuterNamespace"])
        self.assertIn("OuterNamespace", facts["t"])

    def test_macro_conditional_braces_regex_literals_and_raw_identifiers(self) -> None:
        source = """
public macro CustomLog() = #externalMacro(module: "M", type: "T")

#if os(iOS)
struct PlatformView: UIView {
#elseif os(macOS)
struct PlatformView: NSView {
#else
struct PlatformView: AnyView {
#endif
    let pattern = /foo"bar{baz/
    let extended = #/a /* not comment */ { b/#
    let division = 10 / 2 / 5
}

struct AfterConditionalAndRegex {}

@Test func `returns 42`() {}
"""
        facts = extract_facts(source, test_role=True)
        self.assertIn("CustomLog", facts["n"])
        self.assertIn("PlatformView", facts["n"])
        self.assertIn("AfterConditionalAndRegex", facts["n"])
        self.assertIn("returns 42", facts["u"])

    def test_comment_only_change_preserves_multiline_string_raw_interpolation_and_regex(self) -> None:
        old = 'let s = #"hello \\#(x) // keep"# // drop\nlet r = /foo"bar/ // drop\nlet e = #/a /* keep */ b/#\n'
        new = 'let s = #"hello \\#(x) // keep"#\nlet r = /foo"bar/\nlet e = #/a /* keep */ b/#\n'
        self.assertTrue(is_comment_only_change(old, new))
        self.assertFalse(is_comment_only_change(old, new.replace('/foo"bar/', '/foo"baz/')))
        self.assertFalse(is_comment_only_change(old, new.replace("/* keep */", "/* diff */")))


if __name__ == "__main__":
    unittest.main()
