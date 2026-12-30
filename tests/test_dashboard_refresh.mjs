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

const tests = [
  ["poll interval registered", testPollIntervalRegistered],
  ["visibility/focus fetch immediately", testVisibilityAndFocusFetchImmediately],
  ["failed poll stale indicator", testFailedPollShowsStaleThenSuccessClears],
  ["updated time advances", testUpdatedTimeAdvancesOnSuccess],
  ["asset mismatch reload once", testAssetMismatchReloadsOnceMatchingDoesNot],
  ["missing asset version no reload", testMissingAssetVersionDoesNotReload],
  ["unsaved edits survive and defer reload", testUnsavedSelectorEditsSurvivePollAndDeferReload],
  ["scroll preserved", testScrollPreservedAcrossPoll],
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
