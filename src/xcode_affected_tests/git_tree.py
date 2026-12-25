"""Git tree inventory, batch blob reader, deleted-file recovery, and git-diff path discovery."""
from __future__ import annotations

from pathlib import Path
import subprocess

from .errors import SelectorError

GIT_TIMEOUT_SECONDS = 120
_IGNORED_PROJECT_PREFIXES = (".build/", "DerivedData/", "Pods/", "Carthage/", ".git/", ".swiftpm/")


def run_git(root: Path, *arguments: str, stdin: bytes | None = None) -> bytes:
    try:
        result = subprocess.run(
            ["git", *arguments],
            cwd=root,
            input=stdin,
            capture_output=True,
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except OSError as error:
        raise SelectorError(f"git {' '.join(arguments[:3])} could not run: {error}") from error
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise SelectorError(f"git {' '.join(arguments[:3])} failed: {detail}")
    return result.stdout


def split_z(data: bytes) -> list[str]:
    return [item.decode("utf-8", errors="surrogateescape") for item in data.split(b"\0") if item]


def cat_blob_bytes(root: Path, blobs: list[str]) -> list[bytes]:
    if not blobs:
        return []
    try:
        result = subprocess.run(
            ["git", "cat-file", "--batch"],
            cwd=root,
            input=("\n".join(blobs) + "\n").encode("utf-8"),
            capture_output=True,
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except OSError as error:
        raise SelectorError(f"git cat-file --batch could not run: {error}") from error
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise SelectorError(f"git cat-file --batch failed: {detail}")
    data, offset, contents = result.stdout, 0, []
    for blob in blobs:
        header_end = data.index(b"\n", offset)
        header = data[offset:header_end].split()
        if len(header) < 3 or header[1] == b"missing":
            raise SelectorError(f"git blob {blob} is missing or unreadable")
        size = int(header[2])
        contents.append(data[header_end + 1:header_end + 1 + size])
        offset = header_end + 1 + size + 1
    return contents


def cat_blobs(root: Path, blobs: list[str]) -> list[str]:
    return [content.decode("utf-8", errors="replace") for content in cat_blob_bytes(root, blobs)]


def resolve_commit(root: Path, revision: str, flag_name: str = "--base") -> str:
    try:
        return run_git(root, "rev-parse", "--verify", "--quiet", f"{revision}^{{commit}}").decode("utf-8").strip()
    except SelectorError:
        raise SelectorError(f"{flag_name} {revision} is not a commit") from None


def changed_paths_from_git_diff(
    root: Path,
    diff_spec: str,
    revision: str | None = None,
) -> tuple[list[str], str]:
    """Compute repository-relative changed paths from `BASE`, `BASE..HEAD`, or `BASE...HEAD`.

    Returns `(changed_paths, effective_base_commit)`.
    """
    if "..." in diff_spec:
        left, right = diff_spec.split("...", 1)
        if not left:
            raise SelectorError(f"--git-diff {diff_spec!r} is missing a base revision")
        left_sha = resolve_commit(root, left, "--git-diff")
        right_ref = right or revision or "HEAD"
        right_sha = resolve_commit(root, right_ref, "--git-diff")
        base_sha = run_git(root, "merge-base", left_sha, right_sha).decode("utf-8").strip()
        target = right or revision
    elif ".." in diff_spec:
        left, right = diff_spec.split("..", 1)
        if not left:
            raise SelectorError(f"--git-diff {diff_spec!r} is missing a base revision")
        base_sha = resolve_commit(root, left, "--git-diff")
        target = right or revision
        if target:
            resolve_commit(root, target, "--git-diff")
    else:
        base_sha = resolve_commit(root, diff_spec, "--git-diff")
        target = revision

    if target:
        paths = split_z(run_git(root, "diff", "--name-only", "-z", "--no-renames", base_sha, target))
        return list(dict.fromkeys(paths)), base_sha

    tracked = split_z(run_git(root, "diff", "--name-only", "-z", "--no-renames", base_sha))
    untracked = split_z(run_git(root, "ls-files", "-o", "--exclude-standard", "-z"))
    return list(dict.fromkeys([*tracked, *untracked])), base_sha


def _is_candidate_pbxproj(path: str) -> bool:
    if not path.endswith(".xcodeproj/project.pbxproj"):
        return False
    return not any(path.startswith(prefix) for prefix in _IGNORED_PROJECT_PREFIXES)


class Tree:
    """Swift files (path -> blob id) plus content access, at the working tree or a commit."""

    def __init__(self, root: Path, revision: str | None):
        self.root = root
        self.revision = revision
        self.swift: dict[str, str] = {}
        self.pbxproj_paths: list[str] = []
        if revision is None:
            self._load_working_tree()
        else:
            self._load_revision()

    def _load_working_tree(self) -> None:
        staged: dict[str, str] = {}
        for entry in split_z(run_git(self.root, "ls-files", "-s", "-z", "--", "*.swift")):
            meta, path = entry.split("\t", 1)
            staged[path] = meta.split()[1]
        deleted = set(split_z(run_git(self.root, "ls-files", "-d", "-z", "--", "*.swift")))
        modified = set(split_z(run_git(self.root, "ls-files", "-m", "-z", "--", "*.swift"))) - deleted
        untracked = set(
            split_z(run_git(self.root, "ls-files", "-o", "--exclude-standard", "-z", "--", "*.swift"))
        )
        to_hash = sorted(modified | untracked)
        hashed: dict[str, str] = {}
        if to_hash:
            output = (
                run_git(
                    self.root,
                    "hash-object",
                    "--stdin-paths",
                    stdin="\n".join(to_hash).encode("utf-8") + b"\n",
                )
                .decode("utf-8")
                .split()
            )
            hashed = dict(zip(to_hash, output))
        for path, blob in staged.items():
            if path not in deleted:
                self.swift[path] = hashed.get(path, blob)
        for path in untracked:
            self.swift[path] = hashed[path]

        tracked_pbx = set(split_z(run_git(self.root, "ls-files", "-z", "--", "*.pbxproj")))
        deleted_pbx = set(split_z(run_git(self.root, "ls-files", "-d", "-z", "--", "*.pbxproj")))
        untracked_pbx = set(
            split_z(run_git(self.root, "ls-files", "-o", "--exclude-standard", "-z", "--", "*.pbxproj"))
        )
        self.pbxproj_paths = sorted(
            path for path in ((tracked_pbx - deleted_pbx) | untracked_pbx) if _is_candidate_pbxproj(path)
        )

    def _load_revision(self) -> None:
        revision = str(self.revision)
        pbx: list[str] = []
        for entry in split_z(run_git(self.root, "ls-tree", "-r", "-z", revision)):
            meta, path = entry.split("\t", 1)
            kind, blob = meta.split()[1:3]
            if kind != "blob":
                continue
            if path.endswith(".swift"):
                self.swift[path] = blob
            elif _is_candidate_pbxproj(path):
                pbx.append(path)
        self.pbxproj_paths = sorted(pbx)

    def read_blobs(self, items: list[tuple[str, str]]) -> dict[str, str]:
        if not items:
            return {}
        if self.revision is None:
            return {
                path: (self.root / path).read_text(encoding="utf-8", errors="replace")
                for path, _ in items
            }
        return {
            path: text
            for (path, _), text in zip(items, cat_blobs(self.root, [blob for _, blob in items]))
        }

    def read_file(self, path: str) -> str | None:
        data = self.read_bytes(path)
        return None if data is None else data.decode("utf-8", errors="replace")

    def read_bytes(self, path: str) -> bytes | None:
        if self.revision is None:
            candidate = self.root / path
            return candidate.read_bytes() if candidate.is_file() else None
        try:
            return run_git(self.root, "show", f"{self.revision}:{path}")
        except SelectorError:
            return None

    def deleted_content(self, path: str) -> str | None:
        base = self.revision or "HEAD"
        try:
            run_git(self.root, "cat-file", "-e", f"{base}:{path}")
            if self.revision is None:
                return run_git(self.root, "show", f"{base}:{path}").decode("utf-8", errors="replace")
        except SelectorError:
            pass
        try:
            deleting = (
                run_git(self.root, "log", "-1", "--format=%H", "--diff-filter=D", base, "--", path)
                .decode("utf-8")
                .strip()
            )
        except SelectorError:
            return None
        if not deleting:
            return None
        try:
            return run_git(self.root, "show", f"{deleting}^:{path}").decode("utf-8", errors="replace")
        except SelectorError:
            return None
