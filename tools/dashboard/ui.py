"""Self-contained dark engineering console HTML/CSS/JS for Stage 4.1 dashboard."""

from __future__ import annotations

import html
import re

_NONCE_RE = re.compile(r"^[A-Za-z0-9._+/=-]+$")


def dashboard_csp(nonce: str) -> str:
    if not nonce or not _NONCE_RE.fullmatch(nonce):
        raise ValueError("Invalid CSP nonce")
    return (
        f"default-src 'none'; "
        f"script-src 'nonce-{nonce}'; "
        f"style-src 'unsafe-inline'; "
        f"connect-src 'self'; "
        f"img-src 'self' data:; "
        f"base-uri 'none'; "
        f"form-action 'none'; "
        f"frame-ancestors 'none'"
    )


def render_dashboard_html(nonce: str, *, initial_mode: str = "DEMO") -> str:
    safe_nonce = html.escape(nonce, quote=True)
    safe_mode = "LIVE" if initial_mode.upper() == "LIVE" else "DEMO"
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>PocketCompute — Stage 4 Verification Dashboard</title>
  <style>
    :root {{
      --bg: #0b0f14;
      --panel: #121820;
      --panel-alt: #161e29;
      --border: #253040;
      --text: #e6edf3;
      --muted: #8b9bb0;
      --accent: #4c9aff;
      --ok: #3fb950;
      --ok-bg: #102618;
      --warn: #d29922;
      --warn-bg: #2a200d;
      --err: #f85149;
      --err-bg: #2f1414;
      --demo: #e3b341;
      --demo-bg: #2d230c;
      --win: #58a6ff;
      --and: #56d364;
      --dist: #bc8cff;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, system-ui, sans-serif;
      background: var(--bg);
      color: var(--text);
      font-size: 13px;
      line-height: 1.4;
    }}
    .wrap {{
      max-width: 1360px;
      margin: 0 auto;
      padding: 16px;
    }}
    header {{
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 12px;
      padding-bottom: 12px;
      border-bottom: 1px solid var(--border);
      margin-bottom: 12px;
    }}
    .title-block h1 {{
      margin: 0;
      font-size: 18px;
      font-weight: 700;
      letter-spacing: -0.01em;
    }}
    .title-block .sub {{
      color: var(--muted);
      font-size: 12px;
    }}
    .controls {{
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 8px;
    }}
    button, select {{
      background: var(--panel-alt);
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: 6px;
      padding: 6px 10px;
      font-size: 12px;
      font-weight: 600;
      cursor: pointer;
    }}
    button:hover {{ border-color: var(--muted); }}
    button.active {{
      background: #1d3557;
      border-color: var(--accent);
      color: #ffffff;
    }}
    .pill {{
      display: inline-block;
      padding: 2px 8px;
      border-radius: 999px;
      font-size: 11px;
      font-weight: 700;
      text-transform: uppercase;
      letter-spacing: 0.03em;
      border: 1px solid var(--border);
      background: var(--panel-alt);
      color: var(--muted);
    }}
    .pill.ok {{ background: var(--ok-bg); color: var(--ok); border-color: #235d31; }}
    .pill.warn {{ background: var(--warn-bg); color: var(--warn); border-color: #6e5219; }}
    .pill.err {{ background: var(--err-bg); color: var(--err); border-color: #6e2420; }}
    .pill.demo {{ background: var(--demo-bg); color: var(--demo); border-color: #7c5c19; }}
    .pill.info {{ background: #10243d; color: var(--accent); border-color: #254f85; }}
    .banner {{
      padding: 8px 12px;
      border-radius: 6px;
      margin-bottom: 12px;
      font-weight: 600;
      font-size: 12px;
      border: 1px solid var(--border);
    }}
    .banner.demo {{ background: var(--demo-bg); color: var(--demo); border-color: #7c5c19; }}
    .banner.live-ok {{ background: var(--ok-bg); color: var(--ok); border-color: #235d31; }}
    .banner.live-down {{ background: var(--err-bg); color: var(--err); border-color: #6e2420; }}
    .grid-2 {{
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 12px;
      margin-bottom: 12px;
    }}
    .grid-3 {{
      display: grid;
      grid-template-columns: repeat(3, minmax(0, 1fr));
      gap: 12px;
      margin-bottom: 12px;
    }}
    @media (max-width: 960px) {{
      .grid-2, .grid-3 {{ grid-template-columns: 1fr; }}
    }}
    .card {{
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 12px 14px;
      margin-bottom: 12px;
    }}
    .grid-2 .card, .grid-3 .card {{ margin-bottom: 0; }}
    .card-head {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 8px;
      margin-bottom: 8px;
    }}
    .card h2 {{
      margin: 0;
      font-size: 13px;
      font-weight: 700;
      color: #d6e0ea;
    }}
    .kv {{
      display: grid;
      grid-template-columns: 140px 1fr;
      gap: 4px 10px;
      font-size: 12px;
    }}
    .kv .k {{ color: var(--muted); }}
    .kv .v {{ color: var(--text); word-break: break-word; }}
    .mono {{ font-family: ui-monospace, SFMono-Regular, Consolas, monospace; font-size: 11px; }}
    .progress-track {{
      width: 100%;
      height: 10px;
      background: #1d2633;
      border-radius: 999px;
      overflow: hidden;
      margin: 8px 0;
      border: 1px solid var(--border);
    }}
    .progress-fill {{
      height: 100%;
      background: var(--accent);
    }}
    .metric-big {{
      font-size: 22px;
      font-weight: 700;
      margin: 2px 0 6px 0;
      font-variant-numeric: tabular-nums;
    }}
    .winner-box {{
      padding: 6px 10px;
      border-radius: 6px;
      background: var(--panel-alt);
      border: 1px solid var(--border);
      margin-bottom: 10px;
      font-size: 12px;
    }}
    table {{
      width: 100%;
      border-collapse: collapse;
      font-size: 12px;
    }}
    th, td {{
      padding: 6px 8px;
      text-align: left;
      border-bottom: 1px solid var(--border);
      vertical-align: top;
    }}
    th {{
      color: var(--muted);
      font-weight: 600;
      font-size: 11px;
      text-transform: uppercase;
    }}
    tr:last-child td {{ border-bottom: none; }}
    .svg-box {{
      width: 100%;
      background: #0e141b;
      border: 1px solid var(--border);
      border-radius: 6px;
      padding: 8px;
      margin-top: 8px;
    }}
    .note {{
      color: var(--muted);
      font-size: 11px;
      margin-top: 6px;
    }}
    .detail-box {{
      background: #0e141b;
      border: 1px solid var(--border);
      border-radius: 6px;
      padding: 10px;
      margin-top: 8px;
    }}
    .bar-row {{
      display: flex;
      align-items: center;
      gap: 10px;
      margin: 6px 0;
    }}
    .bar-label {{ width: 120px; color: var(--muted); font-size: 12px; }}
    .bar-track {{
      flex: 1;
      height: 18px;
      background: #1a2330;
      border-radius: 4px;
      overflow: hidden;
      display: flex;
    }}
    .bar-val {{ width: 90px; text-align: right; font-variant-numeric: tabular-nums; font-size: 12px; }}
    .legend {{
      display: flex;
      gap: 14px;
      font-size: 11px;
      color: var(--muted);
      margin-top: 6px;
    }}
    .dot {{
      display: inline-block;
      width: 9px;
      height: 9px;
      border-radius: 2px;
      margin-right: 4px;
    }}
  </style>
</head>
<body>
  <div class="wrap">
    <header>
      <div class="title-block">
        <h1>PocketCompute <span class="sub">Stage 4 Verification Dashboard</span></h1>
        <div class="sub">Temporary local development console &middot; Loopback only &middot; No credentials exposed to browser</div>
      </div>
      <div class="controls">
        <span id="mode-pill" class="pill demo">{safe_mode}</span>
        <span id="conn-pill" class="pill">Checking</span>
        <span id="refresh-status" class="sub">Idle</span>
        <button id="btn-demo" type="button">DEMO DATA</button>
        <button id="btn-live" type="button">LIVE DATA</button>
        <button id="btn-refresh" type="button">Refresh</button>
        <button id="btn-reset-demo" type="button">Reset Demo</button>
      </div>
    </header>

    <div id="mode-banner" class="banner demo">Loading dashboard...</div>

    <div class="grid-2">
      <section class="card" id="card-windows">
        <div class="card-head">
          <h2>Windows Worker</h2>
          <span id="win-conn" class="pill">unknown</span>
        </div>
        <div id="win-details" class="kv"></div>
      </section>
      <section class="card" id="card-android">
        <div class="card-head">
          <h2>Android Worker</h2>
          <span id="and-conn" class="pill">unknown</span>
        </div>
        <div id="and-details" class="kv"></div>
      </section>
    </div>

    <section class="card">
      <div class="card-head">
        <h2>Current Task</h2>
        <span id="task-status-pill" class="pill">unavailable</span>
      </div>
      <div id="task-progress-wrap"></div>
      <div id="task-details" class="kv"></div>
    </section>

    <section class="card">
      <div class="card-head">
        <h2>Three-Mode Benchmark Comparison (Mandelbrot Q28 CPU)</h2>
        <span class="sub" id="bench-scope-note">Identical dimensions, tiles, iterations &amp; SHA-256 checks</span>
      </div>
      <div id="winner-banner" class="winner-box">No benchmark comparison available yet.</div>
      <div class="grid-3" id="mode-cards"></div>
      <div class="svg-box" id="elapsed-chart"></div>
      <div class="note" id="bench-disclaimer"></div>
    </section>

    <div class="grid-2">
      <section class="card">
        <div class="card-head">
          <h2>Work Distribution</h2>
          <select id="run-select" aria-label="Select benchmark run"></select>
        </div>
        <div id="dist-chart"></div>
        <div class="detail-box" id="run-detail"></div>
      </section>

      <section class="card">
        <div class="card-head">
          <h2>Verification Summary</h2>
          <span class="sub">Actual evidence only</span>
        </div>
        <table>
          <thead><tr><th>Check</th><th>Status</th><th>Detail</th></tr></thead>
          <tbody id="verify-tbody"></tbody>
        </table>
      </section>
    </div>

    <section class="card">
      <div class="card-head">
        <h2>Event Log (Sanitized)</h2>
        <select id="event-filter" aria-label="Filter event severity">
          <option value="all">All severities</option>
          <option value="info">Info</option>
          <option value="warning">Warning</option>
          <option value="error">Error</option>
        </select>
      </div>
      <table>
        <thead><tr><th>Timestamp</th><th>Severity</th><th>Event</th><th>Message</th></tr></thead>
        <tbody id="events-tbody"></tbody>
      </table>
    </section>
  </div>

  <script nonce="{safe_nonce}">
    (function () {{
      "use strict";

      let activeMode = "{safe_mode}";
      let currentData = null;
      let selectedRunId = null;

      const modePill = document.getElementById("mode-pill");
      const connPill = document.getElementById("conn-pill");
      const refreshStatus = document.getElementById("refresh-status");
      const modeBanner = document.getElementById("mode-banner");
      const btnDemo = document.getElementById("btn-demo");
      const btnLive = document.getElementById("btn-live");
      const btnRefresh = document.getElementById("btn-refresh");
      const btnResetDemo = document.getElementById("btn-reset-demo");
      const runSelect = document.getElementById("run-select");
      const eventFilter = document.getElementById("event-filter");

      function clear(el) {{ el.replaceChildren(); }}

      function el(tag, cls, text) {{
        const node = document.createElement(tag);
        if (cls) node.className = cls;
        if (text !== undefined && text !== null) node.textContent = String(text);
        return node;
      }}

      function statusPillClass(status) {{
        const s = String(status || "").toUpperCase();
        if (s === "COMPLETED" || s === "VALID" || s === "CONNECTED" || s === "PASS" || s === "PASSED") return "pill ok";
        if (s === "RUNNING" || s === "ASSIGNED" || s === "QUEUED" || s === "PENDING" || s === "RECONNECTING") return "pill info";
        if (s === "CANCELLED" || s === "SIMULATED" || s === "UNVERIFIED" || s === "NOT_RUN" || s === "UNAVAILABLE") return "pill warn";
        if (s === "FAILED" || s === "INVALID" || s === "DISCONNECTED" || s === "ERROR" || s === "EXPIRED") return "pill err";
        return "pill";
      }}

      function fmt(val, suffix) {{
        if (val === null || val === undefined || val === "") return "unavailable";
        if (typeof val === "number") return val.toFixed(1) + (suffix || "");
        return String(val) + (suffix || "");
      }}

      function addKv(container, pairs) {{
        clear(container);
        pairs.forEach(function (pair) {{
          container.appendChild(el("div", "k", pair[0]));
          container.appendChild(el("div", pair[2] ? "v mono" : "v", pair[1] === null || pair[1] === undefined || pair[1] === "" ? "unavailable" : pair[1]));
        }});
      }}

      function renderDevice(prefix, dev) {{
        const badge = document.getElementById(prefix + "-conn");
        const box = document.getElementById(prefix + "-details");
        if (!dev) {{
          badge.textContent = "unavailable";
          badge.className = "pill warn";
          addKv(box, [["Status", "unavailable"]]);
          return;
        }}
        const label = dev.connected ? (dev.simulated ? "CONNECTED (SIM)" : "CONNECTED") : "DISCONNECTED";
        badge.textContent = label;
        badge.className = dev.connected ? "pill ok" : "pill err";
        const handlers = Array.isArray(dev.supported_handlers) && dev.supported_handlers.length
          ? dev.supported_handlers.join(", ")
          : "unavailable";
        const pairs = [
          ["Worker ID", dev.worker_id, true],
          ["Device Model", dev.device_model],
          ["OS / Version", dev.os_version],
          ["Handlers", handlers, true],
          ["Current Task", dev.current_task || "none", true],
          ["Active Unit", dev.active_work_unit || "none", true],
          ["Execution Status", dev.execution_status || "unavailable"],
          ["Last Heartbeat", dev.last_heartbeat || "unavailable", true],
        ];
        addKv(box, pairs);
      }}

      function renderCurrentTask(task) {{
        const pill = document.getElementById("task-status-pill");
        const prog = document.getElementById("task-progress-wrap");
        const details = document.getElementById("task-details");
        clear(prog);
        if (!task) {{
          pill.textContent = "unavailable";
          pill.className = "pill warn";
          addKv(details, [["Task", "No active or recent task available"]]);
          return;
        }}
        pill.textContent = task.status || "unavailable";
        pill.className = statusPillClass(task.status);
        const total = Number(task.total_tiles || 0);
        const done = Number(task.completed_tiles || 0);
        const pct = total > 0 ? Math.min(100, Math.round((done / total) * 100)) : 0;
        const track = el("div", "progress-track");
        const fill = el("div", "progress-fill");
        fill.style.width = pct + "%";
        track.appendChild(fill);
        prog.appendChild(track);
        prog.appendChild(el("div", "sub", done + " / " + total + " units completed (" + pct + "%)"));

        addKv(details, [
          ["Task ID", task.task_id, true],
          ["Handler", "pocketcompute.mandelbrot.fixed_point@1.0.0", true],
          ["Execution Mode", task.mode || "unavailable"],
          ["Completed / Failed", done + " completed / " + (task.failed_tiles || 0) + " failed"],
          ["Cancelled / Assigned", (task.cancelled_tiles || 0) + " cancelled / " + (task.assigned_tiles || 0) + " assigned"],
          ["Retry Count", task.retry_count !== undefined && task.retry_count !== null ? task.retry_count : "unavailable"],
          ["Elapsed Time", fmt(task.total_elapsed_ms, " ms")],
          ["Result Validation", task.validation_status || "unavailable"],
          ["Result SHA-256", task.result_sha256 || "unavailable", true],
        ]);
      }}

      function renderComparison(data) {{
        const cards = document.getElementById("mode-cards");
        const chart = document.getElementById("elapsed-chart");
        const winner = document.getElementById("winner-banner");
        const disc = document.getElementById("bench-disclaimer");
        clear(cards);
        clear(chart);

        const summaries = data.summaries || {{}};
        const cmp = data.comparison || {{}};
        disc.textContent = data.benchmark_disclaimer || "Fixed-point Q28 Mandelbrot CPU tile benchmark only.";

        if (cmp.all_three_modes_valid && cmp.fastest_valid_mode) {{
          const sW = cmp.speedup_distributed_vs_windows !== null ? cmp.speedup_distributed_vs_windows + "x vs Windows" : "n/a";
          const sA = cmp.speedup_distributed_vs_android !== null ? cmp.speedup_distributed_vs_android + "x vs Android" : "n/a";
          const prefix = data.simulated ? "[SIMULATED] " : "";
          winner.textContent = prefix + "Fastest valid mode: " + cmp.fastest_valid_mode.toUpperCase() +
            " | Distributed speedup: " + sW + ", " + sA +
            (cmp.speedup_distributed_vs_windows !== null && cmp.speedup_distributed_vs_windows < 1.0 ? " (slower than Windows-only)" : "");
        }} else {{
          winner.textContent = "No winner declared: all three modes require complete, hash-valid benchmark runs.";
        }}

        const modes = [
          {{ key: "windows", label: "Windows Only", color: "var(--win)" }},
          {{ key: "android", label: "Android Only", color: "var(--and)" }},
          {{ key: "distributed", label: "Windows + Android", color: "var(--dist)" }},
        ];

        let maxMs = 0;
        modes.forEach(function (m) {{
          const s = summaries[m.key] || {{}};
          if (typeof s.median_elapsed_ms === "number" && s.median_elapsed_ms > maxMs) {{
            maxMs = s.median_elapsed_ms;
          }}
        }});

        modes.forEach(function (m) {{
          const s = summaries[m.key] || {{}};
          const card = el("div", "card");
          card.style.borderTop = "3px solid " + m.color;
          const head = el("div", "card-head");
          head.appendChild(el("h2", "", m.label));
          const st = s.valid_runs > 0 ? (s.all_hashes_valid ? "VALID" : "PARTIAL") : "UNAVAILABLE";
          head.appendChild(el("span", statusPillClass(st), st));
          card.appendChild(head);
          card.appendChild(el("div", "metric-big", fmt(s.median_elapsed_ms, " ms")));
          const kv = el("div", "kv");
          addKv(kv, [
            ["Repetitions", (s.valid_runs || 0) + " valid / " + (s.measured_runs || 0) + " measured"],
            ["Min / Max", fmt(s.min_elapsed_ms, " ms") + " / " + fmt(s.max_elapsed_ms, " ms")],
            ["Std Dev", fmt(s.stddev_elapsed_ms, " ms")],
            ["Avg Tiles (W / A)", (s.mean_windows_tiles || 0) + " / " + (s.mean_android_tiles || 0)],
            ["Hash Valid", s.all_hashes_valid ? "YES (all valid)" : (s.measured_runs ? "NO" : "unavailable")],
          ]);
          card.appendChild(kv);
          cards.appendChild(card);
        }});

        // Lightweight horizontal bar chart (pure HTML/CSS bars, no external deps).
        chart.appendChild(el("div", "sub", "Median Total Elapsed Time (lower is faster)"));
        modes.forEach(function (m) {{
          const s = summaries[m.key] || {{}};
          const row = el("div", "bar-row");
          row.appendChild(el("div", "bar-label", m.label));
          const track = el("div", "bar-track");
          if (typeof s.median_elapsed_ms === "number" && maxMs > 0) {{
            const seg = document.createElement("div");
            seg.style.width = Math.max(2, (s.median_elapsed_ms / maxMs) * 100) + "%";
            seg.style.background = m.color;
            track.appendChild(seg);
          }}
          row.appendChild(track);
          row.appendChild(el("div", "bar-val", fmt(s.median_elapsed_ms, " ms")));
          chart.appendChild(row);
        }});
      }}

      function renderRunsAndDistribution(runs) {{
        clear(runSelect);
        const distChart = document.getElementById("dist-chart");
        const detail = document.getElementById("run-detail");
        clear(distChart);
        clear(detail);
        if (!Array.isArray(runs) || runs.length === 0) {{
          runSelect.appendChild(el("option", "", "No runs available"));
          distChart.appendChild(el("div", "sub", "Work distribution unavailable."));
          return;
        }}
        runs.forEach(function (r) {{
          const opt = el("option", "", r.run_id + " (" + r.mode + ", " + r.status + ")");
          opt.value = r.run_id;
          runSelect.appendChild(opt);
        }});
        if (!selectedRunId || !runs.some(function (r) {{ return r.run_id === selectedRunId; }})) {{
          const distRun = runs.find(function (r) {{ return r.mode === "distributed" && r.status === "COMPLETED"; }});
          selectedRunId = distRun ? distRun.run_id : runs[0].run_id;
        }}
        runSelect.value = selectedRunId;
        const r = runs.find(function (x) {{ return x.run_id === selectedRunId; }}) || runs[0];
        const w = Number(r.windows_tile_count || 0);
        const a = Number(r.android_tile_count || 0);
        const f = Number(r.failed_tiles || 0);
        const total = Math.max(1, Number(r.total_tiles || (w + a + f)));
        const wPct = Math.round((w / total) * 100);
        const aPct = Math.round((a / total) * 100);
        const fPct = Math.round((f / total) * 100);

        const track = el("div", "bar-track");
        track.style.height = "24px";
        if (w > 0) {{
          const sw = document.createElement("div");
          sw.style.width = ((w / total) * 100) + "%";
          sw.style.background = "var(--win)";
          track.appendChild(sw);
        }}
        if (a > 0) {{
          const sa = document.createElement("div");
          sa.style.width = ((a / total) * 100) + "%";
          sa.style.background = "var(--and)";
          track.appendChild(sa);
        }}
        if (f > 0) {{
          const sf = document.createElement("div");
          sf.style.width = ((f / total) * 100) + "%";
          sf.style.background = "var(--err)";
          track.appendChild(sf);
        }}
        distChart.appendChild(track);
        const legend = el("div", "legend");
        const lw = el("span", "", "");
        const dw = el("span", "dot"); dw.style.background = "var(--win)"; lw.appendChild(dw);
        lw.appendChild(document.createTextNode("Windows: " + w + " (" + wPct + "%)"));
        const la = el("span", "", "");
        const da = el("span", "dot"); da.style.background = "var(--and)"; la.appendChild(da);
        la.appendChild(document.createTextNode("Android: " + a + " (" + aPct + "%)"));
        const lf = el("span", "", "");
        const df = el("span", "dot"); df.style.background = "var(--err)"; lf.appendChild(df);
        lf.appendChild(document.createTextNode("Failed: " + f + " (" + fPct + "%)"));
        legend.appendChild(lw); legend.appendChild(la); legend.appendChild(lf);
        distChart.appendChild(legend);

        const kv = el("div", "kv");
        addKv(kv, [
          ["Run ID", r.run_id, true],
          ["Status / Valid", r.status + " / " + (r.validation_status || "unavailable")],
          ["Total Elapsed", fmt(r.total_elapsed_ms, " ms")],
          ["Execution (W / A)", fmt(r.windows_execution_ms, " ms") + " / " + fmt(r.android_execution_ms, " ms")],
          ["Coord Overhead", fmt(r.coordination_overhead_ms, " ms")],
          ["Retries", r.retry_count !== undefined ? r.retry_count : "unavailable"],
          ["Win CPU / RAM", fmt(r.windows_cpu_percent, "%") + " / " + fmt(r.windows_memory_used_mb, " MB")],
          ["Android Temp / Bat", fmt(r.android_temp_c, " C") + " / " + fmt(r.android_battery_percent, "%")],
          ["Result SHA-256", r.result_sha256 || "unavailable", true],
        ]);
        detail.appendChild(kv);
      }}

      function renderVerification(ver) {{
        const tbody = document.getElementById("verify-tbody");
        clear(tbody);
        const rows = [
          ["Python Tests", ver && ver.python_tests],
          ["Android Tests", ver && ver.android_tests],
          ["Android Debug Build", ver && ver.android_build],
          ["Benchmark Hash Validity", ver && ver.benchmark_validity],
          ["Cross-Platform Hash", ver && ver.cross_platform_hash],
          ["Remote CI Status", ver && ver.remote_ci],
        ];
        rows.forEach(function (pair) {{
          const tr = document.createElement("tr");
          const item = pair[1] || {{ status: "unavailable", detail: "unavailable" }};
          tr.appendChild(el("td", "", pair[0]));
          const tdPill = document.createElement("td");
          tdPill.appendChild(el("span", statusPillClass(item.status), item.status || "unavailable"));
          tr.appendChild(tdPill);
          tr.appendChild(el("td", "sub", item.detail || "unavailable"));
          tbody.appendChild(tr);
        }});
      }}

      function renderEvents(events) {{
        const tbody = document.getElementById("events-tbody");
        clear(tbody);
        const sev = eventFilter.value || "all";
        const filtered = (events || []).filter(function (e) {{
          return sev === "all" || e.severity === sev;
        }});
        if (filtered.length === 0) {{
          const tr = document.createElement("tr");
          const td = el("td", "sub", "No events available.");
          td.colSpan = 4;
          tr.appendChild(td);
          tbody.appendChild(tr);
          return;
        }}
        filtered.forEach(function (e) {{
          const tr = document.createElement("tr");
          tr.appendChild(el("td", "mono", e.timestamp || "unavailable"));
          const tdSev = document.createElement("td");
          tdSev.appendChild(el("span", statusPillClass(e.severity === "warning" ? "CANCELLED" : (e.severity === "error" ? "FAILED" : "RUNNING")), e.severity || "info"));
          tr.appendChild(tdSev);
          tr.appendChild(el("td", "mono", e.event_type || "event"));
          tr.appendChild(el("td", "", e.message || ""));
          tbody.appendChild(tr);
        }});
      }}

      function renderAll(data) {{
        currentData = data;
        btnDemo.className = activeMode === "DEMO" ? "active" : "";
        btnLive.className = activeMode === "LIVE" ? "active" : "";
        btnResetDemo.disabled = activeMode !== "DEMO";

        if (activeMode === "DEMO") {{
          modePill.textContent = "DEMO DATA — SIMULATED";
          modePill.className = "pill demo";
          connPill.textContent = "SIMULATED";
          connPill.className = "pill demo";
          modeBanner.textContent = data.banner || "DEMO DATA — SIMULATED";
          modeBanner.className = "banner demo";
        }} else {{
          modePill.textContent = "LIVE DATA";
          modePill.className = "pill info";
          if (data.coordinator_connected) {{
            connPill.textContent = "Coordinator Connected";
            connPill.className = "pill ok";
            modeBanner.textContent = "LIVE DATA — Reading actual coordinator & benchmark state (no demo fallback).";
            modeBanner.className = "banner live-ok";
          }} else {{
            connPill.textContent = "Coordinator Unavailable";
            connPill.className = "pill err";
            modeBanner.textContent = "LIVE DATA — Coordinator unavailable: " + (data.unavailable_reason || "not reachable") + " (demo values are NOT substituted).";
            modeBanner.className = "banner live-down";
          }}
        }}

        renderDevice("win", data.devices && data.devices.windows);
        renderDevice("and", data.devices && data.devices.android);
        renderCurrentTask(data.current_task || null);
        renderComparison(data);
        renderRunsAndDistribution(data.runs || []);
        renderVerification(data.verification || null);
        renderEvents(data.events || []);
      }}

      async function loadData() {{
        refreshStatus.textContent = "Refreshing...";
        const endpoint = activeMode === "DEMO" ? "/api/dashboard/demo" : "/api/dashboard/live";
        try {{
          const resp = await fetch(endpoint, {{ cache: "no-store", credentials: "same-origin" }});
          if (!resp.ok) throw new Error("HTTP " + resp.status);
          const data = await resp.json();
          renderAll(data);
          refreshStatus.textContent = "Updated " + new Date().toLocaleTimeString();
        }} catch (err) {{
          refreshStatus.textContent = "Refresh failed";
          if (activeMode === "LIVE") {{
            renderAll({{
              data_mode: "LIVE",
              simulated: false,
              coordinator_connected: false,
              unavailable_reason: String(err),
              devices: {{ windows: null, android: null }},
              current_task: null,
              summaries: {{}},
              comparison: {{}},
              runs: [],
              events: [],
              verification: null,
            }});
          }}
        }}
      }}

      btnDemo.addEventListener("click", function () {{ activeMode = "DEMO"; selectedRunId = null; loadData(); }});
      btnLive.addEventListener("click", function () {{ activeMode = "LIVE"; selectedRunId = null; loadData(); }});
      btnRefresh.addEventListener("click", function () {{ loadData(); }});
      btnResetDemo.addEventListener("click", async function () {{
        if (activeMode !== "DEMO") return;
        selectedRunId = null;
        await fetch("/api/dashboard/demo/reset", {{ method: "POST", credentials: "same-origin" }});
        loadData();
      }});
      runSelect.addEventListener("change", function () {{
        selectedRunId = runSelect.value;
        if (currentData) renderRunsAndDistribution(currentData.runs || []);
      }});
      eventFilter.addEventListener("change", function () {{
        if (currentData) renderEvents(currentData.events || []);
      }});

      loadData();
    }})();
  </script>
</body>
</html>
"""
