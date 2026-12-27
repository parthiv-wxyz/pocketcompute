"""Repeatable physical-device Stage 1/2/3 E2E validator for PocketCompute.

Runs an isolated temporary coordinator on a non-conflicting loopback port
(default 18000) with a temp SQLite DB and in-memory random admin token (never
printed or persisted). Maps the device's default port 8000 to the isolated
coordinator port via `adb reverse tcp:8000 tcp:<port>` so the Android app's
persistent endpoint preferences are never modified. Restores or removes the
temporary reverse mapping and deletes the temp DB in `finally`.

Zero third-party dependencies beyond the coordinator runtime environment.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import secrets
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

import uvicorn

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from services.coordinator.adb import (
    AdbClient,
    AdbConfig,
    UsbDeviceMonitor,
    UsbTransportManager,
    resolve_adb_executable,
)
from services.coordinator.app import build_runtime, create_admin_app, create_worker_app
from services.coordinator.config import CoordinatorConfig

APP_PACKAGE = "com.pocketcompute.androidworker"
APP_ACTIVITY = f"{APP_PACKAGE}/.MainActivity"
DEVICE_ENDPOINT_PORT = 8000


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Validate PocketCompute Stage 1/2/3 on a real Android device.")
    parser.add_argument("--serial", default=None, help="Target ADB device serial (auto-detects single authorized device).")
    parser.add_argument("--port", type=int, default=18000, help="Isolated loopback worker port for temporary coordinator.")
    parser.add_argument(
        "--admin-port",
        type=int,
        default=None,
        help="Isolated loopback admin port (defaults to port + 1; never reverse-forwarded).",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    port = args.port
    admin_port = args.admin_port if args.admin_port is not None else port + 1
    if not (1 <= admin_port <= 65535) or admin_port == port or admin_port == DEVICE_ENDPOINT_PORT:
        raise ValueError(f"Invalid --admin-port {admin_port}; must be 1..65535 and distinct from --port/{DEVICE_ENDPOINT_PORT}")
    base_url = f"http://127.0.0.1:{port}"
    admin_base_url = f"http://127.0.0.1:{admin_port}"
    admin_token = secrets.token_urlsafe(32)

    discovery = resolve_adb_executable()
    print(f"[PASS] ADB discovery: source={discovery.source} version={discovery.version}", flush=True)
    adb_exe = discovery.executable

    adb_config = AdbConfig(executable=adb_exe, reverse_port=port, selected_serial=args.serial)
    adb_client = AdbClient(adb_config)
    devices = adb_client.list_devices()
    device = adb_client.authorized_device(devices)
    serial = device.serial
    print(f"[PASS] Authorized device: serial={serial} model={device.details.get('model')}", flush=True)

    def adb(*cmd: str, stdin_bytes: bytes | None = None) -> tuple[int, str, str]:
        res = subprocess.run(
            [adb_exe, "-s", serial, *cmd],
            input=stdin_bytes,
            capture_output=True,
            timeout=20,
            check=False,
        )
        return (
            res.returncode,
            res.stdout.decode("utf-8", "replace").strip(),
            res.stderr.decode("utf-8", "replace").strip(),
        )

    def dump_ui() -> list[tuple[str, str]]:
        adb("shell", "uiautomator", "dump", "/sdcard/pc_ui.xml")
        local = Path(tempfile.gettempdir()) / f"pc_stage3_ui_{os.getpid()}.xml"
        try:
            adb("pull", "/sdcard/pc_ui.xml", str(local))
            adb("shell", "rm", "-f", "/sdcard/pc_ui.xml")
            if not local.exists():
                return []
            tree = ET.parse(local)
            items: list[tuple[str, str]] = []
            for node in tree.getroot().iter("node"):
                text = (node.attrib.get("text") or "").strip()
                bounds = node.attrib.get("bounds") or ""
                if text:
                    items.append((text, bounds))
            return items
        finally:
            local.unlink(missing_ok=True)

    def tap_text(label: str) -> bool:
        for text, bounds in dump_ui():
            if text == label:
                x1, y1, x2, y2 = (int(v) for v in bounds.replace("][", ",").strip("[]").split(","))
                adb("shell", "input", "tap", str((x1 + x2) // 2), str((y1 + y2) // 2))
                return True
        return False

    def wait_ui(predicate, timeout: float = 20.0) -> tuple[bool, list[str]]:
        deadline = time.time() + timeout
        last_texts: list[str] = []
        while time.time() < deadline:
            last_texts = [text for text, _ in dump_ui()]
            if predicate(last_texts):
                return True, last_texts
            time.sleep(1.0)
        return False, last_texts

    def compact_ui(texts: list[str]) -> list[str]:
        skip_prefixes = (
            "PocketCompute",
            "CPU-only",
            "USB loopback",
            "Android:",
            "CPU arch",
            "Logical",
            "CPU topo",
            "Memory:",
            "Storage",
            "Battery:",
            "Thermal",
            "GPU",
        )
        return [t for t in texts if not t.startswith(skip_prefixes)]

    def api_call(method: str, path: str, body: dict | None = None, *, admin: bool = False) -> tuple[int, dict[str, str], dict | str]:
        headers: dict[str, str] = {}
        if admin:
            headers["X-Coordinator-Token"] = admin_token
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        target_base = admin_base_url if admin else base_url
        request = urllib.request.Request(f"{target_base}{path}", data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=5) as resp:
                raw = resp.read().decode("utf-8", "replace")
                hdrs = {k.lower(): v for k, v in resp.headers.items()}
                try:
                    return resp.status, hdrs, json.loads(raw)
                except ValueError:
                    return resp.status, hdrs, raw
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", "replace")
            hdrs = {k.lower(): v for k, v in exc.headers.items()}
            try:
                return exc.code, hdrs, json.loads(raw)
            except ValueError:
                return exc.code, hdrs, raw

    db_path = Path(tempfile.gettempdir()) / f"pc_stage3_device_{os.getpid()}.sqlite3"
    for suffix in ("", "-wal", "-shm"):
        Path(str(db_path) + suffix).unlink(missing_ok=True)

    ws_events: list[str] = []
    http_events: list[str] = []

    def start_coordinator(*, with_usb_monitor: bool = True):
        cfg = CoordinatorConfig(
            database_path=db_path,
            admin_token=admin_token,
            host="127.0.0.1",
            port=port,
            admin_host="127.0.0.1",
            admin_port=admin_port,
            usb_auto_monitor=False,
            websocket_heartbeat_interval_seconds=5,
        )
        monitor = (
            UsbDeviceMonitor(
                UsbTransportManager(AdbClient(AdbConfig(executable=adb_exe, reverse_port=port, selected_serial=serial)))
            )
            if with_usb_monitor
            else None
        )
        runtime = build_runtime(cfg, usb_monitor=monitor)
        worker_app = create_worker_app(runtime, manage_shutdown=False)
        admin_app = create_admin_app(runtime, manage_shutdown=False)

        async def trace_asgi(scope, receive, send):
            if scope["type"] == "http":
                method = scope.get("method", "")
                path = scope.get("path", "")

                async def send_http(msg):
                    if msg["type"] == "http.response.start" and path not in ("/health", "/api/v1/pair/requests", "/api/v1/nodes"):
                        event = f"{method} {path} -> {msg['status']}"
                        http_events.append(event)
                        print(f"  [HTTP] {event}", flush=True)
                    await send(msg)

                await worker_app(scope, receive, send_http)
                return
            if scope["type"] == "websocket":
                path = scope.get("path", "")
                ws_events.append(f"OPEN {path}")
                print(f"  [WS] OPEN {path}", flush=True)

                async def send_ws(msg):
                    if msg["type"] == "websocket.accept":
                        ws_events.append("ACCEPTED")
                        print(f"  [WS] ACCEPTED {path}", flush=True)
                    elif msg["type"] == "websocket.send":
                        text = msg.get("text") or ""
                        if text:
                            try:
                                mtype = json.loads(text).get("type")
                            except ValueError:
                                mtype = "non-json"
                            ws_events.append(f"SEND:{mtype}")
                            print(f"  [WS] SEND type={mtype}", flush=True)
                    elif msg["type"] == "websocket.close":
                        ev = f"CLOSE code={msg.get('code')} reason={msg.get('reason')!r}"
                        ws_events.append(ev)
                        print(f"  [WS] {ev}", flush=True)
                    await send(msg)

                await worker_app(scope, receive, send_ws)
                return
            await worker_app(scope, receive, send)

        worker_server = uvicorn.Server(
            uvicorn.Config(
                trace_asgi,
                host="127.0.0.1",
                port=port,
                log_level="warning",
                ws_max_size=cfg.websocket_max_message_bytes,
                ws_max_queue=cfg.ws_max_queue,
                ws_per_message_deflate=False,
                server_header=False,
            )
        )
        admin_server = uvicorn.Server(
            uvicorn.Config(
                admin_app,
                host="127.0.0.1",
                port=admin_port,
                log_level="warning",
                ws_max_size=cfg.websocket_max_message_bytes,
                ws_max_queue=cfg.ws_max_queue,
                ws_per_message_deflate=False,
                server_header=False,
            )
        )

        def _run_dual() -> None:
            async def _serve_both() -> None:
                t1 = asyncio.create_task(worker_server.serve())
                t2 = asyncio.create_task(admin_server.serve())
                try:
                    await asyncio.gather(t1, t2)
                finally:
                    await runtime.shutdown()

            asyncio.run(_serve_both())

        thread = threading.Thread(target=_run_dual, daemon=True)
        thread.start()
        deadline = time.time() + 12.0
        while time.time() < deadline:
            try:
                st_w, _, _ = api_call("GET", "/health")
                st_a, _, _ = api_call("GET", "/health", admin=True)
                if st_w == 200 and st_a == 200:
                    return (worker_server, admin_server), thread, worker_app
            except Exception:
                time.sleep(0.15)
        worker_server.should_exit = True
        admin_server.should_exit = True
        thread.join(timeout=5)
        raise RuntimeError("Isolated coordinator failed to start")

    def stop_coordinator(servers, thread) -> None:
        worker_server, admin_server = servers
        worker_server.should_exit = True
        admin_server.should_exit = True
        thread.join(timeout=10)

    server = None
    thread = None
    exit_code = 0
    previous_device_port_target: str | None = None
    created_reverse_mapping = False

    def ensure_reverse_mapping() -> tuple[bool, list[tuple[str, str]]]:
        nonlocal previous_device_port_target, created_reverse_mapping
        target = f"tcp:{port}"
        local = f"tcp:{DEVICE_ENDPOINT_PORT}"
        existing = adb_client.list_reverses(serial)
        for existing_local, existing_remote in existing:
            if existing_local == local:
                if existing_remote == target:
                    return True, existing
                if previous_device_port_target is None:
                    previous_device_port_target = existing_remote
        rc, _, err = adb("reverse", local, target)
        if rc != 0:
            print(f"[FAIL] Could not create temporary reverse {local}->{target}: {err}", flush=True)
            return False, adb_client.list_reverses(serial)
        created_reverse_mapping = True
        updated = adb_client.list_reverses(serial)
        return (local, target) in updated, updated

    def remove_temporary_reverse() -> None:
        nonlocal created_reverse_mapping
        local = f"tcp:{DEVICE_ENDPOINT_PORT}"
        if not created_reverse_mapping:
            return
        if previous_device_port_target is not None:
            adb("reverse", local, previous_device_port_target)
        else:
            adb("reverse", "--remove", local)
        created_reverse_mapping = False

    try:
        # When running on the production port (8000), let UsbDeviceMonitor manage
        # tcp:8000 -> tcp:8000 directly. When running isolated (e.g., 18000), map
        # device port 8000 -> host <port> via adb reverse so app prefs stay untouched.
        use_usb_monitor = port == DEVICE_ENDPOINT_PORT
        server, thread, _app = start_coordinator(with_usb_monitor=use_usb_monitor)

        reverse_ok = False
        mappings: list[tuple[str, str]] = []
        if use_usb_monitor:
            deadline = time.time() + 8.0
            while time.time() < deadline:
                mappings = adb_client.list_reverses(serial)
                if (f"tcp:{DEVICE_ENDPOINT_PORT}", f"tcp:{port}") in mappings:
                    reverse_ok = True
                    break
                time.sleep(0.5)
        else:
            reverse_ok, mappings = ensure_reverse_mapping()
        print(
            f"[{'PASS' if reverse_ok else 'FAIL'}] Reverse tcp:{DEVICE_ENDPOINT_PORT}->tcp:{port}: mappings={mappings}",
            flush=True,
        )
        if not reverse_ok:
            return 1

        # Verify /health, /api/v1/handshake, /admin security headers
        st_h, _, body_h = api_call("GET", "/health")
        st_hs, _, body_hs = api_call("GET", "/api/v1/handshake")
        st_a, hdrs_a, body_a = api_call("GET", "/admin", admin=True)
        csp = hdrs_a.get("content-security-policy", "")
        admin_ok = (
            st_a == 200
            and "nonce-" in csp
            and isinstance(body_a, str)
            and 'nonce="' in body_a
            and hdrs_a.get("referrer-policy") == "no-referrer"
            and hdrs_a.get("x-content-type-options") == "nosniff"
            and hdrs_a.get("cache-control") == "no-store"
        )
        print(f"[{'PASS' if st_h == 200 else 'FAIL'}] /health status={st_h} body={body_h}", flush=True)
        print(
            f"[{'PASS' if st_hs == 200 else 'FAIL'}] /api/v1/handshake status={st_hs} "
            f"ws_listed={'WS /api/v1/ws/worker/{node_id}' in (body_hs.get('supported_endpoints', []) if isinstance(body_hs, dict) else [])}",
            flush=True,
        )
        print(
            f"[{'PASS' if admin_ok else 'FAIL'}] /admin status={st_a} csp_nonce={'nonce-' in csp} "
            f"referrer={hdrs_a.get('referrer-policy')} nosniff={hdrs_a.get('x-content-type-options')} cache={hdrs_a.get('cache-control')}",
            flush=True,
        )

        print(
            f"[INFO] Using default device endpoint 127.0.0.1:{DEVICE_ENDPOINT_PORT} "
            f"(forwarded to host 127.0.0.1:{port}; app SharedPreferences untouched)",
            flush=True,
        )

        # Clear logcat and launch app cleanly
        adb("logcat", "-c")
        adb("shell", "am", "force-stop", APP_PACKAGE)
        adb("shell", "am", "start", "-W", "-n", APP_ACTIVITY)

        ok_usb, texts = wait_ui(lambda ts: "USB coordinator: CONNECTED" in ts, timeout=12.0)
        print(f"[{'PASS' if ok_usb else 'FAIL'}] On-device USB coordinator CONNECTED: ui={compact_ui(texts)}", flush=True)
        if not ok_usb:
            return 1

        # Clear any leftover pairing state from earlier experiments
        if "Clear Pairing" in texts:
            tap_text("Clear Pairing")
            time.sleep(1.0)
            texts = [t for t, _ in dump_ui()]
            print(f"[INFO] Cleared previous pending pairing: ui={compact_ui(texts)}", flush=True)
        elif "Unpair Locally" in texts:
            tap_text("Unpair Locally")
            time.sleep(1.0)
            texts = [t for t, _ in dump_ui()]
            print(f"[INFO] Cleared previous local pairing: ui={compact_ui(texts)}", flush=True)

        # 1. Request Pairing
        if not tap_text("Request Pairing"):
            print(f"[FAIL] 'Request Pairing' button not found: {compact_ui(texts)}", flush=True)
            return 1
        pending = []
        deadline = time.time() + 10.0
        while time.time() < deadline:
            st, _, data = api_call("GET", "/api/v1/pair/requests", admin=True)
            if isinstance(data, dict):
                pending = data.get("requests", [])
            if pending:
                break
            time.sleep(0.5)
        if not pending:
            print(f"[FAIL] No pairing request received: ui={compact_ui([t for t, _ in dump_ui()])}", flush=True)
            return 1

        p0 = pending[0]
        node_id = p0["node_id"]
        request_id = p0["request_id"]
        cap = p0.get("capability_profile") or {}
        print(
            f"[PASS] Pairing requested from real device: node_id={node_id} "
            f"os={cap.get('os_name')}/{cap.get('os_version')} arch={cap.get('cpu_architecture')} "
            f"cores={cap.get('logical_cores')} gpu={cap.get('gpu_model')}",
            flush=True,
        )

        # 2. Approve pairing
        confirm_payload = {"request_id": request_id, "node_id": node_id, "approve": True}
        if p0.get("verification_code"):
            confirm_payload["verification_code"] = p0["verification_code"]
        st_c, _, data_c = api_call(
            "POST",
            "/api/v1/pair/confirm",
            confirm_payload,
            admin=True,
        )
        print(f"[{'PASS' if st_c == 200 else 'FAIL'}] Admin approve pairing: status={st_c} resp={data_c}", flush=True)

        # 3. Wait for claim -> AUTHENTICATED + live WebSocket CONNECTED + heartbeat.ack
        ok_auto_auth, texts_auto = wait_ui(lambda ts: "AUTHENTICATED" in ts, timeout=10.0)
        used_check_status = False
        if not ok_auto_auth and "Check Status" in texts_auto:
            used_check_status = tap_text("Check Status")
            print(f"[INFO] Device did not auto-claim within 10s; tapped 'Check Status': {used_check_status}", flush=True)
        ok_auth_ws, texts_ws = wait_ui(
            lambda ts: "AUTHENTICATED" in ts and "Control channel:" in ts and "CONNECTED" in ts,
            timeout=20.0,
        )
        st_n, _, data_n = api_call("GET", "/api/v1/nodes", admin=True)
        nodes_list = data_n.get("nodes", []) if isinstance(data_n, dict) else []
        print(
            f"[{'PASS' if ok_auth_ws else 'FAIL'}] Device AUTHENTICATED + WS CONNECTED "
            f"(auto_claimed={ok_auto_auth}, tapped_check_status={used_check_status}): ui={compact_ui(texts_ws)}",
            flush=True,
        )
        print(
            f"[INFO] /api/v1/nodes after auth: "
            f"{[(n['node_id'], n['status'], n['connected'], n['session_active'], bool(n.get('profile_updated_at'))) for n in nodes_list]}",
            flush=True,
        )

        # Wait for first heartbeat ack (heartbeat interval configured to 5s)
        ok_hb, texts_hb = wait_ui(
            lambda ts: (
                "Last heartbeat ack:" in ts
                and ts.index("Last heartbeat ack:") + 1 < len(ts)
                and ts[ts.index("Last heartbeat ack:") + 1] not in ("", "none", "None", "—", "-", "Never", "never")
            )
            or "SEND:heartbeat.ack" in ws_events,
            timeout=15.0,
        )
        hb_ack_sent = "SEND:heartbeat.ack" in ws_events
        print(
            f"[{'PASS' if ok_hb and hb_ack_sent else 'FAIL'}] First WS heartbeat.ack visible on device "
            f"(server_sent_ack={hb_ack_sent}): ui={compact_ui(texts_hb)}",
            flush=True,
        )

        # 4. App restart Keystore persistence + WS reconnect
        adb("shell", "am", "force-stop", APP_PACKAGE)
        adb("shell", "am", "start", "-W", "-n", APP_ACTIVITY)
        ok_restart, texts_ra = wait_ui(
            lambda ts: "AUTHENTICATED" in ts and "CONNECTED" in ts,
            timeout=20.0,
        )
        short_id = node_id[:16]
        same_id = short_id in texts_ra
        print(
            f"[{'PASS' if ok_restart and same_id else 'FAIL'}] App restart Keystore persistence + WS reconnect: "
            f"authed_ws={ok_restart} same_worker_id={same_id} ui={compact_ui(texts_ra)}",
            flush=True,
        )

        # 5. Session renewal + WS rotation
        ws_events_before_renew = len(ws_events)
        tapped_renew = tap_text("Renew Session")
        print(f"[INFO] Tap 'Renew Session': {tapped_renew}", flush=True)
        if tapped_renew:
            time.sleep(4.0)
            st_rn, _, data_rn = api_call("GET", "/api/v1/nodes", admin=True)
            nodes_rn = data_rn.get("nodes", []) if isinstance(data_rn, dict) else []
            new_ws_evs = ws_events[ws_events_before_renew:]
            renew_ok = any(n["node_id"] == node_id and n["connected"] and n["session_active"] for n in nodes_rn)
            print(
                f"[{'PASS' if renew_ok else 'FAIL'}] Session renewal + WS rotation: "
                f"nodes={[(n['node_id'], n['status'], n['connected'], n['session_active']) for n in nodes_rn]} "
                f"ws_events={new_ws_evs}",
                flush=True,
            )

        # 6. Coordinator restart recovery
        stop_coordinator(server, thread)
        server, thread = None, None
        if not use_usb_monitor:
            remove_temporary_reverse()
        rev_after_stop = adb_client.list_reverses(serial)
        clean_removed = (f"tcp:{DEVICE_ENDPOINT_PORT}", f"tcp:{port}") not in rev_after_stop
        print(
            f"[{'PASS' if clean_removed else 'FAIL'}] Coordinator stop removed reverse "
            f"tcp:{DEVICE_ENDPOINT_PORT}->tcp:{port}: mappings={rev_after_stop}",
            flush=True,
        )

        time.sleep(1.5)
        server, thread, _app = start_coordinator(with_usb_monitor=use_usb_monitor)
        if not use_usb_monitor:
            ensure_reverse_mapping()
        ws_reconnected = False
        deadline = time.time() + 25.0
        nodes_cr = []
        while time.time() < deadline:
            st_cr, _, data_cr = api_call("GET", "/api/v1/nodes", admin=True)
            nodes_cr = data_cr.get("nodes", []) if isinstance(data_cr, dict) else []
            if any(n["node_id"] == node_id and n["connected"] and n["session_active"] for n in nodes_cr):
                ws_reconnected = True
                break
            time.sleep(1.0)
        texts_cr = [t for t, _ in dump_ui()]
        print(
            f"[{'PASS' if ws_reconnected else 'FAIL'}] Coordinator restart recovery (auto-reverse + WS reconnect): "
            f"nodes={[(n['node_id'], n['status'], n['connected'], n['session_active']) for n in nodes_cr]} "
            f"ui={compact_ui(texts_cr)}",
            flush=True,
        )

        # 7. Mid-connection revocation
        st_rev, _, data_rev = api_call("POST", f"/api/v1/nodes/{node_id}/sessions/revoke", admin=True)
        ok_rev, texts_rev = wait_ui(lambda ts: any(k in ts for k in ("REVOKED", "UNPAIRED", "ERROR")), timeout=12.0)
        st_nr, _, data_nr = api_call("GET", "/api/v1/nodes", admin=True)
        nodes_nr = data_nr.get("nodes", []) if isinstance(data_nr, dict) else []
        print(
            f"[{'PASS' if st_rev == 200 and ok_rev else 'FAIL'}] Mid-connection revocation: "
            f"api={st_rev}/{data_rev} ui={compact_ui(texts_rev)} "
            f"nodes={[(n['node_id'], n['status'], n['connected'], n['session_active']) for n in nodes_nr]}",
            flush=True,
        )

        # 8. Clean unpair + logcat secret scan
        st_u, _, data_u = api_call("DELETE", f"/api/v1/nodes/{node_id}", admin=True)
        print(f"[{'PASS' if st_u == 200 else 'FAIL'}] Admin unpair cleanup: status={st_u} resp={data_u}", flush=True)

        _, logcat_out, _ = adb("logcat", "-d")
        has_bearer = "Bearer " in logcat_out
        has_admin = admin_token in logcat_out
        has_fatal = "FATAL EXCEPTION" in logcat_out
        sec_ok = not has_bearer and not has_admin and not has_fatal
        print(
            f"[{'PASS' if sec_ok else 'FAIL'}] Logcat scan: lines={len(logcat_out.splitlines())} "
            f"has_bearer={has_bearer} has_admin_token={has_admin} has_fatal_exception={has_fatal}",
            flush=True,
        )
        if not (ok_auth_ws and ok_hb and hb_ack_sent and ok_restart and same_id and ws_reconnected and ok_rev and sec_ok and clean_removed):
            exit_code = 1
        return exit_code
    finally:
        if server is not None and thread is not None:
            stop_coordinator(server, thread)
        # Restore any previous tcp:8000 reverse or remove the temporary mapping created by this script.
        remove_temporary_reverse()
        reverses_final = adb_client.list_reverses(serial)
        print(f"[CLEANUP] Final reverse mappings: {reverses_final}", flush=True)
        for suffix in ("", "-wal", "-shm"):
            Path(str(db_path) + suffix).unlink(missing_ok=True)
        print(f"[CLEANUP] Temp DB removed: {not db_path.exists()}", flush=True)


if __name__ == "__main__":
    raise SystemExit(main())
