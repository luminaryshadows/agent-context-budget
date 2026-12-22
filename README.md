# agent-context-budget

A dependency-free Git tree metadata CLI to audit nested `AGENTS.md` / `AGENTS.override.md` scope and instruction context-size regressions before and after commits.

## Problem Statement

In repositories that use nested `AGENTS.md` and `AGENTS.override.md` files, instruction context grows across directory hierarchies. Adding or expanding an instruction file at a parent or leaf directory can silently push target files over an agent's context budget, or introduce unexpected scope overrides. `agent-context-budget` audits effective instruction scope and byte budgets directly from Git tree metadata so you can catch regressions early in local workflows and CI.

## Key Properties

- **Python 3.11+ stdlib-only**: Zero third-party runtime or test dependencies.
- **Metadata-only inspection**: Evaluates Git tree metadata (`git ls-tree -r -l -z --full-tree` and `git rev-parse --verify`) without reading blob file contents (Git itself still reads repo-local `.git/config` and alternates; see Trust assumptions below).
- **Never reads or outputs file contents**: Only file paths, object modes/types, and byte sizes are inspected.
- **Safe by construction**: Never follows symlinks or submodules, invokes Git with `shell=False` and `--no-lazy-fetch`, disables interactive auth (`GIT_TERMINAL_PROMPT=0`, `GCM_INTERACTIVE=never`), and sanitizes inherited Git environment variables.

## Git & Offline / Partial-Clone Requirements

- Requires modern Git supporting `--no-lazy-fetch` (Git 2.47+), `--no-replace-objects`, `--full-tree`, and `--end-of-options`.
- `resolve_git_executable` locates `git.exe` (Windows) or `git` (POSIX) strictly from explicit absolute `PATH` entries (rejecting relative `PATH`, CWD lookup, Windows UNC paths, and non-`.exe` binaries).
- Every Git command runs with `--no-lazy-fetch`, `--no-replace-objects`, `--no-pager`, `-c protocol.allow=never`, `-c core.fsmonitor=false`, `-c credential.helper=`, and a case-insensitively sanitized environment (stripping inherited `GIT_*`, `GCM_*`, and `SSH_ASKPASS*`).
- In partial or promisor clones where required blob size metadata is missing—or on older Git versions without `--no-lazy-fetch`—the tool fails closed with exit code `2` rather than triggering network fetches.
- `--repo PATH` may point to the repository root or any nested subdirectory; `git ls-tree --full-tree` always audits the full repository tree from root.
- **Resource & time bounds**: Enforces bounded stream, preflight, per-tree prefix, and serialized-report ceilings (not a global absolute process RAM guarantee): fails closed on timeouts (`30.0s` direct-child `proc.wait` + `proc.kill`, which cannot guarantee termination of arbitrary detached descendant processes), oversized Git stdout (`32 MiB`) or stderr (`64 KiB`), stream read errors or incomplete/unfinished readers, oversized refs (`1024` bytes), path length/depth (`4096` bytes / `128` segments), raw input paths (`20,000` / `4 MiB`), tree entries/dirs (`250,000`), per-tree directory-prefix bytes (`32 MiB`), report targets (`10,000`), aggregate ancestor slots (`200,000`), aggregate prefix bytes (`16 MiB`), and serialized report output (`64 MiB`, enforced incrementally during JSON `iterencode` and text line generation before emitting output).
- **Trust assumptions**: Trusts the host OS, Python runtime, executables in explicit absolute `PATH` directories, and the target `.git/` directory itself (Git necessarily reads repo-local `.git/config` and `.git/objects/info/alternates`). Do not run against untrusted `.git/` directories without OS/container isolation. See [SECURITY.md](SECURITY.md) for the full threat model.

## Usage

You can run the CLI directly from the repository root without installing:

```bash
python -m agent_context_budget --help
```

Or install it locally (for example, in editable mode) to use the `agent-context-budget` console script:

```bash
pip install --no-build-isolation --no-deps -e .
agent-context-budget --help
```

## CLI Reference & Examples

Top-level option:
- `--version`: Print the CLI version and exit (`agent-context-budget --version`).

Subcommand option (passed after `check` or `compare`):
- `--repo PATH`: Path to the Git repository (default: `.`), e.g. `agent-context-budget check --repo /path/to/repo ...`.

### `check`

Audit one or more target paths at a specific Git ref against a byte budget:

```bash
agent-context-budget check --ref HEAD --budget 32768 --path src/main.py --path docs/guide.md
```

Output structured JSON for CI or downstream tooling:

```bash
agent-context-budget check --ref HEAD --budget 32768 --path src/main.py --format json
```

### `compare`

Compare two Git refs (`--base` and `--head`) to detect instruction budget regressions:

```bash
agent-context-budget compare --base main --head feature --budget 32768
```

When `--path` is omitted, `compare` automatically selects:
1. Changed paths between `--base` and `--head`, and
2. Unchanged regular files located under changed instruction directories (directories whose `AGENTS.md` or `AGENTS.override.md` changed).

You can also scope `compare` to explicit target paths and request JSON output:

```bash
agent-context-budget compare --base main --head feature --budget 32768 --path src/main.py --format json
```

## Scope & Budget Model

- **Per-directory walk**: For each target path, the tool walks from the repository root (`.`) down to the target's scope directory.
- **Override precedence**: In each directory along the walk, `AGENTS.override.md` is preferred when nonempty (`> 0` bytes); otherwise, the tool falls back to `AGENTS.md` when `AGENTS.override.md` is empty or absent.
- **Byte accounting**: Each audited target reports `included_bytes`, `truncated_bytes`, and `skipped_bytes`, satisfying:
  ```text
  total_bytes == included_bytes + truncated_bytes + skipped_bytes
  ```

## Conservative Model & Non-Guarantees

- This tool implements a **conservative, repo-local byte-budget model** based strictly on Git tree metadata (`git ls-tree -r -l -z --full-tree`), **not** file contents.
- **No global/user configuration**: Does not read `~/.codex/...` or any user-level instruction files.
- **No untracked or working-tree files**: Audits committed Git tree objects at the specified refs only.
- **No environment overrides**: Does not model environment-variable overrides.
- **No separator/join byte modeling**: Does not add estimated separator or formatting bytes between concatenated instruction files.
- **No UTF-8 character-boundary truncation modeling**: Truncation is accounted purely in raw bytes from Git tree object sizes.
- **No vendor-specific runtime parity guarantees**: Results are a deterministic repo-local approximation and do not guarantee exact parity with any specific agent runtime.

## `compare` Exit Code `1` & Deletion Semantics

- `compare` exits `1` whenever **any** enforced path exceeds `--budget` at `--head`, including pre-existing non-regression over-budget paths (`over_budget_unchanged` and `over_budget_improved`), not only newly regressed paths.
- **Auto-selection mode** (no `--path`): Files deleted in `--head` (`deleted_in_head`) or replaced by an ignored non-regular entry such as a symlink or submodule (`replaced_with_non_regular`) remain in the report (showing base and hypothetical head directory scope) but are excluded from exit-`1` enforcement. Regular-to-non-regular transitions on instruction files (`AGENTS.md` / `AGENTS.override.md`) still trigger evaluation of impacted unchanged regular descendants.
- **Explicit `--path` mode**: Hypothetical scope at `--head` is intentionally evaluated and enforced even if the path is absent in `--head` (JSON output includes `exists_in_base` and `exists_in_head` flags).

## Security, Validation & Output Safety

- **Strict path & ref validation**: `--path` rejects traversal (`..`), absolute/UNC/drive paths (including normalized forms like `./C:/foo`), and `NUL`/`CR`/`LF` control characters; other control/nonprintable characters in paths or Git tree entries are safely escaped in text output (and ASCII-escaped in JSON) while valid printable Unicode remains readable. Refs reject leading `-`, whitespace, control/nonprintable characters, colon revision syntax (`HEAD:subdir`, `:0:file`), and invalid object IDs.
- **Tree-entry safety & metadata sensitivity**: Ignores symlinks and submodules (gitlinks), and never reads or prints file contents. Note that metadata reports still contain **paths, refs, and Git object IDs (OIDs)**, which may themselves be sensitive.
- **Generic bounded error diagnostics**: Git errors are mapped to fixed, bounded generic messages without echoing raw Git stderr (preventing credential, URL, or local path leaks).
- **Output safety**:
  - Text output escapes control and nonprintable Unicode characters (LF, CR, tab, ESC, C0/C1, bidi, separators) to prevent terminal or CI log injection while keeping valid Unicode readable.
  - JSON output uses `ensure_ascii=True` so invalid UTF-8 paths (decoded via `surrogateescape`) remain lossless and reversible via `\udcXX` escapes.

## Exit Codes

| Exit Code | Meaning |
| --- | --- |
| `0` | Success / all audited targets are within budget (no regression). |
| `1` | Budget issue or regression detected. |
| `2` | Invocation, argument validation, or Git error. |

## Running Tests

Run the stdlib `unittest` suite (currently 53 tests):

```bash
python -m unittest discover -s tests -v
```
