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
- **Phase 4 (PC-hosted Dashboard behind Cloudflare Access PIN): DONE (18/18 tests + verified live locally and via HTTPS).**
  - Pure Python 3.14 stdlib HTTP server (`dashboard/`, zero external deps, zero frontend build step) bound to loopback `127.0.0.1:8895` (`python -m dashboard`, launcher `scripts/run_dashboard.ps1`).
  - Features: Maker/Checker selectors (4 choices, identical blocked, agy-vs-agy allowed with same-model warning), Persistent vs. Round-robin mode (applies to next PR, shows locked in-flight vs. next PR), account expiry/promo clocks, on-demand active-only quota refresh (Claude + active `agy` account only, never switches accounts), paginated GitHub repo dropdown (owner+collaborator, private included, `nickweseman/makerchecker` excluded, archived disabled) with auto-label creation + contract-file check + clone prep on add, global FIFO queue, parked-item Reassign & pre-existing item Confirm buttons, audit log tail, and Cloudflare Access 302 session-expiry auto-reload.
  - Cloudflare provisioned in strict security order:
    1. Self-hosted Cloudflare Access app `Maker-Checker` (`c2d4bfd2-181e-4441-8857-318b8ffefa04`) on `makerchecker.nickweseman.com` (path blank, `Nick only` Allow policy, One-time PIN IdP, `730h` session, zero bypasses) created **first**.
    2. Tunnel `home-pc` (`5c0c4590-dbc0-450e-a1e8-2f944e552d1b`) ingress route `makerchecker.nickweseman.com -> http://127.0.0.1:8895` + proxied CNAME DNS record (`5ed4519069965135f406f85a7cd44d46`) created **second**.
  - Verified live:
    - Local `127.0.0.1:8895`: `/api/health` 200, `/api/state` 200, `/api/repos` returned 41 repos (2 private, `nickweseman/lift_log` present, `nickweseman/makerchecker` excluded), `/api/quotas/refresh` refreshed Claude + active `agy` without touching inactive accounts.
    - External HTTPS: unauthenticated `GET https://makerchecker.nickweseman.com/` and `GET https://makerchecker.nickweseman.com/api/health` both returned `HTTP/1.1 302 Found` redirecting to `winter-field-b9db.cloudflareaccess.com`.
    - Windows `gh.cmd` shim fix: added `find_gh_exe()` in `runner/github_ops.py` and used `gh api -X GET user/repos -f ...` (avoiding `&` in `cmd.exe`).
- **Phase 6 (End-to-end on Lift Log): IN PROGRESS (watch-list setup DONE; awaiting small feature issue to run the loop).**
  - Added `nickweseman/lift_log` (`test_command: "npm test"`) to the watch list via `POST http://127.0.0.1:8895/api/watched-repos` (persisted in `C:\Users\nickw\makerchecker\config.json`).
  - Auto-created all 4 state labels (`needs-maker`, `needs-checker`, `needs-nick`, `approved`) live on `nickweseman/lift_log`.
  - Isolated runner clone prepared at `C:\Users\nickw\makerchecker\repos\nickweseman__lift_log`.
  - Live `python -m runner once` polled `nickweseman/lift_log` cleanly (`status: idle`, `queue_len: 0`; 0 open issues/PRs on `lift_log`).
  - Live quota snapshot at handoff: `claude` 100% session / 97% weekly (`ok: true`); `agy:controlman756@gmail.com` 9.72% 5h (`< 20%`, resets `2026-12-28T04:29:38Z`, `ok: false`) / 77.26% weekly. `trumpernickel2@yahoo.com` and `nick.weseman@gmail.com` were ~99.9% in Phase 0.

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
- `dashboard/`: Phase 4 loopback dashboard (`server.py`, `__main__.py`, `static/index.html`, `static/style.css`, `static/app.js`).
- `scripts/`: PowerShell launchers (`run_dashboard.ps1`, `run_runner.ps1`).
- `tests/`: Unit & HTTP integration tests (`test_runner.py`, `test_dashboard.py` — `python -m unittest discover -s tests -v`).

## Where work picks up next

1. **Start the dashboard** (if not already running after restarting the session):
   - `.\scripts\run_dashboard.ps1` (binds `127.0.0.1:8895`, served at `https://makerchecker.nickweseman.com` behind Cloudflare Access PIN).
2. **Finish Phase 6 (Lift Log end-to-end verification)**:
   - `nickweseman/lift_log` is already watched, labeled, and cloned at `C:\Users\nickw\makerchecker\repos\nickweseman__lift_log`.
   - Have Muse (or Nick) file one small `needs-maker` issue on `nickweseman/lift_log` (remember: auto-merge to `master` auto-deploys to `lift.nickweseman.com`; keep sync/export format unchanged).
   - Verify **forced quota-park** recovery (label unchanged, pause comment posted, parked in dashboard, **Reassign to Current** unparks). Note: the runner will not switch `agy` accounts while the Antigravity GUI is open, so switch accounts outside the GUI or select the currently active `agy` account if it has >=20% 5h / >=15% weekly.
   - Verify **mid-round runner restart** recovery (kill runner/agent mid-round -> restart -> relaunches that round once; 2nd interruption escalates to `needs-nick`).
   - Run the full loop to completion (`.\scripts\run_runner.ps1` or `python -m runner once` per step): Maker opens PR -> Checker independently verifies & posts `VERDICT: APPROVED` -> Runner squash-merges & deletes branch -> Cloudflare Pages deploys `lift.nickweseman.com` -> confirm Muse sends summary (**Phase 5**).
3. **Optional operational follow-up**: install Windows Scheduled Tasks for `scripts/run_dashboard.ps1` and `scripts/run_runner.ps1` once Phase 6 passes end-to-end.
