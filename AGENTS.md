# AGENTS.md

Maker-Checker Agent System (`makerchecker.nickweseman.com`, repo `nickweseman/makerchecker`).
Design spec: [maker-checker-spec.md](./maker-checker-spec.md).

## Status (as of 2026-12-31)

- **Quota cards show Weekly first (2026-12-31, `ca79cfd`): LIVE.** `renderQuota()` in `dashboard/static/app.js` puts the weekly window on top of every card, then session/5h, whatever order the provider reports. Display only; `state.json` and the API keep provider order. Grok reports only a weekly window, so its card has one bar.
  - **Verified:** 170/170 Python tests, including 11/11 checks in `tests/test_dashboard_refresh.mjs` (the new one fails without the fix), and bar order on all five live cards at `127.0.0.1:8895` in the built-in Chromium (`app.js?v=f97e78d2e3`). External `/` 302. **Not verified:** Edge.
- **Build-only artifact delivery gate, CI-only round-cap guardrail, and Needs Nick visibility (2026-12-30, `d804fe2`): DASHBOARD LIVE since 2026-12-30 22:15 Central; RUNNER LIVE (seen idle on `ca79cfd` on 2026-12-31).**
  - Why: on `lift_log_native#9` (PR #10), `ios.yml` bundled IPA packaging and simulator tests in one workflow, simulator starvation killed the IPA, checker DEFECTed for missing CI evidence with no code defects, the 3-round cap flipped PR #10 to `needs-nick`, and `needs-nick` items vanished from the dashboard/queue.
  - **Native repo workflow split (`lift_log_native` `master` `46c280a`, `body_tracker_native` `ci-build` `c4e215d`):** extracted dedicated `IPA Build` (`.github/workflows/ipa-build.yml`, with `workflow_dispatch` build-only trigger, zero simulator/UI tests) from simulator test workflows (`iOS Simulator Tests` in `ios.yml`, `iOS PR Tests` in `ipa-pr.yml`). `IPA Inspection` / `report-pr` run immediately after `IPA Build` without waiting on simulator tests.
  - **Artifact delivery gate (`MAKER.md`, `CHECKER.md`, `.github/ISSUE_TEMPLATE/maker-checker.md`, `runner/adapters.py`, `runner/ci.py`, `runner/loop.py`):** for downloadable artifact deliverables (IPA/APK/binary), build + artifact + inspection is the delivery gate and test failures are non-blocking known limits unless the issue explicitly says tests gate (or carries `tests-gate`). `ci.classify_workflow_lane`, `ci.classify_job_lane`, `ci.summarize_ci_lanes`, and `ci.evaluate_checks(..., artifact_only=True)` separate build-artifact status from test status.
  - **Round-cap CI-only guardrail (`runner/config.py`, `runner/state.py`, `runner/loop.py`, `dashboard/server.py`, `dashboard/mcp.py`):** added `ci-blocked` state label (`STATE_LABELS`), `extra_round_grants` config, and `authorize_extra_rounds` MCP/API endpoint. When the round cap is hit with no blocking code defects and blocker = CI capacity/evidence only (`BLOCKER_KIND: CI_ONLY` or heuristic match), the runner auto-authorizes +1 extra round (up to `MAX_AUTO_CI_ROUND_GRANTS = 2`) without gating Nick, then labels `ci-blocked` (kept visible in `parked` and `queue`, never `needs-nick` / never emails Nick). CI capacity exhaustion after 3 auto-reruns also labels `ci-blocked` instead of `needs-nick`.
  - **Needs Nick visibility & one-click actions (`runner/loop.py`, `runner/notify.py`, `dashboard/server.py`, `dashboard/mcp.py`, `dashboard/static/index.html`, `dashboard/static/app.js`):** every poll populates `state["needs_nick"]` across watched repos (reason category, reason, rounds used, parked time + age, checker verdict summary, GitHub URL). Pinned `#needs-nick` section at top of dashboard (above slots/queue) with one-click `Flip → needs-maker`, `Flip → needs-checker`, `Park`, and `Close` actions (`POST /api/needs-nick/action`, MCP `resolve_needs_nick`, and `get_queue.needs_nick`). Escalation emails link directly to `https://makerchecker.nickweseman.com/#needs-nick`. Dashboard also shows Build/Artifact status separately from Tests status per item in Waiting on CI, Running Sessions, and Global Queue.
  - **Verified:** 170/170 unit & HTTP tests (`python -m unittest discover -s tests -q`, including `tests/test_artifact_and_needs_nick.py` and 10/10 checks in `tests/test_dashboard_refresh.mjs`), `node --check dashboard/static/app.js`, live `MakerChecker-Dashboard` restart (`127.0.0.1:8895/api/state` serving `asset_version=b72a9be7cf` and `needs_nick`), external `/` 302 and `/mcp` 401, and live `workflow_dispatch` on `nickweseman/lift_log_native` `ipa-build.yml` (run `52899936562`, `IPA Build` only, no simulator jobs).
  - **Not verified / picks up next:** Edge browser check (open tabs auto-reload to `app.js?v=b72a9be7cf` on next poll); a real item in the Needs Nick section (`state["needs_nick"]` was empty on 2026-12-31, and `lift_log_native` PR 10 is closed). `IPA Build` run `52899936562` failed only because GitHub never supplied a macOS runner; the later run `52905545861` on `mc/issue-9` succeeded (2026-12-31 UTC), so the split workflow builds.
- **Parallel checker + CI watching with SHA-pinned merge gate (2026-12-30, PR #8 `01bec54`, follow-up PR #9 `9e01d47`): LIVE on the laptop since 2026-12-30 19:55 Central.**
  - Why: `lift_log_native#9` (PR #10) sat `CI_PENDING` for 36+ minutes waiting on a GitHub macOS runner while checker hadn't started, even though checker is code review and does not need CI results to inspect the diff.
  - **Parallel start (`runner/loop.py`):** when a non-fast-lane maker exits `CI_PENDING` with an open PR, the runner flips `needs-maker` → `needs-checker` on the PR immediately while recording the CI watch (`parallel_checker: true`). `_dispatch()` no longer blocks `needs-checker` claims when `ci_pending` is active, and `_poll_ci()` also upgrades legacy/pre-PR `ci_pending` entries as soon as an open PR exists (PR #9 fixed `_upgrade_watch_to_parallel_checker()` for `find_open_pr_for_branch()` omitting `"state"` in `gh pr list --state open --json`). While a checker slot runs, `_poll_ci()` refreshes CI run status read-only without racing on labels.
  - **SHA-pinned merge gate & stale-verdict protection:** `_run_checker()` records `reviewed_sha` (`headRefOid`) before running and re-reads `headRefOid` on completion. If the PR head moved mid-review, the stale verdict (APPROVED, DEFECTS, or NEEDS-NICK) is ignored and logged (`checker_stale_verdict`) while keeping `needs-checker` so checker re-runs on the new head. On fresh `APPROVED`, `hist["approved_sha"]` is pinned; `_handle_approved_pr()` blocks merge unless BOTH `approved_sha == head` (otherwise flips back to `needs-checker`) AND CI is green on `head` (no active `ci_pending` watch + `_ci_gate()` green).
  - **CI failure after approval / DEFECTS:** if checker approves `head` and CI later fails on `head`, `_requeue_after_ci_failure()` (and `_ci_gate()`) clears `approved_sha`, increments `verdicts_count` (respecting `MAX_DEFECT_ROUNDS`), comments with run ID / failing job / step / log excerpt, and flips `approved` → `needs-maker`. If checker returns `DEFECTS` or `NEEDS-NICK`, the old CI watch is ended. Fast lane (`fast-lane` label) is unchanged.
  - **Dashboard (`dashboard/static/app.js`):** Running Sessions (`#inFlightBox`) and Waiting on CI (`#ciBox`) remain independently visible for the same item when overlapping, with cross-state pills (`CI waiting in parallel` on the slot card; `checker running (slot N)`, `checker approved · waiting on CI`, or `checker queued` on the CI row).
  - **Verified:** 165/165 unit & HTTP tests on `9e01d47` (`python -m unittest discover -s tests -q`, 36.6s, including `TestParallelCheckerAndCi` and 9/9 checks in `tests/test_dashboard_refresh.mjs`), `node --check dashboard/static/app.js`, safe restart of `MakerChecker-Dashboard` + `MakerChecker-Runner` with `slots == {}` (preserving both `body_tracker_native#5` and `lift_log_native#9`), external `/` 302 and `/mcp` 401. **Live overlap proven on `nickweseman/body_tracker_native#5` (PR #6):** entered `ci_pending` `2026-12-31T01:42:54Z` (`IPA Build & Verify` pending), flipped to `needs-checker (parallel with CI)` at `01:56:00Z`, Claude checker launched in Slot 1 at `01:57:24Z`/`01:57:29Z` (`pid: 32608`, `head_sha: 7793b265...`) while `IPA Build & Verify` stayed `pending` (`last_checked` updated read-only to `02:01:20Z`). Live `runner.commit` was `01bec54` while Slot 1 was running; `C:\dev\maker_checker` is on `master` at `9e01d47` and the runner self-updates when idle.
  - **Not verified:** Edge browser check (dashboard auto-reload picks up `app.js?v=7fadcf6913` on next poll).
- **Dashboard self-refresh, stale indicator, and deploy pickup (2026-12-30, PR #7 `00b0972`): LIVE on the laptop since 2026-12-30 19:11 Central.**
  - Why: the dashboard already polled `/api/state` every 15s, but poll failures were swallowed, there was no last-updated/stale indicator, a background tab could show old state until the next tick, and an already-open tab did not reliably pick up new JS/CSS after a deploy. The Grok `Inactive login` pill on 2026-12-30 came from stale JS in an already-open tab.
  - **Auto-refresh (`dashboard/static/app.js`):** visible tabs poll `GET /api/state` at most every 15s. Returning to the tab (`visibilitychange` to visible) and window `focus` fetch immediately. The poll is read-only: it never calls `/api/quotas/*`, never switches accounts, and never starts runner work. The manual Refresh button remains as a fallback.
  - **Visible liveness:** header pill `#updatedAt` shows `Updated HH:MM:SS CT` after each successful poll. A failed poll shows `#staleBanner` (`Connection lost — retrying, last updated HH:MM:SS CT`) and keeps the last successful Updated time; the next success clears the banner. Retries stay on the normal interval.
  - **Deploy pickup:** `/api/state` now also exposes `asset_versions` (`app.js` and `style.css` content hashes). The page compares those hashes with the `?v=` values it loaded. A mismatch reloads once (`sessionStorage` guard against a loop). Matching versions, or a missing/failed version check, do not reload. If Maker/Checker/Mode edits are unsaved, the reload is deferred and `#assetReloadBanner` asks to save first.
  - **Interaction preserved:** unsaved selector edits still survive polls; focused Maker/Checker/Mode/repo dropdowns are not rewritten mid-use; quota-grid checkboxes are not rebuilt while focused; window scroll and audit-log scroll are restored after each render.
  - **Verified:** 160/160 unit & HTTP tests (`python -m unittest discover -s tests -v`, including `tests/test_dashboard_refresh.mjs` via `test_dashboard_js_autorefresh` and `test_state_poll_is_read_only`), `node --check dashboard/static/app.js`, worktree preview on `127.0.0.1:8896` (Updated time advanced, unsaved Maker edit survived a poll, Claude & Grok `Signed in`), and live `127.0.0.1:8895` after deploy (Updated `7:12:06` → `7:12:21` → `7:12:36 PM CT` with no Refresh click; Claude & Grok `Signed in`; extra `/api/state` fetches at 7:12:46–7:12:49 PM after switching away and back). Live `/api/state`: `runner.commit == 00b0972`, `asset_version == 9788985cf5`, `asset_versions == {app.js: 9788985cf5, style.css: b0cca972e2}`. External `/` 302. Runner self-updated `c6843a4` → `00b0972` at 17:53 Central while idle. Dashboard Python was restarted at 19:11 Central so `/api/state` would serve `asset_versions` (static files were already being served from disk after the pull).
  - **Not verified:** Edge browser check. **Tabs opened before this deploy still need one last manual reload**; tabs opened after it pick up later JS/CSS changes on their own.
- **Explicit assignment beats quota urgency + automatic static asset versioning (2026-12-30, PR #6 `b155413`): LIVE on the laptop since 2026-12-30 16:55 Central.**
  - `_claim_assignment()` in `runner/loop.py` now honors the explicit assignment (`config.maker` / `config.checker`, with round-robin swapping via `choose_next_assignment`) for both roles whenever that agent is eligible (`ok`, or `busy` when not launching now), even if another pool account has higher urgency, even if the explicit checker shares a model family with the maker, and even if the explicit agent is not in `agent_pool`.
  - Urgency is now fallback-only: if the explicit agent is ineligible (`low`, `busy` when launching now, `gui`, `error`, or already taken by maker), the runner falls back to the remaining `agent_pool` ranked by urgency (checker: other model family first, then most urgent; maker: most urgent). Existing park behavior when no candidate is eligible is unchanged.
  - `account_claimed` log messages and structured fields (`claim_mode`, `fallback_reasons`, alongside `dashboard_pair` and `pct_per_hour`) explicitly distinguish honored explicit assignments from urgency fallbacks and why.
  - Dashboard selectors relabeled from "Preferred pair" to "Next to claim" with updated subtitle; the "Use next" badge remains as advisory burn-or-lose pressure info.
  - **Automatic static asset versioning (`dashboard/server.py`, `dashboard/static/app.js`):** PR #5 (`81334ac`) *did* bump `index.html` to `app.js?v=7`, so the stale `Inactive login` pill on the Grok card came from an already-open browser tab that hadn't reloaded. `render_index_html()` now injects a 10-char SHA-256 content hash (`?v=<hash>`) for `/static/app.js` and `/static/style.css` on every `/` request, and `/api/state` exposes `asset_version` so already-open tabs auto-reload on deploy when no assignment edits are unsaved.
  - **Verified:** 158/158 unit & HTTP tests (`python -m unittest discover -s tests -v`), `node --check dashboard/static/app.js`, built-in Chromium screenshot of the seeded 5-account dashboard (Grok Build & Claude `Signed in`, inactive `agy` `Inactive login`, `Use next` badge, `Next to claim` label, content-hashed `?v=` assets), and live restart of `MakerChecker-Dashboard` + `MakerChecker-Runner` (`runner.commit == b155413`, `asset_version == d748712dd9`, external `/` 302 and `/mcp` 401). **Not verified:** Edge browser check (one manual reload of any pre-`b155413` open Edge tab is needed to pick up auto-reload), and live Grok claim on `lift_log#9` (ready for Muse).
- **Grok Build added as fifth agent (`grok`, 2026-12-30):**
  - `grok` CLI `2.0.31` installed at `C:\Users\nickw\.grok\bin\grok.exe` (signed in to Premium trial, `ACCOUNT_EXPIRES_ON["grok"] = "2027-01-13"`).
  - **Included models only:** `grok_model` config option defaults to `grok-4.7` (allowlist: `grok-4.7`, `grok-4.6`, `grok-4.5`, `composer-2.5`) and is passed explicitly via `-m <grok_model>` so third-party models (which bill at API list price) can never be selected. `XAI_API_KEY` is stripped from child env (`clean_grok_env()`).
  - **Headless adapter (`runner/adapters.py`):** delivers prompt via temporary `--prompt-file` (deleted after the run) with `--output-format json --always-approve`. Maker gets the Cloudflare login env; checker does not, and passes `--disallowed-tools StrReplace,Write,Delete,EditNotebook`.
  - **Quota (`runner/quota.py`):** `grok usage --json` works directly (`status: "ok"`, `period: "weekly"`, `usedPercent`, `resetsAt`), parsed into the `weekly` `QuotaWindow` with threshold >= 15% (`GROK_MIN_WEEKLY_PCT`).
  - **Model family & pool:** `agent_family()` (`claude` / `agy` / `grok`) replaces the `is_agy_agent` comparison in `runner/loop.py` `rank()` and the dashboard same-model warning. `load_config()` performs a one-time persisted migration (`pool_migrated_agents`) appending `grok` to an existing saved `agent_pool` without changing the preferred pair. Dashboard renders all five accounts with a per-account rotation pool toggle.
  - **Verified:** 152/152 unit & HTTP tests (`python -m unittest discover -s tests -v`, including 12 new tests in `tests/test_grok.py`), `node --check dashboard/static/app.js`, live `quota.check_agent_quota("grok")` (`weekly: 99.96%`), live headless `adapters.run_agent_cli("grok", "maker"|"checker", ...)` smoke runs, and built-in Chromium screenshot of the 5-account seeded dashboard. **Not verified:** Edge browser check.
- **Bug-fix sweep (2026-12-30, pushed to `master`):** `MakerChecker-Runner` self-updates on its next idle poll; rerun `MakerChecker-Dashboard` in Task Scheduler to pick up the `dashboard/` Python changes (static UI files are served directly from disk).
  - **Runner state machine (`runner/loop.py`, `runner/ci.py`, `runner/selfupdate.py`):**
    - `release_login()` now clears `quota_refresh.restore_to`/`restore_from` after restoring the `agy` login so a later manual switch is not reverted on the next poll.
    - `_claim_assignment()` and `_rotate()` now park as `gui` (instead of falsely parking as `quota` with a GitHub pause comment) when Antigravity GUI blocks non-first candidates.
    - `_run_maker()` now escalates to `needs-nick` when the maker omits a valid final `MAKER_STATUS:` line instead of treating `None` as `READY`.
    - `_run_checker()` comment fallback now only inspects non-Runner comments added during the current round (preventing reuse of prior-round verdicts and runner read-only warning shadowing).
    - `_dispatch()` only counts a repo as merged for the poll when `_handle_approved_pr()` actually merges, so a pending/conflicting PR no longer blocks another mergeable PR in the same repo.
    - `_check_watch()` replaces multiple superseded workflows per `workflow_id` instead of `> max(old)` + `[:1]`.
    - `_rerun_for_capacity()` calls `rerun_failed_jobs` before incrementing `count`/appending `evidence`, so a transient API failure does not burn a rerun attempt.
    - `_poll_repos()` prunes `preexisting` parked entries when closed or unlabeled on GitHub; `_ci_green()` populates `watch["pr_number"]` for fast-lane verify slots.
    - `ci.evaluate_checks()` stays `pending` (instead of returning `green` with 0 checks) when a replaced run's newer replacement has not yet created check runs.
    - `selfupdate.Updater.prepare()` rolls the working tree back to the previous commit with `git reset --hard` if `IMPORT_CHECK` fails, rather than leaving the live repo on a broken commit.
  - **Runner utilities & I/O (`runner/config.py`, `runner/quota.py`, `runner/urgency.py`, `runner/notify.py`, `runner/github_ops.py`, `runner/git_ops.py`, `runner/secrets_store.py`):**
    - `read_json()` retries briefly on Windows `PermissionError` during concurrent atomic replaces.
    - `parse_claude_usage_json()` / `parse_agy_usage_json()` pick the latest/weekly reset time when both windows are below threshold and guard non-object JSON; `snapshot_age_seconds()` / `compute_urgency()` normalize naive timestamps to UTC; `parse_reset_time()` rejects invalid 12-hour values (`0`, `13+`).
    - `notify.build_body()` splits paragraphs on CRLF (`\r?\n\s*\r?\n`) so Windows-submitted GitHub comments extract only the charter paragraph; `_redact()` skips empty secrets.
    - `GitHubClient.create_issue()` sends the body over stdin (`--body-file -`) and `list_check_runs()` uses `-f` flags (no `&` in argv for `gh.cmd` shims).
    - `git_ops` handles non-git/empty leftover worktree directories and avoids same-second preserved-path collisions.
    - `secrets_store.set_value()` uses a unique temp file with cleanup and Windows `PermissionError` retry; `put_in_cloudflare()` sets a 120s timeout and also redacts `maker-cloudflare`'s token on errors.
  - **Dashboard, MCP, OAuth & UI (`dashboard/server.py`, `dashboard/mcp.py`, `dashboard/oauth.py`, `dashboard/static/app.js`, `dashboard/static/index.html`):**
    - `DashboardApp.list_repos()` now fetches GitHub repos outside `self._lock` (fixes the lock stall where `/api/repos` blocked `/api/state` and `/mcp` for up to 45 s); `remove_watched_repo()` clears `_repo_setup` case-insensitively.
    - MCP `get_status` supports `log_lines` > 50 up to 200 (was silently capped at 50) and handles `null` `log_lines`/`limit`.
    - OAuth `/oauth/token` returns `400 invalid_grant` on non-ASCII PKCE `code_verifier`, ignores `null` JSON fields so `Basic` auth fallback still works, URL-decodes Basic credentials per RFC 6749 §2.3.1, verifies JWT `alg == "HS256"`, and wraps `/oauth/*` handlers cleanly.
    - Dashboard UI preserves unsaved Maker/Checker/Mode edits across 15 s auto-refreshes and avoids `"checked  ago"` on slight clock skew.
  - **Verified:** 140/140 unit & HTTP tests (`python -m unittest discover -s tests -v`, including 19 new tests in `tests/test_bugfixes.py`) and `node --check dashboard/static/app.js`. **Not verified:** live restart of `MakerChecker-Runner` / `MakerChecker-Dashboard` or live browser check in Edge.
- **Runner gaps closed (2026-12-30): LIVE on the laptop since 2026-12-30 11:54 Central (`c8003ed`).** Account rotation, CI merge gate, self-update, maker Cloudflare login, local secrets store, "live or NEEDS-NICK" contract. See "Merge gate", "Self-update", "Maker Cloudflare login" and "Local secrets store" below.
  - Verified by tests with fakes and real git repos, and by running the gate read-only on real merged PRs: it would have blocked `lift_log_native` PRs 2, 6 and 8 (failed simulator jobs) and allowed the `lift_log` PRs. Self-update verified live on 2026-12-30 11:55 Central: a push to `master` restarted the idle runner by itself (`c8003ed` to `af6d281`).
  - **Not verified:** a live rotation and a live blocked merge. The maker login works: on 2026-12-30 12:22 Central three real maker sessions ran `wrangler whoami` logged in, and with a maker's environment `whoami`, `d1 list`, `pages project list` and the `warranty_tracker` inbox dry run all succeed, and checkers do not get the token.
- **Escalation emails (2026-12-30): switched ON since 2026-12-30 11:09 Central (`c297ce0`), Cloudflare accepts the sends (first ones 2026-12-30 11:49 Central); arrival not confirmed by Nick yet.** The runner emails Nick once per `needs-nick` escalation. See "Escalation emails" below.
  - At switch-on: the three needed Windows user variables were set, the runner was restarted with no session running, and its first poll logged `Escalation email is on` with no errors.
  - Verified by tests with Cloudflare mocked, and the label and comment reads against a real closed escalation. Real sends were accepted by Cloudflare on 2026-12-30. **Not verified:** arrival in the inbox.
- **Quota urgency (2026-12-30): LIVE on the laptop since 2026-12-30 09:58 Central (`b24e46a`).** See "Quota urgency" below.
  - At go-live: both tasks restarted with an empty queue, the runner polled without errors, `/api/state` ranked the live accounts as expected, public `/` and `/oauth/authorize` returned 302 and `/mcp` without a token 401.
  - Verified by tests with seeded 2026-12-30 figures and by eye in the built-in Chromium (use next, warning, stale, under-minimum and unknown states).
  - First real claims, 2026-12-30 10:50 Central: `warranty_tracker#1` and `index#1` both took the account ranked most urgent as maker, not the dashboard's choice, and Claude as checker.
  - **Not verified:** the page in Edge.
- **Runner throughput + quota freshness (2026-12-30): LIVE on the laptop since 2026-12-30 09:35 Central (`786dbf3`).** See "Runner state machine" and "Quota freshness" below.
  - Why: on 2026-12-29 makers held the only slot for 45-60 min while polling CI, one timed out at 3600 s waiting for simulators, and other repos queued behind them.
  - Verified by tests with fakes, by a real-git worktree test, and read-only against real Actions runs from 2026-12-29 (capacity, superseded, real failure, green). Dashboard checked in the built-in Chromium with seeded data.
  - Verified at go-live: two full polls of 19 repos with no errors, all four accounts refreshed in 36 s with the `agy` login restored, public `/` 302 and `/mcp` without a token 401.
  - `last_poll_at` is saved only when a poll ends, and the 3-minute wait starts after that, so it can look 4-5 minutes old on a healthy runner.
  - **Not verified:** a live agent session ending in `CI_PENDING`, and a live automatic re-run. Live parallel sessions worked on 2026-12-30: two makers ran at once on one agy account, `warranty_tracker` PR 2 was approved and merged and its worktrees removed, and `index` PR 2 went back to the maker with defects. Before that, two trivial `agy` prompts at once on the same account had worked.
- **Fast repo add (2026-12-29):** adding a watched repo in the dashboard responds in about 0.05 s (was about 6 s, longer when labels had to be created).
  - The repo is saved to `config.json` first. Labels and clone then run in background threads (`DashboardApp.add_watched_repo` in `dashboard/server.py`). Progress and errors show on the repo's row (`labels_status`, `clone_status`, `label_error`, `clone_error` in `/api/state`; in memory only, lost on dashboard restart).
  - MCP `add_watched_repo` still waits for labels, because `create_task_issue` needs them. It no longer waits for the clone, and returns `clone_status`.
  - `ensure_clone` clones into a temp folder (`.cloning-*`) and renames it into place, so the runner never sees a half-finished clone. A leftover `.cloning-*` folder means the process was killed mid-clone.
  - Why background: on 2026-12-29 the laptop's connection stalled 2-5 s on many HTTPS requests, to Cloudflare as well as GitHub.
  - Verified with a throwaway home folder in the built-in Chromium browser, on a repo that already had its labels. Creating missing labels in parallel is unit-tested only.
  - Live since 2026-12-29 08:36 Central: both scheduled tasks were restarted on this code. The runner came back idle with no errors logged, public `/` returned 302, and `/mcp` without a token returned 401.
- **Contract-file warning removed (approved by Nick 2026-12-29):** the dashboard and MCP no longer check for `SPEC.md`/`ACCEPTANCE.md`/`DECISIONS.md`/`STATUS.md` (`missing_contracts` is gone). The check ran only on add, was forgotten on restart, and reported every file missing when GitHub was unreachable. `MAKER.md` and `CHECKER.md` still read those files if present. `maker-checker-spec.md` was updated to match on 2026-12-29, at Nick's request (see its "Approved decisions" section).
- **Known limitation while hosted on the laptop:** the public site and `/mcp` go down whenever the laptop sleeps (Cloudflare shows its own error page). Seen 2026-12-29: asleep 00:15-07:17 Central, no code fault, recovered on wake. Windows sleeps it after 3 idle minutes on battery, never on idle when plugged in. Lasting fix is the `home-pc` deploy ("Where work picks up next" #3).
- **Known gaps (2026-12-29, nothing done yet):**
  - The runner notices the Antigravity app, but not an `agy` that Nick starts himself on the command line. An hourly refresh or a claim could switch the login under it. Until fixed, set `quota_refresh_minutes: 0` and avoid queueing items during such a session. Found 2026-12-30 by reading `runner/accounts.py`; not seen happening.
  - Worktrees are cleaned up only when the runner merges the PR. If Nick merges or closes an item by hand, its folders stay under `C:\Users\nickw\makerchecker\worktrees\` until deleted. The old `repos\*__checker` clones are no longer used.
  - The agent account emails are in this public repo (`AGENTS.md`, the spec, `runner/config.py`, `dashboard/server.py`, tests, and git history), against the "no emails" rule. Cleanup not yet requested.
  - The first dashboard load after the laptop woke took over 30 seconds — likely caused by `DashboardApp.list_repos()` holding `self._lock` during a slow paginated `gh api` call, blocking `/api/state` (fixed 2026-12-30; restart `MakerChecker-Dashboard` to pick up). Later `/api/state` calls took about 1.4 seconds.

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
  - Features: Maker/Checker selectors (4 choices, identical blocked, agy-vs-agy allowed with same-model warning), Persistent vs. Round-robin mode (applies to next PR, shows locked in-flight vs. next PR), account expiry/promo clocks, on-demand active-only quota refresh (Claude + active `agy` account only, never switches accounts), paginated GitHub repo dropdown (owner+collaborator, private included, `nickweseman/makerchecker` excluded, archived disabled) with auto-label creation + clone prep on add, global FIFO queue, parked-item Reassign & pre-existing item Confirm buttons, audit log tail, and Cloudflare Access 302 session-expiry auto-reload.
  - Cloudflare provisioned in strict security order:
    1. Self-hosted Cloudflare Access app `Maker-Checker` (`c2d4bfd2-181e-4441-8857-318b8ffefa04`) on `makerchecker.nickweseman.com` (path blank, `Nick only` Allow policy, One-time PIN IdP, `730h` session, zero bypasses) created **first**.
    2. Tunnel `home-pc` (`5c0c4590-dbc0-450e-a1e8-2f944e552d1b`) ingress route `makerchecker.nickweseman.com -> http://127.0.0.1:8895` + proxied CNAME DNS record (`5ed4519069965135f406f85a7cd44d46`) created **second**.
  - Verified live:
    - Local `127.0.0.1:8895`: `/api/health` 200, `/api/state` 200, `/api/repos` returned 41 repos (2 private, `nickweseman/lift_log` present, `nickweseman/makerchecker` excluded), `/api/quotas/refresh` refreshed Claude + active `agy` without touching inactive accounts.
    - External HTTPS: unauthenticated `GET https://makerchecker.nickweseman.com/` and `GET https://makerchecker.nickweseman.com/api/health` both returned `HTTP/1.1 302 Found` redirecting to `winter-field-b9db.cloudflareaccess.com`.
    - Windows `gh.cmd` shim fix: added `find_gh_exe()` in `runner/github_ops.py` and used `gh api -X GET user/repos -f ...` (avoiding `&` in `cmd.exe`).
  - **2026-12-28 UI & operational upgrades (verified live, 18/18 tests passing):**
    - Redesigned dashboard UI (`dashboard/static/index.html`, `style.css`, `app.js`): dark control-plane aesthetic, 4-card KPI overview strip, top-priority In-Flight PR 3-stage pipeline stepper (`1. Maker -> 2. Checker -> 3. Merge`), visual quota progress bars with minimum-threshold markers, Swap Pair button, clickable GitHub links, filterable/searchable developer audit log terminal, and 15s auto-refresh.
    - All dashboard timestamps formatted in Central Time (`America/Chicago`, CST/CDT auto-handled) while keeping UTC ISO-8601 in `state.json`.
    - Note on Cloudflare tunnels: `makerchecker.nickweseman.com` DNS CNAME (`5ed4519069965135f406f85a7cd44d46`) is **temporarily pointed to the `laptop` tunnel** (`416362f3-05e6-4540-bebe-98b289f4e569`) so AI agents can connect to `https://makerchecker.nickweseman.com/mcp` while Nick is on the laptop. The `home-pc` tunnel (`5c0c4590-dbc0-450e-a1e8-2f944e552d1b`) ingress rule (`makerchecker.nickweseman.com -> http://127.0.0.1:8895`) is kept intact — **flip DNS back to `home-pc` once deployed at home** (see "Where work picks up next" #3).
  - **2026-12-28 MCP Streamable HTTP endpoint + Dual Auth (`dashboard/mcp.py`, `dashboard/oauth.py`, 23/23 tests passing, verified live over HTTPS):**
    - Mounted at `/mcp` (`https://makerchecker.nickweseman.com/mcp`, `http://127.0.0.1:8895/mcp`) with `Origin` validation, 11 tools (`get_status`, `get_queue`, `get_logs`, `refresh_quotas`, `update_assignment`, `list_github_repos`, `add_watched_repo`, `remove_watched_repo`, `reassign_parked_item`, `confirm_preexisting_item`, `create_task_issue`), and 3 resources (`makerchecker://state`, `makerchecker://config`, `makerchecker://logs`).
    - **Dual auth (per `AGENTS-global.md`):**
      - **Static bearer token:** scrypt hash stored in Windows Credential Manager (`makerchecker:mcp-bearer-hash`, never plaintext on disk). Rotate/mint via `python -m dashboard --mint-token` (copies raw token to clipboard via `clip.exe` without printing).
      - **OAuth 2.1:** PKCE `S256` required, RFC 9728 `/.well-known/oauth-protected-resource`, RFC 8414 `/.well-known/oauth-authorization-server`, RFC 7591 DCR `POST /oauth/register` (rate-limited + capped), CSRF-protected consent screen `/oauth/authorize` (behind `Nick only` PIN, `makerchecker:write` opt-in), `POST /oauth/token` (HS256 JWT with `aud=https://makerchecker.nickweseman.com/mcp` + rotating SHA-256-hashed refresh tokens with reuse-family revocation), least-privilege scopes (`makerchecker:read`, `makerchecker:write`), and `401` with `WWW-Authenticate: Bearer ... resource_metadata=...`.
      - **Instant OAuth revocation:** run `python -m dashboard --revoke-oauth` (rotates signing key in Credential Manager `makerchecker:oauth-signing-key` and clears `C:\Users\nickw\makerchecker\oauth_store.json`; static bearer token is unaffected).
    - **Cloudflare Access 3-app layout:**
      1. `Maker-Checker` (`c2d4bfd2-181e-4441-8857-318b8ffefa04`) on `makerchecker.nickweseman.com` -> `Nick only` PIN (covers `/`, `/api/*`, and `/oauth/authorize`).
      2. `Maker-Checker MCP` (`00aaeee6-abaa-49cb-96e8-cf4e875710ce`) on `makerchecker.nickweseman.com/mcp` -> `AI bypass` (`9322fb38-dbec-4cb6-92a6-5d4ad5e616a7`).
      3. `Maker-Checker OAuth` (`95c55352-f392-4801-a480-c4e8855702e7`) on `/.well-known/oauth-*`, `/oauth/token`, `/oauth/register` -> `AI bypass`.
- **Phase 6 (End-to-end on Lift Log): FULL LOOP AND `fast-lane` PASSED LIVE; recovery checks remain.**
  - **Full loop verified live (2026-12-28) on `nickweseman/lift_log#1` -> PR `#2`** (`Today screen: show "Choose a body part TEST" heading`):
    - Maker (`claude`) opened PR `#2` (`READY`, updated `public/js/ui-today.js`, `public/sw.js`, `tests/workflow.test.mjs`, `AGENTS.md`) -> Runner flipped to `needs-checker` -> Checker (`agy:controlman756@gmail.com`) independently verified & posted `VERDICT: APPROVED` -> Runner squash-merged PR `#2` (`260e1ce`), closed `#1`, and Cloudflare Pages (`lift-log`) deployed cleanly to `https://lift.nickweseman.com` (`status: success`).
  - **`fast-lane` (maker-only route) verified live 2026-12-28**: `nickweseman/lift_log#3` -> PR `#4` skipped Checker, passed tests (`fast_lane_approved`), and auto-merged (`32c0dae`), reverting the test heading. Setup: added `"fast-lane"` to `STATE_LABELS` in `runner/config.py` and created the `fast-lane` label live on `nickweseman/lift_log`. File an issue with both `needs-maker` and `fast-lane` to skip Checker and auto-merge if `npm test` passes.
- **Operational setup on laptop (DONE & verified live 2026-12-28):**
  - Created `scripts/install_tasks.ps1` (supports `-StartNow` and `-Uninstall`) and registered two **windowless** Windows Scheduled Tasks at logon (`nickw`):
    - `MakerChecker-Dashboard`: `pythonw.exe -m dashboard --host 127.0.0.1 --port 8895 --replace` (PID tracked in `C:\Users\nickw\makerchecker\dashboard.pid`, stdio logged to `C:\Users\nickw\makerchecker\logs\dashboard.log`).
    - `MakerChecker-Runner`: `pythonw.exe -m runner run --replace` (PID tracked in `C:\Users\nickw\makerchecker\runner.lock`, stdio logged to `C:\Users\nickw\makerchecker\logs\runner_console.log`).
  - Added `--replace` (`terminate_pid` in `runner/config.py`) + `-MultipleInstances Parallel` so rerunning either task in Task Scheduler kills the previous PID first and starts a fresh windowless instance (verified live: old PIDs terminated, new PIDs running, zero console windows).
  - Added `CREATE_NO_WINDOW` (`NO_WINDOW`) to all `subprocess.run`/`Popen` calls across `runner/` and `dashboard/` so background polls never flash cmd windows.
  - Installed standalone GitHub CLI (`gh 2.108.0`) via `winget --scope user`, authenticated as `nickweseman` (`gh auth login`), and updated `find_gh_exe()` in `runner/github_ops.py` with Windows/WinGet fallback paths. Verified live: `MakerChecker-Runner` polls cleanly (`status: idle`, 0 errors) and `MakerChecker-Dashboard` `/api/repos?refresh=1` synced 42 repos.

## Runner state machine (since 2026-12-30)

GitHub labels are unchanged and still drive everything. `runner/loop.py` polls on one thread; each agent session runs on its own slot thread.

1. **Poll** (every 3 min, or 15 s after a session ends): recover, refresh quotas if due, watch CI, merge, fill free slots.
2. **Order:** fast-lane first, then the repo served longest ago, then oldest label. `max_slots` (default 3) sessions at once, never two in one repo. A merge also waits for that repo's session to end, and one PR per repo merges per poll.
3. **Maker ends with:**
   - `READY`: straight to `needs-checker` (or fast-lane tests, then `approved`).
   - `CI_PENDING`: the item moves from its slot to `ci_pending` in `state.json` in one write; label stays `needs-maker`. The runner watches the runs for the branch's current commit.
   - `NEEDS-NICK`, error or timeout: `needs-nick`. The slot is freed and the worktree kept.
4. **CI watch outcomes** (`runner/ci.py`):
   - All runs green: comment, then `needs-checker` (fast lane: local tests in a slot, then `approved`).
   - A step failed, or a job hit its time limit: back to the maker with job, step and log excerpt, on the same branch. After `max_ci_fix_rounds` (default 5) failures in a row: `needs-nick`. The cap is an addition, to stop an endless loop.
   - No steps ran and "not acquired by Runner": `gh run rerun --failed`, 3 times per run, then `needs-nick` with the evidence.
   - "Higher priority waiting request" with no steps is **not** capacity: a newer run replaced it, so the newer one is followed.
   - Anything else (cancelled by a person, runner lost): `needs-nick` with the evidence.
   - Label pulled or item closed: the watch is dropped.
5. **Accounts (explicit-first + rotation rule: Nick, 2026-12-30):** the first claim of an item honors the explicit assignment (`config.maker` / `config.checker`, with round-robin swapping applied via `choose_next_assignment`) whenever that agent is eligible (`ok`, or `busy` when not launching now) — even if another account has higher urgency, even if the explicit checker is the same model family, and even if the explicit agent is not in `agent_pool`. Only when the explicit agent is ineligible (`low`, `busy` when launching now, `gui`, `error`, or already taken by maker) does the runner fall back to the remaining `agent_pool` ranked by urgency (checker: other model family first, then most urgent; maker: most urgent). The pair is then locked for the item's later rounds. When a locked account fails its quota check (low or unreadable), the next agy account in `agent_pool` order that passes takes over at once and is locked instead (`account_rotated` in the log); it is never the item's other role. The item parks only when no account can start, and starts again as soon as one can. An account known to be low is not checked again before its reset, because each check switches the machine's login.
6. **agy login is machine-wide** (`AgyLease` in `runner/accounts.py`): sessions on the same agy account may overlap; a different agy account waits until they end. So `agy` maker + `claude` checker gives the most parallelism.
7. **Worktrees:** `C:\Users\nickw\makerchecker\worktrees\<owner>__<repo>\issue-<n>-maker` and `-checker`, made from the shared clone in `repos\`. They are per item, so a later round finds its files again. Removed on merge. Unsaved work found at the start of a round is moved to `issue-<n>-maker-preserved-<time>`, never deleted before the merge (this replaces the old "dirty clone -> `needs-nick`" stop).
8. **Restart:** `slots`, `ci_pending`, `repo_served` and quotas are all in `state.json`. CI watches just continue. An agent still running from the old process keeps its slot and repo until it ends; then its round is relaunched once, and a second interruption goes to `needs-nick`.

`config.json` keys added (all optional): `max_slots`, `agent_pool`, `max_ci_fix_rounds`, `quota_refresh_minutes` (0 = off, else 15 or more), `quota_refresh_requested_at` (written by the dashboard button), `burn_warning_pct_per_hour` (default 2). Config is re-read every poll.

`in_flight` in `state.json` and the API is now just the first slot, kept for older readers. Use `slots`.

### Gotchas found while building this (2026-12-30)

- `gh api` refuses job logs that contain colour codes unless given `--allow-escape-sequences`. Older `gh` lacks the flag, so `runner/github_ops.py` falls back without it.
- PR and issue comments go to `gh` on stdin (`--body-file -`), because CI log excerpts are too long and too oddly quoted for a Windows command line.
- Replacing `config.json`/`state.json` can hit a brief `PermissionError` on Windows while the other process reads it, so the atomic write retries.
- The live services run from `C:\dev\maker_checker` itself, and the dashboard reads its static files from disk on every request. Switching that folder to a feature branch serves unmerged pages at once, and a task restart would run unmerged code. Build in a worktree, or switch back to `master` straight after. After a `dashboard/server.py` change, rerun `MakerChecker-Dashboard`; static HTML/JS/CSS alone is not enough for new `/api/state` fields such as `asset_versions`.
- To look at the dashboard with made-up data, set `MAKERCHECKER_HOME` to a temp folder and run `python -m dashboard --port 8896`. `seeded()` in `tests/test_urgency.py` gives realistic quota snapshots.
- A quota result is thrown away if the `agy` login changed during the check, so figures never land on the wrong account.
- A poll skips an item whose session ended after that poll's listing began, because its labels may be stale. In tests, wait for the slot thread to end before polling again.
- Tests about parking must limit `agent_pool` to the pair under test, or the pool picks another account instead.
- The test modules are independent and can run at the same time, one process each.

## Merge gate (since 2026-12-30)

Code: `evaluate_checks` in `runner/ci.py`, `_ci_gate` in `runner/loop.py`. Why: on 2026-12-29 the runner merged on checker approval while iOS jobs on the PR head had failed.

- Before merging, every check run on the PR's head commit (Actions and other apps, such as Cloudflare Pages) must have ended in success, neutral or skipped. The merge is pinned to that commit, so a later push cannot slip in.
- **Still running:** waits. **Failed:** back to the maker with the log, and counts as a defect round (3 = `needs-nick`). **GitHub never started the job:** re-run, 3 times per run, then `needs-nick`. **Anything else** (cancelled by a person): `needs-nick`. **Checks unreadable:** no merge, retried next poll.
- Jobs of a run that a newer run of the same workflow, event and branch replaced are ignored. A failed `continue-on-error` job does block.
- No check runs: merges as before. If the repo has active workflows, it first waits 15 minutes for one to appear.
- A failure that already exists on the default branch blocks too, so `lift_log_native` PRs stay blocked until its iOS workflow passes.
- Decisions are logged as `merge_gate`, once per change.

## Self-update (since 2026-12-30)

Code: `runner/selfupdate.py`, `update_if_idle` in `runner/loop.py`.

- After each poll, only with an empty queue, no session and no CI watch: fetch, and if `origin/master` moved past the commit this process started on, fast-forward the folder, check that the new code loads, and run the `MakerChecker-Runner` task. The new runner's `--replace` ends the old one.
- It goes through Task Scheduler because the new process needs a fresh environment: the old one has already removed the email token from its own.
- It never touches a folder that has edits or is on another branch; the reason is logged once as `self_update_skipped`. A commit that does not load, or a restart that fails, is not tried again until `master` moves.
- `self_update` logs the old and new commit, and `runner_started` logs what is running. `state.json` → `runner.commit` has it too.
- **The dashboard is not restarted.** After a change under `dashboard/`, rerun `MakerChecker-Dashboard`.

## Maker Cloudflare login (since 2026-12-30)

- **Why makers had none (`warranty_tracker#1`, 2026-12-30):** this laptop never had a wrangler login. No token file exists, none of the 110 wrangler logs since 2026-12-23 shows a login, and no `CLOUDFLARE_API_TOKEN` was set. The maker's own `whoami` log (10:51 Central) shows it ran as the same Windows user with the same profile. The runner strips nothing for agy, and only `ANTHROPIC_API_KEY` for Claude. Earlier deploys went through the Cloudflare connector or dashboard, which makers do not have.
- The runner gives maker sessions `CLOUDFLARE_API_TOKEN` and `CLOUDFLARE_ACCOUNT_ID` from the store's `maker-cloudflare` entry, read at each launch. Checkers and repo tests do not get them. All run as the same Windows user, so this limits accidents; it is not a hard barrier.
- **Token `maker-deploy`:** this account only; Workers Scripts Edit, D1 Edit, Cloudflare Pages Edit, Account Settings Read. No zone, DNS, Access or token permissions. To stop makers at once, delete it in Cloudflare.
- **The same token is in more than one place.** Its value is also a Production variable on the `home`, `murdoku` and `repair-tracker` Pages projects (Nick's D1 migration decision, 2026-12-30), and in those apps' store files. After rotating it: `secrets set` it again for `maker-cloudflare`, `home`, `murdoku` and `repair-tracker`, then `secrets put <app> CLOUDFLARE_API_TOKEN --pages` for the three apps.
- **Known exposure:** Pages also gives Production variables to the running app, so those three apps hold a token that can edit every Worker, D1 database and Pages project. A separate token with only D1 Edit would be safer. Only Nick can create it; suggested 2026-12-30, not decided.
- The `workers-builds` token lives only inside Workers Builds. It is separate on purpose, so either can be revoked alone.

## Local secrets store (since 2026-12-30)

`C:\Users\nickw\makerchecker\secrets\`, outside every repo, readable only by this Windows user and SYSTEM. One `<app>.env` per Worker or Pages project, plus `needed.json`: names that are missing, and why. Values are plain text on disk. Code: `runner/secrets_store.py`.

- `python -m runner secrets list`: names only.
- `python -m runner secrets set <app> <NAME>`: stores the clipboard, then clears it.
- `python -m runner secrets put <app> <NAME>... [--pages]`: sets stored values in Cloudflare through wrangler.
- Per PC: fill it again on `home-pc`. Hashes and signing keys are not kept, because each app's mint command makes new ones.

## Automatic deploys in the watched repos (since 2026-12-30)

Nick's rule: a push to `master` is the whole deploy. No GitHub Actions deploys. Each repo's own `AGENTS.md` has its details.

- **Pages:** all 10 projects deploy from `master` on push.
- **Standalone Workers**, connected through Cloudflare Workers Builds (branch `master`, no previews), each proven by a build that a push started: `warranty-tracker-inbox` and `warranty-tracker-alerts` (`warranty_tracker`), `index-watchdog` (`index`), `tv-quest-question-generator` (`android_tv`). A scan of the repos on 2026-12-30 found no others.
- **D1 migrations:** `warranty_tracker`'s Workers builds apply them first and do not deploy if they fail (`scripts/deploy-worker.mjs`). Its Pages build does not wait for them. `home`, `murdoku` and `repair_tracker` still migrate by hand until their issue 1 is merged.
- **Workers Builds token:** `workers-builds`, a user token. Cloudflare's default build token cannot edit D1, and Builds does not accept account tokens.
- **`index-watchdog`:** failed every run until `CF_API_TOKEN` was set. Runs at 12:21 and 12:26 Central on 2026-12-30 were `ok` (17 hosts, 16 up, 0 down, `murdoku` not monitorable). Runs fire one minute after each 5-minute mark. A real alert email is not proven yet.
- **`warranty-tracker-inbox`:** the confirmation-email code is live. The email is not proven until Nick's test capture.
- **Gotcha:** the Cloudflare connector cannot read a user token's permissions. Test a token with wrangler instead.

## Quota freshness (since 2026-12-30)

- **Spike (2026-12-30):** a quota check costs 0 tokens (`agy usage --json` 6 of 6, Claude `/usage` 2 of 2) and repeat checks did not move the percentages. Active agy about 3-5 s, inactive 8-12 s, Claude about 6 s.
- `agy usage` can only read the active login, so inactive accounts need switch, check, switch back. `agy-switch refresh <email>` avoids the switch but calls Google with stored tokens from third-party software, so it is not used.
- **Only the runner refreshes all accounts**, because only it knows whether a session is using the login. The dashboard button writes a request; an idle runner picks it up within about 5 s, a polling one after its poll.
- Never switches while an agy session runs or Antigravity is open. Those accounts are listed as pending and retried each poll. `quota_refresh.restore_to` is saved before each switch so a crash is undone on the next poll, unless someone has switched the login since.
- Hourly by default (free, and claims re-check anything older than 15 minutes anyway).
- `last_seen_quotas` keeps the last good figures and their `checked_at`; failures go in `last_error` beside them. The API's `quota_status` gives age, stale (over 15 min), never-checked and error per account.
- MCP `refresh_quotas` is unchanged: Claude and the active agy account only.

## Quota urgency (since 2026-12-30)

Code: `runner/urgency.py`, used by both the runner and the dashboard.

- **Urgency = weekly % left / hours until min(weekly reset, account expiry).** Expiry dates are in `ACCOUNT_EXPIRES_ON` (`runner/config.py`), counted from the start of that day; past dates are ignored.
- **Weekly window only (Nick, 2026-12-30).** The original request said the steepest of all windows, but a 5h or session window needs about 20%/hour even when idle, so it always won. On that day's live data it put "Use next" on the wrong account and every account in warning. Short windows still block claims below their minimums.
- **Fallback-only at claim (Nick, 2026-12-30):** explicit assignment (`config.maker` / `config.checker`, with round-robin swapping) claims first whenever eligible. Urgency only ranks fallback candidates from `agent_pool` when the explicit agent is ineligible (`low`, `busy` when launching now, `gui`, `error`, or taken by maker).
- **Fallback checker: other model family first, then urgency (Nick, 2026-12-30).** Explicit same-family checkers are honored; family preference applies only during fallback.
- Unknown (never checked, unreadable reset time, or reset already passed) ranks last in fallback order. Claude reports reset times as local text without a timezone, so they are read in the PC's timezone.
- During fallback, only the current top fallback candidate is refreshed if its figures are over 15 minutes old; then fallback candidates are ranked again. The log event is `account_claimed` and records whether each role was `explicit` or `fallback` (and why), along with each account's urgency.
- "Use next" is advisory burn-or-lose info: it skips accounts under a minimum, and does not override the explicit assignment. The cards still rank all accounts by urgency.
- **Known trade-off:** the most urgent agy account may not be the one logged in. If another agy session is running, the item locks its pair and waits for that login, as before, but this can now happen more often than with one fixed dashboard pair. Option if it hurts throughput: prefer the login already in use.

## Escalation emails (since 2026-12-30)

Settings and token: [README.md](./README.md). Code: `runner/notify.py` (settings, text, HTTP call) and `_send_escalation_emails` in `runner/loop.py`.

- **Trigger is the label, not the runner's own escalation code.** At the end of each poll the runner lists open `needs-nick` items in watched repos. This covers every escalation path, including labels added by Muse or by hand (so using `needs-nick` as a pause also emails), and an escalation that Muse then settles itself. If the label is gone before that poll, nothing is sent.
- **One escalation = one labeling.** The label event's time is stored in `state.json` → `escalation_emails.items`. Same time: nothing is sent. Label removed and added again: new email.
- The record is saved as `sending` before the request. If the runner dies mid-send it becomes `unconfirmed` and is not sent again, because no duplicates was the stricter requirement.
- A failure is logged (`escalation_email_failed`) and tried once more on the next poll, then dropped. Labels are never touched by this code.
- Escalations from before email was turned on (`enabled_since`), or before the repo was added, are skipped, so turning it on sends no backlog. Turning email off clears `enabled_since`.
- The token is removed from the runner's environment at startup, so agent sessions and repo tests do not inherit it. They run as the same Windows user, so this is not a hard barrier; the token should only have Email Sending: Edit.
- The recipient and token are never logged. `RunnerEngine` sends nothing unless `alerts` is passed, so tests cannot send real mail on a PC where the variables are set.
- **Changing a setting:** variables are read only at runner start. Set the Windows user variable, check that no session is running, then rerun `MakerChecker-Runner`. On 2026-12-30 the restarted task saw new user variables without signing out of Windows.
- **Storing a token from the clipboard:** check that it looks like one first (about 53 characters, no spaces). On the first try the clipboard held other text, because something was copied after the token.
- The dashboard does not use these settings and needs no restart for them.
- The variables are per PC, so set them again on `home-pc` when moving there.
- The charter reason is included when the newest comment has a paragraph saying it is outside, beyond or not within the charter. There is no separate field for it.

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
- `runner/`: Phase 3 Python runner (`config.py`, `state.py`, `ci.py`, `selfupdate.py`, `secrets_store.py`, `accounts.py`, `quota.py`, `urgency.py`, `notify.py`, `adapters.py`, `github_ops.py`, `git_ops.py`, `loop.py`, `__main__.py`).
- `dashboard/`: Phase 4 loopback dashboard + MCP + OAuth 2.1 (`server.py`, `mcp.py`, `oauth.py`, `__main__.py`, `static/index.html`, `static/style.css`, `static/app.js`).
- `scripts/`: PowerShell launchers and Task Scheduler installer (`run_dashboard.ps1`, `run_runner.ps1`, `install_tasks.ps1`).
- `tests/`: Unit & HTTP integration tests (`test_runner.py`, `test_dashboard.py`, `test_mcp.py`, `test_slots.py`, `test_quota_refresh.py`, `test_urgency.py`, `test_escalation_email.py`, `test_ops.py`, `test_bugfixes.py`, `test_grok.py`, plus the dashboard JS harness `test_dashboard_refresh.mjs` / `dashboard_refresh_harness.mjs` — `python -m unittest discover -s tests -v`).

## Decided: do not raise again

- Missing contract-file warning on watched repos: removed 2026-12-29. The loop runs from issue acceptance criteria, and the warning was unreliable noise.
- Narrowing the default `agent_pool`: Nick chose on 2026-12-30 to keep all four accounts, knowing the pooling caution in the spec. `agent_pool` in `config.json` can still narrow it.

## Where work picks up next

- **In progress at 2026-12-30 12:30 Central** (check the labels for the current state): makers running on `home#1` (PR 2 open), `murdoku#1` and `repair_tracker#1`, and `index#3` queued. After each of the first three merges, check in its Pages build log that the migration step ran. Nick's decision for the first three: D1 migrations run inside the Pages build when `CF_PAGES_BRANCH=master`, with the token and account ID as Production variables, and no GitHub Actions deploy path. Both values are in the secrets store for those apps.
- **`maker-deploy` cannot read Workers logs or KV, or edit DNS.** An item that needs those (`index#3` A5 may) ends in `needs-nick` unless a synthetic test is accepted.
- **Waiting on Nick:** a warranty test capture (proves the confirmation email), and whether to use a D1-only token for the three Pages apps (see "Maker Cloudflare login").
- **Confirm escalation email arrival:** Cloudflare accepted the 2026-12-30 sends (`escalation_email_sent`). Call it working only when Nick says they are in the inbox.
- If Antigravity is open, an item that picks an agy account other than the logged-in one waits until it is closed.

0. **Watch the new runner's first real CI work** (live since 2026-12-30; parallel sessions are proven): the first `CI_PENDING` item and the first automatic CI re-run.
   - Runner changes deploy themselves once the self-updating runner is live. By hand: queue empty, `git pull`, then right away rerun both tasks. `MAKER.md` is read from disk at each launch, so an old runner must not keep running with a new file.
   - Pre-deploy copies of state and config are in `C:\Users\nickw\makerchecker\*.pre-slots-20261230.json`; delete once the new runner is trusted.
   - `lift_log_native`'s iOS workflow was failing on `master` on 2026-12-29. Until it passes, items there that wait on it will be sent back to the maker and end in `needs-nick`.
   - Leftovers from the build, safe to remove (everything is in `786dbf3`): worktree `.claude/worktrees/slots` and branch `feat/parallel-slots-ci-pending`, local and on GitHub. Also branch `feat/quota-urgency`, local and on GitHub (squash-merged as `b24e46a`). And worktree `.claude/worktrees/email` with branches `docs/email-live` (local) and `feat/needs-nick-email` (local and on GitHub), all in `master`. And worktree `.claude/worktrees/ops` with branches `docs/runner-ops-live` and `docs/token-live` (local) and `feat/runner-ops` (local and on GitHub, squash-merged as `c8003ed`).
   - Worktrees kept from the first, unauthenticated round of `android_tv#1` (closed by hand): `worktrees\nickweseman__android_tv\` in the runner's home folder.
1. **Both services are already running windowless on this laptop** via Windows Scheduled Tasks (`MakerChecker-Dashboard` at `http://127.0.0.1:8895` and `MakerChecker-Runner` polling every 3 minutes). Rerunning either in Task Scheduler kills the old PID and starts a fresh instance.
2. **Remaining Phase 6 guardrail drills & Phase 5 confirmation**:
   - Verify **forced quota-park** recovery (label unchanged, pause comment posted, parked in dashboard, **Reassign to Current** unparks). Since 2026-12-30 an item only parks when no agy account can start.
   - Verify **mid-round runner restart** recovery (kill runner/agent mid-round -> restart -> relaunches that round once; 2nd interruption escalates to `needs-nick`).
   - Confirm **Phase 5** (Muse sends summary notifications for merged PRs / `needs-nick`).
3. **Deploy to `home-pc` & flip `makerchecker.nickweseman.com` back from `laptop` when home** (the code is ready: MCP + OAuth pushed to `master` in `e7f719e` on 2026-12-29, 23/23 tests passing):
   - AI clients must reconnect after the move, because credentials and `oauth_store.json` are per PC: OAuth clients need approving again, and bearer clients need the new token unless the existing hash is copied over.
   - Pull `nickweseman/makerchecker` on `home-pc`, ensure standalone `gh` is installed & authenticated, run `python -m dashboard --mint-token` (or store the same bearer hash in Windows Credential Manager `makerchecker:mcp-bearer-hash`), set the escalation email variables (README.md), fill the secrets store ("Local secrets store"), and run `.\scripts\install_tasks.ps1 -StartNow`.
   - **Flip Cloudflare DNS CNAME** for `makerchecker.nickweseman.com` (record `5ed4519069965135f406f85a7cd44d46`, zone `9b4f2d65d81f9c86706bc0f86b712cdf`) back from `laptop` (`416362f3-05e6-4540-bebe-98b289f4e569.cfargotunnel.com`) to **`home-pc`** (`5c0c4590-dbc0-450e-a1e8-2f944e552d1b.cfargotunnel.com`, proxied) — the `home-pc` tunnel ingress rule is already in place.
   - Optionally remove the temporary `makerchecker.nickweseman.com` ingress rule from the `laptop` tunnel (`416362f3-05e6-4540-bebe-98b289f4e569`) and verify `https://makerchecker.nickweseman.com/mcp` (401 with `resource_metadata`), `/.well-known/oauth-protected-resource` (200), `/oauth/authorize` (302 Access login), and root `/` (302 Access login).
