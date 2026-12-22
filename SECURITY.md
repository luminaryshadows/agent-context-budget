# Security Policy

## Supported Versions & Reporting

`agent-context-budget` is a local, dependency-free CLI tool. Security fixes are applied to the latest `0.1.x` release line on the main development branch.

To report a security vulnerability:
- Use a GitHub Private Security Advisory (if enabled on the hosted repository), or
- Contact the repository maintainers privately before disclosing publicly.

Please include reproduction steps, affected Git/Python versions, and any relevant CLI arguments or tree structures.

## Threat Model & Explicit Trust Boundaries

### In-Scope Mitigations

- **Trusted absolute `PATH` Git resolution**: `resolve_git_executable` never calls bare `"git"` or `shutil.which("git")`. It resolves only explicit absolute `PATH` entries (rejecting relative paths, empty entries, and Windows UNC paths) and requires strictly `git.exe` on Windows or `git` on POSIX.
- **Case-insensitive Git environment sanitization**: Strips any inherited environment variable starting with `GIT_` or `GCM_` (case-insensitively), plus `SSH_ASKPASS` and `SSH_ASKPASS_REQUIRE`, and explicitly sets `GIT_TERMINAL_PROMPT="0"`, `GCM_INTERACTIVE="never"`, `GIT_CONFIG_NOSYSTEM="1"`, `GIT_CONFIG_GLOBAL=os.devnull`, `GIT_NO_REPLACE_OBJECTS="1"`, and `GIT_ALLOW_PROTOCOL=""`.
- **Constrained Git invocation**: Every Git subprocess runs with `shell=False`, `bufsize=0` (unbuffered pipes), `stdin=subprocess.DEVNULL`, `--no-lazy-fetch`, `--no-replace-objects`, `--no-pager`, `-c core.fsmonitor=false`, `-c core.untrackedCache=false`, `-c protocol.allow=never`, `-c credential.helper=`, and `-c gpg.program=`.
- **Fail-closed pipe, resource, & algorithmic bounds**:
  - `GIT_TIMEOUT_SECONDS = 30.0`
  - `MAX_GIT_STDOUT_BYTES = 32 MiB` (`33,554,432` bytes)
  - `MAX_GIT_STDERR_BYTES = 64 KiB` (`65,536` bytes)
  - `MAX_REF_BYTES = 1024`
  - `MAX_PATH_BYTES = 4096`
  - `MAX_PATH_DEPTH = 128`
  - `MAX_RAW_PATHS = 20,000`
  - `MAX_TOTAL_INPUT_PATH_BYTES = 4 MiB` (`4,194,304` bytes)
  - `MAX_TREE_ENTRIES = 250,000`
  - `MAX_TREE_DIRS = 250,000`
  - `MAX_TREE_DIR_PREFIX_BYTES = 32 MiB` (`33,554,432` bytes per tree, conservative Python Unicode bytes, shared prefixes deduplicated)
  - `MAX_REPORT_TARGETS = 10,000`
  - `MAX_REPORT_ANCESTOR_SLOTS = 200,000`
  - `MAX_REPORT_PREFIX_BYTES = 16 MiB` (`16,777,216` bytes)
  - `MAX_SERIALIZED_REPORT_BYTES = 64 MiB` (`67,108,864` bytes, enforced incrementally during JSON `iterencode` and text line generation before emitting output)
  - These are bounded stream, preflight, per-tree prefix, and serialized-report ceilings (not a global absolute process RAM guarantee).
  - Fails closed on `stdout` or `stderr` overflow, pipe `OSError`/reader exceptions, incomplete streams, or unfinished/blocked reader threads (never closing a live blocked reader pipe in the main thread, and never returning truncated output as success). Ancestor matching uses $O(\text{depth})$ set lookups with cycle guards, and preflight allocation checks run before building reports.
- **Strict metadata validation**: Rejects `ls-tree` output missing a trailing NUL terminator, invalid `(mode, obj_type)` pairs, invalid 40/64-hex lowercase OIDs via `fullmatch`, duplicate paths, missing/negative regular blob sizes, and `UnicodeEncodeError` on lone surrogates in refs or paths.
- **Sanitized CLI & Git diagnostics**: `_SafeArgumentParser` sanitizes `argparse` errors; Git errors are mapped to fixed, bounded generic diagnostics without echoing raw Git stderr (preventing credential, URL, or local path leaks).
- **Output safety**: Text output escapes control/nonprintable Unicode characters (LF/CR/tab/ESC/C0/C1/bidi/separators) while keeping valid printable Unicode readable; JSON output uses `ensure_ascii=True` for lossless `surrogateescape` round-tripping.
- **Non-traversal & metadata-only**: Ignores symlinks (`120000`) and submodules (`160000`), and never reads or prints blob file contents.

### Explicitly Out of Scope / Trust Assumptions

- **Host OS, Python runtime, and `PATH` executables**: The tool trusts the host OS, Python runtime, and executables located in explicit absolute `PATH` directories. Note that direct-child `proc.wait(timeout=...)` + `proc.kill()` cannot guarantee termination of arbitrary detached descendant processes.
- **Target `.git/` directory**: Git necessarily reads repo-local `.git/config` and `.git/objects/info/alternates` when opening a repository. Do **not** run `agent-context-budget` against untrusted `.git/` directories without OS/container sandboxing.
- **Metadata sensitivity**: Reports intentionally include repository paths, Git refs, and Git object IDs (OIDs), which may themselves be sensitive.
- **Conservative model**: Repo-local byte-budget approximation only; no global/user config, no vendor-runtime parity, and no guarantee of absolute security.

## Actual Findings Fixed in Hardening Pass

1. Replaced bare `"git"` / `shutil.which` lookup with `resolve_git_executable` enforcing explicit absolute `PATH` entries and `git.exe` (Windows) / `git` (POSIX).
2. Expanded Git env sanitization to case-insensitively strip all `GIT_*` and `GCM_*` variables plus `SSH_ASKPASS*`, and added `--no-replace-objects`, `--no-pager`, and `-c` overrides to every Git call.
3. Replaced unbounded `subprocess.run` with unbuffered (`bufsize=0`) streaming `Popen` capture, wall-clock timeout, and fail-closed `stdout`/`stderr` overflow, pipe `OSError`, and unfinished-reader handling.
4. Added strict `ls-tree` NUL-termination, `(mode, type)`, `fullmatch` OID, duplicate-path, and blob-size validation, plus `MAX_REF_BYTES` and `UnicodeEncodeError` handling.
5. Replaced quadratic ancestor prefix scanning with $O(\text{depth})$ set lookups, cycle guards, `MAX_RAW_PATHS` / `MAX_TOTAL_INPUT_PATH_BYTES` / `MAX_TREE_DIRS`, and preflight `MAX_REPORT_ANCESTOR_SLOTS` / `MAX_REPORT_PREFIX_BYTES` checks.
6. Replaced raw Git stderr echoing with fixed generic diagnostics and added `_SafeArgumentParser` for sanitized `argparse` errors.
7. Pinned GitHub Actions to 40-char commit SHAs (`v4.4.0` / `v5.6.0`), set `permissions: {}` at workflow level, `persist-credentials: false`, `timeout-minutes: 15`, `PIP_NO_INDEX=1`, and hash-pinned `setuptools==84.2.1` fallback for mandatory offline wheel smoke testing.

## 50-Check Security Audit Matrix

`Tested` entries below correspond to the verified local 53-test `unittest` suite (`python -m unittest discover -s tests -v`).

### MITRE 2026 CWE Top 25 (#1–#25)

| # | Check / CWE | Status | Evidence / Rationale |
| --- | --- | --- | --- |
| 1 | CWE-79 Cross-site Scripting (XSS) | N/A | CLI tool only; no HTML/DOM rendering. |
| 2 | CWE-78 OS Command Injection | Tested | `shell=False`, explicit arg lists, `--end-of-options`, validated refs/paths. |
| 3 | CWE-89 SQL Injection | N/A | No SQL database or query engine. |
| 4 | CWE-306 Missing Authentication | N/A | Local CLI tool; Git interactive auth disabled. |
| 5 | CWE-284 Improper Access Control | N/A | Operates on caller-accessible local Git repositories. |
| 6 | CWE-94 Code Injection | N/A | No `eval`/`exec` or dynamic code loading. |
| 7 | CWE-22 Path Traversal | Tested | Rejects `..`, absolute/UNC/drive paths (including `./C:/foo`), and NUL/CR/LF. |
| 8 | CWE-502 Deserialization of Untrusted Data | N/A | No `pickle`/`marshal`/`yaml`; `json.dumps` output only. |
| 9 | CWE-416 Use After Free | N/A | Managed Python memory; no manual `free()`. |
| 10 | CWE-862 Missing Authorization | N/A | Local CLI operating on user-accessible repo. |
| 11 | CWE-20 Improper Input Validation | Tested | Strict validation for `--path`, `--ref`, `--budget`, `--repo`, and `ls-tree` records. |
| 12 | CWE-787 Out-of-bounds Write | N/A | Pure Python 3.11+ stdlib; no native memory buffers. |
| 13 | CWE-918 Server-Side Request Forgery | Static checked | `--no-lazy-fetch`, `GIT_ALLOW_PROTOCOL=""`, `-c protocol.allow=never`. |
| 14 | CWE-287 Improper Authentication | N/A | No authentication system; `GIT_TERMINAL_PROMPT=0`, `GCM_INTERACTIVE=never`. |
| 15 | CWE-434 Unrestricted Upload | N/A | No file upload functionality. |
| 16 | CWE-122 Heap-based Buffer Overflow | N/A | Pure Python; no C extensions or manual heap buffers. |
| 17 | CWE-288 Auth Bypass Using Alternate Path | N/A | No authentication system. |
| 18 | CWE-269 Improper Privilege Management | N/A | Runs with caller's privileges; CI uses `permissions: {}` / `contents: read`. |
| 19 | CWE-121 Stack-based Buffer Overflow | N/A | Pure Python; no C extensions or stack buffers. |
| 20 | CWE-125 Out-of-bounds Read | N/A | Managed Python memory; bounded slicing. |
| 21 | CWE-200 Exposure of Sensitive Information | Tested | Never reads blob contents; generic Git errors avoid leaking stderr/URLs/credentials. |
| 22 | CWE-863 Incorrect Authorization | N/A | No multi-user authorization model. |
| 23 | CWE-693 Protection Mechanism Failure | Tested | Fail-closed on `--no-lazy-fetch` unsupported, pipe `OSError`, and stream overflow. |
| 24 | CWE-77 Command Injection | Tested | `--end-of-options` and leading-dash ref rejection prevent option injection. |
| 25 | CWE-98 Improper Control of Filename for Include | N/A | No dynamic PHP/file include or template inclusion. |

### Project-Specific Security & Supply-Chain Checks (#26–#50)

| # | Check / Control | Status | Evidence / Rationale |
| --- | --- | --- | --- |
| 26 | Trusted `PATH` Git Resolution (CWE-426/427) | Tested | `resolve_git_executable` rejects CWD, relative/UNC `PATH`, and non-`.exe` on Windows. |
| 27 | Log / Terminal Escaping (CWE-117) | Tested | `sanitize_text_value` escapes LF/CR/tab/ESC/C0/C1/bidi/separators in text output. |
| 28 | Error Info Exposure & `argparse` (CWE-209) | Tested | Generic bounded Git diagnostics; `_SafeArgumentParser` sanitizes CLI errors. |
| 29 | Timeout & Bounded Stdout/Stderr (CWE-400) | Tested | `GIT_TIMEOUT_SECONDS`, `MAX_GIT_STDOUT_BYTES`, `MAX_GIT_STDERR_BYTES` fail closed. |
| 30 | Preflight Allocation Bounds (CWE-770) | Tested | `MAX_RAW_PATHS`, `MAX_TOTAL_INPUT_PATH_BYTES`, `MAX_REPORT_ANCESTOR_SLOTS`, `MAX_REPORT_PREFIX_BYTES`. |
| 31 | Symlink / Submodule Non-Traversal (CWE-59) | Tested | Symlinks (`120000`) and gitlinks (`160000`) are ignored, never followed. |
| 32 | Argument Injection (CWE-88) | Tested | `--end-of-options` on `rev-parse`/`ls-tree`; leading `-` and `:` rejected in refs. |
| 33 | Environment Sanitization (CWE-15) | Tested | Case-insensitive stripping of `GIT_*`, `GCM_*`, `SSH_ASKPASS*` env vars. |
| 34 | Stream/Unicode Fail-Closed (CWE-755) | Tested | Pipe `OSError`, unfinished readers, `UnicodeDecodeError`, `UnicodeEncodeError` fail closed. |
| 35 | Linear Ancestor Lookup (CWE-1050) | Tested | $O(\text{depth})$ ancestor set lookup with cycle guards; `MAX_PATH_DEPTH = 128`. |
| 36 | Replace Refs Ignored | Tested | `--no-replace-objects` and `GIT_NO_REPLACE_OBJECTS=1` ignore `git replace` refs. |
| 37 | Truncation-as-Success Prevention | Tested | Missing NUL terminator or stdout/stderr overflow fails closed with `GitError`. |
| 38 | Metadata Integrity (Dup/Mode/OID) | Tested | Rejects duplicate paths, invalid `(mode, type)`, and non-`fullmatch` OIDs. |
| 39 | Reversible `ensure_ascii=True` JSON | Tested | `json.dumps(..., ensure_ascii=True)` preserves `surrogateescape` round-tripping. |
| 40 | Unbuffered Pipe Blocked-Reader Safety | Tested | `bufsize=0`; never closes a live blocked reader pipe in the main thread. |
| 41 | Contributor Fixture Isolation | Tested | `tests/helpers.py` uses `sanitized_fixture_git_env` and `core.hooksPath` empty dir. |
| 42 | Zero Runtime Dependencies | Tested | `dependencies = []`; stdlib-only runtime and `unittest` suite. |
| 43 | CI Pinned Action SHAs | Tested | `actions/checkout` (`v4.4.0`) and `actions/setup-python` (`v5.6.0`) pinned to 40-char SHAs. |
| 44 | CI Least Privilege & No Cred Persist | Tested | `permissions: {}` at workflow level, `contents: read` on job, `persist-credentials: false`. |
| 45 | CI Job Timeout | Tested | `timeout-minutes: 15` on CI `test` job. |
| 46 | CI Hash-Pinned `setuptools` & Offline Wheel | Tested | `setuptools==84.2.1` SHA-256 hash-pinned fallback + `PIP_NO_INDEX=1` wheel smoke test (static CI policy tested; live GitHub Actions runner execution pending push). |
| 47 | ReDoS Resistance (CWE-1333) | Static checked | Simple anchored regexes (`_OID_RE`, `_DRIVE_PREFIX_RE`) with no nested quantifiers. |
| 48 | `stdin` & Handle Cleanup | Static checked | `stdin=subprocess.DEVNULL`; pipes closed in `finally` when reader threads exit. |
| 49 | `.git/config` & Alternates Trust Boundary | Residual | Git necessarily reads repo-local `.git/config` and alternates; isolate untrusted `.git/`. |
| 50 | Host OS / Python / `PATH` Trust Boundary | Residual | Trusts host OS, Python runtime, and executables in explicit absolute `PATH` directories. |
