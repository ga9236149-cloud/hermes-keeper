#!/usr/bin/env python3
"""Autonomous 24/7 InstaBox keeper for Hermes (stdlib-only, zero-secret HTTP status)."""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

IB_BASE = "https://api.instabox.sh/v1"
MACHINE_ID = os.environ.get("INSTABOX_MACHINE_ID", "m_agre3hygnx2hs5tdqgliz3r644").strip()
IB_KEY = os.environ.get("INSTABOX_API_KEY", "").strip()
TG_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TG_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "7504828700").strip()

RECYCLE_AT_MIN = float(os.environ.get("RECYCLE_AT_MIN", "102"))
FORCE_RECYCLE_AT_MIN = float(os.environ.get("FORCE_RECYCLE_AT_MIN", "115"))
CHECK_INTERVAL_SEC = int(os.environ.get("CHECK_INTERVAL_SEC", "60"))
PORT = int(os.environ.get("PORT", "8000"))

STATE_LOCK = threading.Lock()
STATUS: dict = {
    "ok": True,
    "service": "hermes-keeper",
    "machine_id": MACHINE_ID,
    "machine_state": None,
    "elapsed_min": None,
    "max_run_min": None,
    "verdict": "STARTING",
    "recycle_count": 0,
    "consecutive_failures": 0,
    "gateway_active": None,
    "sync_code": None,
    "disk_pct": None,
    "last_check_ts": None,
    "last_error": None,
}
_LAST_ALERT_KEY = ""
_LAST_ALERT_TS = 0.0


def parse_iso(ts: str | None) -> float | None:
    if not ts:
        return None
    try:
        s = ts.replace("Z", "+00:00")
        return dt.datetime.fromisoformat(s).timestamp()
    except Exception:
        return None


def ib_req(method: str, path: str, body: dict | None = None, idempotent: bool = False, timeout: int = 25) -> dict:
    if not IB_KEY:
        raise RuntimeError("INSTABOX_API_KEY not configured")
    hdrs = {
        "X-API-Key": IB_KEY,
        "Accept": "application/json",
        "User-Agent": "hermes-keeper/1.0",
    }
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    if idempotent:
        hdrs["Idempotency-Key"] = str(uuid.uuid4())
        if data is None:
            data = b"{}"
            hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(f"{IB_BASE}{path}", data=data, method=method, headers=hdrs)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read().decode("utf-8", "replace")
        return json.loads(raw) if raw.strip() else {}


def ib_exec(cmd: str, timeout: int = 30) -> dict:
    return ib_req("POST", f"/machines/{MACHINE_ID}/exec", {"cmd": cmd, "timeoutSeconds": timeout}, timeout=timeout + 10)


def wait_op(op_id: str | None, timeout: int = 90) -> None:
    if not op_id:
        time.sleep(3)
        return
    deadline = time.time() + timeout
    while time.time() < deadline:
        op = ib_req("GET", f"/operations/{op_id}", timeout=15)
        st = (op.get("status") or "").lower()
        if st == "succeeded":
            return
        if st in ("failed", "cancelled", "error"):
            raise RuntimeError(f"Operation {op_id} {st}: {op.get('error')}")
        time.sleep(2)
    raise TimeoutError(f"Timed out waiting for operation {op_id}")


def send_alert(key: str, text: str) -> None:
    global _LAST_ALERT_KEY, _LAST_ALERT_TS
    if not TG_TOKEN or not TG_CHAT_ID:
        return
    now = time.time()
    if key == _LAST_ALERT_KEY and (now - _LAST_ALERT_TS) < 1800:
        return
    _LAST_ALERT_KEY = key
    _LAST_ALERT_TS = now
    payload = json.dumps({"chat_id": TG_CHAT_ID, "text": f"[hermes-keeper] {text}"}).encode("utf-8")
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
        data=payload,
        method="POST",
        headers={"Content-Type": "application/json", "User-Agent": "hermes-keeper/1.0"},
    )
    try:
        urllib.request.urlopen(req, timeout=10).read()
    except Exception:
        pass


def deep_health_check() -> tuple[bool, int | None, int | None]:
    res = ib_exec(
        "ct=$(systemctl is-active claude-telegram || true); "
        "cp=$(systemctl is-active claude-proxy || true); "
        "if [ \"$ct\" != \"active\" ] || [ \"$cp\" != \"active\" ]; then "
        "sudo systemctl start claude-proxy claude-telegram >/dev/null 2>&1 || true; "
        "ct=$(systemctl is-active claude-telegram || true); "
        "cp=$(systemctl is-active claude-proxy || true); fi; "
        "if [ \"$ct\" = \"active\" ] && [ \"$cp\" = \"active\" ]; then gw=active; else gw=\"ct:$ct,cp:$cp\"; fi; "
        "sc=$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8000/sync || echo 000); "
        "dp=$(df --output=pcent /data | tail -1 | tr -dc '0-9'); "
        "echo \"$gw|$sc|$dp\"",
        timeout=25,
    )
    out = (res.get("stdout") or "").strip().splitlines()[-1:] or [""]
    parts = out[0].split("|")
    gw_ok = len(parts) >= 1 and parts[0].strip() == "active"
    sc = int(parts[1]) if len(parts) >= 2 and parts[1].strip().isdigit() else None
    dp = int(parts[2]) if len(parts) >= 3 and parts[2].strip().isdigit() else None
    return gw_ok, sc, dp


def run_cycle(tick_num: int, dry_run: bool = False) -> dict:
    m = ib_req("GET", f"/machines/{MACHINE_ID}", timeout=20)
    state = (m.get("state") or "").lower()
    max_run = float(m.get("maxRunMinutes") or 120)
    started_ts = parse_iso(m.get("runStartedAt"))
    cooldown_ts = parse_iso(m.get("cooldownUntil"))
    now = time.time()
    elapsed = round((now - started_ts) / 60.0, 2) if started_ts else None

    verdict = "HEALTHY"
    gw_ok = STATUS.get("gateway_active")
    sc = STATUS.get("sync_code")
    dp = STATUS.get("disk_pct")
    recycled = False

    if cooldown_ts and cooldown_ts > now:
        verdict = "WAITING"
    elif state in ("paused", "suspended"):
        if not dry_run:
            op = ib_req("POST", f"/machines/{MACHINE_ID}/resume", idempotent=True)
            wait_op(op.get("operationId"))
        verdict = "RESUMED"
    elif state == "stopped":
        if not dry_run:
            op = ib_req("POST", f"/machines/{MACHINE_ID}/start", idempotent=True)
            wait_op(op.get("operationId"))
        verdict = "RESUMED"
    elif state in ("resuming", "starting", "suspending"):
        verdict = "WAITING"
    elif state == "running":
        if elapsed is not None and elapsed >= RECYCLE_AT_MIN:
            idle_res = ib_exec("/usr/bin/python3 /data/hermes-tools/turn_idle_check.py; echo RC=$?", timeout=25)
            idle_out = idle_res.get("stdout") or ""
            is_busy = "RC=2" in idle_out
            if is_busy and elapsed < FORCE_RECYCLE_AT_MIN:
                verdict = "BUSY"
            elif not dry_run:
                ib_exec("/usr/bin/python3 /data/hermes-tools/state_checkpoint.py", timeout=20)
                op1 = ib_req("POST", f"/machines/{MACHINE_ID}/suspend", idempotent=True)
                wait_op(op1.get("operationId"))
                time.sleep(3)
                op2 = ib_req("POST", f"/machines/{MACHINE_ID}/resume", idempotent=True)
                wait_op(op2.get("operationId"))
                gw_ok, sc, dp = deep_health_check()
                verdict = "RECYCLED"
                recycled = True
            else:
                verdict = "DRY_RECYCLE_READY"
        elif tick_num % 5 == 0:
            gw_ok, sc, dp = deep_health_check()
            if dp is not None and dp >= 95:
                send_alert("disk_full", f"/data disk usage at {dp}% on {MACHINE_ID}")
            if not gw_ok:
                send_alert("gw_down", f"claude-telegram/claude-proxy failed to stay active on {MACHINE_ID}")

    with STATE_LOCK:
        STATUS.update(
            {
                "ok": True,
                "machine_state": state,
                "elapsed_min": elapsed,
                "max_run_min": max_run,
                "verdict": verdict,
                "consecutive_failures": 0,
                "gateway_active": gw_ok,
                "sync_code": sc,
                "disk_pct": dp,
                "last_check_ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "last_error": None,
            }
        )
        if recycled:
            STATUS["recycle_count"] = int(STATUS.get("recycle_count", 0)) + 1
        snap = dict(STATUS)
    return snap


def keeper_loop() -> None:
    tick = 0
    while True:
        try:
            snap = run_cycle(tick)
            print(json.dumps(snap), flush=True)
        except Exception as exc:
            with STATE_LOCK:
                fails = int(STATUS.get("consecutive_failures", 0)) + 1
                STATUS["consecutive_failures"] = fails
                STATUS["verdict"] = "FAILED" if fails >= 2 else "RETRYING"
                STATUS["ok"] = fails < 2
                STATUS["last_check_ts"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                STATUS["last_error"] = repr(exc)[:240]
                snap = dict(STATUS)
            print(json.dumps(snap), file=sys.stderr, flush=True)
            if fails >= 2:
                send_alert("keeper_failed", f"Keeper failed {fails}x: {STATUS['last_error']}")
        tick += 1
        time.sleep(CHECK_INTERVAL_SEC)


class Handler(BaseHTTPRequestHandler):
    def _send(self, code: int, obj: dict) -> None:
        raw = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:  # noqa: N802
        p = self.path.split("?")[0].rstrip("/") or "/"
        with STATE_LOCK:
            snap = dict(STATUS)
        if p in ("/", "/health"):
            self._send(200, {"ok": snap["ok"], "service": "hermes-keeper", "verdict": snap["verdict"]})
        elif p == "/status":
            self._send(200 if snap["ok"] else 503, snap)
        else:
            self._send(404, {"ok": False, "error": "not found"})

    def log_message(self, fmt: str, *args) -> None:
        pass


def main() -> int:
    if os.environ.get("KEEPER_ONCE") == "1":
        dry = os.environ.get("KEEPER_DRY_RUN", "1") == "1"
        snap = run_cycle(0, dry_run=dry)
        print(json.dumps(snap, indent=2))
        return 0
    t = threading.Thread(target=keeper_loop, daemon=True)
    t.start()
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"hermes-keeper listening on 0.0.0.0:{PORT}", flush=True)
    srv.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())