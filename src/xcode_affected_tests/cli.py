"""Command-line interface for xcode-affected-tests."""
from __future__ import annotations

import argparse
from dataclasses import replace
import json
from pathlib import Path
import posixpath
import subprocess
import sys
from typing import Iterable

from . import __version__
from .config import SelectorConfig, load_config
from .errors import SelectorError
from .git_tree import changed_paths_from_git_diff, resolve_commit
from .selector import UNKNOWN_UI_REACH, Index, Selection, compile_error_files, report, select


def _normalize_changed_path(raw: str) -> str | None:
    stripped = raw.strip()
    if not stripped:
        return None
    normalized = posixpath.normpath(stripped)
    if normalized in ("", "."):
        return None
    return normalized


def read_changed(path: Path) -> list[str]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as error:
        raise SelectorError(f"cannot read --changed-paths {path}: {error}") from error
    normalized = [
        item for line in text.splitlines() if (item := _normalize_changed_path(line)) is not None
    ]
    return list(dict.fromkeys(normalized))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="xcode-affected-tests",
        description=(
            "Select the XCTest, Swift Testing (@Suite/@Test), XCUITest, and SwiftPM test classes "
            "reachable from changed repository paths."
        ),
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")

    source_group = parser.add_mutually_exclusive_group()
    source_group.add_argument(
        "--changed-paths",
        type=Path,
        metavar="FILE",
        help="file containing one repository-relative changed path per line",
    )
    source_group.add_argument(
        "--git-diff",
        metavar="SPEC",
        help="git base revision or range (BASE, BASE..HEAD, BASE...HEAD) to compute changed paths automatically",
    )

    parser.add_argument(
        "--root",
        type=Path,
        default=Path.cwd(),
        metavar="DIR",
        help="repository root directory (default: current working directory)",
    )
    parser.add_argument(
        "--rev",
        metavar="REV",
        help="read the repository tree at this commit instead of the working tree",
    )
    parser.add_argument(
        "--base",
        action="append",
        default=[],
        metavar="REV",
        help="base commit for comment-only elision and localization key diffing (repeatable)",
    )
    parser.add_argument(
        "--no-base",
        action="store_true",
        help="disable automatic --base inference when using --git-diff",
    )
    parser.add_argument(
        "--project",
        metavar="PATH",
        help="path to .xcodeproj or .xcodeproj/project.pbxproj relative to --root",
    )
    parser.add_argument(
        "--config",
        type=Path,
        metavar="FILE",
        help="optional TOML (Python 3.11+) or JSON configuration file",
    )
    parser.add_argument(
        "--cache-dir",
        type=Path,
        metavar="DIR",
        help="override the git-blob-SHA fact cache directory",
    )
    parser.add_argument(
        "--no-cache",
        action="store_true",
        help="disable reading and writing the blob-SHA fact cache",
    )
    parser.add_argument(
        "--platform",
        action="append",
        default=[],
        metavar="NAME",
        help="filter targets and decision by platform (ios, macos, tvos, watchos, visionos, spm, unknown)",
    )
    parser.add_argument(
        "--package-path",
        metavar="DIR",
        help="select filters for a specific local SwiftPM package directory when using --format spm",
    )
    parser.add_argument(
        "--all",
        metavar="REASON",
        help="force a full test decision across all discovered bundles for this reason",
    )
    parser.add_argument(
        "--format",
        choices=("json", "xcodebuild", "spm"),
        default="json",
        help="output format (default: json)",
    )
    parser.add_argument(
        "--compile-errors",
        type=Path,
        metavar="LOG",
        help="scan LOG and referenced *.raw.log files for Swift compile errors and print outgoing-diff attribution",
    )
    return parser


def _format_summary(output: dict) -> str:
    unmapped = ", ".join(
        f"{item['path']}{' key ' + repr(item['key']) if 'key' in item else ''} ({item['reason']})"
        for item in output["unmapped"]
    )
    local_spm_count = sum(len(items) for items in output["local_spm_filters"].values())
    summary = (
        f"xcode-affected-tests: decision={output['decision']} "
        f"classes={output['selected_class_count']} "
        f"ui-classes={output['selected_ui_class_count']} "
        f"xcodebuild={len(output['xcodebuild_selectors'])} "
        f"spm={len(output['spm_filters'])}"
    )
    if local_spm_count:
        summary += f" local-spm={local_spm_count}"
    if output["whole_ui_bundle"]:
        summary += f" whole-ui-bundle: {output['whole_ui_bundle']}"
    if unmapped:
        summary += f" unmapped: {unmapped}"
    return summary


def main(argv: Iterable[str] | None = None) -> int:
    parser = build_parser()
    arguments = parser.parse_args(list(argv) if argv is not None else None)

    if arguments.changed_paths is None and arguments.git_diff is None and arguments.all is None:
        parser.error("one of --changed-paths, --git-diff, or --all is required")

    root = arguments.root.resolve()
    try:
        config = load_config(arguments.config) if arguments.config is not None else SelectorConfig()
        if arguments.project is not None:
            config = replace(config, project=arguments.project)
        if arguments.cache_dir is not None:
            config = replace(config, cache_dir=str(arguments.cache_dir.expanduser().resolve()))

        bases = list(arguments.base)
        effective_rev = arguments.rev
        if arguments.changed_paths is not None:
            changed = read_changed(arguments.changed_paths)
        elif arguments.git_diff is not None:
            changed, inferred_base, explicit_target = changed_paths_from_git_diff(
                root, arguments.git_diff, arguments.rev
            )
            if explicit_target is not None:
                if arguments.rev is not None:
                    rev_sha = resolve_commit(root, arguments.rev, "--rev")
                    if rev_sha != explicit_target:
                        raise SelectorError(
                            f"conflicting --rev {arguments.rev!r} and --git-diff target in {arguments.git_diff!r}"
                        )
                else:
                    effective_rev = explicit_target
            if not arguments.no_base and not bases:
                bases = [inferred_base]
        else:
            changed = []

        if arguments.compile_errors is not None:
            for path, outgoing in compile_error_files(arguments.compile_errors, root, set(changed)):
                print(f"{path}\t{'in-outgoing-diff' if outgoing else 'not-in-outgoing-diff'}")
            return 0

        index = Index(
            root=root,
            revision=effective_rev,
            bases=bases,
            config=config,
            use_cache=not arguments.no_cache,
            load_facts=arguments.all is None,
        )
        if arguments.all is not None:
            selection = Selection(
                decision="full",
                unmapped=[{"path": "*", "reason": arguments.all}],
                whole_ui_bundle=UNKNOWN_UI_REACH if index.all_ui_bundles() else None,
            )
        else:
            selection = select(index, changed)

        output = report(index, selection, changed, platforms=arguments.platform or None)
    except (SelectorError, subprocess.TimeoutExpired) as error:
        print(f"xcode-affected-tests: {error}", file=sys.stderr)
        return 70

    if arguments.format == "xcodebuild":
        print(_format_summary(output), file=sys.stderr)
        for selector in output["xcodebuild_selectors"]:
            print(f"-only-testing:{selector}")
    elif arguments.format == "spm":
        print(_format_summary(output), file=sys.stderr)
        if arguments.package_path is not None:
            pkg_key = posixpath.normpath(arguments.package_path.strip())
            selected_filters = output["local_spm_filters"].get(pkg_key, [])
        else:
            selected_filters = output["spm_filters"]
        for spm_filter in selected_filters:
            print(f"--filter={spm_filter}")
    else:
        print(json.dumps(output, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
