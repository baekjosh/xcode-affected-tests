"""Stateful Swift lexer, fact extractor, and comment-only diff shape analyzer."""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum, auto
import re

from .errors import CommentSpanMismatch

MAX_PATH_LITERAL_CHARS = 240
MAX_KEY_LITERAL_CHARS = 240
MAX_UNICODE_SCALAR = 0x10FFFF

LINE_START_PROBE = "\x00"
LINE_END_PROBE = "\x01"

SIMPLE_SWIFT_ESCAPES = {
    "n": "\n",
    "t": "\t",
    "r": "\r",
    "0": "\0",
    '"': '"',
    "'": "'",
    "\\": "\\",
}
_SWIFT_ESCAPE_PATTERNS: dict[int, re.Pattern[str]] = {}

CODE_EVENT = re.compile(r'/(?:/|\*)?|"(?:"")?|#+(?:"(?:"")?|/)')
INTERPOLATION_EVENT = re.compile(r'/(?:/|\*)?|"(?:"")?|#+(?:"(?:"")?|/)|[()]')
COMMENT_EVENT = re.compile(r"/\*|\*/")
STRING_EVENT_PATTERNS: dict[tuple[int, bool], re.Pattern[str]] = {}

IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
DECLARATION = re.compile(
    r"[{}]"
    r"|#(if|elseif|elif|else|endif)\b"
    r"|@(?:Testing\.)?(Suite|Test)\b"
    r"|\b(class|struct|enum|protocol|actor|extension|typealias|func|var|let|macro)\b"
)
DECLARED_NAME = re.compile(r"\s+(?:`([^`\n]+)`|([A-Za-z_][A-Za-z0-9_]*))")
EXTENDED_NAME = re.compile(r"\s+([A-Za-z_][A-Za-z0-9_.]*)")
CLASS_TAIL = re.compile(r"\s*(?:<[^{]*?>)?\s*:\s*([^{]*)")
GENERIC_ARGUMENTS = re.compile(r"<[^<>]*>")
PRIVATE_MODIFIER = re.compile(r"\b(?:private|fileprivate)\b(?!\s*\(set\))")
NOT_A_NAME = frozenset(
    {"func", "var", "let", "class", "struct", "enum", "protocol", "actor", "init", "subscript", "macro"}
)

_SWIFT_CODE_SPECIALS = re.compile(r'[/"#]')
_SWIFT_INTERP_SPECIALS = re.compile(r'[/"#()]')
_REGEX_PRECEDING_CHARS = frozenset("=(,:;[{?!&|~")
_REGEX_PRECEDING_WORDS = frozenset({"return", "case", "in", "where", "try", "await", "throw"})
_TRAILING_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*$")


def _escape_pattern(hashes: int) -> re.Pattern[str]:
    pattern = _SWIFT_ESCAPE_PATTERNS.get(hashes)
    if pattern is None:
        prefix = re.escape("\\" + "#" * hashes)
        pattern = re.compile(prefix + r"(?:u\{([0-9A-Fa-f]{1,8})\}|(.))", re.S)
        _SWIFT_ESCAPE_PATTERNS[hashes] = pattern
    return pattern


def swift_unescape(body: str, hashes: int = 0) -> str:
    """Unescape Swift string literal escapes (respecting raw-string # counts)."""
    def replace(match: re.Match[str]) -> str:
        whole, scalar, simple = match.group(0), match.group(1), match.group(2)
        if scalar is not None:
            value = int(scalar, 16)
            return chr(value) if value <= MAX_UNICODE_SCALAR else whole
        return SIMPLE_SWIFT_ESCAPES.get(simple or "", whole)

    return _escape_pattern(hashes).sub(replace, body)


def string_event_pattern(hashes: int, multiline: bool) -> re.Pattern[str]:
    key = (hashes, multiline)
    pattern = STRING_EVENT_PATTERNS.get(key)
    if pattern is None:
        closing = ('"""' if multiline else '"') + "#" * hashes
        pattern = re.compile(
            re.escape(closing) + "|" + re.escape("\\" + "#" * hashes) + ("" if multiline else r"|\n")
        )
        STRING_EVENT_PATTERNS[key] = pattern
    return pattern


def _blank(chunk: str) -> str:
    return "\n" * chunk.count("\n") or " "


def _can_start_bare_regex(preceding_code: str) -> bool:
    stripped = preceding_code.rstrip(" \t")
    if not stripped:
        return True
    last = stripped[-1]
    if last in _REGEX_PRECEDING_CHARS:
        return True
    match = _TRAILING_WORD.search(stripped)
    return bool(match and match.group(0) in _REGEX_PRECEDING_WORDS)


def _bare_regex_end(text: str, slash_index: int) -> int | None:
    """Return index right after closing `/` of a Swift 5.7+ bare `/.../` regex literal, or None."""
    length = len(text)
    if slash_index + 1 >= length:
        return None
    first = text[slash_index + 1]
    if first in " \t\r\n/*":
        return None
    j = slash_index + 1
    in_class = False
    while j < length:
        ch = text[j]
        if ch in "\r\n":
            return None
        if ch == "\\":
            j += 2
            continue
        if in_class:
            if ch == "]":
                in_class = False
        elif ch == "[":
            in_class = True
        elif ch == "/":
            return j + 1
        j += 1
    return None


def _extended_regex_end(text: str, start_after_open: int, hashes: int) -> int | None:
    """Return index right after closing `/###` of a Swift `#/.../#` extended regex literal, or None."""
    terminator = "/" + "#" * hashes
    end = text.find(terminator, start_after_open)
    if end < 0:
        return None
    return end + len(terminator)


def _scan_swift_raw(text: str) -> tuple[str, str, list[tuple[str, int]]]:
    code: list[str] = []
    visible: list[str] = []
    literals: list[tuple[str, int]] = []
    stack: list[list] = [["code", 0, False]]
    index, length = 0, len(text)
    while index < length:
        top = stack[-1]
        if top[0] == "code":
            interpolated = top[2]
            event = (INTERPOLATION_EVENT if interpolated else CODE_EVENT).search(text, index)
            end = event.start() if event else length
            chunk = text[index:end]
            code.append(_blank(chunk) if interpolated else chunk)
            visible.append(chunk)
            if not event:
                break
            token = event.group(0)
            token_start = event.start()
            index = event.end()
            if token == "//":
                newline = text.find("\n", index)
                index = length if newline < 0 else newline
            elif token == "/*":
                depth = 1
                while depth:
                    nested = COMMENT_EVENT.search(text, index)
                    if not nested:
                        index = length
                        break
                    depth += 1 if nested.group(0) == "/*" else -1
                    index = nested.end()
                code.append(" ")
                visible.append(" ")
            elif token == "/":
                line_start = text.rfind("\n", 0, token_start) + 1
                regex_end = (
                    _bare_regex_end(text, token_start)
                    if _can_start_bare_regex(text[line_start:token_start])
                    else None
                )
                if regex_end is not None:
                    raw = text[token_start:regex_end]
                    code.append(_blank(raw))
                    visible.append(raw)
                    index = regex_end
                else:
                    code.append(" " if interpolated else "/")
                    visible.append("/")
            elif token.endswith("/") and token.startswith("#"):
                hashes = len(token) - 1
                regex_end = _extended_regex_end(text, index, hashes)
                if regex_end is not None:
                    raw = text[token_start:regex_end]
                    code.append(_blank(raw))
                    visible.append(raw)
                    index = regex_end
                else:
                    code.append(" " if interpolated else token)
                    visible.append(token)
            elif token == "(":
                top[1] += 1
                code.append(" " if interpolated else token)
                visible.append(token)
            elif token == ")":
                visible.append(token)
                if interpolated and top[1] == 0:
                    stack.pop()
                    continue
                top[1] -= 1
                code.append(" " if interpolated else token)
            else:
                hashes = len(token) - len(token.lstrip("#"))
                stack.append(["string", hashes, token.endswith('"""'), []])
                code.append(" " if interpolated else token)
                visible.append(token)
            continue

        hashes, multiline, body = top[1], top[2], top[3]
        event = string_event_pattern(hashes, multiline).search(text, index)
        end = event.start() if event else length
        chunk = text[index:end]
        body.append(chunk)
        visible.append(chunk)
        code.append(_blank(chunk))
        if not event:
            break
        token = event.group(0)
        index = event.end()
        if token == "\n":
            literals.append(("".join(body), hashes))
            stack.pop()
            code.append("\n")
            visible.append("\n")
        elif token.startswith("\\"):
            if text.startswith("(", index):
                stack.append(["code", 0, True])
                code.append(" ")
                visible.append(" ")
                index += 1
            else:
                escaped = text[event.start():index + 1]
                body.append(escaped)
                visible.append(escaped)
                code.append(" ")
                index += 1
        else:
            literals.append(("".join(body), hashes))
            stack.pop()
            code.append(token)
            visible.append(token)

    for top in reversed(stack):
        if top[0] == "string":
            literals.append(("".join(top[3]), top[1]))
    return "".join(code), "".join(visible), literals


def scan_swift(text: str) -> tuple[str, str, list[str]]:
    """Return (code with comments removed and string/regex bodies blanked,
    text with comments removed, raw string literal bodies)."""
    code, visible, raw_literals = _scan_swift_raw(text)
    return code, visible, [body for body, _ in raw_literals]


def superclass_names(tail: str) -> list[str]:
    tail = re.split(r"\bwhere\b", tail, maxsplit=1)[0]
    previous = None
    while previous != tail:
        previous, tail = tail, GENERIC_ARGUMENTS.sub("", tail)
    names: list[str] = []
    for part in tail.split(","):
        identifiers = IDENTIFIER.findall(part.replace("@unchecked", ""))
        if identifiers:
            names.append(identifiers[-1])
    return names


def extract_facts(text: str, test_role: bool) -> dict:
    """Extract declared names, classes, Swift Testing suites, extensions, literals, and test tokens."""
    code, visible, raw_literals = _scan_swift_raw(text)
    names: set[str] = set()
    classes: dict[str, list[str]] = {}
    suites: set[str] = set()
    extensions: list[list] = []
    depth = 0
    pending_extension: list | None = None
    current_extension: list | None = None
    pending_top_type: str | None = None
    current_top_type: str | None = None
    pending_suite_attr = False
    pending_test_attr = False
    cond_stack: list[tuple[int, list | None, str | None, list[int]]] = []

    for match in DECLARATION.finditer(code):
        token = match.group(0)
        if token == "{":
            depth += 1
            if depth == 1:
                if pending_extension is not None:
                    current_extension, pending_extension = pending_extension, None
                if pending_top_type is not None:
                    current_top_type, pending_top_type = pending_top_type, None
            continue
        if token == "}":
            depth = max(depth - 1, 0)
            if depth == 0:
                current_extension = None
                current_top_type = None
            continue

        directive = match.group(1)
        if directive is not None:
            line_start = code.rfind("\n", 0, match.start()) + 1
            if code[line_start:match.start()].strip():
                continue
            if directive == "if":
                cond_stack.append((depth, current_extension, current_top_type, []))
            elif directive in ("elseif", "elif", "else"):
                if cond_stack:
                    entry_depth, entry_ext, entry_top, exits = cond_stack[-1]
                    exits.append(depth)
                    depth = entry_depth
                    current_extension = entry_ext
                    current_top_type = entry_top
                    pending_extension = None
                    pending_top_type = None
            elif directive == "endif":
                if cond_stack:
                    _, _, _, exits = cond_stack.pop()
                    exits.append(depth)
                    depth = min(exits)
                    if depth == 0:
                        current_extension = None
                        current_top_type = None
            continue

        attr = match.group(2)
        if attr is not None:
            if attr == "Suite":
                if depth == 0:
                    pending_suite_attr = True
                elif current_top_type is not None:
                    suites.add(current_top_type)
            elif attr == "Test":
                if depth == 0:
                    pending_test_attr = True
                elif current_top_type is not None:
                    suites.add(current_top_type)
            continue

        if depth > 1 or (depth == 1 and current_extension is None):
            continue

        line_start = code.rfind("\n", 0, match.start()) + 1
        private = bool(PRIVATE_MODIFIER.search(code, line_start, match.start()))
        keyword = match.group(3)

        if keyword == "extension":
            extended = EXTENDED_NAME.match(code, match.end())
            if depth == 0 and extended:
                base_name = extended.group(1).split(".")[0]
                pending_extension = [base_name, []]
                pending_top_type = base_name
                extensions.append(pending_extension)
                pending_suite_attr = False
                pending_test_attr = False
            continue

        declared = DECLARED_NAME.match(code, match.end())
        if not declared:
            continue
        raw_name = declared.group(1)
        plain_name = declared.group(2)
        if plain_name is not None and plain_name in NOT_A_NAME:
            continue
        name = raw_name if raw_name is not None else plain_name
        if not name:
            continue

        if depth == 0:
            if keyword == "class":
                tail = CLASS_TAIL.match(code, declared.end())
                supers = superclass_names(tail.group(1)) if tail else []
                existing = classes.setdefault(name, [])
                for parent in supers:
                    if parent not in existing:
                        existing.append(parent)
            if keyword in ("class", "struct", "actor", "enum"):
                pending_top_type = name
                if pending_suite_attr:
                    suites.add(name)
            elif keyword == "func":
                pending_top_type = None
                if pending_test_attr:
                    suites.add(name)
            else:
                pending_top_type = None
            pending_suite_attr = False
            pending_test_attr = False
            if not private:
                names.add(name)
        elif depth == 1 and current_extension is not None and not private:
            current_extension[1].append(name)

    facts: dict = {
        "n": sorted(names),
        "c": sorted([name, supers] for name, supers in classes.items()),
        "u": sorted(suites),
        "x": [[base, sorted(set(members))] for base, members in extensions],
        "s": sorted(
            {
                swift_unescape(literal, hashes)
                for literal, hashes in raw_literals
                if len(literal) <= MAX_KEY_LITERAL_CHARS
            }
        ),
    }
    if test_role:
        facts["t"] = sorted(set(IDENTIFIER.findall(visible)))
        facts["l"] = sorted(
            {
                literal.strip("./")
                for literal, _ in raw_literals
                if "/" in literal
                and len(literal) <= MAX_PATH_LITERAL_CHARS
                and not any(space in literal for space in " \n\t\\")
                and "://" not in literal
                and literal.strip("./")
            }
        )
    return facts


class _Mode(Enum):
    CODE = auto()
    STRING = auto()
    BLOCK = auto()
    EXTENDED_REGEX = auto()


@dataclass
class _Frame:
    mode: _Mode
    opener: str = ""
    closer: str = ""
    depth: int = 0
    hashes: int = 0
    interpolation: str = ""
    multiline: bool = False


@dataclass
class _SwiftLexed:
    spans: dict[int, list[tuple[int, int]]] = field(default_factory=dict)
    code: dict[int, str] = field(default_factory=dict)
    block_only_lines: set[int] = field(default_factory=set)


def _lex_swift_lines(numbered: list[tuple[int, str]]) -> _SwiftLexed:
    """Line-aware Swift lexer recording exact comment column spans and non-string code output."""
    lexed = _SwiftLexed()
    stack: list[_Frame] = [_Frame(_Mode.CODE)]
    for line_number, text in numbered:
        code: list[str] = []
        line_spans: list[tuple[int, int]] = []
        started_in_block = stack[-1].mode is _Mode.BLOCK
        fragment_start = 0
        i = 0
        n = len(text)
        while i < n:
            top = stack[-1]
            if top.mode is _Mode.BLOCK:
                close = text.find("*/", i)
                nested = text.find("/*", i)
                if close < 0 and nested < 0:
                    break
                if nested >= 0 and (close < 0 or nested < close):
                    top.depth += 1
                    i = nested + 2
                    continue
                top.depth -= 1
                i = close + 2
                if top.depth == 0:
                    line_spans.append((fragment_start, i))
                    stack.pop()
                continue

            if top.mode is _Mode.EXTENDED_REGEX:
                terminator = "/" + "#" * top.hashes
                end = text.find(terminator, i)
                if end < 0:
                    break
                code.append(terminator)
                i = end + len(terminator)
                stack.pop()
                continue

            if top.mode is _Mode.STRING:
                stops = [
                    pos
                    for pos in (
                        text.find(top.closer[0], i),
                        text.find("\\", i),
                    )
                    if pos >= 0
                ]
                if not stops:
                    break
                i = min(stops)
                if top.interpolation and text.startswith(top.interpolation, i):
                    stack.append(_Frame(_Mode.CODE, opener="(", closer=")"))
                    code.append("(")
                    i += len(top.interpolation)
                    continue
                escape_prefix = "\\" + "#" * top.hashes
                if text.startswith(escape_prefix, i):
                    i += len(escape_prefix) + 1
                    continue
                terminator = top.closer + "#" * top.hashes
                if text.startswith(terminator, i):
                    code.append(top.closer)
                    i += len(terminator)
                    stack.pop()
                    continue
                i += 1
                continue

            specials = _SWIFT_INTERP_SPECIALS if top.closer else _SWIFT_CODE_SPECIALS
            special = specials.search(text, i)
            if special is None:
                code.append(text[i:])
                break
            code.append(text[i:special.start()])
            i = special.start()
            ch = text[i]

            if top.closer:
                if ch == top.opener:
                    top.depth += 1
                    code.append(ch)
                    i += 1
                    continue
                if ch == top.closer:
                    if top.depth == 0:
                        stack.pop()
                        code.append(ch)
                        i += 1
                        continue
                    top.depth -= 1
                    code.append(ch)
                    i += 1
                    continue

            if text.startswith("//", i):
                line_spans.append((i, n))
                break
            if text.startswith("/*", i):
                stack.append(_Frame(_Mode.BLOCK, depth=1))
                fragment_start = i
                i += 2
                continue
            if ch == "/":
                preceding = text[:i].lstrip(LINE_START_PROBE)
                regex_end = _bare_regex_end(text, i) if _can_start_bare_regex(preceding) else None
                if regex_end is not None:
                    code.append(text[i:regex_end])
                    i = regex_end
                    continue

            hashes = 0
            while text.startswith("#", i + hashes):
                hashes += 1
            if hashes > 0 and text.startswith("/", i + hashes):
                stack.append(_Frame(_Mode.EXTENDED_REGEX, hashes=hashes))
                code.append("#" * hashes + "/")
                i += hashes + 1
                continue
            if text.startswith('"', i + hashes):
                triple = text.startswith('"""', i + hashes)
                closer = '"""' if triple else '"'
                interp = "\\" + "#" * hashes + "("
                stack.append(
                    _Frame(
                        _Mode.STRING,
                        closer=closer,
                        hashes=hashes,
                        interpolation=interp,
                        multiline=triple,
                    )
                )
                code.append(closer)
                i += hashes + len(closer)
                continue

            code.append(ch)
            i += 1

        top = stack[-1]
        if top.mode is _Mode.BLOCK:
            if fragment_start < n:
                line_spans.append((fragment_start, n))
            elif started_in_block and not line_spans:
                lexed.block_only_lines.add(line_number)
        elif top.mode is _Mode.STRING and not top.multiline:
            stack.pop()
        if line_spans:
            lexed.spans[line_number] = line_spans
        lexed.code[line_number] = "".join(code)
    return lexed


def swift_code_shape(text: str) -> list[str]:
    """Lines of Swift source with comments and stranded whitespace removed, indentation and
    trailing whitespace stripped, and blank lines dropped — strictly outside string literals.

    A dual-pass probe wraps every line in LINE_START_PROBE / LINE_END_PROBE so multiline
    string literal indentation and blank lines are preserved verbatim."""
    lines = text.split("\n")
    numbered = list(enumerate(lines, 1))
    lexed = _lex_swift_lines(numbered)
    probe = _lex_swift_lines(
        [(number, LINE_START_PROBE + line + LINE_END_PROBE) for number, line in numbered]
    )
    shape: list[str] = []
    for number, line in numbered:
        if number in lexed.block_only_lines:
            continue
        spans = lexed.spans.get(number)
        probed = probe.code.get(number, "")
        starts_in_code = probed.startswith(LINE_START_PROBE)
        ends_in_code = probed.endswith(LINE_END_PROBE)
        if spans:
            pieces: list[str] = []
            cursor = 0
            for start, end in sorted(spans):
                if start < cursor or end > len(line):
                    raise CommentSpanMismatch(f"line {number}: invalid span {(start, end)}")
                pieces.append(line[cursor:start])
                cursor = end
            pieces.append(line[cursor:])
            kept = [pieces[0].rstrip(), *(piece.strip() for piece in pieces[1:-1]), pieces[-1].lstrip()]
            line = " ".join(piece for piece in kept if piece)
        if starts_in_code:
            line = line.lstrip()
        if ends_in_code:
            line = line.rstrip()
        if line or not (starts_in_code or spans):
            shape.append(line)
    return shape


def is_comment_only_change(old: str, new: str) -> bool:
    """Return True iff `old` and `new` differ only in comments or non-literal whitespace."""
    if old == new:
        return True
    try:
        return swift_code_shape(old) == swift_code_shape(new)
    except CommentSpanMismatch:
        return False
