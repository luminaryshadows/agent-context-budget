"""Conservative instruction discovery and byte-budget evaluation model."""

from __future__ import annotations

import posixpath
from typing import Any

from .git_tree import (
    MAX_RAW_PATHS,
    MAX_REPORT_ANCESTOR_SLOTS,
    MAX_REPORT_PREFIX_BYTES,
    MAX_REPORT_TARGETS,
    MAX_TOTAL_INPUT_PATH_BYTES,
    MAX_TREE_DIRS,
    MAX_TREE_DIR_PREFIX_BYTES,
    GitError,
    TreeEntry,
    ValidationError,
    read_tree,
    resolve_tree_oid,
    validate_and_normalize_path,
    validate_ref,
    validate_repo_dir,
)

MODEL_INFO: dict[str, Any] = {
    "name": "conservative-git-tree-metadata",
    "instruction_filenames": ["AGENTS.override.md", "AGENTS.md"],
    "override_rule": "Prefer AGENTS.override.md when nonempty (>0 bytes); otherwise fall back to AGENTS.md.",
    "metadata_only": True,
    "reads_file_contents": False,
    "follows_symlinks": False,
    "follows_submodules": False,
    "caveats": [
        "Uses only Git tree metadata (git --no-lazy-fetch --no-replace-objects ls-tree -r -l -z --full-tree) and never reads blob file contents.",
        "Git necessarily reads repo-local .git/config and .git/objects/info/alternates; untrusted .git directories are outside the trust boundary. Excludes user/global config, untracked files, and fails closed if promisor blob sizes are missing.",
        "Conservative byte-budget approximation with no vendor-runtime parity guarantees.",
    ],
}

_INSTRUCTION_FILENAMES = ("AGENTS.override.md", "AGENTS.md")


def validate_budget(budget_bytes: int) -> int:
    """Validate that ``budget_bytes`` is an integer >= 1."""
    if isinstance(budget_bytes, bool) or not isinstance(budget_bytes, int) or budget_bytes < 1:
        raise ValidationError("Budget must be an integer >= 1.")
    return budget_bytes


def _conservative_unicode_bytes(text: str) -> int:
    if not text:
        return 0
    max_cp = ord(max(text))
    char_width = 1 if max_cp <= 0xFF else (2 if max_cp <= 0xFFFF else 4)
    py_bytes = len(text) * char_width
    utf8_bytes = len(text.encode("utf-8", errors="surrogateescape"))
    return max(py_bytes, utf8_bytes)


def collect_tree_dirs(tree: dict[str, TreeEntry]) -> set[str]:
    """Collect all parent directories that contain entries in ``tree``."""
    dirs: set[str] = {"."}
    total_prefix_bytes = _conservative_unicode_bytes(".")
    if total_prefix_bytes > MAX_TREE_DIR_PREFIX_BYTES:
        raise GitError("Git tree directory prefix allocation exceeds maximum allowed byte limit.")

    for entry_path in tree:
        parent = posixpath.dirname(entry_path)
        while parent:
            if parent in dirs:
                break
            if len(dirs) >= MAX_TREE_DIRS:
                raise GitError("Git tree exceeds maximum supported directory count.")
            charge = _conservative_unicode_bytes(parent)
            if total_prefix_bytes + charge > MAX_TREE_DIR_PREFIX_BYTES:
                raise GitError(
                    "Git tree directory prefix allocation exceeds maximum allowed byte limit."
                )
            dirs.add(parent)
            total_prefix_bytes += charge
            next_parent = posixpath.dirname(parent)
            if next_parent == parent:
                break
            parent = next_parent
    return dirs


def _resolve_scope_dir_only(
    norm_path: str,
    is_explicit_dir: bool,
    tree: dict[str, TreeEntry],
    tree_dirs: set[str],
) -> str:
    if norm_path == ".":
        return "."
    if (is_explicit_dir or norm_path in tree_dirs) and norm_path not in tree:
        return norm_path
    parent = posixpath.dirname(norm_path)
    return parent if parent else "."


def _estimate_scope_allocation(scope_dir: str) -> tuple[int, int]:
    if scope_dir == ".":
        return (1, 1)
    parts = scope_dir.split("/")
    depth = len(parts)
    slots = depth + 1
    seg_lens = [len(p.encode("utf-8", errors="surrogateescape")) for p in parts]
    prefix_bytes = 1 + (depth * (depth - 1)) // 2 + sum((depth - i) * seg_lens[i] for i in range(depth))
    return (slots, prefix_bytes)


def _validate_raw_path_list(raw_paths: list[str]) -> None:
    if len(raw_paths) > MAX_RAW_PATHS:
        raise ValidationError(
            f"Input path count exceeds maximum allowed limit ({MAX_RAW_PATHS})."
        )
    total_bytes = 0
    for raw in raw_paths:
        if not isinstance(raw, str):
            raise ValidationError("Path must be a non-empty string.")
        try:
            total_bytes += len(raw.encode("utf-8", errors="surrogateescape"))
        except UnicodeEncodeError as exc:
            raise ValidationError("Path contains invalid Unicode surrogate characters.") from exc
        if total_bytes > MAX_TOTAL_INPUT_PATH_BYTES:
            raise ValidationError(
                f"Total input path bytes exceed maximum allowed limit ({MAX_TOTAL_INPUT_PATH_BYTES})."
            )


def _ancestor_dirs(scope_dir: str) -> list[str]:
    if scope_dir == ".":
        return ["."]
    parts = scope_dir.split("/")
    return ["."] + ["/".join(parts[: idx + 1]) for idx in range(len(parts))]


def resolve_scope(
    norm_path: str,
    is_explicit_dir: bool,
    tree: dict[str, TreeEntry],
    tree_dirs: set[str],
) -> tuple[str, list[str]]:
    """Resolve ``(scope_dir, ancestor_dirs)`` for a normalized repo-relative path."""
    if norm_path == ".":
        return (".", ["."])

    if (is_explicit_dir or norm_path in tree_dirs) and norm_path not in tree:
        scope_dir = norm_path
    else:
        parent = posixpath.dirname(norm_path)
        scope_dir = parent if parent else "."

    return (scope_dir, _ancestor_dirs(scope_dir))


def _entry_ignore_reason(entry: TreeEntry, *, is_override: bool) -> str | None:
    if entry.is_symlink:
        return "symlink"
    if entry.is_submodule:
        return "submodule"
    if not entry.is_regular_file:
        return "unsupported_entry"
    size = entry.size or 0
    if size == 0:
        return "empty_override" if is_override else "empty_instruction"
    return None


def _select_directory_instruction(
    directory: str,
    tree: dict[str, TreeEntry],
    ignored_entries: list[dict[str, Any]],
) -> tuple[str, TreeEntry] | None:
    prefix = "" if directory == "." else f"{directory}/"
    override_path = f"{prefix}AGENTS.override.md"
    agents_path = f"{prefix}AGENTS.md"

    override_entry = tree.get(override_path)
    if override_entry is not None:
        reason = _entry_ignore_reason(override_entry, is_override=True)
        if reason is None:
            return (directory, override_entry)
        ignored_entries.append(
            {
                "directory": directory,
                "path": override_path,
                "reason": reason,
                "mode": override_entry.mode,
                "obj_type": override_entry.obj_type,
            }
        )

    agents_entry = tree.get(agents_path)
    if agents_entry is not None:
        reason = _entry_ignore_reason(agents_entry, is_override=False)
        if reason is None:
            return (directory, agents_entry)
        ignored_entries.append(
            {
                "directory": directory,
                "path": agents_path,
                "reason": reason,
                "mode": agents_entry.mode,
                "obj_type": agents_entry.obj_type,
            }
        )

    return None


def evaluate_path_in_tree(
    norm_path: str,
    is_explicit_dir: bool,
    tree: dict[str, TreeEntry],
    tree_dirs: set[str],
    budget_bytes: int,
) -> dict[str, Any]:
    """Evaluate instruction discovery and byte budget for one path in one tree."""
    scope_dir, ancestors = resolve_scope(norm_path, is_explicit_dir, tree, tree_dirs)

    selected: list[tuple[str, TreeEntry]] = []
    ignored_entries: list[dict[str, Any]] = []
    for directory in ancestors:
        hit = _select_directory_instruction(directory, tree, ignored_entries)
        if hit is not None:
            selected.append(hit)

    remaining = budget_bytes
    instructions: list[dict[str, Any]] = []
    total_bytes = 0
    included_bytes = 0
    truncated_bytes = 0
    skipped_bytes = 0

    for directory, entry in selected:
        size = entry.size or 0
        if remaining <= 0:
            status = "skipped"
            included = 0
            truncated = 0
            skipped = size
        elif size <= remaining:
            status = "included"
            included = size
            truncated = 0
            skipped = 0
            remaining -= size
        else:
            status = "truncated"
            included = remaining
            truncated = size - remaining
            skipped = 0
            remaining = 0

        total_bytes += size
        included_bytes += included
        truncated_bytes += truncated
        skipped_bytes += skipped

        instructions.append(
            {
                "directory": directory,
                "path": entry.path,
                "filename": posixpath.basename(entry.path),
                "size_bytes": size,
                "status": status,
                "included_bytes": included,
                "truncated_bytes": truncated,
                "skipped_bytes": skipped,
            }
        )

    remaining_bytes = budget_bytes - included_bytes
    over_budget = truncated_bytes > 0 or skipped_bytes > 0

    return {
        "path": norm_path,
        "is_explicit_dir": is_explicit_dir,
        "scope_dir": scope_dir,
        "ancestor_dirs": ancestors,
        "total_bytes": total_bytes,
        "included_bytes": included_bytes,
        "truncated_bytes": truncated_bytes,
        "skipped_bytes": skipped_bytes,
        "remaining_bytes": remaining_bytes,
        "over_budget": over_budget,
        "instructions": instructions,
        "ignored_entries": ignored_entries,
    }


def _dedupe_normalized_paths(raw_paths: list[str]) -> list[tuple[str, bool]]:
    seen: set[tuple[str, bool]] = set()
    normalized: list[tuple[str, bool]] = []
    for raw in raw_paths:
        item = validate_and_normalize_path(raw)
        if item not in seen:
            seen.add(item)
            normalized.append(item)
    return normalized


def evaluate_check(
    repo: str,
    ref: str,
    budget_bytes: int,
    raw_paths: list[str] | None,
) -> dict[str, Any]:
    """Evaluate instruction context budgets for one or more paths at ``ref``."""
    repo_path = validate_repo_dir(repo)
    validated_ref = validate_ref(ref)
    validated_budget = validate_budget(budget_bytes)
    if raw_paths:
        _validate_raw_path_list(raw_paths)
    target_paths = _dedupe_normalized_paths(raw_paths if raw_paths else ["."])
    if len(target_paths) > MAX_REPORT_TARGETS:
        raise ValidationError(
            f"Target path count exceeds maximum allowed limit ({MAX_REPORT_TARGETS})."
        )

    tree_oid = resolve_tree_oid(repo_path, validated_ref)
    tree = read_tree(repo_path, tree_oid)
    tree_dirs = collect_tree_dirs(tree)

    total_slots = 0
    total_prefix_bytes = 0
    for norm_path, is_explicit_dir in target_paths:
        scope_dir = _resolve_scope_dir_only(norm_path, is_explicit_dir, tree, tree_dirs)
        slots, prefix_bytes = _estimate_scope_allocation(scope_dir)
        total_slots += slots
        total_prefix_bytes += prefix_bytes + len(norm_path.encode("utf-8", errors="surrogateescape"))
        if total_slots > MAX_REPORT_ANCESTOR_SLOTS or total_prefix_bytes > MAX_REPORT_PREFIX_BYTES:
            raise ValidationError(
                "Report ancestor allocation exceeds maximum allowed budget limits."
            )

    results = [
        evaluate_path_in_tree(norm_path, is_explicit_dir, tree, tree_dirs, validated_budget)
        for norm_path, is_explicit_dir in target_paths
    ]

    over_budget_paths = sum(1 for item in results if item["over_budget"])
    status = "budget_issue" if over_budget_paths > 0 else "ok"
    exit_code = 1 if over_budget_paths > 0 else 0

    return {
        "schema_version": 1,
        "command": "check",
        "ref": validated_ref,
        "tree_oid": tree_oid,
        "budget_bytes": validated_budget,
        "status": status,
        "exit_code": exit_code,
        "model": MODEL_INFO,
        "summary": {
            "paths_checked": len(results),
            "over_budget_paths": over_budget_paths,
            "max_total_bytes": max((item["total_bytes"] for item in results), default=0),
            "max_included_bytes": max((item["included_bytes"] for item in results), default=0),
            "max_truncated_bytes": max((item["truncated_bytes"] for item in results), default=0),
            "max_skipped_bytes": max((item["skipped_bytes"] for item in results), default=0),
        },
        "results": results,
    }


def _is_dir_or_descendant(file_dir: str, ancestor_dirs: set[str]) -> bool:
    if "." in ancestor_dirs:
        return True
    cur = file_dir
    while cur:
        if cur in ancestor_dirs:
            return True
        next_cur = posixpath.dirname(cur)
        if next_cur == cur:
            break
        cur = next_cur
    return False


def _path_exists_in_tree(
    norm_path: str,
    tree: dict[str, TreeEntry],
    tree_dirs: set[str],
) -> bool:
    return norm_path == "." or norm_path in tree or norm_path in tree_dirs


def _classify_compare_status(
    base_eval: dict[str, Any],
    head_eval: dict[str, Any],
    base_overflow: int,
    head_overflow: int,
    delta_total_bytes: int,
) -> str:
    if head_eval["over_budget"]:
        if not base_eval["over_budget"]:
            return "regressed_over_budget"
        if head_overflow > base_overflow:
            return "regressed_more_overflow"
        if head_overflow == base_overflow:
            return "over_budget_unchanged"
        return "over_budget_improved"

    if base_eval["over_budget"]:
        return "resolved_within_budget"
    if delta_total_bytes > 0:
        return "increased_within_budget"
    if delta_total_bytes < 0:
        return "decreased_within_budget"
    return "unchanged"


def evaluate_compare(
    repo: str,
    base_ref: str,
    head_ref: str,
    budget_bytes: int,
    raw_paths: list[str] | None,
) -> dict[str, Any]:
    """Compare instruction context budgets between ``base_ref`` and ``head_ref``."""
    repo_path = validate_repo_dir(repo)
    validated_base = validate_ref(base_ref)
    validated_head = validate_ref(head_ref)
    validated_budget = validate_budget(budget_bytes)
    if raw_paths:
        _validate_raw_path_list(raw_paths)
    explicit_targets = _dedupe_normalized_paths(raw_paths) if raw_paths else None
    if explicit_targets is not None and len(explicit_targets) > MAX_REPORT_TARGETS:
        raise ValidationError(
            f"Target path count exceeds maximum allowed limit ({MAX_REPORT_TARGETS})."
        )

    base_tree_oid = resolve_tree_oid(repo_path, validated_base)
    head_tree_oid = resolve_tree_oid(repo_path, validated_head)
    base_tree = read_tree(repo_path, base_tree_oid)
    head_tree = read_tree(repo_path, head_tree_oid)

    base_dirs = collect_tree_dirs(base_tree)
    head_dirs = collect_tree_dirs(head_tree)

    all_paths = set(base_tree) | set(head_tree)
    changed_instruction_dir_set: set[str] = set()
    for path in all_paths:
        if posixpath.basename(path) in _INSTRUCTION_FILENAMES:
            base_entry = base_tree.get(path)
            head_entry = head_tree.get(path)
            if base_entry != head_entry and (
                (base_entry is not None and base_entry.is_regular_file)
                or (head_entry is not None and head_entry.is_regular_file)
            ):
                changed_instruction_dir_set.add(posixpath.dirname(path) or ".")
    changed_instruction_dirs = sorted(changed_instruction_dir_set)

    selected_targets: list[tuple[str, bool, str]] = []
    if explicit_targets is not None:
        selection_mode = "explicit"
        for norm_path, is_explicit_dir in explicit_targets:
            selected_targets.append((norm_path, is_explicit_dir, "explicit"))
    else:
        selection_mode = "auto"
        changed_paths: set[str] = set()
        for path in all_paths:
            base_entry = base_tree.get(path)
            head_entry = head_tree.get(path)
            if base_entry != head_entry and (
                (base_entry is not None and base_entry.is_regular_file)
                or (head_entry is not None and head_entry.is_regular_file)
            ):
                changed_paths.add(path)

        impacted_unchanged: set[str] = set()
        if changed_instruction_dir_set:
            for path, head_entry in head_tree.items():
                if path in changed_paths:
                    continue
                base_entry = base_tree.get(path)
                if base_entry is not None and base_entry == head_entry and head_entry.is_regular_file:
                    file_dir = posixpath.dirname(path) or "."
                    if _is_dir_or_descendant(file_dir, changed_instruction_dir_set):
                        impacted_unchanged.add(path)

        combined = [(p, "changed") for p in changed_paths] + [
            (p, "impacted_unchanged") for p in impacted_unchanged
        ]
        combined.sort(key=lambda item: item[0])
        for path, reason in combined:
            selected_targets.append((path, False, reason))

    if len(selected_targets) > MAX_REPORT_TARGETS:
        raise ValidationError(
            f"Target path count exceeds maximum allowed limit ({MAX_REPORT_TARGETS})."
        )

    total_slots = 0
    total_prefix_bytes = 0
    for norm_path, is_explicit_dir, _ in selected_targets:
        base_scope_dir = _resolve_scope_dir_only(norm_path, is_explicit_dir, base_tree, base_dirs)
        head_scope_dir = _resolve_scope_dir_only(norm_path, is_explicit_dir, head_tree, head_dirs)
        base_slots, base_prefix = _estimate_scope_allocation(base_scope_dir)
        head_slots, head_prefix = _estimate_scope_allocation(head_scope_dir)
        total_slots += base_slots + head_slots
        total_prefix_bytes += (
            base_prefix
            + head_prefix
            + len(norm_path.encode("utf-8", errors="surrogateescape"))
        )
        if total_slots > MAX_REPORT_ANCESTOR_SLOTS or total_prefix_bytes > MAX_REPORT_PREFIX_BYTES:
            raise ValidationError(
                "Report ancestor allocation exceeds maximum allowed budget limits."
            )

    results: list[dict[str, Any]] = []
    for norm_path, is_explicit_dir, selection_reason in selected_targets:
        base_eval = evaluate_path_in_tree(
            norm_path, is_explicit_dir, base_tree, base_dirs, validated_budget
        )
        head_eval = evaluate_path_in_tree(
            norm_path, is_explicit_dir, head_tree, head_dirs, validated_budget
        )

        exists_in_base = _path_exists_in_tree(norm_path, base_tree, base_dirs)
        exists_in_head = _path_exists_in_tree(norm_path, head_tree, head_dirs)
        head_entry = head_tree.get(norm_path)
        is_regular_in_head = head_entry is not None and head_entry.is_regular_file

        base_overflow = base_eval["truncated_bytes"] + base_eval["skipped_bytes"]
        head_overflow = head_eval["truncated_bytes"] + head_eval["skipped_bytes"]

        delta_total = head_eval["total_bytes"] - base_eval["total_bytes"]
        delta_included = head_eval["included_bytes"] - base_eval["included_bytes"]
        delta_truncated = head_eval["truncated_bytes"] - base_eval["truncated_bytes"]
        delta_skipped = head_eval["skipped_bytes"] - base_eval["skipped_bytes"]
        delta_overflow = head_overflow - base_overflow

        if selection_reason == "changed" and not exists_in_head:
            has_budget_issue = False
            is_regression = False
            item_status = "deleted_in_head"
        elif selection_reason == "changed" and not is_regular_in_head:
            has_budget_issue = False
            is_regression = False
            item_status = "replaced_with_non_regular"
        else:
            has_budget_issue = head_eval["over_budget"]
            is_regression = head_eval["over_budget"] and (
                not base_eval["over_budget"] or head_overflow > base_overflow
            )
            item_status = _classify_compare_status(
                base_eval, head_eval, base_overflow, head_overflow, delta_total
            )

        results.append(
            {
                "path": norm_path,
                "is_explicit_dir": is_explicit_dir,
                "selection_reason": selection_reason,
                "exists_in_base": exists_in_base,
                "exists_in_head": exists_in_head,
                "status": item_status,
                "has_budget_issue": has_budget_issue,
                "is_regression": is_regression,
                "delta_total_bytes": delta_total,
                "delta_included_bytes": delta_included,
                "delta_truncated_bytes": delta_truncated,
                "delta_skipped_bytes": delta_skipped,
                "delta_overflow_bytes": delta_overflow,
                "base": base_eval,
                "head": head_eval,
            }
        )

    over_budget_paths = sum(1 for item in results if item["has_budget_issue"])
    regressed_paths = sum(1 for item in results if item["is_regression"])
    resolved_paths = sum(1 for item in results if item["status"] == "resolved_within_budget")
    explicit_paths = sum(1 for item in results if item["selection_reason"] == "explicit")
    changed_count = sum(1 for item in results if item["selection_reason"] == "changed")
    impacted_count = sum(1 for item in results if item["selection_reason"] == "impacted_unchanged")

    overall_status = "budget_issue" if over_budget_paths > 0 else "ok"
    exit_code = 1 if over_budget_paths > 0 else 0

    return {
        "schema_version": 1,
        "command": "compare",
        "base_ref": validated_base,
        "base_tree_oid": base_tree_oid,
        "head_ref": validated_head,
        "head_tree_oid": head_tree_oid,
        "budget_bytes": validated_budget,
        "selection_mode": selection_mode,
        "changed_instruction_dirs": changed_instruction_dirs,
        "status": overall_status,
        "exit_code": exit_code,
        "model": MODEL_INFO,
        "summary": {
            "paths_compared": len(results),
            "explicit_paths": explicit_paths,
            "changed_paths": changed_count,
            "impacted_unchanged_paths": impacted_count,
            "over_budget_paths": over_budget_paths,
            "regressed_paths": regressed_paths,
            "resolved_paths": resolved_paths,
        },
        "results": results,
    }
