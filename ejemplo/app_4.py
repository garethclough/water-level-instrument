"""Etapa 4: pestañas y un ensayo con Run, Stop, tabla y gráfica."""

import atexit

import dash_ag_grid as dag
import numpy as np
import plotly.graph_objects as go
from dash import Dash, Input, Output, State, callback, ctx, dcc, html, no_update

from adquisicion import Adquisidor
from ensayo import Ensayo
from figuras import figura
from instrumento import Estufa, EstufaSimulada

estufa = Estufa(EstufaSimulada())
adquisidor = Adquisidor(estufa)
ensayo = Ensayo(estufa)
app = Dash(__name__, title="Estufa")

panel = html.Div([
    html.Div(className="tarjeta fila", children=[
        html.Label("Potencia (%)", htmlFor="potencia"),
        dcc.Input(id="potencia", type="number", value=40),
        html.Button("Aplicar", id="aplicar"),
        html.Span(id="mensaje"),
    ]),
    html.Div(id="lectura", className="lectura"),
    html.Div(id="prevista"),
    dcc.Graph(id="grafica"),
])

pestana_ensayo = html.Div([
    html.Div(className="tarjeta fila", children=[
        html.Label("Escalones", htmlFor="escalones"),
        dcc.Input(id="escalones", type="number", value=8),
        html.Label("Espera (s)", htmlFor="espera"),
        dcc.Input(id="espera", type="number", value=2),
        html.Button("Run", id="run"),
        html.Button("Stop", id="stop", className="peligro"),
        html.Span(id="aviso"),
    ]),
    html.P(id="progreso"),
    html.Div(className="dos", children=[
        dcc.Graph(id="curva"),
        dag.AgGrid(
            id="tabla",
            columnDefs=[{"field": "potencia"}, {"field": "temperatura"}],
            columnSize="responsiveSizeToFit",
        ),
    ]),
])

app.layout = html.Div([
    html.H1("Estufa"),
    dcc.Interval(id="reloj", interval=500),       # fuera de las pestañas: no se para al cambiar
    dcc.Store(id="curva-datos"),                  # curva del último ensayo terminado
    dcc.Tabs(value="panel", children=[
        dcc.Tab(label="Panel", value="panel", children=panel),
        dcc.Tab(label="Ensayo", value="ensayo", children=pestana_ensayo),
    ]),
])


@callback(
    Output("mensaje", "children"),
    Input("aplicar", "n_clicks"),
    State("potencia", "value"),
    prevent_initial_call=True,
)
def aplicar(_, potencia):
    if ensayo.foto()["estado"] == "en curso":
        return "Hay un ensayo en marcha: páralo antes"
    if potencia is None or not 0 <= potencia <= 100:
        return "La potencia debe estar entre 0 y 100 %"
    try:
        estufa.potencia(potencia)
    except Exception as e:
        return f"Error del instrumento: {e}"
    return f"Potencia fijada en {potencia} %"


@callback(Output("lectura", "children"), Output("grafica", "figure"), Input("reloj", "n_intervals"))
def refrescar_panel(_):
    datos, error = adquisidor.foto()
    texto = f"Sin medida: {error}" if error else f"{datos[-1][1]:.1f} °C" if datos else "…"
    return texto, figura(datos, 90)


@callback(
    Output("aviso", "children"),
    Input("run", "n_clicks"),
    Input("stop", "n_clicks"),
    State("escalones", "value"),
    State("espera", "value"),
    prevent_initial_call=True,
)
def mandar_ensayo(_run, _stop, escalones, espera):
    if ctx.triggered_id == "stop":
        ensayo.stop()
        return "Parando…"
    if not isinstance(escalones, int) or not 2 <= escalones <= 50:
        return "Escalones: un entero de 2 a 50"
    if espera is None or not 0.1 <= espera <= 60:
        return "Espera: de 0,1 a 60 s"
    return "" if ensayo.run(escalones, espera) else "Ya hay un ensayo en marcha"


@callback(
    Output("progreso", "children"),
    Output("run", "disabled"),
    Output("stop", "disabled"),
    Output("tabla", "rowData"),
    Output("curva", "figure"),
    Input("reloj", "n_intervals"),
)
def refrescar_ensayo(_):
    foto = ensayo.foto()
    filas, en_curso = foto["filas"], foto["estado"] == "en curso"
    fig = go.Figure(go.Scatter(x=[f["potencia"] for f in filas],
                               y=[f["temperatura"] for f in filas],
                               mode="markers", marker=dict(color="#5c068c", size=10)))
    fig.update_layout(template="plotly_white", height=380, uirevision="fijo",
                      xaxis_title="potencia (%)", yaxis_title="temperatura (°C)",
                      margin=dict(l=60, r=20, t=20, b=50))
    texto = f"{foto['estado']} · {len(filas)} de {foto['total']}"
    return texto, en_curso, not en_curso, filas, fig


@callback(
    Output("curva-datos", "data"),
    Input("reloj", "n_intervals"),
    State("curva-datos", "data"),
)
def guardar_curva(_, guardada):
    foto = ensayo.foto()
    if foto["estado"] != "terminado" or foto["filas"] == guardada:
        return no_update
    return foto["filas"]


@callback(
    Output("prevista", "children"),
    Input("curva-datos", "data"),
    Input("potencia", "value"),
)
def prever(curva, potencia):
    if not curva:
        return "Temperatura prevista: haz antes un ensayo completo"
    if potencia is None or not 0 <= potencia <= 100:
        return "Temperatura prevista: potencia fuera del rango ensayado"
    temp = np.interp(potencia, [f["potencia"] for f in curva], [f["temperatura"] for f in curva])
    return f"Temperatura prevista con {potencia} %: {temp:.1f} °C"


if __name__ == "__main__":
    atexit.register(estufa.apagar)                # al cerrar, estado seguro
    adquisidor.arrancar()
    app.run(debug=True, use_reloader=False)
