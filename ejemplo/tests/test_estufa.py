import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

RAIZ = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(RAIZ))

import app_4  # noqa: E402
from ensayo import Ensayo  # noqa: E402
from instrumento import Estufa, EstufaSimulada  # noqa: E402


def esperar(condicion, plazo=5):
    fin = time.monotonic() + plazo
    while not condicion():
        assert time.monotonic() < fin, "se acabó el plazo"
        time.sleep(0.01)


def a_la_vez(funcion, n=5):
    errores = []

    def tarea():
        try:
            funcion()
        except Exception as e:
            errores.append(e)

    hilos = [threading.Thread(target=tarea) for _ in range(n)]
    [h.start() for h in hilos]
    [h.join() for h in hilos]
    return errores


def test_sin_cerrojo_se_mezclan_las_ordenes():
    equipo = EstufaSimulada()
    assert a_la_vez(lambda: equipo.query("MEAS:TEMP?"))


def test_con_cerrojo_no():
    estufa = Estufa(EstufaSimulada(latencia=0.01))
    assert a_la_vez(estufa.temperatura) == []


def test_calienta_y_apaga():
    equipo = EstufaSimulada(latencia=0, ruido=0)
    equipo.TAU = 0.05
    estufa = Estufa(equipo)
    estufa.potencia(100)
    time.sleep(0.5)
    assert estufa.temperatura() == pytest.approx(102, abs=0.5)
    estufa.apagar()
    time.sleep(0.5)
    assert estufa.temperatura() == pytest.approx(22, abs=0.5)


def test_ensayo_completo():
    equipo = EstufaSimulada(latencia=0)
    e = Ensayo(Estufa(equipo))
    assert e.run(4, 0.02)
    assert not e.run(4, 0.02)
    esperar(lambda: e.foto()["estado"] == "terminado")
    assert [f["potencia"] for f in e.foto()["filas"]] == [0, 33.3, 66.7, 100]
    assert equipo._potencia == 0


def test_stop_interrumpe_la_espera_y_apaga():
    equipo = EstufaSimulada(latencia=0)
    e = Ensayo(Estufa(equipo))
    e.run(5, 60)
    e.stop()
    esperar(lambda: e.foto()["estado"] == "parado")
    assert equipo._potencia == 0


def test_error_en_el_ensayo_queda_a_la_vista():
    equipo = EstufaSimulada(latencia=0)
    equipo._responder = lambda o: "ERR" if "TEMP" in o else "OK"
    e = Ensayo(Estufa(equipo))
    e.run(2, 0.01)
    esperar(lambda: e.foto()["estado"].startswith("error"))


def test_callbacks_sin_navegador():
    assert "haz antes" in app_4.prever(None, 40)
    curva = [{"potencia": 0, "temperatura": 20}, {"potencia": 100, "temperatura": 100}]
    assert "60.0 °C" in app_4.prever(curva, 50)
    assert app_4.refrescar_ensayo(0)[1:3] == (False, True)


@pytest.mark.parametrize("modulo", ["app_1", "app_2", "app_3", "app_4"])
def test_la_app_se_sirve_sin_salidas_repetidas(modulo):
    # En un proceso aparte: los @callback globales de una app se colarían en la otra
    codigo = f"""
import {modulo}, re
c = {modulo}.app.server.test_client()
assert c.get("/_dash-layout").status_code == 200
salidas = [o for d in c.get("/_dash-dependencies").json
           for o in re.findall(r"[a-z-]+\\.[A-Za-z]+", d["output"])]
assert len(salidas) == len(set(salidas)), salidas
"""
    r = subprocess.run([sys.executable, "-c", codigo], cwd=RAIZ, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
