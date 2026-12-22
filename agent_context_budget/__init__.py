"""Conservative Git-tree metadata analyzer for agent instruction context budgets."""

from .git_tree import (
    GitError,
    TreeEntry,
    ValidationError,
    read_tree,
    resolve_tree_oid,
    validate_and_normalize_path,
    validate_ref,
    validate_repo_dir,
)
from .model import MODEL_INFO, evaluate_check, evaluate_compare, validate_budget

__version__ = "0.1.0"

__all__ = [
    "MODEL_INFO",
    "GitError",
    "TreeEntry",
    "ValidationError",
    "__version__",
    "evaluate_check",
    "evaluate_compare",
    "read_tree",
    "resolve_tree_oid",
    "validate_and_normalize_path",
    "validate_budget",
    "validate_ref",
    "validate_repo_dir",
]
