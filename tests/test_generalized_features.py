"""Tests for generalized features: auto-discovery, pure SwiftPM, Swift Testing, --git-diff, formats, and config."""
from __future__ import annotations

import json
import sys
import unittest

from tests.test_selector_contracts import (
    APP,
    PROJECT,
    UNIT,
    RepoFixture,
    SelectorFixtureCase,
    synchronized,
    target,
    xctest,
)
from xcode_affected_tests.package_manifest import parse_package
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
        self.assertEqual(spm_out.stdout.splitlines(), ["--filter CoreLibTests.ClockTests"])

        none_out = self.fixture.select("DemoApp/Docs/Notes.md", extra=("--format", "xcodebuild"))
        self.assertEqual(none_out.returncode, 0, none_out.stderr)
        self.assertEqual(none_out.stdout, "")


class PureSwiftPMTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fixture = RepoFixture(
            {
                ".gitignore": ".cache/\n.changed\n",
                "README.md": "# PureKit\n",
                "Package.swift": """// swift-tools-version: 6.0
import PackageDescription

let package = Package(
    name: "PureKit",
    targets: [
        // .target(name: "CommentedOut"),
        .target(
            dependencies: [
                .product(name: "ExternalDep", package: "external-dep"),
            ],
            name: "PureCore"
        ),
        .executableTarget(name: "PureCLI", dependencies: ["PureCore"]),
        .testTarget(name: "PureCoreTests", dependencies: ["PureCore"]),
        .testTarget(name: "PureCLITests", dependencies: ["PureCLI"]),
    ]
)
""",
                "Sources/PureCore/Calculator.swift": "public struct Calculator { public init() {} }\n",
                "Sources/PureCore/Resources/config.json": "{}\n",
                "Sources/PureCLI/Runner.swift": "struct CLIRunner {}\n",
                "Tests/PureCoreTests/CalculatorTests.swift": (
                    "import Testing\n\n@Suite struct CalculatorTests {\n"
                    "    @Test func creates() { _ = Calculator() }\n}\n"
                ),
                "Tests/PureCLITests/RunnerTests.swift": xctest("RunnerTests", "_ = CLIRunner()"),
            }
        )
        self.addCleanup(self.fixture.close)

    def test_pure_spm_repo_selects_without_xcodeproj(self) -> None:
        report = self.fixture.report("Sources/PureCore/Calculator.swift")
        self.assertEqual(report["decision"], "selected")
        self.assertEqual(report["bundles"], {"package:PureCoreTests": ["CalculatorTests"]})
        self.assertEqual(report["spm_filters"], ["PureCoreTests.CalculatorTests"])
        self.assertEqual(report["xcodebuild_selectors"], [])
        self.assertIsNone(report["whole_ui_bundle"])

        spm_cli = self.fixture.select("Sources/PureCore/Calculator.swift", extra=("--format", "spm"))
        self.assertEqual(spm_cli.returncode, 0, spm_cli.stderr)
        self.assertEqual(spm_cli.stdout.splitlines(), ["--filter PureCoreTests.CalculatorTests"])

    def test_executable_target_is_production(self) -> None:
        report = self.fixture.report("Sources/PureCLI/Runner.swift")
        self.assertEqual(report["decision"], "selected")
        self.assertEqual(report["spm_filters"], ["PureCLITests.RunnerTests"])

    def test_non_target_doc_reaches_nothing_and_package_manifest_forces_full(self) -> None:
        readme = self.fixture.report("README.md")
        self.assertEqual(readme["decision"], "none")
        self.assertEqual(readme["spm_filters"], [])

        manifest = self.fixture.report("Package.swift")
        self.assertEqual(manifest["decision"], "full")
        self.assertEqual(manifest["spm_filters"], ["PureCLITests", "PureCoreTests"])
        self.assertEqual(manifest["xcodebuild_selectors"], [])
        self.assertIsNone(manifest["whole_ui_bundle"])

    def test_non_swift_resource_inside_spm_target_forces_full(self) -> None:
        report = self.fixture.report("Sources/PureCore/Resources/config.json")
        self.assertEqual(report["decision"], "full")
        self.assertEqual(
            report["unmapped"],
            [{"path": "Sources/PureCore/Resources/config.json", "reason": "resource bundled by PureCore"}],
        )

    def test_package_parser_ignores_comments_and_nested_product_names(self) -> None:
        manifest = (self.fixture.root / "Package.swift").read_text(encoding="utf-8")
        targets = parse_package(manifest)
        self.assertEqual([t.name for t in targets], ["PureCore", "PureCLI", "PureCoreTests", "PureCLITests"])


class SwiftTestingSelectionTests(SelectorFixtureCase):
    def setUp(self) -> None:
        super().setUp()
        self.fixture.write("DemoApp/Models/SwiftTestingModels.swift", """
struct AlphaModel {}
struct BetaModel {}
actor GammaService {}
enum DeltaState {}
struct FreeFuncModel {}
struct ExtendedSuiteModel {}
""")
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

    def test_explicit_suite_struct_and_actor_selected_without_non_test_helpers(self) -> None:
        report = self.fixture.report("DemoApp/Models/SwiftTestingModels.swift")
        self.assertEqual(report["decision"], "selected")
        selected = report["bundles"]["DemoAppTests"]
        self.assertIn("AlphaSuiteTests", selected)
        self.assertIn("GammaActorTests", selected)
        self.assertIn("ImplicitBetaTests", selected)
        self.assertIn("DeltaEnumTests", selected)
        self.assertIn("checksFreeModel", selected)
        self.assertNotIn("NonTestHelper", selected)
        self.assertNotIn("PlainHelperStruct", selected)

    def test_changed_swift_testing_file_selects_only_suites(self) -> None:
        report = self.fixture.report("DemoAppTests/ImplicitStructTests.swift")
        self.assertEqual(report["bundles"], {"DemoAppTests": ["ImplicitBetaTests"]})

    def test_changed_free_test_file_selects_function(self) -> None:
        report = self.fixture.report("DemoAppTests/FreeFunctionTests.swift")
        self.assertEqual(report["bundles"], {"DemoAppTests": ["checksFreeModel"]})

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
        # Comment-only edit on Thing.swift should be elided automatically by --git-diff HEAD
        original = (self.fixture.root / "DemoApp/Models/Thing.swift").read_text(encoding="utf-8")
        self.fixture.write("DemoApp/Models/Thing.swift", "// comment only\n" + original)
        elided = self.fixture.run_cli("--git-diff", "HEAD")
        self.assertEqual(elided.returncode, 0, elided.stderr)
        self.assertEqual(json.loads(elided.stdout)["decision"], "none")

        # --no-base disables automatic --base so the comment edit propagates
        no_base = self.fixture.run_cli("--git-diff", "HEAD", "--no-base")
        self.assertEqual(no_base.returncode, 0, no_base.stderr)
        self.assertEqual(json.loads(no_base.stdout)["bundles"], {"DemoAppTests": ["ThingTests"]})

        # Untracked new test file is discovered automatically
        self.fixture.write("DemoAppTests/BrandNewTests.swift", xctest("BrandNewTests", "_ = 1"))
        with_new = self.fixture.run_cli("--git-diff", "HEAD")
        self.assertEqual(with_new.returncode, 0, with_new.stderr)
        self.assertEqual(json.loads(with_new.stdout)["bundles"], {"DemoAppTests": ["BrandNewTests"]})

    def test_git_diff_commit_range_and_triple_dot_merge_base(self) -> None:
        base = self.fixture.git("rev-parse", "HEAD")
        self.fixture.git("checkout", "-q", "-b", "feature")
        self.fixture.write("DemoApp/Models/Thing.swift", "struct Thing { let value = 2 }\n")
        head = self.fixture.commit("update Thing")

        # Advance main on an unrelated file
        self.fixture.git("checkout", "-q", "main")
        self.fixture.write("DemoMac/MacThing.swift", "struct MacThing { let value = 9 }\n")
        self.fixture.commit("advance main")

        self.fixture.git("checkout", "-q", "feature")
        double_dot = self.fixture.run_cli("--git-diff", f"{base}..{head}")
        self.assertEqual(double_dot.returncode, 0, double_dot.stderr)
        self.assertEqual(json.loads(double_dot.stdout)["bundles"], {"DemoAppTests": ["ThingTests"]})

        triple_dot = self.fixture.run_cli("--git-diff", "main...HEAD")
        self.assertEqual(triple_dot.returncode, 0, triple_dot.stderr)
        self.assertEqual(json.loads(triple_dot.stdout)["bundles"], {"DemoAppTests": ["ThingTests"]})

    def test_git_diff_tracks_renames_as_delete_plus_add(self) -> None:
        self.fixture.git("mv", "DemoAppTests/OldTests.swift", "DemoAppTests/RenamedOldTests.swift")
        result = self.fixture.run_cli("--git-diff", "HEAD")
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual(data["bundles"], {"DemoAppTests": ["MovedTests", "OldFixtureUserTests", "OldTests"]})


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
        # With max_helper_depth=3, ChainRoot now reaches DeepChainTests too (2 classes > max_selected_classes=1 -> full!)
        report = self.fixture.report(
            "DemoApp/Models/ChainRoot.swift",
            extra=("--config", str(cfg)),
        )
        self.assertEqual(report["decision"], "full")
        self.assertIn("2 selected classes exceed max_selected_classes=1", report["unmapped"][0]["reason"])
        self.assertTrue((self.fixture.root / ".custom-cache/facts.json").exists())

        # File under custom non_target_roots is ignored even if named Info.plist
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
        # FlowUITests + LaunchUITests = 2 > max_selected_ui_classes=1 -> whole_ui_bundle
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

    def test_comment_only_change_preserves_multiline_string_and_raw_interpolation(self) -> None:
        old = 'let s = #"hello \\#(x) // keep"# // drop\n'
        new = 'let s = #"hello \\#(x) // keep"#\n'
        self.assertTrue(is_comment_only_change(old, new))
        changed = 'let s = #"hello \\#(x) // changed"#\n'
        self.assertFalse(is_comment_only_change(old, changed))


if __name__ == "__main__":
    unittest.main()
