"""Etapa 2: mando manual. Botones, State, validación y errores a la vista."""

from dash import Dash, Input, Output, State, callback, ctx, dcc, html

from instrumento import Estufa, EstufaSimulada

estufa = Estufa(EstufaSimulada())
app = Dash(__name__, title="Estufa · etapa 2")

app.layout = html.Div([
    html.H1("Estufa: mando manual"),
    html.P(f"Conectado a {estufa.identificar()}"),
    html.Div(className="tarjeta fila", children=[
        html.Label("Potencia (%)", htmlFor="potencia"),
        dcc.Input(id="potencia", type="number", value=40),
        html.Button("Aplicar", id="aplicar"),
        html.Button("Apagar", id="apagar", className="peligro"),
    ]),
    html.P(id="mensaje"),
])


@callback(
    Output("mensaje", "children"),
    Input("aplicar", "n_clicks"),
    Input("apagar", "n_clicks"),
    State("potencia", "value"),
    prevent_initial_call=True,
)
def mandar(_aplicar, _apagar, potencia):
    try:
        if ctx.triggered_id == "apagar":
            estufa.apagar()
            return "Estufa apagada"
        if potencia is None or not 0 <= potencia <= 100:
            return "La potencia debe estar entre 0 y 100 %"
        estufa.potencia(potencia)
        return f"Potencia fijada en {potencia} %"
    except Exception as e:
        return f"Error del instrumento: {e}"


if __name__ == "__main__":
    app.run(debug=True, use_reloader=False)
