"""
Entregable 3 - Step 1: both instruments in one program, without interface.

- Tank:         Arduino (pumps + scale, Entregable 2), SCPI over serial
- RedPitayaRC:  Red Pitaya (RC level sensor, Entregable 1), SCPI over the network

Each class has its own lock, so later the acquisition thread, the calibration
and the controller can use the same instrument safely at the same time.

Test:  python3 instruments.py   (prints weight and RC gain every second)
"""
import threading
import time

import numpy as np
import serial                     # pip install pyserial
import redpitaya_scpi as scpi     # redpitaya_scpi.py in this folder

PORT = '/dev/cu.usbserial-10'     # Arduino port (Windows: 'COM5')
RP_IP = '10.209.3.92'             # Red Pitaya IP


class InstrumentError(Exception):
    """An instrument does not answer or the connection is lost."""


# =====================================================================
# Arduino (Entregable 2)
# =====================================================================
class Tank:
    def __init__(self, port, baud=9600):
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
            except (serial.SerialException, OSError) as e:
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
    def level(self):           return float(self.query('MEAS:LEV?'))     # [g] (= ml of water)
    def set_level(self, g):    return self.query(f'LEV:SET {g}')
    def state(self):           return self.query('STAT?')

    def close(self):
        try:
            self.stop()
        finally:
            self.ser.close()


# =====================================================================
# Red Pitaya (Entregable 1)
# =====================================================================
class RedPitayaRC:
    FS = 125e6
    N = 16384

    def __init__(self, ip, freq=3000, ampl=0.5, hv=20):
        self.ip, self.freq, self.ampl, self.hv = ip, freq, ampl, hv
        self.lock = threading.Lock()
        self.rp = None
        self.connect()

    # ---------- connection ----------
    def connect(self):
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


# =====================================================================
# Test: both instruments from the same program
# =====================================================================
if __name__ == '__main__':
    tank = Tank(PORT)
    rc = RedPitayaRC(RP_IP)
    print(tank.identify())
    print('Ctrl+C to stop')
    try:
        while True:
            t0 = time.time()
            w = tank.level()
            g = rc.gain()
            print(f'weight = {w:7.1f} g | G = {g:6.2f} dB | pumps: {tank.state()}'
                  f' | {time.time() - t0:.2f} s per cycle')
            time.sleep(max(0, 1 - (time.time() - t0)))
    except KeyboardInterrupt:
        pass
    finally:
        tank.close()
        rc.close()
