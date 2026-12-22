"""Git's NUL-terminated machine records, never its display headers."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

from .errors import ToolFailure


def decode_git(data: bytes) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ToolFailure("GIT_ERROR", "Git output is not valid UTF-8; refusing to replace undecodable bytes.") from exc


@dataclass(frozen=True)
class GitScope:
    workspace: Path
    repository: Path
    cwd: Path
    paths: list[str]

    def command(self, git: str, *args: str) -> list[str]:
        return [git, "-C", str(self.cwd), "--literal-pathspecs", *args, "--", *self.paths]

    def display(self, name: str, *, from_repository: bool = False) -> str:
        # Porcelain v1 always names paths from the repository root. Diff
        # --relative, ls-files and --no-index name them from the working dir.
        origin = self.repository if from_repository else self.cwd
        path = origin / name
        if not name or Path(name).is_absolute() or ".." in path.parts or not path.is_relative_to(self.workspace):
            raise ToolFailure("GIT_ERROR", "Git returned a path outside the workspace.")
        return path.relative_to(self.workspace).as_posix()


def _field(records: Iterator[str]) -> str:
    field = next(records, "")
    if not field:
        raise ToolFailure("GIT_ERROR", "Incomplete Git path record.")
    return field


def status_entries(data: bytes, scope: GitScope, limit: int) -> tuple[str, list[dict[str, Any]], bool]:
    records = iter(decode_git(data).split("\0"))
    branch = _field(records).removeprefix("## ")
    entries: list[dict[str, Any]] = []
    for record in records:
        if not record:
            break
        if len(entries) >= limit:
            return branch, entries, True
        entry: dict[str, Any] = {
            "path": scope.display(record[3:], from_repository=True),
            "index_status": record[0],
            "worktree_status": record[1],
            "original_path": None,
        }
        if "R" in record[:2] or "C" in record[:2]:
            # Porcelain -z reverses the usual display order: destination first.
            entry["original_path"] = scope.display(_field(records), from_repository=True)
        entries.append(entry)
    return branch, entries, False


def diff_files(data: bytes, scope: GitScope, *, from_repository: bool = False) -> list[dict[str, Any]]:
    """Read --raw --numstat -z. A rename is two literal paths, not 'a -> b'.

    --raw supplies the status; --numstat supplies the binary marker. Combined
    merge diffs may emit these sections in the opposite order.
    """
    files: list[dict[str, Any]] = []
    binary: set[str] = set()
    records = iter(decode_git(data).split("\0"))
    for record in records:
        if not record:
            continue
        if record.startswith(":"):
            # A combined record has one status per parent but only one path.
            # Git ignores --relative on these records (including conflicts).
            combined = record.startswith("::")
            code = record.rsplit(" ", 1)[-1][0]
            name = _field(records)
            original = None
            if not combined and code in ("R", "C"):
                original, name = name, _field(records)
            status = {"A": "added", "D": "deleted", "R": "renamed", "C": "copied", "U": "unmerged"}.get(code, "modified")
            item = {
                "path": scope.display(name, from_repository=from_repository or combined),
                "status": "unmerged" if combined and not from_repository else status,
            }
            if original is not None:
                item["original_path"] = scope.display(original, from_repository=from_repository)
            files.append(item)
        else:
            counts = record.split("\t", 2)
            if len(counts) != 3:
                raise ToolFailure("GIT_ERROR", "Invalid Git numstat record.")
            name = counts[2]
            if not name:
                _field(records)  # old name, or the null device for --no-index
                name = _field(records)
            if counts[0] == "-":
                binary.add(scope.display(name, from_repository=from_repository))
    for item in files:
        item["binary"] = item["path"] in binary
    return files


def split_diff(data: bytes, scope: GitScope) -> tuple[bytes, list[dict[str, Any]]]:
    """--patch adds a second NUL after the last path, before the display text."""
    records, _, patch = data.partition(b"\0\0")
    return patch, diff_files(records, scope)


def bounded_git_files(files: list[dict[str, Any]], warnings: list[str]) -> list[dict[str, Any]]:
    # The path list no longer comes from truncated display text.
    if len(files) > 1000:
        warnings.append(f"file list truncated to 1000 of {len(files)} changes; narrow paths")
        return files[:1000]
    return files
