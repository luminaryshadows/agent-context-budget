"""Command-line interface for ``agent-context-budget``."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from typing import NoReturn, TextIO

from . import __version__
from .formatters import format_json, format_text, sanitize_text_value
from .git_tree import GitError, ValidationError
from .model import evaluate_check, evaluate_compare

DEFAULT_BUDGET_BYTES = 32768


def _configure_utf8_streams() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def _write_safe(stream: TextIO, text: str) -> None:
    try:
        stream.write(text)
    except UnicodeEncodeError:
        encoding = getattr(stream, "encoding", None) or "utf-8"
        encoded = text.encode(encoding, errors="replace").decode(encoding, errors="replace")
        stream.write(encoded)


class _SafeArgumentParser(argparse.ArgumentParser):
    """ArgumentParser that sanitizes and bounds error messages before writing to stderr."""

    def error(self, message: str) -> NoReturn:
        sanitized = sanitize_text_value(message)
        if len(sanitized) > 300:
            sanitized = sanitized[:297] + "..."
        _write_safe(sys.stderr, f"Error: {sanitized}\n")
        raise SystemExit(2)


def _build_parser() -> argparse.ArgumentParser:
    parser = _SafeArgumentParser(
        prog="agent-context-budget",
        description="Analyze agent instruction context budgets from Git tree metadata.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    check_parser = subparsers.add_parser(
        "check",
        help="Check instruction context budgets at a Git ref.",
    )
    check_parser.add_argument(
        "--repo",
        default=".",
        help="Path to the Git repository (default: .).",
    )
    check_parser.add_argument(
        "--ref",
        default="HEAD",
        help="Git ref to inspect (default: HEAD).",
    )
    check_parser.add_argument(
        "--budget",
        type=int,
        default=DEFAULT_BUDGET_BYTES,
        help=f"Instruction byte budget >= 1 (default: {DEFAULT_BUDGET_BYTES}).",
    )
    check_parser.add_argument(
        "--path",
        action="append",
        dest="paths",
        default=None,
        help="Repo-relative path to evaluate (repeatable; default: .).",
    )
    check_parser.add_argument(
        "--format",
        choices=["text", "json"],
        default="text",
        help="Output format (default: text).",
    )

    compare_parser = subparsers.add_parser(
        "compare",
        help="Compare instruction context budgets between base and head Git refs.",
    )
    compare_parser.add_argument(
        "--repo",
        default=".",
        help="Path to the Git repository (default: .).",
    )
    compare_parser.add_argument(
        "--base",
        required=True,
        help="Base Git ref.",
    )
    compare_parser.add_argument(
        "--head",
        required=True,
        help="Head Git ref.",
    )
    compare_parser.add_argument(
        "--budget",
        type=int,
        default=DEFAULT_BUDGET_BYTES,
        help=f"Instruction byte budget >= 1 (default: {DEFAULT_BUDGET_BYTES}).",
    )
    compare_parser.add_argument(
        "--path",
        action="append",
        dest="paths",
        default=None,
        help="Repo-relative path to compare (repeatable; auto-selects changed/impacted paths when omitted).",
    )
    compare_parser.add_argument(
        "--format",
        choices=["text", "json"],
        default="text",
        help="Output format (default: text).",
    )

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint returning 0 (ok), 1 (budget issue), or 2 (usage/input/git error)."""
    _configure_utf8_streams()
    parser = _build_parser()

    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 2
        return 0 if code == 0 else 2

    try:
        if args.command == "check":
            report = evaluate_check(
                repo=args.repo,
                ref=args.ref,
                budget_bytes=args.budget,
                raw_paths=args.paths if args.paths is not None else ["."],
            )
        elif args.command == "compare":
            report = evaluate_compare(
                repo=args.repo,
                base_ref=args.base,
                head_ref=args.head,
                budget_bytes=args.budget,
                raw_paths=args.paths,
            )
        else:
            _write_safe(sys.stderr, f"Error: Unknown command {args.command!r}\n")
            return 2
        rendered = format_json(report) if args.format == "json" else format_text(report)
    except (ValidationError, GitError) as exc:
        _write_safe(sys.stderr, f"Error: {sanitize_text_value(str(exc))}\n")
        return 2

    _write_safe(sys.stdout, rendered)
    return int(report["exit_code"])
