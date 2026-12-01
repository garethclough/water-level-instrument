"""Etapa 1: un layout y un callback."""

from dash import Dash, Input, Output, callback, dcc, html

app = Dash(__name__, title="Estufa · etapa 1")

app.layout = html.Div([
    html.H1("Estufa eléctrica"),
    dcc.Slider(id="potencia", min=0, max=100, step=5, value=20),
    html.P(id="mensaje"),
])


@callback(Output("mensaje", "children"), Input("potencia", "value"))
def mostrar(potencia) :
    return f"Potencia elegida: {potencia} %"


if __name__ == "__main__":
    app.run(debug=True)
