"""
Hito 5 - Arduino (scale + pumps, SCPI over serial) and Red Pitaya (RC circuit,
SCPI over TCP) controlled from the same Python program.
The tank is filled and emptied N times in level steps. At each step the pump
stops, the water settles, and the level (scale) and the gain of the RC circuit
are measured and stored in a vector.
Run:  python3 Hito5.py
"""
import time
import numpy as np
import matplotlib.pyplot as plt
import redpitaya_scpi as scpi             # redpitaya_scpi.py must be in this folder

from Entregable2Python import Tank, PORT  # Arduino instrument (deliverable 2)

# ===== Red Pitaya / RC circuit (deliverable 1) =====
RP_IP = '10.209.3.92'
F_RC = 3000          # working frequency chosen in deliverable 1 [Hz]
AMPL = 0.5           # generator amplitude [V] -> Vin p-p = 1 V
FS = 125e6
N = 16384
HV = 20              # IN2 jumper on HV

# ===== Cycle parameters =====
N_CYCLES = 1
LEVEL_FULL = 440     # [ml]
LEVEL_EMPTY = 40     # [ml]  (not 0, so the pump never runs dry)
STEP = 50            # level step between measurements [ml]


# ---------- Red Pitaya ----------
def _clean(rp):
    """Discards pending answers (e.g. 'ERR!' after SOUR1:VOLT)."""
    rp._socket.settimeout(0.3)
    try:
        while rp._socket.recv(65536):
            pass
    except Exception:
        pass
    rp._socket.settimeout(None)


def rc_generate(rp, freq=F_RC):
    """Sine wave on OUT1 (input of the RC filter)."""
    rp.tx_txt('GEN:RST')
    rp.tx_txt('SOUR1:FUNC SINE')
    rp.tx_txt(f'SOUR1:FREQ:FIX {freq}')
    rp.tx_txt(f'SOUR1:VOLT {AMPL}')
    rp.tx_txt('OUTPUT1:STATE ON')
    rp.tx_txt('SOUR1:TRig:INT')
    time.sleep(0.3)
    _clean(rp)


def rc_acquire(rp, freq=F_RC):
    """Acquires IN2 (voltage on the capacitor); returns time [s] and voltage [V]."""
    dec = next((d for d in [1, 2, 4, 8, 16, 32, 64, 128, 256, 512, 1024]
                if d >= FS * 10 / (N * freq)), 1024)
    t_buf = N * dec / FS
    _clean(rp)
    rp.tx_txt('ACQ:RST')
    rp.tx_txt('ACQ:DATA:FORMAT ASCII')
    rp.tx_txt('ACQ:DATA:UNITS VOLTS')
    rp.tx_txt(f'ACQ:DEC {dec}')
    rp.tx_txt('ACQ:START')
    time.sleep(t_buf + 0.1)
    rp.tx_txt('ACQ:TRig NOW')
    for _ in range(200):
        rp.tx_txt('ACQ:TRig:STAT?')
        if 'TD' in rp.rx_txt():
            break
    time.sleep(t_buf + 0.1)
    rp.tx_txt('ACQ:SOUR2:DATA?')
    resp = rp.rx_txt().strip()
    while not resp.startswith('{'):
        resp = rp.rx_txt().strip()
    v = np.array(resp.strip('{}').replace('  ', '').split(','), dtype=float) * HV
    return np.arange(len(v)) * dec / FS, v


def rc_gain(rp, freq=F_RC, attempts=5):
    """Gain G = Vout/Vin [dB] of the RC circuit.
    If the capture is not a clean sine (generator off), the generator is
    restarted and the capture repeated. Returns NaN if it still fails."""
    for _ in range(attempts):
        t, v = rc_acquire(rp, freq)
        M = np.column_stack([np.sin(2*np.pi*freq*t), np.cos(2*np.pi*freq*t), np.ones_like(t)])
        coef = np.linalg.lstsq(M, v, rcond=None)[0]
        r2 = 1 - np.var(v - M @ coef) / np.var(v) if np.var(v) > 0 else 0
        if r2 > 0.9:
            vout = 2 * np.hypot(coef[0], coef[1])
            return 20 * np.log10(vout / (2 * AMPL))
        rc_generate(rp, freq)          # no clean sine -> restart the generator
    return float('nan')                # bad measurement, not stored as a fake value


def rc_gain_median(rp, k=5):
    """Median of k RC measurements (ignores failed ones)."""
    vals = [rc_gain(rp) for _ in range(k)]
    vals = [v for v in vals if not np.isnan(v)]
    return float(np.median(vals)) if vals else float('nan')


# ---------- Arduino ----------
def wait_stable(tank, tol=1.0, timeout=15):
    """Waits until the level changes less than tol [ml] in 1 s (water in the tubes settled)."""
    last = tank.level()
    t0 = time.time()
    while time.time() - t0 < timeout:
        time.sleep(1)
        now = tank.level()
        if abs(now - last) < tol:
            return now
        last = now
    return last


# ---------- Fill / empty cycles ----------
def cycles(tank, rp, n=N_CYCLES, full=LEVEL_FULL, empty=LEVEL_EMPTY, step=STEP):
    """Fills and empties the tank n times in steps. At each step the pump stops,
    the water settles and the scale and the RC circuit are measured.
    Returns a vector: [time s, cycle, level ml (scale), G dB (RC circuit)]."""
    up = list(range(empty, full, step)) + [full]
    down = up[-2::-1]
    data = []
    rc_generate(rp)
    t0 = time.time()
    for i in range(1, n + 1):
        print(f'--- Cycle {i}/{n} ---')
        for target in up + down:
            tank.set_level(target)                  # non-blocking on the Arduino
            while tank.state() != 'STOP':           # wait until the pump stops
                time.sleep(0.5)
            level1 = wait_stable(tank)              # wait until the water stops moving
            g = rc_gain_median(rp)                  # pumps off -> no PWM noise
            level = (level1 + tank.level()) / 2     # level during the RC measurement
            t = time.time() - t0
            data.append((t, i, level, g))
            print(f'{t:7.1f} s | target {target:4d} ml | level = {level:6.1f} ml | G = {g:6.2f} dB')
    return np.array(data)


if __name__ == '__main__':
    tank = Tank(PORT)
    rp = scpi.scpi(RP_IP)
    print(tank.identify())
    try:
        data = cycles(tank, rp)
    finally:
        tank.stop()
        rp.tx_txt('OUTPUT1:STATE OFF')
        rp.close()
        tank.close()

    np.savetxt('Hito5_data.csv', data, delimiter=',', fmt='%.3f',
               header='time_s,cycle,level_ml,G_dB', comments='')
    print('Vector saved in Hito5_data.csv, shape:', data.shape)
    print('Failed RC measurements (NaN):', int(np.isnan(data[:, 3]).sum()))

    t, level, g = data[:, 0], data[:, 2], data[:, 3]
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(12, 4.5))
    ax1.plot(t, level, 'C0o-', ms=3)
    ax1.set_xlabel('t [s]'); ax1.set_ylabel('Level (scale) [ml]', color='C0')
    ax1b = ax1.twinx()
    ax1b.plot(t, g, 'C1o-', ms=3)
    ax1b.set_ylabel('G (RC) [dB]', color='C1')
    ax1.set_title('Fill / empty cycles'); ax1.grid()
    ax2.scatter(level, g, s=14)
    ax2.set_xlabel('Level (scale) [ml]'); ax2.set_ylabel('G (RC) [dB]')
    ax2.set_title('RC gain vs level'); ax2.grid()
    fig.tight_layout(); fig.savefig('Hito5.png', dpi=200); plt.show()
