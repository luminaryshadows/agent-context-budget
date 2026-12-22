"""Output formatters for check and compare reports."""

from __future__ import annotations

import json
import unicodedata
from typing import Any


def sanitize_text_value(value: str) -> str:
    """Escape control and nonprintable Unicode characters while keeping printable text readable."""
    out: list[str] = []
    for ch in value:
        code = ord(ch)
        if ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        elif code < 0x20 or 0x7F <= code <= 0x9F:
            out.append(f"\\x{code:02x}")
        else:
            cat = unicodedata.category(ch)
            if cat.startswith("C") or cat in ("Zl", "Zp"):
                if code <= 0xFFFF:
                    out.append(f"\\u{code:04x}")
                else:
                    out.append(f"\\U{code:08x}")
            else:
                out.append(ch)
    return "".join(out)


def format_json(report: dict[str, Any]) -> str:
    """Render a report dictionary as pretty-printed ASCII-escaped JSON."""
    return json.dumps(report, indent=2, ensure_ascii=True) + "\n"


def _format_signed_delta(value: int) -> str:
    return f"+{value}" if value > 0 else str(value)


def _format_instructions(lines: list[str], instructions: list[dict[str, Any]], indent: str) -> None:
    if not instructions:
        lines.append(f"{indent}Instructions: (none)")
        return
    lines.append(f"{indent}Instructions:")
    for inst in instructions:
        lines.append(
            f"{indent}  - {sanitize_text_value(inst['path'])} [{inst['status']}] "
            f"size={inst['size_bytes']}B included={inst['included_bytes']}B "
            f"truncated={inst['truncated_bytes']}B skipped={inst['skipped_bytes']}B"
        )


def _format_ignored(lines: list[str], ignored: list[dict[str, Any]], indent: str) -> None:
    if not ignored:
        return
    lines.append(f"{indent}Ignored entries:")
    for entry in ignored:
        lines.append(
            f"{indent}  - {sanitize_text_value(entry['path'])} ({entry['reason']}, mode={entry['mode']})"
        )


def _format_model_notes(lines: list[str], model: dict[str, Any]) -> None:
    lines.append("")
    lines.append("Model Notes:")
    lines.append(
        f"  - Model: {model['name']} (metadata_only={model['metadata_only']}, "
        f"reads_file_contents={model['reads_file_contents']}, "
        f"follows_symlinks={model['follows_symlinks']}, "
        f"follows_submodules={model['follows_submodules']})"
    )
    lines.append(f"  - Override rule: {model['override_rule']}")
    for caveat in model.get("caveats", []):
        lines.append(f"  - {caveat}")


def _format_check_text(report: dict[str, Any]) -> str:
    summary = report["summary"]
    lines: list[str] = [
        f"Command: check | Status: {report['status']}",
        f"Ref: {sanitize_text_value(report['ref'])} ({report['tree_oid']})",
        f"Budget: {report['budget_bytes']} bytes",
        (
            f"Summary: paths_checked={summary['paths_checked']}, "
            f"over_budget_paths={summary['over_budget_paths']}, "
            f"max_total={summary['max_total_bytes']}B, "
            f"max_included={summary['max_included_bytes']}B, "
            f"max_truncated={summary['max_truncated_bytes']}B, "
            f"max_skipped={summary['max_skipped_bytes']}B"
        ),
    ]

    for item in report["results"]:
        lines.append("")
        flag = "OVER_BUDGET" if item["over_budget"] else "OK"
        lines.append(
            f"Path: {sanitize_text_value(item['path'])} "
            f"(scope={sanitize_text_value(item['scope_dir'])}, status={flag})"
        )
        lines.append(
            f"  Bytes: total={item['total_bytes']}B, included={item['included_bytes']}B, "
            f"truncated={item['truncated_bytes']}B, skipped={item['skipped_bytes']}B, "
            f"remaining={item['remaining_bytes']}B"
        )
        _format_instructions(lines, item["instructions"], indent="  ")
        _format_ignored(lines, item["ignored_entries"], indent="  ")

    _format_model_notes(lines, report["model"])
    return "\n".join(lines) + "\n"


def _format_compare_text(report: dict[str, Any]) -> str:
    summary = report["summary"]
    changed_dirs = ", ".join(
        sanitize_text_value(d) for d in report["changed_instruction_dirs"]
    ) or "(none)"
    lines: list[str] = [
        f"Command: compare | Status: {report['status']} | Mode: {report['selection_mode']}",
        f"Base: {sanitize_text_value(report['base_ref'])} ({report['base_tree_oid']})",
        f"Head: {sanitize_text_value(report['head_ref'])} ({report['head_tree_oid']})",
        f"Budget: {report['budget_bytes']} bytes",
        f"Changed instruction dirs: {changed_dirs}",
        (
            f"Summary: paths_compared={summary['paths_compared']}, "
            f"explicit={summary['explicit_paths']}, "
            f"changed={summary['changed_paths']}, "
            f"impacted_unchanged={summary['impacted_unchanged_paths']}, "
            f"over_budget={summary['over_budget_paths']}, "
            f"regressed={summary['regressed_paths']}, "
            f"resolved={summary['resolved_paths']}"
        ),
    ]

    if not report["results"]:
        lines.append("")
        lines.append("No changed or impacted paths found between base and head.")

    for item in report["results"]:
        base = item["base"]
        head = item["head"]
        lines.append("")
        lines.append(
            f"Path: {sanitize_text_value(item['path'])} (reason={item['selection_reason']}, "
            f"status={item['status']}, regression={item['is_regression']})"
        )
        lines.append(
            f"  Deltas: total={_format_signed_delta(item['delta_total_bytes'])}B, "
            f"included={_format_signed_delta(item['delta_included_bytes'])}B, "
            f"truncated={_format_signed_delta(item['delta_truncated_bytes'])}B, "
            f"skipped={_format_signed_delta(item['delta_skipped_bytes'])}B, "
            f"overflow={_format_signed_delta(item['delta_overflow_bytes'])}B"
        )
        lines.append(
            f"  Base (scope={sanitize_text_value(base['scope_dir'])}): total={base['total_bytes']}B, "
            f"included={base['included_bytes']}B, truncated={base['truncated_bytes']}B, "
            f"skipped={base['skipped_bytes']}B"
        )
        _format_instructions(lines, base["instructions"], indent="    ")
        _format_ignored(lines, base["ignored_entries"], indent="    ")
        lines.append(
            f"  Head (scope={sanitize_text_value(head['scope_dir'])}): total={head['total_bytes']}B, "
            f"included={head['included_bytes']}B, truncated={head['truncated_bytes']}B, "
            f"skipped={head['skipped_bytes']}B"
        )
        _format_instructions(lines, head["instructions"], indent="    ")
        _format_ignored(lines, head["ignored_entries"], indent="    ")

    _format_model_notes(lines, report["model"])
    return "\n".join(lines) + "\n"


def format_text(report: dict[str, Any]) -> str:
    """Render a check or compare report as human-readable text."""
    command = report.get("command")
    if command == "check":
        return _format_check_text(report)
    if command == "compare":
        return _format_compare_text(report)
    raise ValueError(f"Unsupported report command: {command!r}")
