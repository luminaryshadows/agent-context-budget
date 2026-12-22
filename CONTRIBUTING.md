# Contributing to agent-context-budget

Thank you for your interest in contributing to `agent-context-budget`!

## Development Setup & Running Tests

`agent-context-budget` requires **Python 3.11+** and has **zero third-party dependencies**. You can run the full test suite directly with the standard library `unittest` runner:

```bash
python -m unittest discover -s tests -v
```

You can also run the CLI directly from the repository root without installing:

```bash
python -m agent_context_budget --help
```

## Core Design & Security Invariants

All contributions must preserve the following invariants:

1. **Zero dependencies / stdlib-only**: Do not add third-party runtime or test dependencies. Everything must run using Python 3.11+ standard library modules.
2. **Metadata-only security invariant**:
   - Never read or output Git blob/file contents (only `git ls-tree -r -l -z --full-tree` and `git rev-parse --verify` metadata).
   - Always invoke Git via `resolve_git_executable` with `--no-lazy-fetch`, `shell=False`, `stdin=subprocess.DEVNULL`, and case-insensitively sanitized Git environment variables.
   - Never follow symlinks or submodules, and preserve all fail-closed resource/time bounds and generic error diagnostics (see [SECURITY.md](SECURITY.md)).
   - Strictly validate refs (reject leading `-`, unknown refs) and paths (reject `..`, absolute, UNC, and drive-prefixed paths).
3. **Cross-platform compatibility**: Code and tests must work cleanly on Windows, Linux, and macOS (handling path normalization and Git behavior consistently).

## Contribution Checklist

- [ ] Changes use Python 3.11+ stdlib only (no new dependencies).
- [ ] Metadata-only and subprocess safety invariants are preserved.
- [ ] `python -m unittest discover -s tests -v` passes.
- [ ] `python -m agent_context_budget --help` succeeds.
- [ ] Documentation (`README.md` / `CONTRIBUTING.md`) is updated if CLI flags or behavior changed.
