/* MARTA Logger Audit & Analytics — Client (Dark Mode) */
(() => {
  "use strict";

  const THEME = {
    vp: "#5c8d89",
    tu: "#6b84a8",
    ref: "#a38452",
    pass: "#6ca17e",
    warn: "#b59257",
    orange: "#ad7c5a",
    fail: "#b86b6b",
    info: "#7890b0",
    purple: "#827396",
    slate: "#5f6673",
    mutedDot: "#7d8594",
    grid: "#232832",
    axisLine: "#343b48",
    axisText: "#8c94a3",
    labelText: "#e2e5ea",
    dotStroke: "#0e1014",
    mapGrid: "#1e222b",
  };

  function badgeTextColor(hex) {
    const clean = String(hex || "").trim().replace("#", "");
    if (!/^[0-9a-fA-F]{6}$/.test(clean)) return "#e2e5ea";
    const r = parseInt(clean.slice(0, 2), 16);
    const g = parseInt(clean.slice(2, 4), 16);
    const b = parseInt(clean.slice(4, 6), 16);
    const luminance = (0.299 * r + 0.587 * g + 0.114 * b) / 255;
    return luminance > 0.62 ? "#111317" : "#e2e5ea";
  }

  const state = {
    overview: null,
    activeTab: "overview",
    windowPolls: 60,
    autoRefreshSec: 10,
    countdownSec: 10,
    timerId: null,
    refreshing: false,
    ledgerFeed: "vehicle_positions",
    mapColorMode: "speed",
    routeSort: { key: "vp_buses", dir: "desc" },
    routeFilter: "",
    explorerFeed: "vehicle_positions",
    explorerFile: null,
    logLevel: "ALL",
    logQuery: "",
  };

  // --- Utilities ---
  const $ = (id) => document.getElementById(id);

  function escapeHtml(val) {
    return String(val ?? "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;")
      .replaceAll("'", "&#39;");
  }

  function fmtBytes(n) {
    if (n == null || Number.isNaN(n)) return "—";
    let v = Number(n);
    const units = ["B", "KB", "MB", "GB", "TB"];
    let i = 0;
    while (v >= 1024 && i < units.length - 1) {
      v /= 1024;
      i += 1;
    }
    return `${v.toFixed(i === 0 ? 0 : 2)} ${units[i]}`;
  }

  function fmtNum(n, dec = 0) {
    if (n == null || Number.isNaN(Number(n))) return "—";
    return Number(n).toLocaleString(undefined, {
      minimumFractionDigits: dec,
      maximumFractionDigits: dec,
    });
  }

  function fmtDelay(sec) {
    if (sec == null || Number.isNaN(Number(sec))) return "—";
    const s = Math.round(Number(sec));
    const sign = s > 0 ? "+" : s < 0 ? "−" : "";
    const abs = Math.abs(s);
    if (abs < 60) return `${sign}${abs}s`;
    if (abs >= 3600) {
      const h = Math.floor(abs / 3600);
      const m = Math.floor((abs % 3600) / 60);
      return `${sign}${h}h ${String(m).padStart(2, "0")}m`;
    }
    const m = Math.floor(abs / 60);
    const r = abs % 60;
    return `${sign}${m}m ${String(r).padStart(2, "0")}s`;
  }

  function fmtShortTime(iso) {
    if (!iso) return "—";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return iso;
    return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
  }

  function fmtEpochUtc(epoch) {
    if (!epoch || Number(epoch) <= 0) return "—";
    const d = new Date(Number(epoch) * 1000);
    return d.toISOString().replace(".000Z", "Z");
  }

  function statusClass(status) {
    if (status === "pass" || status === "healthy") return "status-pass";
    if (status === "warn") return "status-warn";
    if (status === "fail" || status === "critical") return "status-fail";
    return "status-info";
  }

  function statusLabel(status) {
    if (status === "pass") return "PASS";
    if (status === "warn") return "WARN";
    if (status === "fail") return "FAIL";
    return String(status || "—").toUpperCase();
  }

  // --- SVG Chart Builders ---
  function renderLineChart(containerId, series, opts = {}) {
    const el = $(containerId);
    if (!el) return;
    const nonEmpty = series.filter((s) => s.points && s.points.length > 0);
    if (!nonEmpty.length) {
      el.innerHTML = `<div class="empty-state">Not enough data yet for this chart.</div>`;
      return;
    }

    const W = 580;
    const H = opts.height || 215;
    const pad = { top: 18, right: 26, bottom: 30, left: 52 };
    const iw = W - pad.left - pad.right;
    const ih = H - pad.top - pad.bottom;

    const allX = nonEmpty.flatMap((s) => s.points.map((p) => p.x));
    const allY = nonEmpty.flatMap((s) => s.points.map((p) => p.y));
    if (opts.refLine != null) allY.push(opts.refLine);

    const minX = Math.min(...allX);
    const maxX = Math.max(...allX);
    let minY = opts.minY != null ? opts.minY : Math.min(...allY);
    let maxY = Math.max(...allY);
    if (minY === maxY) {
      minY = Math.max(0, minY - 1);
      maxY = maxY + 1;
    } else {
      const span = maxY - minY;
      if (opts.minY == null) minY = minY - span * 0.1;
      maxY = maxY + span * 0.12;
    }

    const sx = (x) => pad.left + (maxX === minX ? iw / 2 : ((x - minX) / (maxX - minX)) * iw);
    const sy = (y) => pad.top + ih - ((y - minY) / (maxY - minY)) * ih;

    const gridLines = [];
    const ticks = 4;
    for (let i = 0; i <= ticks; i += 1) {
      const yVal = minY + ((maxY - minY) * i) / ticks;
      const yPos = sy(yVal);
      gridLines.push(
        `<line x1="${pad.left}" y1="${yPos.toFixed(1)}" x2="${W - pad.right}" y2="${yPos.toFixed(1)}" stroke="${THEME.grid}" stroke-dasharray="3 3" />`,
        `<text x="${pad.left - 8}" y="${(yPos + 3.5).toFixed(1)}" text-anchor="end" font-size="10.5" fill="${THEME.axisText}">${escapeHtml(opts.yFmt ? opts.yFmt(yVal) : yVal.toFixed(0))}</text>`
      );
    }

    const xTicks = [minX, (minX + maxX) / 2, maxX];
    const xLabels = xTicks
      .filter((v, idx, arr) => idx === 0 || Math.abs(v - arr[idx - 1]) > 1)
      .map((xVal, idx, arr) => {
        const xp = sx(xVal);
        const anchor = idx === 0 && arr.length > 1 ? "start" : idx === arr.length - 1 && arr.length > 1 ? "end" : "middle";
        const label = opts.xFmt ? opts.xFmt(xVal) : String(Math.round(xVal));
        return `<text x="${xp.toFixed(1)}" y="${H - 8}" text-anchor="${anchor}" font-size="10.5" fill="${THEME.axisText}">${escapeHtml(label)}</text>`;
      });

    let refSvg = "";
    if (opts.refLine != null) {
      const ry = sy(opts.refLine);
      refSvg = `<line x1="${pad.left}" y1="${ry.toFixed(1)}" x2="${W - pad.right}" y2="${ry.toFixed(1)}" stroke="${THEME.ref}" stroke-width="1.5" stroke-dasharray="5 4" opacity="0.9" />`;
    }

    const paths = nonEmpty.map((s) => {
      const d = s.points
        .map((p, idx) => `${idx === 0 ? "M" : "L"}${sx(p.x).toFixed(1)},${sy(p.y).toFixed(1)}`)
        .join(" ");
      const dots =
        s.points.length <= 75
          ? s.points
              .map(
                (p) =>
                  `<circle cx="${sx(p.x).toFixed(1)}" cy="${sy(p.y).toFixed(1)}" r="2.6" fill="${s.color}" stroke="${THEME.dotStroke}" stroke-width="0.9"><title>${escapeHtml(s.name)}: ${escapeHtml(opts.yFmt ? opts.yFmt(p.y) : p.y)} @ ${escapeHtml(opts.xFmt ? opts.xFmt(p.x) : p.x)}</title></circle>`
              )
              .join("")
          : "";
      return `<path d="${d}" fill="none" stroke="${s.color}" stroke-width="2" stroke-linejoin="round" stroke-linecap="round" />${dots}`;
    });

    el.innerHTML = `<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="${escapeHtml(opts.ariaLabel || "Chart")}">${gridLines.join("")}${refSvg}${paths.join("")}${xLabels.join("")}</svg>`;
  }

  function renderHistogram(containerId, values, opts = {}) {
    const el = $(containerId);
    if (!el) return;
    if (!values || !values.length) {
      el.innerHTML = `<div class="empty-state">Need at least 2 polls to calculate interval histogram.</div>`;
      return;
    }

    const bins = [
      { label: "<28s", test: (v) => v < 28, count: 0, color: THEME.info },
      { label: "28–29s", test: (v) => v >= 28 && v < 29.5, count: 0, color: THEME.vp },
      { label: "29.5–30.5s", test: (v) => v >= 29.5 && v <= 30.5, count: 0, color: THEME.pass },
      { label: "30.5–32s", test: (v) => v > 30.5 && v <= 32, count: 0, color: THEME.vp },
      { label: "32–45s", test: (v) => v > 32 && v <= 45, count: 0, color: THEME.warn },
      { label: ">45s gap", test: (v) => v > 45, count: 0, color: THEME.fail },
    ];
    for (const v of values) {
      const b = bins.find((x) => x.test(v));
      if (b) b.count += 1;
    }

    const maxC = Math.max(1, ...bins.map((b) => b.count));
    const W = 580;
    const H = 215;
    const pad = { top: 20, right: 14, bottom: 38, left: 38 };
    const iw = W - pad.left - pad.right;
    const ih = H - pad.top - pad.bottom;
    const bw = iw / bins.length;

    const bars = bins
      .map((b, i) => {
        const bh = (b.count / maxC) * ih;
        const x = pad.left + i * bw + 8;
        const w = Math.max(12, bw - 16);
        const y = pad.top + ih - bh;
        return `
          <rect x="${x.toFixed(1)}" y="${y.toFixed(1)}" width="${w.toFixed(1)}" height="${bh.toFixed(1)}" rx="7" fill="${b.color}" opacity="0.88">
            <title>${escapeHtml(b.label)}: ${b.count} polls</title>
          </rect>
          <text x="${(x + w / 2).toFixed(1)}" y="${Math.max(13, y - 5).toFixed(1)}" text-anchor="middle" font-size="11" font-weight="700" fill="${THEME.labelText}">${b.count}</text>
          <text x="${(x + w / 2).toFixed(1)}" y="${H - 14}" text-anchor="middle" font-size="10.2" fill="${THEME.axisText}">${escapeHtml(b.label)}</text>
        `;
      })
      .join("");

    const baseLine = `<line x1="${pad.left}" y1="${pad.top + ih}" x2="${W - pad.right}" y2="${pad.top + ih}" stroke="${THEME.axisLine}" />`;
    el.innerHTML = `<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="Poll interval histogram">${baseLine}${bars}</svg>`;
  }

  // --- Rendering ---
  function renderOverview(data) {
    const v = data.verdict;
    const card = $("verdictCard");
    card.className = `glass-card verdict-card ${v.level}`;
    $("verdictBadge").textContent = v.level === "healthy" ? "OK" : v.level === "warn" ? "WARN" : "FAIL";
    $("verdictTitle").textContent = v.label;
    $("verdictSummary").textContent = v.summary;
    $("lastUpdated").textContent = fmtShortTime(data.generated_at_utc);
    $("checksScore").textContent = `${v.score_pass} / ${v.score_total}`;

    // KPI Grid
    const vp = data.feeds.vehicle_positions;
    const tu = data.feeds.trip_updates;
    const fs = data.fleet.summary;
    const st = data.storage;
    const ds = fs.delay_stats;
    const err24 = data.logs.counts_24h.ERROR;

    const kpis = [
      {
        label: "Saved Snapshots",
        value: fmtNum(vp.total_files + tu.total_files),
        sub: `VP ${fmtNum(vp.total_files)} · TU ${fmtNum(tu.total_files)} (${fmtNum(vp.today_files + tu.today_files)} UTC today)`,
        pct: Math.min(100, ((vp.today_files) / Math.max(1, vp.expected_per_day)) * 100),
      },
      {
        label: "Latest Poll Age",
        value: vp.latest_age_sec != null ? `${Math.round(vp.latest_age_sec)}s` : "—",
        sub: `TU ${tu.latest_age_sec != null ? Math.round(tu.latest_age_sec) + "s" : "—"} · Target ≤ 30s`,
        pct: vp.latest_age_sec != null ? Math.max(6, 100 - Math.min(100, (vp.latest_age_sec / 90) * 100)) : 0,
      },
      {
        label: "Live Active Buses",
        value: fmtNum(fs.active_buses),
        sub: `${fmtNum(fs.moving_buses)} moving · ${fmtNum(fs.active_routes_vp)} routes`,
      },
      {
        label: "Active Trip Updates",
        value: fmtNum(fs.active_trips),
        sub: `${fmtNum(fs.active_routes_tu)} routes in latest TU feed`,
      },
      {
        label: "Median Arrival Delay",
        value: ds.median_sec != null ? fmtDelay(ds.median_sec) : "—",
        sub: `P90 ${fmtDelay(ds.p90_sec)} · ${fmtNum(ds.count)} trips`,
      },
      {
        label: "24h Logger Errors",
        value: fmtNum(err24),
        sub: `${fmtNum(data.logs.counts_24h.WARNING)} warnings · ${fmtNum(data.logs.stale_warnings_24h)} stale`,
      },
      {
        label: "Data Folder Size",
        value: fmtBytes(st.data_bytes),
        sub: `Proj. ${fmtBytes(st.projected_daily_bytes)}/day`,
      },
      {
        label: "Free Disk Runway",
        value: `${fmtNum(st.free_gb, 1)} GB`,
        sub: st.runway_days != null ? `≈ ${fmtNum(st.runway_days, 2)} days left at current rate` : "Calculating…",
        pct: Math.min(100, (st.free_gb / Math.max(1, st.total_gb)) * 100),
      },
    ];

    $("kpiGrid").innerHTML = kpis
      .map(
        (k) => `
      <div class="glass-card kpi-card">
        <span class="kpi-label">${escapeHtml(k.label)}</span>
        <strong class="kpi-value">${escapeHtml(k.value)}</strong>
        <span class="kpi-sub">${escapeHtml(k.sub)}</span>
        ${k.pct != null ? `<div class="kpi-bar neu-inset"><i style="width:${k.pct.toFixed(1)}%"></i></div>` : ""}
      </div>`
      )
      .join("");

    // 7-Point Verification Matrix
    $("matrixSummaryChip").textContent = `${v.score_pass} pass · ${v.score_warn} warn · ${v.score_fail} fail`;
    $("checksGrid").innerHTML = data.checks
      .map(
        (c) => `
      <div class="check-item ${escapeHtml(c.status)}">
        <div class="check-top">
          <span class="check-title">${escapeHtml(c.title)}</span>
          <span class="status-pill ${statusClass(c.status)}">${statusLabel(c.status)}</span>
        </div>
        <div class="check-value">${escapeHtml(c.value)}</div>
        <div class="check-meta"><strong>Rule:</strong> ${escapeHtml(c.threshold)}<br/>${escapeHtml(c.detail)}</div>
      </div>`
      )
      .join("");

    // Consecutive VP Diff Proof
    const diff = data.vp_diff;
    if (!diff || diff.error) {
      $("diffStatusChip").textContent = "No diff";
      $("vpDiffBody").innerHTML = `<div class="empty-state">${escapeHtml(diff?.error || "Need at least 2 VP snapshots.")}</div>`;
    } else {
      const chip = $("diffStatusChip");
      chip.textContent = diff.hashes_identical ? "IDENTICAL HASH" : "HASH CHANGED ✓";
      chip.className = `chip ${diff.hashes_identical ? "status-warn" : "status-pass"}`;
      const moveRows = (diff.sample_movements || [])
        .slice(0, 6)
        .map(
          (m) => `<tr>
            <td><strong>#${escapeHtml(m.label)}</strong></td>
            <td>Rt ${escapeHtml(m.route_short)}</td>
            <td>${fmtNum(m.distance_m, 1)} m</td>
            <td>${fmtNum(m.speed_mph, 1)} mph</td>
            <td>${m.gps_delta_sec >= 0 ? "+" : ""}${escapeHtml(m.gps_delta_sec)}s</td>
          </tr>`
        )
        .join("");

      $("vpDiffBody").innerHTML = `
        <div class="kv-grid">
          <div class="kv-box neu-inset"><span>Buses Moved</span><strong>${diff.moved_vehicles} / ${diff.common_vehicles}</strong></div>
          <div class="kv-box neu-inset"><span>Header Δ</span><strong>+${diff.header_delta_sec}s</strong></div>
          <div class="kv-box neu-inset"><span>GPS Ts Changed</span><strong>${diff.vehicle_ts_changed}</strong></div>
          <div class="kv-box neu-inset"><span>Bytes Δ</span><strong>${diff.bytes_delta >= 0 ? "+" : ""}${diff.bytes_delta} B</strong></div>
          <div class="kv-box neu-inset"><span>Max Move</span><strong>${fmtNum(diff.max_move_m, 1)} m</strong></div>
          <div class="kv-box neu-inset"><span>Median Move</span><strong>${fmtNum(diff.median_move_m, 1)} m</strong></div>
        </div>
        <div class="hash-line neu-inset" style="margin-top:10px">
          <strong>Prev:</strong> ${escapeHtml(diff.prev_file)} · ${escapeHtml(diff.prev_sha256.slice(0, 20))}…<br/>
          <strong>Curr:</strong> ${escapeHtml(diff.curr_file)} · ${escapeHtml(diff.curr_sha256.slice(0, 20))}…
        </div>
        ${
          moveRows
            ? `<div class="table-wrap neu-inset" style="margin-top:10px; max-height:210px">
                <table>
                  <thead><tr><th>Bus</th><th>Route</th><th>Moved</th><th>Speed</th><th>GPS Δ</th></tr></thead>
                  <tbody>${moveRows}</tbody>
                </table>
              </div>`
            : ""
        }`;
    }

    // Process & Task Scheduler Card
    const proc = data.process;
    const task = proc.scheduled_task || {};
    const pChip = $("procStatusChip");
    if (proc.running === true) {
      pChip.textContent = "RUNNING";
      pChip.className = "chip status-pass";
    } else if (proc.running === false) {
      pChip.textContent = "STOPPED";
      pChip.className = "chip status-fail";
    } else {
      pChip.textContent = "UNKNOWN";
      pChip.className = "chip status-warn";
    }

    const procRows = (proc.processes || [])
      .map(
        (p) => `<tr>
          <td><strong>${escapeHtml(p.pid)}</strong></td>
          <td>${escapeHtml(p.ppid)}</td>
          <td>${escapeHtml(p.name)}</td>
          <td>${escapeHtml(p.started_at ? fmtShortTime(p.started_at) : "—")}</td>
        </tr>`
      )
      .join("");

    $("processBody").innerHTML = `
      <div class="kv-grid">
        <div class="kv-box neu-inset"><span>Process Query</span><strong>${proc.available ? `${(proc.processes || []).length} found` : "Unavailable"}</strong></div>
        <div class="kv-box neu-inset"><span>Task Scheduler</span><strong>${escapeHtml(task.state || "—")}</strong></div>
        <div class="kv-box neu-inset"><span>Poll Interval</span><strong>${escapeHtml(data.config.poll_interval_seconds)}s</strong></div>
        <div class="kv-box neu-inset"><span>Stale Threshold</span><strong>${escapeHtml(data.config.stale_feed_threshold_seconds)}s</strong></div>
      </div>
      <div class="hash-line neu-inset" style="margin-top:10px">
        <strong>Task check:</strong> ${escapeHtml(task.detail || "—")}
        ${proc.error ? `<br/><strong>Process query note:</strong> ${escapeHtml(proc.error)}` : ""}
      </div>
      ${
        procRows
          ? `<div class="table-wrap neu-inset" style="margin-top:10px; max-height:190px">
              <table>
                <thead><tr><th>PID</th><th>Parent</th><th>Binary</th><th>Started</th></tr></thead>
                <tbody>${procRows}</tbody>
              </table>
            </div>`
          : `<div class="empty-state" style="margin-top:8px">No matching marta_logger.py process visible.</div>`
      }
      <p class="muted" style="margin-top:10px">Project root: ${escapeHtml(data.config.project_root)}</p>`;

    // Overview Charts
    renderLineChart(
      "overviewIntervalChart",
      [
        {
          name: "VP interval",
          color: THEME.vp,
          points: vp.timeline.filter((r) => r.interval_sec != null).map((r) => ({ x: r.ts_epoch, y: r.interval_sec })),
        },
        {
          name: "TU interval",
          color: THEME.tu,
          points: tu.timeline.filter((r) => r.interval_sec != null).map((r) => ({ x: r.ts_epoch, y: r.interval_sec })),
        },
      ],
      {
        refLine: data.config.poll_interval_seconds,
        minY: 0,
        yFmt: (v) => `${v.toFixed(0)}s`,
        xFmt: (x) => new Date(x * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }),
        ariaLabel: "Poll interval timeline",
      }
    );

    renderLineChart(
      "overviewEntityChart",
      [
        {
          name: "VP buses",
          color: THEME.vp,
          points: vp.timeline.map((r) => ({ x: r.ts_epoch, y: r.entity_count })),
        },
        {
          name: "TU trips",
          color: THEME.tu,
          points: tu.timeline.map((r) => ({ x: r.ts_epoch, y: r.entity_count })),
        },
      ],
      {
        minY: 0,
        yFmt: (v) => `${v.toFixed(0)}`,
        xFmt: (x) => new Date(x * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }),
        ariaLabel: "Active entity counts per poll",
      }
    );

    $("footerConfig").textContent = `Audit window: last ${data.window} polls · Feeds: VP & TU every ${data.config.poll_interval_seconds}s · Generated ${data.generated_at_local}`;
  }

  function renderIntegrity(data) {
    const vp = data.feeds.vehicle_positions;
    const tu = data.feeds.trip_updates;

    const feedCards = [
      { title: "Vehicle Positions (vp_*.pb)", f: vp, accent: THEME.vp },
      { title: "Trip Updates (tu_*.pb)", f: tu, accent: THEME.tu },
    ]
      .map(({ title, f }) => {
        const c = f.cadence;
        const it = f.integrity;
        return `
        <div class="glass-card section-card">
          <div class="section-head">
            <div>
              <h3>${escapeHtml(title)}</h3>
              <p class="muted">${escapeHtml(f.url || "")}</p>
            </div>
            <span class="status-pill ${it.failed === 0 && !it.is_stale ? "status-pass" : "status-fail"}">
              ${it.failed === 0 && !it.is_stale ? "CLEAN" : "ISSUE"}
            </span>
          </div>
          <div class="kv-grid">
            <div class="kv-box neu-inset"><span>Total Files</span><strong>${fmtNum(f.total_files)}</strong></div>
            <div class="kv-box neu-inset"><span>Valid / Checked</span><strong>${it.parsed_ok} / ${it.checked}</strong></div>
            <div class="kv-box neu-inset"><span>Unique SHA-256</span><strong>${it.unique_hashes} / ${it.checked}</strong></div>
            <div class="kv-box neu-inset"><span>Header Δ Events</span><strong>${it.header_ts_changes}×</strong></div>
            <div class="kv-box neu-inset"><span>Min / Med / Max Gap</span><strong>${c.min_sec ?? "—"} / ${c.median_sec ?? "—"} / ${c.max_sec ?? "—"}s</strong></div>
            <div class="kv-box neu-inset"><span>Std Dev (Jitter)</span><strong>${c.std_sec != null ? c.std_sec + "s" : "—"}</strong></div>
            <div class="kv-box neu-inset"><span>Avg File Size</span><strong>${fmtBytes(f.avg_size_bytes)}</strong></div>
            <div class="kv-box neu-inset"><span>Corrupt / .tmp</span><strong>${it.failed} / ${it.tmp_files}</strong></div>
          </div>
          <div class="hash-line neu-inset">
            Size range: ${fmtBytes(f.min_size_bytes)} – ${fmtBytes(f.max_size_bytes)} · Max unchanged header streak: ${it.max_header_unchanged_sec}s · Proj./day: ${fmtBytes(f.projected_bytes_per_day)}
          </div>
        </div>`;
      })
      .join("");
    $("feedIntegrityCards").innerHTML = feedCards;

    renderLineChart(
      "sizeDriftChart",
      [
        {
          name: "VP KB",
          color: THEME.vp,
          points: vp.timeline.map((r) => ({ x: r.ts_epoch, y: r.size_bytes / 1024 })),
        },
        {
          name: "TU KB",
          color: THEME.tu,
          points: tu.timeline.map((r) => ({ x: r.ts_epoch, y: r.size_bytes / 1024 })),
        },
      ],
      {
        minY: 0,
        yFmt: (v) => `${v.toFixed(0)}KB`,
        xFmt: (x) => new Date(x * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }),
        ariaLabel: "Snapshot file size drift",
      }
    );

    renderLineChart(
      "latencyChart",
      [
        {
          name: "VP lag (s)",
          color: THEME.vp,
          points: vp.timeline.filter((r) => r.latency_sec != null).map((r) => ({ x: r.ts_epoch, y: r.latency_sec })),
        },
        {
          name: "TU lag (s)",
          color: THEME.tu,
          points: tu.timeline.filter((r) => r.latency_sec != null).map((r) => ({ x: r.ts_epoch, y: r.latency_sec })),
        },
      ],
      {
        yFmt: (v) => `${v.toFixed(0)}s`,
        xFmt: (x) => new Date(x * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }),
        ariaLabel: "Feed latency timeline",
      }
    );

    const combinedIntervals = [
      ...(vp.cadence.intervals_window || []),
      ...(tu.cadence.intervals_window || []),
    ];
    $("histSummaryChip").textContent = `${combinedIntervals.length} intervals`;
    renderHistogram("intervalHistChart", combinedIntervals);

    const allGaps = [
      ...(vp.cadence.gaps || []).map((g) => ({ feed: "VP", ...g })),
      ...(tu.cadence.gaps || []).map((g) => ({ feed: "TU", ...g })),
    ].sort((a, b) => (b.to_ts || "").localeCompare(a.to_ts || ""));
    $("gapsChip").textContent = `${allGaps.length} total gap(s)`;

    if (!allGaps.length) {
      $("gapsTableWrap").innerHTML = `<div class="empty-state">Zero gaps &gt; ${escapeHtml(vp.cadence.gap_threshold_sec)}s detected across all saved snapshots.</div>`;
    } else {
      $("gapsTableWrap").innerHTML = `<table>
        <thead><tr><th>Feed</th><th>From</th><th>To</th><th>Gap</th><th>Missed ≈</th></tr></thead>
        <tbody>
          ${allGaps
            .map(
              (g) => `<tr>
              <td><span class="status-pill status-warn">${escapeHtml(g.feed)}</span></td>
              <td>${escapeHtml(fmtShortTime(g.from_ts))}</td>
              <td>${escapeHtml(fmtShortTime(g.to_ts))}</td>
              <td><strong>${escapeHtml(g.gap_sec)}s</strong></td>
              <td>${escapeHtml(g.missed_polls_est)}</td>
            </tr>`
            )
            .join("")}
        </tbody>
      </table>`;
    }

    renderLedgerTable(data);
  }

  function renderLedgerTable(data) {
    const f = data.feeds[state.ledgerFeed];
    const rows = [...(f.timeline || [])].reverse();
    if (!rows.length) {
      $("ledgerTableWrap").innerHTML = `<div class="empty-state">No snapshots found.</div>`;
      return;
    }
    $("ledgerTableWrap").innerHTML = `<table>
      <thead><tr><th>File</th><th>Saved (UTC)</th><th>Interval</th><th>Size</th><th>Entities</th><th>Header Ts</th><th>Lag</th><th>SHA-256 (12)</th><th>Status</th></tr></thead>
      <tbody>
        ${rows
          .map(
            (r) => `<tr>
            <td><strong>${escapeHtml(r.file)}</strong></td>
            <td class="mono">${escapeHtml(r.ts_utc)}</td>
            <td>${r.interval_sec != null ? `${r.interval_sec.toFixed(1)}s` : "—"}</td>
            <td>${fmtBytes(r.size_bytes)}</td>
            <td>${fmtNum(r.entity_count)}</td>
            <td class="mono">${escapeHtml(r.header_ts || "—")}</td>
            <td>${r.latency_sec != null ? `${r.latency_sec.toFixed(1)}s` : "—"}</td>
            <td class="mono">${escapeHtml(r.sha256_short)}</td>
            <td><span class="status-pill ${r.parse_ok ? "status-pass" : "status-fail"}">${r.parse_ok ? "VALID" : "CORRUPT"}</span></td>
          </tr>`
          )
          .join("")}
      </tbody>
    </table>`;
  }

  function renderFleet(data) {
    const fl = data.fleet;
    const s = fl.summary;
    const ds = s.delay_stats;

    const kpis = [
      { label: "Active Buses (VP)", value: fmtNum(s.active_buses), sub: `${fmtNum(s.moving_buses)} moving · ${fmtNum(s.stopped_buses)} stopped` },
      { label: "Active Trips (TU)", value: fmtNum(s.active_trips), sub: `Static zip: ${fl.static_file || "none"}` },
      { label: "Avg Fleet Speed", value: `${fmtNum(s.avg_speed_mph, 1)} mph`, sub: "From live GPS position.speed" },
      { label: "Avg Occupancy", value: s.avg_occupancy_pct != null ? `${fmtNum(s.avg_occupancy_pct, 1)}%` : "—", sub: "Reported occupancy_percentage" },
      { label: "Median GPS Age", value: s.median_gps_age_sec != null ? `${s.median_gps_age_sec}s` : "—", sub: `Max age: ${s.max_gps_age_sec ?? "—"}s` },
      { label: "Bunching Signals", value: fmtNum(s.bunching_pair_count), sub: "Same-route pairs < 400m straight-line" },
    ];
    $("fleetKpiGrid").innerHTML = kpis
      .map(
        (k) => `<div class="glass-card kpi-card">
          <span class="kpi-label">${escapeHtml(k.label)}</span>
          <strong class="kpi-value">${escapeHtml(k.value)}</strong>
          <span class="kpi-sub">${escapeHtml(k.sub)}</span>
        </div>`
      )
      .join("");

    renderFleetMap(fl.vehicles || []);

    // Delay distribution
    const b = ds.buckets || {};
    const totalD = Math.max(1, ds.count || 0);
    $("delaySummaryChip").textContent = ds.count
      ? `Med ${fmtDelay(ds.median_sec)} · P90 ${fmtDelay(ds.p90_sec)}`
      : "No delay data";
    const delayBars = [
      { label: "Early (< −2m)", val: b.early_gt_120 || 0, color: THEME.info },
      { label: "On time (±2m)", val: b.on_time || 0, color: THEME.pass },
      { label: "Late 2–5m", val: b.late_2_5 || 0, color: THEME.warn },
      { label: "Late 5–15m", val: b.late_5_15 || 0, color: THEME.orange },
      { label: "Severe (> 15m)", val: b.severe_gt_15 || 0, color: THEME.fail },
    ];
    $("delayDistWrap").innerHTML = `
      <div class="bar-list">
        ${delayBars
          .map((row) => {
            const pct = (row.val / totalD) * 100;
            return `<div class="bar-row">
              <span class="bar-label">${escapeHtml(row.label)}</span>
              <div class="bar-track neu-inset"><div class="bar-fill" style="width:${pct.toFixed(1)}%; background:${row.color}"></div></div>
              <span class="bar-val">${row.val} (${pct.toFixed(0)}%)</span>
            </div>`;
          })
          .join("")}
      </div>
      <div class="kv-grid" style="margin-top:12px">
        <div class="kv-box neu-inset"><span>Min / P10</span><strong>${fmtDelay(ds.min_sec)} / ${fmtDelay(ds.p10_sec)}</strong></div>
        <div class="kv-box neu-inset"><span>Mean</span><strong>${fmtDelay(ds.mean_sec)}</strong></div>
        <div class="kv-box neu-inset"><span>Max Delay</span><strong>${fmtDelay(ds.max_sec)}</strong></div>
      </div>`;

    // Occupancy & GPS freshness
    const occEntries = Object.entries(s.occupancy_counts || {}).sort((a, b2) => b2[1] - a[1]);
    const totalV = Math.max(1, s.active_buses || 0);
    const gpsB = s.gps_age_buckets || {};
    $("occGpsWrap").innerHTML = `
      <div class="bar-list">
        ${occEntries
          .map(([k, cnt]) => {
            const pct = (cnt / totalV) * 100;
            const pretty = k.replaceAll("_", " ").toLowerCase().replace(/\b\w/g, (m) => m.toUpperCase());
            return `<div class="bar-row">
              <span class="bar-label" title="${escapeHtml(pretty)}">${escapeHtml(pretty)}</span>
              <div class="bar-track neu-inset"><div class="bar-fill" style="width:${pct.toFixed(1)}%; background:${THEME.tu}"></div></div>
              <span class="bar-val">${cnt} (${pct.toFixed(0)}%)</span>
            </div>`;
          })
          .join("")}
      </div>
      <div class="kv-grid cols-4-tight" style="margin-top:12px">
        <div class="kv-box neu-inset"><span>GPS &lt; 30s</span><strong>${gpsB.under_30s || 0}</strong></div>
        <div class="kv-box neu-inset"><span>GPS 30–60s</span><strong>${gpsB.s_30_60 || 0}</strong></div>
        <div class="kv-box neu-inset"><span>GPS 60–120s</span><strong>${gpsB.s_60_120 || 0}</strong></div>
        <div class="kv-box neu-inset"><span>GPS &gt; 120s</span><strong>${gpsB.over_120s || 0}</strong></div>
      </div>`;

    // Bunching alerts
    const alerts = fl.bunching_alerts || [];
    $("bunchingChip").textContent = `${alerts.length} close pair(s)`;
    if (!alerts.length) {
      $("bunchingTableWrap").innerHTML = `<div class="empty-state">No same-route bus pairs within 400m straight-line in the latest snapshot.</div>`;
    } else {
      $("bunchingTableWrap").innerHTML = `<table>
        <thead><tr><th>Route</th><th>Bus A</th><th>Bus B</th><th>Distance</th><th>Midpoint (lat, lon)</th></tr></thead>
        <tbody>
          ${alerts
            .map(
              (a) => `<tr>
              <td><span class="route-badge" style="background:${escapeHtml(a.route_color)}; color:${badgeTextColor(a.route_color)}">${escapeHtml(a.route_short)}</span> ${escapeHtml(a.route_long)}</td>
              <td>#${escapeHtml(a.bus_a)}</td>
              <td>#${escapeHtml(a.bus_b)}</td>
              <td><span class="status-pill ${a.distance_m < 150 ? "status-fail" : "status-warn"}">${fmtNum(a.distance_m, 0)} m</span></td>
              <td class="mono">${a.lat}, ${a.lon}</td>
            </tr>`
            )
            .join("")}
        </tbody>
      </table>`;
    }

    renderRoutesTable(fl.routes || []);
  }

  function busColor(v, mode) {
    if (mode === "delay") {
      if (v.delay_sec == null) return THEME.mutedDot;
      if (v.delay_sec < -120) return THEME.info;
      if (v.delay_sec <= 120) return THEME.pass;
      if (v.delay_sec <= 300) return THEME.warn;
      if (v.delay_sec <= 900) return THEME.orange;
      return THEME.fail;
    }
    if (mode === "age") {
      if (v.gps_age_sec == null) return THEME.mutedDot;
      if (v.gps_age_sec < 30) return THEME.pass;
      if (v.gps_age_sec < 60) return THEME.warn;
      return THEME.fail;
    }
    // speed
    if (v.speed_mph < 1.5) return THEME.slate;
    if (v.speed_mph < 12) return THEME.warn;
    if (v.speed_mph < 25) return THEME.vp;
    return THEME.info;
  }

  function renderFleetMap(vehicles) {
    const wrap = $("fleetMapWrap");
    const tooltip = $("mapTooltip");
    const pts = vehicles.filter((v) => v.lat && v.lon && Math.abs(v.lat) > 1);
    if (!pts.length) {
      wrap.innerHTML = `<div class="empty-state">No vehicle coordinates in latest VP snapshot.</div>`;
      return;
    }

    const lats = pts.map((p) => p.lat);
    const lons = pts.map((p) => p.lon);
    const minLat = Math.min(...lats);
    const maxLat = Math.max(...lats);
    const minLon = Math.min(...lons);
    const maxLon = Math.max(...lons);

    const W = 620;
    const H = 360;
    const pad = 28;
    const iw = W - pad * 2;
    const ih = H - pad * 2;

    const lonSpan = Math.max(0.01, maxLon - minLon);
    const latSpan = Math.max(0.01, maxLat - minLat);
    // Preserve approximate aspect ratio around Atlanta (~33.75°N -> cos=0.831)
    const cosLat = Math.cos((((minLat + maxLat) / 2) * Math.PI) / 180);
    const scale = Math.min(iw / (lonSpan * cosLat), ih / latSpan);
    const cx = W / 2;
    const cy = H / 2;
    const midLon = (minLon + maxLon) / 2;
    const midLat = (minLat + maxLat) / 2;

    const px = (lon) => cx + (lon - midLon) * cosLat * scale;
    const py = (lat) => cy - (lat - midLat) * scale;

    const grid = [];
    for (let i = 0; i <= 4; i += 1) {
      const gx = pad + (iw * i) / 4;
      const gy = pad + (ih * i) / 4;
      grid.push(`<line x1="${gx}" y1="${pad}" x2="${gx}" y2="${H - pad}" stroke="${THEME.mapGrid}" />`);
      grid.push(`<line x1="${pad}" y1="${gy}" x2="${W - pad}" y2="${gy}" stroke="${THEME.mapGrid}" />`);
    }

    const dots = pts
      .map((v, idx) => {
        const x = px(v.lon).toFixed(1);
        const y = py(v.lat).toFixed(1);
        const col = busColor(v, state.mapColorMode);
        return `<circle class="bus-dot" data-idx="${idx}" cx="${x}" cy="${y}" r="5.5" fill="${col}" fill-opacity="0.92" stroke="${THEME.dotStroke}" stroke-width="1.4" />`;
      })
      .join("");

    wrap.innerHTML = `<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="Atlanta live bus coordinates">${grid.join("")}${dots}
      <text x="${pad}" y="${H - 8}" font-size="10" fill="${THEME.axisText}">${minLat.toFixed(3)}°N – ${maxLat.toFixed(3)}°N · ${minLon.toFixed(3)}°W – ${maxLon.toFixed(3)}°W</text>
      <text x="${W - pad}" y="${H - 8}" text-anchor="end" font-size="10" fill="${THEME.axisText}">${pts.length} buses plotted</text>
    </svg>`;

    const legendMap = {
      speed: [
        [THEME.slate, "Stopped (<1.5 mph)"],
        [THEME.warn, "Slow (1.5–12)"],
        [THEME.vp, "Moderate (12–25)"],
        [THEME.info, "Fast (>25 mph)"],
      ],
      delay: [
        [THEME.info, "Early (<-2m)"],
        [THEME.pass, "On time (±2m)"],
        [THEME.warn, "Late 2–5m"],
        [THEME.orange, "Late 5–15m"],
        [THEME.fail, "Severe (>15m)"],
        [THEME.mutedDot, "No TU match"],
      ],
      age: [
        [THEME.pass, "Fresh (<30s)"],
        [THEME.warn, "Aging (30–60s)"],
        [THEME.fail, "Stale (>60s)"],
      ],
    };
    $("mapLegend").innerHTML = legendMap[state.mapColorMode]
      .map(([c, l]) => `<span class="leg-item"><i class="dot" style="background:${c}"></i>${escapeHtml(l)}</span>`)
      .join("");

    wrap.querySelectorAll(".bus-dot").forEach((circle) => {
      circle.addEventListener("mouseenter", (e) => {
        const v = pts[Number(circle.dataset.idx)];
        circle.setAttribute("r", "8");
        tooltip.innerHTML = `
          <strong>Bus #${escapeHtml(v.label)} · Route ${escapeHtml(v.route_short)}</strong><br/>
          ${v.route_long ? `${escapeHtml(v.route_long)}<br/>` : ""}
          Speed: <strong>${v.speed_mph} mph</strong> · Bearing: ${v.bearing ?? "—"}°<br/>
          Delay: <strong>${fmtDelay(v.delay_sec)}</strong> · GPS Age: <strong>${v.gps_age_sec ?? "—"}s</strong><br/>
          Occupancy: ${escapeHtml(v.occupancy_status)}${v.occupancy_pct != null ? ` (${v.occupancy_pct}%)` : ""}<br/>
          Coords: ${v.lat}, ${v.lon}
        `;
        tooltip.classList.remove("hidden");
        tooltip.style.left = `${Math.min(window.innerWidth - 295, e.clientX + 14)}px`;
        tooltip.style.top = `${Math.max(12, e.clientY - 12)}px`;
      });
      circle.addEventListener("mousemove", (e) => {
        tooltip.style.left = `${Math.min(window.innerWidth - 295, e.clientX + 14)}px`;
        tooltip.style.top = `${Math.max(12, e.clientY - 12)}px`;
      });
      circle.addEventListener("mouseleave", () => {
        circle.setAttribute("r", "5.5");
        tooltip.classList.add("hidden");
      });
    });
  }

  function renderRoutesTable(routes) {
    const q = state.routeFilter.trim().toLowerCase();
    let filtered = routes.filter((r) => {
      if (!q) return true;
      return (
        String(r.route_short).toLowerCase().includes(q) ||
        String(r.route_long).toLowerCase().includes(q) ||
        String(r.route_id).toLowerCase().includes(q)
      );
    });

    const { key, dir } = state.routeSort;
    filtered = [...filtered].sort((a, b) => {
      const av = a[key] ?? -Infinity;
      const bv = b[key] ?? -Infinity;
      if (typeof av === "string" || typeof bv === "string") {
        return dir === "asc"
          ? String(av).localeCompare(String(bv), undefined, { numeric: true })
          : String(bv).localeCompare(String(av), undefined, { numeric: true });
      }
      return dir === "asc" ? av - bv : bv - av;
    });

    const cols = [
      ["route_short", "Route"],
      ["vp_buses", "VP Buses"],
      ["tu_trips", "TU Trips"],
      ["avg_speed_mph", "Avg Speed"],
      ["avg_occupancy_pct", "Avg Occ."],
      ["median_delay_sec", "Med Delay"],
      ["max_delay_sec", "Max Delay"],
      ["median_gps_age_sec", "GPS Age"],
      ["min_pair_m", "Closest Pair"],
    ];

    const arrow = (k) => (state.routeSort.key === k ? (state.routeSort.dir === "asc" ? " ▲" : " ▼") : "");
    $("routesTableWrap").innerHTML = `<table>
      <thead><tr>
        ${cols.map(([k, lbl]) => `<th class="sortable" data-sort="${k}">${lbl}${arrow(k)}</th>`).join("")}
      </tr></thead>
      <tbody>
        ${filtered
          .map(
            (r) => `<tr>
            <td><span class="route-badge" style="background:${escapeHtml(r.route_color)}; color:${badgeTextColor(r.route_color)}">${escapeHtml(r.route_short)}</span> <span style="margin-left:6px">${escapeHtml(r.route_long || r.route_id)}</span></td>
            <td><strong>${r.vp_buses}</strong></td>
            <td>${r.tu_trips}</td>
            <td>${r.avg_speed_mph != null ? `${r.avg_speed_mph} mph` : "—"}</td>
            <td>${r.avg_occupancy_pct != null ? `${r.avg_occupancy_pct}%` : "—"}</td>
            <td>${fmtDelay(r.median_delay_sec)}</td>
            <td>${fmtDelay(r.max_delay_sec)}</td>
            <td>${r.median_gps_age_sec != null ? `${r.median_gps_age_sec}s` : "—"}</td>
            <td>${r.min_pair_m != null ? `<span class="status-pill ${r.min_pair_m < 400 ? "status-warn" : "status-info"}">${fmtNum(r.min_pair_m, 0)}m</span>` : "—"}</td>
          </tr>`
          )
          .join("")}
      </tbody>
    </table>`;

    $("routesTableWrap").querySelectorAll("th.sortable").forEach((th) => {
      th.addEventListener("click", () => {
        const k = th.dataset.sort;
        if (state.routeSort.key === k) {
          state.routeSort.dir = state.routeSort.dir === "asc" ? "desc" : "asc";
        } else {
          state.routeSort.key = k;
          state.routeSort.dir = "desc";
        }
        renderRoutesTable(routes);
      });
    });
  }

  function renderStorageAndLogs(data) {
    const st = data.storage;
    const runway = $("runwayChip");
    runway.textContent = st.runway_days != null ? `≈ ${fmtNum(st.runway_days, 2)} days runway` : "—";
    runway.className = `chip ${statusClass(st.disk_status)}`;

    const dTotal = Math.max(1, st.data_bytes);
    const dirRows = [
      ["trip_updates", st.by_dir.trip_updates, THEME.tu],
      ["static", st.by_dir.static, THEME.purple],
      ["vehicle_positions", st.by_dir.vehicle_positions, THEME.vp],
      ["logs", st.by_dir.logs, THEME.warn],
    ];
    $("storageBody").innerHTML = `
      <div class="kv-grid">
        <div class="kv-box neu-inset"><span>Data Folder</span><strong>${fmtBytes(st.data_bytes)}</strong></div>
        <div class="kv-box neu-inset"><span>Project Total</span><strong>${fmtBytes(st.project_bytes)}</strong></div>
        <div class="kv-box neu-inset"><span>Projected / Day</span><strong>${fmtBytes(st.projected_daily_bytes)}</strong></div>
        <div class="kv-box neu-inset"><span>Projected / Month</span><strong>${fmtBytes(st.projected_monthly_bytes)}</strong></div>
        <div class="kv-box neu-inset"><span>Disk Free</span><strong>${fmtNum(st.free_gb, 2)} GB</strong></div>
        <div class="kv-box neu-inset"><span>Disk Used / Total</span><strong>${fmtNum(st.used_gb, 0)} / ${fmtNum(st.total_gb, 0)} GB</strong></div>
      </div>
      <div class="bar-list" style="margin-top:14px">
        ${dirRows
          .map(([name, bytes, color]) => {
            const pct = Math.min(100, (bytes / Math.max(dTotal, st.by_dir.logs)) * 100);
            return `<div class="bar-row">
              <span class="bar-label">${escapeHtml(name)}</span>
              <div class="bar-track neu-inset"><div class="bar-fill" style="width:${pct.toFixed(1)}%; background:${color}"></div></div>
              <span class="bar-val">${fmtBytes(bytes)}</span>
            </div>`;
          })
          .join("")}
      </div>`;

    const zips = data.static_archives || [];
    $("staticCountChip").textContent = `${zips.length} archive(s)`;
    if (!zips.length) {
      $("staticBody").innerHTML = `<div class="empty-state">No static GTFS zips found in data/static/.</div>`;
    } else {
      $("staticBody").innerHTML = zips
        .map(
          (z) => `
        <div class="check-item ${z.valid_zip ? "" : "fail"}" style="margin-bottom:10px">
          <div class="check-top">
            <span class="check-title">${escapeHtml(z.name)}</span>
            <span class="status-pill ${z.valid_zip ? "status-pass" : "status-fail"}">${z.valid_zip ? "VALID ZIP" : "INVALID"}</span>
          </div>
          <div class="check-meta">${fmtBytes(z.size_bytes)} · ${fmtNum(z.route_count)} routes · ${fmtNum(z.stop_count)} stops · Saved ${escapeHtml(z.mtime_utc)}</div>
          <div class="hash-line neu-inset">SHA-256: ${escapeHtml(z.sha256)}</div>
          <div class="check-meta">${(z.entries || []).map((e) => `${escapeHtml(e.name)} (${fmtBytes(e.size_bytes)})`).join(" · ")}</div>
        </div>`
        )
        .join("");
    }

    renderLogEntries(data.logs);
  }

  function renderLogEntries(logs) {
    $("logMetaLabel").textContent = `24h counts — INFO: ${logs.counts_24h.INFO} · WARN: ${logs.counts_24h.WARNING} · ERROR: ${logs.counts_24h.ERROR} · Heartbeats: ${logs.heartbeat_count_24h} · Total lines: ${logs.total_lines_scanned}`;
    const q = state.logQuery.trim().toLowerCase();
    const list = (logs.entries || []).filter((e) => {
      if (state.logLevel !== "ALL" && e.level !== state.logLevel) return false;
      if (q && !(`${e.ts} ${e.level} ${e.message}`.toLowerCase().includes(q))) return false;
      return true;
    });
    if (!list.length) {
      $("logConsole").innerHTML = `<div class="empty-state">No log lines match the current filter.</div>`;
      return;
    }
    $("logConsole").innerHTML = list
      .map(
        (e) => `<div class="log-line ${escapeHtml(e.level)} ${e.message.includes("HEARTBEAT") ? "heartbeat" : ""}">
          <span class="log-ts">${escapeHtml(e.ts || e.source)}</span>
          <span class="log-lvl">${escapeHtml(e.level)}</span>
          <span class="log-msg">${escapeHtml(e.message)}</span>
        </div>`
      )
      .join("");
  }

  // --- Snapshot Explorer (on-demand API) ---
  async function loadSnapshotList() {
    try {
      const resp = await fetch(`/api/snapshots?feed=${encodeURIComponent(state.explorerFeed)}&limit=80`);
      const data = await resp.json();
      if (!resp.ok) throw new Error(data.error || "Failed to list snapshots");
      $("explorerCountLabel").textContent = `${data.total_available} total saved · showing newest ${data.snapshots.length}`;

      if (!data.snapshots.length) {
        $("snapshotList").innerHTML = `<div class="empty-state">No snapshots yet.</div>`;
        return;
      }

      if (!state.explorerFile || !data.snapshots.some((s) => s.file === state.explorerFile)) {
        state.explorerFile = data.snapshots[0].file;
      }

      $("snapshotList").innerHTML = data.snapshots
        .map(
          (s) => `
        <button type="button" class="snap-row ${s.file === state.explorerFile ? "active" : ""}" data-file="${escapeHtml(s.file)}">
          <div class="snap-row-top">
            <span>${escapeHtml(s.file)}</span>
            <span class="status-pill ${s.parse_ok ? "status-pass" : "status-fail"}">${s.parse_ok ? "OK" : "ERR"}</span>
          </div>
          <div class="snap-row-sub">
            <span>${fmtBytes(s.size_bytes)} · ${s.entity_count} entities</span>
            <span>${escapeHtml(s.sha256_short)}</span>
          </div>
        </button>`
        )
        .join("");

      $("snapshotList").querySelectorAll(".snap-row").forEach((btn) => {
        btn.addEventListener("click", () => {
          state.explorerFile = btn.dataset.file;
          $("snapshotList").querySelectorAll(".snap-row").forEach((b) => b.classList.toggle("active", b === btn));
          loadSnapshotDetail(state.explorerFile);
        });
      });

      if (state.explorerFile) {
        await loadSnapshotDetail(state.explorerFile);
      }
    } catch (err) {
      $("snapshotList").innerHTML = `<div class="empty-state">${escapeHtml(err.message)}</div>`;
    }
  }

  async function loadSnapshotDetail(filename) {
    $("inspectorTitle").textContent = filename;
    $("inspectorSubtitle").textContent = "Parsing raw protobuf from disk…";
    try {
      const resp = await fetch(
        `/api/snapshot?feed=${encodeURIComponent(state.explorerFeed)}&file=${encodeURIComponent(filename)}`
      );
      const d = await resp.json();
      if (!resp.ok) throw new Error(d.error || "Failed to inspect snapshot");

      $("inspectorSubtitle").textContent = d.path;
      $("inspectorHashChip").textContent = `SHA-256: ${d.sha256.slice(0, 12)}…`;

      const diff = d.diff_vs_prev;
      const diffHtml = diff
        ? `<div class="kv-grid" style="margin-top:10px">
            <div class="kv-box span-2 neu-inset"><span>vs Previous</span><strong class="mono" style="font-size:0.8rem">${escapeHtml(diff.prev_file)}</strong></div>
            <div class="kv-box neu-inset"><span>Hash Unique?</span><strong>${diff.hashes_identical ? "NO (identical)" : "YES (changed)"}</strong></div>
            <div class="kv-box neu-inset"><span>Header Δ</span><strong>+${diff.header_delta_sec}s</strong></div>
            <div class="kv-box neu-inset"><span>Size Δ</span><strong>${diff.bytes_delta >= 0 ? "+" : ""}${diff.bytes_delta} B</strong></div>
            ${diff.moved_vehicles != null ? `<div class="kv-box neu-inset"><span>Buses Moved</span><strong>${diff.moved_vehicles} / ${diff.common_vehicles}</strong></div>` : ""}
          </div>`
        : "";

      const entityRows = (d.sample_entities || [])
        .map((e) => {
          if (e.type === "vehicle") {
            return `<tr>
              <td>#${escapeHtml(e.label)}</td>
              <td>Rt ${escapeHtml(e.route_short)}</td>
              <td>${e.lat}, ${e.lon}</td>
              <td>${e.speed_mph} mph</td>
              <td>${e.gps_age_sec ?? "—"}s</td>
              <td>${escapeHtml(e.occupancy_status)}${e.occupancy_pct != null ? ` (${e.occupancy_pct}%)` : ""}</td>
            </tr>`;
          }
          return `<tr>
            <td>${escapeHtml(e.trip_id)}</td>
            <td>Rt ${escapeHtml(e.route_short)}</td>
            <td>${escapeHtml(e.start_time || "—")}</td>
            <td>${escapeHtml(e.stop_updates)} stops</td>
            <td>${escapeHtml(e.first_stop_id || "—")}</td>
            <td>${fmtDelay(e.first_delay_sec)}</td>
          </tr>`;
        })
        .join("");

      const entHead =
        state.explorerFeed === "vehicle_positions"
          ? "<tr><th>Bus</th><th>Route</th><th>Lat, Lon</th><th>Speed</th><th>GPS Age</th><th>Occupancy</th></tr>"
          : "<tr><th>Trip ID</th><th>Route</th><th>Start Time</th><th>Updates</th><th>1st Stop</th><th>1st Delay</th></tr>";

      $("inspectorBody").innerHTML = `
        <div class="kv-grid">
          <div class="kv-box neu-inset"><span>GTFS-RT Version</span><strong>${escapeHtml(d.header.gtfs_realtime_version || "—")}</strong></div>
          <div class="kv-box neu-inset"><span>Incrementality</span><strong>${escapeHtml(d.header.incrementality)}</strong></div>
          <div class="kv-box neu-inset"><span>Header Time (UTC)</span><strong>${escapeHtml(d.header.timestamp_utc || "—")}</strong></div>
          <div class="kv-box neu-inset"><span>Entities / Size</span><strong>${d.entity_count} · ${fmtBytes(d.size_bytes)}</strong></div>
        </div>
        <div class="hash-line neu-inset" style="margin-top:10px"><strong>Full SHA-256:</strong> ${escapeHtml(d.sha256)}</div>
        ${diffHtml}
        <h4 style="margin:14px 0 8px; font-size:0.86rem">Parsed Entities (first ${d.sample_entities.length} of ${d.entity_count})</h4>
        <div class="table-wrap neu-inset" style="max-height:240px">
          <table><thead>${entHead}</thead><tbody>${entityRows}</tbody></table>
        </div>
        <h4 style="margin:14px 0 8px; font-size:0.86rem">Raw Protobuf First Entity Preview</h4>
        <div class="raw-box neu-inset">${escapeHtml(d.raw_preview_text || "(empty)")}</div>`;
    } catch (err) {
      $("inspectorBody").innerHTML = `<div class="empty-state">${escapeHtml(err.message)}</div>`;
    }
  }

  // --- Data Refresh Loop ---
  async function fetchOverview(retryAttempt = 0) {
    if (state.refreshing && retryAttempt === 0) return;
    state.refreshing = true;
    $("liveDot").classList.add("loading");
    $("refreshBtnLabel").textContent = "Verifying…";

    try {
      const resp = await fetch(`/api/overview?window=${state.windowPolls}`);
      const data = await resp.json();
      if (!resp.ok) throw new Error(data.error || `HTTP ${resp.status}`);
      state.overview = data;
      $("errorBanner").classList.add("hidden");

      renderOverview(data);
      renderIntegrity(data);
      renderFleet(data);
      renderStorageAndLogs(data);
      if (state.activeTab === "explorer") {
        await loadSnapshotList();
      }
    } catch (err) {
      if (retryAttempt < 1) {
        await new Promise((res) => setTimeout(res, 1200));
        return fetchOverview(retryAttempt + 1);
      }
      const banner = $("errorBanner");
      banner.textContent = `Dashboard verification error: ${err.message}`;
      banner.classList.remove("hidden");
    } finally {
      state.refreshing = false;
      state.countdownSec = state.autoRefreshSec;
      $("liveDot").classList.remove("loading");
      $("refreshBtnLabel").textContent = "Verify Now";
    }
  }

  function resetTimer() {
    if (state.timerId) clearInterval(state.timerId);
    state.countdownSec = state.autoRefreshSec;
    $("nextRefresh").textContent = state.autoRefreshSec > 0 ? `${state.countdownSec}s` : "Paused";
    if (state.autoRefreshSec <= 0) return;

    state.timerId = setInterval(() => {
      if (state.refreshing) return;
      state.countdownSec -= 1;
      if (state.countdownSec <= 0) {
        fetchOverview();
      } else {
        $("nextRefresh").textContent = `${state.countdownSec}s`;
      }
    }, 1000);
  }

  // --- Event Binding ---
  function bindEvents() {
    document.querySelectorAll(".tab-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        const target = btn.dataset.tab;
        state.activeTab = target;
        document.querySelectorAll(".tab-btn").forEach((b) => {
          const on = b === btn;
          b.classList.toggle("active", on);
          b.setAttribute("aria-selected", String(on));
        });
        document.querySelectorAll(".tab-panel").forEach((p) => {
          p.classList.toggle("active", p.id === `tab-${target}`);
        });
        if (target === "explorer") {
          loadSnapshotList();
        }
      });
    });

    $("windowSelect").addEventListener("change", (e) => {
      state.windowPolls = Number(e.target.value);
      fetchOverview();
    });

    $("refreshSelect").addEventListener("change", (e) => {
      state.autoRefreshSec = Number(e.target.value);
      resetTimer();
    });

    $("refreshBtn").addEventListener("click", () => {
      fetchOverview();
      resetTimer();
    });

    $("ledgerFeedToggle").querySelectorAll(".seg-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.ledgerFeed = btn.dataset.feed;
        $("ledgerFeedToggle").querySelectorAll(".seg-btn").forEach((b) => b.classList.toggle("active", b === btn));
        if (state.overview) renderLedgerTable(state.overview);
      });
    });

    $("mapColorToggle").querySelectorAll(".seg-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.mapColorMode = btn.dataset.mode;
        $("mapColorToggle").querySelectorAll(".seg-btn").forEach((b) => b.classList.toggle("active", b === btn));
        if (state.overview) renderFleetMap(state.overview.fleet.vehicles || []);
      });
    });

    $("routeSearch").addEventListener("input", (e) => {
      state.routeFilter = e.target.value;
      if (state.overview) renderRoutesTable(state.overview.fleet.routes || []);
    });

    $("explorerFeedToggle").querySelectorAll(".seg-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.explorerFeed = btn.dataset.feed;
        state.explorerFile = null;
        $("explorerFeedToggle").querySelectorAll(".seg-btn").forEach((b) => b.classList.toggle("active", b === btn));
        loadSnapshotList();
      });
    });

    $("logLevelToggle").querySelectorAll(".seg-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.logLevel = btn.dataset.level;
        $("logLevelToggle").querySelectorAll(".seg-btn").forEach((b) => b.classList.toggle("active", b === btn));
        if (state.overview) renderLogEntries(state.overview.logs);
      });
    });

    $("logSearch").addEventListener("input", (e) => {
      state.logQuery = e.target.value;
      if (state.overview) renderLogEntries(state.overview.logs);
    });
  }

  bindEvents();
  fetchOverview();
  resetTimer();
})();
