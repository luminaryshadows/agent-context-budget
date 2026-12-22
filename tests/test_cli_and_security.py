"""Tests for CLI argument validation, security boundaries, and real subprocess invocation."""

from __future__ import annotations

import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.helpers import (
    TempGitRepo,
    call_cli_main,
    parse_json_output,
    remove_tree,
    run_cli_subprocess,
    run_fixture_git,
    sanitized_fixture_git_env,
)


class TestCliValidationAndSecurity(unittest.TestCase):
    """Verify invalid arguments, path traversal, ref injection, and non-git errors exit 2."""

    def test_invalid_paths_rejected_with_exit_2(self) -> None:
        invalid_paths = [
            "../escape",
            "a/../b",
            r"..\secret",
            r"a\..\b",
            "/etc/passwd",
            r"C:\foo\bar",
            "C:relative",
            "./C:/foo",
            r".\C:\bar",
            "././d:baz",
            r"\\server\share\x",
            "a\x00b",
            "",
        ]
        with TempGitRepo() as repo:
            repo.write_text("AGENTS.md", "hi\n")
            repo.commit("init")

            for bad_path in invalid_paths:
                with self.subTest(bad_path=bad_path):
                    code, _stdout, stderr = call_cli_main(
                        [
                            "check",
                            "--repo",
                            str(repo.path),
                            "--path",
                            bad_path,
                        ]
                    )
                    self.assertEqual(code, 2, f"Expected exit 2 for {bad_path!r}, got {code}")
                    self.assertTrue(stderr.strip(), f"Expected stderr message for {bad_path!r}")

    def test_invalid_refs_and_leading_dash_rejected(self) -> None:
        with TempGitRepo() as repo:
            repo.write_text("AGENTS.md", "hi\n")
            repo.commit("init")

            for bad_ref in (
                "--exec=evil",
                "-HEAD",
                "nonexistent-ref-12345",
                "",
                "HEAD:subdir",
                ":0:AGENTS.md",
                "HEAD\nfoo",
                "HEAD\tbar",
                "HEAD\x1b[31m",
            ):
                with self.subTest(bad_ref=bad_ref):
                    code, _stdout, stderr = call_cli_main(
                        [
                            "check",
                            "--repo",
                            str(repo.path),
                            "--ref",
                            bad_ref,
                        ]
                    )
                    self.assertEqual(code, 2)
                    self.assertTrue(stderr.strip())

            # Also test `--ref=--exec=evil` so argparse passes it straight to validate_ref
            code_eq, _stdout_eq, stderr_eq = call_cli_main(
                [
                    "check",
                    "--repo",
                    str(repo.path),
                    "--ref=--exec=evil",
                ]
            )
            self.assertEqual(code_eq, 2)
            self.assertTrue(stderr_eq.strip())

    def test_invalid_budgets_rejected(self) -> None:
        with TempGitRepo() as repo:
            repo.write_text("AGENTS.md", "hi\n")
            repo.commit("init")

            for bad_budget in ("0", "-10", "abc"):
                with self.subTest(bad_budget=bad_budget):
                    code, _stdout, stderr = call_cli_main(
                        [
                            "check",
                            "--repo",
                            str(repo.path),
                            "--budget",
                            bad_budget,
                        ]
                    )
                    self.assertEqual(code, 2)
                    self.assertTrue(stderr.strip())

    def test_compare_missing_required_base_or_head(self) -> None:
        with TempGitRepo() as repo:
            repo.write_text("AGENTS.md", "hi\n")
            repo.commit("init")

            for args in (
                ["compare", "--repo", str(repo.path), "--base", "main"],
                ["compare", "--repo", str(repo.path), "--head", "main"],
                ["compare", "--repo", str(repo.path)],
            ):
                code, _stdout, stderr = call_cli_main(args)
                self.assertEqual(code, 2)
                self.assertTrue(stderr.strip())

    def test_non_git_directory_and_missing_repo_dir(self) -> None:
        raw_dir = Path(tempfile.mkdtemp(prefix="acb_nongit_"))
        try:
            code, _stdout, stderr = call_cli_main(["check", "--repo", str(raw_dir)])
            self.assertEqual(code, 2)
            self.assertTrue(stderr.strip())

            missing = raw_dir / "does_not_exist"
            code, _stdout, stderr = call_cli_main(["check", "--repo", str(missing)])
            self.assertEqual(code, 2)
            self.assertTrue(stderr.strip())

            code_nul, _out_nul, err_nul = call_cli_main(["check", "--repo", "bad\x00repo"])
            self.assertEqual(code_nul, 2)
            self.assertTrue(err_nul.strip())

            with patch.object(Path, "exists", side_effect=OSError("stat failed")):
                code_os, _out_os, err_os = call_cli_main(["check", "--repo", str(raw_dir)])
                self.assertEqual(code_os, 2)
                self.assertTrue(err_os.strip())
        finally:
            remove_tree(raw_dir)

    def test_compare_explicit_invalid_path_fails_before_git(self) -> None:
        with TempGitRepo() as repo:
            with patch("agent_context_budget.git_tree.subprocess.run") as mock_run:
                code, _stdout, stderr = call_cli_main(
                    [
                        "compare",
                        "--repo",
                        str(repo.path),
                        "--base",
                        "main",
                        "--head",
                        "feat",
                        "--path",
                        "../evil",
                    ]
                )
                self.assertEqual(code, 2)
                self.assertTrue(stderr.strip())
                mock_run.assert_not_called()

    def test_git_invocations_use_no_lazy_fetch_and_sanitized_env(self) -> None:
        with TempGitRepo() as repo:
            repo.write_sized_file("AGENTS.md", 50)
            repo.write_text("app.py", "pass\n")
            repo.commit("init")

            recorded_calls: list[tuple[list[str], dict[str, str]]] = []
            real_run = subprocess.run

            def spy_run(cmd, **kwargs):
                recorded_calls.append((list(cmd), dict(kwargs.get("env") or {})))
                return real_run(cmd, **kwargs)

            poisoned_env = {
                "GIT_DIR": "/nonexistent/gitdir",
                "GIT_WORK_TREE": "/nonexistent/worktree",
                "GIT_INDEX_FILE": "/nonexistent/index",
                "GIT_OBJECT_DIRECTORY": "/nonexistent/objects",
                "GIT_ALTERNATE_OBJECT_DIRECTORIES": "/nonexistent/alt",
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "core.fsmonitor",
                "GIT_CONFIG_VALUE_0": "false",
                "GIT_CONFIG_PARAMETERS": "'core.bare=true'",
                "GIT_CEILING_DIRECTORIES": "/tmp",
            }
            with patch.dict(os.environ, poisoned_env, clear=False):
                with patch("agent_context_budget.git_tree.subprocess.run", side_effect=spy_run):
                    code, _stdout, stderr = call_cli_main(
                        ["check", "--repo", str(repo.path), "--path", "app.py"]
                    )
                    self.assertEqual(code, 0, stderr)

            self.assertGreaterEqual(len(recorded_calls), 2)
            for cmd, env in recorded_calls:
                self.assertEqual(cmd[:2], ["git", "--no-lazy-fetch"])
                self.assertEqual(env.get("GIT_TERMINAL_PROMPT"), "0")
                self.assertEqual(env.get("GCM_INTERACTIVE"), "never")
                self.assertEqual(env.get("GIT_CONFIG_NOSYSTEM"), "1")
                for stripped_key in poisoned_env:
                    self.assertNotIn(stripped_key, env)

    def test_inherited_bogus_git_env_does_not_hijack_repo_subprocess(self) -> None:
        with TempGitRepo() as repo, TempGitRepo() as decoy:
            repo.write_sized_file("AGENTS.md", 42)
            repo.write_text("app.py", "pass\n")
            repo.commit("init")
            decoy.write_sized_file("AGENTS.md", 999)
            decoy.commit("decoy")

            poisoned_env = {
                "GIT_DIR": str(decoy.path / ".git"),
                "GIT_WORK_TREE": str(decoy.path),
                "GIT_INDEX_FILE": str(decoy.path / ".git" / "index"),
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "core.fsmonitor",
                "GIT_CONFIG_VALUE_0": "false",
            }
            with patch.dict(os.environ, poisoned_env, clear=False):
                code, stdout, stderr = call_cli_main(
                    [
                        "check",
                        "--repo",
                        str(repo.path),
                        "--path",
                        "app.py",
                        "--format",
                        "json",
                    ]
                )
                self.assertEqual(code, 0, stderr)
                data = parse_json_output(stdout)
                self.assertEqual(data["results"][0]["total_bytes"], 42)

    def test_local_partial_clone_fails_closed_without_lazy_fetch(self) -> None:
        with TempGitRepo() as origin:
            origin.git("config", "uploadpack.allowFilter", "true")
            origin.write_sized_file("AGENTS.md", 120)
            origin.write_text("src/app.py", "print('hi')\n")
            origin.commit("init")

            clone_parent = Path(tempfile.mkdtemp(prefix="acb_partial_"))
            clone_dir = clone_parent / "clone"
            try:
                proc = run_fixture_git(
                    [
                        "clone",
                        "--filter=blob:none",
                        "--no-checkout",
                        origin.path.as_uri(),
                        str(clone_dir),
                    ],
                    check=False,
                )
                if proc.returncode == 0:
                    run_fixture_git(["remote", "remove", "origin"], cwd=clone_dir)
                    origin.cleanup()
                    target_repo = clone_dir
                else:
                    # Fallback when local file:// upload-pack is blocked (e.g. sandboxed MSYS2 sh.exe):
                    # create an equivalent promisor repo with a missing loose blob object.
                    blob_oid = origin.rev_parse("HEAD:AGENTS.md")
                    obj_file = origin.path / ".git" / "objects" / blob_oid[:2] / blob_oid[2:]
                    os.chmod(obj_file, stat.S_IWRITE)
                    obj_file.unlink()
                    origin.git("config", "core.repositoryformatversion", "1")
                    origin.git("config", "extensions.partialClone", "origin")
                    origin.git("config", "remote.origin.url", (clone_parent / "deleted_origin").as_uri())
                    origin.git("config", "remote.origin.promisor", "true")
                    target_repo = origin.path

                code, _stdout, stderr = call_cli_main(
                    [
                        "check",
                        "--repo",
                        str(target_repo),
                        "--ref",
                        "HEAD",
                        "--path",
                        "src/app.py",
                    ]
                )
                self.assertEqual(code, 2)
                self.assertTrue(stderr.strip())
                self.assertNotIn("\x1b", stderr)
            finally:
                remove_tree(clone_parent)

    def test_unsupported_no_lazy_fetch_fails_closed_without_retry(self) -> None:
        with TempGitRepo() as repo:
            with patch(
                "agent_context_budget.git_tree.subprocess.run",
                return_value=subprocess.CompletedProcess(
                    ["git", "--no-lazy-fetch"],
                    129,
                    stdout=b"",
                    stderr=b"unknown option `--no-lazy-fetch'",
                ),
            ) as mock_run:
                code, _stdout, stderr = call_cli_main(["check", "--repo", str(repo.path)])
                self.assertEqual(code, 2)
                self.assertIn("--no-lazy-fetch", stderr)
                self.assertEqual(mock_run.call_count, 1)

    def test_malformed_ls_tree_size_oid_and_bounded_sanitized_stderr(self) -> None:
        valid_oid = "a" * 40
        with TempGitRepo() as repo:
            # 1. Missing size '-' on regular blob
            with patch(
                "agent_context_budget.git_tree.subprocess.run",
                side_effect=[
                    subprocess.CompletedProcess(["git"], 0, stdout=f"{valid_oid}\n".encode("ascii"), stderr=b""),
                    subprocess.CompletedProcess(["git"], 0, stdout=f"100644 blob {valid_oid}       -\tAGENTS.md\0".encode("ascii"), stderr=b""),
                ],
            ):
                code, _out, err = call_cli_main(["check", "--repo", str(repo.path)])
                self.assertEqual(code, 2)
                self.assertTrue(err.strip())

            # 2. Negative size -5 on regular blob
            with patch(
                "agent_context_budget.git_tree.subprocess.run",
                side_effect=[
                    subprocess.CompletedProcess(["git"], 0, stdout=f"{valid_oid}\n".encode("ascii"), stderr=b""),
                    subprocess.CompletedProcess(["git"], 0, stdout=f"100644 blob {valid_oid}      -5\tAGENTS.md\0".encode("ascii"), stderr=b""),
                ],
            ):
                code, _out, err = call_cli_main(["check", "--repo", str(repo.path)])
                self.assertEqual(code, 2)
                self.assertTrue(err.strip())

            # 3. Invalid OID in ls-tree
            with patch(
                "agent_context_budget.git_tree.subprocess.run",
                side_effect=[
                    subprocess.CompletedProcess(["git"], 0, stdout=f"{valid_oid}\n".encode("ascii"), stderr=b""),
                    subprocess.CompletedProcess(["git"], 0, stdout=b"100644 blob not_an_oid      10\tAGENTS.md\0", stderr=b""),
                ],
            ):
                code, _out, err = call_cli_main(["check", "--repo", str(repo.path)])
                self.assertEqual(code, 2)
                self.assertTrue(err.strip())

            # 4. Long multi-line stderr with ANSI escapes is sanitized and bounded <= 310 chars
            long_ansi_err = ("\x1b[31mERROR\x1b[0m\n" + ("X" * 500)).encode("utf-8")
            with patch(
                "agent_context_budget.git_tree.subprocess.run",
                return_value=subprocess.CompletedProcess(["git"], 128, stdout=b"", stderr=long_ansi_err),
            ):
                code, _out, err = call_cli_main(["check", "--repo", str(repo.path)])
                self.assertEqual(code, 2)
                self.assertNotIn("\x1b", err)
                self.assertEqual(len(err.strip().splitlines()), 1)
                self.assertLessEqual(len(err.strip()), 310)

    def test_fixture_git_isolates_from_poisoned_env_and_decoy_repo(self) -> None:
        mixed_env = {
            "git_dir": "/bad/dir",
            "GiT_Work_Tree": "/bad/wt",
            "GIT_INDEX_FILE": "/bad/idx",
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "user.name",
            "GIT_CONFIG_VALUE_0": "Poisoned",
            "GIT_OBJECT_DIRECTORY": "/bad/obj",
            "GIT_ALTERNATE_OBJECT_DIRECTORIES": "/bad/alt",
            "SSH_ASKPASS": "/bad/askpass",
        }
        cleaned = sanitized_fixture_git_env(mixed_env)
        for k in mixed_env:
            self.assertNotIn(k, cleaned)
        self.assertEqual(cleaned["GIT_TERMINAL_PROMPT"], "0")
        self.assertEqual(cleaned["GCM_INTERACTIVE"], "never")
        self.assertEqual(cleaned["GIT_CONFIG_NOSYSTEM"], "1")
        self.assertEqual(cleaned["GIT_CONFIG_GLOBAL"], os.devnull)

        with TempGitRepo() as decoy:
            decoy.write_text("AGENTS.md", "decoy\n")
            decoy_head = decoy.commit("decoy commit")
            decoy_config_bytes = (decoy.path / ".git" / "config").read_bytes()
            decoy_index_bytes = (decoy.path / ".git" / "index").read_bytes()
            decoy_refs = decoy.git("show-ref").stdout

            poisoned_env = {
                "GIT_DIR": str(decoy.path / ".git"),
                "GIT_WORK_TREE": str(decoy.path),
                "GIT_INDEX_FILE": str(decoy.path / ".git" / "index"),
                "GIT_OBJECT_DIRECTORY": str(decoy.path / ".git" / "objects"),
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "user.name",
                "GIT_CONFIG_VALUE_0": "Poisoned",
            }
            with patch.dict(os.environ, poisoned_env, clear=False):
                with TempGitRepo() as repo:
                    repo.git("config", "uploadpack.allowFilter", "true")
                    repo.write_text("AGENTS.md", "isolated\n")
                    repo.add_symlink_entry("link_file", "AGENTS.md")
                    repo.add_submodule_entry("submod", "5" * 40)
                    repo.commit("isolated commit")

                    run_fixture_git(["remote", "add", "temp_origin", repo.path.as_uri()], cwd=repo.path)
                    run_fixture_git(["remote", "remove", "temp_origin"], cwd=repo.path)

                    clone_parent = Path(tempfile.mkdtemp(prefix="acb_iso_clone_"))
                    clone_dir = clone_parent / "clone"
                    try:
                        proc = run_fixture_git(
                            [
                                "clone",
                                "--filter=blob:none",
                                "--no-checkout",
                                repo.path.as_uri(),
                                str(clone_dir),
                            ],
                            check=False,
                        )
                        if proc.returncode == 0:
                            run_fixture_git(["remote", "remove", "origin"], cwd=clone_dir)
                    finally:
                        remove_tree(clone_parent)

            self.assertEqual((decoy.path / ".git" / "config").read_bytes(), decoy_config_bytes)
            self.assertEqual((decoy.path / ".git" / "index").read_bytes(), decoy_index_bytes)
            self.assertEqual(decoy.git("show-ref").stdout, decoy_refs)
            self.assertEqual(decoy.rev_parse("HEAD"), decoy_head)


class TestCliSubprocessSmoke(unittest.TestCase):
    """End-to-end subprocess smoke tests using `python -m agent_context_budget`."""

    def test_help_and_version_subprocess(self) -> None:
        for args in (["--help"], ["check", "--help"], ["compare", "--help"], ["--version"]):
            proc = run_cli_subprocess(args)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(proc.stdout.strip())

    def test_check_and_compare_subprocess_end_to_end(self) -> None:
        with TempGitRepo() as repo:
            repo.write_sized_file("AGENTS.md", 120, prefix="SUBPROCESS_SECRET_1 ")
            repo.write_text("src/app.py", "print('hello')\n")
            repo.commit("base")

            # Check within budget -> exit 0 (json and text)
            proc = run_cli_subprocess(
                [
                    "check",
                    "--repo",
                    str(repo.path),
                    "--ref",
                    "HEAD",
                    "--budget",
                    "200",
                    "--path",
                    "src/app.py",
                    "--format",
                    "json",
                ]
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            check_data = parse_json_output(proc.stdout)
            self.assertEqual(check_data["results"][0]["included_bytes"], 120)
            self.assertNotIn("SUBPROCESS_SECRET_1", proc.stdout)

            proc_txt = run_cli_subprocess(
                [
                    "check",
                    "--repo",
                    str(repo.path),
                    "--ref",
                    "HEAD",
                    "--budget",
                    "200",
                    "--path",
                    "src/app.py",
                    "--format",
                    "text",
                ]
            )
            self.assertEqual(proc_txt.returncode, 0, proc_txt.stderr)
            self.assertIn("src/app.py", proc_txt.stdout)
            self.assertNotIn("SUBPROCESS_SECRET_1", proc_txt.stdout)

            # Branch grows AGENTS.md past budget -> compare exits 1 (text and json)
            repo.checkout_new_branch("feat")
            repo.write_sized_file("AGENTS.md", 300, prefix="SUBPROCESS_SECRET_2 ")
            repo.commit("grow agents")

            proc_cmp = run_cli_subprocess(
                [
                    "compare",
                    "--repo",
                    str(repo.path),
                    "--base",
                    "main",
                    "--head",
                    "feat",
                    "--budget",
                    "200",
                    "--format",
                    "text",
                ]
            )
            self.assertEqual(proc_cmp.returncode, 1, proc_cmp.stderr)
            self.assertIn("src/app.py", proc_cmp.stdout)
            self.assertNotIn("SUBPROCESS_SECRET_2", proc_cmp.stdout)

            proc_cmp_json = run_cli_subprocess(
                [
                    "compare",
                    "--repo",
                    str(repo.path),
                    "--base",
                    "main",
                    "--head",
                    "feat",
                    "--budget",
                    "200",
                    "--format",
                    "json",
                ]
            )
            self.assertEqual(proc_cmp_json.returncode, 1, proc_cmp_json.stderr)
            cmp_data = parse_json_output(proc_cmp_json.stdout)
            self.assertEqual(cmp_data["status"], "budget_issue")
            self.assertNotIn("SUBPROCESS_SECRET_2", proc_cmp_json.stdout)

            # Invalid path via subprocess -> exit 2
            proc_err = run_cli_subprocess(
                ["check", "--repo", str(repo.path), "--path", "../evil"]
            )
            self.assertEqual(proc_err.returncode, 2)
            self.assertTrue(proc_err.stderr.strip())


if __name__ == "__main__":
    unittest.main()
