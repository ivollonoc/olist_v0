"""App de chat del copiloto de quejas (Streamlit).

Uso:
    uv run streamlit run app/app.py

Es solo una interfaz: el agente (copilot_pricing.agente_mcp) usa las tools del
servidor MCP (mcp_server/servidor.py). La app guarda la conversación y muestra, debajo de
cada respuesta, qué tools usó el agente y qué datos le devolvieron.
"""

import json
from pathlib import Path

import pandas as pd
import streamlit as st
from dotenv import load_dotenv

from copilot_pricing import agente_mcp as agente

RAIZ = Path(__file__).resolve().parents[1]

load_dotenv(RAIZ / ".env")

st.set_page_config(page_title="Copiloto de quejas", page_icon="💬", layout="centered")

EJEMPLOS = [
    "¿Qué categoría de producto tiene más quejas por faltan piezas?",
    "¿En qué estados hay más quejas de logística?",
    "¿Qué vendedores tienen más quejas de atención y qué dicen los clientes?",
    "¿Hay correlación entre la cantidad de pedidos de un estado y su tasa de quejas?",
]

# --- Estado de la sesión: sobrevive entre interacciones del usuario --------------
if "historial" not in st.session_state:
    st.session_state.historial = []  # lo que ve el modelo (incluye pedidos y resultados de tools)
    st.session_state.mensajes = []   # lo que ve el usuario en pantalla


def conexion_mcp() -> "agente.SesionMCP":
    """Una conexión al servidor MCP por sesión de navegador: se abre en la primera pregunta
    y se reusa (ahorra ~1 s por pregunta). Si se cayó, se abre otra."""
    sesion = st.session_state.get("conexion")
    if sesion is None or not sesion.viva:
        sesion = st.session_state.conexion = agente.SesionMCP()
    return sesion


def nueva_conversacion() -> None:
    st.session_state.historial = []
    st.session_state.mensajes = []


# --- Barra lateral -------------------------------------------------------------
with st.sidebar:
    st.header("Copiloto de quejas")
    st.caption("Reseñas negativas de Olist (marketplace brasileño, 2016–2018), "
               "clasificadas por tipo de queja.")
    modelo = st.selectbox("Modelo", [agente.MODELO_DEFAULT] + agente.MODELOS_RESPALDO)
    st.button("Nueva conversación", on_click=nueva_conversacion, use_container_width=True)
    st.divider()
    st.caption("Preguntas de ejemplo")
    ejemplo_elegido = None
    for e in EJEMPLOS:
        if st.button(e, use_container_width=True):
            ejemplo_elegido = e


def mostrar_pasos(pasos: list[dict]) -> None:
    """Panel 'Cómo llegué a esto': cada tool pedida, sus argumentos y lo que devolvió."""
    if not pasos:
        return
    with st.expander(f"Cómo llegué a esto ({len(pasos)} consulta{'s' if len(pasos) > 1 else ''})"):
        for p in pasos:
            st.markdown(f"**Paso {p['paso']}: `{p['tool']}`**")
            st.code(json.dumps(p["args"], ensure_ascii=False, indent=2), language="json")
            if "error" in p["resultado"]:
                st.error(p["resultado"]["error"])
            else:
                datos = p["resultado"]["resultado"]
                if isinstance(datos, dict) and "columnas" in datos:  # resultado de consultar_sql
                    df = pd.DataFrame(datos["filas"], columns=datos["columnas"])
                    if datos.get("truncado"):
                        st.caption("Resultado truncado a 200 filas.")
                else:
                    df = pd.DataFrame(datos if isinstance(datos, list) else [datos])
                st.dataframe(df, hide_index=True, use_container_width=True)


def texto_seguro(texto: str) -> str:
    """Streamlit interpreta $...$ como fórmula matemática: 'R$ 22' se rompía. Lo escapamos."""
    return texto.replace("$", "\\$")


# --- Conversación ----------------------------------------------------------------
st.title("💬 ¿Por qué se quejan los clientes?")

for m in st.session_state.mensajes:
    with st.chat_message(m["rol"]):
        st.markdown(texto_seguro(m["texto"]))
        mostrar_pasos(m.get("pasos", []))

pregunta = st.chat_input("Preguntá algo sobre las quejas…") or ejemplo_elegido

if pregunta:
    st.session_state.mensajes.append({"rol": "user", "texto": pregunta})
    with st.chat_message("user"):
        st.markdown(texto_seguro(pregunta))

    with st.chat_message("assistant"):
        pasos: list[dict] = []
        with st.spinner("Consultando los datos…"):
            try:
                respuesta = conexion_mcp().preguntar(pregunta, st.session_state.historial,
                                                     modelo=modelo, pasos=pasos, origen="app")
            except Exception as e:
                respuesta = f"⚠️ No pude responder: {e}"
        st.markdown(texto_seguro(respuesta))
        mostrar_pasos(pasos)

    st.session_state.mensajes.append({"rol": "assistant", "texto": respuesta, "pasos": pasos})
