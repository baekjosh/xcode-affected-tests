"""Declarative SwiftPM Package.swift target parser."""
from __future__ import annotations

from dataclasses import dataclass
import posixpath
import re

from .swift_lexer import scan_swift

_TARGET_CALL = re.compile(r"\.(target|testTarget|executableTarget|macro)\s*\(")
_STRING_LITERAL = re.compile(r'"((?:[^"\\]|\\.)*)"')
_ARG_LABEL = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*:\s*(.*)$", re.S)


@dataclass(frozen=True)
class PackageTarget:
    name: str
    kind: str
    path: str
    sources: list[str] | None
    exclude: list[str]
    package_root: str = ""

    @property
    def is_production(self) -> bool:
        return self.kind in ("target", "executableTarget", "macro")

    @property
    def is_test(self) -> bool:
        return self.kind == "testTarget"

    def contains(self, path: str) -> bool:
        base = "" if self.path in ("", ".") else self.path.rstrip("/") + "/"
        if not path.startswith(base):
            return False
        relative = path[len(base):]
        if any(
            relative == entry.rstrip("/") or relative.startswith(entry.rstrip("/") + "/")
            for entry in self.exclude
        ):
            return False
        if self.sources is None:
            return True
        return any(
            relative == entry.rstrip("/") or relative.startswith(entry.rstrip("/") + "/")
            for entry in self.sources
        )


def _find_matching_paren(text: str, start: int) -> int:
    depth = 1
    index = start
    length = len(text)
    in_string = False
    while index < length and depth:
        ch = text[index]
        if in_string:
            if ch == "\\":
                index += 2
                continue
            if ch == '"':
                in_string = False
            index += 1
            continue
        if ch == '"':
            in_string = True
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return index
        index += 1
    return length


def _split_top_level_args(block: str) -> dict[str, str]:
    args: dict[str, str] = {}
    parts: list[str] = []
    start = 0
    paren_depth = 0
    bracket_depth = 0
    in_string = False
    index = 0
    length = len(block)
    while index < length:
        ch = block[index]
        if in_string:
            if ch == "\\":
                index += 2
                continue
            if ch == '"':
                in_string = False
            index += 1
            continue
        if ch == '"':
            in_string = True
        elif ch == "(":
            paren_depth += 1
        elif ch == ")":
            paren_depth = max(paren_depth - 1, 0)
        elif ch == "[":
            bracket_depth += 1
        elif ch == "]":
            bracket_depth = max(bracket_depth - 1, 0)
        elif ch == "," and paren_depth == 0 and bracket_depth == 0:
            parts.append(block[start:index])
            start = index + 1
        index += 1
    parts.append(block[start:])

    for part in parts:
        match = _ARG_LABEL.match(part)
        if match:
            args[match.group(1)] = match.group(2).strip()
    return args


def _parse_string_arg(value: str | None) -> str | None:
    if value is None:
        return None
    match = _STRING_LITERAL.match(value.strip())
    return match.group(1) if match else None


def _parse_string_list_arg(value: str | None) -> list[str] | None:
    if value is None:
        return None
    stripped = value.strip()
    if not (stripped.startswith("[") and stripped.endswith("]")):
        return None
    return _STRING_LITERAL.findall(stripped[1:-1])


def parse_package(text: str, package_root: str = "") -> list[PackageTarget]:
    """Parse declarative .target/.testTarget/.executableTarget/.macro entries from Package.swift."""
    _, visible, _ = scan_swift(text)
    targets: list[PackageTarget] = []
    for opening in _TARGET_CALL.finditer(visible):
        close = _find_matching_paren(visible, opening.end())
        block = visible[opening.end():close]
        args = _split_top_level_args(block)
        name = _parse_string_arg(args.get("name"))
        if not name:
            continue
        kind = opening.group(1)
        raw_path = _parse_string_arg(args.get("path"))
        if raw_path is None:
            raw_path = ("Tests/" if kind == "testTarget" else "Sources/") + name
        if package_root:
            target_path = posixpath.normpath(posixpath.join(package_root, raw_path))
        else:
            target_path = posixpath.normpath(raw_path) if raw_path else ""
        sources = _parse_string_list_arg(args.get("sources"))
        exclude = _parse_string_list_arg(args.get("exclude")) or []
        targets.append(
            PackageTarget(
                name=name,
                kind=kind,
                path=target_path,
                sources=sources,
                exclude=exclude,
                package_root=package_root,
            )
        )
    return targets
