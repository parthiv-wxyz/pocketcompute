"""Self-contained local admin console HTML and CSP for PocketCompute Stage 2."""

from __future__ import annotations

import html
import re

_NONCE_PATTERN = re.compile(r"^[A-Za-z0-9._+/=-]+$")


def _validate_nonce(nonce: str) -> str:
    if not nonce or not _NONCE_PATTERN.fullmatch(nonce):
        raise ValueError("CSP nonce must be a non-empty base64/URL-safe token")
    return nonce


def admin_csp(nonce: str) -> str:
    """Return the strict Content-Security-Policy header value for /admin."""
    safe_nonce = _validate_nonce(nonce)
    return (
        f"default-src 'none'; "
        f"script-src 'nonce-{safe_nonce}'; "
        f"style-src 'unsafe-inline'; "
        f"connect-src 'self'; "
        f"base-uri 'none'; "
        f"form-action 'none'; "
        f"frame-ancestors 'none'"
    )


def render_admin_html(nonce: str) -> str:
    """Render the self-contained admin console page with a per-request CSP nonce."""
    safe_nonce = html.escape(_validate_nonce(nonce), quote=True)
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>PocketCompute Coordinator Admin</title>
  <style>
    :root {{
      color-scheme: light dark;
      --bg: #f5f7fa;
      --surface: #ffffff;
      --border: #d5dce4;
      --text: #182230;
      --muted: #526071;
      --accent: #0b5fff;
      --accent-hover: #0849c7;
      --danger: #b42318;
      --danger-bg: #fef3f2;
      --warn-bg: #fff8e6;
      --warn-border: #e5b84b;
      --warn-text: #5f4200;
      --ok-bg: #ecfdf3;
      --ok-text: #067647;
      --chip-bg: #eef2f6;
      --chip-text: #344054;
    }}
    @media (prefers-color-scheme: dark) {{
      :root {{
        --bg: #0e141b;
        --surface: #161f29;
        --border: #2a3644;
        --text: #eef2f6;
        --muted: #98a6b8;
        --accent: #4c8dff;
        --accent-hover: #3576eb;
        --danger: #f97066;
        --danger-bg: #321818;
        --warn-bg: #2e2610;
        --warn-border: #8c6a1f;
        --warn-text: #f7d98c;
        --ok-bg: #11291e;
        --ok-text: #6ce9a6;
        --chip-bg: #233040;
        --chip-text: #d0d8e2;
      }}
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      font-family: system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.45;
    }}
    main {{
      max-width: 1120px;
      margin: 0 auto;
      padding: 20px;
    }}
    header {{
      display: flex;
      flex-wrap: wrap;
      align-items: baseline;
      justify-content: space-between;
      gap: 12px;
      margin-bottom: 16px;
    }}
    h1 {{
      font-size: 1.4rem;
      margin: 0;
    }}
    h2 {{
      font-size: 1.08rem;
      margin: 0 0 12px 0;
    }}
    .subtitle {{
      font-size: 0.88rem;
      color: var(--muted);
    }}
    .banner {{
      background: var(--warn-bg);
      border: 1px solid var(--warn-border);
      color: var(--warn-text);
      border-radius: 8px;
      padding: 12px 14px;
      margin-bottom: 16px;
      font-size: 0.92rem;
    }}
    .card {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 16px;
      margin-bottom: 16px;
    }}
    .auth-row {{
      display: flex;
      flex-wrap: wrap;
      gap: 10px;
      align-items: center;
    }}
    label {{
      font-weight: 600;
      font-size: 0.9rem;
    }}
    input[type="password"] {{
      flex: 1 1 280px;
      min-width: 200px;
      padding: 8px 10px;
      border-radius: 6px;
      border: 1px solid var(--border);
      background: var(--bg);
      color: var(--text);
      font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
      font-size: 0.9rem;
    }}
    button {{
      padding: 8px 13px;
      border-radius: 6px;
      border: 1px solid var(--border);
      background: var(--surface);
      color: var(--text);
      font-size: 0.86rem;
      font-weight: 600;
      cursor: pointer;
    }}
    button:hover:not(:disabled) {{
      border-color: var(--muted);
    }}
    button:disabled {{
      opacity: 0.55;
      cursor: not-allowed;
    }}
    button.primary {{
      background: var(--accent);
      border-color: var(--accent);
      color: #ffffff;
    }}
    button.primary:hover:not(:disabled) {{
      background: var(--accent-hover);
      border-color: var(--accent-hover);
    }}
    button.danger {{
      color: var(--danger);
      border-color: var(--danger);
      background: transparent;
    }}
    button.danger:hover:not(:disabled) {{
      background: var(--danger-bg);
    }}
    .status-bar {{
      border-radius: 8px;
      padding: 10px 12px;
      margin-bottom: 16px;
      font-size: 0.9rem;
      border: 1px solid var(--border);
      background: var(--surface);
    }}
    .status-bar.error {{
      background: var(--danger-bg);
      color: var(--danger);
      border-color: var(--danger);
    }}
    .status-bar.ok {{
      background: var(--ok-bg);
      color: var(--ok-text);
      border-color: var(--ok-text);
    }}
    .hidden {{
      display: none;
    }}
    .section-header {{
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      margin-bottom: 10px;
    }}
    .section-header h2 {{
      margin: 0;
    }}
    .table-wrap {{
      overflow-x: auto;
    }}
    table {{
      width: 100%;
      border-collapse: collapse;
      font-size: 0.87rem;
    }}
    th, td {{
      text-align: left;
      vertical-align: top;
      padding: 10px 8px;
      border-bottom: 1px solid var(--border);
    }}
    th {{
      color: var(--muted);
      font-weight: 600;
      white-space: nowrap;
    }}
    tr:last-child td {{
      border-bottom: none;
    }}
    .mono {{
      font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
      font-size: 0.82rem;
      word-break: break-all;
    }}
    .chip {{
      display: inline-block;
      padding: 2px 8px;
      border-radius: 999px;
      font-size: 0.78rem;
      font-weight: 600;
      background: var(--chip-bg);
      color: var(--chip-text);
      white-space: nowrap;
    }}
    .chip.ok {{
      background: var(--ok-bg);
      color: var(--ok-text);
    }}
    .chip.warn {{
      background: var(--warn-bg);
      color: var(--warn-text);
    }}
    .chip.danger {{
      background: var(--danger-bg);
      color: var(--danger);
    }}
    .actions {{
      display: flex;
      flex-wrap: wrap;
      gap: 6px;
      align-items: center;
    }}
    .sas-code {{
      display: inline-block;
      font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
      font-size: 0.95rem;
      font-weight: 700;
      letter-spacing: 0.04em;
      padding: 3px 8px;
      border-radius: 6px;
      background: var(--warn-bg);
      border: 1px solid var(--warn-border);
      color: var(--warn-text);
      white-space: nowrap;
    }}
    .sas-input {{
      width: 96px;
      padding: 6px 8px;
      border-radius: 6px;
      border: 1px solid var(--border);
      background: var(--bg);
      color: var(--text);
      font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
      font-size: 0.85rem;
    }}
    .cap-line {{
      color: var(--muted);
      font-size: 0.81rem;
      margin-top: 2px;
    }}
    .empty {{
      color: var(--muted);
      font-size: 0.9rem;
      padding: 8px 0;
    }}
    .note {{
      margin: 8px 0 0 0;
      font-size: 0.8rem;
      color: var(--muted);
    }}
  </style>
</head>
<body>
  <main>
    <header>
      <div>
        <h1>PocketCompute Coordinator Admin</h1>
        <div class="subtitle">Local pairing approval and device access management</div>
      </div>
      <div class="subtitle">Separate loopback-only admin listener</div>
    </header>

    <div class="banner" role="note">
      Loopback-only admin console (never exposed over USB ADB). Verify the 6-digit pairing code shown on the Android device before approving.
    </div>

    <section class="card" aria-label="Coordinator authentication">
      <div class="auth-row">
        <label for="admin-token">X-Coordinator-Token</label>
        <input
          id="admin-token"
          type="password"
          autocomplete="off"
          spellcheck="false"
          placeholder="Enter coordinator token (kept in memory only)"
        />
        <button id="connect-btn" class="primary" type="button">Connect</button>
        <button id="refresh-btn" type="button" disabled>Refresh</button>
        <button id="clear-btn" type="button" disabled>Clear</button>
      </div>
      <p class="note">
        The coordinator token is held only in page memory and is cleared when you close or reload this tab.
      </p>
    </section>

    <div id="status-bar" class="status-bar hidden" role="status" aria-live="polite"></div>

    <section class="card" aria-label="Realtime sync and USB transport">
      <div class="section-header">
        <h2>Realtime Sync &amp; USB Transport</h2>
        <span id="stream-state" class="chip">Disconnected</span>
      </div>
      <div id="transport-summary" class="empty">Connect to view live USB transport state.</div>
    </section>

    <section class="card" aria-label="Pending pairing requests">
      <div class="section-header">
        <h2>Pending Pairing Requests</h2>
        <span id="pairing-count" class="chip">0</span>
      </div>
      <div id="pairings-container" class="empty">Enter the coordinator token and click Connect.</div>
    </section>

    <section class="card" aria-label="Paired devices">
      <div class="section-header">
        <h2>Paired Devices</h2>
        <span id="nodes-count" class="chip">0</span>
      </div>
      <div id="nodes-container" class="empty">Enter the coordinator token and click Connect.</div>
    </section>
  </main>

  <script nonce="{safe_nonce}">
    (function () {{
      "use strict";

      let activeToken = "";
      let busy = false;
      let snapshotInFlight = false;
      let snapshotPending = false;
      let streamAbort = null;
      let reconnectTimer = null;
      let reconnectAttempt = 0;
      let snapshotTimer = null;
      let lastInstanceId = null;
      let lastSequence = 0;
      let streamGeneration = 0;
      let currentTransport = null;
      let currentRequests = [];
      let currentNodes = new Map();
      const sasDrafts = new Map();
      const MAX_RECONNECT_MS = 15000;
      const BASE_RECONNECT_MS = 1000;

      const tokenInput = document.getElementById("admin-token");
      const connectBtn = document.getElementById("connect-btn");
      const refreshBtn = document.getElementById("refresh-btn");
      const clearBtn = document.getElementById("clear-btn");
      const statusBar = document.getElementById("status-bar");
      const streamStateEl = document.getElementById("stream-state");
      const transportSummary = document.getElementById("transport-summary");
      const pairingsContainer = document.getElementById("pairings-container");
      const nodesContainer = document.getElementById("nodes-container");
      const pairingCount = document.getElementById("pairing-count");
      const nodesCount = document.getElementById("nodes-count");

      function setStreamBadge(label, kind) {{
        streamStateEl.textContent = label;
        streamStateEl.className = "chip" + (kind ? " " + kind : "");
      }}

      function renderTransport(transport) {{
        currentTransport = transport || null;
        clearChildren(transportSummary);
        if (!transport || typeof transport !== "object") {{
          transportSummary.className = "empty";
          transportSummary.textContent = "Transport telemetry unavailable.";
          return;
        }}
        transportSummary.className = "";
        const line = document.createElement("div");
        const stateText = transport.state || "disconnected";
        const chipClass = transport.forwarded ? "chip ok" : (stateText === "error" ? "chip danger" : "chip");
        line.appendChild(makeEl("span", chipClass, transport.forwarded ? "forwarded" : stateText));
        const parts = [];
        if (transport.serial) parts.push("Serial: " + transport.serial);
        if (transport.device_state) parts.push("ADB: " + transport.device_state);
        if (transport.selected_serial) parts.push("Selected: " + transport.selected_serial);
        if (parts.length > 0) {{
          line.appendChild(makeEl("span", "cap-line", "  " + parts.join(" · ")));
        }}
        transportSummary.appendChild(line);
        if (transport.last_error) {{
          transportSummary.appendChild(makeEl("div", "cap-line", "Note: " + transport.last_error));
        }}
      }}

      function applyImmediateNodeEvent(eventType, nodeId, payload, occurredAt) {{
        if (!nodeId) return false;
        if (eventType === "worker.removed") {{
          currentNodes.delete(nodeId);
          renderNodes(Array.from(currentNodes.values()));
          return true;
        }}
        const existing = currentNodes.get(nodeId);
        if (!existing) {{
          return false;
        }}
        const next = Object.assign({{}}, existing);
        if (eventType === "worker.websocket.connected") {{
          next.connected = true;
          next.status = "available";
          next.auth_phase = "ws_connected";
          next.last_seen_at = occurredAt || next.last_seen_at;
        }} else if (eventType === "worker.websocket.disconnected") {{
          next.connected = false;
          next.status = "offline";
          next.auth_phase = next.session_active ? "reconnecting" : "revoked";
        }} else if (eventType === "worker.heartbeat.updated") {{
          next.status = (payload && payload.status) || next.status;
          next.last_seen_at = (payload && payload.last_seen_at) || occurredAt || next.last_seen_at;
          if (payload && payload.source === "websocket") {{
            next.connected = true;
            next.auth_phase = "ws_connected";
          }}
        }} else if (eventType === "worker.authenticated") {{
          next.session_active = true;
          if (!next.connected) {{
            next.auth_phase = "authenticated";
          }}
        }} else if (eventType === "worker.session.renewed") {{
          next.session_active = true;
          if (!next.connected) {{
            next.auth_phase = "reconnecting";
          }}
        }} else if (eventType === "worker.session.revoked") {{
          next.session_active = false;
          next.connected = false;
          next.status = "offline";
          next.auth_phase = "revoked";
        }} else {{
          return false;
        }}
        currentNodes.set(nodeId, next);
        renderNodes(Array.from(currentNodes.values()));
        return true;
      }}

      function cancelStreamTimers() {{
        if (reconnectTimer !== null) {{
          clearTimeout(reconnectTimer);
          reconnectTimer = null;
        }}
        if (snapshotTimer !== null) {{
          clearTimeout(snapshotTimer);
          snapshotTimer = null;
        }}
      }}

      function stopEventStream(resetBadge) {{
        streamGeneration += 1;
        cancelStreamTimers();
        if (streamAbort) {{
          try {{
            streamAbort.abort();
          }} catch (_err) {{}}
          streamAbort = null;
        }}
        if (resetBadge) {{
          setStreamBadge("Disconnected", "");
        }}
      }}

      function scheduleSnapshotRefresh() {{
        if (!activeToken) return;
        if (snapshotInFlight) {{
          snapshotPending = true;
          return;
        }}
        if (snapshotTimer !== null) return;
        snapshotTimer = setTimeout(function () {{
          snapshotTimer = null;
          refreshAll(true);
        }}, 50);
      }}

      function applyEventEnvelope(eventName, data) {{
        if (!data || typeof data !== "object") return;
        if (eventName === "stream.ready") {{
          if (data.instance_id && data.instance_id !== lastInstanceId) {{
            lastInstanceId = data.instance_id;
            lastSequence = 0;
          }}
          reconnectAttempt = 0;
          setStreamBadge("Live", "ok");
          scheduleSnapshotRefresh();
          return;
        }}
        if (eventName === "resync.required") {{
          setStreamBadge("Reconnecting", "warn");
          lastSequence = 0;
          scheduleSnapshotRefresh();
          return;
        }}
        if (eventName === "stream.closed") {{
          setStreamBadge("Disconnected", "danger");
          setStatus("Coordinator stopped or closed the event stream. Reconnecting...", "error");
          return;
        }}
        if (eventName !== "state.event") return;
        const incomingInstance = data.instance_id || null;
        const incomingSeq = typeof data.sequence === "number" ? data.sequence : 0;
        if (incomingInstance && lastInstanceId && incomingInstance !== lastInstanceId) {{
          lastInstanceId = incomingInstance;
          lastSequence = 0;
          scheduleSnapshotRefresh();
          return;
        }}
        if (incomingSeq > 0) {{
          if (incomingSeq <= lastSequence) {{
            return;
          }}
          const hasGap = lastSequence > 0 && incomingSeq > lastSequence + 1;
          lastInstanceId = incomingInstance || lastInstanceId;
          lastSequence = incomingSeq;
          if (hasGap) {{
            scheduleSnapshotRefresh();
            return;
          }}
        }}
        if (data.event_type === "coordinator.stopped") {{
          setStreamBadge("Disconnected", "danger");
          setStatus("Coordinator is stopping. Waiting to reconnect...", "error");
          return;
        }}
        if (data.event_type === "worker.transport.connected" || data.event_type === "worker.transport.disconnected") {{
          renderTransport(data.payload || null);
          renderNodes(Array.from(currentNodes.values()));
          scheduleSnapshotRefresh();
          return;
        }}
        applyImmediateNodeEvent(data.event_type, data.node_id || null, data.payload || null, data.occurred_at || null);
        scheduleSnapshotRefresh();
      }}

      function scheduleReconnect(gen) {{
        if (!activeToken || gen !== streamGeneration) return;
        const delay = Math.min(BASE_RECONNECT_MS * Math.pow(2, reconnectAttempt), MAX_RECONNECT_MS);
        reconnectAttempt += 1;
        setStreamBadge("Reconnecting", "warn");
        reconnectTimer = setTimeout(function () {{
          reconnectTimer = null;
          if (activeToken && gen === streamGeneration) {{
            startEventStream(gen);
          }}
        }}, delay);
      }}

      async function startEventStream(expectedGen) {{
        if (!activeToken) return;
        const gen = typeof expectedGen === "number" ? expectedGen : (streamGeneration + 1);
        streamGeneration = gen;
        if (streamAbort) {{
          try {{
            streamAbort.abort();
          }} catch (_err) {{}}
        }}
        const controller = new AbortController();
        streamAbort = controller;
        setStreamBadge(reconnectAttempt > 0 ? "Reconnecting" : "Connecting", "warn");
        try {{
          const response = await fetch("/api/v1/events/stream", {{
            method: "GET",
            headers: {{
              "X-Coordinator-Token": activeToken,
              "Accept": "text/event-stream"
            }},
            cache: "no-store",
            credentials: "same-origin",
            signal: controller.signal
          }});
          if (gen !== streamGeneration || !activeToken) return;
          if (response.status === 401 || response.status === 403) {{
            setStreamBadge("Unauthorized", "danger");
            setStatus("Event stream authentication rejected (HTTP " + response.status + "). Check coordinator token.", "error");
            return;
          }}
          if (!response.ok || !response.body) {{
            throw new Error("Stream unavailable (HTTP " + response.status + ")");
          }}
          const reader = response.body.getReader();
          const decoder = new TextDecoder("utf-8");
          let buffer = "";
          while (gen === streamGeneration && activeToken) {{
            const chunk = await reader.read();
            if (chunk.done) break;
            buffer += decoder.decode(chunk.value, {{ stream: true }});
            let sepIdx;
            while ((sepIdx = buffer.indexOf("\\n\\n")) !== -1) {{
              const rawFrame = buffer.slice(0, sepIdx);
              buffer = buffer.slice(sepIdx + 2);
              const lines = rawFrame.split("\\n");
              let eventName = "message";
              const dataLines = [];
              for (let i = 0; i < lines.length; i += 1) {{
                const line = lines[i].replace(/\\r$/, "");
                if (!line || line.startsWith(":")) continue;
                if (line.startsWith("event:")) {{
                  eventName = line.slice(6).trim();
                }} else if (line.startsWith("data:")) {{
                  dataLines.push(line.slice(5).trim());
                }}
              }}
              if (dataLines.length > 0) {{
                try {{
                  applyEventEnvelope(eventName, JSON.parse(dataLines.join("\\n")));
                }} catch (_parseErr) {{
                  // Ignore malformed event payload and wait for snapshot recovery.
                }}
              }}
            }}
          }}
        }} catch (err) {{
          if (err && err.name === "AbortError") {{
            return;
          }}
          if (gen !== streamGeneration || !activeToken) return;
          setStatus("Live event stream disconnected; retrying...", "error");
        }} finally {{
          if (streamAbort === controller) {{
            streamAbort = null;
          }}
        }}
        if (gen === streamGeneration && activeToken) {{
          scheduleReconnect(gen);
        }}
      }}

      function setStatus(message, kind) {{
        if (!message) {{
          statusBar.textContent = "";
          statusBar.className = "status-bar hidden";
          return;
        }}
        statusBar.textContent = message;
        statusBar.className = "status-bar" + (kind ? " " + kind : "");
      }}

      function clearChildren(node) {{
        node.replaceChildren();
      }}

      function makeEl(tag, className, text) {{
        const el = document.createElement(tag);
        if (className) {{
          el.className = className;
        }}
        if (text !== undefined && text !== null) {{
          el.textContent = String(text);
        }}
        return el;
      }}

      function formatBytes(value) {{
        if (typeof value !== "number" || !Number.isFinite(value) || value < 0) {{
          return null;
        }}
        const units = ["B", "KiB", "MiB", "GiB", "TiB"];
        let num = value;
        let idx = 0;
        while (num >= 1024 && idx < units.length - 1) {{
          num /= 1024;
          idx += 1;
        }}
        return num.toFixed(idx === 0 ? 0 : 1) + " " + units[idx];
      }}

      function formatTimestamp(value) {{
        if (!value) {{
          return "never";
        }}
        const parsed = new Date(value);
        if (Number.isNaN(parsed.getTime())) {{
          return String(value);
        }}
        return parsed.toISOString();
      }}

      function setBusy(state) {{
        busy = state;
        const hasToken = activeToken.length > 0;
        connectBtn.disabled = state;
        refreshBtn.disabled = state || !hasToken;
        clearBtn.disabled = state || !hasToken;
      }}

      async function apiFetch(path, options) {{
        if (!activeToken) {{
          throw new Error("Coordinator token is required.");
        }}
        const headers = Object.assign(
          {{ "X-Coordinator-Token": activeToken }},
          options && options.headers ? options.headers : {{}}
        );
        const init = Object.assign({{}}, options, {{
          headers: headers,
          cache: "no-store",
          credentials: "same-origin"
        }});
        const response = await fetch(path, init);
        let payload = null;
        const contentType = response.headers.get("content-type") || "";
        if (contentType.includes("application/json")) {{
          try {{
            payload = await response.json();
          }} catch (_err) {{
            payload = null;
          }}
        }}
        if (!response.ok) {{
          const apiErr = payload && payload.error ? payload.error : null;
          const code = apiErr && apiErr.code ? apiErr.code : "http_" + response.status;
          const msg = apiErr && apiErr.message ? apiErr.message : "Request failed";
          throw new Error(msg + " (" + code + ", HTTP " + response.status + ")");
        }}
        return payload;
      }}

      function buildCapabilityCell(profile) {{
        const td = document.createElement("td");
        if (!profile || typeof profile !== "object") {{
          td.appendChild(makeEl("span", "cap-line", "Not provided"));
          return td;
        }}
        const osParts = [profile.os_name, profile.os_version].filter(Boolean);
        if (osParts.length > 0) {{
          td.appendChild(makeEl("div", "cap-line", "OS: " + osParts.join(" ")));
        }}
        const cpuBits = [];
        if (profile.cpu_architecture) cpuBits.push(profile.cpu_architecture);
        if (profile.logical_cores) cpuBits.push(profile.logical_cores + " logical cores");
        if (profile.physical_cores) cpuBits.push(profile.physical_cores + " physical");
        if (profile.cpu_model) cpuBits.push(profile.cpu_model);
        if (cpuBits.length > 0) {{
          td.appendChild(makeEl("div", "cap-line", "CPU: " + cpuBits.join(" · ")));
        }}
        const totalRam = formatBytes(profile.total_memory_bytes);
        const availRam = formatBytes(profile.available_memory_bytes);
        if (totalRam) {{
          const ramText = availRam ? availRam + " free / " + totalRam : totalRam;
          td.appendChild(makeEl("div", "cap-line", "RAM: " + ramText));
        }}
        const envBits = [];
        if (typeof profile.battery_percent === "number") {{
          const chargeLabel = profile.charging === true ? " charging" : (profile.charging === false ? " discharging" : "");
          envBits.push("Battery " + Math.round(profile.battery_percent) + "%" + chargeLabel);
        }}
        if (profile.thermal_state) {{
          envBits.push("Thermal " + profile.thermal_state);
        }}
        if (envBits.length > 0) {{
          td.appendChild(makeEl("div", "cap-line", envBits.join(" · ")));
        }}
        if (!td.firstChild) {{
          td.appendChild(makeEl("span", "cap-line", "Not provided"));
        }}
        return td;
      }}

      function normalizeSasCode(value) {{
        const digits = String(value || "").replace(/[^0-9]/g, "");
        if (digits.length !== 6) {{
          return null;
        }}
        return digits.slice(0, 3) + "-" + digits.slice(3, 6);
      }}

      function renderPairings(requests) {{
        clearChildren(pairingsContainer);
        currentRequests = Array.isArray(requests) ? requests : [];
        const items = currentRequests;
        const activeIds = new Set(items.map(function (item) {{ return item.request_id; }}));
        Array.from(sasDrafts.keys()).forEach(function (reqId) {{
          if (!activeIds.has(reqId)) {{
            sasDrafts.delete(reqId);
          }}
        }});
        pairingCount.textContent = String(items.length);
        if (items.length === 0) {{
          pairingsContainer.className = "empty";
          pairingsContainer.textContent = "No pending pairing requests.";
          return;
        }}
        pairingsContainer.className = "table-wrap";
        const table = document.createElement("table");
        const thead = document.createElement("thead");
        const headRow = document.createElement("tr");
        ["Device", "Node ID", "Verification Code", "Versions", "Status", "Expires", "Capabilities", "Actions"].forEach(function (label) {{
          headRow.appendChild(makeEl("th", "", label));
        }});
        thead.appendChild(headRow);
        table.appendChild(thead);

        const tbody = document.createElement("tbody");
        items.forEach(function (req) {{
          const tr = document.createElement("tr");
          tr.appendChild(makeEl("td", "", req.display_name || "Unknown device"));
          tr.appendChild(makeEl("td", "mono", req.node_id || ""));

          const sasTd = document.createElement("td");
          const expectedCode = typeof req.verification_code === "string" && req.verification_code.length > 0
            ? req.verification_code
            : null;
          if (expectedCode) {{
            sasTd.appendChild(makeEl("span", "sas-code", expectedCode));
            sasTd.appendChild(makeEl("div", "cap-line", "Must match Android"));
          }} else {{
            sasTd.appendChild(makeEl("span", "cap-line", "Legacy (none)"));
          }}
          tr.appendChild(sasTd);

          const verTd = document.createElement("td");
          verTd.appendChild(makeEl("div", "", "Agent: " + (req.agent_version || "unknown")));
          verTd.appendChild(makeEl("div", "cap-line", "Protocol: " + (req.protocol_version || "unknown")));
          tr.appendChild(verTd);

          const statusTd = document.createElement("td");
          const statusClass = req.status === "approved" ? "chip ok" : (req.status === "pending" ? "chip warn" : "chip");
          statusTd.appendChild(makeEl("span", statusClass, req.status || "unknown"));
          tr.appendChild(statusTd);

          tr.appendChild(makeEl("td", "mono", formatTimestamp(req.expires_at)));
          tr.appendChild(buildCapabilityCell(req.capability_profile));

          const actionsTd = document.createElement("td");
          const actions = makeEl("div", "actions");
          if (req.status === "pending") {{
            const approveBtn = makeEl("button", "primary", "Approve");
            approveBtn.type = "button";
            if (expectedCode) {{
              const sasInput = document.createElement("input");
              sasInput.type = "text";
              sasInput.className = "sas-input";
              sasInput.maxLength = 7;
              sasInput.autocomplete = "off";
              sasInput.spellcheck = false;
              sasInput.placeholder = "NNN-NNN";
              sasInput.setAttribute("aria-label", "Confirm verification code for " + (req.node_id || "device"));
              sasInput.value = sasDrafts.get(req.request_id) || "";
              const hintEl = makeEl("span", "cap-line", "");

              const syncApproveState = function () {{
                const draft = sasInput.value;
                sasDrafts.set(req.request_id, draft);
                const normalized = normalizeSasCode(draft);
                if (!draft.trim()) {{
                  approveBtn.disabled = true;
                  hintEl.textContent = "Enter matching code";
                }} else if (normalized !== expectedCode) {{
                  approveBtn.disabled = true;
                  hintEl.textContent = "Code mismatch";
                }} else {{
                  approveBtn.disabled = false;
                  hintEl.textContent = "Code matched";
                }}
              }};
              sasInput.addEventListener("input", syncApproveState);
              syncApproveState();
              approveBtn.addEventListener("click", function () {{
                const normalized = normalizeSasCode(sasInput.value);
                if (normalized !== expectedCode) {{
                  setStatus("Verification code must match the device before approving.", "error");
                  return;
                }}
                confirmPairing(req.request_id, req.node_id, true, normalized);
              }});
              actions.appendChild(sasInput);
              actions.appendChild(approveBtn);
              actions.appendChild(hintEl);
            }} else {{
              approveBtn.addEventListener("click", function () {{
                confirmPairing(req.request_id, req.node_id, true, null);
              }});
              actions.appendChild(approveBtn);
              actions.appendChild(makeEl("span", "cap-line", "No SAS (legacy)"));
            }}
            const rejectBtn = makeEl("button", "danger", "Reject");
            rejectBtn.type = "button";
            rejectBtn.addEventListener("click", function () {{
              confirmPairing(req.request_id, req.node_id, false, null);
            }});
            actions.appendChild(rejectBtn);
          }} else if (req.status === "approved") {{
            actions.appendChild(makeEl("span", "cap-line", "Awaiting worker claim"));
            const cancelBtn = makeEl("button", "danger", "Cancel");
            cancelBtn.type = "button";
            cancelBtn.addEventListener("click", function () {{
              confirmPairing(req.request_id, req.node_id, false, null);
            }});
            actions.appendChild(cancelBtn);
          }} else {{
            actions.appendChild(makeEl("span", "cap-line", "No actions"));
          }}
          actionsTd.appendChild(actions);
          tr.appendChild(actionsTd);

          tbody.appendChild(tr);
        }});
        table.appendChild(tbody);
        pairingsContainer.appendChild(table);
      }}

      function resolveWorkerBadge(node) {{
        if (node.connected) {{
          return {{ label: "ws connected", cls: "chip ok" }};
        }}
        if (!node.session_active) {{
          if (node.status === "pending") {{
            return {{ label: "awaiting claim", cls: "chip warn" }};
          }}
          return {{ label: "revoked / inactive", cls: "chip danger" }};
        }}
        if (node.auth_phase === "authenticated") {{
          return {{ label: "authenticated", cls: "chip ok" }};
        }}
        if (node.auth_phase === "reconnecting" || (currentTransport && currentTransport.forwarded)) {{
          return {{ label: "connecting / reconnecting", cls: "chip warn" }};
        }}
        return {{ label: "disconnected", cls: "chip" }};
      }}

      function renderNodes(nodes) {{
        clearChildren(nodesContainer);
        const items = Array.isArray(nodes) ? nodes : [];
        const deduped = new Map();
        items.forEach(function (item) {{
          if (item && item.node_id) {{
            deduped.set(item.node_id, item);
          }}
        }});
        currentNodes = deduped;
        const uniqueItems = Array.from(deduped.values());
        nodesCount.textContent = String(uniqueItems.length);
        if (uniqueItems.length === 0) {{
          nodesContainer.className = "empty";
          nodesContainer.textContent = "No paired devices yet.";
          return;
        }}
        nodesContainer.className = "table-wrap";
        const table = document.createElement("table");
        const thead = document.createElement("thead");
        const headRow = document.createElement("tr");
        ["Device", "Node ID", "Status", "Session", "Last Seen", "Protocol", "Actions"].forEach(function (label) {{
          headRow.appendChild(makeEl("th", "", label));
        }});
        thead.appendChild(headRow);
        table.appendChild(thead);

        const tbody = document.createElement("tbody");
        uniqueItems.forEach(function (node) {{
          const tr = document.createElement("tr");
          tr.appendChild(makeEl("td", "", node.display_name || "Unknown device"));
          tr.appendChild(makeEl("td", "mono", node.node_id || ""));

          const stateTd = document.createElement("td");
          const badge = resolveWorkerBadge(node);
          stateTd.appendChild(makeEl("span", badge.cls, badge.label));
          stateTd.appendChild(makeEl("div", "cap-line", "Worker status: " + (node.status || "unknown")));
          tr.appendChild(stateTd);

          const sessTd = document.createElement("td");
          sessTd.appendChild(makeEl("span", node.session_active ? "chip ok" : "chip danger", node.session_active ? "active" : "inactive"));
          tr.appendChild(sessTd);

          tr.appendChild(makeEl("td", "mono", formatTimestamp(node.last_seen_at)));
          tr.appendChild(makeEl("td", "mono", node.protocol_version || "unknown"));

          const actionsTd = document.createElement("td");
          const actions = makeEl("div", "actions");
          const revokeBtn = makeEl("button", "", "Revoke Access");
          revokeBtn.type = "button";
          revokeBtn.addEventListener("click", function () {{
            revokeNodeSessions(node.node_id);
          }});
          const unpairBtn = makeEl("button", "danger", "Unpair");
          unpairBtn.type = "button";
          unpairBtn.addEventListener("click", function () {{
            unpairNode(node.node_id);
          }});
          actions.appendChild(revokeBtn);
          actions.appendChild(unpairBtn);
          actionsTd.appendChild(actions);
          tr.appendChild(actionsTd);

          tbody.appendChild(tr);
        }});
        table.appendChild(tbody);
        nodesContainer.appendChild(table);
      }}

      async function refreshAll(silentSuccess) {{
        if (!activeToken) return false;
        if (snapshotInFlight) {{
          snapshotPending = true;
          return true;
        }}
        snapshotInFlight = true;
        if (!silentSuccess) {{
          setBusy(true);
        }}
        const requestToken = activeToken;
        try {{
          const snapshot = await apiFetch("/api/v1/admin/snapshot", {{ method: "GET" }});
          if (activeToken !== requestToken) {{
            return false;
          }}
          if (snapshot && snapshot.instance_id) {{
            if (lastInstanceId && snapshot.instance_id === lastInstanceId) {{
              if (typeof snapshot.sequence === "number" && snapshot.sequence < lastSequence) {{
                // Ignore stale out-of-order snapshot; trigger one fresh catch-up.
                snapshotPending = true;
                return true;
              }}
            }} else {{
              lastSequence = 0;
            }}
            lastInstanceId = snapshot.instance_id;
            if (typeof snapshot.sequence === "number" && snapshot.sequence > lastSequence) {{
              lastSequence = snapshot.sequence;
            }}
          }}
          renderTransport(snapshot && snapshot.transport);
          renderPairings(snapshot && snapshot.requests);
          renderNodes(snapshot && snapshot.nodes);
          if (!silentSuccess) {{
            setStatus("Refreshed pairing requests, devices, and transport state.", "ok");
          }}
          return true;
        }} catch (err) {{
          if (!silentSuccess) {{
            setStatus(err && err.message ? err.message : "Failed to load coordinator state.", "error");
          }}
          return false;
        }} finally {{
          snapshotInFlight = false;
          if (!silentSuccess) {{
            setBusy(false);
          }}
          if (snapshotPending && activeToken === requestToken) {{
            snapshotPending = false;
            scheduleSnapshotRefresh();
          }}
        }}
      }}

      async function confirmPairing(requestId, nodeId, approve, verificationCode) {{
        if (busy || !activeToken) return;
        setBusy(true);
        try {{
          const payload = {{
            request_id: requestId,
            node_id: nodeId,
            approve: Boolean(approve)
          }};
          if (verificationCode) {{
            payload.verification_code = verificationCode;
          }}
          await apiFetch("/api/v1/pair/confirm", {{
            method: "POST",
            headers: {{ "Content-Type": "application/json" }},
            body: JSON.stringify(payload)
          }});
          sasDrafts.delete(requestId);
          setStatus((approve ? "Approved" : "Rejected") + " pairing request for " + nodeId + ".", "ok");
        }} catch (err) {{
          setStatus(err && err.message ? err.message : "Pairing confirmation failed.", "error");
        }} finally {{
          setBusy(false);
        }}
        await refreshAll(true);
      }}

      async function revokeNodeSessions(nodeId) {{
        if (busy || !activeToken) return;
        setBusy(true);
        try {{
          const res = await apiFetch("/api/v1/nodes/" + encodeURIComponent(nodeId) + "/sessions/revoke", {{
            method: "POST"
          }});
          const count = res && typeof res.revoked_sessions === "number" ? res.revoked_sessions : 0;
          setStatus("Revoked " + count + " session(s) for " + nodeId + ".", "ok");
        }} catch (err) {{
          setStatus(err && err.message ? err.message : "Failed to revoke sessions.", "error");
        }} finally {{
          setBusy(false);
        }}
        await refreshAll(true);
      }}

      async function unpairNode(nodeId) {{
        if (busy || !activeToken) return;
        if (!window.confirm("Unpair device " + nodeId + " and revoke all access?")) {{
          return;
        }}
        setBusy(true);
        try {{
          await apiFetch("/api/v1/nodes/" + encodeURIComponent(nodeId), {{
            method: "DELETE"
          }});
          setStatus("Unpaired device " + nodeId + ".", "ok");
        }} catch (err) {{
          setStatus(err && err.message ? err.message : "Failed to unpair device.", "error");
        }} finally {{
          setBusy(false);
        }}
        await refreshAll(true);
      }}

      connectBtn.addEventListener("click", async function () {{
        const candidate = tokenInput.value.trim();
        if (!candidate) {{
          setStatus("Enter a coordinator token first.", "error");
          return;
        }}
        stopEventStream(false);
        activeToken = candidate;
        tokenInput.value = "";
        lastInstanceId = null;
        lastSequence = 0;
        reconnectAttempt = 0;
        setBusy(false);
        const ok = await refreshAll(false);
        if (ok && activeToken === candidate) {{
          startEventStream();
        }} else {{
          setStreamBadge("Disconnected", "danger");
        }}
      }});

      tokenInput.addEventListener("keydown", function (ev) {{
        if (ev.key === "Enter") {{
          ev.preventDefault();
          connectBtn.click();
        }}
      }});

      refreshBtn.addEventListener("click", function () {{
        refreshAll(false);
      }});

      clearBtn.addEventListener("click", function () {{
        stopEventStream(true);
        activeToken = "";
        tokenInput.value = "";
        lastInstanceId = null;
        lastSequence = 0;
        reconnectAttempt = 0;
        currentTransport = null;
        currentRequests = [];
        currentNodes = new Map();
        sasDrafts.clear();
        snapshotPending = false;
        pairingCount.textContent = "0";
        nodesCount.textContent = "0";
        transportSummary.className = "empty";
        transportSummary.textContent = "Token cleared from memory.";
        pairingsContainer.className = "empty";
        pairingsContainer.textContent = "Token cleared from memory.";
        nodesContainer.className = "empty";
        nodesContainer.textContent = "Token cleared from memory.";
        setStatus("Coordinator token cleared from page memory.", "");
        setBusy(false);
      }});
    }})();
  </script>
</body>
</html>
"""
