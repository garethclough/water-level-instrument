"""Etapa 3: tiempo real. Un hilo mide; un Interval refresca la pantalla."""

from dash import Dash, Input, Output, callback, dcc, html

from adquisicion import Adquisidor
from figuras import figura
from instrumento import Estufa, EstufaSimulada

estufa = Estufa(EstufaSimulada())
adquisidor = Adquisidor(estufa)
app = Dash(__name__, title="Estufa · etapa 3")

app.layout = html.Div([
    html.H1("Estufa: tiempo real"),
    dcc.Interval(id="reloj", interval=500),
    html.Div(className="tarjeta", children=[
        html.Label("Potencia (%)"),
        dcc.Slider(id="potencia", min=0, max=100, step=5, value=0),
        html.Label("Alarma (°C)"),
        dcc.Slider(id="alarma", min=30, max=100, step=5, value=70),
    ]),
    html.Div(id="lectura", className="lectura"),
    dcc.Graph(id="grafica"),
])


@callback(Input("potencia", "value"))
def fijar(potencia):
    estufa.potencia(potencia)


@callback(
    Output("lectura", "children"),
    Output("grafica", "figure"),
    Input("reloj", "n_intervals"),
    Input("alarma", "value"),
)
def refrescar(_, alarma):
    datos, error = adquisidor.foto()
    if error:
        texto = f"Sin medida: {error}"
    elif not datos:
        texto = "Esperando la primera medida…"
    else:
        temp = datos[-1][1]
        texto = f"{temp:.1f} °C" + (" · ALARMA" if temp > alarma else "")
    return texto, figura(datos, alarma)


if __name__ == "__main__":
    adquisidor.arrancar()
    app.run(debug=True, use_reloader=False)
