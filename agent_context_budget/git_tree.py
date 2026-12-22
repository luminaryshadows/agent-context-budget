"""Metadata-only Git tree inspection and input validation."""

from __future__ import annotations

import os
import re
import subprocess
import threading
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

GIT_TIMEOUT_SECONDS = 30.0
MAX_GIT_STDOUT_BYTES = 32 * 1024 * 1024
MAX_GIT_STDERR_BYTES = 64 * 1024
MAX_REF_BYTES = 1024
MAX_TREE_ENTRIES = 250_000
MAX_TREE_DIRS = 250_000
MAX_TREE_DIR_PREFIX_BYTES = 32 * 1024 * 1024
MAX_PATH_BYTES = 4096
MAX_PATH_DEPTH = 128
MAX_RAW_PATHS = 20_000
MAX_TOTAL_INPUT_PATH_BYTES = 4 * 1024 * 1024
MAX_REPORT_TARGETS = 10_000
MAX_REPORT_ANCESTOR_SLOTS = 200_000
MAX_REPORT_PREFIX_BYTES = 16 * 1024 * 1024
MAX_SERIALIZED_REPORT_BYTES = 64 * 1024 * 1024

_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:")
_OID_RE = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
_STREAM_CHUNK_BYTES = 65536

_VALID_MODE_TYPES = {
    "100644": "blob",
    "100755": "blob",
    "120000": "blob",
    "160000": "commit",
    "040000": "tree",
}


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
    try:
        ref_bytes = ref.encode("utf-8", errors="strict")
    except UnicodeEncodeError as exc:
        raise ValidationError("Git ref contains invalid Unicode characters.") from exc
    if len(ref_bytes) > MAX_REF_BYTES:
        raise ValidationError(f"Git ref exceeds maximum allowed length ({MAX_REF_BYTES} bytes).")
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
    try:
        raw_bytes = raw_path.encode("utf-8", errors="surrogateescape")
    except UnicodeEncodeError as exc:
        raise ValidationError("Path contains invalid Unicode surrogate characters.") from exc
    if len(raw_bytes) > MAX_PATH_BYTES:
        raise ValidationError(f"Path exceeds maximum allowed length ({MAX_PATH_BYTES} bytes).")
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

    if len(clean_segments) > MAX_PATH_DEPTH:
        raise ValidationError(f"Path depth exceeds maximum allowed limit ({MAX_PATH_DEPTH}).")

    normalized_path = "/".join(clean_segments)
    try:
        norm_bytes = normalized_path.encode("utf-8", errors="surrogateescape")
    except UnicodeEncodeError as exc:
        raise ValidationError("Path contains invalid Unicode surrogate characters.") from exc
    if len(norm_bytes) > MAX_PATH_BYTES:
        raise ValidationError(f"Path exceeds maximum allowed length ({MAX_PATH_BYTES} bytes).")
    if _DRIVE_PREFIX_RE.match(normalized_path):
        raise ValidationError("Windows drive-prefixed paths are not allowed.")

    return (normalized_path, is_explicit_dir)


def _lookup_path_env(source: Mapping[str, str]) -> str:
    if os.name == "nt":
        for key, value in source.items():
            if key.upper() == "PATH":
                return value
        return ""
    return source.get("PATH", "")


def resolve_git_executable(env: Mapping[str, str] | None = None) -> str:
    """Resolve an explicit, trusted absolute Git executable from ``PATH`` without CWD lookup."""
    source = os.environ if env is None else env
    path_env = _lookup_path_env(source)
    candidate_name = "git.exe" if os.name == "nt" else "git"

    for raw_entry in path_env.split(os.pathsep):
        if os.name == "nt":
            entry = raw_entry.strip().strip('"').strip()
            if not entry or entry.startswith(("\\\\", "//")):
                continue
        else:
            entry = raw_entry
            if not entry:
                continue

        if not os.path.isabs(entry):
            continue
        try:
            entry_path = Path(entry)
            if not entry_path.is_absolute():
                continue
            cand = entry_path / candidate_name
            if cand.is_file() and (os.name == "nt" or os.access(cand, os.X_OK)):
                return os.path.abspath(str(cand))
        except OSError:
            continue

    raise GitError("Could not locate a trusted Git executable in explicit absolute PATH entries.")


def _sanitized_git_env(base_env: Mapping[str, str] | None = None) -> dict[str, str]:
    source = os.environ if base_env is None else base_env
    env = {
        k: v
        for k, v in source.items()
        if not k.upper().startswith(("GIT_", "GCM_"))
        and k.upper() not in ("SSH_ASKPASS", "SSH_ASKPASS_REQUIRE")
    }
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GCM_INTERACTIVE"] = "never"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    env["GIT_ALLOW_PROTOCOL"] = ""
    return env


def _classify_git_failure(stderr_bytes: bytes, returncode: int, command_kind: str) -> str:
    stderr_lower = stderr_bytes.decode("utf-8", errors="replace").lower()
    if (
        "unknown option" in stderr_lower
        or "--no-lazy-fetch" in stderr_lower
        or "--no-replace-objects" in stderr_lower
    ):
        return (
            "Installed Git does not support required metadata flags "
            "(requires Git supporting --no-lazy-fetch, --no-replace-objects, "
            "--full-tree, and --end-of-options)."
        )
    if "not a git repository" in stderr_lower:
        return "Target path is not inside a Git repository."
    if command_kind == "rev-parse":
        return (
            "Failed to resolve Git reference to a tree object "
            "(unknown ref, missing object, or Git error)."
        )
    if command_kind == "ls-tree":
        if any(
            token in stderr_lower
            for token in (
                "promisor",
                "could not read",
                "bad object",
                "not a valid object",
                "missing",
                "corrupt",
                "unable to read",
                "failed to read",
                "lazy",
            )
        ):
            return (
                "Failed to read Git tree metadata "
                "(missing promisor/object metadata or corrupt object; lazy fetch is disabled)."
            )
        return "Failed to read Git tree metadata."
    return f"Git metadata command failed (exit code {returncode})."


def _validate_oid(oid: str, label: str = "object ID") -> str:
    if not _OID_RE.fullmatch(oid):
        raise GitError(f"Invalid Git {label}.")
    return oid


def _read_bounded_stream(
    stream: IO[bytes] | None,
    limit: int,
    state: dict[str, Any],
    on_failure: Any = None,
) -> None:
    if stream is None:
        state["read_error"] = True
        if callable(on_failure):
            on_failure()
        return
    chunks: list[bytes] = []
    total = 0
    try:
        while True:
            chunk = stream.read(_STREAM_CHUNK_BYTES)
            if not isinstance(chunk, (bytes, bytearray)):
                raise TypeError("Unexpected non-bytes chunk from stream.")
            if not chunk:
                break
            if total + len(chunk) > limit:
                state["overflow"] = True
                if callable(on_failure):
                    on_failure()
                return
            chunks.append(bytes(chunk))
            total += len(chunk)
        assembled = b"".join(chunks)
    except Exception:
        state["read_error"] = True
        state["completed"] = False
        state["data"] = b""
        if callable(on_failure):
            on_failure()
        return
    state["data"] = assembled
    state["completed"] = True


def _close_pipe(pipe: IO[bytes] | None) -> None:
    if pipe is not None:
        try:
            pipe.close()
        except OSError:
            pass


def _ensure_killed(proc: subprocess.Popen[bytes]) -> None:
    try:
        proc.kill()
    except OSError:
        pass


def _run_git(repo: Path, args: list[str], *, command_kind: str = "generic") -> bytes:
    """Execute a bounded, fail-closed Git metadata command with ``shell=False``."""
    git_exe = resolve_git_executable()
    cmd = [
        git_exe,
        "--no-lazy-fetch",
        "--no-replace-objects",
        "--no-pager",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.untrackedCache=false",
        "-c",
        "protocol.allow=never",
        "-c",
        "credential.helper=",
        "-c",
        "gpg.program=",
        *args,
    ]

    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(repo),
            env=_sanitized_git_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
            shell=False,
        )
    except OSError as exc:
        from .formatters import sanitize_text_value

        raise GitError(f"Failed to execute git: {sanitize_text_value(str(exc))}") from exc

    stdout_state: dict[str, Any] = {
        "data": b"",
        "completed": False,
        "overflow": False,
        "read_error": False,
    }
    stderr_state: dict[str, Any] = {
        "data": b"",
        "completed": False,
        "overflow": False,
        "read_error": False,
    }

    def _kill_on_failure() -> None:
        _ensure_killed(proc)

    t_out = threading.Thread(
        target=_read_bounded_stream,
        args=(proc.stdout, MAX_GIT_STDOUT_BYTES, stdout_state, _kill_on_failure),
        daemon=True,
    )
    t_err = threading.Thread(
        target=_read_bounded_stream,
        args=(proc.stderr, MAX_GIT_STDERR_BYTES, stderr_state, _kill_on_failure),
        daemon=True,
    )

    try:
        t_out.start()
        t_err.start()
        try:
            returncode = proc.wait(timeout=GIT_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired as exc:
            _ensure_killed(proc)
            try:
                proc.wait(timeout=1.0)
            except (OSError, subprocess.TimeoutExpired):
                pass
            t_out.join(timeout=1.0)
            t_err.join(timeout=1.0)
            raise GitError("Git metadata command timed out.") from exc

        t_out.join(timeout=1.0)
        t_err.join(timeout=1.0)
    finally:
        if not t_out.is_alive():
            _close_pipe(proc.stdout)
        if not t_err.is_alive():
            _close_pipe(proc.stderr)

    if t_out.is_alive() or t_err.is_alive():
        _ensure_killed(proc)
        raise GitError("Git metadata stream did not terminate cleanly.")
    if stdout_state["overflow"]:
        _ensure_killed(proc)
        raise GitError("Git metadata output exceeded maximum allowed byte limit.")
    if stderr_state["overflow"]:
        _ensure_killed(proc)
        raise GitError("Git error output exceeded maximum allowed byte limit.")
    if stdout_state["read_error"] or stderr_state["read_error"]:
        _ensure_killed(proc)
        raise GitError("Failed to read Git process stream.")
    if not stdout_state["completed"] or not stderr_state["completed"]:
        _ensure_killed(proc)
        raise GitError("Git process stream ended incompletely.")

    if returncode != 0:
        raise GitError(_classify_git_failure(stderr_state["data"], returncode, command_kind))

    return stdout_state["data"]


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
        command_kind="rev-parse",
    )
    try:
        tree_oid = stdout.decode("utf-8", errors="strict").strip()
    except UnicodeDecodeError as exc:
        raise GitError("Malformed non-UTF-8 tree OID from git rev-parse.") from exc
    if not tree_oid:
        raise GitError("Failed to resolve Git reference to a tree object.")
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
        command_kind="ls-tree",
    )

    if stdout and not stdout.endswith(b"\x00"):
        raise GitError("Truncated or malformed git ls-tree output: missing NUL terminator.")

    entries: dict[str, TreeEntry] = {}
    for record in stdout.split(b"\x00"):
        if not record:
            continue
        if len(entries) >= MAX_TREE_ENTRIES:
            raise GitError("Git tree exceeds maximum supported entry count.")
        if b"\t" not in record:
            raise GitError("Malformed git ls-tree record: missing tab separator.")

        header_bytes, path_bytes = record.split(b"\t", maxsplit=1)
        try:
            header_parts = header_bytes.decode("ascii", errors="strict").split()
        except UnicodeDecodeError as exc:
            raise GitError("Malformed non-ASCII git ls-tree header.") from exc
        if len(header_parts) != 4:
            raise GitError("Malformed git ls-tree header.")

        mode, obj_type, oid, size_str = header_parts
        if _VALID_MODE_TYPES.get(mode) != obj_type:
            raise GitError("Invalid mode/type pair in git ls-tree metadata.")
        _validate_oid(oid, "entry OID")

        if size_str == "-":
            size: int | None = None
        else:
            try:
                size = int(size_str)
            except ValueError as exc:
                raise GitError("Malformed git ls-tree size.") from exc
            if size < 0:
                raise GitError("Negative git ls-tree size.")

        if not path_bytes:
            raise GitError("Empty path in git ls-tree metadata.")
        if len(path_bytes) > MAX_PATH_BYTES:
            raise GitError("Git tree path exceeds maximum allowed byte length.")

        path = _decode_path(path_bytes)
        if path.startswith("/") or path.endswith("/"):
            raise GitError("Invalid leading or trailing slash in git ls-tree path.")
        segments = path.split("/")
        if len(segments) > MAX_PATH_DEPTH:
            raise GitError("Git tree path depth exceeds maximum allowed limit.")
        if any(seg in ("", ".", "..") for seg in segments):
            raise GitError("Invalid path segment in git ls-tree metadata.")
        if path in entries:
            raise GitError("Duplicate path encountered in git ls-tree metadata.")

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
