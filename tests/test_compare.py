"""Tests for the `compare` command, auto-selection, deletions, and regressions."""

from __future__ import annotations

import subprocess
import unittest
from unittest.mock import patch

from tests.helpers import TempGitRepo, call_cli_main, parse_json_output


class TestCompareCommand(unittest.TestCase):
    """Verify `compare` behavior across regressions, deletions, auto-selection, and security."""

    def test_auto_selection_impacted_unchanged_and_sibling_exclusion(self) -> None:
        with TempGitRepo() as repo:
            repo.write_sized_file("AGENTS.md", 100)
            repo.write_sized_file("services/api/AGENTS.md", 100)
            repo.write_text("services/api/server.py", "def serve(): pass\n")
            repo.write_text("services/api/v1/routes.py", "ROUTES = []\n")
            # Sibling with shared prefix `services/api` vs `services/api2` + unrelated `docs/`
            repo.write_text("services/api2/other.py", "x = 1\n")
            repo.write_text("docs/readme.md", "# Docs\n")
            base_oid = repo.commit("base commit")

            repo.checkout_new_branch("feature")
            # Modify services/api/AGENTS.md to push over budget 300 (100 + 250 = 350)
            repo.write_sized_file("services/api/AGENTS.md", 250)
            head_oid = repo.commit("grow api AGENTS.md")

            code, stdout, stderr = call_cli_main(
                [
                    "compare",
                    "--repo",
                    str(repo.path),
                    "--base",
                    base_oid,
                    "--head",
                    head_oid,
                    "--budget",
                    "300",
                    "--format",
                    "json",
                ]
            )
            self.assertEqual(code, 1, stderr)
            data = parse_json_output(stdout)
            self.assertEqual(data["command"], "compare")
            self.assertEqual(data["selection_mode"], "auto")
            self.assertEqual(data["changed_instruction_dirs"], ["services/api"])
            self.assertEqual(data["status"], "budget_issue")
            self.assertEqual(data["exit_code"], 1)

            by_path = {r["path"]: r for r in data["results"]}
            self.assertIn("services/api/AGENTS.md", by_path)
            self.assertEqual(by_path["services/api/AGENTS.md"]["selection_reason"], "changed")

            self.assertIn("services/api/server.py", by_path)
            self.assertEqual(by_path["services/api/server.py"]["selection_reason"], "impacted_unchanged")
            self.assertTrue(by_path["services/api/server.py"]["is_regression"])
            self.assertEqual(by_path["services/api/server.py"]["status"], "regressed_over_budget")
            self.assertEqual(by_path["services/api/server.py"]["delta_total_bytes"], 150)

            self.assertIn("services/api/v1/routes.py", by_path)
            self.assertEqual(by_path["services/api/v1/routes.py"]["selection_reason"], "impacted_unchanged")

            # Unrelated siblings must NOT be included
            self.assertNotIn("services/api2/other.py", by_path)
            self.assertNotIn("docs/readme.md", by_path)

    def test_deletions_resolve_over_budget_and_reveal_underlying_agents(self) -> None:
        with TempGitRepo() as repo:
            repo.write_sized_file("AGENTS.md", 100)
            repo.write_sized_file("pkg/AGENTS.md", 150)
            repo.write_sized_file("pkg/AGENTS.override.md", 400)
            repo.write_text("pkg/mod.py", "pass\n")
            repo.write_text("pkg/obsolete.py", "pass\n")
            repo.commit("base with large override")

            repo.checkout_new_branch("cleanup")
            # Deleting AGENTS.override.md reveals pkg/AGENTS.md (150), total becomes 100 + 150 = 250 <= 300
            repo.delete_file("pkg/AGENTS.override.md")
            repo.delete_file("pkg/obsolete.py")
            repo.commit("delete override and obsolete file")

            code, stdout, stderr = call_cli_main(
                [
                    "compare",
                    "--repo",
                    str(repo.path),
                    "--base",
                    "main",
                    "--head",
                    "cleanup",
                    "--budget",
                    "300",
                    "--format",
                    "json",
                ]
            )
            self.assertEqual(code, 0, stderr)
            data = parse_json_output(stdout)
            self.assertEqual(data["status"], "ok")
            self.assertEqual(data["exit_code"], 0)
            self.assertEqual(data["changed_instruction_dirs"], ["pkg"])

            by_path = {r["path"]: r for r in data["results"]}
            mod = by_path["pkg/mod.py"]
            self.assertEqual(mod["selection_reason"], "impacted_unchanged")
            self.assertEqual(mod["status"], "resolved_within_budget")
            self.assertFalse(mod["has_budget_issue"])
            self.assertFalse(mod["is_regression"])
            self.assertEqual(mod["base"]["total_bytes"], 500)
            self.assertEqual(mod["head"]["total_bytes"], 250)
            self.assertEqual(mod["delta_total_bytes"], -250)

            # Deleted source file was also evaluated as changed
            self.assertIn("pkg/obsolete.py", by_path)
            self.assertEqual(by_path["pkg/obsolete.py"]["selection_reason"], "changed")
            self.assertEqual(by_path["pkg/obsolete.py"]["status"], "deleted_in_head")
            self.assertTrue(by_path["pkg/obsolete.py"]["exists_in_base"])
            self.assertFalse(by_path["pkg/obsolete.py"]["exists_in_head"])

    def test_explicit_paths_and_status_classifications(self) -> None:
        with TempGitRepo() as repo:
            repo.write_sized_file("AGENTS.md", 100)
            repo.write_sized_file("inc/AGENTS.md", 50)
            repo.write_sized_file("dec/AGENTS.md", 80)
            repo.write_text("inc/a.py", "a\n")
            repo.write_text("dec/b.py", "b\n")
            repo.write_text("same/c.py", "c\n")
            repo.commit("base")

            repo.checkout_new_branch("feat")
            repo.write_sized_file("inc/AGENTS.md", 70)
            repo.write_sized_file("dec/AGENTS.md", 40)
            repo.commit("update")

            code, stdout, stderr = call_cli_main(
                [
                    "compare",
                    "--repo",
                    str(repo.path),
                    "--base",
                    "main",
                    "--head",
                    "feat",
                    "--budget",
                    "500",
                    "--path",
                    "inc/a.py",
                    "--path",
                    "dec/b.py",
                    "--path",
                    "same/c.py",
                    "--format",
                    "json",
                ]
            )
            self.assertEqual(code, 0, stderr)
            data = parse_json_output(stdout)
            self.assertEqual(data["selection_mode"], "explicit")
            by_path = {r["path"]: r for r in data["results"]}
            self.assertEqual(by_path["inc/a.py"]["selection_reason"], "explicit")
            self.assertEqual(by_path["inc/a.py"]["status"], "increased_within_budget")
            self.assertEqual(by_path["dec/b.py"]["status"], "decreased_within_budget")
            self.assertEqual(by_path["same/c.py"]["status"], "unchanged")

    def test_over_budget_improved_and_regressed_more_overflow(self) -> None:
        with TempGitRepo() as repo:
            # base: root 200B + src 100B (budget 200 -> 1 skipped, overflow 100B)
            repo.write_sized_file("AGENTS.md", 200)
            repo.write_sized_file("src/AGENTS.md", 100)
            repo.write_text("src/app.py", "pass\n")
            repo.commit("base")

            # improved: root 150B + src 120B (budget 200 -> 1 truncated, overflow 70B)
            repo.checkout_new_branch("improved")
            repo.write_sized_file("AGENTS.md", 150)
            repo.write_sized_file("src/AGENTS.md", 120)
            repo.commit("improved but still over budget")

            code, stdout, stderr = call_cli_main(
                [
                    "compare",
                    "--repo",
                    str(repo.path),
                    "--base",
                    "main",
                    "--head",
                    "improved",
                    "--budget",
                    "200",
                    "--path",
                    "src/app.py",
                    "--format",
                    "json",
                ]
            )
            self.assertEqual(code, 1, stderr)
            res = parse_json_output(stdout)["results"][0]
            self.assertEqual(res["status"], "over_budget_improved")
            self.assertTrue(res["has_budget_issue"])
            self.assertFalse(res["is_regression"])
            self.assertEqual(res["delta_overflow_bytes"], -30)

            # regressed_more_overflow: head grows further from improved (overflow 70B -> 150B)
            repo.checkout_new_branch("worse")
            repo.write_sized_file("src/AGENTS.md", 200)
            repo.commit("more overflow")

            code2, stdout2, stderr2 = call_cli_main(
                [
                    "compare",
                    "--repo",
                    str(repo.path),
                    "--base",
                    "improved",
                    "--head",
                    "worse",
                    "--budget",
                    "200",
                    "--path",
                    "src/app.py",
                    "--format",
                    "json",
                ]
            )
            self.assertEqual(code2, 1, stderr2)
            res2 = parse_json_output(stdout2)["results"][0]
            self.assertEqual(res2["status"], "regressed_more_overflow")
            self.assertTrue(res2["has_budget_issue"])
            self.assertTrue(res2["is_regression"])
            self.assertEqual(res2["delta_overflow_bytes"], 80)

    def test_identical_refs_auto_compare_returns_empty_ok(self) -> None:
        with TempGitRepo() as repo:
            repo.write_sized_file("AGENTS.md", 500)
            repo.write_text("app.py", "pass\n")
            repo.commit("init")

            code_json, stdout_json, stderr_json = call_cli_main(
                [
                    "compare",
                    "--repo",
                    str(repo.path),
                    "--base",
                    "main",
                    "--head",
                    "main",
                    "--budget",
                    "100",
                    "--format",
                    "json",
                ]
            )
            self.assertEqual(code_json, 0, stderr_json)
            data = parse_json_output(stdout_json)
            self.assertEqual(data["results"], [])
            self.assertEqual(data["status"], "ok")
            self.assertEqual(data["exit_code"], 0)

            code_txt, stdout_txt, stderr_txt = call_cli_main(
                [
                    "compare",
                    "--repo",
                    str(repo.path),
                    "--base",
                    "main",
                    "--head",
                    "main",
                    "--budget",
                    "100",
                    "--format",
                    "text",
                ]
            )
            self.assertEqual(code_txt, 0, stderr_txt)
            self.assertIn("No changed or impacted", stdout_txt)

    def test_nested_repo_dir_compare_identical_output(self) -> None:
        with TempGitRepo() as repo:
            repo.write_sized_file("AGENTS.md", 100)
            repo.write_sized_file("nested/AGENTS.md", 100)
            repo.write_text("nested/subdir/app.py", "pass\n")
            repo.commit("base")

            repo.checkout_new_branch("feat")
            repo.write_sized_file("nested/AGENTS.md", 250)
            repo.commit("grow nested agents")

            nested_dir = repo.path / "nested" / "subdir"
            for mode_args in ([], ["--path", "nested/subdir/app.py"]):
                for fmt in ("json", "text"):
                    code_root, out_root, err_root = call_cli_main(
                        [
                            "compare",
                            "--repo",
                            str(repo.path),
                            "--base",
                            "main",
                            "--head",
                            "feat",
                            "--budget",
                            "300",
                            *mode_args,
                            "--format",
                            fmt,
                        ]
                    )
                    code_sub, out_sub, err_sub = call_cli_main(
                        [
                            "compare",
                            "--repo",
                            str(nested_dir),
                            "--base",
                            "main",
                            "--head",
                            "feat",
                            "--budget",
                            "300",
                            *mode_args,
                            "--format",
                            fmt,
                        ]
                    )
                    self.assertEqual(code_root, 1)
                    self.assertEqual(code_sub, code_root)
                    self.assertEqual(err_root, "")
                    self.assertEqual(err_sub, "")
                    self.assertEqual(out_sub, out_root)

    def test_changed_instruction_dirs_regular_file_filter(self) -> None:
        with TempGitRepo() as repo:
            # Existing over-budget ancestor (500B > 200B) and unchanged pkg/app.py
            repo.write_sized_file("AGENTS.md", 500)
            repo.write_text("pkg/app.py", "pass\n")
            base_oid = repo.commit("base")

            # 1. Adding symlink pkg/AGENTS.md (120000) -> NOT a regular-file instruction change
            repo.checkout_new_branch("sym_add")
            repo.add_symlink_entry("pkg/AGENTS.md", "../AGENTS.md")
            sym_add_oid = repo.commit("add symlink pkg/AGENTS.md")

            code, stdout, stderr = call_cli_main(
                [
                    "compare",
                    "--repo",
                    str(repo.path),
                    "--base",
                    base_oid,
                    "--head",
                    sym_add_oid,
                    "--budget",
                    "200",
                    "--format",
                    "json",
                ]
            )
            self.assertEqual(code, 0, stderr)
            data = parse_json_output(stdout)
            self.assertEqual(data["changed_instruction_dirs"], [])
            self.assertEqual(data["results"], [])

            # 2. Retargeting symlink pkg/AGENTS.md (120000 -> 120000) -> NOT a regular-file change
            repo.checkout_new_branch("sym_retarget")
            repo.add_symlink_entry("pkg/AGENTS.md", "../other_AGENTS.md")
            sym_retarget_oid = repo.commit("retarget symlink pkg/AGENTS.md")

            code_ret, out_ret, err_ret = call_cli_main(
                [
                    "compare",
                    "--repo",
                    str(repo.path),
                    "--base",
                    sym_add_oid,
                    "--head",
                    sym_retarget_oid,
                    "--budget",
                    "200",
                    "--format",
                    "json",
                ]
            )
            self.assertEqual(code_ret, 0, err_ret)
            data_ret = parse_json_output(out_ret)
            self.assertEqual(data_ret["changed_instruction_dirs"], [])
            self.assertEqual(data_ret["results"], [])

            # 3. Adding and updating gitlink pkg/AGENTS.override.md (160000 -> 160000) -> NOT a regular-file change
            repo.checkout("main")
            repo.checkout_new_branch("gitlink_add")
            repo.add_submodule_entry("pkg/AGENTS.override.md", "3" * 40)
            gitlink_oid = repo.commit("add gitlink pkg/AGENTS.override.md")

            code_gl, out_gl, err_gl = call_cli_main(
                [
                    "compare",
                    "--repo",
                    str(repo.path),
                    "--base",
                    base_oid,
                    "--head",
                    gitlink_oid,
                    "--budget",
                    "200",
                    "--format",
                    "json",
                ]
            )
            self.assertEqual(code_gl, 0, err_gl)
            data_gl = parse_json_output(out_gl)
            self.assertEqual(data_gl["changed_instruction_dirs"], [])
            self.assertEqual(data_gl["results"], [])

            repo.checkout_new_branch("gitlink_update")
            repo.add_submodule_entry("pkg/AGENTS.override.md", "4" * 40)
            gitlink_upd_oid = repo.commit("update gitlink pkg/AGENTS.override.md")

            code_glu, out_glu, err_glu = call_cli_main(
                [
                    "compare",
                    "--repo",
                    str(repo.path),
                    "--base",
                    gitlink_oid,
                    "--head",
                    gitlink_upd_oid,
                    "--budget",
                    "200",
                    "--format",
                    "json",
                ]
            )
            self.assertEqual(code_glu, 0, err_glu)
            data_glu = parse_json_output(out_glu)
            self.assertEqual(data_glu["changed_instruction_dirs"], [])
            self.assertEqual(data_glu["results"], [])

            # 4. Symlink -> regular file transition (120000 -> 100644) -> triggers impacted_unchanged
            repo.checkout("sym_add")
            repo.checkout_new_branch("sym_to_reg")
            repo.delete_file("pkg/AGENTS.md")
            repo.write_sized_file("pkg/AGENTS.md", 50)
            sym_to_reg_oid = repo.commit("symlink to regular")

            code_sr, out_sr, err_sr = call_cli_main(
                [
                    "compare",
                    "--repo",
                    str(repo.path),
                    "--base",
                    sym_add_oid,
                    "--head",
                    sym_to_reg_oid,
                    "--budget",
                    "200",
                    "--format",
                    "json",
                ]
            )
            self.assertEqual(code_sr, 1, err_sr)
            data_sr = parse_json_output(out_sr)
            self.assertEqual(data_sr["changed_instruction_dirs"], ["pkg"])
            by_path_sr = {r["path"]: r for r in data_sr["results"]}
            self.assertEqual(by_path_sr["pkg/app.py"]["selection_reason"], "impacted_unchanged")

            # 4. Regular file -> symlink transition (100644 -> 120000) -> triggers impacted_unchanged
            repo.checkout_new_branch("reg_to_sym")
            repo.delete_file("pkg/AGENTS.md")
            repo.add_symlink_entry("pkg/AGENTS.md", "../AGENTS.md")
            reg_to_sym_oid = repo.commit("regular to symlink")

            code_rs, out_rs, err_rs = call_cli_main(
                [
                    "compare",
                    "--repo",
                    str(repo.path),
                    "--base",
                    sym_to_reg_oid,
                    "--head",
                    reg_to_sym_oid,
                    "--budget",
                    "200",
                    "--format",
                    "json",
                ]
            )
            self.assertEqual(code_rs, 1, err_rs)
            data_rs = parse_json_output(out_rs)
            self.assertEqual(data_rs["changed_instruction_dirs"], ["pkg"])
            by_path_rs = {r["path"]: r for r in data_rs["results"]}
            self.assertEqual(by_path_rs["pkg/AGENTS.md"]["status"], "replaced_with_non_regular")
            self.assertFalse(by_path_rs["pkg/AGENTS.md"]["has_budget_issue"])
            self.assertFalse(by_path_rs["pkg/AGENTS.md"]["is_regression"])
            self.assertEqual(by_path_rs["pkg/app.py"]["selection_reason"], "impacted_unchanged")
            self.assertTrue(by_path_rs["pkg/app.py"]["has_budget_issue"])

    def test_ordinary_file_replaced_with_non_regular_is_not_enforced(self) -> None:
        with TempGitRepo() as repo:
            repo.write_sized_file("AGENTS.md", 500)
            repo.write_text("pkg/ordinary.py", "pass\n")
            base_oid = repo.commit("base")

            # 1. Replace ordinary regular file with symlink (120000) -> exit 0, replaced_with_non_regular
            repo.checkout_new_branch("to_symlink")
            repo.delete_file("pkg/ordinary.py")
            repo.add_symlink_entry("pkg/ordinary.py", "../AGENTS.md")
            sym_oid = repo.commit("replace ordinary.py with symlink")

            code_sym, out_sym, err_sym = call_cli_main(
                [
                    "compare",
                    "--repo",
                    str(repo.path),
                    "--base",
                    base_oid,
                    "--head",
                    sym_oid,
                    "--budget",
                    "200",
                    "--format",
                    "json",
                ]
            )
            self.assertEqual(code_sym, 0, err_sym)
            data_sym = parse_json_output(out_sym)
            self.assertEqual(data_sym["changed_instruction_dirs"], [])
            res_sym = data_sym["results"][0]
            self.assertEqual(res_sym["path"], "pkg/ordinary.py")
            self.assertEqual(res_sym["status"], "replaced_with_non_regular")
            self.assertFalse(res_sym["has_budget_issue"])
            self.assertFalse(res_sym["is_regression"])

            # 2. Replace ordinary regular file with gitlink/submodule (160000) -> exit 0, replaced_with_non_regular
            repo.checkout("main")
            repo.checkout_new_branch("to_gitlink")
            repo.delete_file("pkg/ordinary.py")
            repo.add_submodule_entry("pkg/ordinary.py", "6" * 40)
            gl_oid = repo.commit("replace ordinary.py with gitlink")

            code_gl, out_gl, err_gl = call_cli_main(
                [
                    "compare",
                    "--repo",
                    str(repo.path),
                    "--base",
                    base_oid,
                    "--head",
                    gl_oid,
                    "--budget",
                    "200",
                    "--format",
                    "json",
                ]
            )
            self.assertEqual(code_gl, 0, err_gl)
            data_gl = parse_json_output(out_gl)
            self.assertEqual(data_gl["changed_instruction_dirs"], [])
            res_gl = data_gl["results"][0]
            self.assertEqual(res_gl["path"], "pkg/ordinary.py")
            self.assertEqual(res_gl["status"], "replaced_with_non_regular")
            self.assertFalse(res_gl["has_budget_issue"])
            self.assertFalse(res_gl["is_regression"])

    def test_deleted_file_in_over_budget_dir_auto_vs_explicit(self) -> None:
        with TempGitRepo() as repo:
            repo.write_sized_file("legacy/AGENTS.md", 500)
            repo.write_text("legacy/old.py", "pass\n")
            repo.write_text("legacy/keep.py", "pass\n")
            repo.commit("base")

            repo.checkout_new_branch("delete_old")
            repo.delete_file("legacy/old.py")
            repo.commit("delete legacy/old.py")

            # Auto-compare: deleted_in_head is reported, excluded from exit-1 enforcement
            code_auto, out_auto, err_auto = call_cli_main(
                [
                    "compare",
                    "--repo",
                    str(repo.path),
                    "--base",
                    "main",
                    "--head",
                    "delete_old",
                    "--budget",
                    "200",
                    "--format",
                    "json",
                ]
            )
            self.assertEqual(code_auto, 0, err_auto)
            data_auto = parse_json_output(out_auto)
            res_auto = data_auto["results"][0]
            self.assertEqual(res_auto["path"], "legacy/old.py")
            self.assertEqual(res_auto["status"], "deleted_in_head")
            self.assertTrue(res_auto["exists_in_base"])
            self.assertFalse(res_auto["exists_in_head"])
            self.assertFalse(res_auto["has_budget_issue"])

            # Explicit --path: intentional hypothetical scope enforced -> exit 1
            code_exp, out_exp, err_exp = call_cli_main(
                [
                    "compare",
                    "--repo",
                    str(repo.path),
                    "--base",
                    "main",
                    "--head",
                    "delete_old",
                    "--budget",
                    "200",
                    "--path",
                    "legacy/old.py",
                    "--format",
                    "json",
                ]
            )
            self.assertEqual(code_exp, 1, err_exp)
            res_exp = parse_json_output(out_exp)["results"][0]
            self.assertTrue(res_exp["exists_in_base"])
            self.assertFalse(res_exp["exists_in_head"])
            self.assertTrue(res_exp["has_budget_issue"])

    def test_auto_compare_escapes_control_and_bidi_chars_in_text(self) -> None:
        base_oid = "a" * 40
        head_oid = "b" * 40
        evil_path = "sub/\x1b[31mred\x1b[0m\nFAKE\rCR\tTAB\x7f\u202e\u2028file.py"
        ls_head = (
            f"100644 blob {head_oid}      10\t{evil_path}\0"
            f"100644 blob {head_oid}      50\tAGENTS.md\0"
        ).encode("utf-8")
        ls_base = f"100644 blob {base_oid}      50\tAGENTS.md\0".encode("utf-8")

        def fake_run(cmd, **_kwargs):
            if "rev-parse" in cmd:
                ref = cmd[-1]
                oid = base_oid if ref.startswith("main") else head_oid
                return subprocess.CompletedProcess(cmd, 0, stdout=f"{oid}\n".encode("ascii"), stderr=b"")
            if "ls-tree" in cmd:
                oid = cmd[-1]
                return subprocess.CompletedProcess(
                    cmd, 0, stdout=ls_base if oid == base_oid else ls_head, stderr=b""
                )
            raise AssertionError(f"Unexpected git command: {cmd}")

        with TempGitRepo() as repo:
            with patch("agent_context_budget.git_tree.subprocess.run", side_effect=fake_run):
                code, out_txt, err_txt = call_cli_main(
                    [
                        "compare",
                        "--repo",
                        str(repo.path),
                        "--base",
                        "main",
                        "--head",
                        "feat",
                        "--format",
                        "text",
                    ]
                )
                self.assertEqual(code, 0, err_txt)
                for forbidden in ("\x1b", "\x7f", "\u202e", "\u2028", "\r", "\t"):
                    self.assertNotIn(forbidden, out_txt)
                self.assertNotIn("FAKE\n", out_txt)
                self.assertIn("\\x1b[31mred\\x1b[0m\\nFAKE\\rCR\\tTAB\\x7f\\u202e\\u2028file.py", out_txt)

    def test_unicode_and_spaces_in_compare(self) -> None:
        with TempGitRepo() as repo:
            repo.write_sized_file("docs/café notes/AGENTS.md", 50)
            repo.write_text("docs/café notes/résumé file.py", "x = 1\n")
            repo.commit("base unicode")

            repo.checkout_new_branch("feat")
            repo.write_sized_file("docs/café notes/AGENTS.md", 120)
            repo.commit("grow unicode agents")

            for fmt in ("json", "text"):
                code, stdout, stderr = call_cli_main(
                    [
                        "compare",
                        "--repo",
                        str(repo.path),
                        "--base",
                        "main",
                        "--head",
                        "feat",
                        "--budget",
                        "100",
                        "--format",
                        fmt,
                    ]
                )
                self.assertEqual(code, 1, stderr)
                if fmt == "json":
                    data = parse_json_output(stdout)
                    paths = [r["path"] for r in data["results"]]
                    self.assertIn("docs/café notes/résumé file.py", paths)
                else:
                    self.assertIn("docs/café notes/résumé file.py", stdout)

    def test_submodules_and_symlinks_excluded_from_auto_compare_and_no_leaks(self) -> None:
        sentinel = "COMPARE_SECRET_SENTINEL_XYZ_999"
        with TempGitRepo() as repo:
            repo.write_text("AGENTS.md", f"Secret: {sentinel}\n")
            repo.write_text("src/main.py", "print(1)\n")
            dummy_oid = "2222222222222222222222222222222222222222"
            repo.add_submodule_entry("vendor/lib", dummy_oid)
            repo.add_symlink_entry("link_AGENTS.md", "AGENTS.md")
            repo.commit("base")

            repo.checkout_new_branch("feat")
            repo.write_text("AGENTS.md", f"Secret: {sentinel}\n" + ("a" * 200))
            repo.commit("update root agents")

            for fmt in ("json", "text"):
                code, stdout, stderr = call_cli_main(
                    [
                        "compare",
                        "--repo",
                        str(repo.path),
                        "--base",
                        "main",
                        "--head",
                        "feat",
                        "--budget",
                        "50",
                        "--format",
                        fmt,
                    ]
                )
                self.assertEqual(code, 1, stderr)
                self.assertNotIn(sentinel, stdout)
                self.assertNotIn(sentinel, stderr)
                if fmt == "json":
                    data = parse_json_output(stdout)
                    paths = {r["path"] for r in data["results"]}
                    self.assertIn("src/main.py", paths)
                    self.assertNotIn("vendor/lib", paths)
                    self.assertNotIn("link_AGENTS.md", paths)
                else:
                    self.assertIn("Model Notes:", stdout)


if __name__ == "__main__":
    unittest.main()
