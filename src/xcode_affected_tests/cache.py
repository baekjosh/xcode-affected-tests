"""Atomic git-blob-SHA LRU cache for per-file Swift lexical facts."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile

from .config import DEFAULT_MAX_CACHE_ENTRIES
from .git_tree import Tree
from .swift_lexer import extract_facts

FACTS_VERSION = 1


def default_cache_dir(root: Path) -> Path:
    repo_hash = hashlib.sha256(str(root.resolve()).encode("utf-8")).hexdigest()[:16]
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / "xcode-affected-tests" / repo_hash
    xdg = os.environ.get("XDG_CACHE_HOME")
    base = Path(xdg) if xdg else (Path.home() / ".cache")
    return base / "xcode-affected-tests" / repo_hash


class FactsCache:
    """Bounded LRU fact cache keyed by git blob SHA + role (`prod:<sha>` / `test:<sha>`)."""

    def __init__(
        self,
        root: Path,
        cache_dir: Path | None = None,
        enabled: bool = True,
        max_entries: int = DEFAULT_MAX_CACHE_ENTRIES,
    ):
        self.enabled = enabled
        self.max_entries = max_entries
        resolved_dir = cache_dir if cache_dir is not None else default_cache_dir(root)
        self.path = resolved_dir / "facts.json"
        self.entries: dict[str, dict] = {}
        self.used: list[str] = []
        self._dirty = False
        if not self.enabled:
            return
        try:
            stored = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(stored, dict) and stored.get("version") == FACTS_VERSION:
                raw_entries = stored.get("entries")
                if isinstance(raw_entries, dict):
                    self.entries = raw_entries
                    if len(self.entries) > self.max_entries:
                        self._dirty = True
        except (OSError, ValueError, KeyError):
            self.entries = {}

    def facts_for(self, tree: Tree, items: list[tuple[str, str, bool]]) -> dict[str, dict]:
        result: dict[str, dict] = {}
        missing: list[tuple[str, str, bool]] = []
        for path, blob, test_role in items:
            key = f"{'test' if test_role else 'prod'}:{blob}"
            self.used.append(key)
            if key in self.entries:
                result[path] = self.entries[key]
            else:
                missing.append((path, blob, test_role))
        if missing:
            self._dirty = True
        texts = tree.read_blobs([(path, blob) for path, blob, _ in missing])
        for path, blob, test_role in missing:
            facts = extract_facts(texts[path], test_role)
            self.entries[f"{'test' if test_role else 'prod'}:{blob}"] = facts
            result[path] = facts
        return result

    def save(self) -> None:
        if not self.enabled or not self._dirty:
            return
        keep = list(dict.fromkeys(self.used))
        kept = set(keep)
        keep += [key for key in self.entries if key not in kept]
        bounded = {key: self.entries[key] for key in keep[:self.max_entries]}
        temporary: str | None = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            handle, temporary = tempfile.mkstemp(dir=self.path.parent, prefix=".facts-")
            with os.fdopen(handle, "w", encoding="utf-8") as stream:
                json.dump({"version": FACTS_VERSION, "entries": bounded}, stream, separators=(",", ":"))
            os.replace(temporary, self.path)
            self._dirty = False
        except OSError as error:
            if temporary is not None:
                try:
                    os.unlink(temporary)
                except OSError:
                    pass
            print(
                f"xcode-affected-tests: warning: could not write cache {self.path}: {error}",
                file=sys.stderr,
            )
