"""Metadata-only Git tree inspection and input validation."""

from __future__ import annotations

import os
import re
import subprocess
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from .formatters import sanitize_text_value

_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:")
_OID_RE = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
_MAX_GIT_ERROR_LEN = 300

_STRIPPED_GIT_ENV_VARS = frozenset(
    {
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_COMMON_DIR",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_NAMESPACE",
        "GIT_SHALLOW_FILE",
        "GIT_REPLACE_REF_BASE",
        "GIT_NO_REPLACE_OBJECTS",
        "GIT_GRAFT_FILE",
        "GIT_SUPER_PREFIX",
        "GIT_PREFIX",
        "GIT_LITERAL_PATHSPECS",
        "GIT_GLOB_PATHSPECS",
        "GIT_NOGLOB_PATHSPECS",
        "GIT_ICASE_PATHSPECS",
        "GIT_CONFIG",
        "GIT_CONFIG_PARAMETERS",
        "GIT_CONFIG_COUNT",
        "GIT_CONFIG_GLOBAL",
        "GIT_CONFIG_SYSTEM",
        "GIT_CONFIG_NOSYSTEM",
        "GIT_EXEC_PATH",
        "GIT_TEMPLATE_DIR",
        "GIT_SSH",
        "GIT_SSH_COMMAND",
        "GIT_ASKPASS",
        "SSH_ASKPASS",
        "GIT_PROXY_COMMAND",
        "GIT_EXTERNAL_DIFF",
        "GIT_PAGER",
        "GIT_EDITOR",
        "GIT_CEILING_DIRECTORIES",
        "GIT_DISCOVERY_ACROSS_FILESYSTEM",
    }
)


class GitError(Exception):
    """Raised when a Git metadata command fails."""


class ValidationError(Exception):
    """Raised when user-supplied inputs fail safety or format validation."""


@dataclass(frozen=True, slots=True)
class TreeEntry:
    """Single entry from ``git ls-tree -r -l -z``."""

    mode: str
    obj_type: str
    oid: str
    size: int | None
    path: str

    @property
    def is_regular_file(self) -> bool:
        return self.mode in ("100644", "100755") and self.obj_type == "blob"

    @property
    def is_symlink(self) -> bool:
        return self.mode == "120000"

    @property
    def is_submodule(self) -> bool:
        return self.mode == "160000" or self.obj_type == "commit"


def validate_repo_dir(repo: str) -> Path:
    """Validate that ``repo`` exists and is a directory."""
    if not isinstance(repo, str) or not repo or "\x00" in repo:
        raise ValidationError("Repository path must be a non-empty string without NUL.")
    try:
        repo_path = Path(repo)
        exists = repo_path.exists()
        is_dir = repo_path.is_dir()
    except (OSError, ValueError) as exc:
        raise ValidationError(f"Invalid repository path {repo!r}: {exc}") from exc

    if not exists or not is_dir:
        raise ValidationError(
            f"Repository path does not exist or is not a directory: {repo}"
        )
    return repo_path


def _is_disallowed_ref_char(ch: str) -> bool:
    code = ord(ch)
    if ch.isspace() or code < 0x20 or 0x7F <= code <= 0x9F:
        return True
    cat = unicodedata.category(ch)
    return cat.startswith("C") or cat in ("Zl", "Zp")


def validate_ref(ref: str) -> str:
    """Validate a Git ref or revision expression without leading dashes, colons, or control chars."""
    if not isinstance(ref, str) or not ref:
        raise ValidationError("Git ref must be a non-empty string.")
    if ref.startswith("-"):
        raise ValidationError("Git ref must not start with '-'.")
    if ":" in ref:
        raise ValidationError("Git ref must not contain ':'.")
    if any(_is_disallowed_ref_char(ch) for ch in ref):
        raise ValidationError("Git ref must not contain whitespace or control characters.")
    return ref


def validate_and_normalize_path(raw_path: str) -> tuple[str, bool]:
    """Validate a repo-relative path and normalize it to ``(posix_path, is_explicit_dir)``."""
    if not isinstance(raw_path, str) or raw_path == "":
        raise ValidationError("Path must be a non-empty string.")
    if any(ch in raw_path for ch in ("\x00", "\r", "\n")):
        raise ValidationError("Path must not contain NUL or newline characters.")
    if raw_path.startswith(("/", "\\")):
        raise ValidationError("Absolute, root-relative, and UNC paths are not allowed.")
    if _DRIVE_PREFIX_RE.match(raw_path):
        raise ValidationError("Windows drive-prefixed paths are not allowed.")

    raw_segments = raw_path.replace("\\", "/").split("/")
    if any(seg == ".." for seg in raw_segments):
        raise ValidationError("Parent directory traversal ('..') is not allowed in paths.")

    is_explicit_dir = (
        raw_path.endswith(("/", "\\"))
        or raw_path == "."
        or raw_path.endswith(("/.", "\\."))
    )
    clean_segments = [seg for seg in raw_segments if seg not in ("", ".")]
    if not clean_segments:
        return (".", True)

    normalized_path = "/".join(clean_segments)
    if _DRIVE_PREFIX_RE.match(normalized_path):
        raise ValidationError("Windows drive-prefixed paths are not allowed.")

    return (normalized_path, is_explicit_dir)


def _sanitized_git_env() -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in _STRIPPED_GIT_ENV_VARS
        and not k.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))
    }
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GCM_INTERACTIVE"] = "never"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    return env


def _format_git_stderr(stderr_bytes: bytes, returncode: int) -> str:
    raw = stderr_bytes.decode("utf-8", errors="surrogateescape").strip()
    if not raw:
        return f"git exited with code {returncode}"
    sanitized = sanitize_text_value(raw)
    if len(sanitized) > _MAX_GIT_ERROR_LEN:
        return sanitized[: _MAX_GIT_ERROR_LEN - 3] + "..."
    return sanitized


def _validate_oid(oid: str, label: str = "object ID") -> str:
    if not _OID_RE.match(oid):
        raise GitError(f"Invalid Git {label}: {sanitize_text_value(oid)!r}")
    return oid


def _run_git(repo: Path, args: list[str]) -> bytes:
    """Execute a safe Git metadata command with ``--no-lazy-fetch``, ``shell=False``, and sanitized env."""
    try:
        proc = subprocess.run(
            ["git", "--no-lazy-fetch", *args],
            cwd=str(repo),
            env=_sanitized_git_env(),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            shell=False,
            check=False,
        )
    except OSError as exc:
        raise GitError(f"Failed to execute git: {sanitize_text_value(str(exc))}") from exc

    if proc.returncode != 0:
        raise GitError(_format_git_stderr(proc.stderr, proc.returncode))

    return proc.stdout


def resolve_tree_oid(repo: Path, ref: str) -> str:
    """Resolve ``ref`` to its validated tree object ID using ``git rev-parse --verify``."""
    validated_ref = validate_ref(ref)
    stdout = _run_git(
        repo,
        [
            "rev-parse",
            "--verify",
            "--quiet",
            "--end-of-options",
            f"{validated_ref}^{{tree}}",
        ],
    )
    try:
        tree_oid = stdout.decode("utf-8", errors="strict").strip()
    except UnicodeDecodeError as exc:
        raise GitError("Malformed non-UTF-8 tree OID from git rev-parse.") from exc
    if not tree_oid:
        raise GitError(f"Could not resolve tree OID for ref {sanitize_text_value(validated_ref)!r}.")
    return _validate_oid(tree_oid, "tree OID")


def _decode_path(path_bytes: bytes) -> str:
    try:
        return path_bytes.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        return path_bytes.decode("utf-8", errors="surrogateescape")


def read_tree(repo: Path, tree_oid: str) -> dict[str, TreeEntry]:
    """Read full tree metadata via ``git ls-tree -r -l -z --full-tree`` without reading file contents."""
    validated_oid = _validate_oid(tree_oid, "tree OID")
    stdout = _run_git(
        repo,
        ["ls-tree", "-r", "-l", "-z", "--full-tree", "--end-of-options", validated_oid],
    )

    entries: dict[str, TreeEntry] = {}
    for record in stdout.split(b"\x00"):
        if not record:
            continue
        if b"\t" not in record:
            raise GitError("Malformed git ls-tree record: missing tab separator.")
        header_bytes, path_bytes = record.split(b"\t", maxsplit=1)
        try:
            header_parts = header_bytes.decode("ascii", errors="strict").split()
        except UnicodeDecodeError as exc:
            raise GitError("Malformed non-ASCII git ls-tree header.") from exc
        if len(header_parts) != 4:
            raise GitError(f"Malformed git ls-tree header: {header_parts!r}")
        mode, obj_type, oid, size_str = header_parts
        _validate_oid(oid, "entry OID")

        if size_str == "-":
            size: int | None = None
        else:
            try:
                size = int(size_str)
            except ValueError as exc:
                raise GitError(f"Malformed git ls-tree size: {size_str!r}") from exc
            if size < 0:
                raise GitError(f"Negative git ls-tree size: {size}")

        path = _decode_path(path_bytes)
        entry = TreeEntry(
            mode=mode,
            obj_type=obj_type,
            oid=oid,
            size=size,
            path=path,
        )
        if entry.is_regular_file and (entry.size is None or entry.size < 0):
            raise GitError("Missing or negative regular blob size in git ls-tree metadata.")

        entries[path] = entry
    return entries
