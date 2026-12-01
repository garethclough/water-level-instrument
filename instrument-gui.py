"""Web GUI for the tank level instrument: Set up, Calibration and Automatic control.

Dash runs on top of Flask (app.server is the Flask app).
Run:  py instrument-gui.py   and open http://127.0.0.1:8050
Use port "SIM" to try the GUI without the Arduino.
"""

import atexit
import threading
import time
from collections import deque

import plotly.graph_objects as go
from dash import Dash, Input, Output, State, callback, ctx, dcc, html, no_update

from Entregable2Python import Tank

DEFAULT_PORT = "COM3"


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


class Instrument:
    """Holds the connection and a background thread that keeps reading level and state."""

    def __init__(self, period=0.5, capacity=600):
        self.tank = None
        self.idn = ""
        self.setpoint = None
        self._period = period
        self._data = deque(maxlen=capacity)  # (t [s], level [ml])
        self._state, self._error = "", None
        self._lock = threading.Lock()
        self._t0 = time.monotonic()
        threading.Thread(target=self._loop, daemon=True).start()

    def connect(self, port):
        self.disconnect()
        tank = SimulatedTank() if port.upper() == "SIM" else Tank(port)
        self.idn = tank.identify()
        with self._lock:
            self._data.clear()
            self._t0 = time.monotonic()
        self.tank = tank

    def disconnect(self):
        tank, self.tank, self.idn, self.setpoint = self.tank, None, "", None
        if tank is not None:
            try:
                tank.close()
            except Exception:
                pass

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


inst = Instrument()
app = Dash(__name__, title="Tank level")
server = app.server  # the underlying Flask app


def reading_text(data, error):
    if inst.tank is None or error:
        return ""  # the header badge already reports it
    return f"{data[-1][1]:.1f} ml" if data else "…"


# ---------------- Layout ----------------
setup_tab = html.Div([
    html.Div(className="card row", children=[
        html.Label("Serial port", htmlFor="port"),
        dcc.Input(id="port", type="text", value=DEFAULT_PORT, debounce=True),
        html.Button("Connect", id="connect"),
        html.Button("Disconnect", id="disconnect", className="danger"),
    ]),
    dcc.Loading(html.Div(id="conn-msg", className="msg")),
    html.H3("Manual pumps"),
    html.Div(className="card row", children=[
        html.Button("Fill", id="btn-fill"),
        html.Button("Empty", id="btn-empty"),
        html.Button("Stop", id="btn-stop", className="danger"),
        html.Span(id="pump-msg", className="msg"),
    ]),
    html.Div(id="setup-reading", className="reading"),
])

calibration_tab = html.Div([
    html.H3("1. Tare"),
    html.Div(className="card row", children=[
        html.Span("Leave the empty tank on the scale, then:"),
        html.Button("Tare", id="btn-tare"),
    ]),
    html.H3("2. Calibrate"),
    html.Div(className="card row", children=[
        html.Label("Known weight (g)", htmlFor="cal-weight"),
        dcc.Input(id="cal-weight", type="number", value=100, min=0),
        html.Button("Calibrate", id="btn-cal"),
    ]),
    dcc.Loading(html.Div(id="cal-msg", className="msg")),
    html.Div(id="cal-reading", className="reading"),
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
    action = {"btn-fill": tank.fill, "btn-empty": tank.empty, "btn-stop": tank.stop}[ctx.triggered_id]
    try:
        return f"{ctx.triggered_id[4:].capitalize()}: {action()}"
    except Exception as e:
        return f"Instrument error: {e}"


@callback(
    Output("cal-msg", "children"),
    Input("btn-tare", "n_clicks"),
    Input("btn-cal", "n_clicks"),
    State("cal-weight", "value"),
    prevent_initial_call=True,
)
def calibration(_t, _c, weight):
    tank = inst.tank
    if tank is None:
        return "Connect first"
    try:
        if ctx.triggered_id == "btn-tare":
            return f"Tare: {tank.tare()}"
        if weight is None or weight <= 0:
            return "The known weight must be greater than 0 g"
        return f"Calibration factor: {tank.calibrate(weight):.3f} counts/g"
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
    Output("setup-reading", "children"),
    Output("cal-reading", "children"),
    Output("ctrl-reading", "children"),
    Output("ctrl-state", "children"),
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
    fig.add_scatter(x=[t for t, _ in data], y=[v for _, v in data], name="level",
                    line_color="#1d6fa5")
    if inst.setpoint is not None:
        fig.add_hline(y=inst.setpoint, line_dash="dash", line_color="#9b2226",
                      annotation_text="setpoint")
    fig.update_layout(template="plotly_white", height=380, uirevision="fixed",
                      xaxis_title="time (s)", yaxis_title="level (ml)",
                      margin=dict(l=60, r=20, t=20, b=50))
    state_text = f"State: {state}" if inst.tank is not None and state else ""
    return text, text, text, state_text, fig, *status


if __name__ == "__main__":
    atexit.register(inst.disconnect)  # leave the pumps stopped on exit
    app.run(debug=True, use_reloader=False)
