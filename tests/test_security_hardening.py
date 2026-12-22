"""Security hardening regression tests for agent-context-budget."""

from __future__ import annotations

import io
import os
import re
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_context_budget import formatters, git_tree, model
from tests.helpers import FakePopen, REPO_ROOT, TempGitRepo, call_cli_main, parse_json_output, remove_tree


class TestTrustedGitExecutable(unittest.TestCase):
    """Verify resolve_git_executable blocks CWD, relative PATH, non-.exe, and UNC paths."""

    def test_ignores_cwd_and_relative_path_entries(self) -> None:
        temp_root = Path(tempfile.mkdtemp(prefix="acb_pathtest_"))
        try:
            cwd_dir = temp_root / "cwd"
            rel_dir = temp_root / "relbin"
            abs_dir = temp_root / "absbin"
            cwd_dir.mkdir()
            rel_dir.mkdir()
            abs_dir.mkdir()

            exe_name = "git.exe" if os.name == "nt" else "git"
            for d in (cwd_dir, rel_dir, abs_dir):
                target = d / exe_name
                target.write_bytes(b"fake")
                if os.name != "nt":
                    os.chmod(target, 0o755)
            # Also plant .bat/.cmd in CWD and abs_dir
            (cwd_dir / "git.bat").write_bytes(b"@echo evil\r\n")
            (cwd_dir / "git.cmd").write_bytes(b"@echo evil\r\n")

            old_cwd = os.getcwd()
            try:
                os.chdir(cwd_dir)
                env = {"PATH": os.pathsep.join([".", "relbin", str(abs_dir)])}
                resolved = git_tree.resolve_git_executable(env)
                self.assertEqual(Path(resolved).resolve(), (abs_dir / exe_name).resolve())
            finally:
                os.chdir(old_cwd)
        finally:
            remove_tree(temp_root)

    def test_windows_rejects_non_exe_and_unc_path_entries(self) -> None:
        temp_root = Path(tempfile.mkdtemp(prefix="acb_winpath_"))
        try:
            bad_dir = temp_root / "bad"
            bad_dir.mkdir()
            (bad_dir / "git.bat").write_bytes(b"@echo bad\r\n")
            (bad_dir / "git.cmd").write_bytes(b"@echo bad\r\n")
            (bad_dir / "git").write_bytes(b"noext")

            with patch.object(git_tree.os, "name", "nt"):
                with patch.object(git_tree.os, "pathsep", ";"):
                    with self.assertRaises(git_tree.GitError):
                        git_tree.resolve_git_executable({"PATH": rf"\\server\share;{bad_dir}"})
        finally:
            remove_tree(temp_root)

    def test_missing_git_in_path_fails_closed(self) -> None:
        temp_root = Path(tempfile.mkdtemp(prefix="acb_empty_path_"))
        try:
            with self.assertRaises(git_tree.GitError):
                git_tree.resolve_git_executable({"PATH": str(temp_root)})
            with self.assertRaises(git_tree.GitError):
                git_tree.resolve_git_executable({"PATH": ""})
        finally:
            remove_tree(temp_root)


class TestEnvSanitizationAndReplaceRefs(unittest.TestCase):
    """Verify complete GIT_*/GCM_*/SSH_ASKPASS stripping and --no-replace-objects."""

    def test_sanitized_git_env_strips_all_git_trace_gcm_and_askpass(self) -> None:
        poisoned = {
            "PATH": os.environ.get("PATH", ""),
            "GIT_TRACE": "/tmp/t1",
            "GIT_TRACE2": "/tmp/t2",
            "GIT_TRACE2_EVENT": "/tmp/t3",
            "GIT_TRACE_PACKET": "1",
            "git_trace_setup": "1",
            "GIT_DIR": "/bad/dir",
            "git_work_tree": "/bad/wt",
            "GIT_CONFIG_PARAMETERS": "'core.bare=true'",
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "user.name",
            "GIT_CONFIG_VALUE_0": "Evil",
            "GIT_REPLACE_REF_BASE": "refs/evil/",
            "GIT_ALLOW_PROTOCOL": "ext",
            "SSH_ASKPASS": "/bad/askpass",
            "SSH_ASKPASS_REQUIRE": "force",
            "GCM_PROVIDER": "generic",
        }
        cleaned = git_tree._sanitized_git_env(poisoned)
        for key in poisoned:
            if key not in ("PATH", "GIT_ALLOW_PROTOCOL"):
                self.assertNotIn(key, cleaned)
        self.assertEqual(cleaned["GIT_TERMINAL_PROMPT"], "0")
        self.assertEqual(cleaned["GCM_INTERACTIVE"], "never")
        self.assertEqual(cleaned["GIT_CONFIG_NOSYSTEM"], "1")
        self.assertEqual(cleaned["GIT_CONFIG_GLOBAL"], os.devnull)
        self.assertEqual(cleaned["GIT_NO_REPLACE_OBJECTS"], "1")
        self.assertEqual(cleaned["GIT_ALLOW_PROTOCOL"], "")

    def test_git_trace_env_does_not_create_trace_files(self) -> None:
        with TempGitRepo() as repo:
            repo.write_sized_file("AGENTS.md", 50)
            repo.write_text("app.py", "pass\n")
            repo.commit("init")

            trace_dir = Path(tempfile.mkdtemp(prefix="acb_trace_"))
            try:
                trace1 = trace_dir / "trace1.log"
                trace2 = trace_dir / "trace2.log"
                with patch.dict(
                    os.environ,
                    {"GIT_TRACE": str(trace1), "GIT_TRACE2_EVENT": str(trace2)},
                    clear=False,
                ):
                    code, _out, err = call_cli_main(
                        ["check", "--repo", str(repo.path), "--path", "app.py"]
                    )
                    self.assertEqual(code, 0, err)
                self.assertFalse(trace1.exists())
                self.assertFalse(trace2.exists())
            finally:
                remove_tree(trace_dir)

    def test_git_replace_refs_are_ignored(self) -> None:
        with TempGitRepo() as repo:
            repo.write_sized_file("AGENTS.md", 100)
            repo.write_text("app.py", "pass\n")
            repo.commit("init")

            orig_oid = repo.rev_parse("HEAD:AGENTS.md")
            big_oid = (
                repo.git("hash-object", "-w", "--stdin", input_bytes=b"B" * 500)
                .stdout.decode("ascii")
                .strip()
            )
            repo.git("replace", orig_oid, big_oid)

            code, stdout, stderr = call_cli_main(
                [
                    "check",
                    "--repo",
                    str(repo.path),
                    "--budget",
                    "200",
                    "--path",
                    "app.py",
                    "--format",
                    "json",
                ]
            )
            self.assertEqual(code, 0, stderr)
            data = parse_json_output(stdout)
            self.assertEqual(data["results"][0]["total_bytes"], 100)


class TestMalformedMetadataAndBounds(unittest.TestCase):
    """Verify strict ls-tree metadata validation, resource bounds, and sanitized errors."""

    def test_malformed_ls_tree_records_fail_closed(self) -> None:
        valid_oid = "a" * 40
        bad_payloads = [
            # Invalid mode
            f"100666 blob {valid_oid}      10\tAGENTS.md\0".encode("ascii"),
            # Mismatched mode/type pairs
            f"100644 commit {valid_oid}      10\tAGENTS.md\0".encode("ascii"),
            f"160000 blob {valid_oid}       -\tsubmod\0".encode("ascii"),
            f"120000 tree {valid_oid}       -\tlink\0".encode("ascii"),
            # Invalid OID (uppercase / short)
            f"100644 blob {'A' * 40}      10\tAGENTS.md\0".encode("ascii"),
            f"100644 blob {'a' * 39}      10\tAGENTS.md\0".encode("ascii"),
            # Duplicate paths
            (
                f"100644 blob {valid_oid}      10\tAGENTS.md\0"
                f"100644 blob {valid_oid}      20\tAGENTS.md\0"
            ).encode("ascii"),
            # Missing trailing NUL terminator (truncated output)
            f"100644 blob {valid_oid}      10\tAGENTS.md".encode("ascii"),
            # Path with '..' segment
            f"100644 blob {valid_oid}      10\ta/../AGENTS.md\0".encode("ascii"),
            # Path exceeding MAX_PATH_BYTES
            f"100644 blob {valid_oid}      10\t{'a' * (git_tree.MAX_PATH_BYTES + 1)}\0".encode("ascii"),
            # Path exceeding MAX_PATH_DEPTH
            f"100644 blob {valid_oid}      10\t{'d/' * (git_tree.MAX_PATH_DEPTH + 1)}f\0".encode("ascii"),
        ]
        with TempGitRepo() as repo:
            for payload in bad_payloads:
                with self.subTest(payload=payload[:60]):
                    with patch(
                        "agent_context_budget.git_tree.subprocess.Popen",
                        side_effect=[
                            FakePopen(stdout=f"{valid_oid}\n".encode("ascii")),
                            FakePopen(stdout=payload),
                        ],
                    ):
                        code, _out, err = call_cli_main(["check", "--repo", str(repo.path)])
                        self.assertEqual(code, 2)
                        self.assertTrue(err.strip())

    def test_timeout_and_stdout_overflow_fail_closed(self) -> None:
        valid_oid = "a" * 40
        with TempGitRepo() as repo:
            # 1. Timeout
            hanging = FakePopen(hang=True)
            with patch("agent_context_budget.git_tree.subprocess.Popen", return_value=hanging):
                code, _out, err = call_cli_main(["check", "--repo", str(repo.path)])
                self.assertEqual(code, 2)
                self.assertTrue(hanging.killed)
                self.assertIn("timed out", err.lower())

            # 2. Stdout overflow (patched to 128 bytes)
            oversized = f"100644 blob {valid_oid}      10\t{'x' * 200}\0".encode("ascii")
            overflow_proc = FakePopen(stdout=oversized)
            with patch.object(git_tree, "MAX_GIT_STDOUT_BYTES", 128):
                with patch(
                    "agent_context_budget.git_tree.subprocess.Popen",
                    side_effect=[
                        FakePopen(stdout=f"{valid_oid}\n".encode("ascii")),
                        overflow_proc,
                    ],
                ):
                    code, _out, err = call_cli_main(["check", "--repo", str(repo.path)])
                    self.assertEqual(code, 2)
                    self.assertTrue(overflow_proc.killed)
                    self.assertIn("exceeded maximum", err.lower())

    def test_fail_closed_pipe_readers_and_bufsize_zero(self) -> None:
        valid_oid = "a" * 40
        with TempGitRepo() as repo:
            # 1. Verify bufsize=0 is passed to subprocess.Popen
            seen_bufsizes: list[int | None] = []
            real_popen = subprocess.Popen

            def spy_bufsize(cmd, **kwargs):
                seen_bufsizes.append(kwargs.get("bufsize"))
                return real_popen(cmd, **kwargs)

            repo.write_text("app.py", "pass\n")
            repo.commit("init")
            with patch("agent_context_budget.git_tree.subprocess.Popen", side_effect=spy_bufsize):
                code, _out, err = call_cli_main(["check", "--repo", str(repo.path), "--path", "app.py"])
                self.assertEqual(code, 0, err)
            self.assertTrue(seen_bufsizes)
            self.assertTrue(all(b == 0 for b in seen_bufsizes), f"Expected bufsize=0, got {seen_bufsizes}")

            # 2. stderr overflow with exit 0 -> exit 2, kills proc
            err_overflow_proc = FakePopen(returncode=0, stderr=b"E" * 200)
            with patch.object(git_tree, "MAX_GIT_STDERR_BYTES", 128):
                with patch(
                    "agent_context_budget.git_tree.subprocess.Popen",
                    return_value=err_overflow_proc,
                ):
                    code, _out, err = call_cli_main(["check", "--repo", str(repo.path)])
                    self.assertEqual(code, 2)
                    self.assertTrue(err_overflow_proc.killed)
                    self.assertIn("error output exceeded maximum", err.lower())

            # 3. stdout read raising OSError with exit 0 -> exit 2, kills proc
            out_err_proc = FakePopen(returncode=0, stdout_error="broken pipe")
            with patch("agent_context_budget.git_tree.subprocess.Popen", return_value=out_err_proc):
                code, _out, err = call_cli_main(["check", "--repo", str(repo.path)])
                self.assertEqual(code, 2)
                self.assertTrue(out_err_proc.killed)

            # 4. stderr read raising OSError with exit 0 -> exit 2, kills proc
            err_err_proc = FakePopen(returncode=0, stdout=f"{valid_oid}\n".encode("ascii"), stderr_error="io fail")
            with patch("agent_context_budget.git_tree.subprocess.Popen", return_value=err_err_proc):
                code, _out, err = call_cli_main(["check", "--repo", str(repo.path)])
                self.assertEqual(code, 2)
                self.assertTrue(err_err_proc.killed)

            # 5. Unfinished / blocked reader thread with exit 0 -> exit 2, kills proc, does NOT close live pipe
            block_ev = threading.Event()
            blocked_proc = FakePopen(returncode=0, stdout_block_event=block_ev)
            try:
                with patch("agent_context_budget.git_tree.subprocess.Popen", return_value=blocked_proc):
                    code, _out, err = call_cli_main(["check", "--repo", str(repo.path)])
                    self.assertEqual(code, 2)
                    self.assertTrue(blocked_proc.killed)
                    self.assertFalse(blocked_proc.stdout.closed)
                    self.assertIn("did not terminate cleanly", err.lower())
            finally:
                block_ev.set()

    def test_ref_length_surrogate_and_fullmatch_oid(self) -> None:
        with TempGitRepo() as repo:
            # Ref exceeding MAX_REF_BYTES -> exit 2
            long_ref = "a" * (git_tree.MAX_REF_BYTES + 1)
            code_len, _out_len, err_len = call_cli_main(
                ["check", "--repo", str(repo.path), "--ref", long_ref]
            )
            self.assertEqual(code_len, 2)
            self.assertTrue(err_len.strip())

            # Ref with lone Unicode surrogate -> exit 2 (ValidationError)
            code_sur_ref, _out_sr, err_sr = call_cli_main(
                ["check", "--repo", str(repo.path), "--ref", "HEAD\ud800"]
            )
            self.assertEqual(code_sur_ref, 2)
            self.assertTrue(err_sr.strip())

            # Path with lone high surrogate -> exit 2 (ValidationError)
            code_sur_path, _out_sp, err_sp = call_cli_main(
                ["check", "--repo", str(repo.path), "--path", "src/\ud800.py"]
            )
            self.assertEqual(code_sur_path, 2)
            self.assertTrue(err_sp.strip())

            # OID with trailing newline -> GitError (proves fullmatch, not match)
            with self.assertRaises(git_tree.GitError):
                git_tree._validate_oid(("a" * 40) + "\n")

    def test_input_and_preflight_allocation_bounds(self) -> None:
        valid_oid = "a" * 40
        with TempGitRepo() as repo:
            repo.write_text("a.py", "pass\n")
            repo.commit("init")

            # 1. MAX_RAW_PATHS and MAX_TOTAL_INPUT_PATH_BYTES fail BEFORE spawning Git
            with patch.object(model, "MAX_RAW_PATHS", 5):
                with patch("agent_context_budget.git_tree.subprocess.Popen") as mock_popen:
                    args = ["check", "--repo", str(repo.path)]
                    for i in range(6):
                        args.extend(["--path", f"f{i}.py"])
                    code, _out, err = call_cli_main(args)
                    self.assertEqual(code, 2)
                    self.assertTrue(err.strip())
                    mock_popen.assert_not_called()

            with patch.object(model, "MAX_TOTAL_INPUT_PATH_BYTES", 200):
                with patch("agent_context_budget.git_tree.subprocess.Popen") as mock_popen:
                    code, _out, err = call_cli_main(
                        [
                            "compare",
                            "--repo",
                            str(repo.path),
                            "--base",
                            "main",
                            "--head",
                            "main",
                            "--path",
                            "x" * 250,
                        ]
                    )
                    self.assertEqual(code, 2)
                    self.assertTrue(err.strip())
                    mock_popen.assert_not_called()

            # 2. Tree directory count bound (> MAX_TREE_DIRS)
            six_dirs = b"".join(
                f"100644 blob {valid_oid}      10\td{i}/f.py\0".encode("ascii") for i in range(6)
            )
            with patch.object(model, "MAX_TREE_DIRS", 5):
                with patch(
                    "agent_context_budget.git_tree.subprocess.Popen",
                    side_effect=[
                        FakePopen(stdout=f"{valid_oid}\n".encode("ascii")),
                        FakePopen(stdout=six_dirs),
                    ],
                ):
                    code, _out, err = call_cli_main(["check", "--repo", str(repo.path)])
                    self.assertEqual(code, 2)
                    self.assertIn("directory count", err.lower())

            # 3. Preflight ancestor slots & prefix bytes fail BEFORE evaluate_path_in_tree
            deep_path = "/".join(["seg"] * 20) + "/file.py"
            with patch.object(model, "MAX_REPORT_ANCESTOR_SLOTS", 10):
                with patch(
                    "agent_context_budget.model.evaluate_path_in_tree",
                    wraps=model.evaluate_path_in_tree,
                ) as spy_eval:
                    code, _out, err = call_cli_main(
                        ["check", "--repo", str(repo.path), "--path", deep_path]
                    )
                    self.assertEqual(code, 2)
                    self.assertEqual(spy_eval.call_count, 0)
                    self.assertTrue(err.strip())

            # 4. Real default MAX_REPORT_PREFIX_BYTES (16 MiB) in compare with ~80 deep 4000-byte paths
            # Each path has ~62 segments of ~63 chars (~4000 bytes total); prefix_bytes per scope ~125 KiB;
            # across base + head = ~250 KiB per path; 80 paths = ~20 MiB > 16 MiB.
            seg = "x" * 62
            deep_4k_paths = [
                f"p{i:03d}/" + "/".join([seg] * 60) + "/f.py" for i in range(80)
            ]
            cmp_args = [
                "compare",
                "--repo",
                str(repo.path),
                "--base",
                "main",
                "--head",
                "main",
            ]
            for p in deep_4k_paths:
                cmp_args.extend(["--path", p])
            with patch(
                "agent_context_budget.model.evaluate_path_in_tree",
                wraps=model.evaluate_path_in_tree,
            ) as spy_eval:
                code, _out, err = call_cli_main(cmp_args)
                self.assertEqual(code, 2)
                self.assertEqual(spy_eval.call_count, 0)
                self.assertIn("ancestor allocation exceeds maximum", err.lower())

    def test_unexpected_reader_exceptions_fail_closed(self) -> None:
        valid_oid = "a" * 40
        one_record = f"100644 blob {valid_oid}      10\tAGENTS.md\0".encode("ascii")
        with TempGitRepo() as repo:
            # 1. stdout returns 1 valid record then raises ValueError while proc exits 0
            bad_out_proc = FakePopen(
                returncode=0,
                stdout=one_record,
                stdout_after_first_error=ValueError("unexpected reader error"),
            )
            with patch(
                "agent_context_budget.git_tree.subprocess.Popen",
                side_effect=[
                    FakePopen(stdout=f"{valid_oid}\n".encode("ascii")),
                    bad_out_proc,
                ],
            ):
                code, out, err = call_cli_main(["check", "--repo", str(repo.path)])
                self.assertEqual(code, 2)
                self.assertTrue(bad_out_proc.killed)
                self.assertEqual(out, "")
                self.assertNotIn("unexpected reader error", err)
                self.assertTrue(err.strip())

            # 2. stderr returns 1 chunk then raises ValueError while proc exits 0
            bad_err_proc = FakePopen(
                returncode=0,
                stdout=f"{valid_oid}\n".encode("ascii"),
                stderr=b"some warning\n",
                stderr_after_first_error=ValueError("unexpected stderr error"),
            )
            with patch(
                "agent_context_budget.git_tree.subprocess.Popen",
                return_value=bad_err_proc,
            ):
                code2, out2, err2 = call_cli_main(["check", "--repo", str(repo.path)])
                self.assertEqual(code2, 2)
                self.assertTrue(bad_err_proc.killed)
                self.assertEqual(out2, "")
                self.assertNotIn("unexpected stderr error", err2)
                self.assertTrue(err2.strip())

    def test_per_tree_directory_prefix_byte_cap(self) -> None:
        valid_oid = "a" * 40
        entry = lambda p: git_tree.TreeEntry("100644", "blob", valid_oid, 10, p)

        with patch.object(model, "MAX_TREE_DIR_PREFIX_BYTES", 15):
            # Exact-limit acceptance: "." (1B) + "aaaa" (4B) + "aaaa/bbbbb" (10B) = 15B
            dirs_exact = model.collect_tree_dirs({"aaaa/bbbbb/f1.py": entry("aaaa/bbbbb/f1.py")})
            self.assertEqual(dirs_exact, {".", "aaaa", "aaaa/bbbbb"})

            # Shared-prefix deduplication: multiple files sharing same prefixes still = 15B
            dirs_shared = model.collect_tree_dirs(
                {
                    "aaaa/bbbbb/f1.py": entry("aaaa/bbbbb/f1.py"),
                    "aaaa/bbbbb/f2.py": entry("aaaa/bbbbb/f2.py"),
                    "aaaa/bbbbb/f3.py": entry("aaaa/bbbbb/f3.py"),
                }
            )
            self.assertEqual(dirs_shared, {".", "aaaa", "aaaa/bbbbb"})

            # One-over rejection: "." (1B) + "aaaa" (4B) + "aaaa/bbbbbb" (11B) = 16B > 15B
            with self.assertRaises(git_tree.GitError):
                model.collect_tree_dirs({"aaaa/bbbbbb/f1.py": entry("aaaa/bbbbbb/f1.py")})

        # Conservative Python Unicode bytes: "aaaa日" = 5 chars * 2B UCS-2 = 10B > UTF-8 7B
        self.assertEqual(model._conservative_unicode_bytes("aaaa日"), 10)
        with patch.object(model, "MAX_TREE_DIR_PREFIX_BYTES", 10):
            # "." (1B) + "aaaa日" (10B) = 11B > 10B -> GitError
            with self.assertRaises(git_tree.GitError):
                model.collect_tree_dirs({"aaaa日/f1.py": entry("aaaa日/f1.py")})

    def test_serialized_report_byte_ceiling_enforced_incrementally(self) -> None:
        with TempGitRepo() as repo:
            repo.write_sized_file("AGENTS.md", 50)
            repo.write_text("app.py", "pass\n")
            repo.commit("init")
            repo.checkout_new_branch("feat")
            repo.write_sized_file("AGENTS.md", 80)
            repo.commit("update")

            # Direct exact-limit vs 1-byte-over checks on format_json and format_text
            check_report = model.evaluate_check(str(repo.path), "HEAD", 32768, ["app.py"])
            full_json = formatters.format_json(check_report)
            exact_json_len = len(full_json.encode("utf-8"))
            self.assertEqual(formatters.format_json(check_report, max_bytes=exact_json_len), full_json)
            with self.assertRaises(git_tree.ValidationError):
                formatters.format_json(check_report, max_bytes=exact_json_len - 1)

            full_text = formatters.format_text(check_report)
            exact_text_len = len(full_text.encode("utf-8"))
            self.assertEqual(formatters.format_text(check_report, max_bytes=exact_text_len), full_text)
            with self.assertRaises(git_tree.ValidationError):
                formatters.format_text(check_report, max_bytes=exact_text_len - 1)

            # CLI check and compare in both json and text with small MAX_SERIALIZED_REPORT_BYTES -> exit 2, stdout == ""
            with patch.object(formatters, "MAX_SERIALIZED_REPORT_BYTES", 200):
                for argv in (
                    ["check", "--repo", str(repo.path), "--path", "app.py", "--format", "json"],
                    ["check", "--repo", str(repo.path), "--path", "app.py", "--format", "text"],
                    ["compare", "--repo", str(repo.path), "--base", "main", "--head", "feat", "--format", "json"],
                    ["compare", "--repo", str(repo.path), "--base", "main", "--head", "feat", "--format", "text"],
                ):
                    code, out, err = call_cli_main(argv)
                    self.assertEqual(code, 2, f"Expected exit 2 for {argv}, got {code}")
                    self.assertEqual(out, "", f"Expected empty stdout for {argv}")
                    self.assertIn("exceeds maximum", err.lower())

    def test_record_limit_and_report_target_limit_and_path_bounds(self) -> None:
        valid_oid = "a" * 40
        with TempGitRepo() as repo:
            repo.write_text("a.py", "pass\n")
            repo.commit("init")
            # 1. Record limit (> MAX_TREE_ENTRIES patched to 5)
            six_entries = b"".join(
                f"100644 blob {valid_oid}      10\tf{i}.py\0".encode("ascii") for i in range(6)
            )
            with patch.object(git_tree, "MAX_TREE_ENTRIES", 5):
                with patch(
                    "agent_context_budget.git_tree.subprocess.Popen",
                    side_effect=[
                        FakePopen(stdout=f"{valid_oid}\n".encode("ascii")),
                        FakePopen(stdout=six_entries),
                    ],
                ):
                    code, _out, err = call_cli_main(["check", "--repo", str(repo.path)])
                    self.assertEqual(code, 2)
                    self.assertIn("maximum", err.lower())

            # 2. Report target count limit (> MAX_REPORT_TARGETS patched to 3) in check and compare
            with patch.object(model, "MAX_REPORT_TARGETS", 3):
                code_chk, _out_chk, err_chk = call_cli_main(
                    [
                        "check",
                        "--repo",
                        str(repo.path),
                        "--path",
                        "a.py",
                        "--path",
                        "b.py",
                        "--path",
                        "c.py",
                        "--path",
                        "d.py",
                    ]
                )
                self.assertEqual(code_chk, 2)
                self.assertIn("exceeds maximum", err_chk.lower())

                code_cmp, _out_cmp, err_cmp = call_cli_main(
                    [
                        "compare",
                        "--repo",
                        str(repo.path),
                        "--base",
                        "main",
                        "--head",
                        "main",
                        "--path",
                        "a.py",
                        "--path",
                        "b.py",
                        "--path",
                        "c.py",
                        "--path",
                        "d.py",
                    ]
                )
                self.assertEqual(code_cmp, 2)
                self.assertIn("exceeds maximum", err_cmp.lower())

            # 3. Path length and depth bounds on --path
            too_long = "a" * (git_tree.MAX_PATH_BYTES + 1)
            too_deep = "/".join(["d"] * (git_tree.MAX_PATH_DEPTH + 1))
            for bad in (too_long, too_deep):
                code_p, _out_p, err_p = call_cli_main(
                    ["check", "--repo", str(repo.path), "--path", bad]
                )
                self.assertEqual(code_p, 2)
                self.assertTrue(err_p.strip())

    def test_linear_is_dir_or_descendant_scale(self) -> None:
        dirs = {f"org/team_{i}/svc" for i in range(5000)}
        self.assertTrue(model._is_dir_or_descendant("org/team_4999/svc/sub/deep", dirs))
        self.assertFalse(model._is_dir_or_descendant("org/team_4999/svc2/sub", dirs))

    def test_no_stderr_secret_leakage_and_sanitized_argparse_errors(self) -> None:
        with TempGitRepo() as repo:
            secret_stderr = (
                b"\x1b[31mfatal: https://alice:TOP_SECRET_CRED_999@corp.internal/repo.git "
                b"api_token=SECRET_XYZ_777\x1b[0m\n"
            )
            with patch(
                "agent_context_budget.git_tree.subprocess.Popen",
                return_value=FakePopen(returncode=128, stderr=secret_stderr),
            ):
                code, out, err = call_cli_main(["check", "--repo", str(repo.path)])
                self.assertEqual(code, 2)
                self.assertEqual(out, "")
                for forbidden in (
                    "TOP_SECRET_CRED_999",
                    "SECRET_XYZ_777",
                    "corp.internal",
                    "\x1b",
                ):
                    self.assertNotIn(forbidden, err)
                    self.assertNotIn(forbidden, out)

            for bad_argv in (
                ["check", "--budget", "bad\x1b[31m\nFAKE\r\u202e"],
                ["check", "--\x1b[31mevil\u202e"],
            ):
                code_arg, _out_arg, err_arg = call_cli_main(bad_argv)
                self.assertEqual(code_arg, 2)
                for forbidden in ("\x1b", "\r", "\u202e"):
                    self.assertNotIn(forbidden, err_arg)
                self.assertEqual(len(err_arg.strip().splitlines()), 1)


class TestCiWorkflowSecurityPolicy(unittest.TestCase):
    """Static security policy checks on .github/workflows/ci.yml."""

    def test_ci_workflow_hardening_invariants(self) -> None:
        ci_path = REPO_ROOT / ".github" / "workflows" / "ci.yml"
        content = ci_path.read_text(encoding="utf-8")

        self.assertNotIn("pull_request_target", content)
        self.assertNotIn("${{ secrets.", content)
        self.assertRegex(content, r"(?m)^permissions:\s*\{\s*\}\s*$")
        self.assertRegex(content, r"(?m)^\s+permissions:\s*$")
        self.assertRegex(content, r"(?m)^\s+contents:\s*read\s*$")
        self.assertNotRegex(content, r"(?m)^\s+(contents|id-token|packages|actions):\s*write\b")
        self.assertIn("timeout-minutes:", content)
        self.assertIn("persist-credentials: false", content)
        self.assertIn("PIP_NO_INDEX", content)
        self.assertIn("--no-build-isolation", content)
        self.assertIn("--no-deps", content)

        uses_refs = re.findall(r"uses:\s*([^\s#]+)", content)
        self.assertGreaterEqual(len(uses_refs), 2)
        for ref in uses_refs:
            self.assertRegex(
                ref,
                r"^[^/@]+/[^/@]+@[0-9a-f]{40}$",
                f"GitHub Action must be pinned to a 40-char commit SHA: {ref}",
            )
        self.assertIn("actions/checkout@11d5960a326750d5838078e36cf38b85af677262", content)
        self.assertIn("actions/setup-python@a26af69be951a213d495a4c3e4e4022e16d87065", content)
        self.assertIn("--isolated", content)
        self.assertIn("--index-url", content)
        self.assertIn("https://pypi.org/simple", content)
        self.assertIn("--require-hashes", content)
        self.assertIn("--only-binary=:all:", content)
        self.assertIn("setuptools==84.2.1", content)
        self.assertIn("ca140b45d5325a9478f880e351484f62fef15f336462e449ca0c03c873d589c2", content)
        self.assertNotIn("find_spec(\"setuptools\")", content)
        self.assertNotIn("sys.exit(0)", content)


if __name__ == "__main__":
    unittest.main()
