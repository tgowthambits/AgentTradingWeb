(() => {
  const $ = (id) => document.getElementById(id);
  const root = $("opt-detail-root");
  const runId = parseInt(root.dataset.runId, 10);
  if (!runId) return;

  const tbody = $("od-trials-body");
  const sortSel = $("od-sort");
  const updatedEl = $("od-updated");

  let ws = null;
  let pollTimer = null;
  let trials = [];
  let sortKey = sortSel.value;
  // Map of trial index -> { card, tradeCount } for the currently running
  // trials. Each card is a clone of the `<template id="od-live-card-template">`
  // node in the detail page, so multiple cards can update in parallel when
  // the run uses `worker_count > 1`.
  const liveCards = new Map();
  const liveSection = $("od-live-section");
  const liveGrid = $("od-live-grid");
  const liveCardTemplate = $("od-live-card-template");
  const liveCountBadge = $("od-live-count");
  const liveEmpty = $("od-live-empty");

  function getCookie(name) {
    const v = document.cookie.match("(^|;)\\s*" + name + "\\s*=\\s*([^;]+)");
    return v ? v.pop() : "";
  }

  function fmtNumber(v, digits = 2) {
    const n = parseFloat(v);
    return Number.isFinite(n) ? n.toFixed(digits) : "--";
  }

  function formatPnl(val) {
    const n = parseFloat(val);
    if (!Number.isFinite(n)) return "--";
    const cls = n >= 0 ? "pnl-positive" : "pnl-negative";
    const sign = n >= 0 ? "+" : "";
    return `<span class="font-mono ${cls}">${sign}${n.toFixed(2)}</span>`;
  }

  function badgeFor(status) {
    const map = {
      running: "badge-warning",
      done: "badge-success",
      failed: "badge-error",
      skipped: "badge-ghost",
      pending: "badge-info",
      completed: "badge-success",
      stopped: "badge-ghost",
      paused: "badge-ghost",
      stopping: "badge-ghost",
    };
    return `<span class="badge ${map[status] || 'badge-ghost'} badge-xs">${status}</span>`;
  }

  function escapeHtml(s) {
    return (s || "").replace(/[&<>"']/g, (c) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    }[c]));
  }

  function formatParamsInline(params) {
    if (!params) return "--";
    return Object.entries(params).map(([k, v]) => `${k.split('.').pop()}=${v}`).join(", ");
  }

  function paramsBlock(params) {
    if (!params || !Object.keys(params).length) return "No best trial yet.";
    return Object.entries(params).map(([k, v]) =>
      `<div><span class="opacity-60">${k}</span> = <span>${v}</span></div>`,
    ).join("");
  }

  // ── Sorting ─────────────────────────────────────────────────
  function sortTrials() {
    const sorted = [...trials];
    const num = (t, k) => {
      const v = parseFloat(t[k]);
      return Number.isFinite(v) ? v : -Infinity;
    };
    switch (sortKey) {
      case "objective":
        sorted.sort((a, b) => num(b, "objective_value") - num(a, "objective_value"));
        break;
      case "pnl":
        sorted.sort((a, b) => num(b, "total_pnl") - num(a, "total_pnl"));
        break;
      case "winrate":
        sorted.sort((a, b) => num(b, "win_rate") - num(a, "win_rate"));
        break;
      case "pf":
        sorted.sort((a, b) => num(b, "profit_factor") - num(a, "profit_factor"));
        break;
      default:
        sorted.sort((a, b) => a.index - b.index);
    }
    return sorted;
  }

  function renderTrials() {
    if (!trials.length) {
      tbody.innerHTML = '<tr><td colspan="11" class="text-center opacity-40 py-6">No trials yet.</td></tr>';
      return;
    }
    const rows = sortTrials().map((t) => {
      const errorTip = t.error_message
        ? `<span class="text-error text-[10px]" title="${escapeHtml(t.error_message)}">⚠</span>` : "";
      return `
        <tr data-index="${t.index}">
          <td class="font-mono">#${t.index}</td>
          <td>${badgeFor(t.status)} ${errorTip}</td>
          <td class="font-mono text-xs">${fmtNumber(t.objective_value, 4)}</td>
          <td>${formatPnl(t.total_pnl)}</td>
          <td class="font-mono text-xs">${fmtNumber(t.returns_pct)}%</td>
          <td class="font-mono text-xs">${t.total_trades ?? '--'}</td>
          <td class="font-mono text-xs">${fmtNumber(t.win_rate)}%</td>
          <td class="font-mono text-xs">${fmtNumber(t.profit_factor)}</td>
          <td class="font-mono text-xs">${formatPnl(t.max_win)}</td>
          <td class="font-mono text-xs">${formatPnl(t.max_loss)}</td>
          <td class="text-xs">${formatParamsInline(t.params_json)}</td>
        </tr>`;
    }).join("");
    tbody.innerHTML = rows;
  }

  sortSel.addEventListener("change", () => {
    sortKey = sortSel.value;
    renderTrials();
  });

  function upsertTrial(t) {
    const idx = trials.findIndex((x) => x.index === t.index);
    if (idx >= 0) {
      trials[idx] = Object.assign({}, trials[idx], t);
    } else {
      trials.push(t);
    }
  }

  // ── Run summary panels ──────────────────────────────────────
  function applyRunSummary(run) {
    const pct = run.progress_pct || 0;
    $("od-progress-bar").value = pct;
    $("od-progress-text").textContent = `${pct.toFixed ? pct.toFixed(1) : pct}%`;
    $("od-trials-text").textContent = `${run.completed_trials || 0} / ${run.total_trials || 0} trials`;

    const badge = $("od-status-badge");
    badge.textContent = run.status;
    badge.className = `badge ${({
      running: "badge-warning",
      paused: "badge-ghost",
      completed: "badge-success",
      stopped: "badge-ghost",
      stopping: "badge-ghost",
      pending: "badge-info",
      failed: "badge-error",
    }[run.status] || 'badge-ghost')} badge-sm`;

    const controls = $("od-controls");
    if (["running", "paused", "stopping"].includes(run.status)) {
      controls.classList.remove("hidden");
    } else {
      controls.classList.add("hidden");
    }
    if (run.status === "paused") {
      $("od-btn-pause").classList.add("hidden");
      $("od-btn-resume").classList.remove("hidden");
    } else {
      $("od-btn-pause").classList.remove("hidden");
      $("od-btn-resume").classList.add("hidden");
    }

    const idx = run.best_trial_index;
    const idxEl = $("od-best-index");
    if (idx !== null && idx !== undefined) {
      idxEl.textContent = `#${idx}`;
      idxEl.classList.remove("hidden");
    }

    const s = run.best_summary_json || {};
    const m = run.best_metrics_json || {};
    $("od-best-pnl").innerHTML = formatPnl(s.total_pnl);
    $("od-best-return").textContent = `${fmtNumber(s.returns_pct)}%`;
    $("od-best-winrate").textContent = `${fmtNumber(m.win_rate)}%`;
    $("od-best-pf").textContent = fmtNumber(m.profit_factor);
    $("od-best-params").innerHTML = paramsBlock(run.best_params_json);
    if (run.best_params_json) {
      $("od-btn-apply").disabled = false;
      $("od-btn-apply-yaml").disabled = false;
    }

    // The Celery task stamps the list of auto-enabled indicators onto the
    // run record (lifted out of `config_snapshot['__opt_meta__']`). Re-show
    // the notice on page refresh.
    if (Array.isArray(run.auto_enabled_indicators) && run.auto_enabled_indicators.length) {
      showAutoEnabledNotice(run.auto_enabled_indicators);
    }
  }

  function showAutoEnabledNotice(names) {
    const wrap = $("od-auto-enabled-notice");
    const list = $("od-auto-enabled-list");
    if (!wrap || !list) return;
    list.textContent = names.join(", ");
    wrap.classList.remove("hidden");
  }

  // ── Data fetch ──────────────────────────────────────────────
  async function fetchDetail() {
    try {
      const resp = await fetch(`/api/optimization/runs/${runId}/`);
      if (!resp.ok) return;
      const data = await resp.json();
      const run = data.run;
      trials = data.trials || [];
      applyRunSummary(run);
      renderTrials();

      const active = ["running", "paused", "pending", "stopping"].includes(run.status);
      updatedEl.textContent = `Updated ${new Date().toLocaleTimeString()}${active ? ' — live' : ''}`;
      if (active && !ws) connectWS();
      schedulePoll(active);
    } catch (_) {
      updatedEl.textContent = "Update failed";
      schedulePoll(false);
    }
  }

  function schedulePoll(active) {
    if (pollTimer) clearTimeout(pollTimer);
    pollTimer = setTimeout(fetchDetail, active ? 4000 : 20000);
  }

  // ── WebSocket ───────────────────────────────────────────────
  function connectWS() {
    try {
      const proto = location.protocol === "https:" ? "wss:" : "ws:";
      ws = new WebSocket(`${proto}//${location.host}/ws/optimization/${runId}/`);
      ws.onmessage = (evt) => {
        try { handleWs(JSON.parse(evt.data)); } catch (_) {}
      };
      ws.onclose = () => { ws = null; };
      ws.onerror = () => {};
    } catch (_) {}
  }

  function handleWs(msg) {
    switch (msg.type) {
      case "run_meta":
        if (Array.isArray(msg.auto_enabled_indicators) && msg.auto_enabled_indicators.length) {
          showAutoEnabledNotice(msg.auto_enabled_indicators);
        }
        break;
      case "trial_started":
        upsertLiveCard(msg.index, { params: msg.params, kind: "started" });
        upsertTrial({ index: msg.index, params_json: msg.params, status: "running" });
        renderTrials();
        break;
      case "trial_progress":
        upsertLiveCard(msg.index, { ...msg, kind: "progress" });
        // Keep the running trial's row in sync with the live metrics so the
        // bottom table doesn't sit at "0 trades / 0 PnL" while the trial runs.
        if (msg.summary || msg.metrics) {
          const s = msg.summary || {};
          const m = msg.metrics || {};
          upsertTrial({
            index: msg.index,
            status: "running",
            summary_json: s,
            metrics_json: m,
            total_trades: m.total_trades || msg.trade_count || 0,
            total_pnl: s.total_pnl !== undefined ? s.total_pnl : (msg.running_pnl || 0),
            returns_pct: s.returns_pct || 0,
            win_rate: m.win_rate || 0,
            profit_factor: m.profit_factor || 0,
            max_win: m.max_win || 0,
            max_loss: m.max_loss || 0,
          });
          renderTrials();
        }
        break;
      case "trial_completed":
        removeLiveCard(msg.index);
        upsertTrial({
          index: msg.index,
          params_json: msg.params,
          status: msg.trial_status || "done",
          summary_json: msg.summary,
          metrics_json: msg.metrics,
          objective_value: msg.objective_value,
          total_trades: msg.metrics ? msg.metrics.total_trades : 0,
          total_pnl: msg.summary ? msg.summary.total_pnl : 0,
          returns_pct: msg.summary ? msg.summary.returns_pct : 0,
          win_rate: msg.metrics ? msg.metrics.win_rate : 0,
          profit_factor: msg.metrics ? msg.metrics.profit_factor : 0,
          max_win: msg.metrics ? msg.metrics.max_win : 0,
          max_loss: msg.metrics ? msg.metrics.max_loss : 0,
          error_message: msg.error_message,
        });
        renderTrials();
        applyRunSummary({
          status: "running",
          progress_pct: msg.progress_pct,
          completed_trials: msg.completed_trials,
          total_trials: msg.total_trials,
          best_trial_index: msg.is_best ? msg.index : undefined,
          best_params_json: msg.is_best ? msg.params : undefined,
          best_metrics_json: msg.is_best ? msg.metrics : undefined,
          best_summary_json: msg.is_best ? msg.summary : undefined,
        });
        break;
      case "completed":
      case "stopped":
      case "error":
        clearLiveCards();
        fetchDetail();
        break;
    }
  }

  // ── Live trial grid ─────────────────────────────────────────
  function refreshLiveSectionVisibility() {
    if (!liveSection) return;
    if (liveCards.size === 0) liveSection.classList.add("hidden");
    else liveSection.classList.remove("hidden");
    if (liveCountBadge) liveCountBadge.textContent = `${liveCards.size} active`;
    if (liveEmpty) liveEmpty.classList.toggle("hidden", liveCards.size > 0);
  }

  function createLiveCard(index) {
    const node = liveCardTemplate.content.firstElementChild.cloneNode(true);
    node.dataset.trialIndex = String(index);
    node.querySelector(".od-card-index").textContent = `#${index}`;
    liveGrid.appendChild(node);
    return { card: node, tradeCount: 0 };
  }

  function upsertLiveCard(index, data) {
    if (index === undefined || index === null) return;
    let entry = liveCards.get(index);
    if (!entry) {
      entry = createLiveCard(index);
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

    if (data.running_pnl !== undefined) setHTML(".od-card-pnl", formatPnl(data.running_pnl));
    if (data.trade_count !== undefined) set(".od-card-trades", data.trade_count);
    if (data.iteration !== undefined) set(".od-card-iter", data.iteration);

    if (data.open_positions !== undefined) {
      set(".od-card-open", data.open_positions.length);
    }

    if (data.processed_bars !== undefined || data.total_bars !== undefined) {
      const pct = data.progress_pct !== undefined ? data.progress_pct
        : (data.total_bars ? (data.processed_bars / data.total_bars * 100) : 0);
      const prog = card.querySelector(".od-card-progress");
      if (prog) prog.value = pct;
      set(".od-card-progress-text",
        `${typeof pct === "number" ? pct.toFixed(1) : pct}%`);
      set(".od-card-bars-text",
        `${data.processed_bars || 0} / ${data.total_bars || 0} bars`);
    }

    if (data.bar_time) set(".od-card-bar-time", data.bar_time);

    const signals = data.latest_results;
    if (Array.isArray(signals) && signals.length) {
      setHTML(".od-card-signals", signals.map((s) => {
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
    const tbody = entry.card.querySelector(".od-card-trades-body");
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
    const rows = tbody.querySelectorAll("tr");
    if (rows.length > 25) {
      for (let i = rows.length - 1; i >= 25; i--) rows[i].remove();
    }
    const badge = entry.card.querySelector(".od-card-trades-badge");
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

  // ── Controls ────────────────────────────────────────────────
  async function sendControl(action) {
    try {
      const resp = await fetch(`/api/optimization/runs/${runId}/${action}/`, {
        method: "POST",
        headers: { "X-CSRFToken": getCookie("csrftoken") },
      });
      if (!resp.ok) throw new Error(await resp.text());
      fetchDetail();
    } catch (err) {
      alert(`${action} failed: ${err.message}`);
    }
  }
  $("od-btn-pause").addEventListener("click", () => sendControl("pause"));
  $("od-btn-resume").addEventListener("click", () => sendControl("resume"));
  $("od-btn-stop").addEventListener("click", () => {
    if (!confirm("Stop optimization?")) return;
    sendControl("stop");
  });

  async function applyBest({ write_yaml = false } = {}) {
    const name = prompt("Name for the saved config?", `Optimized #${runId}`);
    if (!name) return;
    try {
      const resp = await fetch(`/api/optimization/runs/${runId}/apply/`, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-CSRFToken": getCookie("csrftoken") },
        body: JSON.stringify({ name, write_yaml }),
      });
      if (!resp.ok) throw new Error(await resp.text());
      const cfg = await resp.json();
      alert(`Saved as "${cfg.name}"${write_yaml ? " and written to trading_config.yaml" : ""}.`);
    } catch (err) {
      alert(`Save failed: ${err.message}`);
    }
  }
  $("od-btn-apply").addEventListener("click", () => applyBest({ write_yaml: false }));
  $("od-btn-apply-yaml").addEventListener("click", () => applyBest({ write_yaml: true }));

  fetchDetail();
})();
