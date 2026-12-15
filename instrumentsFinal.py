"""
Entregable 3 - everything except the interface, in one file, organized in layers:
instruments, acquisition, calibration, control and the System class that joins them.
Nothing here uses Dash; app.py only calls the methods of System.

Test without interface:  python instruments.py --sim   (or without --sim in the lab)
"""
import atexit
import json
import numpy as np
import threading
import time
from collections import deque

# ===========================================================================
# CONFIGURATION
# ===========================================================================
SERIAL_PORT = '/dev/cu.usbserial-10'   # Arduino port (Windows: 'COM9')
RP_IP = '10.209.3.92'                  # Red Pitaya IP

RC_FREQ = 3000          # default RC frequency [Hz] (chosen in Entregable 1)
RC_AMPL = 0.5           # generator amplitude [V] -> Vin p-p = 1 V
RC_HV = 20              # IN2 jumper on HV -> signal divided by 20

TANK_MAX_G = 600        # maximum safe weight of water in the tank [g]
ACQ_PERIOD = 0.5        # acquisition period [s]
UI_TIMEOUT = 5          # manual pumps stop if the browser stops refreshing for this long [s]

CALIBRATION_FILE = 'calibration.json'


# ===========================================================================
# LAYER 1 · INSTRUMENTS (SCPI over serial and network)
# ===========================================================================
class InstrumentError(Exception):
    """An instrument does not answer or the connection is lost."""


# =====================================================================
# Arduino: pumps + scale (Entregable 2), SCPI over serial
# =====================================================================
class Tank:
    def __init__(self, port, baud=9600):
        import serial                      # pip install pyserial
        self._serial_mod = serial
        self.lock = threading.Lock()
        try:
            self.ser = serial.Serial(port, baud, timeout=4)
        except (serial.SerialException, OSError) as e:
            raise InstrumentError(f'Arduino: cannot open {port}: {e}')
        # opening the port resets the Arduino; it tares the scale and sends READY
        t0 = time.time()
        while time.time() - t0 < 10:
            if self.ser.readline().decode(errors='ignore').strip() == 'READY':
                break
        self.ser.reset_input_buffer()

    def query(self, cmd):
        """Send an SCPI command and return the one-line answer."""
        with self.lock:
            try:
                self.ser.write((cmd + '\n').encode())
                ans = self.ser.readline().decode(errors='ignore').strip()
            except (self._serial_mod.SerialException, OSError) as e:
                raise InstrumentError(f'Arduino: {e}')
        if ans == '':
            raise InstrumentError('Arduino does not answer')
        return ans

    def identify(self):        return self.query('*IDN?')
    def fill(self):            return self.query('PUMP:FILL')
    def empty(self):           return self.query('PUMP:EMPTY')
    def stop(self):            return self.query('PUMP:STOP')
    def tare(self):            return self.query('SCAL:TARE')
    def calibrate(self, g):    return float(self.query(f'SCAL:CAL {g}'))
    def level(self):           return float(self.query('MEAS:LEV?'))      # [g] (= ml of water)
    def set_level(self, g):    return self.query(f'LEV:SET {g}')
    def state(self):           return self.query('STAT?')

    def close(self):
        try:
            self.stop()
        finally:
            self.ser.close()


# =====================================================================
# Red Pitaya: RC sensor (Entregable 1), SCPI over the network
# =====================================================================
class RedPitayaRC:
    FS = 125e6
    N = 16384

    def __init__(self, ip, freq=3000, ampl=0.5, hv=20):
        self.ip, self.freq, self.ampl, self.hv = ip, freq, ampl, hv
        self.lock = threading.Lock()
        self.rp = None
        try:
            self.connect()
        except InstrumentError as e:      # the program starts anyway; acquisition retries
            print(e)

    # ---------- connection ----------
    def connect(self):
        import redpitaya_scpi as scpi      # redpitaya_scpi.py in this folder
        with self.lock:
            try:
                self.rp = scpi.scpi(self.ip, timeout=3)
                self.rp._socket.getpeername()          # raises if not connected
            except Exception as e:
                self.rp = None
                raise InstrumentError(f'Red Pitaya: cannot connect to {self.ip}: {e}')
            self._generate()

    def _clean(self):
        """Discard pending answers (e.g. 'ERR!' after SOUR1:VOLT on this board)."""
        s = self.rp._socket
        s.settimeout(0.3)
        try:
            while s.recv(65536):
                pass
        except Exception:
            pass
        s.settimeout(3)

    # ---------- generation ----------
    def _generate(self):
        r = self.rp
        r.tx_txt('GEN:RST')
        r.tx_txt('SOUR1:FUNC SINE')
        r.tx_txt(f'SOUR1:FREQ:FIX {self.freq}')
        r.tx_txt(f'SOUR1:VOLT {self.ampl}')
        r.tx_txt('OUTPUT1:STATE ON')
        r.tx_txt('SOUR1:TRig:INT')
        time.sleep(0.3)
        self._clean()

    def set_frequency(self, freq):
        with self.lock:
            self._check()
            self.freq = float(freq)
            try:
                self._generate()
            except Exception as e:
                raise InstrumentError(f'Red Pitaya: {e}')

    # ---------- acquisition ----------
    def _acquire(self):
        """IN2 (voltage on the capacitor): time [s], voltage [V]."""
        r = self.rp
        dec = next((d for d in [1, 2, 4, 8, 16, 32, 64, 128, 256, 512, 1024]
                    if d >= self.FS * 10 / (self.N * self.freq)), 1024)
        t_buf = self.N * dec / self.FS
        self._clean()
        r.tx_txt('ACQ:RST')
        r.tx_txt('ACQ:DATA:FORMAT ASCII')
        r.tx_txt('ACQ:DATA:UNITS VOLTS')
        r.tx_txt(f'ACQ:DEC {dec}')
        r.tx_txt('ACQ:START')
        time.sleep(t_buf + 0.05)
        r.tx_txt('ACQ:TRig NOW')
        for _ in range(100):
            r.tx_txt('ACQ:TRig:STAT?')
            if 'TD' in r.rx_txt():
                break
        time.sleep(t_buf + 0.05)
        r.tx_txt('ACQ:SOUR2:DATA?')
        resp = r.rx_txt().strip()
        while not resp.startswith('{'):
            resp = r.rx_txt().strip()
        v = np.array(resp.strip('{}').replace('  ', '').split(','), dtype=float) * self.hv
        return np.arange(len(v)) * dec / self.FS, v

    # ---------- processing ----------
    def gain(self, attempts=3):
        """Gain G = Vout/Vin [dB] at the working frequency (sine fit).
        A capture that is not a clean sine restarts the generator; NaN if it keeps failing."""
        with self.lock:
            self._check()
            try:
                for _ in range(attempts):
                    t, v = self._acquire()
                    w = 2 * np.pi * self.freq
                    M = np.column_stack([np.sin(w * t), np.cos(w * t), np.ones_like(t)])
                    coef = np.linalg.lstsq(M, v, rcond=None)[0]
                    r2 = 1 - np.var(v - M @ coef) / np.var(v) if np.var(v) > 0 else 0
                    if r2 > 0.9:
                        vout = 2 * np.hypot(coef[0], coef[1])
                        return 20 * np.log10(vout / (2 * self.ampl))
                    self._generate()
                return float('nan')
            except InstrumentError:
                raise
            except Exception as e:                 # socket timeout, broken pipe...
                self.rp = None
                raise InstrumentError(f'Red Pitaya: {e}')

    def _check(self):
        if self.rp is None:
            raise InstrumentError('Red Pitaya not connected')

    def close(self):
        with self.lock:
            if self.rp is not None:
                try:
                    self.rp.tx_txt('OUTPUT1:STATE OFF')
                    self.rp.close()
                except Exception:
                    pass
                self.rp = None


# ===========================================================================
# SIMULATOR of both instruments (python app.py --sim)
# ===========================================================================
PUMP_RATE = 8.0          # [g/s]
TUBE_WATER = 4.0         # water that keeps falling after the pump stops [g]


class SimTank:
    def __init__(self):
        self.lock = threading.Lock()
        self.water = 30.0          # real water in the tank [g]
        self.offset = 30.0         # tare
        self.scale = 1.0
        self.state_ = 'STOP'
        self.setpoint = 0.0
        self.t_last = time.time()
        self.t_ctrl = 0.0
        self.extra = 0.0           # water still in the tube
        self.connected = True

    def _update(self):
        now = time.time()
        dt, self.t_last = now - self.t_last, now
        if self.state_ in ('FILL', 'CTRL_FILL'):
            self.water += PUMP_RATE * dt
            self.extra = TUBE_WATER
        elif self.state_ in ('EMPTY', 'CTRL_EMPTY'):
            self.water = max(10.0, self.water - PUMP_RATE * dt)   # pump sucks air below 10 g
            self.extra = -TUBE_WATER
        else:                                                    # tube water settles
            step = np.sign(self.extra) * min(abs(self.extra), 2.0 * dt)
            self.water += step
            self.extra -= step
        lvl = self.water - self.offset
        if self.state_ == 'CTRL_FILL' and lvl >= self.setpoint or \
           self.state_ == 'CTRL_EMPTY' and lvl <= self.setpoint or \
           self.state_.startswith('CTRL') and now - self.t_ctrl > 120:
            self.state_ = 'STOP'

    def _cmd(self):
        if not self.connected:
            time.sleep(0.5)
            raise InstrumentError('Arduino does not answer (simulated)')
        self._update()

    def identify(self):      self._cmd(); return 'PVI,TankLevelControl,SIMULATOR,1.0'
    def fill(self):          self._cmd(); self.state_ = 'FILL'; return 'OK'
    def empty(self):         self._cmd(); self.state_ = 'EMPTY'; return 'OK'
    def stop(self):          self._cmd(); self.state_ = 'STOP'; return 'OK'
    def state(self):         self._cmd(); return self.state_

    def tare(self):
        self._cmd(); time.sleep(1.0); self.state_ = 'STOP'
        self.offset = self.water
        return 'OK'

    def calibrate(self, g):
        self._cmd(); time.sleep(1.0)
        return 725.0

    def level(self):
        self._cmd()
        return float(self.water - self.offset + np.random.normal(0, 0.4))

    def set_level(self, g):
        self._cmd()
        self.setpoint = float(g)
        self.t_ctrl = time.time()
        self.state_ = 'CTRL_FILL' if self.water - self.offset < g else 'CTRL_EMPTY'
        return 'OK'

    def close(self):
        pass


class SimRC:
    """G [dB] decreases with the water, like the real sensor at 3 kHz (-5.5 dB empty, about -12 dB full)."""
    def __init__(self, tank, freq=3000):
        self.tank = tank
        self.freq = freq
        self.connected = True
        self.lock = threading.Lock()

    def connect(self):
        if not self.connected:
            raise InstrumentError('Red Pitaya: cannot connect (simulated)')

    def set_frequency(self, f):
        self.freq = float(f)

    def gain(self):
        time.sleep(0.25)                                  # a real capture takes time
        if not self.connected:
            raise InstrumentError('Red Pitaya does not answer (simulated)')
        if np.random.rand() < 0.03:
            return float('nan')                           # a failed capture
        w = max(self.tank.water - 10, 0)
        k = self.freq / 3000
        return float(-5.5 - 7.0 * (1 - np.exp(-w * k / 350)) + np.random.normal(0, 0.08))

    def close(self):
        pass


# ===========================================================================
# LAYER 2 · ACQUISITION (thread that measures and stores)
# ===========================================================================
NAN = float('nan')


class Acquisition(threading.Thread):
    def __init__(self, tank, rc, period=0.5):
        super().__init__(daemon=True)
        self.tank, self.rc, self.period = tank, rc, period
        self.lock = threading.Lock()
        self.samples = deque(maxlen=2000)     # dicts: t, weight, g, state
        self.seq = 0                          # number of samples taken so far
        self.tank_error = None
        self.rc_error = None
        self._rc_retry = 0.0
        self.listeners = []                   # functions called with each new sample
        self._stop = threading.Event()

    def run(self):
        while not self._stop.is_set():
            t0 = time.time()
            sample = {'t': t0, 'weight': NAN, 'g': NAN, 'state': '?'}

            # ----- scale + pump state (Arduino) -----
            try:
                sample['weight'] = self.tank.level()
                sample['state'] = self.tank.state()
                self.tank_error = None
            except (InstrumentError, ValueError) as e:
                self.tank_error = str(e)

            # ----- RC sensor (Red Pitaya); after an error, retry the connection every 5 s -----
            if self.rc_error is None or t0 > self._rc_retry:
                try:
                    if self.rc_error is not None:
                        self.rc.connect()
                    sample['g'] = self.rc.gain()
                    self.rc_error = None
                except InstrumentError as e:
                    self.rc_error = str(e)
                    self._rc_retry = t0 + 5

            with self.lock:
                self.samples.append(sample)
                self.seq += 1
            for listener in self.listeners:
                try:
                    listener(sample)
                except Exception as e:                       # a listener must never kill acquisition
                    print('listener error:', e)

            self._stop.wait(max(0.0, self.period - (time.time() - t0)))

    def stop(self):
        self._stop.set()

    def latest(self):
        with self.lock:
            return dict(self.samples[-1]) if self.samples else None

    def history(self, seconds=120):
        now = time.time()
        with self.lock:
            return [s for s in self.samples if now - s['t'] <= seconds]

    def wait_new(self, k, stop_event, timeout=60):
        """Waits for k new samples taken after this call; returns them (or fewer if stopped)."""
        with self.lock:
            start = self.seq
        t0 = time.time()
        while not stop_event.is_set() and time.time() - t0 < timeout:
            with self.lock:
                n = self.seq - start
                if n >= k:
                    return list(self.samples)[-n:][:k]
            time.sleep(0.1)
        with self.lock:
            n = min(self.seq - start, len(self.samples))
            return list(self.samples)[-n:] if n > 0 else []


# ===========================================================================
# LAYER 3 · CALIBRATION (experiment Run/Stop and fit)
# ===========================================================================
class Calibration:
    def __init__(self, tank, acq):
        self.tank, self.acq = tank, acq
        self.data = []                    # one dict per measured point
        self.fit = None                   # dict with the fit, or None
        self.running = False
        self.meta = None                  # frequency and tare of the current data
        self.status = 'sin datos'
        self._stop = threading.Event()
        self._thread = None
        self.lock = threading.Lock()

    # ================= experiment =================
    def start(self, n_points, repetitions, w_min, w_max, readings, freq, tare_id):
        if self.running:
            raise RuntimeError('El experimento ya está en marcha')
        if not (0 <= w_min < w_max):
            raise ValueError('Rango no válido: hace falta 0 ≤ mínimo < máximo')
        if n_points < 2 or repetitions < 1 or readings < 1:
            raise ValueError('Parámetros no válidos')
        self._stop.clear()
        with self.lock:
            self.data = []
        self.meta = {'freq': float(freq), 'tare_id': int(tare_id)}   # conditions of these data
        self.running = True
        self.status = 'arrancando'
        self._thread = threading.Thread(
            target=self._run, daemon=True,
            args=(int(n_points), int(repetitions), float(w_min), float(w_max), int(readings), freq, tare_id))
        self._thread.start()

    def stop(self):
        self._stop.set()

    def _run(self, n_points, repetitions, w_min, w_max, readings, freq, tare_id):
        targets_up = list(np.linspace(w_min, w_max, n_points))
        targets = targets_up + targets_up[-2::-1]                 # up, then down
        total = repetitions * len(targets)
        k = 0
        try:
            for rep in range(1, repetitions + 1):
                for j, target in enumerate(targets):
                    if self._stop.is_set():
                        self.status = f'parado por el usuario · {k}/{total} medidas'
                        return
                    k += 1
                    direction = 'subida' if j < len(targets_up) else 'bajada'
                    self.status = f'en curso · medida {k}/{total} · hacia {target:.0f} g ({direction})'
                    self._measure_point(rep, direction, target, readings)
            self.status = f'terminado · {total} medidas'
        except Exception as e:
            self.status = f'parado por error: {e}'
        finally:
            try:
                self.tank.stop()
            except InstrumentError:
                pass
            self.running = False

    def _measure_point(self, rep, direction, target, readings):
        # 1) move the level with the Arduino loop and wait until the pump stops
        self.tank.set_level(round(target, 1))
        t0 = time.time()
        while True:
            s = self.acq.wait_new(1, self._stop, timeout=10)
            if self._stop.is_set():
                return
            if s and s[-1]['state'] == 'STOP' and time.time() - t0 > 1.0:
                break
            if time.time() - t0 > 150:
                raise RuntimeError('la bomba no se detiene (¿Arduino desconectado?)')
        # 2) wait until the water settles: 3 consecutive weights within 2 g
        t0 = time.time()
        while time.time() - t0 < 30:
            s = self.acq.wait_new(3, self._stop, timeout=10)
            if self._stop.is_set():
                return
            w = [x['weight'] for x in s]
            if len(w) == 3 and max(w) - min(w) < 2.0:
                break
        # 3) take the readings: scale and RC of the same acquisition cycle
        samples = []
        t0 = time.time()
        while len(samples) < readings and time.time() - t0 < 60:
            for x in self.acq.wait_new(1, self._stop, timeout=10):
                if not np.isnan(x['g']) and not np.isnan(x['weight']):
                    samples.append(x)
            if self._stop.is_set():
                return
        if not samples:
            raise RuntimeError('el RC no da medidas válidas')
        g = np.array([x['g'] for x in samples])
        w = np.array([x['weight'] for x in samples])
        med = np.median(g)
        mad = np.median(np.abs(g - med)) or 1e-9
        keep = np.abs(g - med) <= 3 * 1.4826 * mad          # discard absurd RC readings
        point = {
            'rep': rep, 'dir': direction, 'target': round(float(target), 1),
            'weight': round(float(np.median(w[keep])), 2),
            'g': round(float(np.median(g[keep])), 3),
            'g_std': round(float(np.std(g[keep])), 3),
            'n': int(keep.sum()),
        }
        # 4) did we reach the target? (min / max of the range)
        if abs(point['weight'] - target) > 20:
            raise RuntimeError(f'no se alcanza {target:.0f} g (medido {point["weight"]:.0f} g): '
                               '¿falta agua o el rango es demasiado grande?')
        with self.lock:
            self.data.append(point)

    # ================= fit =================
    def do_fit(self, degree):
        """Fits weight = polynomial(G) to the last data. The curve keeps the frequency
        and tare under which the data were taken."""
        with self.lock:
            pts = list(self.data)
        if self.running:
            raise RuntimeError('Espere a que termine o pare el experimento')
        if not pts or self.meta is None:
            raise ValueError('No hay datos: lance primero el experimento (Run)')
        freq, tare_id = self.meta['freq'], self.meta['tare_id']
        if len(pts) < degree + 2:
            raise ValueError(f'Hacen falta al menos {degree + 2} puntos para un polinomio de grado {degree}')
        g = np.array([p['g'] for p in pts])
        w = np.array([p['weight'] for p in pts])
        coef = np.polyfit(g, w, degree)                     # weight = f(G): no inversion needed
        res = w - np.polyval(coef, g)
        gs = np.linspace(g.min(), g.max(), 200)
        slope = np.polyval(np.polyder(coef), gs)
        monotonic = bool(np.all(slope < 0) or np.all(slope > 0))
        worst = int(np.argmax(np.abs(res)))
        up = [abs(r) for r, p in zip(res, pts) if p['dir'] == 'subida']
        down = [abs(r) for r, p in zip(res, pts) if p['dir'] == 'bajada']
        self.fit = {
            'degree': int(degree), 'coef': [float(c) for c in coef],
            'g_min': float(g.min()), 'g_max': float(g.max()),
            'w_min': float(w.min()), 'w_max': float(w.max()),
            'rmse': float(np.sqrt(np.mean(res ** 2))),
            'max_err': float(abs(res[worst])), 'max_err_at': float(w[worst]),
            'mae_up': float(np.mean(up)) if up else None,
            'mae_down': float(np.mean(down)) if down else None,
            'monotonic': monotonic, 'n_points': len(pts),
            'freq': float(freq), 'tare_id': int(tare_id),
            'time': time.strftime('%Y-%m-%d %H:%M'),
        }
        return self.fit

    def weight_from_g(self, g):
        """Weight [g] estimated from the RC gain; (value, out_of_range)."""
        if self.fit is None or g is None or np.isnan(g):
            return None, False
        out = not (self.fit['g_min'] - 0.05 <= g <= self.fit['g_max'] + 0.05)
        return float(np.polyval(self.fit['coef'], g)), out

    def validity(self, freq, tare_id):
        """(usable, message) for the current fit."""
        if self.fit is None:
            return False, 'sin calibrar'
        if abs(self.fit['freq'] - freq) > 1e-6:
            return False, f'curva no válida: calibrada a {self.fit["freq"]:.0f} Hz, ahora {freq:.0f} Hz'
        if not self.fit['monotonic']:
            return False, 'curva no válida: no es monótona (no invertible) en el rango'
        if self.fit['tare_id'] != tare_id:
            return True, 'aviso: se ha tarado después de calibrar (válida solo si se taró en el mismo nivel mínimo)'
        return True, 'calibrada'

    # ================= save / load =================
    def save(self, path):
        with open(path, 'w') as f:
            json.dump({'data': self.data, 'fit': self.fit}, f, indent=1)

    def load(self, path):
        try:
            with open(path) as f:
                d = json.load(f)
            self.data, self.fit = d.get('data', []), d.get('fit')
            if self.fit:
                self.fit['tare_id'] = -1        # a saved curve comes from an earlier tare
                self.meta = {'freq': self.fit['freq'], 'tare_id': -1}
                self.status = f'curva cargada de {path} ({self.fit["time"]})'
        except (OSError, ValueError):
            pass


# ===========================================================================
# LAYER 4 · CONTROL (hysteresis on the PC)
# ===========================================================================
class Controller:
    def __init__(self, tank, calib, max_weight):
        self.tank, self.calib, self.max_weight = tank, calib, max_weight
        self.running = False
        self.sensor = 'scale'          # 'scale' or 'rc'
        self.setpoint = 0.0
        self.h = 5.0
        self.action = 'stop'
        self.status = 'parado'
        self.history = deque(maxlen=1200)   # t, measurement, setpoint, error, scale weight
        self._bad = 0
        self.lock = threading.Lock()

    def start(self, sensor, setpoint, h):
        with self.lock:
            self.sensor, self.setpoint, self.h = sensor, float(setpoint), float(h)
            self.history.clear()
            self.action = None
            self._bad = 0
            self.running = True
            self.status = f'en marcha · sensor {"báscula" if sensor == "scale" else "RC"}'

    def update_params(self, setpoint, h):
        with self.lock:
            self.setpoint, self.h = float(setpoint), float(h)

    def stop(self, reason='parado por el usuario'):
        with self.lock:
            was = self.running
            self.running = False
            self.status = reason
        if was:
            try:
                self.tank.stop()
            except InstrumentError:
                pass
            self.action = 'stop'

    def _send(self, action):
        if action == self.action:
            return
        {'fill': self.tank.fill, 'empty': self.tank.empty, 'stop': self.tank.stop}[action]()
        self.action = action

    def on_sample(self, s):
        """Called by the acquisition thread with each new sample."""
        if not self.running:
            return
        # ----- measurement from the chosen sensor -----
        if self.sensor == 'scale':
            meas = s['weight']
        else:
            meas, _ = self.calib.weight_from_g(s['g'])
            meas = np.nan if meas is None else meas
        if np.isnan(meas):
            self._bad += 1
            if self._bad >= 3:                    # 3 samples without measurement -> safe stop
                self.stop('parado: el sensor no da medida (¿desconectado?)')
            return
        self._bad = 0
        # ----- hysteresis -----
        with self.lock:
            sp, h = self.setpoint, self.h
        error = sp - meas
        if error > h:
            action = 'fill'
        elif error < -h:
            action = 'empty'
        else:
            action = 'stop'
        if action == 'fill' and s['weight'] >= self.max_weight:   # never overflow (scale as guard)
            action = 'stop'
        try:
            self._send(action)
        except InstrumentError as e:
            self.stop(f'parado: {e}')
            return
        self.history.append((s['t'], meas, sp, error, s['weight']))


# ===========================================================================
# COORDINATION (safety rules between modes) · used by the interface
# ===========================================================================
class Busy(Exception):
    """The action is not allowed in the current situation (message for the user)."""


class System:
    def __init__(self, simulate=False):
        if simulate:
            self.tank = SimTank()
            self.rc = SimRC(self.tank, RC_FREQ)
        else:
            self.tank = Tank(SERIAL_PORT)
            self.rc = RedPitayaRC(RP_IP, RC_FREQ, RC_AMPL, RC_HV)
        self.idn = self._safe(self.tank.identify, '?')
        self.tare_id = 0
        self.manual = None                      # 'fill' / 'empty' / None
        self.last_ui = time.time()

        self.acq = Acquisition(self.tank, self.rc, ACQ_PERIOD)
        self.calib = Calibration(self.tank, self.acq)
        self.calib.load(CALIBRATION_FILE)
        self.ctrl = Controller(self.tank, self.calib, TANK_MAX_G)
        self.acq.listeners += [self.ctrl.on_sample, self._watchdog]
        self.acq.start()
        atexit.register(self.shutdown)

    @staticmethod
    def _safe(f, default=None):
        try:
            return f()
        except InstrumentError:
            return default

    # ---------- safety ----------
    def _busy(self, what):
        if self.ctrl.running:
            raise Busy(f'{what}: el control automático está activo. Párelo primero.')
        if self.calib.running:
            raise Busy(f'{what}: hay un experimento de calibración en marcha. Párelo primero.')

    def ui_ping(self):
        """Called by every refresh of the interface."""
        self.last_ui = time.time()

    def _watchdog(self, sample):
        # browser closed with a manual pump running -> stop it
        if self.manual and time.time() - self.last_ui > UI_TIMEOUT:
            self._safe(self.tank.stop)
            self.manual = None
        # Red Pitaya lost while controlling with RC
        if self.ctrl.running and self.ctrl.sensor == 'rc' and self.acq.rc_error:
            self.ctrl.stop(f'parado: Red Pitaya desconectada ({self.acq.rc_error})')
        # Arduino lost
        if self.acq.tank_error:
            if self.ctrl.running:
                self.ctrl.stop(f'parado: {self.acq.tank_error}')
            if self.calib.running:
                self.calib.stop()
            self.manual = None

    def shutdown(self):
        self.ctrl.stop('programa cerrado')
        self.calib.stop()
        self._safe(self.tank.stop)
        self.acq.stop()
        self.rc.close()

    # ---------- Setup ----------
    def pump(self, action):
        if action != 'stop':
            self._busy('Bombas manuales')
            if action == 'fill' and self._weight() >= TANK_MAX_G:
                raise Busy(f'Depósito lleno (≥ {TANK_MAX_G} g)')
        if action == 'stop':
            self.ctrl.stop('parado: bombas paradas a mano')
            self.calib.stop()
        try:
            {'fill': self.tank.fill, 'empty': self.tank.empty, 'stop': self.tank.stop}[action]()
        except InstrumentError as e:
            raise Busy(str(e))
        self.manual = None if action == 'stop' else action

    def tare(self):
        self._busy('Tarar')
        self._call(self.tank.tare)
        self.tare_id += 1
        self.manual = None

    def scale(self, ref_g):
        self._busy('Escalar')
        if not ref_g or ref_g <= 0:
            raise Busy('Indique un peso de referencia > 0 g')
        return self._call(lambda: self.tank.calibrate(ref_g))

    def set_frequency(self, f):
        self._busy('Cambiar frecuencia')
        if not f or not (100 <= f <= 1e6):
            raise Busy('Frecuencia fuera de rango (100 Hz – 1 MHz)')
        self._call(lambda: self.rc.set_frequency(f))

    def _call(self, f):
        try:
            return f()
        except InstrumentError as e:
            raise Busy(str(e))

    def _weight(self):
        s = self.acq.latest()
        return s['weight'] if s else np.nan

    def rc_weight(self, g):
        """(text for the Setup indicator, usable)."""
        ok, msg = self.calib.validity(self.rc.freq, self.tare_id)
        if not ok:
            return msg, False
        w, out = self.calib.weight_from_g(g)
        if w is None:
            return 'sin medida RC', False
        txt = f'{w:.0f} g' + (' (fuera del rango calibrado)' if out else '')
        if msg != 'calibrada':
            txt += f' · {msg}'
        return txt, True

    # ---------- Calibration ----------
    def cal_run(self, n_points, reps, w_min, w_max, readings):
        self._busy('Run')
        if self.acq.rc_error:
            raise Busy(f'Red Pitaya no disponible: {self.acq.rc_error}')
        if w_max > TANK_MAX_G:
            raise Busy(f'Máximo por encima del límite del depósito ({TANK_MAX_G} g)')
        self.manual = None
        try:
            self.calib.start(n_points, reps, w_min, w_max, readings, self.rc.freq, self.tare_id)
        except (ValueError, RuntimeError) as e:
            raise Busy(str(e))

    def cal_fit(self, degree):
        try:
            fit = self.calib.do_fit(int(degree))
        except (ValueError, RuntimeError, TypeError) as e:
            raise Busy(str(e))
        self.calib.save(CALIBRATION_FILE)
        return fit

    # ---------- Control ----------
    def ctrl_start(self, sensor, setpoint, h):
        if self.calib.running:
            raise Busy('Hay un experimento de calibración en marcha. Párelo primero.')
        if setpoint is None or h is None or h < 0:
            raise Busy('Indique consigna e histéresis (≥ 0)')
        lo, hi = 0.0, float(TANK_MAX_G)
        if sensor == 'rc':
            ok, msg = self.calib.validity(self.rc.freq, self.tare_id)
            if not ok:
                raise Busy(f'Sensor RC no disponible: {msg}')
            if self.acq.rc_error:
                raise Busy(f'Red Pitaya no disponible: {self.acq.rc_error}')
            lo, hi = max(lo, self.calib.fit['w_min']), min(hi, self.calib.fit['w_max'])
        if not (lo <= setpoint <= hi):
            raise Busy(f'Consigna fuera de rango: {lo:.0f} – {hi:.0f} g')
        if self.acq.tank_error:
            raise Busy(self.acq.tank_error)
        self.manual = None
        if self.ctrl.running:                     # already running: only new parameters
            if sensor != self.ctrl.sensor:
                raise Busy('Para cambiar de sensor, pare el control primero')
            self.ctrl.update_params(setpoint, h)
            return 'parámetros actualizados'
        self.ctrl.start(sensor, setpoint, h)
        return 'control en marcha'


# ===========================================================================
# Test without interface
# ===========================================================================
if __name__ == '__main__':
    import sys
    s = System(simulate='--sim' in sys.argv)
    print(s.idn)
    try:
        while True:
            x = s.acq.latest()
            if x:
                print(f"weight = {x['weight']:7.1f} g | G = {x['g']:6.2f} dB | pumps: {x['state']}")
            time.sleep(1)
    except KeyboardInterrupt:
        s.shutdown()
