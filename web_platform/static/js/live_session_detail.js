(() => {
  const root = document.getElementById("ls-detail-root");
  if (!root) return;

  const sessionId = parseInt(root.dataset.sessionId, 10);
  const initialStatus = root.dataset.status;

  const ACTIVE = new Set(["idle", "pending", "running", "paused", "stopping"]);
  const LEVEL_ORDER = { DEBUG: 10, INFO: 20, WARNING: 30, ERROR: 40, CRITICAL: 50 };
  const LEVEL_CLASS = {
    DEBUG: "opacity-50",
    INFO: "",
    WARNING: "text-warning",
    ERROR: "text-error",
    CRITICAL: "text-error font-semibold",
  };
  const MAX_LOG_LINES = 2000;

  const el = (id) => document.getElementById(id);
  const statusBadge = el("ls-status-badge");
  const progressPanel = el("ls-progress-panel");
  const progressMsg = el("ls-progress-msg");
  const errorPanel = el("ls-error");
  const errorText = el("ls-error-text");
  const controls = el("ls-controls");
  const btnPause = el("ls-btn-pause");
  const btnResume = el("ls-btn-resume");
  const btnStop = el("ls-btn-stop");
  const tradesBody = el("ls-trades-body");
  const tradesEmpty = el("ls-trades-empty");
  const tradeCountEl = el("ls-trade-count");
  const symbolPnlBody = el("ls-symbol-pnl-body");
  const intervalPnlBody = el("ls-interval-pnl-body");
  const openBody = el("ls-open-body");
  const openCountEl = el("ls-open-count");
  const logBox = el("ls-log");
  const logConn = el("ls-log-conn");
  const logLevelSel = el("ls-log-level");
  const logAutoscroll = el("ls-log-autoscroll");
  const logClearBtn = el("ls-log-clear");

  const BADGE_CLASS = {
    idle:     "badge-info",
    pending:  "badge-info",
    running:  "badge-warning",
    paused:   "badge-ghost",
    stopping: "badge-ghost",
    stopped:  "badge-ghost",
    error:    "badge-error",
  };

  let currentStatus = initialStatus;
  let ws = null;
  let pollTimer = null;
  let minLevel = LEVEL_ORDER[logLevelSel.value] || LEVEL_ORDER.INFO;
  let logWasClearedOnce = false;
  const tradeStore = new Map();

  logLevelSel.addEventListener("change", () => {
    minLevel = LEVEL_ORDER[logLevelSel.value] || LEVEL_ORDER.INFO;
  });
  logClearBtn.addEventListener("click", () => { logBox.innerHTML = ""; });

  function getCookie(name) {
    const v = document.cookie.match("(^|;)\\s*" + name + "\\s*=\\s*([^;]+)");
    return v ? v.pop() : "";
  }

  function fmtPnl(val) {
    if (val === null || val === undefined) return "--";
    const n = parseFloat(val) || 0;
    const cls = n >= 0 ? "pnl-positive" : "pnl-negative";
    const sign = n >= 0 ? "+" : "";
    return `<span class="${cls}">${sign}${n.toFixed(2)}</span>`;
  }

  function tradeStoreKey(t) {
    if (t && t.order_id !== undefined && t.order_id !== null) return `oid-${t.order_id}`;
    return [
      t?.symbol || "NA",
      t?.entry_time || "",
      t?.exit_time || "",
      t?.entry_price ?? 0,
      t?.exit_price ?? 0,
      t?.quantity ?? 0,
    ].join("|");
  }

  function num(v) {
    const n = Number(v);
    return Number.isFinite(n) ? n : 0;
  }

  function setStatus(status) {
    currentStatus = status;
    statusBadge.textContent = status;
    statusBadge.className = `badge badge-sm ${BADGE_CLASS[status] || "badge-ghost"}`;

    const active = ACTIVE.has(status);
    progressPanel.classList.toggle("hidden", !active);
    controls.classList.toggle("hidden", !active);
    btnStop.disabled = status === "stopping";

    if (status === "paused") {
      btnPause.classList.add("hidden");
      btnResume.classList.remove("hidden");
    } else {
      btnPause.classList.remove("hidden");
      btnResume.classList.add("hidden");
    }
  }

  function applySession(session) {
    if (!session) return;
    setStatus(session.status);
    if (session.stopped_at) {
      const ts = el("ls-stopped-at");
      if (ts) ts.textContent = fmtTradeTime(session.stopped_at);
    }
    if (session.iterations != null) {
      const it = el("ls-iteration");
      if (it) it.textContent = session.iterations;
    }
    renderSummary(session.summary_json);
    renderMetrics(session.metrics_json);

    if (session.error_message) {
      errorPanel.classList.remove("hidden");
      errorText.textContent = session.error_message;
    }
  }

  function renderSummary(s) {
    if (!s) return;
    if (s.initial_capital !== undefined && s.initial_capital !== null) {
      el("ls-initial-capital").textContent = Number(s.initial_capital).toFixed(2);
    }
    if (s.final_capital !== undefined && s.final_capital !== null) {
      el("ls-final-capital").textContent = Number(s.final_capital).toFixed(2);
    }
    if (s.total_pnl !== undefined && s.total_pnl !== null) {
      el("ls-total-pnl").innerHTML = fmtPnl(s.total_pnl);
    }
    if (s.returns_pct !== undefined && s.returns_pct !== null) {
      const ret = Number(s.returns_pct);
      el("ls-return-pct").innerHTML =
        `<span class="${ret >= 0 ? 'pnl-positive' : 'pnl-negative'}">${ret.toFixed(2)}%</span>`;
    }
  }

  function renderMetrics(m) {
    if (!m) return;
    el("ls-m-total-trades").textContent = m.total_trades ?? 0;
    el("ls-m-win-rate").textContent = m.win_rate !== undefined ? `${m.win_rate}%` : "--";
    el("ls-m-pf").textContent = m.profit_factor ?? "--";
    el("ls-m-avg-win").textContent = m.avg_win ?? "--";
    el("ls-m-avg-loss").textContent = m.avg_loss ?? "--";
    el("ls-m-max-win").textContent = m.max_win ?? "--";
    el("ls-m-max-loss").textContent = m.max_loss ?? "--";
    el("ls-m-expectancy").textContent = m.expectancy ?? "--";
    el("ls-m-wins").textContent = m.winning_trades ?? 0;
    el("ls-m-losses").textContent = m.losing_trades ?? 0;
  }

  // ─── Candlestick chart grid ─────────────────────────────
  const gridEl = el("ls-chart-grid");
  const pickerHost = el("ls-layout-picker");

  const SYMBOLS = (() => {
    try {
      const node = el("ls-symbols-data");
      const arr = node ? JSON.parse(node.textContent) : [];
      return Array.isArray(arr) ? arr : [];
    } catch { return []; }
  })();

  const barsBySymbol = new Map();
  const barIndexBySymbol = new Map();
  const tradeMarkersBySymbol = new Map();
  const tradeOrderIds = new Set();
  const openEntryMarkers = new Map();
  const slRecoveryMarkers = new Map();      // symbol -> Map<key, marker>
  const slRecoverySeen = new Set();         // dedupe key "symbol|time|reset_no"
  const seededSymbols = new Set();

  let cells = [];
  let currentLayout = (window.ChartLayouts && window.ChartLayouts.findLayout("1")) || null;

  // ── IST (Asia/Kolkata) formatters for the chart axis + crosshair ───
  const IST_TZ = "Asia/Kolkata";
  const istTime = new Intl.DateTimeFormat("en-GB", {
    timeZone: IST_TZ, hour: "2-digit", minute: "2-digit", hour12: false,
  });
  const istTimeSec = new Intl.DateTimeFormat("en-GB", {
    timeZone: IST_TZ, hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false,
  });
  const istDay = new Intl.DateTimeFormat("en-GB", {
    timeZone: IST_TZ, day: "2-digit", month: "short",
  });
  const istMonth = new Intl.DateTimeFormat("en-GB", {
    timeZone: IST_TZ, month: "short",
  });
  const istYear = new Intl.DateTimeFormat("en-GB", {
    timeZone: IST_TZ, year: "numeric",
  });
  const istDateTime = new Intl.DateTimeFormat("en-GB", {
    timeZone: IST_TZ, day: "2-digit", month: "short",
    hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false,
  });
  const istIntervalDate = new Intl.DateTimeFormat("en-GB", {
    timeZone: IST_TZ, day: "2-digit", month: "short",
  });
  const istIntervalTime = new Intl.DateTimeFormat("en-GB", {
    timeZone: IST_TZ, hour: "2-digit", minute: "2-digit", hour12: false,
  });

  function tickFormatterIST(time, tickMarkType) {
    const d = new Date(Number(time) * 1000);
    const TM = LightweightCharts.TickMarkType || {};
    if (tickMarkType === TM.Year) return istYear.format(d);
    if (tickMarkType === TM.Month) return istMonth.format(d);
    if (tickMarkType === TM.DayOfMonth) return istDay.format(d);
    if (tickMarkType === TM.TimeWithSeconds) return istTimeSec.format(d);
    return istTime.format(d);
  }

  function crosshairFormatterIST(time) {
    return `${istDateTime.format(new Date(Number(time) * 1000))} IST`;
  }

  function format30MinInterval(bucketSec) {
    const start = new Date(bucketSec * 1000);
    const end = new Date((bucketSec + 1800) * 1000);
    return `${istIntervalDate.format(start)} ${istIntervalTime.format(start)}-${istIntervalTime.format(end)} IST`;
  }

  function syncTradeStore(rows) {
    if (!Array.isArray(rows)) return;
    for (const t of rows) {
      tradeStore.set(tradeStoreKey(t), t);
    }
  }

  function loadInitialTrades() {
    const node = document.getElementById("ls-initial-trades-data");
    if (!node) return;
    try {
      const rows = JSON.parse(node.textContent);
      syncTradeStore(rows);
      renderBreakdowns();
    } catch (_) { /* ignore malformed seed data */ }
  }

  function renderBreakdowns() {
    if (!symbolPnlBody || !intervalPnlBody) return;

    const bySymbol = new Map();
    const byIntervalSymbol = new Map();

    for (const t of tradeStore.values()) {
      const symbol = t.symbol || "--";
      const gross = num(t.pnl);
      const charges = num(t.total_charges);
      const net = t.net_profit !== undefined && t.net_profit !== null
        ? num(t.net_profit)
        : (gross - charges);

      let symRow = bySymbol.get(symbol);
      if (!symRow) {
        symRow = { symbol, trades: 0, gross: 0, charges: 0, net: 0 };
        bySymbol.set(symbol, symRow);
      }
      symRow.trades += 1;
      symRow.gross += gross;
      symRow.charges += charges;
      symRow.net += net;

      const ts = tsFromIso(t.exit_time || t.entry_time);
      if (ts === null) continue;
      const bucket = Math.floor(ts / 1800) * 1800;
      const intervalKey = `${bucket}|${symbol}`;
      let intervalRow = byIntervalSymbol.get(intervalKey);
      if (!intervalRow) {
        intervalRow = { bucket, symbol, trades: 0, net: 0 };
        byIntervalSymbol.set(intervalKey, intervalRow);
      }
      intervalRow.trades += 1;
      intervalRow.net += net;
    }

    const symbolRows = Array.from(bySymbol.values()).sort((a, b) => b.net - a.net);
    if (!symbolRows.length) {
      symbolPnlBody.innerHTML = '<tr id="ls-symbol-pnl-empty"><td colspan="5" class="text-center py-6 opacity-40">Waiting for trades...</td></tr>';
    } else {
      symbolPnlBody.innerHTML = symbolRows.map((row) => {
        const grossClass = row.gross >= 0 ? "pnl-positive" : "pnl-negative";
        const netClass = row.net >= 0 ? "pnl-positive" : "pnl-negative";
        return `
        <tr>
          <td class="text-xs">${row.symbol}</td>
          <td class="text-right font-mono">${row.trades}</td>
          <td class="text-right font-mono ${grossClass}">${row.gross >= 0 ? "+" : ""}${row.gross.toFixed(2)}</td>
          <td class="text-right font-mono">${row.charges.toFixed(2)}</td>
          <td class="text-right font-mono ${netClass}">${row.net >= 0 ? "+" : ""}${row.net.toFixed(2)}</td>
        </tr>`;
      }).join("");
    }

    const intervalRows = Array.from(byIntervalSymbol.values()).sort((a, b) => {
      if (a.bucket !== b.bucket) return b.bucket - a.bucket;
      return b.net - a.net;
    });
    if (!intervalRows.length) {
      intervalPnlBody.innerHTML = '<tr id="ls-interval-pnl-empty"><td colspan="4" class="text-center py-6 opacity-40">Waiting for trades...</td></tr>';
    } else {
      intervalPnlBody.innerHTML = intervalRows.map((row) => {
        const cls = row.net >= 0 ? "pnl-positive" : "pnl-negative";
        return `
        <tr>
          <td class="text-xs whitespace-nowrap">${format30MinInterval(row.bucket)}</td>
          <td class="text-xs">${row.symbol}</td>
          <td class="text-right font-mono">${row.trades}</td>
          <td class="text-right font-mono ${cls}">${row.net >= 0 ? "+" : ""}${row.net.toFixed(2)}</td>
        </tr>`;
      }).join("");
    }
  }

  function chartOptions() {
    return {
      layout: {
        background: { type: "solid", color: "transparent" },
        textColor: "#9ca3af",
        fontSize: 11,
      },
      grid: {
        vertLines: { color: "rgba(148,163,184,0.08)" },
        horzLines: { color: "rgba(148,163,184,0.08)" },
      },
      localization: { timeFormatter: crosshairFormatterIST },
      rightPriceScale: { borderColor: "rgba(148,163,184,0.2)" },
      timeScale: {
        borderColor: "rgba(148,163,184,0.2)",
        timeVisible: true,
        secondsVisible: false,
        tickMarkFormatter: tickFormatterIST,
      },
      crosshair: { mode: LightweightCharts.CrosshairMode.Normal },
      autoSize: true,
    };
  }

  function cellsForSymbol(symbol) {
    if (!symbol) return [];
    const out = [];
    for (const c of cells) if (c.activeSymbol === symbol) out.push(c);
    return out;
  }

  function fillLegend(cell, bar) {
    if (!cell || !cell.legend || !bar) return;
    const set = (k, v) => {
      const node = cell.legend.querySelector(`[data-f="${k}"]`);
      if (node) node.textContent = v;
    };
    set("o", Number(bar.open).toFixed(2));
    set("h", Number(bar.high).toFixed(2));
    set("l", Number(bar.low).toFixed(2));
    set("c", Number(bar.close).toFixed(2));
    set("v", bar.volume != null ? Math.round(bar.volume).toString() : "--");
  }

  function buildMarkers(symbol) {
    const trades = tradeMarkersBySymbol.get(symbol) || [];
    const opens = openEntryMarkers.get(symbol);
    const recoveries = slRecoveryMarkers.get(symbol);
    let all = trades.slice();
    if (opens) all = all.concat(Array.from(opens.values()));
    if (recoveries) all = all.concat(Array.from(recoveries.values()));
    all.sort((a, b) => a.time - b.time);
    return all;
  }

  function ingestRecoveryEvents(symbol, events, isLongHint) {
    if (!symbol || !Array.isArray(events) || !events.length) return false;
    let map = slRecoveryMarkers.get(symbol);
    if (!map) { map = new Map(); slRecoveryMarkers.set(symbol, map); }
    let touched = false;
    for (const ev of events) {
      const ts = tsFromIso(ev && ev.time);
      if (ts == null) continue;
      const resetNo = Number(ev.reset_no || 0);
      const key = `${ts}|${resetNo}`;
      const seenKey = `${symbol}|${key}`;
      if (slRecoverySeen.has(seenKey)) continue;
      slRecoverySeen.add(seenKey);
      const isLong = (ev.position_type || isLongHint || "").toString().toUpperCase() === "LONG";
      const breachPrice = Number(ev.price || 0);
      const stopPrice = Number(ev.stop_price || 0);
      const obs = Number(ev.observe_seconds || 0);
      const maxResets = Number(ev.max_resets || 0);
      const text = `SL OBSERVE ${resetNo}/${maxResets || "?"} @ ₹${breachPrice.toFixed(2)} (SL ₹${stopPrice.toFixed(2)}, ${obs.toFixed(0)}s)`;
      map.set(key, {
        time: ts,
        position: isLong ? "belowBar" : "aboveBar",
        color: "#a855f7",
        shape: "circle",
        text,
      });
      touched = true;
    }
    return touched;
  }

  function syncRecoveryFromOpen(positions) {
    if (!Array.isArray(positions)) return;
    const touched = new Set();
    for (const p of positions) {
      if (!p || !p.symbol) continue;
      const events = p.sl_recovery_events;
      if (!Array.isArray(events) || !events.length) continue;
      const isLong = (p.type || "").toUpperCase() === "LONG";
      if (ingestRecoveryEvents(p.symbol, events, isLong ? "LONG" : "SHORT")) {
        touched.add(p.symbol);
      }
    }
    for (const sym of touched) {
      const markers = buildMarkers(sym);
      for (const c of cellsForSymbol(sym)) c.series.setMarkers(markers);
    }
  }

  function syncRecoveryFromTrades(trades) {
    if (!Array.isArray(trades) || !trades.length) return;
    const touched = new Set();
    for (const t of trades) {
      if (!t || !t.symbol) continue;
      const events = t.sl_recovery_events;
      if (!Array.isArray(events) || !events.length) continue;
      if (ingestRecoveryEvents(t.symbol, events, t.trade_type)) {
        touched.add(t.symbol);
      }
    }
    for (const sym of touched) {
      const markers = buildMarkers(sym);
      for (const c of cellsForSymbol(sym)) c.series.setMarkers(markers);
    }
  }

  function redrawCell(cell) {
    if (!cell || !cell.series) return;
    const bars = cell.activeSymbol ? (barsBySymbol.get(cell.activeSymbol) || []) : [];
    cell.series.setData(bars);
    cell.series.setMarkers(buildMarkers(cell.activeSymbol));
    if (cell.barsLabel) cell.barsLabel.textContent = `${bars.length} bars`;
    if (bars.length) {
      fillLegend(cell, bars[bars.length - 1]);
      cell.chart.timeScale().scrollToRealTime();
    }
  }

  function createCell(id, initialSymbol, area) {
    const wrap = document.createElement("div");
    wrap.className = "flex flex-col border border-base-300 rounded bg-base-300/40 overflow-hidden min-h-0";
    wrap.dataset.cellId = id;
    wrap.style.gridArea = area;

    const header = document.createElement("div");
    header.className = "flex items-center gap-2 px-2 py-1.5 border-b border-base-300 flex-wrap";

    const sel = document.createElement("select");
    sel.className = "select select-xs select-bordered flex-1 min-w-24 max-w-56";
    for (const s of SYMBOLS) {
      const opt = document.createElement("option");
      opt.value = s; opt.textContent = s;
      if (s === initialSymbol) opt.selected = true;
      sel.appendChild(opt);
    }

    const barsLabel = document.createElement("span");
    barsLabel.className = "text-[10px] opacity-50 font-mono whitespace-nowrap";
    barsLabel.textContent = "0 bars";

    const legend = document.createElement("div");
    legend.className = "flex items-center gap-2 text-[10px] font-mono opacity-80 ml-auto";
    legend.innerHTML = `
      <span>O <span data-f="o">--</span></span>
      <span>H <span data-f="h">--</span></span>
      <span>L <span data-f="l">--</span></span>
      <span>C <span data-f="c">--</span></span>`;

    header.appendChild(sel);
    header.appendChild(barsLabel);
    header.appendChild(legend);

    const chartDiv = document.createElement("div");
    chartDiv.className = "w-full flex-1 min-h-0";

    wrap.appendChild(header);
    wrap.appendChild(chartDiv);
    gridEl.appendChild(wrap);

    const chart = LightweightCharts.createChart(chartDiv, chartOptions());
    const series = chart.addCandlestickSeries({
      upColor: "#10b981",
      downColor: "#ef4444",
      borderUpColor: "#10b981",
      borderDownColor: "#ef4444",
      wickUpColor: "#10b981",
      wickDownColor: "#ef4444",
    });

    const cell = {
      id, wrap, sel, barsLabel, legend, chartDiv, chart, series,
      activeSymbol: initialSymbol || null,
    };

    chart.subscribeCrosshairMove(param => {
      let bar = null;
      if (param && param.seriesData && param.seriesData.size) {
        bar = param.seriesData.get(series) || null;
      }
      if (!bar) {
        const arr = barsBySymbol.get(cell.activeSymbol) || [];
        bar = arr[arr.length - 1] || null;
      }
      fillLegend(cell, bar);
    });

    sel.addEventListener("change", () => {
      cell.activeSymbol = sel.value || null;
      if (cell.activeSymbol) seedCachedBars(cell.activeSymbol);
      redrawCell(cell);
    });

    return cell;
  }

  function destroyCells() {
    for (const c of cells) {
      try { c.chart.remove(); } catch (_) { /* ignore */ }
    }
    cells = [];
    if (gridEl) gridEl.innerHTML = "";
  }

  function setLayout(layout) {
    if (!gridEl || typeof LightweightCharts === "undefined") return;
    if (!layout && window.ChartLayouts) layout = window.ChartLayouts.findLayout("1");
    if (!layout) return;
    currentLayout = layout;
    destroyCells();

    const style = window.ChartLayouts.gridStyle(layout);
    gridEl.style.display = "grid";
    gridEl.style.gridTemplateAreas = style.gridTemplateAreas;
    gridEl.style.gridTemplateColumns = style.gridTemplateColumns;
    gridEl.style.gridTemplateRows = style.gridTemplateRows;

    for (let i = 0; i < layout.count; i++) {
      const sym = SYMBOLS.length ? SYMBOLS[i % SYMBOLS.length] : null;
      cells.push(createCell(i, sym, window.ChartLayouts.cellArea(i)));
    }

    const seen = new Set();
    for (const c of cells) {
      if (c.activeSymbol && !seen.has(c.activeSymbol)) {
        seen.add(c.activeSymbol);
        seedCachedBars(c.activeSymbol);
      }
      redrawCell(c);
    }
  }

  if (pickerHost && window.ChartLayouts) {
    window.ChartLayouts.mountPicker(pickerHost, "1", setLayout);
  }

  async function seedCachedBars(symbol) {
    if (!symbol || seededSymbols.has(symbol)) return;
    seededSymbols.add(symbol);
    try {
      const url = `/api/live/sessions/${sessionId}/bars/?symbol=${encodeURIComponent(symbol)}`;
      const resp = await fetch(url);
      if (!resp.ok) return;
      const data = await resp.json();
      if (!data || !Array.isArray(data.bars) || !data.bars.length) return;

      let arr = barsBySymbol.get(symbol);
      let idx = barIndexBySymbol.get(symbol);
      if (!arr) { arr = []; barsBySymbol.set(symbol, arr); }
      if (!idx) { idx = new Map(); barIndexBySymbol.set(symbol, idx); }

      for (const bar of data.bars) {
        const t = Number(bar.time);
        if (!Number.isFinite(t) || idx.has(t)) continue;
        const rec = {
          time: t,
          open: bar.open, high: bar.high, low: bar.low,
          close: bar.close, volume: bar.volume,
        };
        idx.set(t, rec);
        arr.push(rec);
      }
      arr.sort((a, b) => a.time - b.time);

      for (const c of cellsForSymbol(symbol)) redrawCell(c);
    } catch (_) { /* ignore */ }
  }

  function ingestBars(barsBySym) {
    if (!barsBySym) return;
    for (const [sym, list] of Object.entries(barsBySym)) {
      if (!Array.isArray(list) || !list.length) continue;
      let arr = barsBySymbol.get(sym);
      let idx = barIndexBySymbol.get(sym);
      if (!arr) { arr = []; barsBySymbol.set(sym, arr); }
      if (!idx) { idx = new Map(); barIndexBySymbol.set(sym, idx); }

      const live = cellsForSymbol(sym);

      for (const bar of list) {
        const t = Number(bar.time);
        if (!Number.isFinite(t)) continue;
        const existing = idx.get(t);
        if (existing) {
          existing.open = bar.open;
          existing.high = bar.high;
          existing.low = bar.low;
          existing.close = bar.close;
          existing.volume = bar.volume;
          for (const c of live) c.series.update(existing);
          continue;
        }
        const rec = {
          time: t,
          open: bar.open, high: bar.high, low: bar.low,
          close: bar.close, volume: bar.volume,
        };
        if (arr.length && t < arr[arr.length - 1].time) {
          let i = arr.length - 1;
          while (i >= 0 && arr[i].time > t) i--;
          arr.splice(i + 1, 0, rec);
        } else {
          arr.push(rec);
        }
        idx.set(t, rec);
        for (const c of live) c.series.update(rec);
      }

      if (live.length) {
        const last = arr[arr.length - 1];
        for (const c of live) {
          if (c.barsLabel) c.barsLabel.textContent = `${arr.length} bars`;
          fillLegend(c, last);
        }
      }
    }
  }

  function tsFromIso(iso) {
    if (!iso) return null;
    const d = new Date(iso);
    if (isNaN(d.getTime())) return null;
    return Math.floor(d.getTime() / 1000);
  }

  function addTradeMarkers(trades) {
    if (!Array.isArray(trades) || !trades.length) return;
    const touched = new Set();
    for (const t of trades) {
      const sym = t.symbol;
      if (!sym) continue;

      const oid = t.order_id;
      if (oid != null) {
        if (tradeOrderIds.has(oid)) continue;
        tradeOrderIds.add(oid);
      }

      touched.add(sym);
      let list = tradeMarkersBySymbol.get(sym);
      if (!list) { list = []; tradeMarkersBySymbol.set(sym, list); }

      const isLong = (t.trade_type || "").toUpperCase() === "LONG";
      const entryTs = tsFromIso(t.entry_time);
      const exitTs = tsFromIso(t.exit_time);

      if (entryTs != null) {
        list.push({
          time: entryTs,
          position: isLong ? "belowBar" : "aboveBar",
          color: "#3b82f6",
          shape: isLong ? "arrowUp" : "arrowDown",
          text: `${isLong ? "BUY" : "SELL"} ${Number(t.entry_price).toFixed(2)}`,
        });
      }
      if (exitTs != null) {
        const pnl = Number(t.pnl || 0);
        list.push({
          time: exitTs,
          position: isLong ? "aboveBar" : "belowBar",
          color: pnl >= 0 ? "#10b981" : "#ef4444",
          shape: isLong ? "arrowDown" : "arrowUp",
          text: `EXIT ${Number(t.exit_price).toFixed(2)} (${pnl >= 0 ? "+" : ""}${pnl.toFixed(2)})`,
        });
      }

      const openMap = openEntryMarkers.get(sym);
      if (openMap && oid != null) openMap.delete(oid);
    }
    for (const sym of touched) {
      const markers = buildMarkers(sym);
      for (const c of cellsForSymbol(sym)) c.series.setMarkers(markers);
    }
  }

  function syncOpenEntryMarkers(positions) {
    if (!Array.isArray(positions)) return;
    const seenPerSym = new Map();
    const touched = new Set();
    for (const p of positions) {
      const sym = p.symbol;
      if (!sym) continue;
      const ts = tsFromIso(p.entry_time);
      if (ts == null || p.order_id == null) continue;
      touched.add(sym);

      let symMap = openEntryMarkers.get(sym);
      if (!symMap) { symMap = new Map(); openEntryMarkers.set(sym, symMap); }

      const isLong = (p.type || "").toUpperCase() === "LONG";
      symMap.set(p.order_id, {
        time: ts,
        position: isLong ? "belowBar" : "aboveBar",
        color: "#f59e0b",
        shape: isLong ? "arrowUp" : "arrowDown",
        text: `OPEN ${isLong ? "LONG" : "SHORT"} ${Number(p.entry_price).toFixed(2)}`,
      });

      let set = seenPerSym.get(sym);
      if (!set) { set = new Set(); seenPerSym.set(sym, set); }
      set.add(p.order_id);
    }

    for (const [sym, symMap] of openEntryMarkers) {
      const seen = seenPerSym.get(sym);
      if (!seen) continue;
      for (const oid of Array.from(symMap.keys())) {
        if (!seen.has(oid)) {
          symMap.delete(oid);
          touched.add(sym);
        }
      }
    }

    for (const sym of touched) {
      const markers = buildMarkers(sym);
      for (const c of cellsForSymbol(sym)) c.series.setMarkers(markers);
    }
  }

  // ─── Symbol ticks ───────────────────────────────────────
  const symbolTicks = el("ls-symbol-ticks");
  const symbolRowCache = new Map();
  if (symbolTicks) {
    symbolTicks.querySelectorAll("[data-symbol]").forEach(row => {
      symbolRowCache.set(row.dataset.symbol, {
        row,
        time: row.querySelector('[data-field="time"]'),
        price: row.querySelector('[data-field="price"]'),
        signal: row.querySelector('[data-field="signal"]'),
      });
    });
  }
  const barTimeEl = el("ls-bar-time");
  const iterationEl = el("ls-iteration");

  const SIGNAL_BADGE = {
    BUY: "badge-success",
    SELL: "badge-error",
    HOLD: "badge-ghost",
  };

  function updateSymbolTicks(latest, barTime) {
    if (Array.isArray(latest)) {
      for (const t of latest) {
        const cell = symbolRowCache.get(t.symbol);
        if (!cell) continue;
        if (cell.price) cell.price.textContent = Number(t.price || 0).toFixed(2);
        if (cell.time) cell.time.textContent = fmtTradeTime(t.time);
        if (cell.signal) {
          const sig = (t.signal || "HOLD").toUpperCase();
          cell.signal.textContent = sig;
          cell.signal.className = `badge ${SIGNAL_BADGE[sig] || "badge-ghost"} badge-xs`;
        }
      }
    }
    if (barTimeEl) {
      barTimeEl.textContent = barTime ? `bar ${fmtTradeTime(barTime)}` : "";
    }
  }

  function updateFromPayload(msg) {
    progressPanel.classList.remove("hidden");
    const runPnl = Number(msg.running_pnl ?? msg.total_pnl ?? 0);
    progressMsg.textContent = `iter ${msg.iteration || 0} · running PnL ${runPnl.toFixed(2)}`;
    if (iterationEl) iterationEl.textContent = msg.iteration ?? "--";

    updateSymbolTicks(msg.latest_results, msg.bar_time);

    if (msg.bars) ingestBars(msg.bars);

    renderSummary(msg.summary);
    renderMetrics(msg.metrics);

    if (!msg.summary) el("ls-total-pnl").innerHTML = fmtPnl(runPnl);
    if (!msg.metrics) el("ls-m-total-trades").textContent = msg.trade_count ?? 0;
    tradeCountEl.textContent = msg.trade_count ?? 0;

    const open = msg.open_positions || [];
    openCountEl.textContent = open.length;
    syncOpenEntryMarkers(open);
    syncRecoveryFromOpen(open);
    if (open.length > 0) {
      openBody.innerHTML = open.map(p => {
        const unreal = Number(p.unrealized_pnl || 0);
        const pct = Number(p.unrealized_pct || 0);
        const cls = unreal >= 0 ? "pnl-positive" : "pnl-negative";
        const typeCls = p.type === "LONG" ? "signal-buy" : "signal-sell";
        return `
        <tr>
          <td class="text-xs">${p.symbol}</td>
          <td><span class="${typeCls} text-xs">${p.type}</span></td>
          <td class="text-xs opacity-70 whitespace-nowrap">${fmtTradeTime(p.entry_time)}</td>
          <td class="font-mono text-xs">${parseFloat(p.entry_price).toFixed(2)}</td>
          <td class="font-mono text-xs">${parseFloat(p.ltp ?? p.entry_price).toFixed(2)}</td>
          <td class="font-mono text-xs">${p.quantity}</td>
          <td class="font-mono text-xs ${cls}">${unreal >= 0 ? "+" : ""}${unreal.toFixed(2)}</td>
          <td class="font-mono text-xs ${cls}">${pct >= 0 ? "+" : ""}${pct.toFixed(2)}%</td>
        </tr>`;
      }).join("");
    } else {
      openBody.innerHTML = '<tr><td colspan="8" class="text-center py-6 opacity-30">None</td></tr>';
    }

    if (msg.new_trades && msg.new_trades.length) {
      appendTrades(msg.new_trades);
      addTradeMarkers(msg.new_trades);
      syncRecoveryFromTrades(msg.new_trades);
    }
  }

  function fmtTradeTime(iso) {
    if (!iso) return "--";
    const d = new Date(iso);
    if (isNaN(d.getTime())) return "--";
    const parts = new Intl.DateTimeFormat("en-GB", {
      timeZone: IST_TZ,
      month: "short",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
      hour12: false,
    }).formatToParts(d);
    const byType = Object.fromEntries(parts.map((p) => [p.type, p.value]));
    return `${byType.month || "---"} ${byType.day || "--"} ${byType.hour || "--"}:${byType.minute || "--"}:${byType.second || "--"} IST`;
  }

  function appendTrades(rows) {
    if (!Array.isArray(rows) || !rows.length) return;
    syncTradeStore(rows);

    if (tradesEmpty) {
      tradesEmpty.remove();
    }
    const existing = new Set(
      Array.from(tradesBody.querySelectorAll("tr[data-order-id]"))
        .map(tr => tr.dataset.orderId)
    );
    for (const t of rows) {
      const id = String(t.order_id ?? tradeStoreKey(t));
      if (existing.has(id)) continue;
      existing.add(id);
      const pnlCls = t.pnl >= 0 ? "pnl-positive" : "pnl-negative";
      const retCls = t.return_pct >= 0 ? "pnl-positive" : "pnl-negative";
      const typeCls = t.trade_type === "LONG" ? "signal-buy" : "signal-sell";
      const modeBadge = t.is_paper
        ? '<span class="badge badge-warning badge-xs">PAPER</span>'
        : '<span class="badge badge-ghost badge-xs">REAL</span>';

      const resets = Number(t.sl_recovery_resets || 0);
      const recoveryCell = resets > 0
        ? `<span class="badge badge-warning badge-xs">${resets}</span>`
        : `<span class="opacity-30">0</span>`;

      const tr = document.createElement("tr");
      tr.dataset.orderId = id;
      tr.innerHTML = `
        <td class="font-mono">${t.order_id}</td>
        <td class="text-xs">${t.symbol}</td>
        <td><span class="${typeCls} text-xs">${t.trade_type}</span></td>
        <td class="text-xs opacity-70 whitespace-nowrap">${fmtTradeTime(t.entry_time)}</td>
        <td class="font-mono text-xs">${Number(t.entry_price).toFixed(2)}</td>
        <td class="text-xs opacity-70 whitespace-nowrap">${fmtTradeTime(t.exit_time)}</td>
        <td class="font-mono text-xs">${Number(t.exit_price).toFixed(2)}</td>
        <td class="font-mono">${t.quantity}</td>
        <td class="font-mono text-xs ${pnlCls}">${t.pnl >= 0 ? "+" : ""}${Number(t.pnl).toFixed(2)}</td>
        <td class="font-mono text-xs ${retCls}">${Number(t.return_pct).toFixed(2)}%</td>
        <td>${modeBadge}</td>
        <td class="text-xs opacity-60">${t.duration || ""}</td>
        <td class="font-mono text-xs">${recoveryCell}</td>
        <td class="text-xs max-w-32 truncate opacity-60" title="${t.exit_reason || ""}">${t.exit_reason || ""}</td>`;
      tradesBody.appendChild(tr);
    }
    tradeCountEl.textContent = tradesBody.querySelectorAll("tr[data-order-id]").length;
    renderBreakdowns();
  }

  // ─── Log panel ──────────────────────────────────────────
  function appendLogs(entries) {
    if (!entries || !entries.length) return;

    if (!logWasClearedOnce) {
      logBox.innerHTML = "";
      logWasClearedOnce = true;
    }

    const frag = document.createDocumentFragment();
    let added = 0;
    for (const entry of entries) {
      const level = entry.level || "INFO";
      if ((LEVEL_ORDER[level] || 0) < minLevel) continue;
      const line = document.createElement("div");
      line.className = LEVEL_CLASS[level] || "";
      line.textContent = entry.message || "";
      frag.appendChild(line);
      added++;
    }
    if (!added) return;
    logBox.appendChild(frag);

    while (logBox.childElementCount > MAX_LOG_LINES) {
      logBox.firstChild.remove();
    }
    if (logAutoscroll.checked) {
      logBox.scrollTop = logBox.scrollHeight;
    }
  }

  // ─── Controls ───────────────────────────────────────────
  btnPause.addEventListener("click", () => sendControl("pause"));
  btnResume.addEventListener("click", () => sendControl("resume"));
  btnStop.addEventListener("click", () => {
    if (!confirm("Stop this live session? Already collected trades are preserved.")) return;
    sendControl("stop");
  });

  async function sendControl(action) {
    try {
      const resp = await fetch(`/api/live/${action}/${sessionId}/`, {
        method: "POST",
        headers: { "X-CSRFToken": getCookie("csrftoken") },
      });
      if (!resp.ok) throw new Error(await resp.text());
    } catch (err) {
      alert(`${action} failed: ${err.message}`);
    }
  }

  // ─── WS ─────────────────────────────────────────────────
  function connectWS() {
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    ws = new WebSocket(`${proto}//${location.host}/ws/live/${sessionId}/`);

    ws.onopen = () => {
      logConn.textContent = "connected";
      logConn.className = "badge badge-success badge-xs";
    };
    ws.onclose = () => {
      logConn.textContent = "offline";
      logConn.className = "badge badge-ghost badge-xs";
    };
    ws.onmessage = (evt) => {
      const msg = JSON.parse(evt.data);
      handleMessage(msg);
    };
  }

  function handleMessage(msg) {
    switch (msg.type) {
      case "status":
        if (msg.status) setStatus(msg.status);
        if (msg.message) progressMsg.textContent = msg.message;
        break;
      case "update":
      case "progress":
        updateFromPayload(msg);
        break;
      case "log":
        appendLogs([msg]);
        break;
      case "logs":
        appendLogs(msg.entries || []);
        break;
      case "completed":
      case "stopped":
        setStatus(msg.status || "stopped");
        renderSummary(msg.summary);
        renderMetrics(msg.metrics);
        refreshFromApi();
        stopPolling();
        break;
      case "error":
        errorPanel.classList.remove("hidden");
        errorText.textContent = msg.message || "Session failed";
        setStatus("error");
        stopPolling();
        break;
    }
  }

  // ─── Polling fallback ───────────────────────────────────
  async function refreshFromApi() {
    try {
      const resp = await fetch(`/api/live/sessions/${sessionId}/`);
      if (!resp.ok) return;
      const data = await resp.json();
      applySession(data.session);
      if (Array.isArray(data.trades)) {
        syncTradeStore(data.trades);
        renderBreakdowns();
        if (data.trades.length) {
          appendTrades(data.trades);
          addTradeMarkers(data.trades);
          syncRecoveryFromTrades(data.trades);
        }
      }
    } catch (_) { /* ignore */ }
  }

  function startPolling() {
    stopPolling();
    pollTimer = setInterval(refreshFromApi, 5000);
  }
  function stopPolling() {
    if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
  }

  // ─── Init ───────────────────────────────────────────────
  setStatus(initialStatus);
  setLayout(currentLayout);
  loadInitialTrades();
  refreshFromApi();
  connectWS();
  if (ACTIVE.has(initialStatus)) startPolling();
})();
