"""Una estufa de laboratorio: el simulador y el instrumento virtual que habla con él.

El simulador entiende órdenes de texto, al estilo SCPI, y tarda en contestar, como un equipo real.
Igual que un puerto serie, no admite dos conversaciones a la vez.
"""

import math
import random
import threading
import time


class EstufaSimulada:
    """El equipo: temperatura de primer orden según la potencia (0-100 %) y el ventilador."""

    AMBIENTE, GANANCIA, TAU = 22.0, 0.8, 3.0  # °C, °C por % de potencia, s

    def __init__(self, latencia=0.03, ruido=0.15):
        self._latencia, self._ruido = latencia, ruido
        self._temp, self._potencia, self._ventilador = self.AMBIENTE, 0.0, False
        self._t = time.monotonic()
        self._ocupado = False

    def query(self, orden: str) -> str:
        if self._ocupado:
            raise OSError("dos órdenes a la vez: las respuestas se mezclan")
        self._ocupado = True
        try:
            time.sleep(self._latencia)
            self._avanzar()
            return self._responder(orden.strip().upper())
        finally:
            self._ocupado = False

    def _avanzar(self):
        ahora = time.monotonic()
        dt, self._t = ahora - self._t, ahora
        ganancia, tau = self.GANANCIA, self.TAU
        if self._ventilador:
            ganancia, tau = ganancia / 2, tau / 2
        final = self.AMBIENTE + ganancia * self._potencia
        self._temp = final + (self._temp - final) * math.exp(-dt / tau)

    def _responder(self, orden: str) -> str:
        if orden == "*IDN?":
            return "ULL,ESTUFA-SIM,0001,1.0"
        if orden == "MEAS:TEMP?":
            return f"{self._temp + random.gauss(0, self._ruido):.2f}"
        if orden.startswith("SOUR:POW "):
            self._potencia = min(100.0, max(0.0, float(orden.split()[1])))
            return "OK"
        if orden in ("OUTP:FAN ON", "OUTP:FAN OFF"):
            self._ventilador = orden.endswith("ON")
            return "OK"
        return "ERR"


class Estufa:
    """El instrumento virtual: un método por función y una sola conversación a la vez."""

    def __init__(self, puerto):
        self._puerto = puerto
        self._cerrojo = threading.Lock()

    def _query(self, orden: str) -> str:
        with self._cerrojo:
            respuesta = self._puerto.query(orden)
        if respuesta == "ERR":
            raise ValueError(f"orden rechazada: {orden}")
        return respuesta

    def identificar(self) -> str:
        return self._query("*IDN?")

    def temperatura(self) -> float:
        return float(self._query("MEAS:TEMP?"))

    def potencia(self, porcentaje: float) -> None:
        self._query(f"SOUR:POW {porcentaje:g}")

    def ventilador(self, encendido: bool) -> None:
        self._query(f"OUTP:FAN {'ON' if encendido else 'OFF'}")

    def apagar(self) -> None:
        """Estado seguro."""
        self.potencia(0)
        self.ventilador(False)
