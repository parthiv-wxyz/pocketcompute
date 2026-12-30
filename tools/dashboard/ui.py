"""Self-contained dark engineering console HTML/CSS/JS for real dataset execution.

Zero mock data, zero DEMO mode, zero credentials in browser HTML/JS/storage.
"""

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


def render_dashboard_html(nonce: str) -> str:
    safe_nonce = html.escape(nonce, quote=True)
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>PocketCompute — Real Dataset Execution Console</title>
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
    .wrap {{ max-width: 1380px; margin: 0 auto; padding: 16px; }}
    header {{
      display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center;
      gap: 12px; padding-bottom: 12px; border-bottom: 1px solid var(--border); margin-bottom: 12px;
    }}
    h1 {{ margin: 0; font-size: 18px; font-weight: 700; }}
    h2 {{ margin: 0; font-size: 13px; font-weight: 700; color: #d6e0ea; }}
    .sub {{ color: var(--muted); font-size: 12px; }}
    .mono {{ font-family: ui-monospace, SFMono-Regular, Consolas, monospace; font-size: 11px; word-break: break-all; }}
    .row {{ display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }}
    .grid-2 {{ display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; margin-bottom: 12px; }}
    .grid-3 {{ display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 12px; margin-bottom: 12px; }}
    @media (max-width: 980px) {{ .grid-2, .grid-3 {{ grid-template-columns: 1fr; }} }}
    .card {{
      background: var(--panel); border: 1px solid var(--border); border-radius: 8px;
      padding: 12px 14px; margin-bottom: 12px;
    }}
    .grid-2 .card, .grid-3 .card {{ margin-bottom: 0; }}
    .card-head {{ display: flex; justify-content: space-between; align-items: center; gap: 8px; margin-bottom: 8px; }}
    button, select, input[type="number"], input[type="file"] {{
      background: var(--panel-alt); color: var(--text); border: 1px solid var(--border);
      border-radius: 6px; padding: 6px 10px; font-size: 12px; font-weight: 600;
    }}
    button {{ cursor: pointer; }}
    button:hover:not(:disabled) {{ border-color: var(--muted); }}
    button:disabled {{ opacity: 0.45; cursor: not-allowed; }}
    button.primary {{ background: #1d4ed8; border-color: #3b82f6; color: #fff; }}
    button.danger {{ background: var(--err-bg); border-color: #6e2420; color: var(--err); }}
    .pill {{
      display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 11px;
      font-weight: 700; text-transform: uppercase; border: 1px solid var(--border);
      background: var(--panel-alt); color: var(--muted);
    }}
    .pill.ok {{ background: var(--ok-bg); color: var(--ok); border-color: #235d31; }}
    .pill.warn {{ background: var(--warn-bg); color: var(--warn); border-color: #6e5219; }}
    .pill.err {{ background: var(--err-bg); color: var(--err); border-color: #6e2420; }}
    .pill.info {{ background: #10243d; color: var(--accent); border-color: #254f85; }}
    .banner {{
      padding: 8px 12px; border-radius: 6px; margin-bottom: 12px; font-size: 12px;
      border: 1px solid var(--border); background: var(--panel-alt);
    }}
    .banner.err {{ background: var(--err-bg); border-color: #6e2420; color: var(--err); }}
    .banner.ok {{ background: var(--ok-bg); border-color: #235d31; color: var(--ok); }}
    .banner.warn {{ background: var(--warn-bg); border-color: #6e5219; color: var(--warn); }}
    .kv {{ display: grid; grid-template-columns: 155px 1fr; gap: 4px 10px; font-size: 12px; }}
    .kv .k {{ color: var(--muted); }}
    .kv .v {{ color: var(--text); }}
    pre.preview {{
      background: #0d1218; border: 1px solid var(--border); border-radius: 6px;
      padding: 8px; margin: 8px 0 0 0; overflow-x: auto; max-height: 180px;
      font-family: ui-monospace, SFMono-Regular, Consolas, monospace; font-size: 11px; color: #c9d4e2;
    }}
    .table-wrap {{ overflow-x: auto; }}
    table {{ width: 100%; border-collapse: collapse; font-size: 12px; }}
    th, td {{ padding: 6px 8px; text-align: left; border-bottom: 1px solid var(--border); vertical-align: top; }}
    th {{ color: var(--muted); font-size: 11px; text-transform: uppercase; font-weight: 600; }}
    tr:last-child td {{ border-bottom: none; }}
    .progress-track {{
      width: 100%; height: 10px; background: #1d2633; border-radius: 999px;
      overflow: hidden; margin: 8px 0; border: 1px solid var(--border);
    }}
    .progress-fill {{ height: 100%; background: var(--accent); }}
    .bar-row {{ display: flex; align-items: center; gap: 10px; margin: 6px 0; }}
    .bar-label {{ width: 125px; color: var(--muted); font-size: 12px; }}
    .bar-track {{ flex: 1; height: 18px; background: #1a2330; border-radius: 4px; overflow: hidden; display: flex; }}
    .bar-val {{ width: 95px; text-align: right; font-variant-numeric: tabular-nums; font-size: 12px; }}
  </style>
</head>
<body>
  <div class="wrap">
    <header>
      <div>
        <h1>PocketCompute <span class="sub">Real Dataset Execution Console</span></h1>
        <div class="sub">Real data &middot; Real partitioning &middot; Real workers &middot; Zero mock/demo data &middot; Loopback only</div>
      </div>
      <div class="row">
        <span id="coord-pill" class="pill">Checking</span>
        <span id="refresh-status" class="sub">Idle</span>
        <button id="btn-refresh" type="button">Refresh</button>
      </div>
    </header>

    <div id="status-banner" class="banner">Connecting to coordinator...</div>
    <div id="action-banner" class="banner" style="display:none;"></div>

    <!-- 1. Real Workers & Coordinator -->
    <div class="grid-3">
      <section class="card">
        <div class="card-head">
          <h2>Coordinator</h2>
          <span id="coord-card-pill" class="pill">Unavailable</span>
        </div>
        <div id="coord-kv" class="kv"></div>
        <div style="margin-top:8px; padding-top:8px; border-top:1px solid var(--border);">
          <div class="row">
            <input id="admin-token-input" type="password" placeholder="Coordinator admin token" autocomplete="off" spellcheck="false" style="flex:1; min-width:150px;" aria-label="Coordinator admin token" />
            <button id="btn-set-token" type="button" class="primary">Connect</button>
            <button id="btn-clear-token" type="button" class="danger" disabled>Clear</button>
          </div>
          <div class="sub" style="margin-top:4px;">Held in server memory only (never stored in browser).</div>
        </div>
      </section>
      <section class="card">
        <div class="card-head">
          <h2>Windows Worker</h2>
          <span id="win-pill" class="pill">Unavailable</span>
        </div>
        <div id="win-kv" class="kv"></div>
        <div class="row" style="margin-top:8px;">
          <button id="btn-win-start" type="button">Start Local Windows Worker</button>
          <button id="btn-win-stop" type="button" class="danger" disabled>Stop Worker</button>
        </div>
      </section>
      <section class="card">
        <div class="card-head">
          <h2>Android Worker</h2>
          <span id="and-pill" class="pill">Unavailable</span>
        </div>
        <div id="and-kv" class="kv"></div>
      </section>
    </div>

    <!-- 2. Dataset Ingestion & Metadata -->
    <div class="grid-2">
      <section class="card">
        <div class="card-head">
          <h2>1. Load Real Dataset</h2>
          <span class="sub">UTF-8 .txt / .csv / .log / .md (max 40 KiB)</span>
        </div>
        <div class="row" style="margin-bottom:8px;">
          <select id="sample-select" aria-label="Select verified sample dataset"></select>
          <button id="btn-load-sample" type="button">Load Sample</button>
        </div>
        <div class="row">
          <input id="file-input" type="file" accept=".txt,.csv,.log,.md" />
          <button id="btn-upload" type="button">Upload File</button>
        </div>
        <div id="dataset-kv" class="kv" style="margin-top:10px;"></div>
        <pre id="dataset-preview" class="preview">No dataset loaded.</pre>
      </section>

      <!-- 3. Partitioning Configuration & Execution -->
      <section class="card">
        <div class="card-head">
          <h2>2. Partition &amp; Submit Real Task</h2>
          <span class="pill info">pocketcompute.text.wordcount@1.0.0</span>
        </div>
        <div class="row" style="margin-bottom:8px;">
          <label class="sub" for="chunk-bytes">Chunk max bytes:</label>
          <input id="chunk-bytes" type="number" min="256" max="8192" step="256" value="4096" style="width:96px;" />
          <button id="btn-partition" type="button">Preview Partitions</button>
        </div>
        <div class="row" style="margin-bottom:8px;">
          <label class="sub" for="exec-mode">Execution mode:</label>
          <select id="exec-mode">
            <option value="windows">Windows only</option>
            <option value="android">Android only</option>
            <option value="distributed">Windows + Android</option>
          </select>
          <button id="btn-submit" type="button" class="primary">Submit Real Task</button>
        </div>
        <div id="partition-kv" class="kv"></div>
        <div class="table-wrap" style="max-height:175px; overflow-y:auto; margin-top:8px;">
          <table>
            <thead><tr><th>#</th><th>Lines</th><th>Bytes</th><th>SHA-256</th><th>Preview</th></tr></thead>
            <tbody id="partition-tbody"></tbody>
          </table>
        </div>
      </section>
    </div>

    <!-- 4. Active Task Monitoring & Work Units -->
    <section class="card">
      <div class="card-head">
        <h2>3. Live Task Execution &amp; Result Verification</h2>
        <div class="row">
          <select id="task-select" aria-label="Select coordinator task"></select>
          <button id="btn-load-trace" type="button">Load Trace</button>
          <button id="btn-cancel-task" type="button" class="danger" disabled>Cancel Task</button>
          <button id="btn-download-result" type="button" disabled>Download Result JSON</button>
        </div>
      </div>
      <div id="task-progress-wrap"></div>
      <div id="task-kv" class="kv"></div>
      <div class="table-wrap" style="margin-top:8px;">
        <table>
          <thead><tr><th>Unit</th><th>Role</th><th>Status</th><th>Worker</th><th>Progress</th><th>Attempts</th><th>Result Hash</th></tr></thead>
          <tbody id="units-tbody"></tbody>
        </table>
      </div>
      <div id="result-box" style="margin-top:10px;"></div>
      <div id="trace-box" style="margin-top:12px;">
        <div class="sub">Execution diagnostics load on demand (never auto-polled) to avoid rate-limit overhead.</div>
      </div>
    </section>

    <!-- 5. Real Benchmark Comparison & Event Stream -->
    <div class="grid-2">
      <section class="card">
        <div class="card-head">
          <h2>4. Actual Execution Benchmarks</h2>
          <span class="sub">No illustrative values</span>
        </div>
        <div id="bench-winner" class="banner">Not run yet.</div>
        <div id="bench-bars"></div>
        <div class="table-wrap" style="margin-top:8px;">
          <table>
            <thead><tr><th>Mode</th><th>Status</th><th>Runs</th><th>Median</th><th>Min / Max</th></tr></thead>
            <tbody id="bench-tbody"></tbody>
          </table>
        </div>
      </section>

      <section class="card">
        <div class="card-head">
          <h2>5. Real Coordinator Event Stream (Sanitized)</h2>
          <span class="sub" id="event-count">0 events</span>
        </div>
        <div class="table-wrap" style="max-height:260px; overflow-y:auto;">
          <table>
            <thead><tr><th>Time</th><th>Type</th><th>Node</th><th>Payload</th></tr></thead>
            <tbody id="events-tbody"></tbody>
          </table>
        </div>
      </section>
    </div>
  </div>

  <script nonce="{safe_nonce}">
    (function () {{
      "use strict";

      let selectedTaskId = null;
      let lastRenderedTaskId = null;
      let selectedTaskTerminal = false;
      let lastState = null;
      let pollTimer = null;
      let stateInFlight = false;
      let taskDetailInFlight = false;
      let traceInFlight = false;
      let submitInFlight = false;
      let pendingAbort = null;
      let backoffAttempt = 0;
      let pageUnloading = false;
      const TERMINAL_STATES = new Set(["COMPLETED", "FAILED", "CANCELLED", "EXPIRED"]);
      const ACTIVE_POLL_MS = 5000;
      const IDLE_POLL_MS = 10000;
      const MAX_BACKOFF_MS = 30000;

      function clear(node) {{ node.replaceChildren(); }}
      function el(tag, cls, text) {{
        const n = document.createElement(tag);
        if (cls) n.className = cls;
        if (text !== undefined && text !== null) n.textContent = String(text);
        return n;
      }}
      function pillClass(st) {{
        const s = String(st || "").toUpperCase();
        if (["COMPLETED", "VALID", "CONNECTED", "AVAILABLE", "MEASURED", "OK", "TRUE"].includes(s)) return "pill ok";
        if (["RUNNING", "ASSIGNED", "QUEUED", "BUSY", "AUTHENTICATED"].includes(s)) return "pill info";
        if (["CANCELLED", "NOT_RUN", "UNAVAILABLE", "PENDING"].includes(s)) return "pill warn";
        if (["FAILED", "INVALID", "DISCONNECTED", "ERROR", "EXPIRED", "FALSE"].includes(s)) return "pill err";
        return "pill";
      }}
      function setKv(container, pairs) {{
        clear(container);
        pairs.forEach(function (p) {{
          container.appendChild(el("div", "k", p[0]));
          const val = (p[1] === null || p[1] === undefined || p[1] === "") ? "Unavailable" : p[1];
          container.appendChild(el("div", p[2] ? "v mono" : "v", val));
        }});
      }}
      function showAction(msg, kind) {{
        const box = document.getElementById("action-banner");
        box.style.display = msg ? "block" : "none";
        box.className = "banner " + (kind || "");
        box.textContent = msg || "";
      }}

      async function api(url, opts) {{
        const fetchOpts = Object.assign({{ cache: "no-store", credentials: "same-origin" }}, opts || {{}});
        const resp = await fetch(url, fetchOpts);
        let data = {{}};
        try {{ data = await resp.json(); }} catch (_e) {{}}
        if (!resp.ok) {{
          const err = new Error(data.error || ("HTTP " + resp.status));
          err.status = resp.status;
          const ra = resp.headers.get("Retry-After");
          if (ra) {{
            const parsed = parseFloat(ra);
            if (Number.isFinite(parsed) && parsed > 0) err.retryAfterSeconds = parsed;
          }} else if (typeof data.retry_after_seconds === "number" && data.retry_after_seconds > 0) {{
            err.retryAfterSeconds = data.retry_after_seconds;
          }}
          throw err;
        }}
        return data;
      }}

      function clearPollTimer() {{
        if (pollTimer !== null) {{
          clearTimeout(pollTimer);
          pollTimer = null;
        }}
      }}

      function scheduleNextPoll(delayMs) {{
        clearPollTimer();
        if (pageUnloading || document.hidden) return;
        pollTimer = setTimeout(function () {{
          pollTimer = null;
          loadState();
        }}, delayMs);
      }}

      function computeBackoffMs(err) {{
        if (err && typeof err.retryAfterSeconds === "number" && err.retryAfterSeconds > 0) {{
          return Math.min(MAX_BACKOFF_MS, Math.ceil(err.retryAfterSeconds * 1000));
        }}
        const base = Math.min(MAX_BACKOFF_MS, ACTIVE_POLL_MS * Math.pow(2, backoffAttempt));
        backoffAttempt = Math.min(backoffAttempt + 1, 5);
        const jitter = Math.floor(Math.random() * 750);
        return Math.min(MAX_BACKOFF_MS, base + jitter);
      }}

      function hasActiveTask(st) {{
        const tasks = (st && st.tasks) || [];
        return tasks.some(function (t) {{ return !TERMINAL_STATES.has(String(t.status || "").toUpperCase()); }});
      }}

      function renderState(st) {{
        lastState = st;
        const c = st.coordinator || {{}};
        const banner = document.getElementById("status-banner");
        const cPill = document.getElementById("coord-pill");
        const cCardPill = document.getElementById("coord-card-pill");
        if (c.admin_listener_ok && c.worker_listener_ok) {{
          cPill.textContent = "Connected"; cPill.className = "pill ok";
          cCardPill.textContent = "Connected"; cCardPill.className = "pill ok";
          banner.className = "banner ok";
          banner.textContent = "Connected to live coordinator listeners (worker + admin). Displaying real system state only.";
        }} else {{
          cPill.textContent = "Unavailable"; cPill.className = "pill err";
          cCardPill.textContent = c.worker_listener_ok ? "Admin Unavailable" : "Disconnected";
          cCardPill.className = "pill err";
          banner.className = "banner err";
          banner.textContent = "Coordinator unavailable: " + (c.unavailable_reason || "listeners not reachable");
        }}
        setKv(document.getElementById("coord-kv"), [
          ["Coordinator ID", c.coordinator_id],
          ["Instance ID", c.instance_id, true],
          ["Worker Listener", c.worker_listener_ok ? "OK (" + c.worker_listener_url + ")" : "Disconnected"],
          ["Admin Listener", c.admin_listener_ok ? "OK (" + c.admin_listener_url + ")" : "Unavailable"],
          ["Admin Token", !c.admin_token_configured ? "Not set" : (c.admin_token_verified === true ? "Verified (server memory)" : "Configured (unverified)")],
          ["Task Count", c.task_count],
        ]);
        document.getElementById("btn-clear-token").disabled = !c.admin_token_configured;

        // Windows worker card (with Stage 4.2 reusable process pool telemetry)
        const ww = st.windows_worker || {{}};
        const ctrl = ww.local_controller || {{}};
        const pool = ctrl.pool || null;
        const wn = ww.node || null;
        const wPill = document.getElementById("win-pill");
        wPill.textContent = ww.ready_for_execution ? "Available" : "Disconnected";
        wPill.className = pillClass(ww.ready_for_execution ? "AVAILABLE" : "DISCONNECTED");
        setKv(document.getElementById("win-kv"), [
          ["Worker ID", (wn && wn.node_id) || ctrl.node_id, true],
          ["State", ctrl.running ? "Running (reusable pool)" : (wn ? wn.status : "Not started")],
          ["Pool (Active / Max)", pool ? (pool.active_processes + " / " + pool.max_workers + " (" + pool.busy_workers + " busy, " + pool.idle_workers + " idle)") : "Not started"],
          ["Queue / Restarts", pool ? (pool.queue_depth + " queued / " + pool.total_restarts + " restarts / " + pool.total_failed + " failed") : "Unavailable"],
          ["Pool Startup / Exec", pool ? (pool.total_startup_ms + " ms / " + pool.total_exec_ms + " ms") : "Unavailable"],
          ["Handlers", (ctrl.supported_handlers || []).join(", ") || "Unavailable", true],
          ["Processed Units", ctrl.processed_units !== undefined ? ctrl.processed_units : "Unavailable"],
          ["Last Heartbeat", ctrl.last_heartbeat || (wn && wn.last_seen_at), true],
          ["Last Error", ctrl.last_error || "none"],
        ]);
        document.getElementById("btn-win-start").disabled = Boolean(ctrl.running) || !c.admin_listener_ok;
        document.getElementById("btn-win-stop").disabled = !ctrl.running;

        // Android worker card
        const aw = st.android_worker || {{}};
        const an = aw.node || null;
        const aPill = document.getElementById("and-pill");
        aPill.textContent = aw.ready_for_execution ? "Connected" : "Disconnected";
        aPill.className = pillClass(aw.ready_for_execution ? "CONNECTED" : "DISCONNECTED");
        setKv(document.getElementById("and-kv"), [
          ["Node ID", an && an.node_id, true],
          ["Device", an && an.display_name],
          ["Auth / Session", an ? (an.session_active ? "Authenticated" : "Inactive") : "Unavailable"],
          ["WS Connected", an ? (an.connected ? "Connected" : "Disconnected") : "Unavailable"],
          ["Status", an && an.status],
          ["Last Heartbeat", an && an.last_seen_at, true],
        ]);

        // Sample dataset list
        const sSel = document.getElementById("sample-select");
        const prevSample = sSel.value;
        clear(sSel);
        const samples = st.sample_datasets || [];
        if (samples.length === 0) {{
          sSel.appendChild(el("option", "", "No sample datasets found"));
        }} else {{
          samples.forEach(function (s) {{
            const o = el("option", "", s.dataset_name + " (" + s.size_bytes + " B — " + s.license + ")");
            o.value = s.dataset_name;
            sSel.appendChild(o);
          }});
          if (prevSample && samples.some(function (s) {{ return s.dataset_name === prevSample; }})) sSel.value = prevSample;
        }}

        renderDatasetMeta(st.active_dataset || null);

        // Tasks dropdown (poll detail only when changed or non-terminal)
        const tSel = document.getElementById("task-select");
        clear(tSel);
        const tasks = st.tasks || [];
        if (tasks.length === 0) {{
          tSel.appendChild(el("option", "", "No tasks on coordinator"));
          selectedTaskId = null;
          lastRenderedTaskId = null;
          selectedTaskTerminal = false;
          renderTaskDetail(null);
        }} else {{
          tasks.forEach(function (t) {{
            const o = el("option", "", t.task_id + " (" + t.status + ", " + t.completed_units + "/" + t.total_units + ")");
            o.value = t.task_id;
            tSel.appendChild(o);
          }});
          if (!selectedTaskId || !tasks.some(function (t) {{ return t.task_id === selectedTaskId; }})) {{
            selectedTaskId = tasks[0].task_id;
          }}
          tSel.value = selectedTaskId;
          const summary = tasks.find(function (t) {{ return t.task_id === selectedTaskId; }});
          const summaryTerminal = summary ? TERMINAL_STATES.has(String(summary.status || "").toUpperCase()) : false;
          if (selectedTaskId !== lastRenderedTaskId || !selectedTaskTerminal || !summaryTerminal) {{
            loadTaskDetail(selectedTaskId);
          }}
        }}

        // Benchmarks
        renderBenchmarks(st.benchmarks || {{}});

        // Events
        const evs = st.events || [];
        document.getElementById("event-count").textContent = evs.length + " event(s)";
        const evBody = document.getElementById("events-tbody");
        clear(evBody);
        if (evs.length === 0) {{
          const tr = document.createElement("tr");
          const td = el("td", "sub", "No real coordinator events yet.");
          td.colSpan = 4; tr.appendChild(td); evBody.appendChild(tr);
        }} else {{
          evs.slice().reverse().forEach(function (ev) {{
            const tr = document.createElement("tr");
            tr.appendChild(el("td", "mono", ev.occurred_at));
            tr.appendChild(el("td", "mono", ev.event_type));
            tr.appendChild(el("td", "mono", ev.node_id || "-"));
            tr.appendChild(el("td", "mono", JSON.stringify(ev.payload || {{}}).slice(0, 140)));
            evBody.appendChild(tr);
          }});
        }}
      }}

      function renderDatasetMeta(ds) {{
        const kv = document.getElementById("dataset-kv");
        const pre = document.getElementById("dataset-preview");
        if (!ds) {{
          setKv(kv, [["Status", "No dataset loaded"]]);
          pre.textContent = "Select a verified sample dataset or upload a real UTF-8 file.";
          return;
        }}
        setKv(kv, [
          ["Name", ds.dataset_name, true],
          ["Origin / Format", ds.origin + " / " + ds.format],
          ["Source", ds.source],
          ["License", ds.license],
          ["Size / Lines", ds.size_bytes + " bytes / " + ds.line_count + " lines"],
          ["ASCII Tokens", ds.token_count],
          ["SHA-256", ds.sha256, true],
        ]);
        pre.textContent = (ds.preview_lines || []).join("\\n");
      }}

      function renderPartitions(plan) {{
        setKv(document.getElementById("partition-kv"), [
          ["Method", plan.partition_method],
          ["Total Units", plan.total_units + " chunks (max " + plan.chunk_max_bytes + " B each)"],
          ["Zero-Gap / No-Overlap", plan.integrity_ok ? "VERIFIED" : "FAILED"],
          ["Reconstructed SHA-256", plan.reconstructed_sha256, true],
        ]);
        const tbody = document.getElementById("partition-tbody");
        clear(tbody);
        (plan.partitions || []).forEach(function (p) {{
          const tr = document.createElement("tr");
          tr.appendChild(el("td", "", p.chunk_index));
          tr.appendChild(el("td", "mono", p.line_start + ".." + (p.line_end - 1)));
          tr.appendChild(el("td", "mono", p.byte_length + " (@" + p.byte_offset + ")"));
          tr.appendChild(el("td", "mono", p.chunk_sha256.slice(0, 22) + "..."));
          tr.appendChild(el("td", "mono", p.preview));
          tbody.appendChild(tr);
        }});
      }}

      function renderTaskDetail(detail) {{
        const prog = document.getElementById("task-progress-wrap");
        const kv = document.getElementById("task-kv");
        const uBody = document.getElementById("units-tbody");
        const rBox = document.getElementById("result-box");
        clear(prog); clear(uBody); clear(rBox);
        if (!detail || !detail.task) {{
          document.getElementById("btn-cancel-task").disabled = true;
          document.getElementById("btn-download-result").disabled = true;
          setKv(kv, [["Task", "No task selected"]]);
          return;
        }}
        const t = detail.task;
        const cnt = detail.unit_counts || {{}};
        const total = Number(t.total_units || 0);
        const done = Number(t.completed_units || 0);
        const pct = total > 0 ? Math.min(100, Math.round((done / total) * 100)) : 0;
        const track = el("div", "progress-track");
        const fill = el("div", "progress-fill");
        fill.style.width = pct + "%";
        track.appendChild(fill);
        prog.appendChild(track);
        prog.appendChild(el("div", "sub", done + " / " + total + " units completed (" + pct + "%) — assigned=" + (cnt.assigned || 0) + " running=" + (cnt.running || 0) + " failed=" + (cnt.failed || 0) + " cancelled=" + (cnt.cancelled || 0)));

        const isActive = ["CREATED", "QUEUED", "ASSIGNED", "RUNNING"].includes(t.status);
        document.getElementById("btn-cancel-task").disabled = !isActive;
        document.getElementById("btn-download-result").disabled = !detail.aggregated_result;

        setKv(kv, [
          ["Task ID", t.task_id, true],
          ["Handler", t.handler_id + "@" + t.handler_version, true],
          ["Mode", (detail.meta && detail.meta.mode) || "coordinator task"],
          ["Status", t.status],
          ["Retries", detail.retry_count],
          ["Started / Completed", (t.created_at || "Unavailable") + " / " + (t.completed_at || "Pending"), true],
          ["Result SHA-256", t.result_sha256 || "Pending", true],
          ["Reference Verified", detail.verified === true ? "MATCH (VALID)" : (detail.verified === false ? "MISMATCH (INVALID)" : "Unavailable")],
        ]);

        (detail.units || []).forEach(function (u) {{
          const tr = document.createElement("tr");
          tr.appendChild(el("td", "mono", u.unit_index));
          tr.appendChild(el("td", "", u.target_role));
          const tdS = document.createElement("td"); tdS.appendChild(el("span", pillClass(u.status), u.status)); tr.appendChild(tdS);
          tr.appendChild(el("td", "mono", u.assigned_node_id || "-"));
          tr.appendChild(el("td", "", (u.progress_percent || 0) + "%"));
          tr.appendChild(el("td", "", u.attempt_count + "/" + u.max_attempts));
          tr.appendChild(el("td", "mono", u.result_sha256 ? u.result_sha256.slice(0, 22) + "..." : "-"));
          uBody.appendChild(tr);
        }});

        if (detail.aggregated_result) {{
          const agg = detail.aggregated_result;
          const pre = el("pre", "preview", JSON.stringify(agg, null, 2));
          rBox.appendChild(el("div", "sub", "Aggregated Result (verified by coordinator handler):"));
          rBox.appendChild(pre);
        }}
      }}

      function renderBenchmarks(b) {{
        const modes = b.modes || {{}};
        const winner = document.getElementById("bench-winner");
        if (b.all_three_valid && b.fastest_mode) {{
          winner.className = "banner ok";
          winner.textContent = "Fastest valid real execution mode: " + b.fastest_mode.toUpperCase();
        }} else {{
          winner.className = "banner warn";
          winner.textContent = "No winner declared: all three modes require completed, verified real runs.";
        }}
        const list = [
          {{ k: "windows", label: "Windows only", color: "var(--win)" }},
          {{ k: "android", label: "Android only", color: "var(--and)" }},
          {{ k: "distributed", label: "Windows + Android", color: "var(--dist)" }},
        ];
        let maxMs = 0;
        list.forEach(function (m) {{
          const v = modes[m.k] && modes[m.k].median_elapsed_ms;
          if (typeof v === "number" && v > maxMs) maxMs = v;
        }});
        const bars = document.getElementById("bench-bars");
        clear(bars);
        const tbody = document.getElementById("bench-tbody");
        clear(tbody);
        list.forEach(function (m) {{
          const s = modes[m.k] || {{ status: "not_run", run_count: 0 }};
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
          row.appendChild(el("div", "bar-val", typeof s.median_elapsed_ms === "number" ? s.median_elapsed_ms.toFixed(1) + " ms" : "Not run"));
          bars.appendChild(row);

          const tr = document.createElement("tr");
          tr.appendChild(el("td", "", m.label));
          const tdS = document.createElement("td"); tdS.appendChild(el("span", pillClass(s.status), s.status)); tr.appendChild(tdS);
          tr.appendChild(el("td", "", (s.valid_count || 0) + "/" + (s.run_count || 0)));
          tr.appendChild(el("td", "mono", typeof s.median_elapsed_ms === "number" ? s.median_elapsed_ms.toFixed(1) + " ms" : "Not run"));
          tr.appendChild(el("td", "mono", typeof s.min_elapsed_ms === "number" ? s.min_elapsed_ms.toFixed(1) + " / " + s.max_elapsed_ms.toFixed(1) + " ms" : "Unavailable"));
          tbody.appendChild(tr);
        }});
      }}

      async function loadState() {{
        if (pageUnloading || stateInFlight) return;
        stateInFlight = true;
        clearPollTimer();
        document.getElementById("refresh-status").textContent = "Refreshing...";
        const ctrl = new AbortController();
        pendingAbort = ctrl;
        try {{
          const st = await api("/api/dashboard/state", {{ signal: ctrl.signal }});
          if (pageUnloading) return;
          backoffAttempt = 0;
          renderState(st);
          document.getElementById("refresh-status").textContent = "Updated " + new Date().toLocaleTimeString();
          const coordRetry = st.coordinator && st.coordinator.retry_after_seconds;
          if (typeof coordRetry === "number" && coordRetry > 0) {{
            scheduleNextPoll(Math.min(MAX_BACKOFF_MS, Math.ceil(coordRetry * 1000)));
          }} else {{
            scheduleNextPoll(hasActiveTask(st) ? ACTIVE_POLL_MS : IDLE_POLL_MS);
          }}
        }} catch (err) {{
          if (pageUnloading || (err && err.name === "AbortError")) return;
          const waitMs = computeBackoffMs(err);
          const waitSec = Math.max(1, Math.ceil(waitMs / 1000));
          const cPill = document.getElementById("coord-pill");
          cPill.textContent = "Unavailable";
          cPill.className = "pill err";
          document.getElementById("refresh-status").textContent = "Retrying in " + waitSec + "s";
          showAction("Dashboard unreachable or rate-limited (" + err.message + "). Retrying in " + waitSec + "s.", "err");
          scheduleNextPoll(waitMs);
        }} finally {{
          if (pendingAbort === ctrl) pendingAbort = null;
          stateInFlight = false;
        }}
      }}

      async function loadTaskDetail(tid) {{
        if (!tid || pageUnloading || taskDetailInFlight) return;
        taskDetailInFlight = true;
        try {{
          const d = await api("/api/dashboard/tasks/" + encodeURIComponent(tid));
          if (pageUnloading || tid !== selectedTaskId) return;
          lastRenderedTaskId = tid;
          selectedTaskTerminal = Boolean(d.task && TERMINAL_STATES.has(String(d.task.status || "").toUpperCase()));
          renderTaskDetail(d);
        }} catch (err) {{
          if (pageUnloading) return;
          if (err && err.status === 429) {{
            const waitMs = computeBackoffMs(err);
            const waitSec = Math.max(1, Math.ceil(waitMs / 1000));
            showAction("Coordinator rate limit active on task detail. Retrying in " + waitSec + "s.", "warn");
            scheduleNextPoll(waitMs);
          }} else {{
            showAction("Could not load task " + tid + ": " + err.message, "err");
          }}
        }} finally {{
          taskDetailInFlight = false;
        }}
      }}

      document.getElementById("btn-refresh").addEventListener("click", loadState);
      document.getElementById("btn-load-trace").addEventListener("click", async function () {{
        const box = document.getElementById("trace-box");
        if (!selectedTaskId) {{
          showAction("Select a task first to load its execution trace.", "warn");
          return;
        }}
        if (traceInFlight) return;
        const requestedTaskId = selectedTaskId;
        traceInFlight = true;
        clear(box);
        box.appendChild(el("div", "sub", "Loading real execution trace for " + requestedTaskId + "..."));
        try {{
          const data = await api("/api/dashboard/tasks/" + encodeURIComponent(requestedTaskId) + "/trace");
          if (selectedTaskId !== requestedTaskId) return;
          clear(box);
          const s = data.summary || {{}};
          const fmt = (v) => (v === null || v === undefined ? "Unavailable" : (Number(v).toFixed(2) + " ms"));
          const truncNote = data.truncated ? " [truncated view; summary uses full lifecycle]" : "";
          box.appendChild(el("div", "sub", "Execution Trace (" + (data.trace_count || 0) + "/" + (data.total_trace_count || data.trace_count || 0) + " records" + truncNote + ") — Total server: " + fmt(s.total_server_ms) + " | Validate: " + fmt(s.validation_ms) + " | Agg: " + fmt(s.aggregation_ms) + " | Avg queue->claim: " + fmt(s.queue_to_claim_avg_ms) + " | Worker exec: " + fmt(s.worker_exec_total_ms) + " | Failed exec: " + fmt(s.failed_worker_exec_total_ms)));
          const wrap = el("div", "table-wrap");
          wrap.style.marginTop = "6px";
          const tbl = el("table");
          const thead = el("thead");
          const hr = el("tr");
          ["Unit", "Status", "Worker", "Attempts", "Queue Wait", "Assign->Result", "Worker Exec", "Validate"].forEach(function (h) {{ hr.appendChild(el("th", "", h)); }});
          thead.appendChild(hr);
          tbl.appendChild(thead);
          const tbody = el("tbody");
          (data.per_unit || []).forEach(function (u) {{
            const tr = el("tr");
            tr.appendChild(el("td", "mono", u.work_unit_id));
            tr.appendChild(el("td", "", u.status || "—"));
            tr.appendChild(el("td", "mono", u.node_id || "—"));
            tr.appendChild(el("td", "mono", String(u.attempt_count || 0)));
            tr.appendChild(el("td", "mono", fmt(u.queue_wait_ms)));
            tr.appendChild(el("td", "mono", fmt(u.assign_to_result_ms)));
            tr.appendChild(el("td", "mono", fmt(u.worker_duration_ms)));
            tr.appendChild(el("td", "mono", fmt(u.validate_ms)));
            tbody.appendChild(tr);
          }});
          tbl.appendChild(tbody);
          wrap.appendChild(tbl);
          box.appendChild(wrap);
        }} catch (err) {{
          if (selectedTaskId !== requestedTaskId) return;
          clear(box);
          box.appendChild(el("div", "banner err", "Trace unavailable: " + err.message));
        }} finally {{
          traceInFlight = false;
        }}
      }});
      async function submitAdminToken() {{
        const input = document.getElementById("admin-token-input");
        const tokenVal = input.value;
        input.value = "";
        if (!tokenVal || tokenVal.trim().length < 16) {{
          showAction("Enter a valid admin token (at least 16 characters).", "warn");
          return;
        }}
        try {{
          const resp = await api("/api/dashboard/admin-token", {{
            method: "POST", headers: {{ "Content-Type": "application/json" }},
            body: JSON.stringify({{ token: tokenVal }})
          }});
          if (resp.verified) {{
            showAction("Admin token verified and held in server memory.", "ok");
          }} else {{
            showAction(resp.warning || "Admin token stored in server memory (not yet verified).", "warn");
          }}
          await loadState();
        }} catch (err) {{
          showAction("Admin token rejected: " + err.message, "err");
        }}
      }}
      document.getElementById("btn-set-token").addEventListener("click", submitAdminToken);
      document.getElementById("admin-token-input").addEventListener("keydown", function (e) {{
        if (e.key === "Enter") {{
          e.preventDefault();
          submitAdminToken();
        }}
      }});
      document.getElementById("btn-clear-token").addEventListener("click", async function () {{
        document.getElementById("admin-token-input").value = "";
        try {{
          await api("/api/dashboard/admin-token/clear", {{
            method: "POST", headers: {{ "Content-Type": "application/json" }}, body: "{{}}"
          }});
          showAction("Cleared server-side admin token from memory.", "warn");
          await loadState();
        }} catch (err) {{
          showAction("Failed to clear admin token: " + err.message, "err");
        }}
      }});
      document.getElementById("btn-load-sample").addEventListener("click", async function () {{
        const name = document.getElementById("sample-select").value;
        try {{
          const resp = await api("/api/dashboard/datasets/select", {{
            method: "POST", headers: {{ "Content-Type": "application/json" }},
            body: JSON.stringify({{ dataset_name: name }})
          }});
          renderDatasetMeta(resp.active);
          showAction("Loaded real sample dataset: " + resp.active.dataset_name, "ok");
          document.getElementById("btn-partition").click();
        }} catch (err) {{ showAction("Failed to load sample: " + err.message, "err"); }}
      }});
      document.getElementById("btn-upload").addEventListener("click", async function () {{
        const input = document.getElementById("file-input");
        if (!input.files || input.files.length === 0) {{ showAction("Select a local file first.", "warn"); return; }}
        const file = input.files[0];
        if (file.size > 40960) {{ showAction("File exceeds 40 KiB safe dataset limit.", "err"); return; }}
        const buf = new Uint8Array(await file.arrayBuffer());
        let bin = "";
        for (let i = 0; i < buf.length; i += 1) bin += String.fromCharCode(buf[i]);
        try {{
          const resp = await api("/api/dashboard/datasets/upload", {{
            method: "POST", headers: {{ "Content-Type": "application/json" }},
            body: JSON.stringify({{ filename: file.name, content_b64: btoa(bin) }})
          }});
          renderDatasetMeta(resp.active);
          showAction("Uploaded and validated real file: " + resp.active.dataset_name, "ok");
          document.getElementById("btn-partition").click();
        }} catch (err) {{ showAction("Upload rejected: " + err.message, "err"); }}
      }});
      document.getElementById("btn-partition").addEventListener("click", async function () {{
        const maxB = parseInt(document.getElementById("chunk-bytes").value, 10);
        try {{
          const plan = await api("/api/dashboard/datasets/partition", {{
            method: "POST", headers: {{ "Content-Type": "application/json" }},
            body: JSON.stringify({{ chunk_max_bytes: maxB }})
          }});
          renderPartitions(plan);
          showAction("Partitioned into " + plan.total_units + " non-overlapping chunks (integrity=" + (plan.integrity_ok ? "OK" : "FAIL") + ").", plan.integrity_ok ? "ok" : "err");
        }} catch (err) {{ showAction("Partition error: " + err.message, "err"); }}
      }});
      document.getElementById("btn-win-start").addEventListener("click", async function () {{
        try {{
          await api("/api/dashboard/worker/start", {{ method: "POST" }});
          showAction("Started real local Windows subprocess worker.", "ok");
          loadState();
        }} catch (err) {{ showAction("Failed to start Windows worker: " + err.message, "err"); }}
      }});
      document.getElementById("btn-win-stop").addEventListener("click", async function () {{
        try {{
          await api("/api/dashboard/worker/stop", {{ method: "POST" }});
          showAction("Stopped local Windows worker and unpaired its node.", "warn");
          loadState();
        }} catch (err) {{ showAction("Failed to stop Windows worker: " + err.message, "err"); }}
      }});
      document.getElementById("btn-submit").addEventListener("click", async function () {{
        if (submitInFlight) return;
        submitInFlight = true;
        const submitBtn = document.getElementById("btn-submit");
        submitBtn.disabled = true;
        const mode = document.getElementById("exec-mode").value;
        const maxB = parseInt(document.getElementById("chunk-bytes").value, 10);
        const idemKey = "ui-" + mode + "-" + Date.now() + "-" + Math.random().toString(16).slice(2, 10);
        try {{
          const resp = await api("/api/dashboard/tasks/submit", {{
            method: "POST", headers: {{ "Content-Type": "application/json" }},
            body: JSON.stringify({{ mode: mode, chunk_max_bytes: maxB, idempotency_key: idemKey }})
          }});
          selectedTaskId = resp.task.task_id;
          lastRenderedTaskId = null;
          selectedTaskTerminal = false;
          showAction("Submitted real task " + selectedTaskId + " (mode=" + mode + ", units=" + resp.units.length + ").", "ok");
          await loadState();
        }} catch (err) {{
          showAction("Task submission blocked (not auto-retried): " + err.message, "err");
        }} finally {{
          submitInFlight = false;
          submitBtn.disabled = false;
        }}
      }});
      document.getElementById("task-select").addEventListener("change", function (e) {{
        selectedTaskId = e.target.value;
        lastRenderedTaskId = null;
        selectedTaskTerminal = false;
        loadTaskDetail(selectedTaskId);
      }});
      document.getElementById("btn-cancel-task").addEventListener("click", async function () {{
        if (!selectedTaskId) return;
        try {{
          await api("/api/dashboard/tasks/" + encodeURIComponent(selectedTaskId) + "/cancel", {{ method: "POST" }});
          lastRenderedTaskId = null;
          selectedTaskTerminal = false;
          showAction("Cancelled task " + selectedTaskId, "warn");
          await loadState();
        }} catch (err) {{ showAction("Cancel failed: " + err.message, "err"); }}
      }});
      document.getElementById("btn-download-result").addEventListener("click", function () {{
        if (!selectedTaskId) return;
        window.location.href = "/api/dashboard/tasks/" + encodeURIComponent(selectedTaskId) + "/result/download";
      }});

      document.addEventListener("visibilitychange", function () {{
        if (document.hidden) {{
          clearPollTimer();
        }} else if (!pageUnloading) {{
          loadState();
        }}
      }});
      function cleanupPolling() {{
        pageUnloading = true;
        clearPollTimer();
        if (pendingAbort) {{
          try {{ pendingAbort.abort(); }} catch (_e) {{}}
          pendingAbort = null;
        }}
      }}
      window.addEventListener("beforeunload", cleanupPolling);
      window.addEventListener("pagehide", cleanupPolling);

      loadState();
    }})();
  </script>
</body>
</html>
"""
