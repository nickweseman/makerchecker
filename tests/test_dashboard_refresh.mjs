import assert from "node:assert/strict";
import { bootDashboard } from "./dashboard_refresh_harness.mjs";

function sampleState(overrides = {}) {
  return {
    runner: { status: "idle", last_poll_at: "2026-12-30T23:41:06Z", commit: "abc" },
    antigravity_gui: { running: false, process_count: 0 },
    active_agy_account: "controlman756@gmail.com",
    config: {
      watched_repos: [],
      max_slots: 3,
      mode: "persistent",
      maker: "claude",
      checker: "grok",
      agent_pool: ["claude", "grok"],
    },
    valid_agents: ["claude", "grok"],
    accounts: {
      claude: { label: "Claude", provider: "claude", clock_note: "", severity: "info" },
      grok: { label: "Grok Build", provider: "grok", clock_note: "", severity: "info" },
    },
    queue: [],
    parked: {},
    slots: {},
    ci_pending: {},
    quotas: {},
    quota_status: {},
    quota_urgency: {},
    urgency_order: ["claude", "grok"],
    use_next: "claude",
    quota_refresh: {},
    asset_version: "aaa111",
    asset_versions: { "app.js": "aaa111", "style.css": "ccc111" },
    log_tail: [],
    next_assignment: { maker: "claude", checker: "grok" },
    last_assigned: null,
    ...overrides,
  };
}

async function testPollIntervalRegistered() {
  const page = await bootDashboard();
  const poll = page.intervals.find((item) => item.ms === 15000);
  assert.ok(poll, "expected a 15s state poll interval");
  assert.ok(page.intervals.every((item) => item.ms <= 15000), "visible poll must be at most 15s");
  assert.equal(page.stateFetches().length, 1);
  assert.equal(page.quotaFetches().length, 0);
  assert.ok(page.stateFetches().every((c) => c.method === "GET"));
}

async function testVisibilityAndFocusFetchImmediately() {
  const page = await bootDashboard();
  const afterLoad = page.stateFetches().length;
  page.setHidden(true);
  page.document.dispatch("visibilitychange");
  await page.flush();
  assert.equal(page.stateFetches().length, afterLoad, "hidden tab should not fetch on visibilitychange");

  await page.becomeVisible();
  assert.equal(page.stateFetches().length, afterLoad + 1, "returning to the tab must fetch immediately");

  await page.focusWindow();
  assert.equal(page.stateFetches().length, afterLoad + 2, "window focus must fetch immediately");
  assert.equal(page.quotaFetches().length, 0);
}

async function testFailedPollShowsStaleThenSuccessClears() {
  const page = await bootDashboard();
  assert.equal(page.staleHidden(), true);
  const firstUpdated = page.updatedText();
  assert.match(firstUpdated, /^Updated .+ CT$/);

  page.setFailState(true);
  await page.tickPoll();
  assert.equal(page.staleHidden(), false, "failed poll must show the stale indicator");
  assert.match(page.staleText(), /Connection lost — retrying, last updated .+ CT/);
  assert.equal(page.updatedText(), firstUpdated, "failed poll must keep the last successful Updated time");

  page.setFailState(false);
  page.advanceMs(15000);
  await page.tickPoll();
  assert.equal(page.staleHidden(), true, "next successful poll must clear the stale indicator");
  assert.notEqual(page.updatedText(), firstUpdated, "Updated time must advance after a later successful poll");
  assert.match(page.updatedText(), /^Updated .+ CT$/);
}

async function testUpdatedTimeAdvancesOnSuccess() {
  const page = await bootDashboard();
  const first = page.updatedText();
  page.advanceMs(15000);
  await page.tickPoll();
  const second = page.updatedText();
  assert.match(first, /^Updated .+ CT$/);
  assert.match(second, /^Updated .+ CT$/);
  assert.notEqual(second, first);
}

async function testAssetMismatchReloadsOnceMatchingDoesNot() {
  const matching = await bootDashboard();
  await matching.tickPoll();
  assert.equal(matching.reloadCount, 0, "matching asset versions must not reload");

  const mismatch = await bootDashboard();
  mismatch.setStateImpl(async () =>
    sampleState({
      asset_version: "bbb222",
      asset_versions: { "app.js": "bbb222", "style.css": "ccc111" },
    })
  );
  await mismatch.tickPoll();
  assert.equal(mismatch.reloadCount, 1, "asset-version mismatch must reload once");
  await mismatch.tickPoll();
  await mismatch.becomeVisible();
  assert.equal(mismatch.reloadCount, 1, "the same mismatch must not reload again");
}

async function testMissingAssetVersionDoesNotReload() {
  const page = await bootDashboard({
    stateImpl: async () => {
      const st = sampleState();
      delete st.asset_version;
      delete st.asset_versions;
      return st;
    },
  });
  await page.tickPoll();
  assert.equal(page.reloadCount, 0, "a failed/missing version check must not reload");
}

async function testUnsavedSelectorEditsSurvivePollAndDeferReload() {
  const page = await bootDashboard();
  page.setMaker("grok");
  assert.equal(page.makerValue(), "grok");
  await page.tickPoll();
  assert.equal(page.makerValue(), "grok", "unsaved maker edits must survive the poll");

  page.setStateImpl(async () =>
    sampleState({
      asset_version: "bbb222",
      asset_versions: { "app.js": "bbb222", "style.css": "ddd222" },
    })
  );
  await page.tickPoll();
  assert.equal(page.reloadCount, 0, "reload must wait while assignment edits are unsaved");
  assert.equal(page.elements.get("assetReloadBanner").classList.contains("hidden"), false);
  assert.equal(page.makerValue(), "grok");
}

async function testScrollPreservedAcrossPoll() {
  const page = await bootDashboard({ scrollY: 320 });
  page.window.scrollY = 320;
  await page.tickPoll();
  assert.equal(page.window.scrollY, 320);
}

async function testParallelCheckerAndCiBothVisible() {
  const page = await bootDashboard({
    stateImpl: async () =>
      sampleState({
        runner: { status: "running", last_poll_at: "2026-12-30T23:41:06Z", commit: "abc" },
        slots: {
          "1": {
            slot: 1,
            repo: "nickweseman/lift_log_native",
            issue_number: 9,
            pr_number: 10,
            role: "checker",
            round: 1,
            branch: "mc/issue-9",
            pid: 4242,
            started_at: "2026-12-30T23:40:00Z",
            locked_assignment: { maker: "grok", checker: "claude" },
          },
        },
        ci_pending: {
          "nickweseman/lift_log_native#9": {
            repo: "nickweseman/lift_log_native",
            kind: "pr",
            number: 10,
            issue_number: 9,
            pr_number: 10,
            parallel_checker: true,
            label: "needs-checker",
            status: "watching",
            since: "2026-12-30T23:35:00Z",
            last_checked_at: "2026-12-30T23:41:00Z",
            runs: [
              { id: 1, name: "iOS", url: "https://example.test/1", attempt: 1, outcome: "pending" },
              { id: 2, name: "Tests", url: "https://example.test/2", attempt: 1, outcome: "green" },
            ],
          },
        },
      }),
  });
  const inFlightHtml = page.elements.get("inFlightBox").innerHTML;
  const ciHtml = page.elements.get("ciBox").innerHTML;
  assert.match(inFlightHtml, /nickweseman\/lift_log_native#10/);
  assert.match(inFlightHtml, /checker/);
  assert.match(inFlightHtml, /CI waiting in parallel/);
  assert.match(ciHtml, /nickweseman\/lift_log_native#9/);
  assert.match(ciHtml, /checker running/);
  assert.match(ciHtml, /iOS: pending/);
}

async function testNeedsNickAndSeparateCiLanesRendered() {
  const page = await bootDashboard({
    stateImpl: async () =>
      sampleState({
        runner: { status: "running", last_poll_at: "2026-12-30T23:41:06Z", commit: "abc" },
        needs_nick: [
          {
            repo: "nickweseman/lift_log_native",
            kind: "pr",
            number: 10,
            title: "Fix PWA/native icon collision (#9)",
            url: "https://github.com/nickweseman/lift_log_native/pull/10",
            reason_category: "round cap",
            reason: "Runner guardrail: reached the 3-round defect cap.",
            rounds_used: 3,
            parked_at: "2026-12-30T22:00:00Z",
            verdict_summary: "VERDICT: DEFECTS — Missing simulator evidence",
          },
        ],
        ci_pending: {
          "nickweseman/body_tracker_native#5": {
            repo: "nickweseman/body_tracker_native",
            kind: "pr",
            number: 6,
            issue_number: 5,
            pr_number: 6,
            artifact_deliverable: true,
            tests_gate: false,
            build_status: "green",
            test_status: "failed",
            ci_lanes: {
              build: {
                status: "green",
                runs: [{ id: 101, name: "IPA Build", url: "https://example.test/101", attempt: 1, outcome: "green" }],
              },
              test: {
                status: "failed",
                runs: [{ id: 102, name: "iOS Simulator Tests", url: "https://example.test/102", attempt: 1, outcome: "real" }],
              },
            },
            parallel_checker: true,
            label: "needs-checker",
            status: "watching",
            since: "2026-12-30T23:35:00Z",
            last_checked_at: "2026-12-30T23:41:00Z",
          },
        },
      }),
  });
  const nnHtml = page.elements.get("needsNickBox").innerHTML;
  assert.match(nnHtml, /nickweseman\/lift_log_native#10/);
  assert.match(nnHtml, /round cap/);
  assert.match(nnHtml, /3 rounds/);
  assert.match(nnHtml, /Flip → needs-maker/);
  assert.match(nnHtml, /Flip → needs-checker/);
  const ciHtml = page.elements.get("ciBox").innerHTML;
  assert.match(ciHtml, /Build \/ Artifact:/);
  assert.match(ciHtml, /Tests:/);
  assert.match(ciHtml, /non-blocking/);
  assert.match(ciHtml, /IPA Build: green/);
  assert.match(ciHtml, /iOS Simulator Tests: real/);
}

async function testQuotaCardsShowWeeklyFirst() {
  const win = (name) => ({ name, remaining_pct: 80, threshold_pct: 15, ok: true, reset_time: "2027-01-03T12:00:00Z" });
  const payloads = {
    claude: ["session", "weekly"],
    "agy:one@example.com": ["weekly", "5h"],
    "agy:two@example.com": ["5h", "weekly"],
    "agy:three@example.com": ["weekly", "5h"],
    grok: ["weekly"],
  };
  const agents = Object.keys(payloads);
  const byAgent = (fn) => Object.fromEntries(agents.map((a) => [a, fn(a)]));
  const page = await bootDashboard({
    stateImpl: async () =>
      sampleState({
        valid_agents: agents,
        urgency_order: agents,
        accounts: byAgent((a) => ({ label: a, provider: a.split(":")[0], clock_note: "", severity: "info" })),
        quotas: byAgent((a) => ({ ok: true, checked_at: "2026-12-30T23:40:00Z", windows: payloads[a].map(win) })),
        quota_status: byAgent(() => ({ age_seconds: 60, stale: false, never_checked: false })),
      }),
  });
  const cards = page.elements.get("quotaGrid").innerHTML.split('<div class="quota-windows').slice(1);
  const shown = cards.map((card) => [...card.matchAll(/quota-window-label">([^<]+)</g)].map((m) => m[1]));
  assert.deepEqual(shown, [["weekly", "session"], ["weekly", "5h"], ["weekly", "5h"], ["weekly", "5h"], ["weekly"]]);
}

async function testAttentionListAndAnswerButtons() {
  const item = { repo: "o/a", number: 7, kind: "pr", title: "T", url: "https://example.test/7", since: "2026-12-20T00:00:00Z" };
  const page = await bootDashboard({
    stateImpl: async () =>
      sampleState({
        needs_nick: [
          { ...item, parked_at: item.since, reason: "Which <units>?", question: "Which <units>?", options: ["Metric", "Imperial"] },
          { ...item, number: 8, parked_at: item.since, reason: "r", second_opinion: true },
        ],
        attention: [
          { ...item, number: 9, problem: "issue_closed", text: "Its issue is closed" },
          { ...item, number: 10, kind: "issue", problem: "no_label", text: "No label" },
          { ...item, number: 11, problem: "after_merge", text: "Merged, but broken" },
        ],
      }),
  });
  const nn = page.elements.get("needsNickBox").innerHTML;
  assert.match(nn, /data-nn-reason="Decision: Which &lt;units&gt;\? Metric"/);
  assert.equal((nn.match(/nn-option/g) || []).length, 2);
  assert.equal((nn.match(/Another agent is checking/g) || []).length, 1);
  assert.equal(page.elements.get("attentionWrap").classList.contains("hidden"), false);
  const rows = page.elements.get("attentionBox").innerHTML.split('class="parked-item"').slice(1);
  const actions = rows.map((r) => [...r.matchAll(/data-nn-action="([^"]+)"/g)].map((m) => m[1]));
  assert.deepEqual(actions, [["park", "close"], ["needs-maker", "park", "close"], []]);
}

async function testRecentlyCompletedList() {
  const item = { repo: "o/a", number: 7, title: "Add <b>", url: "https://example.test/7", merged_at: "2026-12-31T19:33:36Z" };
  const page = await bootDashboard({
    stateImpl: async () =>
      sampleState({ completed: [{ ...item, checks: "verified", maker: "grok" }, { ...item, number: 6, checks: "" }] }),
  });
  const rows = page.elements.get("completedBox").innerHTML.split('class="queue-item"').slice(1);
  assert.equal(rows.length, 2);
  assert.match(rows[0], /o\/a#7[^]*Add &lt;b&gt;[^]*merged Dec 31[^]*maker [^]*checks passed/);
  assert.doesNotMatch(rows[1], /pill|maker/);

  const old = await bootDashboard(); // a dashboard or runner from before this list existed
  assert.equal(old.elements.get("completedBox").innerHTML, "Nothing merged yet.");
}

const tests = [
  ["recently completed list", testRecentlyCompletedList],
  ["attention list and answer buttons", testAttentionListAndAnswerButtons],
  ["poll interval registered", testPollIntervalRegistered],
  ["visibility/focus fetch immediately", testVisibilityAndFocusFetchImmediately],
  ["failed poll stale indicator", testFailedPollShowsStaleThenSuccessClears],
  ["updated time advances", testUpdatedTimeAdvancesOnSuccess],
  ["asset mismatch reload once", testAssetMismatchReloadsOnceMatchingDoesNot],
  ["missing asset version no reload", testMissingAssetVersionDoesNotReload],
  ["unsaved edits survive and defer reload", testUnsavedSelectorEditsSurvivePollAndDeferReload],
  ["scroll preserved", testScrollPreservedAcrossPoll],
  ["parallel checker and CI both visible", testParallelCheckerAndCiBothVisible],
  ["needs-nick and separate CI lanes rendered", testNeedsNickAndSeparateCiLanesRendered],
  ["quota cards show weekly first", testQuotaCardsShowWeeklyFirst],
];

let failed = 0;
for (const [name, fn] of tests) {
  try {
    await fn();
    console.log(`ok  ${name}`);
  } catch (err) {
    failed += 1;
    console.error(`not ok  ${name}`);
    console.error(err && err.stack ? err.stack : err);
  }
}
if (failed) {
  console.error(`${failed} failed`);
  process.exit(1);
}
console.log(`${tests.length} passed`);
