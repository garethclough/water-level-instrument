"""Un proceso largo que se arranca, se observa y se para: potencia frente a temperatura."""

import threading


class Ensayo:
    def __init__(self, instrumento):
        self._instrumento = instrumento
        self._parar = threading.Event()
        self._cerrojo = threading.Lock()
        self._hilo = None
        self._estado, self._filas, self._total = "reposo", [], 0

    def run(self, escalones: int, espera: float) -> bool:
        """Arranca en segundo plano y vuelve enseguida. False si ya había uno en marcha."""
        with self._cerrojo:
            if self._hilo is not None and self._hilo.is_alive():
                return False
            self._parar.clear()
            self._estado, self._filas, self._total = "en curso", [], escalones
            self._hilo = threading.Thread(target=self._bucle, args=(escalones, espera), daemon=True)
            self._hilo.start()
            return True

    def stop(self):
        self._parar.set()

    def foto(self) -> dict:
        with self._cerrojo:
            return {"estado": self._estado, "filas": list(self._filas), "total": self._total}

    def _bucle(self, escalones, espera):
        final = "terminado"
        try:
            for i in range(escalones):
                potencia = 100 * i / (escalones - 1)
                self._instrumento.potencia(potencia)
                if self._parar.wait(espera):  # duerme, pero despierta con Stop
                    final = "parado"
                    break
                temp = self._instrumento.temperatura()
                with self._cerrojo:
                    self._filas.append({"potencia": round(potencia, 1), "temperatura": temp})
        except Exception as e:
            final = f"error: {e}"
        finally:  # pase lo que pase, estado seguro
            try:
                self._instrumento.apagar()
            except Exception as e:
                final = f"error al apagar: {e}"
            with self._cerrojo:
                self._estado = final
