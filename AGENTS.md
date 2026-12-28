# AGENTS.md

Maker-Checker Agent System (`makerchecker.nickweseman.com`, repo `nickweseman/makerchecker`).
Design spec: [maker-checker-spec.md](./maker-checker-spec.md).

## Status (as of 2026-12-27)

- **Phase 0 spike: 7/7 PASS.**
  - `agy` CLI `1.6.4` installed at `C:\Users\nickw\AppData\Local\agy\bin\agy.exe` (added to User PATH).
  - Verified live across all 3 accounts (`trumpernickel2@yahoo.com`, `nick.weseman@gmail.com`, `controlman756@gmail.com`): `switch-agy.ps1`, `agy usage --json`, and `agy -p ... --no-server` all follow the switched account.
- **Phase 1 (Issue/PR templates): DONE (verified live on GitHub).**
  - Public GitHub repo created at `https://github.com/nickweseman/makerchecker` (default branch `master`, remote `origin`).
  - Verified live via GitHub GraphQL API (`issueTemplates` + `pullRequestTemplates`): GitHub parses both `.github/ISSUE_TEMPLATE/maker-checker.md` (`"Maker-Checker Feature / Task"`, title prefix `"[MC] "`) and `.github/PULL_REQUEST_TEMPLATE.md`.
- **Phase 2 (Model-neutral `MAKER.md` & `CHECKER.md`): DONE (verified live on both `agy` and `claude`).**
  - Dry-run verified 4/4 live with the exact same role files fed to both CLIs:
    - `agy` Checker: `status=SUCCESS`, caught failing `A2`, exact final line `VERDICT: DEFECTS`.
    - `claude` Checker: `is_error=False`, caught failing `A2`, exact final line `VERDICT: DEFECTS`.
    - `agy` Maker: `status=SUCCESS`, output `Closes #42` + `A1`/`A2` evidence bundle, exact final line `MAKER_STATUS: READY`.
    - `claude` Maker: `is_error=False`, output `Closes #42` + `A1`/`A2` evidence bundle, exact final line `MAKER_STATUS: READY`.
  - **Phase 3 runner CLI invocation findings (verified live):**
    - Pipe large prompts via **stdin** on both CLIs to avoid Windows command-line quoting/length issues.
    - **`agy`**: `agy.exe --output-format json --no-server --disable-slash-commands` with prompt on stdin (omit `-p` when piping stdin, because `-p` consumes the next argument as its prompt string).
    - **`claude`**: `claude.exe -p --output-format json --no-session-persistence --strict-mcp-config --permission-prompts none` with prompt on stdin and `ANTHROPIC_API_KEY` unset.
    - **GitHub self-review gotcha**: Because both Maker and Checker authenticate as `nickweseman`, `CHECKER.md` instructs posting reviews via `gh pr comment` (not `gh pr review --approve`/`--request-changes`, which GitHub rejects on self-authored PRs).
- **Phase 3 (Python Runner on Nick's PC): DONE (14/14 unit tests + verified live).**
  - Pure Python 3.14 stdlib package (`runner/`), zero external dependencies.
  - CLI commands: `python -m runner init-config`, `python -m runner status [--check-quota]`, `python -m runner ensure-labels <owner/repo>`, `python -m runner once`, `python -m runner run`.
  - Unit tests (`python -m unittest discover -s tests -v`): **14/14 passing** (config validation, `persistent`/`round_robin` persistence, agy/Claude quota thresholds, `ANTHROPIC_API_KEY` stripping, verdict/maker-status parsers, pre-existing item guard, quota parking + dashboard `reassign_requests`, 3-round defect cap, unparseable-verdict single retry, read-only checker discard+flag, crash recovery relaunch-once-then-escalate, merge gate squash-merge + conflict-to-maker routing).
  - Verified live on this PC: `init-config`, `status --check-quota` (live `CredReadW` active account `controlman756@gmail.com`, GUI process/window detection, live Claude + active agy quotas), and `once` (atomic `config.json`/`state.json` under `C:\Users\nickw\makerchecker\`).

## Phase 0 Spike Results (2026-12-27)

| # | Check | Status | Verified Findings |
|---|---|---|---|
| 1 | `agy -p` / `agy usage` follow `switch-agy.ps1` on all 3 accounts | **PASS** | Verified live across all 3 accounts (`trumpernickel2@yahoo.com`, `nick.weseman@gmail.com`, `controlman756@gmail.com`): each switch returned distinct `reset_time` / `remaining_fraction` from `agy usage --json` and `status=SUCCESS response=OK` from `agy -p "Reply with just the word OK" --output-format json --no-server`. **Phase 3 runner note:** `C:\dev\tools\switch-agy.ps1` relaunches `Antigravity.exe` at the end (which popped up a Welcome prompt on each switch). The runner should switch headless WITHOUT relaunching the GUI (using `agy-switch.exe switch <email> --target agy` + restoring `gemini:antigravity-unified-<email>`, or a `-NoRelaunch` mode) when Antigravity GUI is not running. |
| 2 | Read active `agy` account | **PASS** | Live credential-store read from Windows Credential Manager target `gemini:antigravity-unified` (`CredRead`, type `1`, UTF-8 JSON `id_token_email`) returned `controlman756@gmail.com` (`auth_method=consumer`, `unified=True`). Note: `agy-switch.exe current` is only its recorded state, not a live credential-store check; use `gemini:antigravity-unified` directly for the runner guard. |
| 3 | `agy usage --json` schema | **PASS** | Verified live (`agy 1.6.4`, 0 tokens, `duration_seconds: 0`). Returns JSON with `status: "SUCCESS"` and `command.data.groups[]` (`name: "Gemini Models"`, `buckets[]` containing `id: "gemini-weekly"` / `"gemini-5h"`, `window: "weekly"` / `"5h"`, `remaining_fraction` float 0..1, `reset_time` ISO-8601 UTC string). Also returns `"Claude and GPT models"` (`3p-weekly`, `3p-5h`). |
| 4 | Parse `claude -p "/usage"` | **PASS** | `claude.exe` is not on `PATH`; found bundled with Claude Desktop at `%LOCALAPPDATA%\Claude-Data\*\claude-code\*\*\claude.exe` (currently `2.1.355`, matching `Find-ClaudeExe` in `C:\dev\tools\quota.ps1`). Live run of `claude.exe -p "/usage" --output-format json --no-session-persistence --strict-mcp-config` succeeded in ~1.5s (`is_error: false`, `input_tokens: 0`, `output_tokens: 0`, `local_command: "usage"`, `credential_expires_at: "2027-01-24T10:46:57.402Z"`). Output lines (`Current session: 8% used ... resets ...`, `Current week (all models): 2% used ... resets ...`) parse cleanly with `C:\dev\tools\quota.ps1`'s regex (`left = floor(100 - used)`). Runner must unset `ANTHROPIC_API_KEY`. |
| 5 | Headless permission flags (both CLIs) | **PASS** | **Claude (`2.1.355`)**: `-p`/`--print`, `--output-format json`, `--no-session-persistence`, `--strict-mcp-config`, `--permission-prompts none`, `--permission-mode` (`bypassPermissions`, `acceptEdits`, `dontAsk`, `plan`), `--dangerously-skip-permissions`, `--allowedTools`, `--disallowedTools`. **`agy` (`1.6.4`)**: `-p`/`--print`, `--output-format json`, `--print-timeout <dur>`, `--no-server`, `--disable-slash-commands`, `--settings <json|file>`, `--dangerously-skip-permissions`, `--mode` (`accept-edits`, `auto`, `plan`), `--sandbox`. |
| 6 | Detect interactive Antigravity GUI use | **PASS** | `Get-Process -Name "Antigravity"` detects running GUI processes (main window has `MainWindowHandle != 0` and `MainWindowTitle`). Win32 `user32.dll!GetLastInputInfo` returns system idle time in ms. Runner can defer switching whenever `Antigravity` GUI is running. |
| 7 | Lift Log repo slug + test command | **PASS** | Repo: `nickweseman/lift_log` (default branch `master`, public, verified via `gh repo list`). Local reference checkout: `C:\dev\lift_log`. Test command: `npm test` (`node --test "tests/**/*.test.mjs"`) — verified live, 215/215 passing in ~2.0s. Also has `npm run format:check`. |

## Layout

- `maker-checker-spec.md`: Design spec (maintained by Muse).
- `.github/ISSUE_TEMPLATE/maker-checker.md`: Issue template with mini-spec, size/lane, binary acceptance criteria (`A1`, `A2`, ...), and verification/safety checks.
- `.github/PULL_REQUEST_TEMPLATE.md`: PR template with `Closes #<n>`, acceptance-criteria evidence bundle table, verification run, and maker checklist.
- `MAKER.md`: Model-neutral Maker instructions (branch `mc/issue-<n>`, rebase, evidence bundle, escalation rules, final `MAKER_STATUS: READY|NEEDS-NICK` line).
- `CHECKER.md`: Model-neutral Checker instructions (read-only verification, independent test run, `gh pr comment` review, exact final `VERDICT: APPROVED|DEFECTS|NEEDS-NICK` line).
- `runner/`: Phase 3 Python runner (`config.py`, `state.py`, `accounts.py`, `quota.py`, `adapters.py`, `github_ops.py`, `git_ops.py`, `loop.py`, `__main__.py`).
- `tests/test_runner.py`: Unit tests for runner guardrails, parsers, and state machine (`python -m unittest discover -s tests -v`).

## Where work picks up next

1. **Phase 4**: PC-hosted dashboard at `makerchecker.nickweseman.com` (loopback bind, Cloudflare Access PIN first, then tunnel route) reading `%USERPROFILE%\makerchecker\state.json` and writing `%USERPROFILE%\makerchecker\config.json` (maker/checker selectors, persistent/round-robin mode, GitHub repo dropdown + watch list, quota + account-expiry display, parked-item Reassign button, pre-existing item confirmation).
2. **Phase 5**: Muse scheduled poll for merged / `needs-nick` across watched repos.
3. **Phase 6**: Add `nickweseman/lift_log` to the watch list and run one small feature end-to-end (plus forced quota-park and mid-round restart recovery tests).
