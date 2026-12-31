(() => {
  let currentState = null;
  let allRepos = [];
  let setupPollTimer = null;
  let quotaPollTimer = null;
  const isSettingUp = (w) => w.labels_status === "running" || w.clone_status === "cloning";
  let activeLogFilter = "all";
  let bannerTimer = null;
  let assignmentDirty = false;
  let lastAgentOptionsHtml = "";
  const POLL_INTERVAL_MS = 15000;
  const ASSET_RELOAD_KEY = "mc-dashboard-asset-reload";
  let lastSuccessAt = null;
  let lastSuccessLabel = "";
  let pollFailed = false;
  let pendingAssetReload = false;
  let refreshInFlight = false;
  let refreshAgain = false;

  const $ = (id) => document.getElementById(id);

  function showBanner(msg, kind = "ok") {
    const el = $("banner");
    const text = $("bannerText");
    if (text) text.textContent = msg;
    else el.textContent = msg;
    el.className = `banner banner-${kind}`;
    el.classList.remove("hidden");
    if (bannerTimer) clearTimeout(bannerTimer);
    if (kind === "ok") {
      bannerTimer = setTimeout(() => el.classList.add("hidden"), 6000);
    }
  }

  function clearBanner() {
    $("banner").classList.add("hidden");
  }

  const ctClockFormatter = new Intl.DateTimeFormat("en-US", {
    timeZone: "America/Chicago",
    hour: "numeric",
    minute: "2-digit",
    second: "2-digit",
    hour12: true,
  });

  function formatClockCt(date = new Date()) {
    return ctClockFormatter.format(date);
  }

  function versionFromUrl(url) {
    if (!url) return "";
    try {
      return new URL(url, window.location.href).searchParams.get("v") || "";
    } catch (_) {
      const match = String(url).match(/[?&]v=([^&]+)/);
      return match ? decodeURIComponent(match[1]) : "";
    }
  }

  function loadedPageAssetVersions() {
    const script = document.querySelector('script[src*="/static/app.js"]');
    const style = document.querySelector('link[href*="/static/style.css"]');
    return {
      "app.js": versionFromUrl(script && (script.getAttribute("src") || script.src)),
      "style.css": versionFromUrl(style && (style.getAttribute("href") || style.href)),
    };
  }

  function serverAssetVersions(st) {
    if (!st || typeof st !== "object") return null;
    const versions = st.asset_versions && typeof st.asset_versions === "object" ? st.asset_versions : null;
    const appJs = (versions && versions["app.js"]) || st.asset_version || "";
    const styleCss = (versions && versions["style.css"]) || "";
    if (!appJs && !styleCss) return null;
    return { "app.js": String(appJs || ""), "style.css": String(styleCss || "") };
  }

  function assetReloadToken(versions) {
    return `${versions["app.js"] || ""}:${versions["style.css"] || ""}`;
  }

  function assetsMismatch(st) {
    const server = serverAssetVersions(st);
    if (!server) return false;
    const loaded = loadedPageAssetVersions();
    if (loaded["app.js"] && server["app.js"] && loaded["app.js"] !== server["app.js"]) return true;
    if (loaded["style.css"] && server["style.css"] && loaded["style.css"] !== server["style.css"]) return true;
    return false;
  }

  function showAssetReloadBanner() {
    const el = $("assetReloadBanner");
    if (!el) return;
    const text = $("assetReloadBannerText");
    if (text) text.textContent = "Dashboard files updated. Save assignment edits to reload.";
    el.classList.remove("hidden");
  }

  function hideAssetReloadBanner() {
    $("assetReloadBanner")?.classList.add("hidden");
  }

  function requestAssetReload(st) {
    const server = serverAssetVersions(st);
    if (!server) return false;
    const token = assetReloadToken(server);
    try {
      if (sessionStorage.getItem(ASSET_RELOAD_KEY) === token) return false;
      sessionStorage.setItem(ASSET_RELOAD_KEY, token);
    } catch (_) {}
    window.location.reload();
    return true;
  }

  function maybeReloadForAssets(st) {
    if (!assetsMismatch(st)) {
      pendingAssetReload = false;
      hideAssetReloadBanner();
      const server = serverAssetVersions(st);
      if (server) {
        try {
          if (sessionStorage.getItem(ASSET_RELOAD_KEY) === assetReloadToken(server)) {
            sessionStorage.removeItem(ASSET_RELOAD_KEY);
          }
        } catch (_) {}
      }
      return false;
    }
    if (assignmentDirty) {
      pendingAssetReload = true;
      showAssetReloadBanner();
      return false;
    }
    return requestAssetReload(st);
  }

  function renderUpdatedIndicator() {
    const el = $("updatedAt");
    if (!el) return;
    if (!lastSuccessAt) {
      el.textContent = pollFailed ? "Updated —" : "Updating…";
      el.className = "pill updated-pill " + (pollFailed ? "pill-err" : "pill-muted");
      return;
    }
    el.textContent = `Updated ${lastSuccessLabel} CT`;
    el.className = "pill updated-pill " + (pollFailed ? "pill-warn" : "pill-ok");
  }

  function showStaleBanner() {
    const el = $("staleBanner");
    if (!el) return;
    const when = lastSuccessLabel ? `${lastSuccessLabel} CT` : "never";
    const msg = `Connection lost — retrying, last updated ${when}`;
    const text = $("staleBannerText");
    if (text) text.textContent = msg;
    else el.textContent = msg;
    el.classList.remove("hidden");
  }

  function hideStaleBanner() {
    $("staleBanner")?.classList.add("hidden");
  }

  function activeInside(id) {
    const root = $(id);
    const active = document.activeElement;
    return Boolean(root && active && typeof root.contains === "function" && root.contains(active));
  }

  function selectsAreBusy() {
    return ["makerSelect", "checkerSelect", "modeSelect", "repoDropdown"].some((id) => {
      const el = $(id);
      return el && document.activeElement === el;
    });
  }

  async function apiFetch(url, options = {}) {
    const res = await fetch(url, {
      ...options,
      redirect: "manual",
      headers: {
        "Content-Type": "application/json",
        ...(options.headers || {}),
      },
    });
    // Cloudflare Access session expired -> reload so PIN prompt triggers cleanly
    if (res.type === "opaqueredirect" || res.status === 302) {
      window.location.reload();
      throw new Error("Session expired, reloading…");
    }
    const ct = (res.headers.get("content-type") || "").toLowerCase();
    if (ct.includes("text/html")) {
      window.location.reload();
      throw new Error("Unexpected HTML response (Access session expired), reloading…");
    }
    const data = await res.json();
    if (!res.ok) {
      throw new Error(data.error || `HTTP ${res.status}`);
    }
    return data;
  }

  function escapeHtml(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  const ctFormatter = new Intl.DateTimeFormat("en-US", {
    timeZone: "America/Chicago",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "numeric",
    minute: "2-digit",
    second: "2-digit",
    hour12: true,
    timeZoneName: "short",
  });

  const ctShortFormatter = new Intl.DateTimeFormat("en-US", {
    timeZone: "America/Chicago",
    month: "short",
    day: "numeric",
    hour: "numeric",
    minute: "2-digit",
    hour12: true,
    timeZoneName: "short",
  });

  function formatCentralTime(val, short = false) {
    if (!val) return "";
    const s = String(val);
    if (!/^\d{4}-\d{2}-\d{2}T/.test(s)) return s;
    const d = new Date(s);
    if (Number.isNaN(d.getTime())) return s;
    return (short ? ctShortFormatter : ctFormatter).format(d);
  }

  function formatElapsed(iso) {
    if (!iso) return "";
    let ms = Date.now() - new Date(iso).getTime();
    if (Number.isNaN(ms)) return "";
    if (ms < 0) {
      if (ms > -5000) ms = 0;
      else return "";
    }
    const sec = Math.floor(ms / 1000);
    if (sec < 60) return `${sec}s`;
    const min = Math.floor(sec / 60);
    const remSec = sec % 60;
    if (min < 60) return `${min}m ${remSec}s`;
    const hr = Math.floor(min / 60);
    return `${hr}h ${min % 60}m`;
  }

  function agentLabel(id) {
    if (!currentState || !currentState.accounts || !currentState.accounts[id]) return id || "—";
    return currentState.accounts[id].label;
  }

  function agentFamily(id) {
    if (!id) return "";
    const meta = currentState?.accounts?.[id];
    if (meta && meta.provider) return meta.provider;
    return id.startsWith("agy:") ? "agy" : id.split(":")[0];
  }

  function ghIssueUrl(repo, num, isPr = false) {
    return `https://github.com/${repo}/${isPr ? "pull" : "issues"}/${num}`;
  }

  function classifyLogEvent(ev) {
    const e = String(ev || "").toLowerCase();
    if (e.includes("err") || e.includes("fail") || e.includes("crash") || e.includes("escalat")) return { group: "quota", cls: "ev-err" };
    if (e.includes("park") || e.includes("warn") || e.includes("defer") || e.includes("conflict")) return { group: "quota", cls: "ev-warn" };
    if (e.includes("quota")) return { group: "quota", cls: "ev-quota" };
    if (e.includes("maker")) return { group: "maker", cls: "ev-maker" };
    if (e.includes("checker")) return { group: "checker", cls: "ev-checker" };
    if (e.includes("handoff") || e.includes("merge") || e.includes("approv")) return { group: "flow", cls: "ev-flow" };
    return { group: "flow", cls: "ev-quota" };
  }

  function formatAge(seconds) {
    if (seconds < 60) return "just now";
    const min = Math.floor(seconds / 60);
    if (min < 60) return `${min}m ago`;
    const hr = Math.floor(min / 60);
    return hr < 48 ? `${hr}h ago` : `${Math.floor(hr / 24)}d ago`;
  }

  function lanePillClass(status, isBuild = false, nonBlocking = false) {
    if (status === "green") return "pill-ok";
    if (status === "pending" || status === "none" || !status) return "pill-muted";
    if (status === "failed") return isBuild || !nonBlocking ? "pill-err" : "pill-warn";
    return "pill-warn";
  }

  function laneStatusText(status) {
    if (!status || status === "none") return "none";
    if (status === "capacity") return "no machine";
    return status;
  }

  function renderLaneStatusPills(buildStatus, testStatus, artifactDeliverable = false, testsGate = false) {
    const b = buildStatus && buildStatus !== "none" ? buildStatus : "";
    const t = testStatus && testStatus !== "none" ? testStatus : "";
    if (!b && !t) return "";
    const nonBlocking = Boolean(artifactDeliverable && !testsGate);
    const pills = [];
    if (b) {
      pills.push(
        `<span class="pill ${lanePillClass(b, true, false)} pill-xs">Artifact: ${escapeHtml(laneStatusText(b))}</span>`
      );
    }
    if (t) {
      const suffix = nonBlocking && t !== "green" && t !== "pending" ? " (non-blocking)" : "";
      pills.push(
        `<span class="pill ${lanePillClass(t, false, nonBlocking)} pill-xs">Tests: ${escapeHtml(laneStatusText(t))}${suffix}</span>`
      );
    }
    return pills.join(" ");
  }

  const ATTENTION_LABELS = {
    set_aside: "set aside",
    issue_closed: "issue closed",
    no_label: "no label",
    confirm: "needs your OK",
    stalled: "not moving",
    after_merge: "failed after merge",
  };

  // Checks on the default branch after the merge
  const COMPLETED_CHECKS = {
    watching: ["checks running", "pill-running"],
    verified: ["checks passed", "pill-ok"],
    no_checks: ["no checks", "pill-muted"],
    failed_before: ["was already failing", "pill-warn"],
    failed: ["checks failed", "pill-err"],
  };

  const ACTION_BUTTONS = {
    "needs-maker": ["btn-primary", "Flip → needs-maker"],
    "needs-checker": ["btn-secondary", "Flip → needs-checker"],
    park: ["btn-ghost", "Park"],
    close: ["btn-danger", "Close"],
  };

  function itemData(n) {
    return `data-nn-repo="${escapeHtml(n.repo)}" data-nn-num="${escapeHtml(n.number)}" data-nn-kind="${escapeHtml(n.kind || "pr")}"`;
  }

  function itemButtons(n, actions) {
    return actions
      .filter((a) => a !== "needs-checker" || n.kind !== "issue") // only a PR can be checked
      .map((a) => `<button class="btn ${ACTION_BUTTONS[a][0]} btn-sm" data-nn-action="${a}" ${itemData(n)}>${ACTION_BUTTONS[a][1]}</button>`)
      .join("\n");
  }

  function renderSlot(f, ciPendingMap = {}) {
    const locked = f.locked_assignment || {};
    const num = f.pr_number || f.issue_number;
    const url = ghIssueUrl(f.repo, num, Boolean(f.pr_number));
    const role = String(f.role || "").toLowerCase();
    const makerStepCls = role === "maker" ? "active" : role === "triage" ? "" : "done";
    const checkerStepCls = role === "checker" ? "active" : role === "verify" ? "done" : "";
    const mergeStepCls = role === "verify" ? "active" : "";
    const batchItems = Array.isArray(f.batch_items) && f.batch_items.length > 1 ? f.batch_items : null;
    const roleText = role === "verify" ? "fast-lane tests" : role === "triage" ? "second opinion" : batchItems ? `checker batch (${batchItems.length} PRs)` : f.role;
    const elapsed = formatElapsed(f.started_at);
    const slotKey = `${f.repo}#${f.issue_number || f.pr_number}`;
    const ciWait = ciPendingMap && ciPendingMap[slotKey];
    const hasCiWait = Boolean(ciWait);
    const lanePills = ciWait
      ? renderLaneStatusPills(ciWait.build_status, ciWait.test_status, ciWait.artifact_deliverable, ciWait.tests_gate)
      : "";
    const titleHtml = batchItems
      ? `${escapeHtml(f.repo)} ` +
        batchItems
          .map((bi) => {
            const biUrl = ghIssueUrl(f.repo, bi.pr_number, true);
            return `<a class="gh-link" href="${escapeHtml(biUrl)}" target="_blank" rel="noopener noreferrer">#${escapeHtml(bi.pr_number)}</a>`;
          })
          .join(", ")
      : `<a class="gh-link" href="${escapeHtml(url)}" target="_blank" rel="noopener noreferrer">${escapeHtml(f.repo)}#${escapeHtml(num)}</a>`;
    return `
      <div class="inflight-card">
        <div class="inflight-top">
          <div>
            <div class="inflight-title">
              ${titleHtml}
            </div>
            <div class="small muted">Slot ${escapeHtml(f.slot || 1)} · started ${escapeHtml(formatCentralTime(f.started_at || "", true))}${elapsed ? ` (${elapsed} elapsed)` : ""}</div>
          </div>
          <div class="row-gap">
            ${lanePills}
            ${hasCiWait && !lanePills ? `<span class="pill pill-muted pill-xs">CI waiting in parallel</span>` : ""}
            <span class="pill pill-running"><span class="dot"></span>${escapeHtml(roleText)}${batchItems ? "" : ` · round ${escapeHtml(f.round)}`}</span>
          </div>
        </div>

        <div class="stepper" aria-label="Pipeline stage">
          <div class="step ${makerStepCls}"><span class="step-dot"></span>1. Maker</div>
          <div class="step ${checkerStepCls}"><span class="step-dot"></span>2. Checker</div>
          <div class="step ${mergeStepCls}"><span class="step-dot"></span>3. Merge</div>
        </div>

        <div class="inflight-meta">
          <span>Branch: <code>${escapeHtml(f.branch || "—")}</code></span>
          <span>PID: <code>${escapeHtml(f.pid || "—")}</code></span>
        </div>

        <div class="locked-pair">
          <span class="pill pill-accent pill-xs">Maker: ${escapeHtml(agentLabel(locked.maker))}</span>
          <span class="pill pill-purple pill-xs">Checker: ${escapeHtml(agentLabel(locked.checker))}</span>
        </div>
      </div>`;
  }

  function renderCiWait([key, w], slotByItemKey = {}) {
    const renderRunPill = (r) => {
      const tries = ((w.reruns || {})[r.id] || {}).count || 0;
      const cls = r.outcome === "green" ? "pill-ok" : r.outcome === "pending" ? "pill-muted" : r.outcome === "real" ? "pill-err" : "pill-warn";
      const text = `${r.name}: ${r.outcome === "capacity" ? "no machine available" : r.outcome}${tries ? ` (re-run ${tries}/3)` : ""}`;
      return `<a class="pill ${cls} pill-xs" href="${escapeHtml(r.url)}" target="_blank" rel="noopener noreferrer">${escapeHtml(text)}</a>`;
    };
    const lanes = w.ci_lanes && typeof w.ci_lanes === "object" ? w.ci_lanes : null;
    const buildLane = lanes && lanes.build ? lanes.build : null;
    const testLane = lanes && lanes.test ? lanes.test : null;
    const hasLanes = Boolean(
      (buildLane && (buildLane.runs || []).length) ||
      (testLane && (testLane.runs || []).length) ||
      (w.build_status && w.build_status !== "none") ||
      (w.test_status && w.test_status !== "none")
    );
    const nonBlockingTests = Boolean(w.artifact_deliverable && !w.tests_gate);
    let runsHtml = "";
    if (w.status === "green") {
      runsHtml = `<span class="pill pill-ok pill-xs">CI green, fast-lane tests next</span>`;
    } else if (hasLanes) {
      const bStatus = (buildLane && buildLane.status) || w.build_status || "none";
      const tStatus = (testLane && testLane.status) || w.test_status || "none";
      const bRuns = ((buildLane && buildLane.runs) || []).map(renderRunPill).join(" ");
      const tRuns = ((testLane && testLane.runs) || []).map(renderRunPill).join(" ");
      const parts = [];
      if (bStatus !== "none" || bRuns) {
        parts.push(
          `<div class="row-gap mt-8"><span class="small muted">Build / Artifact:</span>` +
            `<span class="pill ${lanePillClass(bStatus, true, false)} pill-xs">${escapeHtml(laneStatusText(bStatus))}</span>` +
            `${bRuns}</div>`
        );
      }
      if (tStatus !== "none" || tRuns) {
        const suffix = nonBlockingTests && tStatus !== "green" && tStatus !== "pending" ? " (non-blocking)" : "";
        parts.push(
          `<div class="row-gap mt-8"><span class="small muted">Tests:</span>` +
            `<span class="pill ${lanePillClass(tStatus, false, nonBlockingTests)} pill-xs">${escapeHtml(laneStatusText(tStatus))}${suffix}</span>` +
            `${tRuns}</div>`
        );
      }
      runsHtml = parts.join("");
    } else {
      const runs = (w.runs || []).map(renderRunPill).join(" ");
      runsHtml = runs || `<span class="small muted">Looking for its CI runs…</span>`;
    }
    const url = ghIssueUrl(w.repo, w.number, w.kind === "pr");
    const waitingFor = formatElapsed(w.since);
    const checkedAgo = formatElapsed(w.last_checked_at);
    const slot = slotByItemKey[key];
    let checkerPill = "";
    if (slot && String(slot.role || "").toLowerCase() === "checker") {
      checkerPill = `<span class="pill pill-running pill-xs"><span class="dot"></span>checker running (slot ${escapeHtml(slot.slot || 1)})</span>`;
    } else if (w.parallel_checker && w.label === "approved") {
      checkerPill = `<span class="pill pill-ok pill-xs">checker approved · waiting on CI</span>`;
    } else if (w.parallel_checker && w.label === "needs-checker") {
      checkerPill = `<span class="pill pill-purple pill-xs">checker queued</span>`;
    }
    return `
      <div class="parked-item">
        <div>
          <a class="gh-link" href="${escapeHtml(url)}" target="_blank" rel="noopener noreferrer">${escapeHtml(key)}</a>
          <span class="small muted">${waitingFor ? `waiting ${escapeHtml(waitingFor)}` : "waiting"}${checkedAgo ? ` · checked ${escapeHtml(checkedAgo)} ago` : ""}</span>
          ${checkerPill ? `<div class="row-gap mt-8">${checkerPill}</div>` : ""}
          ${hasLanes ? runsHtml : `<div class="row-gap mt-8">${runsHtml}</div>`}
        </div>
      </div>`;
  }

  // The age is always shown; anything past the 15-minute claim limit is drawn as old, not live.
  function renderQuota(q, info) {
    const error = info.error
      ? `<div class="quota-low small">Last refresh failed${info.error_at ? ` (${escapeHtml(formatCentralTime(info.error_at, true))})` : ""}: ${escapeHtml(info.error)}</div>`
      : "";
    if (info.never_checked || !q) {
      return `<div class="quota-never">Never checked</div>${error}`;
    }
    // Weekly always first: providers report their windows in different orders.
    const isWeekly = (w) => String(w.name || "").toLowerCase() === "weekly";
    const windowsHtml = [...(q.windows || [])]
      .sort((a, b) => isWeekly(b) - isWeekly(a))
      .map((w) => {
        const pct = Math.max(0, Math.min(100, Number(w.remaining_pct) || 0));
        const thresh = Math.max(0, Math.min(100, Number(w.threshold_pct) || 0));
        const isLow = !w.ok;
        const isMid = w.ok && pct < thresh + 15;
        const textCls = isLow ? "quota-low" : isMid ? "quota-mid" : "quota-ok";
        const fillCls = isLow ? "fill-low" : isMid ? "fill-mid" : "fill-ok";
        const resetPassed = /^\d{4}-/.test(w.reset_time || "") && new Date(w.reset_time) < new Date();
        const resetStr = !w.reset_time
          ? "Reset time not reported"
          : `${resetPassed ? "Reset passed" : "Resets"} ${formatCentralTime(w.reset_time, true)}`;
        return `
          <div class="quota-window-block">
            <div class="quota-window-head">
              <span class="quota-window-label">${escapeHtml(w.name)}</span>
              <span class="quota-pct ${textCls}">${pct.toFixed(pct % 1 === 0 ? 0 : 1)}%</span>
            </div>
            <div class="progress-track" title="Minimum threshold: ${thresh}%">
              <div class="progress-fill ${fillCls}" style="width:${pct}%"></div>
              <div class="progress-threshold" style="left:${thresh}%"></div>
            </div>
            <div class="quota-foot">
              <span>${escapeHtml(resetStr)}</span>
              <span>min ${thresh}%</span>
            </div>
          </div>`;
      })
      .join("");
    return `
      <div class="quota-windows ${info.stale ? "quota-stale" : ""}">${windowsHtml}</div>
      <div class="quota-age ${info.stale ? "is-stale" : ""}" title="${escapeHtml(formatCentralTime(q.checked_at))}">Checked ${escapeHtml(formatAge(info.age_seconds))}${info.stale ? " · may have changed" : ""}</div>
      ${error}`;
  }

  // Cards are sorted by urgency and the bar is drawn against the most urgent account, so the order
  // shows without reading numbers. Orange = more than the warning rate would be needed.
  function renderUrgency(u, q, rank, topRate, isNext) {
    if (!u) {
      return `<div class="urgency"><div class="urgency-head"><span class="urgency-rank">Urgency unknown</span></div>
        <div class="urgency-note">No current weekly figures or reset time</div></div>`;
    }
    const width = topRate > 0 ? Math.max(3, (u.pct_per_hour / topRate) * 100) : 0;
    const notes = [
      u.warning ? "Quota will probably expire unused" : "",
      q && !q.ok ? "Under a minimum, so it cannot be claimed" : "",
      u.stale ? "Computed from stale data (over 1h old)" : "",
    ].filter(Boolean);
    return `
      <div class="urgency ${isNext ? "is-next" : ""} ${u.warning ? "is-warning" : ""} ${u.stale ? "is-stale" : ""}">
        <div class="urgency-head">
          <span class="urgency-rank">#${rank} urgency</span>
          ${isNext ? `<span class="use-next" title="Highest weekly burn-or-lose pressure (advisory; explicit assignment claims first)">Use next</span>` : ""}
        </div>
        <div class="urgency-track"><div class="urgency-fill" style="width:${width.toFixed(1)}%"></div></div>
        <div class="urgency-text" title="Weekly window, deadline ${escapeHtml(formatCentralTime(u.deadline))}">${escapeHtml(u.text)}</div>
        ${notes.map((n) => `<div class="urgency-note">${escapeHtml(n)}</div>`).join("")}
      </div>`;
  }

  function renderQuotaRefresh(refresh) {
    const busy = refresh.waiting_for_runner || Boolean(refresh.started_at && !refresh.completed_at && !(refresh.pending || []).length);
    const btn = $("refreshQuotasBtn");
    btn.disabled = busy;
    btn.querySelector(".icon").classList.toggle("spin", busy);
    const every = refresh.interval_minutes ? `Refreshes every ${refresh.interval_minutes} min` : "Scheduled refresh is off";
    const pending = (refresh.pending || []).map(agentLabel).join(", ");
    $("quotaRefreshNote").textContent = refresh.waiting_for_runner
      ? "Refresh requested; waiting for the runner to start it"
      : busy
      ? "Refreshing all accounts…"
      : pending
      ? `Still to refresh: ${pending} (waits for running agy sessions to end and Antigravity to close)`
      : every;
    if (busy && !quotaPollTimer) {
      quotaPollTimer = setTimeout(() => {
        quotaPollTimer = null;
        refreshDashboard();
      }, 3000);
    }
  }

  function updateSameModelWarning() {
    const m = $("makerSelect").value;
    const c = $("checkerSelect").value;
    const sameFamily = Boolean(m && c && m !== c && agentFamily(m) === agentFamily(c));
    $("sameModelWarning").classList.toggle("hidden", !sameFamily);
    $("saveAssignmentBtn").disabled = m === c;
  }

  function renderLogs() {
    if (!currentState) return;
    const allLogs = (currentState.log_tail || []).slice().reverse();
    const search = ($("logSearchInput")?.value || "").trim().toLowerCase();

    const filtered = allLogs.filter((l) => {
      const { group } = classifyLogEvent(l.event);
      if (activeLogFilter !== "all" && group !== activeLogFilter) return false;
      if (search) {
        const hay = `${l.event || ""} ${l.message || ""} ${formatCentralTime(l.ts || "")}`.toLowerCase();
        if (!hay.includes(search)) return false;
      }
      return true;
    });

    if ($("logCount")) {
      $("logCount").textContent = `${filtered.length}${filtered.length !== allLogs.length ? ` / ${allLogs.length}` : ""}`;
    }

    if (filtered.length === 0) {
      $("logBox").innerHTML = `<div class="muted" style="padding:12px 6px;">${allLogs.length ? "No log entries match this filter." : "No log entries yet."}</div>`;
      return;
    }

    $("logBox").innerHTML = filtered
      .map((l) => {
        const { cls } = classifyLogEvent(l.event);
        return `
          <div class="log-line">
            <span class="log-ts">${escapeHtml(formatCentralTime(l.ts || ""))}</span>
            <span class="log-ev ${cls}">${escapeHtml(l.event || "event")}</span>
            <span class="log-msg">${escapeHtml(l.message || "")}</span>
          </div>`;
      })
      .join("");
  }

  function renderState(st) {
    if (maybeReloadForAssets(st)) return;
    currentState = st;
    const scrollX = window.scrollX || 0;
    const scrollY = window.scrollY || 0;
    const logTop = $("logBox") ? $("logBox").scrollTop : 0;
    const skipQuotaGrid = activeInside("quotaGrid");
    const skipSelects = selectsAreBusy();

    // Topbar pills
    const runner = st.runner || {};
    const runnerStatus = runner.status || "unknown";
    const runnerPill = $("runnerPill");
    runnerPill.innerHTML = `<span class="dot"></span>Runner: ${escapeHtml(runnerStatus)}`;
    runnerPill.className =
      "pill " +
      (runnerStatus === "running"
        ? "pill-running"
        : runnerStatus === "idle"
        ? "pill-ok"
        : runnerStatus === "paused_gui"
        ? "pill-warn"
        : "pill-err");

    const gui = st.antigravity_gui || {};
    const guiPill = $("guiPill");
    guiPill.innerHTML = `<span class="dot"></span>${gui.running ? `GUI: active (${gui.process_count})` : "GUI: closed"}`;
    guiPill.className = "pill " + (gui.running ? "pill-warn" : "pill-ok");

    const activePill = $("activeAgyPill");
    activePill.textContent = `agy: ${st.active_agy_account || "none"}`;
    activePill.className = "pill pill-muted";

    // KPI Summary Strip
    const watched = st.config.watched_repos || [];
    const qItems = st.queue || [];
    const needsNickItems = st.needs_nick || [];
    const parkedEntries = Object.entries(st.parked || {});
    const slots = Object.entries(st.slots || {}).sort((x, y) => x[0] - y[0]).map(([, f]) => f);
    const ciEntries = Object.entries(st.ci_pending || {});
    const maxSlots = st.config.max_slots;

    $("kpiRunnerValue").textContent = runnerStatus.charAt(0).toUpperCase() + runnerStatus.slice(1).replace(/_/g, " ");
    $("kpiRunnerMeta").textContent = runner.last_poll_at
      ? `Last poll: ${formatCentralTime(runner.last_poll_at, true)}`
      : "No poll recorded yet";

    $("kpiActiveValue").textContent = slots.length ? `${slots.length} of ${maxSlots} slots` : "Idle";
    $("kpiActiveMeta").textContent =
      (slots.length
        ? slots.map((f) => `${f.repo.split("/").pop()}#${f.pr_number || f.issue_number} ${f.role}`).join(", ")
        : "No session running") + (ciEntries.length ? ` · ${ciEntries.length} waiting on CI` : "");

    $("kpiQueueValue").textContent = `${qItems.length} queued`;
    $("kpiQueueMeta").textContent =
      (needsNickItems.length ? `${needsNickItems.length} needs-nick · ` : "") +
      (parkedEntries.length ? `${parkedEntries.length} parked` : "0 parked items");

    // Needs Nick (Pinned Top Section)
    const nnCount = $("needsNickCount");
    if (nnCount) {
      nnCount.textContent = `${needsNickItems.length} ${needsNickItems.length === 1 ? "item" : "items"}`;
      nnCount.className = "pill pill-xs " + (needsNickItems.length ? "pill-err" : "pill-ok");
    }
    const nnBox = $("needsNickBox");
    if (nnBox) {
      if (needsNickItems.length === 0) {
        nnBox.className = "empty-state";
        nnBox.textContent = "No items blocked on Nick — all clear.";
      } else {
        nnBox.className = "watched-list";
        nnBox.innerHTML = needsNickItems
          .map((n) => {
            const url = n.url || ghIssueUrl(n.repo, n.number, n.kind === "pr");
            const age = formatElapsed(n.parked_at);
            const parkedCt = formatCentralTime(n.parked_at || "", true);
            const rounds = Number(n.rounds_used) || 0;
            const cat = n.reason_category || "needs decision";
            return `
              <div class="parked-item">
                <div>
                  <div class="row-gap">
                    <a class="gh-link" href="${escapeHtml(url)}" target="_blank" rel="noopener noreferrer"><strong>${escapeHtml(n.repo)}#${escapeHtml(n.number)}</strong></a>
                    <span class="pill pill-err pill-xs">${escapeHtml(cat)}</span>
                    ${rounds ? `<span class="pill pill-muted pill-xs">${rounds} ${rounds === 1 ? "round" : "rounds"}</span>` : ""}
                    <span class="small muted">${parkedCt ? `parked ${escapeHtml(parkedCt)}` : "parked"}${age ? ` (${escapeHtml(age)} ago)` : ""}</span>
                  </div>
                  ${n.title ? `<div class="mt-8">${escapeHtml(n.title)}</div>` : ""}
                  ${n.second_opinion ? `<div class="small mt-8">Another agent is checking whether it can answer this. You can also decide now.</div>` : ""}
                  ${n.question ? `<div class="mt-8"><strong>${escapeHtml(n.question)}</strong></div>` : n.reason ? `<div class="small muted mt-8">${escapeHtml(n.reason)}</div>` : ""}
                  ${(n.options || []).length ? `<div class="row-gap mt-8">${n.options.map((o, i) => `<button class="btn btn-sm nn-option ${i ? "btn-secondary" : "btn-primary"}" data-nn-action="needs-maker" data-nn-reason="${escapeHtml(`Decision: ${n.question} ${o}`)}" ${itemData(n)}>${escapeHtml(o)}</button>`).join("")}</div>` : ""}
                  ${n.verdict_summary ? `<div class="small muted mt-8"><code>${escapeHtml(n.verdict_summary)}</code></div>` : ""}
                </div>
                <div class="row-gap">
                  ${itemButtons(n, ["needs-maker", "needs-checker", "park", "close"])}
                </div>
              </div>`;
          })
          .join("");
      }
    }

    // Items that are lost or not moving (found by the runner's regular check)
    const attention = st.attention || [];
    const actionsFor = { issue_closed: ["park", "close"], set_aside: ["needs-maker", "needs-checker", "close"], after_merge: [], confirm: [] };
    $("attentionWrap")?.classList.toggle("hidden", attention.length === 0);
    if ($("attentionBox")) {
      $("attentionBox").innerHTML = attention
        .map((a) => `
              <div class="parked-item">
                <div>
                  <div class="row-gap">
                    <a class="gh-link" href="${escapeHtml(a.url || ghIssueUrl(a.repo, a.number, a.kind === "pr"))}" target="_blank" rel="noopener noreferrer"><strong>${escapeHtml(a.repo)}#${escapeHtml(a.number)}</strong></a>
                    <span class="pill ${a.problem === "set_aside" ? "pill-muted" : a.problem === "after_merge" ? "pill-err" : "pill-warn"} pill-xs">${escapeHtml(ATTENTION_LABELS[a.problem] || a.problem)}</span>
                  </div>
                  ${a.title ? `<div class="mt-8">${escapeHtml(a.title)}</div>` : ""}
                  <div class="small muted mt-8">${escapeHtml(a.text)}</div>
                </div>
                <div class="row-gap">${itemButtons(a, actionsFor[a.problem] || ["needs-maker", "needs-checker", "park", "close"])}</div>
              </div>`)
        .join("");
    }

    $("kpiReposValue").textContent = `${watched.length} ${watched.length === 1 ? "repo" : "repos"}`;
    if ($("watchedSummary")) $("watchedSummary").textContent = $("kpiReposValue").textContent;
    $("kpiReposMeta").textContent = `Mode: ${st.config.mode === "round_robin" ? "Round robin" : "Persistent"}`;

    // Selectors (keep unsaved edits intact across the 15s auto-refresh)
    const agents = st.valid_agents || [];
    const optionsHtml = agents
      .map((id) => `<option value="${escapeHtml(id)}">${escapeHtml(agentLabel(id))}</option>`)
      .join("");
    if (!skipSelects && optionsHtml !== lastAgentOptionsHtml) {
      const prevMaker = $("makerSelect").value;
      const prevChecker = $("checkerSelect").value;
      $("makerSelect").innerHTML = optionsHtml;
      $("checkerSelect").innerHTML = optionsHtml;
      lastAgentOptionsHtml = optionsHtml;
      if (assignmentDirty) {
        $("makerSelect").value = prevMaker;
        $("checkerSelect").value = prevChecker;
      }
    }
    if (!assignmentDirty && !skipSelects) {
      $("makerSelect").value = st.config.maker;
      $("checkerSelect").value = st.config.checker;
      $("modeSelect").value = st.config.mode;
    }
    updateSameModelWarning();

    // Next / Last assignment
    const next = st.next_assignment || {};
    $("nextAssignmentText").textContent = `Maker: ${agentLabel(next.maker)}  →  Checker: ${agentLabel(next.checker)}`;
    if (st.last_assigned) {
      $("lastAssignedText").textContent = `${st.last_assigned.item || ""} — Maker: ${agentLabel(st.last_assigned.maker)}, Checker: ${agentLabel(st.last_assigned.checker)}`;
    } else {
      $("lastAssignedText").textContent = "None yet";
    }

    // Quotas & Account clocks
    const activeAgyId = st.active_agy_account ? `agy:${st.active_agy_account}` : null;
    const urgency = st.quota_urgency || {};
    const byUrgency = st.urgency_order || agents;
    const poolSet = new Set(st.config.agent_pool || []);
    const topRate = Math.max(0, ...byUrgency.map((id) => (urgency[id] ? urgency[id].pct_per_hour : 0)));
    if (!skipQuotaGrid) {
      $("quotaGrid").innerHTML = byUrgency
        .map((id, i) => {
          const meta = st.accounts[id] || {};
          const q = st.quotas ? st.quotas[id] : null;
          const isStandalone = meta.provider !== "agy";
          const isActive = isStandalone || id === activeAgyId;
          const inPool = poolSet.has(id);
          const body = renderQuota(q, (st.quota_status || {})[id] || { never_checked: !q });
          return `
          <div class="quota-card ${isActive ? "active-card" : ""}" data-agent="${escapeHtml(id)}">
            <div class="quota-title">
              <span class="quota-name" title="${escapeHtml(meta.label || id)}">${escapeHtml(meta.label || id)}</span>
              ${
                isActive
                  ? `<span class="pill pill-ok pill-xs"><span class="dot"></span>${isStandalone ? "Signed in" : "Active login"}</span>`
                  : `<span class="pill pill-muted pill-xs">Inactive login</span>`
              }
            </div>
            ${renderUrgency(urgency[id], q, i + 1, topRate, id === st.use_next)}
            <div class="clock-note ${meta.severity === "warn" ? "warn" : ""}">${escapeHtml(meta.clock_note || "")}</div>
            ${body}
            <label class="pool-toggle">
              <input type="checkbox" data-pool-agent="${escapeHtml(id)}" ${inPool ? "checked" : ""} />
              <span>In rotation pool</span>
            </label>
          </div>`;
        })
        .join("");
    }
    renderQuotaRefresh(st.quota_refresh || {});

    // Running slots & Waiting on CI (both remain independently visible when overlapping)
    const ciPendingMap = st.ci_pending || {};
    const slotByItemKey = {};
    for (const f of slots) {
      if (Array.isArray(f.item_keys) && f.item_keys.length) {
        for (const k of f.item_keys) slotByItemKey[k] = f;
      } else {
        slotByItemKey[`${f.repo}#${f.issue_number || f.pr_number}`] = f;
      }
    }
    $("slotCount").textContent = `${slots.length} of ${maxSlots} slots in use`;
    if (slots.length === 0) {
      $("inFlightBox").className = "empty-state";
      $("inFlightBox").textContent = "No session running — runner is standing by.";
    } else {
      $("inFlightBox").className = "slot-list";
      $("inFlightBox").innerHTML = slots.map((f) => renderSlot(f, ciPendingMap)).join("");
    }

    // Waiting on CI
    $("ciBox").innerHTML = ciEntries.length ? ciEntries.map((entry) => renderCiWait(entry, slotByItemKey)).join("") : "No items are waiting on CI.";
    $("ciBox").className = ciEntries.length ? "watched-list" : "empty-state";

    // Parked items
    if (parkedEntries.length === 0) {
      $("parkedBox").className = "empty-state";
      $("parkedBox").textContent = "No parked items — all clear.";
    } else {
      $("parkedBox").className = "watched-list";
      $("parkedBox").innerHTML = parkedEntries
        .map(([key, p]) => {
          let actionBtn = "";
          if (p.kind === "quota" || p.kind === "gui") {
            actionBtn = `<button class="btn btn-secondary btn-sm" data-reassign="${escapeHtml(key)}">Reassign to Current</button>`;
          } else if (p.kind === "preexisting") {
            const num = p.issue_number || p.pr_number;
            actionBtn = `<button class="btn btn-primary btn-sm" data-confirm-repo="${escapeHtml(p.repo)}" data-confirm-num="${escapeHtml(num)}">Confirm &amp; Start</button>`;
          } else if (p.kind === "ci_blocked") {
            const num = p.pr_number || p.number || p.issue_number;
            const kind = p.pr_number ? "pr" : "issue";
            actionBtn = `<button class="btn btn-primary btn-sm" data-authorize-repo="${escapeHtml(p.repo)}" data-authorize-num="${escapeHtml(num)}" data-authorize-kind="${escapeHtml(kind)}">Authorize +2 Rounds</button>`;
          }
          const kindLabel = p.kind === "ci_blocked" ? "ci-blocked" : p.kind || "parked";
          const kindCls = p.kind === "ci_blocked" ? "pill-accent" : "pill-warn";
          return `
            <div class="parked-item">
              <div>
                <div class="row-gap">
                  <strong>${escapeHtml(key)}</strong>
                  <span class="pill ${kindCls} pill-xs">${escapeHtml(kindLabel)}</span>
                </div>
                <div class="small muted mt-8">${escapeHtml(p.reason || "")}</div>
                ${p.reset_time ? `<div class="small muted">Resets: ${escapeHtml(formatCentralTime(p.reset_time, true))}</div>` : ""}
              </div>
              <div>${actionBtn}</div>
            </div>`;
        })
        .join("");
    }

    // Watched repos
    if (watched.length === 0) {
      $("watchedReposList").innerHTML = `<div class="empty-state">No watched repositories yet. Select one above to start monitoring.</div>`;
    } else {
      $("watchedReposList").innerHTML = watched
        .map((w) => {
          const setupPill = isSettingUp(w) ? `<span class="pill pill-muted pill-xs">Setting up…</span>` : "";
          const createdLabels =
            w.created_labels && w.created_labels.length
              ? `<div class="small muted">Created labels: ${escapeHtml(w.created_labels.join(", "))}</div>`
              : "";
          const setupErrors = [
            w.label_error && `Label setup failed (runner retries on its next poll): ${w.label_error}`,
            w.clone_error && `Clone failed (runner retries when work arrives): ${w.clone_error}`,
          ]
            .filter(Boolean)
            .map((msg) => `<div class="small" style="color:#fca5a5;margin-top:4px;">${escapeHtml(msg)}</div>`)
            .join("");
          return `
            <div class="watched-item">
              <div>
                <div class="row-gap">
                  <a class="gh-link" href="https://github.com/${escapeHtml(w.repo)}" target="_blank" rel="noopener noreferrer">${escapeHtml(w.repo)}</a>
                  ${w.test_command ? `<span class="pill pill-muted pill-xs mono">${escapeHtml(w.test_command)}</span>` : ""}
                  ${setupPill}
                </div>
                <div class="small muted">Added ${escapeHtml(formatCentralTime(w.added_at || "", true) || "—")}</div>
                ${createdLabels}
                ${setupErrors}
              </div>
              <button class="btn btn-danger btn-sm" data-remove-repo="${escapeHtml(w.repo)}">Remove</button>
            </div>`;
        })
        .join("");
    }
    // Check back sooner than the 15s refresh while a new repo is still being set up
    if (watched.some(isSettingUp) && !setupPollTimer) {
      setupPollTimer = setTimeout(() => {
        setupPollTimer = null;
        refreshDashboard();
      }, 2000);
    }

    // Queue
    if (qItems.length === 0) {
      $("queueBox").className = "empty-state";
      $("queueBox").textContent = "Queue is empty — no labeled issues or PRs waiting.";
    } else {
      $("queueBox").className = "watched-list";
      $("queueBox").innerHTML = qItems
        .map((q, idx) => {
          const isPr = q.kind === "pr";
          const url = ghIssueUrl(q.repo, q.number, isPr);
          const labelCls =
            q.action_label === "needs-maker"
              ? "pill-accent"
              : q.action_label === "needs-checker"
              ? "pill-purple"
              : "pill-ok";
          return `
            <div class="queue-item">
              <div class="queue-left">
                <span class="queue-pos">${idx + 1}</span>
                <div>
                  <div>
                    <a class="gh-link" href="${escapeHtml(url)}" target="_blank" rel="noopener noreferrer">${escapeHtml(q.repo)}#${escapeHtml(q.number)}</a>
                    <span class="muted"> · </span>
                    <span>${escapeHtml(q.title)}</span>
                  </div>
                  <div class="small muted">${escapeHtml(q.kind)} · labeled ${escapeHtml(formatCentralTime(q.labeled_at || "", true))}</div>
                  ${q.waiting_reason ? `<div class="small muted">${escapeHtml(q.waiting_reason)}</div>` : ""}
                </div>
              </div>
              <div class="row-gap">
                ${renderLaneStatusPills(q.build_status, q.test_status, q.artifact_deliverable, false)}
                ${q.fast_lane ? `<span class="pill pill-warn pill-xs">fast-lane</span>` : ""}
                <span class="pill ${labelCls} pill-xs">${escapeHtml(q.action_label)}</span>
              </div>
            </div>`;
        })
        .join("");
    }

    // Audit Log
    renderLogs();

    // Recently completed
    const completed = st.completed || [];
    if ($("completedBox")) {
      $("completedBox").className = completed.length ? "watched-list" : "empty-state";
      $("completedBox").innerHTML = completed.length
        ? completed
            .map((c) => {
              const [checkText, checkCls] = COMPLETED_CHECKS[c.checks] || [];
              const agents = [c.maker && `maker ${agentLabel(c.maker)}`, c.checker && `checker ${agentLabel(c.checker)}`];
              const meta = [`merged ${formatCentralTime(c.merged_at || "", true)}`, ...agents].filter(Boolean).join(" · ");
              return `
            <div class="queue-item">
              <div>
                <div>
                  <a class="gh-link" href="${escapeHtml(c.url)}" target="_blank" rel="noopener noreferrer">${escapeHtml(c.repo)}#${escapeHtml(c.number)}</a>
                  <span class="muted"> · </span>
                  <span>${escapeHtml(c.title)}</span>
                </div>
                <div class="small muted">${escapeHtml(meta)}</div>
              </div>
              ${checkText ? `<span class="pill ${checkCls} pill-xs">${escapeHtml(checkText)}</span>` : ""}
            </div>`;
            })
            .join("")
        : "Nothing merged yet.";
    }

    if (typeof window.scrollTo === "function") window.scrollTo(scrollX, scrollY);
    if ($("logBox")) $("logBox").scrollTop = logTop;
  }

  function renderRepoDropdown() {
    const q = $("repoSearchInput").value.trim().toLowerCase();
    const filtered = allRepos.filter(
      (r) => !q || r.full_name.toLowerCase().includes(q) || (r.description || "").toLowerCase().includes(q)
    );
    if (filtered.length === 0) {
      $("repoDropdown").innerHTML = `<option value="">No matching repositories</option>`;
      return;
    }
    $("repoDropdown").innerHTML =
      `<option value="">Select a repository (${filtered.length})…</option>` +
      filtered
        .map((r) => {
          const tags = [];
          if (r.private) tags.push("private");
          if (r.watched) tags.push("watched");
          if (r.archived) tags.push("archived");
          const suffix = tags.length ? ` [${tags.join(", ")}]` : "";
          const disabled = r.archived || r.watched ? "disabled" : "";
          return `<option value="${escapeHtml(r.full_name)}" ${disabled}>${escapeHtml(r.full_name + suffix)}</option>`;
        })
        .join("");
  }

  async function refreshDashboard() {
    if (refreshInFlight) {
      refreshAgain = true;
      return;
    }
    refreshInFlight = true;
    try {
      do {
        refreshAgain = false;
        try {
          const st = await apiFetch("/api/state");
          lastSuccessAt = new Date();
          lastSuccessLabel = formatClockCt(lastSuccessAt);
          pollFailed = false;
          hideStaleBanner();
          renderUpdatedIndicator();
          renderState(st);
        } catch (_) {
          pollFailed = true;
          renderUpdatedIndicator();
          showStaleBanner();
        }
      } while (refreshAgain);
    } finally {
      refreshInFlight = false;
    }
  }

  async function loadRepos(force = false) {
    $("repoDropdown").innerHTML = `<option value="">Loading repositories…</option>`;
    const data = await apiFetch(`/api/repos${force ? "?refresh=1" : ""}`);
    allRepos = data.repos || [];
    renderRepoDropdown();
  }

  // Update the dropdown locally instead of re-fetching the repo list
  function markWatched(repo, watched) {
    const hit = allRepos.find((r) => r.full_name.toLowerCase() === repo.toLowerCase());
    if (hit) hit.watched = watched;
    renderRepoDropdown();
  }

  // Event listeners
  $("bannerClose")?.addEventListener("click", clearBanner);
  $("makerSelect").addEventListener("change", () => {
    assignmentDirty = true;
    updateSameModelWarning();
  });
  $("checkerSelect").addEventListener("change", () => {
    assignmentDirty = true;
    updateSameModelWarning();
  });
  $("modeSelect").addEventListener("change", () => {
    assignmentDirty = true;
  });
  $("repoSearchInput").addEventListener("input", renderRepoDropdown);

  $("swapAgentsBtn")?.addEventListener("click", () => {
    const m = $("makerSelect").value;
    const c = $("checkerSelect").value;
    $("makerSelect").value = c;
    $("checkerSelect").value = m;
    assignmentDirty = true;
    updateSameModelWarning();
  });

  $("logFilterBar")?.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-log-filter]");
    if (!btn) return;
    activeLogFilter = btn.getAttribute("data-log-filter");
    $("logFilterBar").querySelectorAll(".seg-btn").forEach((b) => b.classList.toggle("active", b === btn));
    renderLogs();
  });

  $("logSearchInput")?.addEventListener("input", renderLogs);

  $("saveAssignmentBtn").addEventListener("click", async () => {
    clearBanner();
    try {
      const st = await apiFetch("/api/config", {
        method: "POST",
        body: JSON.stringify({
          maker: $("makerSelect").value,
          checker: $("checkerSelect").value,
          mode: $("modeSelect").value,
        }),
      });
      assignmentDirty = false;
      renderState(st);
      showBanner("Assignment saved to config.json (applies to next PR).", "ok");
      if (pendingAssetReload || assetsMismatch(st)) requestAssetReload(st);
    } catch (err) {
      showBanner(err.message, "err");
    }
  });

  $("quotaGrid").addEventListener("change", async (e) => {
    const input = e.target.closest("[data-pool-agent]");
    if (!input || !currentState) return;
    const id = input.getAttribute("data-pool-agent");
    const nextPool = (currentState.valid_agents || []).filter((a) => {
      if (a === id) return input.checked;
      return (currentState.config.agent_pool || []).includes(a);
    });
    clearBanner();
    input.disabled = true;
    try {
      const st = await apiFetch("/api/config", {
        method: "POST",
        body: JSON.stringify({ agent_pool: nextPool }),
      });
      renderState(st);
      showBanner(`${agentLabel(id)} ${input.checked ? "added to" : "removed from"} rotation pool.`, "ok");
    } catch (err) {
      input.checked = !input.checked;
      showBanner(err.message, "err");
    } finally {
      input.disabled = false;
    }
  });

  $("refreshQuotasBtn").addEventListener("click", async () => {
    clearBanner();
    $("refreshQuotasBtn").disabled = true;
    try {
      renderState(await apiFetch("/api/quotas/refresh-all", { method: "POST", body: "{}" }));
    } catch (err) {
      $("refreshQuotasBtn").disabled = false;
      showBanner(err.message, "err");
    }
  });

  $("refreshReposBtn").addEventListener("click", async () => {
    const btn = $("refreshReposBtn");
    const icon = btn.querySelector(".icon");
    btn.disabled = true;
    if (icon) icon.classList.add("spin");
    try {
      await loadRepos(true);
      showBanner("Synced GitHub repository list.", "ok");
    } catch (err) {
      showBanner(err.message, "err");
    } finally {
      btn.disabled = false;
      if (icon) icon.classList.remove("spin");
    }
  });

  $("addRepoBtn").addEventListener("click", async () => {
    clearBanner();
    const repo = $("repoDropdown").value;
    if (!repo) return showBanner("Select a repository first.", "warn");
    const btn = $("addRepoBtn");
    btn.disabled = true;
    btn.textContent = "Adding…";
    try {
      const res = await apiFetch("/api/watched-repos", {
        method: "POST",
        body: JSON.stringify({
          repo,
          test_command: $("repoTestCmdInput").value.trim(),
        }),
      });
      renderState(res.state);
      $("repoTestCmdInput").value = "";
      markWatched(res.repo, true);
      showBanner(`Added ${res.repo} to watch list. Labels and clone are being set up in the background.`, "ok");
    } catch (err) {
      showBanner(err.message, "err");
    } finally {
      btn.disabled = false;
      btn.textContent = "Add Repo";
    }
  });

  $("watchedReposList").addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-remove-repo]");
    if (!btn) return;
    const repo = btn.getAttribute("data-remove-repo");
    try {
      const st = await apiFetch(`/api/watched-repos/${encodeURIComponent(repo)}`, { method: "DELETE" });
      renderState(st);
      markWatched(repo, false);
      showBanner(`Removed ${repo} from watch list (in-flight PRs still finish; nothing deleted in GitHub).`, "ok");
    } catch (err) {
      showBanner(err.message, "err");
    }
  });

  $("needs-nick")?.addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-nn-action]");
    if (!btn) return;
    const action = btn.getAttribute("data-nn-action");
    const repo = btn.getAttribute("data-nn-repo");
    const number = Number(btn.getAttribute("data-nn-num"));
    const kind = btn.getAttribute("data-nn-kind") || "pr";
    const reason = btn.getAttribute("data-nn-reason") || "";
    btn.disabled = true;
    clearBanner();
    try {
      const st = await apiFetch("/api/needs-nick/action", {
        method: "POST",
        body: JSON.stringify({ repo, number, kind, action, reason, extra_rounds: action === "needs-maker" || action === "needs-checker" ? 2 : 0 }),
      });
      renderState(st);
      const msg =
        action === "needs-maker"
          ? `Flipped ${repo}#${number} to needs-maker (+2 extra rounds authorized).${reason ? " Your answer is on GitHub for the agents." : ""}`
          : action === "needs-checker"
          ? `Flipped ${repo}#${number} to needs-checker.`
          : action === "park"
          ? `Parked ${repo}#${number} (set aside; it stays on the "Needs a look" list).`
          : `Closed ${repo}#${number}.`;
      showBanner(msg, "ok");
    } catch (err) {
      btn.disabled = false;
      showBanner(err.message, "err");
    }
  });

  $("parkedBox").addEventListener("click", async (e) => {
    const reassignBtn = e.target.closest("[data-reassign]");
    if (reassignBtn) {
      const key = reassignBtn.getAttribute("data-reassign");
      try {
        const st = await apiFetch("/api/parked/reassign", {
          method: "POST",
          body: JSON.stringify({ key }),
        });
        renderState(st);
        showBanner(`Queued reassignment for ${key} using current Maker/Checker selection.`, "ok");
      } catch (err) {
        showBanner(err.message, "err");
      }
      return;
    }
    const confirmBtn = e.target.closest("[data-confirm-repo]");
    if (confirmBtn) {
      const repo = confirmBtn.getAttribute("data-confirm-repo");
      const number = Number(confirmBtn.getAttribute("data-confirm-num"));
      try {
        const st = await apiFetch("/api/parked/confirm", {
          method: "POST",
          body: JSON.stringify({ repo, number }),
        });
        renderState(st);
        showBanner(`Confirmed pre-existing item ${repo}#${number}; runner will pick it up on next poll.`, "ok");
      } catch (err) {
        showBanner(err.message, "err");
      }
      return;
    }
    const authBtn = e.target.closest("[data-authorize-repo]");
    if (authBtn) {
      const repo = authBtn.getAttribute("data-authorize-repo");
      const number = Number(authBtn.getAttribute("data-authorize-num"));
      const kind = authBtn.getAttribute("data-authorize-kind") || "pr";
      try {
        const st = await apiFetch("/api/parked/authorize-rounds", {
          method: "POST",
          body: JSON.stringify({ repo, number, kind, extra_rounds: 2, target_label: kind === "pr" ? "needs-checker" : "needs-maker" }),
        });
        renderState(st);
        showBanner(`Authorized +2 extra rounds for ${repo}#${number} (CI capacity blocker).`, "ok");
      } catch (err) {
        showBanner(err.message, "err");
      }
    }
  });

  $("refreshAllBtn").addEventListener("click", async () => {
    clearBanner();
    const btn = $("refreshAllBtn");
    const icon = btn.querySelector(".icon");
    if (icon) icon.classList.add("spin");
    try {
      await refreshDashboard();
      if (pollFailed) showBanner("Could not refresh dashboard state.", "err");
    } finally {
      if (icon) icon.classList.remove("spin");
    }
  });

  // Read-only state poll: GET /api/state only. Never refreshes quotas or switches accounts.
  refreshDashboard();
  loadRepos(false).catch(() => {});
  setInterval(() => {
    if (document.hidden) return;
    refreshDashboard();
  }, POLL_INTERVAL_MS);
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) refreshDashboard();
  });
  window.addEventListener("focus", () => {
    refreshDashboard();
  });
  window.addEventListener("pageshow", (ev) => {
    if (ev.persisted) refreshDashboard();
  });
})();
