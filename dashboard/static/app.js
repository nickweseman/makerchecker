(() => {
  let currentState = null;
  let allRepos = [];
  let setupPollTimer = null;
  const isSettingUp = (w) => w.labels_status === "running" || w.clone_status === "cloning";
  let activeLogFilter = "all";
  let bannerTimer = null;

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
    const ms = Date.now() - new Date(iso).getTime();
    if (Number.isNaN(ms) || ms < 0) return "";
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

  function updateSameModelWarning() {
    const m = $("makerSelect").value;
    const c = $("checkerSelect").value;
    const bothAgy = m.startsWith("agy:") && c.startsWith("agy:");
    $("sameModelWarning").classList.toggle("hidden", !bothAgy);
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
    currentState = st;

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
    const parkedEntries = Object.entries(st.parked || {});

    $("kpiRunnerValue").textContent = runnerStatus.charAt(0).toUpperCase() + runnerStatus.slice(1).replace(/_/g, " ");
    $("kpiRunnerMeta").textContent = runner.last_poll_at
      ? `Last poll: ${formatCentralTime(runner.last_poll_at, true)}`
      : "No poll recorded yet";

    if (st.in_flight) {
      const f = st.in_flight;
      const num = f.pr_number || f.issue_number;
      $("kpiActiveValue").textContent = `${f.repo.split("/").pop()}#${num}`;
      $("kpiActiveMeta").textContent = `${f.role} · round ${f.round}${f.started_at ? ` · ${formatElapsed(f.started_at)}` : ""}`;
    } else {
      $("kpiActiveValue").textContent = "Idle";
      $("kpiActiveMeta").textContent = "No PR currently in flight";
    }

    $("kpiQueueValue").textContent = `${qItems.length} queued`;
    $("kpiQueueMeta").textContent = parkedEntries.length
      ? `${parkedEntries.length} parked — attention available`
      : "0 parked items";

    $("kpiReposValue").textContent = `${watched.length} ${watched.length === 1 ? "repo" : "repos"}`;
    $("kpiReposMeta").textContent = `Mode: ${st.config.mode === "round_robin" ? "Round robin" : "Persistent"}`;

    // Selectors
    const agents = st.valid_agents || [];
    const optionsHtml = agents
      .map((id) => `<option value="${escapeHtml(id)}">${escapeHtml(agentLabel(id))}</option>`)
      .join("");
    $("makerSelect").innerHTML = optionsHtml;
    $("checkerSelect").innerHTML = optionsHtml;
    $("makerSelect").value = st.config.maker;
    $("checkerSelect").value = st.config.checker;
    $("modeSelect").value = st.config.mode;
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
    $("quotaGrid").innerHTML = agents
      .map((id) => {
        const meta = st.accounts[id] || {};
        const q = st.quotas ? st.quotas[id] : null;
        const isActive = id === "claude" || id === activeAgyId;
        let body = `<div class="muted small">${
          isActive
            ? "Not checked yet — click Refresh Active Quotas."
            : "Inactive account — no cached snapshot yet."
        }</div>`;
        if (q) {
          if (q.error) {
            body = `<div class="quota-low small">${escapeHtml(q.error)}</div>`;
          } else if (q.windows && q.windows.length) {
            const windowsHtml = q.windows
              .map((w) => {
                const pct = Math.max(0, Math.min(100, Number(w.remaining_pct) || 0));
                const thresh = Math.max(0, Math.min(100, Number(w.threshold_pct) || 0));
                const isLow = !w.ok;
                const isMid = w.ok && pct < thresh + 15;
                const textCls = isLow ? "quota-low" : isMid ? "quota-mid" : "quota-ok";
                const fillCls = isLow ? "fill-low" : isMid ? "fill-mid" : "fill-ok";
                const resetStr = w.reset_time ? `Resets ${formatCentralTime(w.reset_time, true)}` : `Min ${thresh}%`;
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
            body = `
              <div class="quota-windows">${windowsHtml}</div>
              <div class="quota-foot" style="padding-top:4px;border-top:1px solid var(--border);">
                <span>Checked ${escapeHtml(formatCentralTime(q.checked_at || "", true))}</span>
              </div>`;
          }
        }
        return `
          <div class="quota-card ${isActive ? "active-card" : ""}">
            <div class="quota-title">
              <span class="quota-name" title="${escapeHtml(meta.label || id)}">${escapeHtml(meta.label || id)}</span>
              ${
                isActive
                  ? `<span class="pill pill-ok pill-xs"><span class="dot"></span>Active</span>`
                  : `<span class="pill pill-muted pill-xs">Cached</span>`
              }
            </div>
            <div class="clock-note ${meta.severity === "warn" ? "warn" : ""}">${escapeHtml(meta.clock_note || "")}</div>
            ${body}
          </div>`;
      })
      .join("");

    // In-flight PR
    if (st.in_flight) {
      const f = st.in_flight;
      const locked = f.locked_assignment || {};
      const num = f.pr_number || f.issue_number;
      const isPr = Boolean(f.pr_number);
      const url = ghIssueUrl(f.repo, num, isPr);
      const role = String(f.role || "").toLowerCase();
      const makerStepCls = role === "maker" ? "active" : "done";
      const checkerStepCls = role === "checker" ? "active" : role === "merge" ? "done" : "";
      const mergeStepCls = role === "merge" ? "active" : "";
      const elapsed = formatElapsed(f.started_at);

      $("inFlightBox").className = "";
      $("inFlightBox").innerHTML = `
        <div class="inflight-card">
          <div class="inflight-top">
            <div>
              <div class="inflight-title">
                <a class="gh-link" href="${escapeHtml(url)}" target="_blank" rel="noopener noreferrer">${escapeHtml(f.repo)}#${escapeHtml(num)}</a>
              </div>
              <div class="small muted">Started ${escapeHtml(formatCentralTime(f.started_at || "", true))}${elapsed ? ` (${elapsed} elapsed)` : ""}</div>
            </div>
            <span class="pill pill-running"><span class="dot"></span>${escapeHtml(f.role)} · round ${escapeHtml(f.round)}</span>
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
    } else {
      $("inFlightBox").className = "empty-state";
      $("inFlightBox").textContent = "No PR currently in flight — runner is standing by.";
    }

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
          }
          return `
            <div class="parked-item">
              <div>
                <div class="row-gap">
                  <strong>${escapeHtml(key)}</strong>
                  <span class="pill pill-warn pill-xs">${escapeHtml(p.kind || "parked")}</span>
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
          const warn =
            w.missing_contracts && w.missing_contracts.length
              ? `<div class="small" style="color:#fcd34d;margin-top:4px;">Missing: ${escapeHtml(w.missing_contracts.join(", "))} (issue criteria still drive the loop)</div>`
              : "";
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
                ${warn}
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
        loadState().catch(() => {});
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
                </div>
              </div>
              <div class="row-gap">
                ${q.fast_lane ? `<span class="pill pill-warn pill-xs">fast-lane</span>` : ""}
                <span class="pill ${labelCls} pill-xs">${escapeHtml(q.action_label)}</span>
              </div>
            </div>`;
        })
        .join("");
    }

    // Audit Log
    renderLogs();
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

  async function loadState() {
    const st = await apiFetch("/api/state");
    renderState(st);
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
  $("makerSelect").addEventListener("change", updateSameModelWarning);
  $("checkerSelect").addEventListener("change", updateSameModelWarning);
  $("repoSearchInput").addEventListener("input", renderRepoDropdown);

  $("swapAgentsBtn")?.addEventListener("click", () => {
    const m = $("makerSelect").value;
    const c = $("checkerSelect").value;
    $("makerSelect").value = c;
    $("checkerSelect").value = m;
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
      renderState(st);
      showBanner("Assignment saved to config.json (applies to next PR).", "ok");
    } catch (err) {
      showBanner(err.message, "err");
    }
  });

  $("refreshQuotasBtn").addEventListener("click", async () => {
    clearBanner();
    const btn = $("refreshQuotasBtn");
    const icon = btn.querySelector(".icon");
    btn.disabled = true;
    if (icon) icon.classList.add("spin");
    try {
      const st = await apiFetch("/api/quotas/refresh", { method: "POST", body: "{}" });
      renderState(st);
      showBanner("Refreshed Claude and active agy account quotas.", "ok");
    } catch (err) {
      showBanner(err.message, "err");
    } finally {
      btn.disabled = false;
      if (icon) icon.classList.remove("spin");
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
    }
  });

  $("refreshAllBtn").addEventListener("click", async () => {
    clearBanner();
    const btn = $("refreshAllBtn");
    const icon = btn.querySelector(".icon");
    if (icon) icon.classList.add("spin");
    try {
      await loadState();
    } catch (err) {
      showBanner(err.message, "err");
    } finally {
      if (icon) icon.classList.remove("spin");
    }
  });

  // Initial load + 15s state refresh (reads state.json only; no background quota refresh)
  loadState().catch((e) => showBanner(e.message, "err"));
  loadRepos(false).catch(() => {});
  setInterval(() => loadState().catch(() => {}), 15000);
})();
