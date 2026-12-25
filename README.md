# xcode-affected-tests

Zero-dependency, zero-build class-level selective test runner for Xcode 16 (`PBXFileSystemSynchronizedRootGroup`), SwiftPM, XCTest, Swift Testing (`@Suite`), and XCUITest.

Given a git diff or changed-file list, `xcode-affected-tests` maps edited Swift files, localization tables, and UI fixtures directly to `-only-testing:Bundle/Class` and `swift test --filter=Target.Class` selectors in milliseconds — without compiling your project or maintaining target lists by hand.

## Why Class-Level Instead of Target-Level?

Target-level selective runners (such as `XcodeSelectiveTesting`, Tuist selective testing, or manual Xcode Test Plans) decide at the **target** boundary. If your app has a few large targets and one or two main test bundles containing hundreds of test classes, editing a single model still runs every test in the bundle unless you split the codebase into dozens of micro-frameworks or pay for a compiler index build first.

`xcode-affected-tests` operates directly on source files and git blob SHAs before any build starts, narrowing a change from 400+ test classes down to the specific classes, `@Suite` types, and XCUITest suites that can actually reach it — and failing closed to a full run whenever build configuration, resources, or fan-out make narrowing unsafe.

```text
git diff / --changed-paths
          │
          ▼
project.pbxproj (Xcode 16 sync groups + explicit phases) + Package.swift (root & local)
          │
          ▼
Git-blob-SHA LRU cache + Stateful Swift lexer (XCTest, @Suite/@Test, extensions, literals)
          │
          ├──► Gated unit / SwiftPM mention graph (+ bounded test-helper & BaseTestCase BFS)
          ├──► Isolated XCUITest graph (distinctive UI literals + fixture stems + .strings)
          └──► Fail-closed boundary checks (build files, bundled resources, fan-out ceilings)
          │
          ▼
--format xcodebuild (-only-testing:...) | --format spm (--filter=...) | --format json
```

## Proof Boundaries (Read First)

- **Lexical symbol/mention graph, not a compiler dependency graph:** Production changes seed their declared file-scope symbols (and extended types) into a 1-hop mention graph over test bundles, followed by up to `max_helper_depth` (default `2`) hops through test helper files and shared `XCTestCase` base classes. It does **not** trace multi-hop transitive production edges `A -> B -> BTests` where `BTests` never mentions `A`. Use it as a fast local, pre-push, or PR feedback selector paired with full test runs on `main`.
- **Declarative `Package.swift` parsing:** `.target`, `.testTarget`, `.executableTarget`, `.macro`, and `.package(path:)` entries are parsed lexically. Dynamic Swift control flow or helper functions that generate targets at runtime are not evaluated.
- **macOS `plutil` for Xcode & `.strings`:** Parsing OpenStep/XML/binary `project.pbxproj` files and `.strings`/`.stringsdict` tables invokes macOS `plutil`. Pure SwiftPM repositories without `.strings` tables run on Linux as well as macOS.
- **`.xcstrings` String Catalogs:** Not key-diffed yet; treated as bundled non-Swift resources and fail closed to `full`.
- **`.xcworkspace` & scheme membership:** Workspace files are not parsed; pass `--project` when a repository contains multiple `.xcodeproj` files. Selectors cover all affected `PBXNativeTarget` test bundles matching `--platform` — ensure your chosen Xcode scheme includes those bundles.

## Quick Start

Requires Python 3.10+ and `git` (zero third-party runtime dependencies).

```bash
# Run directly with uvx (no install required)
uvx --from git+https://github.com/baekjosh/xcode-affected-tests \
  xcode-affected-tests --git-diff origin/main... --format xcodebuild

# Or run directly from a local checkout
PYTHONPATH=src python3 -m xcode_affected_tests --git-diff origin/main... --format xcodebuild
```

### Run Affected `xcodebuild` Tests (Safe for macOS `/bin/bash` 3.2 & Spaces)

Checks `xcode-affected-tests` exit status first (so fail-closed exit `70` aborts rather than going false-green) and reads one selector per line:

```bash
#!/bin/bash
set -euo pipefail

raw_selectors="$(
  xcode-affected-tests --git-diff origin/main... --platform ios --format xcodebuild
)"

selectors=()
while IFS= read -r line; do
  [ -n "$line" ] && selectors+=("$line")
done <<< "$raw_selectors"

if [ "${#selectors[@]}" -gt 0 ]; then
  xcodebuild test \
    -scheme MyApp \
    -destination 'platform=iOS Simulator,name=iPhone 16' \
    "${selectors[@]}"
fi
```

Sample `--format xcodebuild` stdout (diagnostic summary prints to stderr):

```text
-only-testing:MyAppTests/ClockTests
-only-testing:MyAppTests/ParserSuiteTests
-only-testing:MyAppUITests/FlowUITests
```

### Run Affected SwiftPM Tests

```bash
#!/bin/bash
set -euo pipefail

raw_filters="$(
  xcode-affected-tests --git-diff origin/main... --format spm
)"

filters=()
while IFS= read -r line; do
  [ -n "$line" ] && filters+=("$line")
done <<< "$raw_filters"

if [ "${#filters[@]}" -gt 0 ]; then
  swift test "${filters[@]}"
fi
```

Sample `--format spm` stdout:

```text
--filter=CoreLibTests.ClockTests
--filter=CoreLibTests.ParserSuiteTests
```

For repositories with local SwiftPM packages that define their own `.testTarget`s, pass `--package-path Packages/LocalKit --format spm` or iterate `local_spm_filters` from `--format json`.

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
  "local_spm_filters": {},
  "unmapped": [],
  "unreached": [],
  "retired_classes": [],
  "reached_files": {
    "MyAppTests/Kernel/ClockTests.swift": "MyApp/Kernel/Clock.swift",
    "MyAppUITests/FlowUITests.swift": "MyApp/Views/FlowView.swift"
  }
}
```

`bundle_platforms` maps each bundle to its detected platform label (`ios`, `macos`, `tvos`, `watchos`, `visionos`, `spm`, `unknown`, or sorted comma-joined multiplatform labels such as `ios,macos`). When `--platform` is supplied, `decision`, `bundles`, counts, `xcodebuild_selectors`, `spm_filters`, `local_spm_filters`, and `reached_files` are all filtered consistently to matching bundles.

### GitHub Actions Snippet

Runs `xcode-affected-tests` once with full git history (`fetch-depth: 0`), preserves spaces in bundle names, and skips `xcodebuild` cleanly when `decision == "none"`:

```yaml
- uses: actions/checkout@v4
  with:
    fetch-depth: 0

- name: Select and run affected iOS tests
  run: |
    set -euo pipefail
    uvx --from git+https://github.com/baekjosh/xcode-affected-tests \
      xcode-affected-tests \
      --git-diff "origin/${{ github.base_ref }}...HEAD" \
      --platform ios \
      --format json > affected.json

    python3 - <<'PY'
    import json, subprocess, sys

    data = json.load(open("affected.json", encoding="utf-8"))
    selectors = data["xcodebuild_selectors"]
    if data["decision"] == "none" or not selectors:
        print("No affected iOS tests.")
        sys.exit(0)

    cmd = [
        "xcodebuild", "test",
        "-scheme", "MyApp",
        "-destination", "platform=iOS Simulator,name=iPhone 16",
        *[f"-only-testing:{sel}" for sel in selectors],
    ]
    sys.exit(subprocess.call(cmd))
    PY
```

## How It Works

1. **Zero-config Xcode 16 & SwiftPM auto-discovery:**
   - Finds `.xcodeproj/project.pbxproj` automatically (works at repository root or inside a monorepo subdirectory via `--root subdir`), or runs standalone on a pure SwiftPM repository with only `Package.swift`.
   - Resolves `PBXNativeTarget` unit-test (`bundle.unit-test`) and UI-test (`bundle.ui-testing`) targets, multiplatform build settings (`SUPPORTED_PLATFORMS` / `SDKROOT` with strict target-over-project precedence and `$(inherited)` stripping), explicit `PBXSourcesBuildPhase` / `PBXResourcesBuildPhase` / `PBXVariantGroup` entries, Xcode 16 `PBXFileSystemSynchronizedRootGroup` + XOR exception sets, `XCLocalSwiftPackageReference`, and recursive local `.package(path:)` packages.
2. **XCTest and Swift Testing support:**
   - Resolves transitive `XCTestCase` inheritance (up to depth 32), `extension FooTests` split across files, and base-class propagation (`SharedModel -> BaseTestCase -> ChildTests`).
   - Resolves Swift Testing `@Suite` (`struct`, `class`, `actor`, `enum`), implicit suites containing `@Test` methods (ignoring non-test helper structs in the same file), extensions adding `@Test` methods, top-level free `@Test` functions, and backtick raw identifiers (`` `returns 42` ``).
   - Handles `#if`/`#elseif`/`#else`/`#endif` conditional headers, `macro` declarations, raw strings, multiline strings, and Swift 5.7+ regex literals without losing brace depth.
3. **Git-blob-SHA LRU cache:**
   - Caches extracted per-file facts keyed by `(role, git-blob-sha)` using atomic `mkstemp` + `os.replace` writes in `~/Library/Caches/xcode-affected-tests/<repo-hash>/facts.json` (bounded to `16000` entries; skips disk writes when clean; degrades gracefully with a warning on read-only environments).
4. **Smart production `extension` seeding:**
   - An `extension` of a project-declared type seeds the extended type name.
   - An `extension` of an external type (`Date`, `View`, `String`) seeds only its declared member names so extending `Date` does not select every test mentioning `Date`.
5. **Unit-vs-UI isolation, shared files, & distinctive UI literals:**
   - Symbol names never cross between unit tests and XCUITest bundles unless a file is explicitly compiled into both targets (e.g., shared accessibility IDs, which seed both domains).
   - Production Swift edits reach XCUITest classes through distinctive string literals (accessibility identifiers, launch arguments, labels) that are at least `min_ui_literal_chars` (default `4`) characters with a letter and appear in at most `max_ui_literal_production_files` (default `2`) production files and `max_ui_literal_ui_files` (default `2`) UI files.
   - Changed UI fixtures/baselines reach UI tests naming their filename or stem, or the whole UI bundle if unnamed.
6. **Diff-aware `.strings` / `.stringsdict` key diffing:**
   - With `--base` (enabled automatically by `--git-diff`), localization tables are converted via `plutil` and diffed key-by-key.
   - Added, removed, or changed keys seed every gated Swift file containing that exact unescaped string literal, reach UI tests referencing the key or its old/new string value, and reach tests referencing the table stem or `.lproj`.
   - Unreferenced keys or unparseable tables fail closed to `full`.
7. **Comment-only edit elision:**
   - With `--base` (or `--git-diff`), an inlined dual-pass Swift comment-span lexer strips `//`, `///`, and nested `/* /* */ */` comments plus non-literal whitespace while preserving indentation and blank lines inside multiline `"""..."""` string literals. Comment-only edits seed nothing (while retaining explicit `#filePath` / path-literal reach).
8. **Deleted-file recovery & fail-closed boundaries:**
   - Deleted test or production files are recovered from `HEAD` or the deleting commit's parent; deleted test classes are listed under `retired_classes` (or followed to their new file if moved).
   - `.pbxproj`, `.xcconfig`, `.xcscheme`, `.xctestplan`, `.entitlements`, `Info.plist`, `Package.swift`, `Package.resolved`, non-UI bundled resources, and fan-out ceilings (`max_selected_classes=400`, `max_selected_ui_classes=12`) fail closed to `full` (or whole UI bundle).

## CLI Options

| Flag | Description |
| --- | --- |
| `--git-diff SPEC` | Compute changed paths from `BASE`, `BASE..TARGET`, or `BASE...TARGET` (+ working tree/untracked when target omitted); automatically sets `--base` (unless `--no-base`) and binds `--rev` to `TARGET` when specified. |
| `--changed-paths FILE` | Read repository-relative changed paths (one per line, normalized) instead of running `git diff`. |
| `--root DIR` | Repository or monorepo subdirectory root (default: current working directory). |
| `--rev REV` | Inspect the repository tree at commit `REV` instead of the working tree. |
| `--base REV` | Repeatable base commit for comment-only elision and `.strings`/`.stringsdict` key diffing. |
| `--no-base` | Disable automatic `--base` inference with `--git-diff`. |
| `--project PATH` | Explicit `.xcodeproj` or `.xcodeproj/project.pbxproj` path (needed only when multiple projects exist). |
| `--config FILE` | Optional `.toml` (Python 3.11+) or `.json` configuration file. |
| `--platform NAME` | Repeatable platform filter (`ios`, `macos`, `tvos`, `watchos`, `visionos`, `spm`, `unknown`) filtering `decision`, `bundles`, counts, and selectors consistently. |
| `--package-path DIR` | Select filters for a specific local SwiftPM package directory when using `--format spm`. |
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
