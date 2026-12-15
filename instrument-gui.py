"""Web GUI for the tank level instrument: Set up, Calibration and Automatic control.

Dash runs on top of Flask (app.server is the Flask app).
Run:  py instrument-gui.py   and open http://127.0.0.1:8050
Readings come from the classes in instruments.py: Tank (level) and RedPitayaRC (RC gain).
Use "SIM" as the port or the IP to try the GUI without that instrument.
"""

import atexit
import base64
import csv
import io
import os
import threading
import random
import statistics
import time
from collections import deque

import numpy as np

import plotly.graph_objects as go
from dash import Dash, Input, Output, State, callback, ctx, dcc, html, no_update

from instruments import PORT, RP_IP, RedPitayaRC, Tank

HERE = os.path.dirname(os.path.abspath(__file__))
CALIB_FILE = os.path.join(HERE, "calibration.csv")   # written when a calibration finishes
FALLBACK_CALIB = os.path.join(HERE, "Hito5_data.csv")  # used if calibration.csv does not exist yet


class LevelModel:
    """Water level from the RC gain, fitted to calibration data (columns level_ml and G_dB).
    level = a·G² + b·G + c (a straight line if there are few points)."""

    def __init__(self, levels, gains, source):
        pts = [(l, g) for l, g in zip(levels, gains) if l == l and g == g]  # drop NaN
        if len(pts) < 2:
            raise ValueError("needs at least 2 valid points (level_ml, G_dB)")
        self.levels, self.gains = [l for l, _ in pts], [g for _, g in pts]
        self.coef = np.polyfit(self.gains, self.levels, 2 if len(pts) >= 4 else 1)
        self.source = source

    @classmethod
    def from_csv(cls, text, source):
        rows = list(csv.DictReader(io.StringIO(text)))
        if not rows or "level_ml" not in rows[0] or "G_dB" not in rows[0]:
            raise ValueError("the CSV needs the columns level_ml and G_dB")
        return cls([float(r["level_ml"]) for r in rows], [float(r["G_dB"]) for r in rows], source)

    def level(self, g):
        return float(np.polyval(self.coef, g))

    def in_range(self, g, margin=0.05):
        """True if g is inside the calibrated gains (plus a small margin): outside it the fit
        is an extrapolation and can be wildly wrong, so it is not used."""
        lo, hi = min(self.gains), max(self.gains)
        pad = margin * (hi - lo)
        return lo - pad <= g <= hi + pad

    def gain_range(self):
        return f"{min(self.gains):.3f} to {max(self.gains):.3f} dB"

    def describe(self):
        return (f"{self.source}: {len(self.levels)} points, "
                f"{min(self.levels):.0f} to {max(self.levels):.0f} ml")


def load_default_model():
    for path in (CALIB_FILE, FALLBACK_CALIB):
        if os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as f:
                    return LevelModel.from_csv(f.read(), os.path.basename(path))
            except Exception:
                pass
    return None


model = load_default_model()  # the calibration in use; replaced by a new run or an upload


class SimulatedTank:
    """Same interface as Tank, for testing the GUI without hardware."""

    FLOW = 15.0  # ml/s

    def __init__(self):
        self._level, self._state, self._setpoint = 0.0, "STOP", 0.0
        self._t = time.monotonic()
        self.lock = threading.Lock()

    def _advance(self):
        now = time.monotonic()
        dt, self._t = now - self._t, now
        if self._state in ("FILL", "CTRL_FILL"):
            self._level += self.FLOW * dt
        elif self._state in ("EMPTY", "CTRL_EMPTY"):
            self._level = max(0.0, self._level - self.FLOW * dt)
        if (self._state == "CTRL_FILL" and self._level >= self._setpoint) or \
           (self._state == "CTRL_EMPTY" and self._level <= self._setpoint):
            self._state = "STOP"

    def _set(self, state):
        with self.lock:
            self._advance()
            self._state = state
        return "OK"

    def identify(self): return "SIM,TankLevelControl,Simulator,1.0"
    def fill(self): return self._set("FILL")
    def empty(self): return self._set("EMPTY")
    def stop(self): return self._set("STOP")

    def tare(self):
        with self.lock:
            self._state, self._level = "STOP", 0.0
        return "OK"

    def calibrate(self, weight_g):
        with self.lock:
            self._state, self._level = "STOP", float(weight_g)
        return 725.0

    def level(self):
        with self.lock:
            self._advance()
            return self._level

    def set_level(self, ml):
        with self.lock:
            self._advance()
            self._setpoint = ml
            self._state = "CTRL_FILL" if self._level < ml else "CTRL_EMPTY"
        return "OK"

    def state(self):
        with self.lock:
            self._advance()
            return self._state

    def close(self): self.stop()


class SimulatedRC:
    """Same interface as RedPitayaRC, for testing the GUI without hardware."""

    ampl = 0.5  # generator amplitude [V]

    def __init__(self, level=lambda: 0.0):
        self._level = level  # the simulated gain falls as the tank fills

    def gain(self):
        time.sleep(0.4)  # a real capture takes about this long
        # follows the real RC sensor (points from Hito5_data.csv)
        g = np.interp(self._level(), [0, 43.65, 242.9, 491.85, 741.2, 800],
                      [0.531, 0.520, 0.464, 0.401, 0.355, 0.343])
        return float(g) + random.gauss(0, 0.002)

    def close(self): pass


class Instrument:
    """Holds the connection and a background thread that keeps reading level and state."""

    def __init__(self, period=0.5, capacity=600):
        self.tank = None
        self.rc = None
        self.idn = ""
        self.setpoint = None
        self.rc_paused = False  # set by Calibration while it uses the Red Pitaya
        self._period = period
        self._data = deque(maxlen=capacity)  # (t [s], level [ml])
        self._state, self._error = "", None
        self._gain, self._rc_error = None, None
        self._gains = deque(maxlen=capacity)  # (t [s], G [dB])
        self._lock = threading.Lock()
        self._t0 = time.monotonic()
        threading.Thread(target=self._loop, daemon=True).start()
        threading.Thread(target=self._rc_loop, daemon=True).start()  # slower: own thread

    def connect(self, port):
        self.disconnect()
        tank = SimulatedTank() if port.upper() == "SIM" else Tank(port)
        self.idn = tank.identify()
        with self._lock:
            self._data.clear()
            self._gains.clear()
            self._t0 = time.monotonic()
        self.tank = tank

    def disconnect(self):
        tank, self.tank, self.idn, self.setpoint = self.tank, None, "", None
        if tank is not None:
            try:
                tank.close()
            except Exception:
                pass

    def connect_rc(self, ip):
        self.disconnect_rc()
        if ip.upper() == "SIM":
            self.rc = SimulatedRC(lambda: self.tank.level() if self.tank else 0.0)
        else:
            self.rc = RedPitayaRC(ip)

    def disconnect_rc(self):
        rc, self.rc = self.rc, None
        with self._lock:
            self._gain, self._rc_error = None, None
        if rc is not None:
            rc.close()

    def _rc_loop(self):
        while True:
            rc = self.rc
            if rc is None or self.rc_paused:
                time.sleep(self._period)
                continue
            try:
                g = rc.gain()
                with self._lock:
                    self._gain, self._rc_error = g, None
                    if g == g:
                        self._gains.append((time.monotonic() - self._t0, g))
            except Exception as e:  # RedPitayaRC drops the link on error: reconnect to retry
                with self._lock:
                    self._rc_error = str(e)
                time.sleep(self._period)

    def _loop(self):
        while True:
            tank = self.tank
            if tank is not None:
                try:
                    level, state = tank.level(), tank.state()
                    with self._lock:
                        self._data.append((time.monotonic() - self._t0, level))
                        self._state, self._error = state, None
                except Exception as e:  # the thread must not die silently
                    with self._lock:
                        self._error = str(e)
            time.sleep(self._period)

    def snapshot(self):
        with self._lock:
            return list(self._data), self._state, self._error

    def rc_snapshot(self):
        with self._lock:
            return self._gain, self._rc_error

    def gain_history(self):
        with self._lock:
            return list(self._gains)


class Stopped(Exception):
    """The user pressed Stop during a calibration."""


class Calibration:
    """Hito 5: fill and empty the tank n times in level steps. At each step the pump
    stops, the water settles, and the level (scale) and the RC gain are measured."""

    COLUMNS = ["time_s", "cycle", "target_ml", "level_ml", "G_dB", "Vout_pp_V"]

    def __init__(self, inst):
        self.inst = inst
        self.running = False
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._rows, self._status, self._total = [], "Not started", 0

    def start(self, n, empty, full, step, k):
        """Start in a background thread; False if one is already running."""
        if self.running:
            return False
        up = list(range(empty, full, step)) + [full]
        targets = up + up[-2::-1]  # fill in steps, then empty in steps
        with self._lock:
            self._rows, self._status, self._total = [], "Starting…", n * len(targets)
        self._stop.clear()
        self.running = True
        threading.Thread(target=self._run, args=(n, targets, k), daemon=True).start()
        return True

    def stop(self):
        self._stop.set()

    def snapshot(self):
        with self._lock:
            return list(self._rows), self._status, self._total

    def _status_to(self, text):
        with self._lock:
            self._status = text

    def _sleep(self, seconds):
        if self._stop.wait(seconds):
            raise Stopped

    def _wait_stable(self, tank, tol=1.0, timeout=15):
        """Wait until the level changes less than tol [ml] in 1 s (water in the tubes settled)."""
        last, t0 = tank.level(), time.monotonic()
        while time.monotonic() - t0 < timeout:
            self._sleep(1)
            now = tank.level()
            if abs(now - last) < tol:
                return now
            last = now
        return last

    def _gain_median(self, rc, k):
        """Median of k RC measurements, ignoring failed (NaN) ones."""
        vals = []
        for _ in range(k):
            if self._stop.is_set():
                raise Stopped
            g = rc.gain()
            if g == g:
                vals.append(g)
        return statistics.median(vals) if vals else float("nan")

    def _run(self, n, targets, k):
        tank, rc = self.inst.tank, self.inst.rc
        ampl = getattr(rc, "ampl", 0.5)
        self.inst.rc_paused = True  # the live gain reading would compete for the Red Pitaya
        t0 = time.monotonic()
        try:
            for i in range(1, n + 1):
                for target in targets:
                    self._status_to(f"Cycle {i}/{n}: going to {target} ml")
                    if self._stop.is_set():
                        raise Stopped
                    tank.set_level(target)                 # non-blocking on the Arduino
                    while tank.state() != "STOP":          # wait until the pump stops
                        self._sleep(0.5)
                    self._status_to(f"Cycle {i}/{n}: {target} ml, waiting for the water to settle")
                    level1 = self._wait_stable(tank)
                    self._status_to(f"Cycle {i}/{n}: {target} ml, measuring the RC gain")
                    g = self._gain_median(rc, k)           # pumps off -> no PWM noise
                    level = (level1 + tank.level()) / 2    # level during the RC measurement
                    vout = 2 * ampl * 10 ** (g / 20)       # Vout p-p from G = 20 log10(Vout/Vin)
                    with self._lock:
                        self._rows.append(dict(zip(self.COLUMNS, (
                            round(time.monotonic() - t0, 1), i, target,
                            round(level, 1), round(g, 3), round(vout, 4)))))
            self._use_result()
            self._status_to(self._status_finished)
        except Stopped:
            self._status_to("Stopped by the user")
        except Exception as e:
            self._status_to(f"Error: {e}")
        finally:
            try:
                tank.stop()
            except Exception:
                pass
            self.inst.rc_paused = False
            self.running = False

    def _use_result(self):
        """Save the finished calibration to calibration.csv and convert RC gain with it."""
        global model
        rows, _, _ = self.snapshot()
        try:
            with open(CALIB_FILE, "w", encoding="utf-8", newline="") as f:
                f.write(self.csv())
            model = LevelModel([r["level_ml"] for r in rows], [r["G_dB"] for r in rows],
                               os.path.basename(CALIB_FILE))
            self._status_finished = "Finished: saved to calibration.csv and now in use"
        except Exception as e:
            self._status_finished = f"Finished, but the calibration could not be used: {e}"

    def csv(self):
        rows, _, _ = self.snapshot()
        lines = [",".join(self.COLUMNS)]
        lines += [",".join(str(r[c]) for c in self.COLUMNS) for r in rows]
        return "\n".join(lines) + "\n"


inst = Instrument()
calib = Calibration(inst)
app = Dash(__name__, title="Tank level")
server = app.server  # the underlying Flask app


def reading_text(data, error):
    if inst.tank is None or error:
        return ""  # the header badge already reports it
    return f"{data[-1][1]:.1f} ml" if data else "…"


def gain_text():
    if inst.rc is None:
        return "RC gain: Red Pitaya not connected"
    gain, error = inst.rc_snapshot()
    if error:
        return f"RC gain: {error}"
    if gain is None:
        return "RC gain: …"
    return "RC gain: bad capture (NaN)" if gain != gain else f"RC gain: {gain:.3f} dB"


def rc_level_text():
    if inst.rc is None:
        return ""
    if model is None:
        return "RC level: no calibration loaded (Calibration tab)"
    gain, error = inst.rc_snapshot()
    if error or gain is None or gain != gain:
        return "RC level: …"
    if not model.in_range(gain):
        return (f"RC level: out of calibrated range (G = {gain:.3f} dB, {model.source} covers "
                f"{model.gain_range()}): recalibrate or load a matching CSV")
    return f"RC level: {model.level(gain):.0f} ml"


# ---------------- Layout ----------------
setup_tab = html.Div([
    html.Div(className="card row", children=[
        html.Label("Serial port", htmlFor="port"),
        dcc.Input(id="port", type="text", value=PORT, debounce=True),
        html.Button("Connect", id="connect"),
        html.Button("Disconnect", id="disconnect", className="danger"),
    ]),
    dcc.Loading(html.Div(id="conn-msg", className="msg")),
    html.Div(className="card row", children=[
        html.Label("Red Pitaya IP", htmlFor="rp-ip"),
        dcc.Input(id="rp-ip", type="text", value=RP_IP, debounce=True),
        html.Button("Connect", id="rp-connect"),
        html.Button("Disconnect", id="rp-disconnect", className="danger"),
    ]),
    dcc.Loading(html.Div(id="rp-conn-msg", className="msg")),
    html.H3("Manual pumps"),
    html.Div(className="card row", children=[
        html.Button("Fill", id="btn-fill"),
        html.Button("Empty", id="btn-empty"),
        html.Button("Stop", id="btn-stop", className="danger"),
        html.Span(id="pump-msg", className="msg"),
    ]),
    html.H3("Tare"),
    html.Div(className="card row", children=[
        html.Span("Leave the empty tank on the scale, then:"),
        html.Button("Tare", id="btn-tare"),
    ]),
    dcc.Loading(html.Div(id="cal-msg", className="msg")),
    html.Div(id="setup-reading", className="reading"),
    html.Div(id="setup-gain", className="state"),
    html.Div(id="setup-rclevel", className="rclevel"),
])

calibration_tab = html.Div([
    html.P("Fills and empties the tank in level steps. At each step the pump stops, the water "
           "settles, and the level (scale) and the RC gain (median of the samples) are measured. "
           "Connect the Arduino and the Red Pitaya on the Set up tab first."),
    html.Div(className="card row", children=[
        html.Label("Cycles", htmlFor="calib-n"),
        dcc.Input(id="calib-n", type="number", value=1, min=1, step=1),
        html.Label("Empty level (ml)", htmlFor="calib-empty"),
        dcc.Input(id="calib-empty", type="number", value=40, min=0, step=1),
        html.Label("Full level (ml)", htmlFor="calib-full"),
        dcc.Input(id="calib-full", type="number", value=740, min=1, step=1),
        html.Label("Step (ml)", htmlFor="calib-step"),
        dcc.Input(id="calib-step", type="number", value=50, min=1, step=1),
        html.Label("Samples per step", htmlFor="calib-k"),
        dcc.Input(id="calib-k", type="number", value=5, min=1, step=1),
    ]),
    html.Div(className="card row", children=[
        html.Button("Run", id="calib-run"),
        html.Button("Stop", id="calib-stop", className="danger"),
        html.Button("Download CSV", id="calib-csv"),
        html.Span(id="calib-msg", className="msg"),
    ]),
    html.P(id="calib-progress", className="state"),
    html.Div(className="card row", children=[
        html.Span("RC → level calibration in use:"),
        html.Strong(id="calib-model"),
        dcc.Upload(html.Button("Load calibration CSV"), id="calib-upload", accept=".csv"),
        html.Span(id="calib-upload-msg", className="msg"),
    ]),
    html.Div(className="two", children=[
        dcc.Graph(id="calib-time"),
        dcc.Graph(id="calib-curve"),
    ]),
    dcc.Download(id="calib-download"),
])

control_tab = html.Div([
    html.Div(className="card row", children=[
        html.Label("Setpoint (ml)", htmlFor="setpoint"),
        dcc.Input(id="setpoint", type="number", value=200, min=0),
        html.Button("Go", id="btn-go"),
        html.Button("Stop", id="btn-ctrl-stop", className="danger"),
        html.Span(id="ctrl-msg", className="msg"),
    ]),
    html.Div(className="row", children=[
        html.Div(id="ctrl-reading", className="reading"),
        html.Div(id="ctrl-state", className="state"),
        html.Div(id="ctrl-gain", className="state"),
        html.Div(id="ctrl-rclevel", className="rclevel"),
    ]),
    dcc.Graph(id="level-graph"),
])

app.layout = html.Div([
    html.Div(className="header", children=[
        html.H1("Tank level instrument"),
        html.Div(id="conn-status"),
    ]),
    dcc.Interval(id="clock", interval=500),
    dcc.Tabs(value="setup", children=[
        dcc.Tab(label="Set up", value="setup", children=setup_tab),
        dcc.Tab(label="Calibration", value="calibration", children=calibration_tab),
        dcc.Tab(label="Automatic control", value="control", children=control_tab),
    ]),
])


# ---------------- Callbacks ----------------
@callback(
    Output("conn-msg", "children"),
    Input("connect", "n_clicks"),
    Input("disconnect", "n_clicks"),
    State("port", "value"),
    prevent_initial_call=True,
)
def connection(_c, _d, port):
    if ctx.triggered_id == "disconnect":
        inst.disconnect()
        return "Disconnected"
    if not port:
        return "Enter a serial port (e.g. COM3, /dev/ttyUSB0 or SIM)"
    try:
        inst.connect(port.strip())
    except Exception as e:
        return f"Could not connect to {port}: {e}"
    return f"Connected: {inst.idn or '(no answer to *IDN?)'}"


@callback(
    Output("rp-conn-msg", "children"),
    Input("rp-connect", "n_clicks"),
    Input("rp-disconnect", "n_clicks"),
    State("rp-ip", "value"),
    prevent_initial_call=True,
)
def rp_connection(_c, _d, ip):
    if ctx.triggered_id == "rp-disconnect":
        inst.disconnect_rc()
        return "Disconnected"
    if not ip:
        return "Enter the Red Pitaya IP address (or SIM)"
    try:
        inst.connect_rc(ip.strip())
    except Exception as e:
        return str(e)
    return f"Connected to {ip.strip()}: generating the RC test signal"


@callback(
    Output("pump-msg", "children"),
    Input("btn-fill", "n_clicks"),
    Input("btn-empty", "n_clicks"),
    Input("btn-stop", "n_clicks"),
    prevent_initial_call=True,
)
def pumps(*_):
    tank = inst.tank
    if tank is None:
        return "Connect first"
    if calib.running and ctx.triggered_id != "btn-stop":
        return "A calibration is running: stop it first"
    action = {"btn-fill": tank.fill, "btn-empty": tank.empty, "btn-stop": tank.stop}[ctx.triggered_id]
    try:
        return f"{ctx.triggered_id[4:].capitalize()}: {action()}"
    except Exception as e:
        return f"Instrument error: {e}"


@callback(
    Output("cal-msg", "children"),
    Input("btn-tare", "n_clicks"),
    prevent_initial_call=True,
)
def tare(_):
    tank = inst.tank
    if tank is None:
        return "Connect first"
    if calib.running:
        return "A calibration is running: stop it first"
    try:
        return f"Tare: {tank.tare()}"
    except Exception as e:
        return f"Instrument error: {e}"


@callback(
    Output("ctrl-msg", "children"),
    Input("btn-go", "n_clicks"),
    Input("btn-ctrl-stop", "n_clicks"),
    State("setpoint", "value"),
    prevent_initial_call=True,
)
def control(_g, _s, setpoint):
    tank = inst.tank
    if tank is None:
        return "Connect first"
    if calib.running and ctx.triggered_id != "btn-ctrl-stop":
        return "A calibration is running: stop it first"
    try:
        if ctx.triggered_id == "btn-ctrl-stop":
            inst.setpoint = None
            return f"Stopped: {tank.stop()}"
        if setpoint is None or setpoint < 0:
            return "The setpoint must be 0 ml or more"
        inst.setpoint = setpoint
        return f"Going to {setpoint} ml: {tank.set_level(setpoint)}"
    except Exception as e:
        return f"Instrument error: {e}"


@callback(
    Output("calib-msg", "children"),
    Input("calib-run", "n_clicks"),
    Input("calib-stop", "n_clicks"),
    State("calib-n", "value"),
    State("calib-empty", "value"),
    State("calib-full", "value"),
    State("calib-step", "value"),
    State("calib-k", "value"),
    prevent_initial_call=True,
)
def calibration_run(_r, _s, n, empty, full, step, k):
    if ctx.triggered_id == "calib-stop":
        calib.stop()
        return "Stopping…" if calib.running else ""
    if inst.tank is None or inst.rc is None:
        return "Connect the Arduino and the Red Pitaya on the Set up tab first"
    if not isinstance(n, int) or not 1 <= n <= 20:
        return "Cycles: a whole number from 1 to 20"
    if not all(isinstance(v, int) for v in (empty, full, step)) or not 0 <= empty < full:
        return "Levels: whole ml, with 0 ≤ empty < full"
    if step <= 0:
        return "Step: more than 0 ml"
    if not isinstance(k, int) or not 1 <= k <= 20:
        return "Samples per step: a whole number from 1 to 20"
    return "" if calib.start(n, empty, full, step, k) else "A calibration is already running"


@callback(
    Output("calib-progress", "children"),
    Output("calib-run", "disabled"),
    Output("calib-stop", "disabled"),
    Output("calib-time", "figure"),
    Output("calib-curve", "figure"),
    Output("calib-model", "children"),
    Input("clock", "n_intervals"),
)
def calibration_refresh(_):
    rows, status, total = calib.snapshot()
    t = [r["time_s"] for r in rows]
    level = [r["level_ml"] for r in rows]
    g = [r["G_dB"] for r in rows]
    layout = dict(template="plotly_white", height=380, uirevision="fixed",
                  margin=dict(l=60, r=60, t=40, b=50), showlegend=False)

    fig_t = go.Figure()
    fig_t.add_scatter(x=t, y=level, mode="lines+markers", name="level", line_color="#1d6fa5")
    fig_t.add_scatter(x=t, y=g, mode="lines+markers", name="G", yaxis="y2", line_color="#d97706")
    fig_t.update_layout(title="Fill / empty cycles", xaxis_title="time (s)",
                        yaxis=dict(title=dict(text="level (ml)", font_color="#1d6fa5")),
                        yaxis2=dict(title=dict(text="G (dB)", font_color="#d97706"),
                                    overlaying="y", side="right"), **layout)

    fig_c = go.Figure()
    m = model
    if m is not None:
        fig_c.add_scatter(x=m.levels, y=m.gains, mode="markers", name=f"in use ({m.source})",
                          marker=dict(color="#bbb", size=7))
        gs = np.linspace(min(m.gains), max(m.gains), 50)
        fig_c.add_scatter(x=[m.level(g) for g in gs], y=gs, mode="lines", name="fit",
                          line=dict(color="#555", dash="dash"))
    for cycle in sorted({r["cycle"] for r in rows}):
        pts = [r for r in rows if r["cycle"] == cycle]
        fig_c.add_scatter(x=[r["level_ml"] for r in pts], y=[r["G_dB"] for r in pts],
                          mode="markers", name=f"cycle {cycle}")
    fig_c.update_layout(title="RC gain vs level", xaxis_title="level (ml)",
                        yaxis_title="G (dB)", **{**layout, "showlegend": True})

    progress = f"{status} · {len(rows)} of {total} steps" if total else status
    in_use = m.describe() if m is not None else "none: run a calibration or load a CSV"
    return progress, calib.running, not calib.running, fig_t, fig_c, in_use


@callback(
    Output("calib-upload-msg", "children"),
    Input("calib-upload", "contents"),
    State("calib-upload", "filename"),
    prevent_initial_call=True,
)
def calibration_upload(contents, filename):
    global model
    try:
        text = base64.b64decode(contents.split(",", 1)[1]).decode("utf-8-sig")
        model = LevelModel.from_csv(text, filename)
    except Exception as e:
        return f"Could not use {filename}: {e}"
    return f"Loaded {filename}"


@callback(
    Output("calib-download", "data"),
    Input("calib-csv", "n_clicks"),
    prevent_initial_call=True,
)
def calibration_csv(_):
    if not calib.snapshot()[0]:
        return no_update
    return dcc.send_string(calib.csv(), f"calibration_{time.strftime('%Y%m%d_%H%M%S')}.csv")


@callback(
    Output("setup-reading", "children"),
    Output("ctrl-reading", "children"),
    Output("ctrl-state", "children"),
    Output("setup-gain", "children"),
    Output("ctrl-gain", "children"),
    Output("setup-rclevel", "children"),
    Output("ctrl-rclevel", "children"),
    Output("level-graph", "figure"),
    Output("conn-status", "children"),
    Output("conn-status", "className"),
    Output("conn-status", "title"),
    Input("clock", "n_intervals"),
)
def refresh(_):
    data, state, error = inst.snapshot()
    if inst.tank is None:
        status = ("⚠ Arduino not connected", "status warn", "Connect on the Set up tab")
    elif error:
        status = ("⚠ Arduino not responding", "status warn", error)
    else:
        status = ("● Connected", "status ok", inst.idn)
    text = reading_text(data, error)
    fig = go.Figure()
    fig.add_scatter(x=[t for t, _ in data], y=[v for _, v in data], name="level (scale)",
                    line_color="#1d6fa5")
    m = model
    if m is not None and inst.rc is not None:
        gains = inst.gain_history()
        gains = [(t, g) for t, g in gains if m.in_range(g)]  # no extrapolated points
        fig.add_scatter(x=[t for t, _ in gains], y=[m.level(g) for _, g in gains],
                        name="level (RC)", line_color="#d97706")
    if inst.setpoint is not None:
        fig.add_hline(y=inst.setpoint, line_dash="dash", line_color="#9b2226",
                      annotation_text="setpoint")
    fig.update_layout(template="plotly_white", height=380, uirevision="fixed",
                      xaxis_title="time (s)", yaxis_title="level (ml)",
                      margin=dict(l=60, r=20, t=20, b=50),
                      legend=dict(orientation="h", y=1.08))
    state_text = f"State: {state}" if inst.tank is not None and state else ""
    g = gain_text()
    lv = rc_level_text()
    return text, text, state_text, g, g, lv, lv, fig, *status


if __name__ == "__main__":
    atexit.register(calib.stop)
    atexit.register(inst.disconnect)     # leave the pumps stopped on exit
    atexit.register(inst.disconnect_rc)  # and the Red Pitaya output off
    app.run(debug=True, use_reloader=False)
