"""Un hilo que mide siempre, haya o no un navegador mirando."""

import threading
import time
from collections import deque


class Adquisidor:
    def __init__(self, instrumento, periodo=0.2, capacidad=300):
        self._instrumento, self._periodo = instrumento, periodo
        self._datos = deque(maxlen=capacidad)  # (t, temperatura): las más viejas se caen solas
        self._error = None
        self._cerrojo = threading.Lock()
        self._inicio = time.monotonic()

    def arrancar(self):
        threading.Thread(target=self._bucle, daemon=True).start()

    def _bucle(self):
        while True:
            try:
                temp = self._instrumento.temperatura()
                with self._cerrojo:
                    self._datos.append((time.monotonic() - self._inicio, temp))
                    self._error = None
            except Exception as e:  # el hilo no puede morir en silencio
                with self._cerrojo:
                    self._error = str(e)
            time.sleep(self._periodo)

    def foto(self):
        """Copia de los datos y último error: lo único que leen los callbacks."""
        with self._cerrojo:
            return list(self._datos), self._error
