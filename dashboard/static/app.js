(() => {
  let currentState = null;
  let allRepos = [];

  const $ = (id) => document.getElementById(id);

  function showBanner(msg, kind = "ok") {
    const el = $("banner");
    el.textContent = msg;
    el.className = `banner banner-${kind}`;
    el.classList.remove("hidden");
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

  function agentLabel(id) {
    if (!currentState || !currentState.accounts || !currentState.accounts[id]) return id || "—";
    return currentState.accounts[id].label;
  }

  function updateSameModelWarning() {
    const m = $("makerSelect").value;
    const c = $("checkerSelect").value;
    const bothAgy = m.startsWith("agy:") && c.startsWith("agy:");
    $("sameModelWarning").classList.toggle("hidden", !bothAgy);
    $("saveAssignmentBtn").disabled = m === c;
  }

  function renderState(st) {
    currentState = st;

    // Topbar pills
    const runnerStatus = (st.runner && st.runner.status) || "unknown";
    const runnerPill = $("runnerPill");
    runnerPill.textContent = `Runner: ${runnerStatus}`;
    runnerPill.className =
      "pill " +
      (runnerStatus === "running" || runnerStatus === "idle"
        ? "pill-ok"
        : runnerStatus === "paused_gui"
        ? "pill-warn"
        : "pill-err");

    const gui = st.antigravity_gui || {};
    const guiPill = $("guiPill");
    guiPill.textContent = gui.running ? `GUI: active (${gui.process_count} proc)` : "GUI: closed";
    guiPill.className = "pill " + (gui.running ? "pill-warn" : "pill-ok");

    const activePill = $("activeAgyPill");
    activePill.textContent = `Active agy: ${st.active_agy_account || "none"}`;
    activePill.className = "pill pill-muted";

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
    $("nextAssignmentText").textContent = `Maker: ${agentLabel(next.maker)}  |  Checker: ${agentLabel(next.checker)}`;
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
        let body = `<div class="muted small">${isActive ? "Not checked yet — click Refresh Active Quotas." : "Inactive account — last-seen unavailable."}</div>`;
        if (q) {
          if (q.error) {
            body = `<div class="quota-low small">${escapeHtml(q.error)}</div>`;
          } else if (q.windows && q.windows.length) {
            body =
              q.windows
                .map(
                  (w) =>
                    `<div class="quota-window"><span>${escapeHtml(w.name)} (min ${w.threshold_pct}%)</span><span class="${w.ok ? "quota-ok" : "quota-low"}">${w.remaining_pct}%</span></div>`
                )
                .join("") +
              `<div class="muted small">Checked: ${escapeHtml(q.checked_at || "")}</div>`;
          }
        }
        return `
          <div class="quota-card ${isActive ? "active-card" : ""}">
            <div class="quota-title">
              <span>${escapeHtml(meta.label || id)}</span>
              ${isActive ? `<span class="pill pill-ok">Active</span>` : `<span class="pill pill-muted">Cached</span>`}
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
      $("inFlightBox").className = "";
      $("inFlightBox").innerHTML = `
        <div class="watched-item">
          <div>
            <strong>${escapeHtml(f.repo)}#${escapeHtml(f.pr_number || f.issue_number)}</strong>
            <span class="pill pill-ok">${escapeHtml(f.role)} (round ${escapeHtml(f.round)})</span>
            <div class="small muted">Branch: <code>${escapeHtml(f.branch || "")}</code> · PID: ${escapeHtml(f.pid || "—")}</div>
            <div class="small">Locked: Maker ${escapeHtml(agentLabel(locked.maker))} / Checker ${escapeHtml(agentLabel(locked.checker))}</div>
          </div>
        </div>`;
    } else {
      $("inFlightBox").className = "empty";
      $("inFlightBox").textContent = "No PR currently in flight.";
    }

    // Parked items
    const parkedEntries = Object.entries(st.parked || {});
    if (parkedEntries.length === 0) {
      $("parkedBox").className = "empty";
      $("parkedBox").textContent = "No parked items.";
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
                <strong>${escapeHtml(key)}</strong> <span class="pill pill-warn">${escapeHtml(p.kind || "parked")}</span>
                <div class="small muted">${escapeHtml(p.reason || "")}</div>
                ${p.reset_time ? `<div class="small muted">Resets: ${escapeHtml(p.reset_time)}</div>` : ""}
              </div>
              <div>${actionBtn}</div>
            </div>`;
        })
        .join("");
    }

    // Watched repos
    const watched = st.config.watched_repos || [];
    if (watched.length === 0) {
      $("watchedReposList").innerHTML = `<div class="empty">No watched repositories yet. Select one above to add it.</div>`;
    } else {
      $("watchedReposList").innerHTML = watched
        .map((w) => {
          const warn =
            w.missing_contracts && w.missing_contracts.length
              ? `<div class="small" style="color:#fcd34d">Missing contract files: ${escapeHtml(w.missing_contracts.join(", "))} (issue criteria still drive the loop)</div>`
              : "";
          return `
            <div class="watched-item">
              <div>
                <strong>${escapeHtml(w.repo)}</strong>
                ${w.test_command ? `<span class="pill pill-muted">${escapeHtml(w.test_command)}</span>` : ""}
                <div class="small muted">Added: ${escapeHtml(w.added_at || "—")}</div>
                ${warn}
              </div>
              <button class="btn btn-danger btn-sm" data-remove-repo="${escapeHtml(w.repo)}">Remove</button>
            </div>`;
        })
        .join("");
    }

    // Queue
    const qItems = st.queue || [];
    if (qItems.length === 0) {
      $("queueBox").className = "empty";
      $("queueBox").textContent = "Queue is empty.";
    } else {
      $("queueBox").className = "watched-list";
      $("queueBox").innerHTML = qItems
        .map(
          (q) => `
          <div class="queue-item">
            <div>
              <strong>${escapeHtml(q.repo)}#${escapeHtml(q.number)}</strong> — ${escapeHtml(q.title)}
              <div class="small muted">${escapeHtml(q.kind)} · labeled ${escapeHtml(q.labeled_at || "")}</div>
            </div>
            <div class="row-gap">
              ${q.fast_lane ? `<span class="pill pill-warn">fast-lane</span>` : ""}
              <span class="pill pill-ok">${escapeHtml(q.action_label)}</span>
            </div>
          </div>`
        )
        .join("");
    }

    // Log tail
    const logs = (st.log_tail || []).slice().reverse();
    if (logs.length === 0) {
      $("logBox").textContent = "No log entries yet.";
    } else {
      $("logBox").innerHTML = logs
        .map(
          (l) =>
            `<div class="log-line"><span class="log-ts">${escapeHtml(l.ts || "")}</span><span class="log-ev">[${escapeHtml(l.event || "")}]</span>${escapeHtml(l.message || "")}</div>`
        )
        .join("");
    }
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

  // Event listeners
  $("makerSelect").addEventListener("change", updateSameModelWarning);
  $("checkerSelect").addEventListener("change", updateSameModelWarning);
  $("repoSearchInput").addEventListener("input", renderRepoDropdown);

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
    btn.disabled = true;
    btn.textContent = "Refreshing…";
    try {
      const st = await apiFetch("/api/quotas/refresh", { method: "POST", body: "{}" });
      renderState(st);
      showBanner("Refreshed Claude and active agy account quotas.", "ok");
    } catch (err) {
      showBanner(err.message, "err");
    } finally {
      btn.disabled = false;
      btn.textContent = "Refresh Active Quotas";
    }
  });

  $("refreshReposBtn").addEventListener("click", async () => {
    try {
      await loadRepos(true);
      showBanner("Refreshed GitHub repository list.", "ok");
    } catch (err) {
      showBanner(err.message, "err");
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
      await loadRepos(false);
      let msg = `Added ${res.repo} to watch list.`;
      if (res.created_labels && res.created_labels.length) {
        msg += ` Created labels: ${res.created_labels.join(", ")}.`;
      }
      if (res.missing_contracts && res.missing_contracts.length) {
        msg += ` Note: missing ${res.missing_contracts.join(", ")} (issue criteria still drive the loop).`;
      }
      showBanner(msg, res.label_error || res.clone_error ? "warn" : "ok");
    } catch (err) {
      showBanner(err.message, "err");
    } finally {
      btn.disabled = false;
      btn.textContent = "Add to Watch List";
    }
  });

  $("watchedReposList").addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-remove-repo]");
    if (!btn) return;
    const repo = btn.getAttribute("data-remove-repo");
    try {
      const st = await apiFetch(`/api/watched-repos/${encodeURIComponent(repo)}`, { method: "DELETE" });
      renderState(st);
      await loadRepos(false);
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
    try {
      await loadState();
    } catch (err) {
      showBanner(err.message, "err");
    }
  });

  // Initial load + 30s state refresh (reads state.json only; no background quota refresh)
  loadState().catch((e) => showBanner(e.message, "err"));
  loadRepos(false).catch(() => {});
  setInterval(() => loadState().catch(() => {}), 30000);
})();
