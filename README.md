# xcode-affected-tests

Zero-dependency, zero-build class-level selective test runner for Xcode 16 (`PBXFileSystemSynchronizedRootGroup`), SwiftPM, XCTest, Swift Testing (`@Suite`), and XCUITest.

Given a git diff or changed-file list, `xcode-affected-tests` maps edited Swift files, localization tables, and UI fixtures directly to `-only-testing:Bundle/Class` and `swift test --filter Target.Class` selectors in milliseconds — without compiling your project or maintaining target lists by hand.

## Proof Boundaries (Read First)

- **Lexical symbol/mention graph, not a full compiler dependency graph:** Production changes seed their declared file-scope symbols (and extended types) into a 1-hop mention graph over test bundles, followed by up to `max_helper_depth` (default `2`) hops through test helper files. It does **not** trace multi-hop transitive production edges `A -> B -> BTests` where `BTests` never mentions `A`. Use it as a fast local, pre-push, or PR feedback selector paired with full test runs on `main`.
- **Declarative `Package.swift` parsing:** `.target`, `.testTarget`, `.executableTarget`, and `.macro` entries are parsed lexically. Dynamic Swift control flow or helper functions that generate targets at runtime are not evaluated.
- **macOS `plutil` for Xcode & `.strings`:** Parsing OpenStep/XML/binary `project.pbxproj` files and `.strings`/`.stringsdict` tables invokes macOS `plutil`. Pure SwiftPM repositories without `.strings` tables do not require `plutil`.

## Quick Start

Requires Python 3.10+ and `git` (zero third-party runtime dependencies).

```bash
# Run directly from source
PYTHONPATH=src python3 -m xcode_affected_tests --git-diff origin/main --format xcodebuild

# Or install editable / run via uvx
uvx --from . xcode-affected-tests --git-diff origin/main --format xcodebuild
```

### Run Affected `xcodebuild` Tests

```bash
selectors=($(xcode-affected-tests --git-diff origin/main --platform ios --format xcodebuild))
if [ "${#selectors[@]}" -gt 0 ]; then
  xcodebuild test -scheme MyApp -destination 'platform=iOS Simulator,name=iPhone 16' "${selectors[@]}"
fi
```

Sample `--format xcodebuild` stdout (summary goes to stderr):

```text
-only-testing:MyAppTests/ClockTests
-only-testing:MyAppTests/ParserSuiteTests
-only-testing:MyAppUITests/FlowUITests
```

### Run Affected SwiftPM Tests

```bash
filters=($(xcode-affected-tests --git-diff origin/main --format spm))
if [ "${#filters[@]}" -gt 0 ]; then
  swift test "${filters[@]}"
fi
```

Sample `--format spm` stdout:

```text
--filter CoreLibTests.ClockTests
--filter CoreLibTests.ParserSuiteTests
```

### Structured JSON Output (`--format json`)

```json
{
  "schema": 1,
  "decision": "selected",
  "changed_paths": 2,
  "selected_class_count": 2,
  "max_selected_classes": 400,
  "selected_ui_class_count": 1,
  "max_selected_ui_classes": 12,
  "whole_ui_bundle": null,
  "bundles": {
    "MyAppTests": ["ClockTests"],
    "MyAppUITests": ["FlowUITests"],
    "package:CoreLibTests": ["ClockTests"]
  },
  "bundle_platforms": {
    "MyAppTests": "ios",
    "MyAppUITests": "ios",
    "package:CoreLibTests": "spm"
  },
  "xcodebuild_selectors": [
    "MyAppTests/ClockTests",
    "MyAppUITests/FlowUITests"
  ],
  "spm_filters": [
    "CoreLibTests.ClockTests"
  ],
  "unmapped": [],
  "unreached": [],
  "retired_classes": [],
  "reached_files": {
    "MyAppTests/Kernel/ClockTests.swift": "MyApp/Kernel/Clock.swift",
    "MyAppUITests/FlowUITests.swift": "MyApp/Views/FlowView.swift"
  }
}
```

### GitHub Actions Snippet

```yaml
- name: Select affected tests
  id: select
  run: |
    report="$(xcode-affected-tests --git-diff origin/${{ github.base_ref }}...HEAD --platform ios --format json)"
    echo "$report" > affected.json
    decision="$(python3 -c 'import json; print(json.load(open("affected.json"))["decision"])')"
    echo "decision=$decision" >> "$GITHUB_OUTPUT"

- name: Run Xcode tests
  if: steps.select.outputs.decision != 'none'
  run: |
    args=($(xcode-affected-tests --git-diff origin/${{ github.base_ref }}...HEAD --platform ios --format xcodebuild))
    xcodebuild test -scheme MyApp -destination 'platform=iOS Simulator,name=iPhone 16' "${args[@]}"
```

## How It Works

1. **Zero-config Xcode 16 & SwiftPM auto-discovery:**
   - Finds your `.xcodeproj/project.pbxproj` automatically (or runs standalone on a pure SwiftPM repo with only `Package.swift`).
   - Resolves `PBXNativeTarget` unit-test (`bundle.unit-test`) and UI-test (`bundle.ui-testing`) targets, platform metadata (`SUPPORTED_PLATFORMS` / `SDKROOT`), explicit `PBXSourcesBuildPhase` / `PBXResourcesBuildPhase` / `PBXVariantGroup` entries, Xcode 16 `PBXFileSystemSynchronizedRootGroup` + XOR `PBXFileSystemSynchronizedBuildFileExceptionSet` membership, and `XCLocalSwiftPackageReference` local packages.
2. **XCTest and Swift Testing support:**
   - Identifies `XCTestCase` subclasses through transitive inheritance (up to depth 32).
   - Identifies Swift Testing `@Suite` (`struct`, `class`, `actor`, `enum`), implicit suites containing `@Test` methods (ignoring non-test helper structs in the same file), extensions adding `@Test` methods, and top-level free `@Test` functions.
3. **Git-blob-SHA LRU cache:**
   - Caches extracted per-file facts keyed by `(role, git-blob-sha)` using atomic `mkstemp` + `os.replace` writes in `~/Library/Caches/xcode-affected-tests/<repo-hash>/facts.json` (bounded to `16000` entries; override with `--cache-dir` or disable with `--no-cache`).
4. **Smart production `extension` seeding:**
   - An `extension` of a project-declared type seeds the extended type name.
   - An `extension` of an external type (`Date`, `View`, `String`) seeds only its declared member names so extending `Date` does not select every test mentioning `Date`.
5. **Unit-vs-UI isolation & distinctive UI literals:**
   - Symbol names never cross between unit tests and XCUITest bundles (UI tests do not link app symbols).
   - Production Swift edits reach XCUITest classes only through distinctive string literals (accessibility identifiers, launch arguments, labels) that are at least `min_ui_literal_chars` (default `4`) characters with a letter and appear in at most `max_ui_literal_production_files` (default `2`) production files and `max_ui_literal_ui_files` (default `2`) UI files.
   - Changed UI fixtures/baselines reach UI tests naming their filename or stem, or the whole UI bundle if unnamed.
6. **Diff-aware `.strings` / `.stringsdict` key diffing:**
   - When `--base` is provided (enabled automatically by `--git-diff`), localization tables are converted via `plutil` and diffed key-by-key.
   - Added, removed, or changed keys seed every gated Swift file containing that exact unescaped string literal, reach UI tests referencing the key or its old/new string value, and reach tests referencing the table stem or `.lproj`.
   - Unreferenced keys or unparseable tables fail closed to `full`.
7. **Comment-only edit elision:**
   - With `--base` (or `--git-diff`), a self-contained dual-pass Swift comment-span lexer strips `//`, `///`, and nested `/* /* */ */` comments plus non-literal whitespace while preserving indentation and blank lines inside multiline `"""..."""` string literals. Comment-only edits seed nothing (while retaining explicit `#filePath` / path-literal reach).
8. **Deleted-file recovery & fail-closed boundaries:**
   - Deleted test or production files are recovered from `HEAD` or the deleting commit's parent; deleted test classes are listed under `retired_classes` (or followed to their new file if moved).
   - `.pbxproj`, `.xcconfig`, `.xcscheme`, `.xctestplan`, `.entitlements`, `Info.plist`, `Package.swift`, `Package.resolved`, non-UI bundled resources, and fan-out ceilings (`max_selected_classes=400`, `max_selected_ui_classes=12`) fail closed to `full` (or whole UI bundle).

## CLI Options

| Flag | Description |
| --- | --- |
| `--git-diff SPEC` | Compute changed paths from `BASE`, `BASE..HEAD`, or `BASE...HEAD` (+ working tree/untracked when target omitted); automatically sets `--base` unless `--no-base`. |
| `--changed-paths FILE` | Read repository-relative changed paths (one per line) instead of running `git diff`. |
| `--root DIR` | Repository root (default: current working directory). |
| `--rev REV` | Inspect the repository tree at commit `REV` instead of the working tree. |
| `--base REV` | Repeatable base commit for comment-only elision and `.strings`/`.stringsdict` key diffing. |
| `--no-base` | Disable automatic `--base` inference with `--git-diff`. |
| `--project PATH` | Explicit `.xcodeproj` or `.xcodeproj/project.pbxproj` path (needed only when multiple projects exist). |
| `--config FILE` | Optional `.toml` (Python 3.11+) or `.json` configuration file. |
| `--platform NAME` | Repeatable filter for `xcodebuild` selectors (`ios`, `macos`, `tvos`, `watchos`, `visionos`, `unknown`). |
| `--format {json,xcodebuild,spm}` | Output format (default: `json`). |
| `--cache-dir DIR` / `--no-cache` | Override cache directory or disable on-disk caching. |
| `--all REASON` | Force `decision=full` across all discovered bundles for `REASON`. |
| `--compile-errors LOG` | Scan `LOG` and any `*.raw.log` files it references for Swift compile errors and print `path<TAB>in-outgoing-diff\|not-in-outgoing-diff`. |

## Optional Configuration (TOML or JSON)

All fields are optional and work either at the top level or under `[tool.xcode-affected-tests]`:

```toml
[tool.xcode-affected-tests]
project = "MyApp.xcodeproj"
package_manifest = "Package.swift"
non_target_roots = ["Scripts/", "Tools/"]
max_selected_classes = 400
max_selected_ui_classes = 12
max_helper_depth = 2
min_ui_literal_chars = 4
max_ui_literal_production_files = 2
max_ui_literal_ui_files = 2
max_cache_entries = 16000
cache_dir = ".cache/xcode-affected-tests"
```

## License

MIT — see [LICENSE](LICENSE).
