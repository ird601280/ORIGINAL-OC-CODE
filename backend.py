"""
OC Temperature Controller – Flask Backend
Exposes a REST + SSE API for the frontend GUI.

Dependencies:
    pip install flask flask-cors pyserial

Usage:
    python backend.py
    Then open frontend.html in your browser.

If OC.py is not available the server runs in DEMO mode,
generating synthetic temperature data so the GUI can be
developed / tested without hardware.
"""

from __future__ import annotations

import json
import math
import queue
import random
import sys
import threading
import time
from datetime import datetime
from typing import Optional

from flask import Flask, Response, jsonify, request
from flask_cors import CORS

# ── Try to import the real OC driver ──────────────────────────────────────────
try:
    import OC as _OC
    DEMO_MODE = False
    print("[backend] OC module loaded – hardware mode active.")
except ImportError:
    DEMO_MODE = True
    print("[backend] OC.py not found – running in DEMO mode (synthetic data).")

# ── Flask app ──────────────────────────────────────────────────────────────────
app = Flask(__name__)
CORS(app)

# ── Global state ──────────────────────────────────────────────────────────────
_lock = threading.Lock()

state: dict = {
    "connected":    False,
    "enabled":      False,
    "port":         "",
    "setpoint":     40.0,
    "temperature":  25.0,
    "ramp_rate":    100.0,     # °C / s
    "continuous":   False,
    "fault_code":   0,
    "fault_queue":  [],
    "log":          [],        # list of {time, elapsed, temperature}
    "log_start":    None,
    "mode":         "idle",    # idle | stability | ramping
}

oc_obj = None                  # real OC instance when in hardware mode

# SSE event queue – multiple subscribers possible
_sse_queues: list[queue.Queue] = []


def _push_event(event_type: str, data: dict) -> None:
    """Broadcast an SSE event to all connected clients."""
    msg = f"event: {event_type}\ndata: {json.dumps(data)}\n\n"
    for q in list(_sse_queues):
        try:
            q.put_nowait(msg)
        except queue.Full:
            pass


# ── DEMO-mode temperature simulation ──────────────────────────────────────────
_demo_actual_temp = 25.0
_demo_thread: Optional[threading.Thread] = None


def _demo_loop() -> None:
    global _demo_actual_temp
    while True:
        time.sleep(0.5)
        with _lock:
            if not state["connected"]:
                break
            if state["enabled"]:
                sp = state["setpoint"]
                rate = min(state["ramp_rate"], 2.0) * 0.5   # step per 0.5 s
                diff = sp - _demo_actual_temp
                step = min(abs(diff), rate) * (1 if diff > 0 else -1)
                _demo_actual_temp += step + random.gauss(0, 0.02)
            state["temperature"] = round(_demo_actual_temp, 3)
            _push_event("status", _snapshot())


def _snapshot() -> dict:
    """Return a JSON-safe copy of the relevant state fields."""
    return {
        "connected":   state["connected"],
        "enabled":     state["enabled"],
        "port":        state["port"],
        "setpoint":    state["setpoint"],
        "temperature": state["temperature"],
        "ramp_rate":   state["ramp_rate"],
        "continuous":  state["continuous"],
        "fault_code":  state["fault_code"],
        "fault_queue": state["fault_queue"],
        "mode":        state["mode"],
        "demo":        DEMO_MODE,
    }


# ── Hardware polling thread ────────────────────────────────────────────────────
_hw_thread: Optional[threading.Thread] = None


def _hw_loop() -> None:
    global oc_obj
    while True:
        time.sleep(1)
        with _lock:
            if not state["connected"] or oc_obj is None:
                break
            try:
                if state["continuous"]:
                    oc_obj.read_available_bytes()
                    if oc_obj.message_available:
                        oc_obj.read_message()
                        oc_obj.parse_message()
                else:
                    oc_obj.get_status()

                state["setpoint"]    = float(oc_obj.setpoint[0])
                state["temperature"] = float(oc_obj.temperature[0])
                state["fault_code"]  = int(oc_obj.fault_code[0])
                if oc_obj.fault_code[0] != 0:
                    state["fault_queue"] = [str(f) for f in oc_obj.fault_queue]
            except Exception as exc:
                print(f"[hw_loop] error: {exc}")

            _push_event("status", _snapshot())


# ── Routes ─────────────────────────────────────────────────────────────────────

@app.route("/api/connect", methods=["POST"])
def connect():
    global oc_obj, _demo_thread, _hw_thread, _demo_actual_temp
    data = request.get_json(force=True)
    port = data.get("port", "COM3").strip()

    with _lock:
        if state["connected"]:
            return jsonify({"ok": False, "error": "Already connected."})

        if DEMO_MODE:
            _demo_actual_temp = 25.0
            state["connected"]   = True
            state["port"]        = port
            state["temperature"] = 25.0
            state["setpoint"]    = 40.0
            state["enabled"]     = False
            state["fault_code"]  = 0
            state["fault_queue"] = []
            state["log"]         = []
            state["log_start"]   = None
            state["mode"]        = "idle"
            _demo_thread = threading.Thread(target=_demo_loop, daemon=True)
            _demo_thread.start()
        else:
            try:
                oc_obj = _OC.OC(port)
                state["connected"] = True
                state["port"]      = port
                state["log"]       = []
                state["log_start"] = None
                state["mode"]      = "idle"
                _hw_thread = threading.Thread(target=_hw_loop, daemon=True)
                _hw_thread.start()
            except Exception as exc:
                return jsonify({"ok": False, "error": str(exc)})

    _push_event("status", _snapshot())
    return jsonify({"ok": True, "snapshot": _snapshot()})


@app.route("/api/disconnect", methods=["POST"])
def disconnect():
    global oc_obj
    with _lock:
        if not state["connected"]:
            return jsonify({"ok": False, "error": "Not connected."})
        if not DEMO_MODE and oc_obj is not None:
            try:
                oc_obj.reset_defaults()
                oc_obj.disable()
                oc_obj.OC_close()
            except Exception:
                pass
            oc_obj = None
        state["connected"] = False
        state["enabled"]   = False
        state["mode"]      = "idle"
    _push_event("status", _snapshot())
    return jsonify({"ok": True})


@app.route("/api/status", methods=["GET"])
def get_status():
    with _lock:
        snap = _snapshot()
    return jsonify(snap)


@app.route("/api/enable", methods=["POST"])
def enable():
    with _lock:
        if not state["connected"]:
            return jsonify({"ok": False, "error": "Not connected."})
        if not DEMO_MODE and oc_obj:
            oc_obj.enable()
        state["enabled"] = True
    _push_event("status", _snapshot())
    return jsonify({"ok": True})


@app.route("/api/disable", methods=["POST"])
def disable():
    with _lock:
        if not state["connected"]:
            return jsonify({"ok": False, "error": "Not connected."})
        if not DEMO_MODE and oc_obj:
            oc_obj.disable()
        state["enabled"] = False
    _push_event("status", _snapshot())
    return jsonify({"ok": True})


@app.route("/api/set_temperature", methods=["POST"])
def set_temperature():
    data = request.get_json(force=True)
    temp = float(data.get("temperature", 40))
    with _lock:
        if not state["connected"]:
            return jsonify({"ok": False, "error": "Not connected."})
        if not DEMO_MODE and oc_obj:
            oc_obj.set_temperature(temp)
        state["setpoint"] = temp
    _push_event("status", _snapshot())
    return jsonify({"ok": True, "setpoint": temp})


@app.route("/api/set_ramp_rate", methods=["POST"])
def set_ramp_rate():
    data = request.get_json(force=True)
    rate = float(data.get("rate", 100))
    with _lock:
        if not state["connected"]:
            return jsonify({"ok": False, "error": "Not connected."})
        if not DEMO_MODE and oc_obj:
            oc_obj.set_ramp_rate(rate)
        state["ramp_rate"] = rate
    _push_event("status", _snapshot())
    return jsonify({"ok": True, "ramp_rate": rate})


@app.route("/api/set_continuous_output", methods=["POST"])
def set_continuous_output():
    with _lock:
        if not state["connected"]:
            return jsonify({"ok": False, "error": "Not connected."})
        if not DEMO_MODE and oc_obj:
            oc_obj.set_continuous_output()
        state["continuous"] = True
    _push_event("status", _snapshot())
    return jsonify({"ok": True})


@app.route("/api/reset_defaults", methods=["POST"])
def reset_defaults():
    with _lock:
        if not state["connected"]:
            return jsonify({"ok": False, "error": "Not connected."})
        if not DEMO_MODE and oc_obj:
            oc_obj.reset_defaults()
        state["setpoint"]   = 40.0
        state["ramp_rate"]  = 100.0
        state["continuous"] = False
        state["enabled"]    = False
        state["mode"]       = "idle"
    _push_event("status", _snapshot())
    return jsonify({"ok": True})


@app.route("/api/log/clear", methods=["POST"])
def clear_log():
    with _lock:
        state["log"]       = []
        state["log_start"] = None
    return jsonify({"ok": True})


@app.route("/api/log", methods=["GET"])
def get_log():
    with _lock:
        return jsonify(state["log"])


@app.route("/api/log/entry", methods=["POST"])
def add_log_entry():
    """Frontend calls this to record a temperature reading."""
    data = request.get_json(force=True)
    temp = float(data.get("temperature", state["temperature"]))
    now  = datetime.now().isoformat()
    with _lock:
        if state["log_start"] is None:
            state["log_start"] = datetime.now().timestamp()
        elapsed = datetime.now().timestamp() - state["log_start"]
        entry = {"time": now, "elapsed": round(elapsed, 2), "temperature": temp}
        state["log"].append(entry)
    return jsonify({"ok": True, "entry": entry})


@app.route("/api/log/download", methods=["GET"])
def download_log():
    with _lock:
        rows = list(state["log"])
    lines = ["Time,Elapsed [s],Temperature [C]"]
    for r in rows:
        lines.append(f"{r['time']},{r['elapsed']},{r['temperature']}")
    csv_text = "\n".join(lines)
    return Response(
        csv_text,
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=OC_log.csv"},
    )


@app.route("/api/stream")
def stream():
    """Server-Sent Events endpoint."""
    q: queue.Queue = queue.Queue(maxsize=100)
    _sse_queues.append(q)

    # Send current snapshot immediately
    q.put_nowait(f"event: status\ndata: {json.dumps(_snapshot())}\n\n")

    def generate():
        try:
            while True:
                try:
                    msg = q.get(timeout=20)
                    yield msg
                except queue.Empty:
                    yield ": keepalive\n\n"   # prevent proxy timeouts
        finally:
            _sse_queues.remove(q)

    return Response(generate(), mimetype="text/event-stream")


# ── Entry point ────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    print("=" * 60)
    print("  OC Temperature Controller – Backend")
    print(f"  Mode : {'DEMO (no hardware)' if DEMO_MODE else 'HARDWARE (OC.py found)'}")
    print("  URL  : http://localhost:5000")
    print("  Open frontend.html in your browser to start.")
    print("=" * 60)
    app.run(host="0.0.0.0", port=5000, threaded=True)
