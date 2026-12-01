"""La gráfica de temperatura que comparten las etapas 3 y 4."""

import plotly.graph_objects as go


def figura(datos, alarma):
    fig = go.Figure()
    fig.add_scatter(x=[t for t, _ in datos], y=[v for _, v in datos], name="temperatura",
                    line_color="#5c068c")
    fig.add_hline(y=alarma, line_dash="dash", line_color="#9b2226", annotation_text="alarma")
    fig.update_layout(template="plotly_white", height=380, uirevision="fijo",
                      xaxis_title="tiempo (s)", yaxis_title="temperatura (°C)",
                      yaxis_range=[15, 110], margin=dict(l=60, r=20, t=20, b=50))
    return fig
