"""
OC Temperature Controller – Flask Backend (standalone, no OC.py needed)

All serial commands extracted directly from OC.py source.

Install:
    pip install flask flask-cors pyserial

Run:
    python backend.py
    python backend.py --demo   # force demo mode (no hardware needed)

Then open frontend.html in your browser.
"""

from __future__ import annotations

import json
import queue
import random
import threading
import time
from datetime import datetime
from time import sleep
from typing import Optional

import serial
import serial.tools.list_ports
from flask import Flask, Response, jsonify, request
from flask_cors import CORS

app = Flask(__name__)
CORS(app)

# ── Serial constants (from OC.py) ──────────────────────────────────────────────
BAUD      = 19200
DATA_BITS = serial.EIGHTBITS
STOP_BITS = serial.STOPBITS_ONE
PARITY    = serial.PARITY_EVEN
TIMEOUT   = 1
W_TIMEOUT = 1
DELIMITER = b';'
BUFF_LEN  = 1024

# ── Command bytes (from OC.py) ─────────────────────────────────────────────────
CMD_ID         = b'!?;\r'
CMD_FLUSH      = b'!nxx00;1;\r'
CMD_ENABLE     = b'!mxx1;1;\r'
CMD_DISABLE    = b'!mxx0;1;\r'
CMD_STATUS     = b'!jxx;1;\r'
CMD_CONT_START = b'!nxx1;1;\r'
CMD_CONT_STOP  = b'!nxx0;1;\r'

def cmd_set_temp(temp: float, ramp_rate: float) -> bytes:
    return ("!ixx1;%3.3f;100;0;%3.3f;1;0;\r" % (temp, ramp_rate)).encode('utf-8')


# ── OC serial driver (ported from OC.py) ──────────────────────────────────────
class OCDriver:
    def __init__(self):
        self.ser: Optional[serial.Serial] = None
        self.local_buffer      = bytearray(BUFF_LEN)
        self.buff_end          = 0
        self.message_available = False
        self.message           = b''
        self.message_time      = datetime.now()
        self.msg_type          = ''
        self.setpoint          = (0.0, datetime.now())
        self.temperature       = (0.0, datetime.now())
        self.enable_state      = False
        self.fault_code        = (0,   datetime.now())
        self.fault_queue: list[str] = []
        self.ramp_rate               = 100.0
        self.requested_temperature   = 40.0

    # ── Port ───────────────────────────────────────────────────────────────────
    def open(self, port: str) -> bool:
        self.ser = serial.Serial(
            port=port, baudrate=BAUD, bytesize=DATA_BITS,
            stopbits=STOP_BITS, parity=PARITY,
            timeout=TIMEOUT, write_timeout=W_TIMEOUT,
        )
        self.ser.flush()
        # Flush any pending acks
        self.ser.write(CMD_FLUSH)
        sleep(0.2)
        while self.ser.in_waiting:
            self.ser.readall()
        self.ser.flush()
        # Identify device
        self.ser.write(CMD_ID)
        sleep(0.2)
        out = self.ser.read_until(expected=b'\r\n', size=128)
        if out.decode('utf-8', errors='replace') == '':
            self.ser.flush()
            self.ser.write(b'!?\r')
            sleep(0.2)
            out = self.ser.read_until(expected=b'\r\n', size=128)
        while out.decode('utf-8', errors='replace').find('+') >= 0:
            out = self.ser.read_until(expected=b'\r\n', size=128)
        if out.decode('utf-8', errors='replace').find('OC') < 0:
            self.ser.close()
            return False
        self.get_status()
        return True

    def close(self):
        if self.ser and self.ser.is_open:
            self.ser.close()

    # ── Commands ───────────────────────────────────────────────────────────────
    def send_command(self, cmd: bytes) -> bool:
        for attempt in range(4):
            try:
                n = self.ser.write(cmd)
                sleep(0.3)   # OC requires >= 200ms between writes
                if n == len(cmd):
                    return True
            except Exception as e:
                if attempt == 3:
                    print(f"Serial write error: {e}")
        return False

    def enable(self):
        return self.send_command(CMD_ENABLE)

    def disable(self):
        return self.send_command(CMD_DISABLE)

    def set_temperature(self, temp: float) -> bool:
        self.requested_temperature = temp
        return self.send_command(cmd_set_temp(temp, self.ramp_rate))

    def set_ramp_rate(self, rate: float) -> bool:
        rate = max(0.01, min(100.0, rate))
        self.ramp_rate = rate
        return self.send_command(cmd_set_temp(self.requested_temperature, rate))

    def set_continuous_output(self):
        return self.send_command(CMD_CONT_START)

    def stop_continuous_output(self):
        return self.send_command(CMD_CONT_STOP)

    def reset_defaults(self):
        self.disable()
        self.stop_continuous_output()
        self.set_ramp_rate(100.0)
        self.set_temperature(40.0)

    def get_status(self) -> bool:
        ok = self.send_command(CMD_STATUS)
        if not ok:
            return False
        self.msg_type = ''
        t0 = datetime.now()
        while self.msg_type != 'status':
            while not self.message_available:
                self.read_available_bytes()
            self.read_message()
            self.parse_message()
            if (datetime.now() - t0).seconds > 3:
                return False
        return True

    # ── Buffer handling (ported verbatim from OC.py) ───────────────────────────
    def read_available_bytes(self):
        avail = self.ser.in_waiting
        if avail == 0:
            return
        if avail >= len(self.local_buffer):
            self.local_buffer[:] = self.ser.read(len(self.local_buffer))
            self.buff_end = len(self.local_buffer)
        elif avail > len(self.local_buffer) - self.buff_end:
            dif = len(self.local_buffer) - self.buff_end
            self._shift(dif)
            self.local_buffer[self.buff_end:self.buff_end + avail] = self.ser.read(avail)
            self.buff_end += avail
        else:
            self.local_buffer[self.buff_end:self.buff_end + avail] = self.ser.read(avail)
            self.buff_end += avail
        self._parse_buffer()

    def _parse_buffer(self):
        if not self.local_buffer.startswith(b'\x01'):
            pos = self.local_buffer.find(b'\x01')
            self._shift(pos if pos >= 0 else 1)
        n = self.local_buffer.find(b'\r\n')
        if n > 0:
            self.message_available = True
            self.message_time = datetime.now()
        else:
            self.message_available = False

    def _shift(self, n: int):
        self.local_buffer[:-n] = self.local_buffer[n:]
        self.local_buffer[-n:] = bytearray(n)
        self.buff_end = max(0, self.buff_end - n)

    def read_message(self):
        pos = self.local_buffer.find(b'\r\n')
        self.message = bytes(self.local_buffer[:pos + 2])
        self._shift(pos + 2)
        self.message_available = False
        self.message = self.message.removeprefix(b'\x01').removesuffix(b'\r\n')
        self._parse_buffer()

    def parse_message(self) -> bool:
        try:
            code = self.message.decode('utf-8')[0]
        except Exception:
            return False
        if code == '+':
            self.msg_type = 'ack'
            return True
        if code == 'j':
            self.msg_type = 'status'
            self._parse_status()
            return True
        self.msg_type = ''
        return False

    def _parse_status(self):
        parts = self.message.split(DELIMITER)
        try:
            self.setpoint     = (float(parts[0][3:]), self.message_time)
            self.temperature  = (float(parts[1]),     self.message_time)
            self.enable_state = (parts[2] == b'1')
            self.fault_code   = (int(float(parts[5])), self.message_time)
            if self.fault_code[0] != 0:
                self._parse_fault(self.fault_code[0])
        except Exception as e:
            print(f"Status parse error: {e}  raw={self.message}")

    def _parse_fault(self, fault: int):
        ts = self.message_time.strftime('%b %d %Y %H:%M:%S')
        names = ['ADC fault', 'ADCR fault', 'VDC limit fault', 'Temp fault', 'Inhibited fault']
        for i, name in enumerate(names):
            if fault & (1 << i):
                self.fault_queue.append(f"{name} at {ts}")


# ── Global app state ───────────────────────────────────────────────────────────
_lock  = threading.Lock()
_driver: Optional[OCDriver] = None
_sse_queues: list[queue.Queue] = []

state: dict = {
    'connected':   False,
    'enabled':     False,
    'port':        '',
    'setpoint':    40.0,
    'temperature': 25.0,
    'ramp_rate':   100.0,
    'continuous':  False,
    'fault_code':  0,
    'fault_queue': [],
    'log':         [],
    'log_start':   None,
    'mode':        'idle',
    'demo':        False,
}

# ── Demo simulation thread ─────────────────────────────────────────────────────
_demo_temp = 25.0

def _demo_loop():
    global _demo_temp
    while True:
        sleep(0.5)
        with _lock:
            if not state['connected']:
                break
            if state['enabled']:
                sp   = state['setpoint']
                rate = min(state['ramp_rate'], 2.0) * 0.5
                diff = sp - _demo_temp
                step = min(abs(diff), rate) * (1 if diff > 0 else -1)
                _demo_temp += step + random.gauss(0, 0.015)
            state['temperature'] = round(_demo_temp, 3)
            _push('status', _snap())

# ── Hardware polling thread ────────────────────────────────────────────────────
def _hw_loop():
    while True:
        sleep(1)
        with _lock:
            if not state['connected'] or _driver is None:
                break
            try:
                if state['continuous']:
                    _driver.read_available_bytes()
                    if _driver.message_available:
                        _driver.read_message()
                        _driver.parse_message()
                else:
                    _driver.get_status()
                state['setpoint']    = float(_driver.setpoint[0])
                state['temperature'] = float(_driver.temperature[0])
                state['fault_code']  = int(_driver.fault_code[0])
                state['fault_queue'] = list(_driver.fault_queue)
            except Exception as exc:
                print(f'[hw_loop] {exc}')
            _push('status', _snap())

# ── SSE helpers ────────────────────────────────────────────────────────────────
def _push(event: str, data: dict):
    msg = f"event: {event}\ndata: {json.dumps(data)}\n\n"
    for q in list(_sse_queues):
        try:
            q.put_nowait(msg)
        except queue.Full:
            pass

def _snap() -> dict:
    return {k: state[k] for k in (
        'connected', 'enabled', 'port', 'setpoint', 'temperature',
        'ramp_rate', 'continuous', 'fault_code', 'fault_queue', 'mode', 'demo'
    )}


# ── API routes ─────────────────────────────────────────────────────────────────

@app.route('/api/ports')
def list_ports():
    """Returns available serial ports — useful for a port picker in the UI."""
    ports = [p.device for p in serial.tools.list_ports.comports()]
    return jsonify(ports)


@app.route('/api/connect', methods=['POST'])
def connect():
    global _driver, _demo_temp
    data = request.get_json(force=True)
    port = data.get('port', 'COM3').strip()
    demo = data.get('demo', False)

    with _lock:
        if state['connected']:
            return jsonify({'ok': False, 'error': 'Already connected.'})

        state.update(
            connected=True, port=port, enabled=False,
            fault_code=0, fault_queue=[], log=[], log_start=None, mode='idle'
        )

        if demo:
            state['demo'] = True
            _demo_temp = 25.0
            state['temperature'] = 25.0
            state['setpoint']    = 40.0
            threading.Thread(target=_demo_loop, daemon=True).start()
        else:
            state['demo'] = False
            _driver = OCDriver()
            try:
                ok = _driver.open(port)
            except Exception as e:
                state['connected'] = False
                _driver = None
                return jsonify({'ok': False, 'error': str(e)})
            if not ok:
                state['connected'] = False
                _driver = None
                return jsonify({'ok': False, 'error': f'No OC controller found on {port}'})
            state['setpoint']    = float(_driver.setpoint[0])
            state['temperature'] = float(_driver.temperature[0])
            threading.Thread(target=_hw_loop, daemon=True).start()

    _push('status', _snap())
    return jsonify({'ok': True, 'snapshot': _snap()})


@app.route('/api/disconnect', methods=['POST'])
def disconnect():
    global _driver
    with _lock:
        if not state['connected']:
            return jsonify({'ok': False, 'error': 'Not connected.'})
        if _driver:
            try:
                _driver.reset_defaults()
                _driver.close()
            except Exception:
                pass
            _driver = None
        state.update(connected=False, enabled=False, mode='idle', demo=False)
    _push('status', _snap())
    return jsonify({'ok': True})


@app.route('/api/status')
def get_status():
    with _lock:
        return jsonify(_snap())


@app.route('/api/enable', methods=['POST'])
def enable():
    with _lock:
        if not state['connected']:
            return jsonify({'ok': False, 'error': 'Not connected.'})
        if _driver:
            _driver.enable()
        state['enabled'] = True
    _push('status', _snap())
    return jsonify({'ok': True})


@app.route('/api/disable', methods=['POST'])
def disable():
    with _lock:
        if not state['connected']:
            return jsonify({'ok': False, 'error': 'Not connected.'})
        if _driver:
            _driver.disable()
        state['enabled'] = False
    _push('status', _snap())
    return jsonify({'ok': True})


@app.route('/api/set_temperature', methods=['POST'])
def set_temperature():
    temp = float(request.get_json(force=True).get('temperature', 40))
    with _lock:
        if not state['connected']:
            return jsonify({'ok': False, 'error': 'Not connected.'})
        if _driver:
            _driver.set_temperature(temp)
        state['setpoint'] = temp
    _push('status', _snap())
    return jsonify({'ok': True, 'setpoint': temp})


@app.route('/api/set_ramp_rate', methods=['POST'])
def set_ramp_rate():
    rate = float(request.get_json(force=True).get('rate', 100))
    with _lock:
        if not state['connected']:
            return jsonify({'ok': False, 'error': 'Not connected.'})
        if _driver:
            _driver.set_ramp_rate(rate)
        state['ramp_rate'] = rate
    _push('status', _snap())
    return jsonify({'ok': True, 'ramp_rate': rate})


@app.route('/api/set_continuous_output', methods=['POST'])
def set_continuous_output():
    with _lock:
        if not state['connected']:
            return jsonify({'ok': False, 'error': 'Not connected.'})
        if _driver:
            _driver.set_continuous_output()
        state['continuous'] = True
    _push('status', _snap())
    return jsonify({'ok': True})


@app.route('/api/reset_defaults', methods=['POST'])
def reset_defaults():
    with _lock:
        if not state['connected']:
            return jsonify({'ok': False, 'error': 'Not connected.'})
        if _driver:
            _driver.reset_defaults()
        state.update(setpoint=40.0, ramp_rate=100.0, continuous=False, enabled=False, mode='idle')
    _push('status', _snap())
    return jsonify({'ok': True})


@app.route('/api/log/clear', methods=['POST'])
def clear_log():
    with _lock:
        state['log'] = []
        state['log_start'] = None
    return jsonify({'ok': True})


@app.route('/api/log')
def get_log():
    with _lock:
        return jsonify(state['log'])


@app.route('/api/log/entry', methods=['POST'])
def add_log_entry():
    temp = float(request.get_json(force=True).get('temperature', state['temperature']))
    now  = datetime.now().isoformat()
    with _lock:
        if state['log_start'] is None:
            state['log_start'] = datetime.now().timestamp()
        elapsed = round(datetime.now().timestamp() - state['log_start'], 2)
        entry = {'time': now, 'elapsed': elapsed, 'temperature': temp}
        state['log'].append(entry)
    return jsonify({'ok': True, 'entry': entry})


@app.route('/api/log/download')
def download_log():
    with _lock:
        rows = list(state['log'])
    lines = ['Time,Elapsed [s],Temperature [C]'] + \
            [f"{r['time']},{r['elapsed']},{r['temperature']}" for r in rows]
    return Response(
        '\n'.join(lines), mimetype='text/csv',
        headers={'Content-Disposition': 'attachment; filename=OC_log.csv'}
    )


@app.route('/api/stream')
def stream():
    q: queue.Queue = queue.Queue(maxsize=100)
    _sse_queues.append(q)
    q.put_nowait(f"event: status\ndata: {json.dumps(_snap())}\n\n")

    def generate():
        try:
            while True:
                try:
                    yield q.get(timeout=20)
                except queue.Empty:
                    yield ': keepalive\n\n'
        finally:
            if q in _sse_queues:
                _sse_queues.remove(q)

    return Response(generate(), mimetype='text/event-stream')


# ── Entry point ────────────────────────────────────────────────────────────────
if __name__ == '__main__':
    import sys
    print('=' * 58)
    print('  OC Temperature Controller Backend')
    print('  Serial commands embedded — OC.py not required')
    print('  Protocol : 19200 baud, 8E1')
    print('  Commands : !ixx (setpoint/ramp), !mxx (enable),')
    print('             !jxx (status), !nxx (continuous)')
    print('  URL      : http://localhost:5000')
    print('  Tip      : python backend.py --demo  (no hardware)')
    print('=' * 58)
    app.run(host='0.0.0.0', port=5000, threaded=True)
