"""Tests for the `check` command, scope resolution, overrides, and byte budgets."""

from __future__ import annotations

import json
import subprocess
import unittest
from unittest.mock import patch

from tests.helpers import TempGitRepo, call_cli_main, parse_json_output


class TestCheckCommand(unittest.TestCase):
    """Verify `check` behavior across nested scopes, overrides, budgets, and edge cases."""

    def test_nested_instructions_order_and_multiple_paths(self) -> None:
        with TempGitRepo() as repo:
            repo.write_sized_file("AGENTS.md", 100, prefix="ROOT_SENTINEL ")
            repo.write_sized_file("services/AGENTS.md", 200, prefix="SVC_SENTINEL ")
            repo.write_sized_file("services/billing/AGENTS.md", 300, prefix="BILLING_SENTINEL ")
            repo.write_text("services/billing/app.py", "print('hi')\n")
            repo.write_text("docs/guide.md", "# Guide\n")
            repo.commit("nested instructions")

            code, stdout, stderr = call_cli_main(
                [
                    "check",
                    "--repo",
                    str(repo.path),
                    "--ref",
                    "HEAD",
                    "--budget",
                    "1000",
                    "--path",
                    "services/billing/app.py",
                    "--path",
                    "docs/guide.md",
                    "--format",
                    "json",
                ]
            )
            self.assertEqual(code, 0, stderr)
            self.assertEqual(stderr, "")
            data = parse_json_output(stdout)
            self.assertEqual(data["command"], "check")
            self.assertEqual(data["status"], "ok")
            self.assertEqual(data["exit_code"], 0)
            self.assertEqual(len(data["results"]), 2)

            billing_res = data["results"][0]
            self.assertEqual(billing_res["path"], "services/billing/app.py")
            self.assertEqual(billing_res["scope_dir"], "services/billing")
            self.assertEqual(billing_res["ancestor_dirs"], [".", "services", "services/billing"])
            self.assertEqual(billing_res["total_bytes"], 600)
            self.assertEqual(billing_res["included_bytes"], 600)
            self.assertEqual(billing_res["truncated_bytes"], 0)
            self.assertEqual(billing_res["skipped_bytes"], 0)
            self.assertEqual(billing_res["remaining_bytes"], 400)
            self.assertFalse(billing_res["over_budget"])
            self.assertEqual(
                [inst["path"] for inst in billing_res["instructions"]],
                ["AGENTS.md", "services/AGENTS.md", "services/billing/AGENTS.md"],
            )

            docs_res = data["results"][1]
            self.assertEqual(docs_res["path"], "docs/guide.md")
            self.assertEqual(docs_res["scope_dir"], "docs")
            self.assertEqual(docs_res["ancestor_dirs"], [".", "docs"])
            self.assertEqual(docs_res["total_bytes"], 100)
            self.assertEqual(
                [inst["path"] for inst in docs_res["instructions"]],
                ["AGENTS.md"],
            )

    def test_directory_vs_file_targets_and_root_dot(self) -> None:
        with TempGitRepo() as repo:
            repo.write_sized_file("AGENTS.md", 50)
            repo.write_sized_file("pkg/AGENTS.md", 75)
            repo.write_text("pkg/mod.py", "x = 1\n")
            repo.commit("dir vs file")

            code, stdout, stderr = call_cli_main(
                [
                    "check",
                    "--repo",
                    str(repo.path),
                    "--budget",
                    "500",
                    "--path",
                    ".",
                    "--path",
                    "pkg",
                    "--path",
                    "pkg/",
                    "--path",
                    "pkg/mod.py",
                    "--format",
                    "json",
                ]
            )
            self.assertEqual(code, 0, stderr)
            data = parse_json_output(stdout)
            results_by_path = {r["path"]: r for r in data["results"]}

            self.assertEqual(results_by_path["."]["scope_dir"], ".")
            self.assertEqual(results_by_path["."]["ancestor_dirs"], ["."])
            self.assertEqual(results_by_path["."]["total_bytes"], 50)

            self.assertEqual(results_by_path["pkg"]["scope_dir"], "pkg")
            self.assertEqual(results_by_path["pkg"]["ancestor_dirs"], [".", "pkg"])
            self.assertEqual(results_by_path["pkg"]["total_bytes"], 125)

            self.assertEqual(results_by_path["pkg/mod.py"]["scope_dir"], "pkg")
            self.assertEqual(results_by_path["pkg/mod.py"]["total_bytes"], 125)

    def test_budget_exact_fit_truncation_and_skipping_invariants(self) -> None:
        with TempGitRepo() as repo:
            repo.write_sized_file("AGENTS.md", 100)
            repo.write_sized_file("a/AGENTS.md", 150)
            repo.write_sized_file("a/b/AGENTS.md", 200)
            repo.write_text("a/b/main.py", "pass\n")
            repo.commit("three levels")

            # Exact fit: 100 + 150 + 200 = 450 -> exit 0
            code, stdout, stderr = call_cli_main(
                [
                    "check",
                    "--repo",
                    str(repo.path),
                    "--budget",
                    "450",
                    "--path",
                    "a/b/main.py",
                    "--format",
                    "json",
                ]
            )
            self.assertEqual(code, 0, stderr)
            exact = parse_json_output(stdout)["results"][0]
            self.assertEqual(exact["total_bytes"], 450)
            self.assertEqual(exact["included_bytes"], 450)
            self.assertEqual(exact["truncated_bytes"], 0)
            self.assertEqual(exact["skipped_bytes"], 0)
            self.assertEqual(exact["remaining_bytes"], 0)
            self.assertFalse(exact["over_budget"])

            # Single-file truncation: budget 50 -> root (100) truncated to 50 included, 50 truncated; others skipped
            code, stdout, _ = call_cli_main(
                [
                    "check",
                    "--repo",
                    str(repo.path),
                    "--budget",
                    "50",
                    "--path",
                    "a/b/main.py",
                    "--format",
                    "json",
                ]
            )
            self.assertEqual(code, 1)
            single = parse_json_output(stdout)["results"][0]
            self.assertEqual(single["total_bytes"], 450)
            self.assertEqual(single["included_bytes"], 50)
            self.assertEqual(single["truncated_bytes"], 50)
            self.assertEqual(single["skipped_bytes"], 350)
            self.assertEqual(
                single["total_bytes"],
                single["included_bytes"] + single["truncated_bytes"] + single["skipped_bytes"],
            )
            self.assertTrue(single["over_budget"])

            # Multi-file: budget 180 -> file 1 (100) included, file 2 (150) truncated (80 in, 70 trunc), file 3 (200) skipped
            code, stdout, _ = call_cli_main(
                [
                    "check",
                    "--repo",
                    str(repo.path),
                    "--budget",
                    "180",
                    "--path",
                    "a/b/main.py",
                    "--format",
                    "json",
                ]
            )
            self.assertEqual(code, 1)
            data = parse_json_output(stdout)
            self.assertEqual(data["status"], "budget_issue")
            self.assertEqual(data["exit_code"], 1)
            res = data["results"][0]
            self.assertEqual(res["total_bytes"], 450)
            self.assertEqual(res["included_bytes"], 180)
            self.assertEqual(res["truncated_bytes"], 70)
            self.assertEqual(res["skipped_bytes"], 200)
            self.assertEqual(res["remaining_bytes"], 0)
            self.assertTrue(res["over_budget"])
            self.assertEqual(
                res["total_bytes"],
                res["included_bytes"] + res["truncated_bytes"] + res["skipped_bytes"],
            )
            statuses = [inst.get("status") for inst in res["instructions"]]
            self.assertEqual(statuses, ["included", "truncated", "skipped"])

    def test_override_and_empty_file_rules(self) -> None:
        with TempGitRepo() as repo:
            # Root: nonempty AGENTS.override.md overrides AGENTS.md
            repo.write_sized_file("AGENTS.md", 500)
            repo.write_sized_file("AGENTS.override.md", 120)
            # Subdir a: empty AGENTS.override.md falls back to nonempty AGENTS.md
            repo.write_sized_file("a/AGENTS.override.md", 0)
            repo.write_sized_file("a/AGENTS.md", 80)
            # Subdir a/b: empty AGENTS.md is ignored (0 bytes)
            repo.write_sized_file("a/b/AGENTS.md", 0)
            repo.write_text("a/b/file.txt", "hello\n")
            repo.commit("override and empty tests")

            code, stdout, stderr = call_cli_main(
                [
                    "check",
                    "--repo",
                    str(repo.path),
                    "--budget",
                    "250",
                    "--path",
                    "a/b/file.txt",
                    "--format",
                    "json",
                ]
            )
            self.assertEqual(code, 0, stderr)
            res = parse_json_output(stdout)["results"][0]
            self.assertEqual(res["total_bytes"], 200)
            selected_paths = [inst["path"] for inst in res["instructions"]]
            self.assertEqual(selected_paths, ["AGENTS.override.md", "a/AGENTS.md"])

    def test_unicode_and_spaces_in_paths(self) -> None:
        with TempGitRepo() as repo:
            repo.write_sized_file("space dir/AGENTS.md", 60)
            repo.write_sized_file("docs/café notes/AGENTS.md", 90)
            repo.write_text("docs/café notes/résumé file.py", "print('café')\n")
            repo.write_sized_file("日本語/AGENTS.md", 70)
            repo.write_text("日本語/サブ/main.py", "print('jp')\n")
            repo.commit("unicode and spaces")

            for fmt in ("json", "text"):
                code, stdout, stderr = call_cli_main(
                    [
                        "check",
                        "--repo",
                        str(repo.path),
                        "--budget",
                        "500",
                        "--path",
                        "space dir/",
                        "--path",
                        "docs/café notes/résumé file.py",
                        "--path",
                        "日本語/サブ/main.py",
                        "--format",
                        fmt,
                    ]
                )
                self.assertEqual(code, 0, stderr)
                if fmt == "json":
                    data = parse_json_output(stdout)
                    paths = [r["path"] for r in data["results"]]
                    self.assertIn("docs/café notes/résumé file.py", paths)
                    self.assertIn("日本語/サブ/main.py", paths)
                else:
                    self.assertIn("docs/café notes/résumé file.py", stdout)
                    self.assertIn("日本語/サブ/main.py", stdout)

    def test_symlinks_and_submodules_are_ignored(self) -> None:
        with TempGitRepo() as repo:
            repo.write_sized_file("real_instructions.md", 300)
            repo.write_text("src/app.py", "x = 1\n")
            repo.commit("base")

            # Add symlink named AGENTS.md at root and AGENTS.override.md in src/
            repo.add_symlink_entry("AGENTS.md", "real_instructions.md")
            repo.add_symlink_entry("src/AGENTS.override.md", "../real_instructions.md")
            # Add submodule (160000) containing a path
            dummy_oid = "1111111111111111111111111111111111111111"
            repo.add_submodule_entry("vendor/submod", dummy_oid)
            repo.commit("add symlinks and submodule")

            code, stdout, stderr = call_cli_main(
                [
                    "check",
                    "--repo",
                    str(repo.path),
                    "--budget",
                    "100",
                    "--path",
                    "src/app.py",
                    "--path",
                    "vendor/submod",
                    "--format",
                    "json",
                ]
            )
            self.assertEqual(code, 0, stderr)
            data = parse_json_output(stdout)
            self.assertFalse(data["model"]["follows_symlinks"])
            self.assertFalse(data["model"]["follows_submodules"])

            src_res = data["results"][0]
            self.assertEqual(src_res["total_bytes"], 0)
            self.assertEqual(src_res["instructions"], [])
            ignored_paths = [entry["path"] for entry in src_res["ignored_entries"]]
            self.assertIn("AGENTS.md", ignored_paths)
            self.assertIn("src/AGENTS.override.md", ignored_paths)

    def test_no_file_content_leaks_and_conservative_caveats(self) -> None:
        sentinel_a = "SECRET_SENTINEL_DO_NOT_LEAK_12345"
        sentinel_b = "ANOTHER_PRIVATE_TOKEN_98765"
        with TempGitRepo() as repo:
            repo.write_text("AGENTS.md", f"# Instructions\n{sentinel_a}\n")
            repo.write_text("app/AGENTS.override.md", f"# Override\n{sentinel_b}\n")
            repo.write_text("app/main.py", "print('ok')\n")
            repo.commit("sentinel commit")

            for fmt in ("json", "text"):
                code, stdout, stderr = call_cli_main(
                    [
                        "check",
                        "--repo",
                        str(repo.path),
                        "--budget",
                        "20",
                        "--path",
                        "app/main.py",
                        "--format",
                        fmt,
                    ]
                )
                self.assertEqual(code, 1, stderr)
                self.assertNotIn(sentinel_a, stdout)
                self.assertNotIn(sentinel_b, stdout)
                self.assertNotIn(sentinel_a, stderr)
                self.assertNotIn(sentinel_b, stderr)

                if fmt == "json":
                    data = parse_json_output(stdout)
                    model = data["model"]
                    self.assertTrue(model["metadata_only"])
                    self.assertFalse(model["reads_file_contents"])
                    self.assertFalse(model["follows_symlinks"])
                    self.assertFalse(model["follows_submodules"])
                    self.assertIsInstance(model["caveats"], list)
                    self.assertGreaterEqual(len(model["caveats"]), 1)
                else:
                    self.assertIn("Model Notes:", stdout)

    def test_nested_repo_dir_produces_identical_output(self) -> None:
        with TempGitRepo() as repo:
            repo.write_sized_file("AGENTS.md", 100)
            repo.write_sized_file("nested/AGENTS.md", 150)
            repo.write_sized_file("nested/subdir/AGENTS.md", 50)
            repo.write_text("nested/subdir/app.py", "print('ok')\n")
            repo.commit("nested repo test")

            nested_dir = repo.path / "nested" / "subdir"
            for fmt in ("json", "text"):
                code_root, out_root, err_root = call_cli_main(
                    [
                        "check",
                        "--repo",
                        str(repo.path),
                        "--ref",
                        "HEAD",
                        "--budget",
                        "250",
                        "--path",
                        "nested/subdir/app.py",
                        "--format",
                        fmt,
                    ]
                )
                code_sub, out_sub, err_sub = call_cli_main(
                    [
                        "check",
                        "--repo",
                        str(nested_dir),
                        "--ref",
                        "HEAD",
                        "--budget",
                        "250",
                        "--path",
                        "nested/subdir/app.py",
                        "--format",
                        fmt,
                    ]
                )
                self.assertEqual(code_root, 1)
                self.assertEqual(code_sub, code_root)
                self.assertEqual(err_root, "")
                self.assertEqual(err_sub, "")
                self.assertEqual(out_sub, out_root)

    def test_safe_text_escaping_and_reversible_json_invalid_utf8(self) -> None:
        fake_oid = "a" * 40
        ctrl_path = "dir\x1b[31mred\x1b[0m\nFAKE\rCR\tTAB\x7f\u202e\u2028/AGENTS.md"
        unicode_path = "café/日本語/AGENTS.md"
        target_path = "café/日本語/app.py"
        bad_utf8_agents = b"bad/\xff\xfe/AGENTS.md"
        bad_utf8_app = b"bad/\xff\xfe/app.py"

        ls_tree_payload = b"".join(
            [
                f"100644 blob {fake_oid}      50\t{ctrl_path}\0".encode("utf-8"),
                f"100644 blob {fake_oid}      60\t{unicode_path}\0".encode("utf-8"),
                f"100644 blob {fake_oid}      10\t{target_path}\0".encode("utf-8"),
                f"100644 blob {fake_oid}      70\t".encode("ascii") + bad_utf8_agents + b"\0",
                f"100644 blob {fake_oid}      12\t".encode("ascii") + bad_utf8_app + b"\0",
            ]
        )

        def fake_run(cmd, **_kwargs):
            if "rev-parse" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout=f"{fake_oid}\n".encode("ascii"), stderr=b"")
            if "ls-tree" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout=ls_tree_payload, stderr=b"")
            raise AssertionError(f"Unexpected git command: {cmd}")

        with TempGitRepo() as repo:
            with patch("agent_context_budget.git_tree.subprocess.run", side_effect=fake_run):
                # 1. Control/bidi chars escaped in text, valid Unicode stays readable
                code_txt, out_txt, err_txt = call_cli_main(
                    [
                        "check",
                        "--repo",
                        str(repo.path),
                        "--path",
                        "café/日本語/app.py",
                        "--format",
                        "text",
                    ]
                )
                self.assertEqual(code_txt, 0, err_txt)
                self.assertIn("café/日本語/app.py", out_txt)

                # 2. Control/ESC chars in path are safely escaped in text output
                code_ctrl, out_ctrl, err_ctrl = call_cli_main(
                    [
                        "check",
                        "--repo",
                        str(repo.path),
                        "--path",
                        "dir\x1b[31mred\x1b[0m/app.py",
                        "--format",
                        "text",
                    ]
                )
                self.assertEqual(code_ctrl, 0, err_ctrl)
                self.assertNotIn("\x1b", out_ctrl)
                self.assertIn("\\x1b[31mred\\x1b[0m", out_ctrl)

                # 2. Invalid UTF-8 bytes in JSON output: pure ASCII, reversible via surrogateescape
                bad_utf8_str = bad_utf8_app.decode("utf-8", errors="surrogateescape")
                code_json, out_json, err_json = call_cli_main(
                    [
                        "check",
                        "--repo",
                        str(repo.path),
                        "--path",
                        bad_utf8_str,
                        "--format",
                        "json",
                    ]
                )
                self.assertEqual(code_json, 0, err_json)
                self.assertTrue(out_json.isascii())
                self.assertIn("\\udcff\\udcfe", out_json)
                parsed = json.loads(out_json)
                round_tripped = parsed["results"][0]["path"].encode("utf-8", errors="surrogateescape")
                self.assertEqual(round_tripped, bad_utf8_app)

                code_bad_txt, out_bad_txt, err_bad_txt = call_cli_main(
                    [
                        "check",
                        "--repo",
                        str(repo.path),
                        "--path",
                        bad_utf8_str,
                        "--format",
                        "text",
                    ]
                )
                self.assertEqual(code_bad_txt, 0, err_bad_txt)
                self.assertIn("\\udcff\\udcfe", out_bad_txt)
                # Ensure no raw surrogates remain in text output
                out_bad_txt.encode("utf-8", errors="strict")


if __name__ == "__main__":
    unittest.main()
