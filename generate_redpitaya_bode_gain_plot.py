import time
import numpy as np
import matplotlib.pyplot as plt
import redpitaya_scpi as scpi


IP = '10.209.3.92'
AMPL = 0.5          # amplitud del generador [V] -> Vin pico a pico = 1 V
FS = 125e6          # frecuencia de muestreo de la Red Pitaya [Hz]
N = 16384           # tamaño del búfer de adquisición [muestras]
HV = 20             # jumper de IN2 en HV -> la señal llega atenuada 20 veces


F_MIN = 10          # frecuencia mínima del barrido [Hz]
F_MAX = 3000        # frecuencia máxima del barrido [Hz]
freqs = np.round(np.logspace(np.log10(F_MIN), np.log10(F_MAX), 25))


# ===== CONEXIÓN =====
def conectar():
   """Establece la conexión SCPI con la Red Pitaya."""
   return scpi.scpi(IP)


def _limpiar(rp):
   """Descarta respuestas pendientes (p. ej. 'ERR!' tras SOUR1:VOLT)."""
   rp._socket.settimeout(0.3)
   try:
       while rp._socket.recv(65536):
           pass
   except Exception:
       pass
   rp._socket.settimeout(None)


# ===== GENERACIÓN (OUT1 = Vin) =====
def generar(rp, freq):
   """Configura y activa una señal senoidal en la salida OUT1."""
   rp.tx_txt('GEN:RST')
   rp.tx_txt('SOUR1:FUNC SINE')
   rp.tx_txt(f'SOUR1:FREQ:FIX {freq}')
   rp.tx_txt(f'SOUR1:VOLT {AMPL}')
   rp.tx_txt('OUTPUT1:STATE ON')
   rp.tx_txt('SOUR1:TRig:INT')
   time.sleep(0.3)
   _limpiar(rp)


# ===== ADQUISICIÓN (IN2 = Vout) =====
def elegir_dec(freq, periodos=10):
   """Elige la decimación para que el búfer contenga unos 10 periodos de la señal."""
   ideal = FS * periodos / (N * freq)
   for d in [1, 2, 4, 8, 16, 32, 64, 128, 256, 512, 1024, 2048, 4096, 8192, 16384]:
       if d >= ideal:
           return d
   return 16384


def adquirir(rp, freq):
   """Configura la adquisición y devuelve el tiempo [s] y la tensión [V] de la entrada IN2."""
   dec = elegir_dec(freq)
   t_bufor = N * dec / FS              # tiempo de llenado del búfer [s]
   _limpiar(rp)
   rp.tx_txt('ACQ:RST')
   rp.tx_txt('ACQ:DATA:FORMAT ASCII')
   rp.tx_txt('ACQ:DATA:UNITS VOLTS')
   rp.tx_txt(f'ACQ:DEC {dec}')
   rp.tx_txt('ACQ:START')
   time.sleep(t_bufor + 0.1)
   rp.tx_txt('ACQ:TRig NOW')
   for _ in range(200):                # espera a que se dispare el trigger
       rp.tx_txt('ACQ:TRig:STAT?')
       if 'TD' in rp.rx_txt():
           break
   time.sleep(t_bufor + 0.1)
   rp.tx_txt('ACQ:SOUR2:DATA?')
   resp = rp.rx_txt().strip()
   while not resp.startswith('{'):     # ignora respuestas que no son datos
       resp = rp.rx_txt().strip()
   v = np.array(resp.strip('{}').replace('  ', '').split(','), dtype=float) * HV
   t = np.arange(len(v)) * dec / FS
   return t, v


# ===== PROCESAMIENTO =====
def ajuste_seno(t, v, freq):
   """Ajuste por mínimos cuadrados a una senoide: devuelve la amplitud pico a pico y R^2."""
   M = np.column_stack([np.sin(2*np.pi*freq*t), np.cos(2*np.pi*freq*t), np.ones_like(t)])
   coef = np.linalg.lstsq(M, v, rcond=None)[0]
   resid = v - M @ coef
   r2 = 1 - np.var(resid) / np.var(v) if np.var(v) > 0 else 0
   return 2 * np.hypot(coef[0], coef[1]), r2


def medir(rp, freq, intentos=5):
   """Mide la tensión pico a pico de Vout a una frecuencia; repite si la adquisición es errónea."""
   generar(rp, freq)
   for _ in range(intentos):
       t, v = adquirir(rp, freq)
       pp, r2 = ajuste_seno(t, v, freq)
       if r2 > 0.9:
           break
   return pp, r2


def barrido(freqs):
   """Barrido en frecuencia: devuelve la ganancia G = Vout/Vin en dB para cada frecuencia."""
   rp = conectar()
   G_dB = []
   for f in freqs:
       vout, r2 = medir(rp, f)
       vin = 2 * AMPL                      # tensión pico a pico de la señal generada en OUT1
       g = 20 * np.log10(vout / vin)
       G_dB.append(g)
       flaga = '' if r2 > 0.9 else '   <-- MEDIDA ERRÓNEA'
       print(f'{f:7.0f} Hz | Vout pp = {vout:.3f} V | G = {g:6.2f} dB{flaga}')
   rp.tx_txt('OUTPUT1:STATE OFF')
   rp.close()
   return np.array(G_dB)


resultados = {}

nivel = 'nivel'          #  'nivelBajo'
resultados[nivel] = barrido(freqs)


for nombre, G in resultados.items():
   plt.semilogx(freqs, G, 'o-', label=nombre)
   plt.xlim(F_MIN, F_MAX)
   plt.xlabel('f [Hz]'); plt.ylabel('G [dB]')
   plt.legend(); plt.grid(which='both'); plt.savefig('bode.png', dpi=200); plt.show()


if len(resultados) >= 2:
   tabla = np.array(list(resultados.values()))
   rozrzut = tabla.max(axis=0) - tabla.min(axis=0)
   print(f'Mejor f: {freqs[np.argmax(rozrzut)]:.0f} Hz '
         f'(Diferencia entre niveles: {rozrzut.max():.2f} dB)')

