# Maker-Checker Agent System — Design Spec

Status: Designed Dec 27, 2026; all open decisions settled that evening
(see Decisions at the end). NOT built yet. Muse is spec-only for the build.
Source: Main-chat design discussion Dec 27, 2026 + evening decisions in the
"Pull maker checker spec" side chat, saved in `~/memory/topics/agent-projects.md`.

Names (Nick, Dec 27, 2026 evening):
- Dashboard hostname: `makerchecker.nickweseman.com`
- GitHub repo: `makerchecker` (presumed `github.com/nickweseman/makerchecker`)
- This repo is the maker-checker system itself (dashboard + runner + role
  templates).
- First target repo: Lift Log (Nick, Dec 27, 2026) — not a throwaway test
  repo, not Body Tracker. Consequence to design for: Lift Log is a real
  production app Nick uses daily (lift.nickweseman.com, Cloudflare Pages +
  R2 sync), and push to master deploys — so runner auto-merge means
  auto-deploy. Checker acceptance for Lift Log PRs must therefore include
  sync/export integrity (export format unchanged unless the issue says
  otherwise), and the first loop feature should be small.
- Verified Dec 27, 2026 evening: no DNS record and no Cloudflare Access app
  for the hostname yet, and `nickweseman/makerchecker` returns 404 to Muse
  (not created yet, or private and not granted to the Muse GitHub App).
- Muse's role in building this system is SPEC ONLY (Nick, Dec 27, 2026):
  Muse writes/maintains this spec; Muse does not provision Cloudflare
  (DNS, Access, tunnel), create the repo, or implement the runner/dashboard.
  That work belongs to Nick and his implementing agent, following the
  checklists in this spec. (Muse's intake role in the finished, running
  system — filing feature issues — is separate and unchanged.)

## Goal

Remove Nick as the message bus between maker and checker agents. Nick works
with Muse on intake/spec, a maker agent implements, a different checker agent
independently verifies, and Nick is interrupted only for key decisions.

Trade accepted by Nick: slower wall-clock time and ~40–80% more tokens
(spread across Muse / Google AI Pro / Claude Pro subscriptions) in exchange
for far less of his active time. "Mostly I am the limiting factor not the usage."

## Roles

- **Nick** — product owner. Key decisions only.
- **Muse** — intake + spec. Nick dictates features anywhere (e.g. gym); Muse
  checks the repo for an existing feature/duplicate first, drafts a GitHub
  issue with a mini-spec + testable acceptance criteria, and files it. Muse
  also handles escalations and the final summary to Nick, polling for
  `approved` / `needs-nick`.
- **Maker** — implements the issue on a branch, opens a PR with an evidence
  bundle mapping each acceptance criterion to proof (diff, test output,
  screenshots/logs). Never edits the spec or acceptance criteria.
- **Checker** — independently reviews the PR against the acceptance criteria:
  reads the diff, re-runs tests itself, checks criteria the maker didn't
  mention. Verdict per criterion: pass, or fail with specific defects.
  Never writes implementation code.

## Agent-agnostic maker/checker

- Maker and checker are NOT fixed to one agent by design — either role can
  be Claude, Grok Build, or any of the three agy accounts (dashboard below).
- Assignment mode is a dashboard setting (Nick, Dec 27, 2026):
  **Persistent** (default on first run) or **Round robin**.
  - Persistent: Nick's dashboard selection stays until he changes it.
  - Round robin: the two selected assignments swap roles each PR — this
    PR's maker is next PR's checker and vice versa (accounts included, so
    agy-vs-agy swaps which account makes vs checks). Swap is based on the
    last PR assigned, regardless of that PR's outcome.
  - Changing the
    selectors or the mode applies to the next PR, never mid-PR.
- agy MUST be part of the system (Nick, Dec 27, 2026).
- Hard rules: maker != checker within a PR; roles stay fixed within a PR's
  rounds (whoever made round 1 fixes round 2), unless that account runs out
  of quota (see "Quota preflight").
- Role instruction files (`MAKER.md` / `CHECKER.md`) are model-neutral; the
  same text is fed to either agent. Same evidence format either way.
  Runner has thin per-CLI adapters (`agy`, `claude -p`, `grok --prompt-file`).
- Permissions parity: maker gets write access in the clone; checker gets
  its own checkout + test-run + review-post, and any file changes it makes
  are discarded and flagged (see Implementation contracts).

## Dashboard: active maker / checker selection (Nick, Dec 27, 2026)

A dashboard where Nick changes the active maker and checker. Each role is a
selector with exactly these choices:

- Claude
- agy — trumpernickel2@yahoo.com
- agy — controlman756@gmail.com (confirmed by Nick Dec 27, 2026)
- agy — nick.weseman@gmail.com
- agy — hunt4332yes@gmail.com (added by Nick Dec 31, 2026)
- Grok Build (`grok`, 14-day Premium trial expiring Jan 13, 2027; pinned to trial-included Grok/Composer models only)

These are Nick's four captured Antigravity switching accounts. Note the
account clocks: trumpernickel2's $1.99 promo expires ~mid-Jan 2027 then drops
to free; controlman756 is $4.99 x 3, cancel after the third charge (~Mar 14,
2027); hunt4332yes is a $9.99 x 2 promo that expires Feb 28, 2027. Dashboard should show those dates so a dead account isn't selected
silently.

Dashboard behavior:

- Two selectors (Maker, Checker), an assignment-mode setting
  (**Persistent** / **Round robin**, see above), + current state: assignment
  for the PR in flight (locked), assignment that will apply to the next PR
  (in round-robin mode, the swapped pair), runner status, last round result.
- A change to selectors or mode applies to the NEXT PR, never mid-PR —
  roles stay fixed within a PR's rounds. If nothing is in flight, it
  applies immediately. Dashboard config stores: maker, checker, mode, and
  last-assigned pair (round-robin state survives runner restarts).
- Validation: the identical choice cannot be both maker and checker.
  agy-vs-agy on two different accounts IS allowed (Nick, Dec 27, 2026:
  "yes allow"), reversing the morning design's ruling-out. Dashboard shows a
  same-model warning when both sides are agy (weaker independence: shared
  blind spots), but does not block it. Claude-vs-Claude is impossible by
  construction (one Claude choice, identical choice blocked).
- Quota display per choice: Claude from `claude -p "/usage"`; the currently
  active agy account from `agy usage --json`. Inactive agy accounts show
  last-seen quota + timestamp only — checking them requires switching to
  them, and background quota refresh stays OFF (internal-API suspension risk).
- Dashboard writes a config file on Nick's PC; the runner reads it before
  each PR. No config in GitHub. Config also stores the repo watch list
  (next section).
- Hosting: `makerchecker.nickweseman.com`, following Nick's PC-app pattern —
  app on his PC (loopback bind), reached via the existing home-pc Cloudflare
  Tunnel, whole hostname behind Cloudflare Access (Nick only, One-time PIN,
  1-month session, path blank; no bypass, health endpoint included), like
  Body Tracker / Smart Home Manager. NOT Cloudflare Pages: the dashboard
  writes config the PC runner reads and reflects live runner/quota state.
  Setup order per his other apps: Access app first, then tunnel route, then
  verify unauthenticated requests 302 to Access.

How an agy selection actually takes effect (the plumbing under the dropdown):

- `agy` has no `--account` flag; the account is ambient credential state.
  Before an agy round, the runner runs Nick's existing
  `switch-agy.ps1 <email>` (OneDrive Scripts\tools, in PATH), verifies the
  active account, runs quota preflight, then launches `agy -p`.
- If maker and checker are both agy (different accounts), the runner switches
  between every round. agy rounds are strictly serialized — never parallel.
- Switching force-closes the Antigravity GUI. The runner must not switch
  while Nick is interactively using Antigravity: check for a running GUI /
  recent activity and defer (PR waits, dashboard shows why), never kill his
  session to start a round.
- BUILD-TIME VERIFICATION REQUIRED: confirm `agy -p` and `agy usage` actually
  follow the account `switch-agy.ps1` sets (the script restores the genuine
  unified credential; CLI token handling differed historically). Test on all
  three accounts before trusting the dropdown. Also verify what reports the
  active account for the runner's guard check.
- Never Sign out inside Antigravity (revokes token server-side); switching is
  via the script only. Smart auto-switch / background refresh / account sync
  stay off.

## Repo watch list (Nick, Dec 27, 2026)

The dashboard has a dropdown of ALL Nick's GitHub repos; he adds repos to a
watch list, and the maker/checker loop picks up labeled issues/PRs in
watched repos automatically. No per-repo runner setup by hand.

- Dropdown source: GitHub API list of repos Nick can access (owner +
  collaborator, private included, paginated), with search filter and a
  refresh button. Already-watched repos are marked; archived repos are
  shown disabled. The `makerchecker` system repo itself is excluded —
  the loop does not modify itself.
- Adding a repo takes effect immediately: runner starts polling it on the
  next cycle. On add, the system auto-creates the four state labels
  (`needs-maker` / `needs-checker` / `needs-nick` / `approved`) if missing
  and prepares a local clone (one working copy per watched repo, branch per
  issue). Adding a repo does not check for or warn about contract files
  (Nick, Dec 29, 2026) — issue acceptance criteria drive the loop.
- Removing a repo stops new pickups; a PR already in flight in that repo
  finishes its loop. Removal deletes nothing in GitHub (labels, branches,
  PRs stay).
- One global queue across watched repos, FIFO by when the label was applied,
  one active PR at a time (account switching + quota make parallelism a
  later upgrade, not v1). Maker/checker selection + mode are global across
  all watched repos, not per-repo (Nick, Dec 27, 2026). Dashboard shows the queue and per-repo state: watched repos,
  open loop items, in-flight PR, parked (quota/needs-nick) items.
- Lift Log is simply the first repo added to the watch list.
- Muse intake files issues only into watched repos; if Nick dictates a
  feature for an unwatched repo, Muse says so and he adds it in the
  dashboard first (or Muse files it unlabeled and it waits).

## The loop

1. Nick -> Muse: "add X" (gym, car, wherever).
2. Muse -> GitHub issue with mini-spec + acceptance criteria (A1, A2, ...),
   labeled `needs-maker` — always straight-to-maker, no approval step
   (Nick, Dec 27, 2026). Muse reports back to Nick what was filed so a
   misread can be caught in chat; relabeling the issue `needs-nick` stops
   the runner from launching it (runner never launches `needs-nick`).
3. Runner sees the label, launches the maker headless; maker implements,
   opens PR with evidence per criterion, label flips to `needs-checker`.
4. Runner launches the checker headless; checker posts its review on the PR,
   label flips to `needs-maker` (defects, by criterion ID) or `approved`.
5. Loop until approved, or 3 rounds -> `needs-nick`.
6. Runner auto-merges the `approved` PR (Nick, Dec 27, 2026), subject to
   the mergeable/conflict rules below. Muse polls watched repos every
   30 min for newly merged PRs and `needs-nick` items (silent otherwise)
   and messages Nick the summary/escalation. Nick does not merge.

The PR thread is the maker<->checker conversation and the audit record.
GitHub labels carry state: `needs-maker` / `needs-checker` / `needs-nick` /
`approved`. The label flip is the handoff.

Repo contract files (from the original design): `SPEC.md` (what to build),
`ACCEPTANCE.md` (testable criteria with IDs, written before implementation),
`DECISIONS.md` (key decisions + who made them), `STATUS.md` (phase, verified,
open). Spec/acceptance change only via Nick + Muse, amendments logged.
These files are optional in a watched repo: maker and checker read whichever
exist, and nothing creates them automatically.

## Runner (the plumbing)

A Python script on Nick's PC. Agents are sessions, not daemons; the runner
is the alarm clock + traffic cop. It contains no intelligence.

- Polls GitHub labels in every watched repo every few minutes (polling beats
  webhooks at this scale; latency is negligible next to a maker round, and
  state in GitHub survives the PC sleeping). Watch list is read from the
  dashboard config each cycle, so adds/removes need no runner restart.
- Launches `agy -p` / `claude -p` headless with the role prompt.
- Guardrails enforced in code, not prompts: 3-round cap then `needs-nick`,
  one agent at a time per PR (lock), per-session timeout, never launches on
  a `needs-nick` PR, unsets `ANTHROPIC_API_KEY` so Claude bills the Pro
  subscription instead of API rates.
- Merge gate + auto-merge: merges checker-`approved` PRs automatically
  (Nick, Dec 27, 2026), and only those, and only when every check run on the
  PR head has passed (Nick, 2026-12-30). This substitutes for branch
  protection, which GitHub Free does not offer on private repos
  (GitHub Pro $4/mo would unlock it; start without).
- Logs every launch/result locally for audit.
- Runs as a Windows Scheduled Task at login or in a terminal.

## Quota preflight

Before launching a round, the runner checks quota. If the account fails, the
next agy account in pool order that passes takes over at once (Nick,
2026-12-30, replacing the Dec 27 "wait, no auto-rotate" rule). The item waits,
with a PR comment, only when no agy account can start. Preflight BOTH sides before round 1 — starting a
maker round you can't afford to check wastes the most.

- agy: `agy usage --json` — exact `remaining_fraction` / `reset_time` per
  bucket, zero quota cost.
- Claude: `claude -p "/usage"` — session/weekly percentages + reset times.
- Grok Build: `grok usage --json` — weekly `usedPercent` + `resetsAt`, zero quota cost.
- Thresholds (Nick, Dec 27, 2026), applied per agent in either role:
  an agy round requires 5-hour >= 20% and weekly >= 15% remaining;
  a Claude round requires session >= 15% and weekly >= 10% remaining;
  a Grok Build round requires weekly >= 15% remaining.
  Always keep ~10% interactive reserve for Nick. Below threshold = move
  to the next agy account; park only when none can start.
- Cost model: issue size label (S/M/L) set at filing, refined by history —
  runner logs quota before/after each round.

## Subscriptions, not API prices

- Claude headless signed in with the Pro plan draws on subscription limits
  (as long as `ANTHROPIC_API_KEY` is unset).
- agy: Dec 1, 2026 Antigravity terms permit unmodified `agy -p` headless and
  calling it as a tool/subagent from another harness. Still banned: OAuth
  tokens in third-party software, raw-model-proxy use, pooling/sharing.
  Nick's Dec 27 dashboard decision supersedes the original single-account
  rule: all three agy accounts are selectable, including agy-vs-agy.
  The Dec 27 "no auto-rotate" guardrail was dropped on 2026-12-30 (Nick).
  Its reason still stands as a known risk: automated quota-driven rotation is
  the pattern that risks pooling flags.
- `agy` account = ambient credential state (no `--account` flag), set by
  `switch-agy.ps1` per the dashboard section above. Runner verifies the
  active account matches the dashboard selection before launching.
- Muse scheduled polls count against Muse usage like any other job.

## Escalation to Nick (only these)

- Spec ambiguity that can't be resolved from `DECISIONS.md` / prior context
- Scope change (add/drop a feature)
- Destructive/irreversible action (data migration, deleting, spending)
- Loop exhausted (3 failed rounds)
- A judgment call with real tradeoffs (cost vs quality, UX direction)
- Semantic merge conflict (see below)

Everything else — implementation details, test failures, refactors, minor
deviations — maker and checker settle between themselves and log it.

## Merge conflicts

Runner checks GitHub's `mergeable` flag on approved PRs before merging.

- Mechanical (nearby lines, formatting, lockfiles): label back to
  `needs-maker` to rebase/resolve/re-test, then checker does a delta review
  of just the conflict resolution.
- Semantic (master changed behavior the PR depends on): `needs-nick`, with
  checker explaining both sides.
- Prevention: maker rebases before opening the PR and before each fix round;
  one feature in flight per repo area; short-lived branches.

## Failure modes designed against

- Checker goes soft over rounds -> criteria are binary; checker cites
  evidence per criterion.
- Maker games the tests -> checker holds/runs its own verification.
- Spec drift -> only Nick + Muse amend spec/acceptance, logged.
- Infinite loop -> 3-round cap + escalation.
- Faithfully-wrong spec (Muse misreads Nick at the gym) -> risk accepted
  with always-straight-to-maker intake; mitigation is Muse reporting what
  was filed back to Nick in chat, and `needs-nick` relabel as the stop.
- Quota bonfire -> preflight, thresholds, reserve, round cap, fast lane.

## Fast lane

Mechanical/low-risk changes skip the checker. Muse marks them `fast-lane`
at filing (only Muse/Nick set this label); runner auto-merges after the
maker round if the issue's stated tests pass, no checker verdict needed.
Reserve the full loop for features where a bug costs real time later.

## Private repos

Works fine. Muse's GitHub connection needs each watched repo granted;
runner uses Nick's `gh` CLI login on his PC (covers all his repos, which
the watch-list dropdown requires anyway); agy/Claude run locally with
Nick's credentials. Only limitation: no branch protection on private repos
under GitHub Free — runner is the merge gate.

## Implementation contracts (lean defaults; Nick can veto any)

State machine — the runner owns all label flips; agents never flip labels:
- Entry: issue labeled `needs-maker` in a watched repo. Runner claims it in
  state (below), locks the current maker/checker assignment to it, launches
  maker. Maker pushes branch `mc/issue-<n>` and opens a PR with
  `Closes #<n>`; runner labels the PR `needs-checker` and removes
  `needs-maker` from the issue.
- Checker posts its review ending with exactly one verdict line:
  `VERDICT: APPROVED` / `VERDICT: DEFECTS` / `VERDICT: NEEDS-NICK`.
  Runner parses it and flips the PR label to `approved` / `needs-maker` /
  `needs-nick`. Unparseable verdict: re-run checker once, then `needs-nick`.
- A round = one maker submission + one checker verdict. Cap = 3 verdicts;
  third `DEFECTS` -> `needs-nick`. Issue closes via `Closes #<n>` on merge.
- Quota-parked: label unchanged; state records parked reason + reset time.
  Dashboard shows a Reassign button per parked item, applying the current
  dashboard selection to that item only.
- On adding a repo, pre-existing labeled items are NOT picked up until Nick
  confirms them in the dashboard (no surprise backlog runs).

Git / workspace:
- Runner clones under `%USERPROFILE%\makerchecker\repos\<owner>__<repo>` —
  never Nick's own checkouts. Base branch = repo default branch (via `gh`).
  Dirty clone or unexpected branch state -> stop, `needs-nick`, no cleanup
  guesses. Merge = squash + delete branch. Agents work only inside the
  clone; no direct pushes to the default branch.

Config / state (single-writer each, atomic rename writes):
- `%USERPROFILE%\makerchecker\config.json` — dashboard writes, runner
  reads: maker, checker, mode, watched repos.
- `%USERPROFILE%\makerchecker\state.json` — runner writes, dashboard
  reads: queue, in-flight item {repo, issue/PR, round, locked assignment,
  started, pid}, last-assigned pair, parked items, last-seen quotas, log
  tail. One runner instance only (lock file).

Sessions / crash recovery:
- Fresh headless session per round; prompt = role file + issue/PR context.
  Poll every 3 min; timeouts 60 min maker / 30 min checker. Exact CLI
  permission flags are a Phase 0 verification (below), not assumed.
  Checker runs in its own checkout of the PR branch; if it modifies files,
  runner discards them and flags it in the PR.
- Runner crash / PC sleep mid-round: on restart, in-flight pid dead +
  label unchanged = interrupted; relaunch that round once. Second
  interruption of the same round -> `needs-nick`.
- After an agy round that required switching, runner restores Nick's
  previously active account (unless he is using the GUI by then).

Phase 0 spike (before building on assumptions; report results, stop if any
fails): `agy -p`/`agy usage` follow `switch-agy.ps1` on all 3 accounts;
how to read the active account; `agy usage --json` schema; parsing
`claude -p "/usage"`; headless permission flags for both CLIs; detecting
interactive Antigravity GUI use; Lift Log repo slug + test command
(confirmed with Nick when adding it to the watch list).

## Build order (when authorized)

Each step is done only when its behavior is demonstrated live (not just
coded), and documented in the repo's `AGENTS.md` so a fresh session can
continue — Nick's standard phase-end handoff.

0. Phase 0 spike (above); report pass/fail per item before proceeding.
1. Issue/PR templates in the `makerchecker` repo (acceptance-criteria
   format, evidence format); state labels are auto-created per watched repo.
2. Maker + checker instruction files in the repo (model-neutral).
3. Runner script on Nick's PC (poll watched repos, launch, guardrails,
   quota preflight, merge gate, logging) + verify `agy -p` follows
   `switch-agy.ps1` account on all three accounts.
4. Dashboard (maker/checker selectors, mode setting, repo dropdown +
   watch list, quota + account-expiry display, config file the runner
   reads), PC-hosted behind Cloudflare Access PIN.
5. Muse scheduled poll for merged / `needs-nick` across watched repos.
6. Add Lift Log to the watch list; one small feature end-to-end as the
   first loop. Done = issue filed straight-to-maker, PR checked against
   criteria, auto-merged, deployed, Nick got the summary, and a forced
   quota-park + a runner restart mid-round both recover as specified.

## Decisions settled Dec 27, 2026

- Dashboard at makerchecker.nickweseman.com; repo `makerchecker`;
  first target Lift Log. Muse is spec-only for the build.
- Maker/checker selectors: Claude or agy on trumpernickel2@yahoo.com,
  controlman756@gmail.com, nick.weseman@gmail.com (hunt4332yes@gmail.com
  added Dec 31, 2026). agy-vs-agy allowed;
  identical choice blocked.
- Assignment mode setting: Persistent (default) or Round robin.
- Intake always straight-to-maker. Runner auto-merges on checker approval.
- Quota thresholds: agy round 5h >=20% / weekly >=15%; Claude round
  session >=15% / weekly >=10%; ~10% interactive reserve. (Its
  "wait for reset, no auto-rotate" part was replaced on 2026-12-30.)
- Repo watch list: dashboard dropdown of all Nick's repos; adding a repo
  makes the loop pick it up automatically (labels auto-created, Lift Log
  first).

## Approved decisions

Approved changes to this spec after the original design.

- 2026-12-29 (Nick): removed the dashboard warning for missing contract
  files. Reason: it was checked only when a repo was added, was forgotten on
  restart, and reported every file missing when GitHub was unreachable;
  nothing depended on it, because the loop runs from issue acceptance
  criteria.
- 2026-12-30 (Nick): parallel runner. Replaces "one active PR at a time" and
  "agy rounds are strictly serialized": up to 3 sessions at once
  (configurable), one per repo, fast lane first, repos taking turns. agy
  sessions overlap only on the same account. Makers no longer wait for CI:
  they exit `CI_PENDING` and the runner watches the runs. Reason: makers held
  the only slot for 45-60 min on 2026-12-29.
- 2026-12-30 (Nick): account pool at claim time. Narrows "no quota-based
  rerouting": when an item is first claimed, an account under its threshold is
  skipped and another account in the pool may take it. No rotation mid-loop:
  the pair is locked for that item and waits for quota.
- 2026-12-30 (Nick): scheduled quota refresh of every account, hourly by
  default. Replaces "background quota refresh stays OFF" for inactive agy
  accounts. It uses the official `agy usage` with switch, check, switch back,
  costs 0 tokens, and can be turned off (`quota_refresh_minutes: 0`).
- 2026-12-30 (Nick): quota urgency. At first claim the runner takes the account
  above threshold whose weekly quota must be used soonest (% left / hours to
  the earlier of reset and account expiry), instead of the first one above
  threshold. The dashboard's pair decides only ties and unknown urgency. The
  checker still comes from a different model family when one is available. 5h
  and session windows do not count towards urgency, because they would always
  outrank weekly ones; their minimums still apply.
- 2026-12-30: each item has its own maker and checker worktree. Unsaved work
  is moved aside and kept, instead of stopping at `needs-nick`.
- 2026-12-30 (Nick): escalation emails. The runner sends one email per
  `needs-nick` escalation through Cloudflare Email Sending. No per-PR,
  per-merge or digest email. Reason: escalations should reach Nick directly.
- 2026-12-30 (Nick): rotate accounts on low quota. Replaces the Dec 27 "wait,
  no auto-rotate" decision and the "no rotation mid-loop" part of the account
  pool decision above. Reason: `index#1` waited for one account's reset while
  two others were idle.
- 2026-12-30 (Nick): CI-green merge gate. Checker approval alone no longer
  merges. Reason: on 2026-12-29 a PR was merged while an iOS job on its head
  had failed.
- 2026-12-30 (Nick): the runner updates and restarts itself when idle. Reason:
  merged runner code did not run until someone restarted it.
- 2026-12-30 (Nick): makers get a least-privilege Cloudflare login and a local
  secrets store. Work that is not live, or cannot be verified live, ends in
  `needs-nick` with the exact blocker, never "merged, plus commands". Reason:
  `warranty_tracker#1` was merged but not live.
- 2026-12-30 (Nick): explicit assignment beats quota urgency. Replaces the
  earlier 2026-12-30 "dashboard's pair decides only ties and unknown urgency"
  rule. The explicit assignment (`config.maker` / `config.checker`, with
  round-robin swapping via `choose_next_assignment`) claims for both roles
  whenever eligible (even if another account is more urgent, even if the
  explicit checker is the same model family, and even if the explicit agent is
  not in `agent_pool`). Urgency becomes fallback-only when the explicit agent
  is ineligible (`low`, `busy` when launching now, `gui`, `error`, or taken by
  maker), using the existing pool ranking (checker: other model family first,
  then most urgent; maker: most urgent). The dashboard "Use next" badge stays
  as advisory burn-or-lose info. Reason: `lift_log#7` was claimed by an `agy`
  account after Nick explicitly set `maker=grok`.
- 2026-12-31 (Nick): while Antigravity is open, an item whose agy account is
  not the logged-in one runs on the logged-in account instead of waiting, if
  that account has quota and is not the item's other role. The login is still
  never switched while Antigravity is open. Reason: items waited for it to be
  closed although a usable account was already logged in.
- 2026-12-31 (Nick): the repo owner's issue comments are part of the spec that
  makers and checkers get; the newest wins over the issue body, and comments
  from anyone else are left out. Reason: makers built from issue bodies that
  Nick had already corrected in comments.
- 2026-12-31 (Nick): code that does not compile, test code included, goes
  straight back to the maker without a checker review, even where failing
  tests do not block delivery. Reason: a checker round was spent on it.
- 2026-12-31 (Nick): merge conflicts and unfinished builds do not use up the
  3 defect rounds (with limits, so nothing loops forever), and a conflicting
  PR goes back to the maker before any review. Only a conflict where the two
  issues contradict each other goes to Nick. Reason: `lift_log_native` PR 18
  was escalated although nothing in it needed a decision.
- 2026-12-31 (Nick): five changes so that items do not get stuck or lost, and
  reach Nick only for real decisions. (1) A regular check finds open items
  with a missing or conflicting label, a closed issue or no progress; it
  repairs what it can and lists the rest. (2) Temporary failures get 3 tries,
  and finished work is saved; replaces "relaunch once" and "re-run once".
  (3) A second agent reads each escalation first and answers it if the issue
  or repo does; spending, deleting data and scope changes always go to Nick.
  (4) The default branch is checked after each merge, and there are emails for
  that, for items waiting more than a day, and for a runner gone quiet;
  replaces "no other email". (5) By default a repo finishes its open work
  before a new issue starts, and makers write handoff notes in
  `docs/changes/issue-<n>.md` instead of `AGENTS.md`, an exception to the
  global "AGENTS.md in the same commit" rule for the watched repos. Reason: a
  review found that single temporary failures ended in `needs-nick`, that
  unlabeled items were never seen again, and that open PRs conflicted because
  all of them edited `AGENTS.md`.
