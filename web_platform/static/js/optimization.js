(() => {
  const $ = (id) => document.getElementById(id);

  const btnStart = $("btn-start-opt");
  const btnPause = $("btn-pause-opt");
  const btnResume = $("btn-resume-opt");
  const btnStop = $("btn-stop-opt");
  const controls = $("opt-controls");
  const statusPanel = $("opt-status-panel");
  const liveSection = $("opt-live-section");
  const liveGrid = $("opt-live-grid");
  const liveCardTemplate = $("opt-live-card-template");
  const liveCountBadge = $("opt-live-count");
  const liveEmpty = $("opt-live-empty");
  const trialsPanel = $("opt-trials-panel");
  const bestPanel = $("opt-best-panel");
  const errorPanel = $("opt-error-panel");
  const catalogEl = $("opt-param-catalog");
  const trialsBody = $("opt-trials-body");
  const comboCountEl = $("opt-combo-count");
  const detailLink = $("opt-detail-link");

  let catalog = [];
  let ws = null;
  let currentRunId = null;
  let pollTimer = null;
  let trialRows = new Map();
  // Map of trial index -> { card, tradeCount }. One entry per currently
  // running trial; with `worker_count > 1` we expect up to N entries at any
  // moment, each rendered as its own card in `liveGrid`.
  const liveCards = new Map();

  function getCookie(name) {
    const v = document.cookie.match("(^|;)\\s*" + name + "\\s*=\\s*([^;]+)");
    return v ? v.pop() : "";
  }

  function formatPnl(val) {
    const n = parseFloat(val);
    if (!Number.isFinite(n)) return "--";
    const cls = n >= 0 ? "pnl-positive" : "pnl-negative";
    const sign = n >= 0 ? "+" : "";
    return `<span class="${cls}">${sign}${n.toFixed(2)}</span>`;
  }

  function fmtNumber(v, digits = 2) {
    const n = parseFloat(v);
    return Number.isFinite(n) ? n.toFixed(digits) : "--";
  }

  function setBadge(text, variant) {
    const b = $("opt-status-badge");
    if (!b) return;
    b.textContent = text;
    b.className = `badge ${variant} badge-xs`;
  }

  function showControlsFor(status) {
    if (["running", "paused", "stopping"].includes(status)) {
      controls.classList.remove("hidden");
    } else {
      controls.classList.add("hidden");
    }
    if (status === "paused") {
      btnPause.classList.add("hidden");
      btnResume.classList.remove("hidden");
    } else {
      btnPause.classList.remove("hidden");
      btnResume.classList.add("hidden");
    }
    btnStop.disabled = status === "stopping";
  }

  // ── Parameter catalog rendering ─────────────────────────────
  async function loadCatalog() {
    try {
      const resp = await fetch("/api/optimization/parameter-catalog/");
      if (!resp.ok) throw new Error("catalog fetch failed");
      catalog = await resp.json();
      renderCatalog();
    } catch (e) {
      catalogEl.innerHTML = `<div class="text-xs opacity-60">Failed to load catalog: ${e.message}</div>`;
    }
  }

  function renderCatalog() {
    catalogEl.innerHTML = catalog.map((group) => `
      <details class="bg-base-300 rounded"
               data-indicator-name="${group.indicator_name || ''}"
               data-group-enabled="${group.group_enabled === undefined ? '' : String(!!group.group_enabled)}">
        <summary class="cursor-pointer px-3 py-2 text-xs font-medium select-none flex items-center gap-2 flex-wrap">
          <span>${group.group}</span>
          <span class="opacity-50">(${group.items.length})</span>
          <span class="opt-group-badge ml-auto" data-role="group-badge"></span>
        </summary>
        <div class="flex flex-col gap-2 px-3 pb-3">
          ${group.items.map((item) => paramRowHtml(item)).join("")}
        </div>
      </details>
    `).join("");

    catalogEl.querySelectorAll(".opt-param-row input").forEach((el) => {
      el.addEventListener("input", updateComboCount);
      el.addEventListener("change", updateComboCount);
    });
    updateComboCount();
    refreshGroupBadges();
  }

  // ── Enabled / Disabled / Auto-enable badges ─────────────────
  //
  // Indicator-scoped groups carry `data-indicator-name` and
  // `data-group-enabled`. We paint a small daisyUI badge in the summary:
  //   - `group_enabled === true`               → green "enabled"
  //   - `group_enabled === false`, no rows on  → muted "disabled"
  //   - `group_enabled === false`, ≥1 row on   → yellow "auto-enable on run"
  // For weight-grid groups (`indicator_group: true`) we colour each row.
  function refreshGroupBadges() {
    catalogEl.querySelectorAll("details[data-indicator-name]").forEach((det) => {
      const enabledAttr = det.dataset.groupEnabled;
      if (!enabledAttr) return; // non-indicator group
      const slot = det.querySelector('[data-role="group-badge"]');
      if (!slot) return;
      const isEnabled = enabledAttr === "true";
      const hasChecked = !!det.querySelector('.opt-param-row [data-role="enabled"]:checked');
      let cls, text;
      if (isEnabled) {
        cls = "badge badge-success badge-xs";
        text = "enabled";
      } else if (hasChecked) {
        cls = "badge badge-warning badge-xs";
        text = "auto-enable on run";
      } else {
        cls = "badge badge-ghost badge-xs opacity-70";
        text = "disabled";
      }
      slot.className = "opt-group-badge ml-auto " + cls;
      slot.textContent = text;
    });
  }

  function paramRowHtml(item) {
    const id = item.path.replace(/[^a-z0-9]/gi, "_");
    // Per-item enabled badge only appears in the multi-indicator "weights"
    // group, where the per-group flag would be meaningless.
    let badge = "";
    if (item.indicator_name !== undefined) {
      if (item.indicator_enabled) {
        badge = `<span class="badge badge-success badge-xs">on</span>`;
      } else {
        badge = `<span class="badge badge-ghost badge-xs opacity-70" title="Will auto-enable when swept">off</span>`;
      }
    }
    return `
      <div class="opt-param-row grid grid-cols-12 gap-2 items-end"
           data-path="${item.path}" data-type="${item.type}"
           data-indicator-name="${item.indicator_name || ''}"
           data-indicator-enabled="${item.indicator_enabled === undefined ? '' : String(!!item.indicator_enabled)}">
        <label class="col-span-12 sm:col-span-4 flex items-center gap-2 text-xs">
          <input type="checkbox" class="checkbox checkbox-xs" data-role="enabled" id="p_${id}">
          <span class="truncate" title="${item.path}">${item.label || item.path}</span>
          ${badge}
        </label>
        <div class="col-span-4 sm:col-span-2">
          <div class="text-[10px] opacity-50">Min</div>
          <input type="number" step="any" class="input input-xs w-full" data-role="min" value="${item.default_min}">
        </div>
        <div class="col-span-4 sm:col-span-2">
          <div class="text-[10px] opacity-50">Max</div>
          <input type="number" step="any" class="input input-xs w-full" data-role="max" value="${item.default_max}">
        </div>
        <div class="col-span-4 sm:col-span-2">
          <div class="text-[10px] opacity-50">Step</div>
          <input type="number" step="any" class="input input-xs w-full" data-role="step" value="${item.default_step}">
        </div>
        <div class="col-span-12 sm:col-span-2 text-[10px] opacity-60 text-right" data-role="count">--</div>
      </div>
    `;
  }

  function collectParameterSpace() {
    const out = [];
    document.querySelectorAll(".opt-param-row").forEach((row) => {
      const enabled = row.querySelector('[data-role="enabled"]').checked;
      if (!enabled) {
        row.querySelector('[data-role="count"]').textContent = "--";
        return;
      }
      const path = row.dataset.path;
      const type = row.dataset.type || "float";
      const min = parseFloat(row.querySelector('[data-role="min"]').value);
      const max = parseFloat(row.querySelector('[data-role="max"]').value);
      const step = parseFloat(row.querySelector('[data-role="step"]').value);
      const countEl = row.querySelector('[data-role="count"]');
      if (!Number.isFinite(min) || !Number.isFinite(max) || !Number.isFinite(step) || step <= 0 || max < min) {
        countEl.textContent = "invalid";
        return;
      }
      const values = [];
      let v = min;
      while (v <= max + step / 2) {
        values.push(Number((type === "int" ? Math.round(v) : v).toFixed(6)));
        v += step;
      }
      const dedup = [...new Set(values)];
      countEl.textContent = `${dedup.length} vals`;
      out.push({ path, values: dedup, type });
    });
    return out;
  }

  function updateComboCount() {
    const space = collectParameterSpace();
    refreshGroupBadges();
    if (!space.length) {
      comboCountEl.textContent = "Combinations: 0 (pick at least one parameter)";
      return;
    }
    const product = space.reduce((acc, p) => acc * p.values.length, 1);
    comboCountEl.textContent = `Combinations: ${product} (across ${space.length} parameter${space.length > 1 ? 's' : ''})`;
  }

  // ── Start optimization ──────────────────────────────────────
  async function startOptimization() {
    btnStart.disabled = true;
    btnStart.textContent = "Starting...";
    errorPanel.classList.add("hidden");
    trialRows.clear();
    trialsBody.innerHTML = '<tr><td colspan="9" class="text-center opacity-40 py-6">Waiting for first trial...</td></tr>';

    const symbolsRaw = $("opt-symbols").value.trim();
    const symbols = symbolsRaw.split("\n").map((s) => s.trim()).filter(Boolean);
    const start_date = $("opt-start").value.replace("T", " ");
    const end_date = $("opt-end").value.replace("T", " ");
    const resolution = $("opt-resolution").value;
    const method = $("opt-method").value;
    const objective = $("opt-objective").value;
    const max_trials = parseInt($("opt-max-trials").value || "40", 10);
    const min_trades = parseInt($("opt-min-trades").value || "0", 10);
    const worker_count = Math.max(1, parseInt($("opt-workers").value || "1", 10));
    const config_id = $("opt-config").value || null;
    const name = $("opt-name").value.trim();

    const parameter_space = collectParameterSpace().map((p) => ({
      path: p.path, values: p.values, type: p.type,
    }));

    if (!symbols.length) {
      btnStart.disabled = false;
      btnStart.textContent = "Start Optimization";
      return showError("Add at least one symbol.");
    }
    if (!parameter_space.length) {
      btnStart.disabled = false;
      btnStart.textContent = "Start Optimization";
      return showError("Pick at least one parameter to optimize.");
    }

    statusPanel.classList.remove("hidden");
    setBadge("queued", "badge-info");
    $("opt-message").textContent = "Submitting to Celery worker...";

    try {
      const resp = await fetch("/api/optimization/runs/", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-CSRFToken": getCookie("csrftoken"),
        },
        body: JSON.stringify({
          symbols, start_date, end_date, resolution,
          method, objective, max_trials, min_trades, worker_count,
          parameter_space,
          config_id: config_id ? parseInt(config_id, 10) : null,
          name,
        }),
      });
      if (!resp.ok) throw new Error(await resp.text());
      const data = await resp.json();
      currentRunId = data.id;

      trialsPanel.classList.remove("hidden");
      setBadge("running", "badge-warning");
      showControlsFor("running");
      $("opt-trials-text").textContent = `0 / ${data.total_trials || '?'} trials`;
      detailLink.href = `/optimization/results/${currentRunId}/`;
      detailLink.classList.remove("hidden");

      connectWS(currentRunId);
      startPolling(currentRunId);
    } catch (err) {
      showError(err.message || "Failed to start optimization");
      btnStart.disabled = false;
      btnStart.textContent = "Start Optimization";
    }
  }

  btnStart.addEventListener("click", startOptimization);

  // ── Controls ────────────────────────────────────────────────
  btnPause.addEventListener("click", () => sendControl("pause"));
  btnResume.addEventListener("click", () => sendControl("resume"));
  btnStop.addEventListener("click", () => {
    if (!confirm("Stop this optimization? Completed trials will be preserved.")) return;
    sendControl("stop");
  });

  async function sendControl(action) {
    if (!currentRunId) return;
    try {
      const resp = await fetch(`/api/optimization/runs/${currentRunId}/${action}/`, {
        method: "POST",
        headers: { "X-CSRFToken": getCookie("csrftoken") },
      });
      if (!resp.ok) throw new Error(await resp.text());
    } catch (err) {
      alert(`${action} failed: ${err.message}`);
    }
  }

  function showError(msg) {
    errorPanel.classList.remove("hidden");
    $("opt-error-text").textContent = msg;
    setBadge("failed", "badge-error");
    showControlsFor("failed");
    stopPolling();
  }

  // ── WebSocket ───────────────────────────────────────────────
  function connectWS(runId) {
    try {
      const proto = location.protocol === "https:" ? "wss:" : "ws:";
      ws = new WebSocket(`${proto}//${location.host}/ws/optimization/${runId}/`);
      ws.onopen = () => { $("opt-message").textContent = "Connected. Waiting for engine..."; };
      ws.onmessage = (evt) => {
        try { handleMessage(JSON.parse(evt.data)); } catch (_) {}
      };
      ws.onclose = () => {};
      ws.onerror = () => {};
    } catch (_) {}
  }

  // ── Polling fallback ────────────────────────────────────────
  function startPolling(runId) {
    stopPolling();
    pollTimer = setInterval(() => pollStatus(runId), 5000);
  }
  function stopPolling() { if (pollTimer) { clearInterval(pollTimer); pollTimer = null; } }

  async function pollStatus(runId) {
    try {
      const resp = await fetch(`/api/optimization/runs/${runId}/status/`);
      if (!resp.ok) return;
      const data = await resp.json();
      updateProgress({
        completed_trials: data.completed_trials,
        total_trials: data.total_trials,
        progress_pct: data.progress_pct,
      });
      if (data.best_params) {
        updateBest({
          best_index: data.best_trial_index,
          best_params: data.best_params,
          best_metrics: data.best_metrics,
          best_summary: data.best_summary,
        });
      }
      if (["completed", "stopped", "failed"].includes(data.status)) {
        onTerminal(data.status);
      }
    } catch (_) {}
  }

  // ── Message handler ─────────────────────────────────────────
  function handleMessage(msg) {
    switch (msg.type) {
      case "connected":
        $("opt-message").textContent = "Stream connected.";
        break;
      case "status":
        $("opt-message").textContent = msg.message || "";
        if (msg.status === "paused") { setBadge("paused", "badge-ghost"); showControlsFor("paused"); }
        else if (msg.status === "running") { setBadge("running", "badge-warning"); showControlsFor("running"); }
        else if (msg.status === "stopping") { setBadge("stopping", "badge-ghost"); showControlsFor("stopping"); }
        if (msg.total_trials) $("opt-trials-text").textContent = `0 / ${msg.total_trials} trials`;
        break;
      case "run_meta":
        // Optimization task announces any indicators that were disabled in
        // the source YAML but had to be auto-enabled because the sweep
        // targets them. Surface as a one-line notice so the user isn't
        // surprised by the behaviour change.
        if (Array.isArray(msg.auto_enabled_indicators) && msg.auto_enabled_indicators.length) {
          const list = msg.auto_enabled_indicators.join(", ");
          $("opt-message").textContent = `Auto-enabled for this run: ${list}`;
        }
        break;
      case "trial_started":
        $("opt-message").textContent = `Trial ${msg.index + 1} running...`;
        $("opt-current-trial").textContent = `#${msg.index} → ${formatParamsInline(msg.params)}`;
        upsertLiveCard(msg.index, { params: msg.params, kind: "started" });
        upsertTrialRow(msg.index, { status: "running", params: msg.params });
        break;
      case "trial_progress":
        upsertLiveCard(msg.index, { ...msg, kind: "progress" });
        upsertTrialRow(msg.index, {
          status: "running",
          summary: msg.summary,
          metrics: msg.metrics,
        });
        break;
      case "trial_completed":
        removeLiveCard(msg.index);
        upsertTrialRow(msg.index, {
          status: msg.trial_status || "done",
          params: msg.params,
          summary: msg.summary,
          metrics: msg.metrics,
          objective: msg.objective,
          objective_value: msg.objective_value,
          error_message: msg.error_message,
          is_best: msg.is_best,
        });
        updateProgress({
          completed_trials: msg.completed_trials,
          total_trials: msg.total_trials,
          progress_pct: msg.progress_pct,
        });
        if (msg.is_best) {
          updateBest({
            best_index: msg.index,
            best_params: msg.params,
            best_metrics: msg.metrics,
            best_summary: msg.summary,
          });
        }
        break;
      case "completed":
      case "stopped":
        if (msg.best_params) {
          updateBest({
            best_index: msg.best_index,
            best_params: msg.best_params,
            best_metrics: msg.best_metrics,
            best_summary: msg.best_summary,
          });
        }
        onTerminal(msg.type);
        break;
      case "error":
        showError(msg.message || "Optimization failed");
        break;
    }
  }

  // ── Live trial grid ─────────────────────────────────────────
  //
  // With `worker_count > 1` there can be N trials running at once, each
  // streaming `trial_progress` payloads independently. Every live trial gets
  // its own card cloned from the `<template>` so updates land in O(1) by
  // looking up the trial index in `liveCards`.
  function refreshLiveSectionVisibility() {
    if (!liveSection) return;
    if (liveCards.size === 0) {
      liveSection.classList.add("hidden");
    } else {
      liveSection.classList.remove("hidden");
    }
    if (liveCountBadge) {
      liveCountBadge.textContent = `${liveCards.size} active`;
    }
    if (liveEmpty) {
      liveEmpty.classList.toggle("hidden", liveCards.size > 0);
    }
  }

  function createLiveCard(index, params) {
    const node = liveCardTemplate.content.firstElementChild.cloneNode(true);
    node.dataset.trialIndex = String(index);
    node.querySelector(".opt-card-index").textContent = `#${index}`;
    liveGrid.appendChild(node);
    return { card: node, tradeCount: 0 };
  }

  function upsertLiveCard(index, data) {
    if (index === undefined || index === null) return;
    let entry = liveCards.get(index);
    if (!entry) {
      entry = createLiveCard(index, data.params || {});
      liveCards.set(index, entry);
      refreshLiveSectionVisibility();
    }
    const card = entry.card;
    const set = (sel, val) => {
      const el = card.querySelector(sel);
      if (el) el.textContent = val;
    };
    const setHTML = (sel, html) => {
      const el = card.querySelector(sel);
      if (el) el.innerHTML = html;
    };

    if (data.running_pnl !== undefined) setHTML(".opt-card-pnl", formatPnl(data.running_pnl));
    if (data.trade_count !== undefined) set(".opt-card-trades", data.trade_count);
    if (data.iteration !== undefined) set(".opt-card-iter", data.iteration);

    if (data.open_positions !== undefined) {
      set(".opt-card-open", data.open_positions.length);
    }

    if (data.processed_bars !== undefined || data.total_bars !== undefined) {
      const pct = data.progress_pct !== undefined ? data.progress_pct
        : (data.total_bars ? (data.processed_bars / data.total_bars * 100) : 0);
      const prog = card.querySelector(".opt-card-progress");
      if (prog) prog.value = pct;
      set(".opt-card-progress-text",
        `${typeof pct === "number" ? pct.toFixed(1) : pct}%`);
      set(".opt-card-bars-text",
        `${data.processed_bars || 0} / ${data.total_bars || 0} bars`);
    }

    if (data.bar_time) set(".opt-card-bar-time", data.bar_time);

    const signals = data.latest_results;
    if (Array.isArray(signals) && signals.length) {
      setHTML(".opt-card-signals", signals.map((s) => {
        const cls = s.signal === "BUY" ? "signal-buy"
          : s.signal === "SELL" ? "signal-sell" : "signal-hold";
        const sym = (s.symbol || "").split(":").pop();
        const price = parseFloat(s.price);
        return `<span class="badge badge-ghost badge-xs font-mono">
          <span class="${cls}">${s.signal || "HOLD"}</span>
          ${escapeHtml(sym)} @ ${Number.isFinite(price) ? price.toFixed(2) : "--"}
        </span>`;
      }).join(""));
    }

    if (Array.isArray(data.new_trades) && data.new_trades.length) {
      appendCardTrades(entry, data.new_trades);
    }
  }

  function appendCardTrades(entry, trades) {
    const tbody = entry.card.querySelector(".opt-card-trades-body");
    if (!tbody) return;
    if (entry.tradeCount === 0) tbody.innerHTML = "";
    const html = trades.map((t) => {
      entry.tradeCount += 1;
      const sym = (t.symbol || "").split(":").pop();
      return `
        <tr>
          <td class="font-mono text-[10px]">#${t.order_id}</td>
          <td class="font-mono text-[10px]">${escapeHtml(sym)}</td>
          <td class="text-[10px]">${t.trade_type}</td>
          <td class="font-mono text-[10px]">${fmtNumber(t.entry_price)}</td>
          <td class="font-mono text-[10px]">${fmtNumber(t.exit_price)}</td>
          <td class="text-[10px]">${formatPnl(t.pnl)}</td>
        </tr>`;
    }).join("");
    tbody.insertAdjacentHTML("afterbegin", html);
    // Cap the on-screen list at the most recent ~25 fills so cards don't
    // grow unbounded over a long trial.
    const rows = tbody.querySelectorAll("tr");
    if (rows.length > 25) {
      for (let i = rows.length - 1; i >= 25; i--) rows[i].remove();
    }
    const badge = entry.card.querySelector(".opt-card-trades-badge");
    if (badge) badge.textContent = String(entry.tradeCount);
  }

  function removeLiveCard(index) {
    const entry = liveCards.get(index);
    if (!entry) return;
    entry.card.remove();
    liveCards.delete(index);
    refreshLiveSectionVisibility();
  }

  function clearLiveCards() {
    liveCards.forEach((entry) => entry.card.remove());
    liveCards.clear();
    refreshLiveSectionVisibility();
  }

  function updateProgress({ completed_trials, total_trials, progress_pct }) {
    const done = completed_trials || 0;
    const total = total_trials || 0;
    const pct = progress_pct !== undefined ? progress_pct : (total ? (done / total * 100) : 0);
    $("opt-progress-bar").value = pct;
    $("opt-progress-text").textContent = `${pct.toFixed ? pct.toFixed(1) : pct}%`;
    $("opt-trials-text").textContent = `${done} / ${total} trials`;
  }

  function updateBest({ best_index, best_params, best_metrics, best_summary }) {
    if (best_index === null || best_index === undefined) return;
    bestPanel.classList.remove("hidden");
    $("opt-best-trial-index").textContent = `#${best_index}`;
    const m = best_metrics || {};
    const s = best_summary || {};
    $("opt-best-pnl").innerHTML = formatPnl(s.total_pnl);
    $("opt-best-return").textContent = `${fmtNumber(s.returns_pct)}%`;
    $("opt-best-winrate").textContent = `${fmtNumber(m.win_rate)}%`;
    $("opt-best-pf").textContent = fmtNumber(m.profit_factor);
    $("opt-best-objective").textContent =
      $("opt-objective").value + ": " +
      fmtNumber(extractObjective($("opt-objective").value, s, m), 4);
    $("opt-best-params").innerHTML = renderParamsBlock(best_params);
    $("btn-apply-best").disabled = false;
    $("btn-apply-yaml").disabled = false;
  }

  function extractObjective(obj, summary, metrics) {
    summary = summary || {}; metrics = metrics || {};
    if (obj === "total_pnl") return summary.total_pnl;
    if (obj === "returns_pct") return summary.returns_pct;
    if (obj === "net_profit") return (parseFloat(summary.total_pnl || 0) - parseFloat(metrics.total_charges || 0));
    return metrics[obj];
  }

  function formatParamsInline(params) {
    if (!params) return "--";
    return Object.entries(params)
      .map(([k, v]) => `${k.split('.').pop()}=${v}`)
      .join(", ");
  }

  function renderParamsBlock(params) {
    if (!params) return "--";
    return Object.entries(params).map(([k, v]) =>
      `<div><span class="opacity-60">${k}</span> = <span>${v}</span></div>`,
    ).join("");
  }

  function upsertTrialRow(index, data) {
    if (!trialRows.size) trialsBody.innerHTML = "";
    let row = trialRows.get(index);
    if (!row) {
      row = document.createElement("tr");
      row.dataset.index = String(index);
      trialsBody.prepend(row);
      trialRows.set(index, row);
    }
    const merged = Object.assign({ index, status: "pending", params: {}, summary: {}, metrics: {} }, row._data || {}, data);
    row._data = merged;

    const s = merged.summary || {};
    const m = merged.metrics || {};
    const statusBadge = badgeFor(merged.status);
    const objVal = merged.objective_value !== undefined && merged.objective_value !== null
      ? fmtNumber(merged.objective_value, 4)
      : fmtNumber(extractObjective($("opt-objective").value, s, m), 4);

    const bestMark = merged.is_best
      ? `<span class="badge badge-success badge-xs ml-1">best</span>` : "";
    const errorTip = merged.error_message
      ? `<span class="text-error text-[10px]" title="${escapeHtml(merged.error_message)}">⚠</span>` : "";

    row.innerHTML = `
      <td class="font-mono">#${index}${bestMark}</td>
      <td>${statusBadge} ${errorTip}</td>
      <td class="font-mono text-xs">${objVal}</td>
      <td class="font-mono text-xs">${formatPnl(s.total_pnl)}</td>
      <td class="font-mono text-xs">${fmtNumber(s.returns_pct)}%</td>
      <td class="font-mono text-xs">${m.total_trades ?? '--'}</td>
      <td class="font-mono text-xs">${fmtNumber(m.win_rate)}%</td>
      <td class="font-mono text-xs">${fmtNumber(m.profit_factor)}</td>
      <td class="text-xs">${formatParamsInline(merged.params)}</td>
    `;
  }

  function escapeHtml(s) {
    return (s || "").replace(/[&<>"']/g, (c) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    }[c]));
  }

  function badgeFor(status) {
    const map = {
      running: "badge-warning",
      done: "badge-success",
      failed: "badge-error",
      skipped: "badge-ghost",
      pending: "badge-info",
    };
    return `<span class="badge ${map[status] || 'badge-ghost'} badge-xs">${status}</span>`;
  }

  function onTerminal(kind) {
    stopPolling();
    setBadge(kind === "completed" ? "completed" : kind === "stopped" ? "stopped" : "failed",
             kind === "completed" ? "badge-success" : "badge-ghost");
    showControlsFor(kind);
    btnStart.disabled = false;
    btnStart.textContent = "Start Optimization";
    clearLiveCards();
    if (ws) try { ws.close(); } catch (_) {}
  }

  // ── Apply best params ───────────────────────────────────────
  async function applyBest({ write_yaml = false, activate = false } = {}) {
    if (!currentRunId) return;
    const name = prompt("Name for the saved config?", `Optimized #${currentRunId}`);
    if (!name) return;
    try {
      const resp = await fetch(`/api/optimization/runs/${currentRunId}/apply/`, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-CSRFToken": getCookie("csrftoken") },
        body: JSON.stringify({ name, write_yaml, activate }),
      });
      if (!resp.ok) throw new Error(await resp.text());
      const cfg = await resp.json();
      alert(`Saved as config "${cfg.name}"${write_yaml ? " and written to trading_config.yaml" : ""}.`);
    } catch (err) {
      alert(`Save failed: ${err.message}`);
    }
  }

  $("btn-apply-best").addEventListener("click", () => applyBest({ write_yaml: false }));
  $("btn-apply-yaml").addEventListener("click", () => applyBest({ write_yaml: true }));

  // ── Worker count slider hint ────────────────────────────────
  async function setupWorkerSlider() {
    const input = $("opt-workers");
    const hint = $("opt-workers-hint");
    if (!input) return;

    function describe() {
      const n = Math.max(1, parseInt(input.value || "1", 10));
      if (!hint) return;
      if (n <= 1) hint.textContent = "1 worker (sequential)";
      else hint.textContent = `${n} workers — runs ${n} trials in parallel`;
    }

    try {
      const resp = await fetch("/api/optimization/cpu-info/");
      if (resp.ok) {
        const info = await resp.json();
        const recommended = Math.max(1, parseInt(info.recommended || 1, 10));
        const cpuMax = Math.max(recommended, parseInt(info.max || recommended, 10));
        input.max = String(cpuMax);
        if (!input.dataset.userTouched) input.value = String(recommended);
        if (hint) {
          hint.textContent =
            recommended <= 1
              ? "1 worker (sequential) — host has 1 core"
              : `${recommended} workers recommended (host: ${info.cpu_count} cores, max ${cpuMax})`;
        }
      }
    } catch (_) {
      // Leave the static default of 1 if cpu-info isn't reachable.
    }

    input.addEventListener("input", () => {
      input.dataset.userTouched = "1";
      describe();
    });
  }

  loadCatalog();
  setupWorkerSlider();
})();
