"""Cross-platform test helpers for agent-context-budget."""

from __future__ import annotations

import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Mapping, Sequence

REPO_ROOT = Path(__file__).resolve().parent.parent


def sanitized_fixture_git_env(base_env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return a clean environment for fixture Git subprocesses, stripping GIT_* and askpass vars."""
    source = os.environ if base_env is None else base_env
    env: dict[str, str] = {}
    for key, value in source.items():
        upper_key = key.upper()
        if upper_key.startswith("GIT_") or upper_key in ("SSH_ASKPASS", "GCM_INTERACTIVE"):
            continue
        env[key] = value
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GCM_INTERACTIVE"] = "never"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    return env


def run_fixture_git(
    args: Sequence[str],
    *,
    cwd: Path | None = None,
    input_bytes: bytes | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[bytes]:
    """Run a fixture Git command with sanitized env, no hooks/prompts, and shell=False."""
    run_kwargs: dict = {
        "cwd": str(cwd) if cwd is not None else None,
        "env": sanitized_fixture_git_env(),
        "capture_output": True,
        "shell": False,
        "check": False,
    }
    if input_bytes is None:
        run_kwargs["stdin"] = subprocess.DEVNULL
    else:
        run_kwargs["input"] = input_bytes
    proc = subprocess.run(["git", *args], **run_kwargs)
    if check and proc.returncode != 0:
        raise AssertionError(
            f"git {' '.join(args)} failed ({proc.returncode}): "
            f"{proc.stderr.decode('utf-8', errors='replace')}"
        )
    return proc


def _clear_readonly_and_retry(func, path, exc_info=None) -> None:
    """Clear read-only attributes on Windows before retrying removal."""
    try:
        os.chmod(path, stat.S_IWRITE)
    except OSError:
        pass
    func(path)


def remove_tree(path: Path) -> None:
    """Cross-platform directory removal handling read-only Git files on Windows."""
    if not path.exists():
        return
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=lambda func, p, _exc: _clear_readonly_and_retry(func, p))
    else:
        shutil.rmtree(path, onerror=lambda func, p, _exc: _clear_readonly_and_retry(func, p))


class TempGitRepo:
    """Isolated temporary Git repository with deterministic config and safe cleanup."""

    def __init__(self) -> None:
        self._raw_dir = tempfile.mkdtemp(prefix="acb_test_")
        self.path = Path(self._raw_dir)
        self._init_repo()

    def __enter__(self) -> TempGitRepo:
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.cleanup()

    def cleanup(self) -> None:
        remove_tree(self.path)

    def git(self, *args: str, input_bytes: bytes | None = None, check: bool = True) -> subprocess.CompletedProcess[bytes]:
        return run_fixture_git(args, cwd=self.path, input_bytes=input_bytes, check=check)

    def _init_repo(self) -> None:
        res = self.git("init", "--initial-branch=main", check=False)
        if res.returncode != 0:
            self.git("init")
            self.git("checkout", "-b", "main")
        empty_hooks = self.path / ".git" / "empty_hooks"
        empty_hooks.mkdir(exist_ok=True)
        self.git("config", "core.hooksPath", str(empty_hooks))
        self.git("config", "user.name", "Test User")
        self.git("config", "user.email", "test@example.com")
        self.git("config", "core.autocrlf", "false")

    def write_bytes(self, rel_path: str, data: bytes, stage: bool = True) -> Path:
        target = self.path / Path(rel_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        if stage:
            posix_path = rel_path.replace("\\", "/")
            self.git("add", "--", posix_path)
        return target

    def write_text(self, rel_path: str, text: str, stage: bool = True) -> Path:
        return self.write_bytes(rel_path, text.encode("utf-8"), stage=stage)

    def write_sized_file(
        self,
        rel_path: str,
        size_bytes: int,
        prefix: str = "",
        stage: bool = True,
    ) -> Path:
        prefix_bytes = prefix.encode("utf-8")
        if len(prefix_bytes) > size_bytes:
            raise ValueError(f"Prefix ({len(prefix_bytes)} bytes) exceeds size_bytes ({size_bytes})")
        padding = b"x" * (size_bytes - len(prefix_bytes))
        return self.write_bytes(rel_path, prefix_bytes + padding, stage=stage)

    def delete_file(self, rel_path: str, stage: bool = True) -> None:
        posix_path = rel_path.replace("\\", "/")
        if stage:
            self.git("rm", "-f", "--", posix_path)
        else:
            target = self.path / Path(rel_path)
            if target.exists():
                target.unlink()

    def add_symlink_entry(self, rel_path: str, target: str) -> str:
        """Create a 120000 symlink index entry via Git plumbing (works without admin/dev mode)."""
        proc = self.git("hash-object", "-w", "--stdin", input_bytes=target.encode("utf-8"))
        oid = proc.stdout.decode("ascii").strip()
        posix_path = rel_path.replace("\\", "/")
        self.git("update-index", "--add", "--cacheinfo", f"120000,{oid},{posix_path}")
        return oid

    def add_submodule_entry(self, rel_path: str, commit_oid: str) -> None:
        """Create a 160000 gitlink/submodule index entry via Git plumbing."""
        posix_path = rel_path.replace("\\", "/")
        self.git("update-index", "--add", "--cacheinfo", f"160000,{commit_oid},{posix_path}")

    def commit(self, message: str) -> str:
        self.git("commit", "--allow-empty", "-m", message)
        return self.rev_parse("HEAD")

    def checkout_new_branch(self, branch_name: str) -> None:
        self.git("checkout", "-b", branch_name)

    def checkout(self, ref: str) -> None:
        self.git("checkout", ref)

    def rev_parse(self, ref: str) -> str:
        return self.git("rev-parse", ref).stdout.decode("ascii").strip()


def run_cli_subprocess(
    args: Sequence[str],
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run `python -m agent_context_budget` as a real subprocess with UTF-8 output."""
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    python_path = str(REPO_ROOT)
    if env.get("PYTHONPATH"):
        python_path = f"{python_path}{os.pathsep}{env['PYTHONPATH']}"
    env["PYTHONPATH"] = python_path
    return subprocess.run(
        [sys.executable, "-m", "agent_context_budget", *args],
        cwd=str(cwd or REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        shell=False,
        check=False,
    )


def call_cli_main(args: Sequence[str]) -> tuple[int, str, str]:
    """Invoke `agent_context_budget.cli.main(argv)` in-process and capture stdout/stderr."""
    from agent_context_budget.cli import main

    stdout_buf = io.StringIO()
    stderr_buf = io.StringIO()
    with redirect_stdout(stdout_buf), redirect_stderr(stderr_buf):
        try:
            code = main(list(args))
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 2
    return code, stdout_buf.getvalue(), stderr_buf.getvalue()


def parse_json_output(stdout: str) -> dict:
    """Parse JSON CLI output and validate top-level schema_version."""
    data = json.loads(stdout)
    assert data.get("schema_version") == 1, f"Unexpected schema_version: {data.get('schema_version')}"
    return data


class FakePipe:
    """Minimal binary pipe supporting chunked read(), optional OSError/blocking/after-chunk errors, and close()."""

    def __init__(
        self,
        data: bytes,
        *,
        read_error: str | None = None,
        after_first_error: Exception | None = None,
        block_event: object | None = None,
    ) -> None:
        self._buf = io.BytesIO(data)
        self._read_error = read_error
        self._after_first_error = after_first_error
        self._block_event = block_event
        self._reads = 0
        self.closed = False

    def read(self, size: int = -1) -> bytes:
        if self._block_event is not None:
            self._block_event.wait(timeout=5.0)
            return b""
        if self._read_error is not None:
            raise OSError(self._read_error)
        if self.closed:
            return b""
        self._reads += 1
        if self._reads > 1 and self._after_first_error is not None:
            raise self._after_first_error
        return self._buf.read(size)

    def close(self) -> None:
        self.closed = True


class FakePopen:
    """Minimal subprocess.Popen double for testing bounded capture and timeouts."""

    def __init__(
        self,
        *,
        returncode: int = 0,
        stdout: bytes = b"",
        stderr: bytes = b"",
        hang: bool = False,
        stdout_error: str | None = None,
        stderr_error: str | None = None,
        stdout_after_first_error: Exception | None = None,
        stderr_after_first_error: Exception | None = None,
        stdout_block_event: object | None = None,
    ) -> None:
        self.returncode = returncode
        self.stdout = FakePipe(
            stdout,
            read_error=stdout_error,
            after_first_error=stdout_after_first_error,
            block_event=stdout_block_event,
        )
        self.stderr = FakePipe(
            stderr,
            read_error=stderr_error,
            after_first_error=stderr_after_first_error,
        )
        self._hang = hang
        self.killed = False
        self.terminated = False

    def wait(self, timeout: float | None = None) -> int:
        if self._hang and not self.killed:
            raise subprocess.TimeoutExpired(cmd=["git"], timeout=timeout or 0.0)
        return self.returncode

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = -15
